from __future__ import annotations

import asyncio
import json
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from qa_agent.agent import (
    MAX_GROUNDING_RETRIES,
    _run_support_check,
    build_qa_agent,
)
from qa_agent.session_memory import (
    SUMMARY_HEADER,
    LLMSummarizer,
    build_restored_context,
    load_session_turns,
    rebuild_history,
    sanitize_summary,
)
from qa_agent.answer_finish import finish_answer, run_answer_checks
from qa_agent.team.orchestrator import (
    build_parallel_research_pipeline,
    classify_query_complexity,
)
from src.ingestion.agent_memory import memory_context
from src.config import get_settings
from src.db.connection import get_connection
from src.providers.registry import get_provider_registry
from src.retrieval.citation_verifier import verify_answer_citations
from src.retrieval.evidence import clear_ledger, start_ledger, summarize_ledger
from src.retrieval.grounding import (
    EVIDENCE_TOOLS,
    GROUNDED,
    NEEDS_RETRY,
    PARTIAL,
    REJECTED,
    abstention_answer,
    build_retry_prompt,
    decide_grounding,
    salvage_answer,
    salvage_enabled,
)
from src.retrieval.query_cache import estimate_tokens, record_query_telemetry
from src.retrieval.support_check import support_retry_prompt


class KnowledgeChatSession:
    """
    Stateful multi-turn Google ADK Q&A session over an ingested project Knowledge Base.

    Keeps conversation memory across turns via ADK InMemorySessionService while enforcing
    a fresh per-turn Evidence Ledger + Citation Verifier + Programmatic Abstention gate
    on every single answer.
    """

    def __init__(
        self,
        project_id: str,
        mode: str = "auto",
        provider_name: Optional[str] = None,
        model_name: Optional[str] = None,
        session_id: Optional[str] = None,
        summarizer: Optional[Any] = None,
    ) -> None:
        self.project_id = project_id
        self.mode = mode.strip().lower()
        self.provider_name = provider_name
        self.model_name = model_name
        self.session_id = session_id or f"chat-{uuid.uuid4().hex[:10]}"
        self.app_name = "qa_agentic_ai_chat"
        self.user_id = "qa-user"
        self.history: List[Dict[str, Any]] = []
        self._session_service = None
        self._session_created = False
        # Phase 5B/5F: optional summariser (`.summarize(turns, prior) -> str`), restored context after a restart
        self.summarizer = summarizer
        self.resumed = False
        self._pending_context: Optional[str] = None
        self._summary_text = ""
        self._summarised_turns = 0

    @classmethod
    def resume(
        cls,
        session_id: str,
        project_id: Optional[str] = None,
        mode: str = "auto",
        provider_name: Optional[str] = None,
        model_name: Optional[str] = None,
        summarizer: Optional[Any] = None,
    ) -> "KnowledgeChatSession":
        """
        Rebuild a session from `chat_turn_log` after a restart. Only questions, answers and verdicts come back; every citation
        and code span is stripped from the restored text and NO evidence is reused: the next turn re-retrieves into a fresh ledger.
        Raises LookupError when the log holds no turns for this session.
        """
        settings = get_settings()
        turns = load_session_turns(session_id, project_id, settings)
        if not turns:
            raise LookupError(f"No logged turns for chat session '{session_id}'" + (f" in project '{project_id}'." if project_id else "."))
        sess = cls(
            project_id=project_id or turns[0]["project_id"],
            mode=mode,
            provider_name=provider_name,
            model_name=model_name,
            session_id=session_id,
            summarizer=summarizer,
        )
        sess.history = rebuild_history(turns)
        sess.resumed = True
        active_summarizer = summarizer if summarizer is not None else (LLMSummarizer() if settings.enable_session_summary else None)
        sess._pending_context = build_restored_context(
            sess.history,
            summarizer=active_summarizer,
            summarize_over_tokens=settings.session_summary_tokens if settings.enable_session_summary else None,
        )
        return sess

    def reset(
        self,
        project_id: Optional[str] = None,
        mode: Optional[str] = None,
        provider_name: Optional[str] = None,
        model_name: Optional[str] = None,
    ) -> None:
        if project_id is not None:
            self.project_id = project_id
        if mode is not None:
            self.mode = mode.strip().lower()
        if provider_name is not None:
            self.provider_name = provider_name or None
        if model_name is not None:
            self.model_name = model_name or None
        self.session_id = f"chat-{uuid.uuid4().hex[:10]}"
        self.history.clear()
        self._session_service = None
        self._session_created = False
        self.resumed = False
        self._pending_context = None
        self._summary_text = ""
        self._summarised_turns = 0

    async def _get_live_session(self) -> Any:
        """Return the mutable in-memory session object (avoiding deepcopy on InMemorySessionService)."""
        if self._session_service is None or not self._session_created:
            return None
        sessions_map = getattr(self._session_service, "sessions", None)
        if isinstance(sessions_map, dict):
            live = sessions_map.get(self.app_name, {}).get(self.user_id, {}).get(self.session_id)
            if live is not None:
                return live
        return await self._session_service.get_session(
            app_name=self.app_name,
            user_id=self.user_id,
            session_id=self.session_id,
        )

    async def estimate_session_tokens_async(self) -> int:
        """Estimate prompt tokens currently held in the active ADK session history (Doc 10 §6.3)."""
        if self._session_service is None or not self._session_created:
            return 0
        try:
            sess = await self._get_live_session()
            if not sess or not getattr(sess, "events", None):
                return 0
            total_chars = 0
            for ev in sess.events:
                content = getattr(ev, "content", None)
                if not content or not getattr(content, "parts", None):
                    continue
                for part in content.parts:
                    if getattr(part, "text", None):
                        total_chars += len(part.text)
                    fn_resp = getattr(part, "function_response", None)
                    if fn_resp is not None:
                        resp_data = getattr(fn_resp, "response", None)
                        total_chars += len(json.dumps(resp_data, default=str))
            return max(0, total_chars // 4)
        except Exception:
            return 0

    async def clear_old_tool_results_async(self, token_trigger: Optional[int] = None) -> Tuple[int, int, int]:
        """
        Doc 10 §6.3 Step 1: Tool-result clearing before any summarisation.
        Drops verbose old `search`/`read_source`/`graph` tool payloads from earlier turns
        while keeping all user questions and final answers intact (never puts evidence spans
        inside a summary; future turns re-retrieve fresh evidence into a fresh ledger).
        Returns `(cleared_parts_count, tokens_before, tokens_after)`.
        """
        settings = get_settings()
        trigger = token_trigger if token_trigger is not None else settings.session_clear_tools_tokens
        before = await self.estimate_session_tokens_async()
        if before <= trigger or self._session_service is None or not self._session_created:
            return 0, before, before

        cleared = 0
        try:
            sess = await self._get_live_session()
            if not sess or not getattr(sess, "events", None):
                return 0, before, before
            # Preserve the most recent 2 events untouched; clear older tool responses
            cutoff = max(0, len(sess.events) - 2)
            for ev in sess.events[:cutoff]:
                content = getattr(ev, "content", None)
                if not content or not getattr(content, "parts", None):
                    continue
                for part in content.parts:
                    fn_resp = getattr(part, "function_response", None)
                    if fn_resp is not None:
                        resp_data = getattr(fn_resp, "response", None)
                        if isinstance(resp_data, dict) and resp_data.get("_tool_result_cleared"):
                            continue
                        fn_resp.response = {
                            "_tool_result_cleared": True,
                            "note": "Earlier tool output cleared to reduce prompt tokens; re-run tool if evidence is needed.",
                        }
                        cleared += 1
        except Exception:
            return cleared, before, before

        after = await self.estimate_session_tokens_async()
        return cleared, before, after

    @staticmethod
    def _event_text(ev: Any) -> str:
        content = getattr(ev, "content", None)
        if not content or not getattr(content, "parts", None):
            return ""
        return "\n".join(p.text for p in content.parts if getattr(p, "text", None))

    @staticmethod
    def _make_summary_event(text: str) -> Any:
        try:
            from google.adk.events import Event
            from google.genai import types

            return Event(author="user", content=types.Content(role="user", parts=[types.Part(text=text)]))
        except Exception:  # keep working with plain objects when ADK's Event shape changes
            from types import SimpleNamespace

            return SimpleNamespace(
                author="user",
                content=SimpleNamespace(role="user", parts=[SimpleNamespace(text=text, function_response=None, function_call=None)]),
            )

    async def summarize_older_turns_async(
        self, keep_recent_turns: int = 2, token_trigger: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        Doc 10 §6.3 Step 2 (optional, OFF unless ENABLE_SESSION_SUMMARY): when history is STILL over the trigger after tool-result
        clearing, replace the OLDER turns by one sanitised summary (open questions, decisions, entity names; never evidence).
        The last `keep_recent_turns` turns stay verbatim. Citations are not summarised: the next turn re-retrieves.
        """
        settings = get_settings()
        if not settings.enable_session_summary:
            return {"summarised": False, "reason": "disabled"}
        trigger = token_trigger if token_trigger is not None else settings.session_summary_tokens
        tokens = await self.estimate_session_tokens_async()
        if tokens <= trigger or self._session_service is None or not self._session_created:
            return {"summarised": False, "reason": "below_trigger", "tokens": tokens}
        end = len(self.history) - keep_recent_turns
        if end <= self._summarised_turns:
            return {"summarised": False, "reason": "no_older_turns", "tokens": tokens}
        try:
            sess = await self._get_live_session()
            events = list(getattr(sess, "events", None) or [])
            starts = [
                i for i, ev in enumerate(events)
                if self._event_text(ev).lstrip().startswith("[project_id:")
            ]
            if len(starts) <= keep_recent_turns:
                return {"summarised": False, "reason": "not_enough_turn_boundaries", "tokens": tokens}
            cut = starts[-keep_recent_turns]
            summariser = self.summarizer or LLMSummarizer(provider_name=self.provider_name, model_name=self.model_name)
            summary = sanitize_summary(
                summariser.summarize(self.history[self._summarised_turns : end], self._summary_text)
            )
            if not summary:
                return {"summarised": False, "reason": "empty_summary", "tokens": tokens}
            sess.events[:] = [self._make_summary_event(f"{SUMMARY_HEADER}\n{summary}")] + events[cut:]
            self._summary_text = summary
            self._summarised_turns = end
        except Exception as exc:  # summarisation is an optimisation: never fail a turn because of it
            return {"summarised": False, "reason": f"error:{type(exc).__name__}", "tokens": tokens}
        after = await self.estimate_session_tokens_async()
        return {"summarised": True, "turns_summarised": end, "tokens_before": tokens, "tokens_after": after}

    def _log_chat_turn(
        self,
        turn_no: int,
        question: str,
        answer: str,
        verdict: str,
        citations: List[str],
        prompt_tokens_est: int,
        tool_results_cleared: bool,
    ) -> None:
        """Persist minimal turn log in PostgreSQL independent of ADK internals (Doc 10 §6.3)."""
        settings = get_settings()
        if not settings.enable_chat_turn_log or not self.project_id:
            return
        try:
            with get_connection(settings.database_url) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO chat_turn_log (
                            session_id, project_id, turn_no, question, answer,
                            verdict, citations, prompt_tokens_est, tool_results_cleared
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                        """,
                        (
                            self.session_id,
                            self.project_id,
                            turn_no,
                            question,
                            answer,
                            verdict,
                            json.dumps(citations),
                            int(prompt_tokens_est),
                            bool(tool_results_cleared),
                        ),
                    )
                conn.commit()
        except Exception:
            pass

    def _build_agents(self, resolved_mode: str):
        if resolved_mode == "teach":
            from qa_agent.team.teacher import build_teacher_agent

            agent = build_teacher_agent(
                project_id=self.project_id,
                provider_name=self.provider_name,
                model_name=self.model_name,
            )
            return agent, agent
        if resolved_mode == "team":
            agent = build_parallel_research_pipeline(
                project_id=self.project_id,
                provider_name=self.provider_name,
                model_name=self.model_name,
            )
            return agent, agent.sub_agents[-1]
        agent = build_qa_agent(
            project_id=self.project_id,
            provider_name=self.provider_name,
            model_name=self.model_name,
        )
        return agent, agent

    async def ask_async(
        self,
        question: str,
        mode_override: Optional[str] = None,
        provider_override: Optional[str] = None,
        model_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        from google.adk.runners import Runner
        from google.adk.sessions import InMemorySessionService
        from google.genai import types

        if provider_override is not None and provider_override != self.provider_name:
            self.provider_name = provider_override or None
        if model_override is not None and model_override != self.model_name:
            self.model_name = model_override or None

        requested_mode = (mode_override or self.mode or "auto").strip().lower()
        resolved_mode = (
            classify_query_complexity(question) if requested_mode == "auto" else requested_mode
        )
        if resolved_mode not in {"single", "team", "teach"}:
            raise ValueError(
                f"Unsupported mode '{requested_mode}'. Choose auto, single, team, or teach."
            )

        t_start = time.perf_counter()
        settings = get_settings()
        if self._session_service is None:
            self._session_service = InMemorySessionService()
        if not self._session_created:
            await self._session_service.create_session(
                app_name=self.app_name,
                user_id=self.user_id,
                session_id=self.session_id,
            )
            self._session_created = True

        cleared_count, _tok_before, session_tokens_after = await self.clear_old_tool_results_async()
        summary_info = await self.summarize_older_turns_async()
        if summary_info.get("summarised"):
            session_tokens_after = int(summary_info["tokens_after"])
        turn_no = max((int(t.get("turn_no") or 0) for t in self.history), default=0) + 1

        agent, retry_agent = self._build_agents(resolved_mode)
        runner = Runner(
            agent=agent,
            app_name=self.app_name,
            session_service=self._session_service,
        )
        retry_runner = (
            runner
            if retry_agent is agent
            else Runner(
                agent=retry_agent,
                app_name=self.app_name,
                session_service=self._session_service,
            )
        )

        agents_invoked: List[str] = []
        tool_calls_used: List[str] = []

        async def _run_turn(text: str, active_runner: Any) -> str:
            content = types.Content(role="user", parts=[types.Part(text=text)])
            answer = ""
            async for event in active_runner.run_async(
                user_id=self.user_id,
                session_id=self.session_id,
                new_message=content,
            ):
                author = getattr(event, "author", None)
                if author and author not in agents_invoked:
                    agents_invoked.append(author)
                if event.content and event.content.parts:
                    for part in event.content.parts:
                        if getattr(part, "function_call", None):
                            tool_calls_used.append(part.function_call.name)
                    if event.is_final_response():
                        texts = [
                            p.text
                            for p in event.content.parts
                            if getattr(p, "text", None) and not getattr(p, "thought", False)
                        ]
                        if texts:
                            answer = "\n".join(texts).strip()
            return answer

        ledger = start_ledger()
        try:
            repo_dir: Optional[Path] = None
            if self.project_id:
                candidate = settings.raw_dir / self.project_id / "git_mirror"
                if candidate.exists():
                    repo_dir = candidate

            def _verify(answer: str):
                ledger_wired = bool(ledger.spans or ledger.searches) or not (
                    EVIDENCE_TOOLS & set(tool_calls_used)
                )
                if ledger_wired:
                    return verify_answer_citations(answer, ledger=ledger), "ledger"
                return verify_answer_citations(answer, repo_dir=repo_dir), "bounds_only"

            memory_block = memory_context(self.project_id, settings)
            prompt_text = f"[project_id: {self.project_id}]\n{memory_block}{question}"
            if self._pending_context:
                # first turn after a restart: restored Q/A text (no evidence) is context only; this turn re-retrieves
                prompt_text = f"[project_id: {self.project_id}]\n{memory_block}{self._pending_context}\n\nCurrent question: {question}"
                self._pending_context = None
            final_answer = await _run_turn(prompt_text, runner)
            citation_check, verification_mode = _verify(final_answer)
            verdict, reason = decide_grounding(final_answer, citation_check, tool_calls_used)

            attempts = 1
            while verdict == NEEDS_RETRY and attempts <= MAX_GROUNDING_RETRIES:
                attempts += 1
                final_answer = await _run_turn(
                    build_retry_prompt(reason, citation_check), retry_runner
                )
                citation_check, verification_mode = _verify(final_answer)
                verdict, reason = decide_grounding(final_answer, citation_check, tool_calls_used)

            # Same completeness / number / count-vs-list check as `ask` (qa_agent/answer_finish.py): it used to run only there.
            checked = await run_answer_checks(
                question, final_answer, (citation_check, verification_mode, verdict, reason), tool_calls_used, ledger,
                lambda text: _run_turn(text, retry_runner), _verify, decide_grounding,
            )
            final_answer = checked["answer"]
            citation_check, verification_mode, verdict, reason = checked["state"]
            attempts += checked["attempts"]
            answer_check = checked["answer_check"]

            support_report: Optional[Dict[str, Any]] = None
            if (
                verdict == GROUNDED
                and settings.enable_support_check
                and self.project_id
                and EVIDENCE_TOOLS & set(tool_calls_used)
            ):
                support_report = _run_support_check(final_answer, self.project_id, settings)
                if support_report and not support_report["passed"] and settings.strict_support:
                    attempts += 1
                    final_answer = await _run_turn(
                        support_retry_prompt(support_report), retry_runner
                    )
                    citation_check, verification_mode = _verify(final_answer)
                    verdict, reason = decide_grounding(
                        final_answer, citation_check, tool_calls_used
                    )
                    support_report = (
                        _run_support_check(final_answer, self.project_id, settings)
                        if verdict == GROUNDED
                        else support_report
                    )
                    if verdict != GROUNDED or not support_report["passed"]:
                        verdict, reason = NEEDS_RETRY, "unsupported_claims"

            rejected_draft: Optional[str] = None
            if verdict == NEEDS_RETRY:  # a status question ("what is going on?") has no span to cite: separate, labelled, never-grounded path
                from src.retrieval.grounding import WORKING_MEMORY
                from src.retrieval.working_memory_answer import working_memory_fallback

                wm_answer = working_memory_fallback(self.project_id, question, reason, settings)
                if wm_answer is not None:
                    final_answer, verdict, reason = wm_answer, WORKING_MEMORY, "working_memory_only"
            if verdict == NEEDS_RETRY:
                verdict = REJECTED
                if settings.strict_grounding:
                    rejected_draft = final_answer
                    salvaged = salvage_answer(final_answer, citation_check) if reason == "invalid_citations" and salvage_enabled(settings) else None
                    if salvaged and _verify(salvaged)[0].passed:
                        final_answer, verdict, reason = salvaged, PARTIAL, "invalid_citations_removed"
                    else:
                        final_answer = abstention_answer(reason, citation_check, ledger, question)

            if self.project_id:  # the system keeps the notebook: an abstained question becomes an open_question note
                from src.ingestion.auto_memory import note_turn_outcome

                note_turn_outcome(self.project_id, question, verdict, reason, list(ledger.searches), settings)

            try:
                prov, mod = get_provider_registry().resolve_llm_model(
                    provider_name=self.provider_name, model_name=self.model_name, fast=False
                )
            except Exception:
                prov = self.provider_name or "default"
                mod = self.model_name or "default"
            final_answer, run_info = finish_answer(
                final_answer, ledger=ledger, provider=prov, model=mod, mode=resolved_mode,
                project_id=self.project_id, settings=settings,
            )
            total_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
            prompt_tokens_est = session_tokens_after + estimate_tokens(prompt_text)
            completion_tokens_est = estimate_tokens(final_answer)

            result = {
                "session_id": self.session_id,
                "project_id": self.project_id,
                "turn_no": turn_no,
                "question": question,
                "answer": final_answer,
                "run_info": run_info,
                "answer_check": answer_check,
                "agent_mode": resolved_mode,
                "agents_invoked": agents_invoked,
                "grounded": verdict == GROUNDED,
                "working_memory": verdict == "working_memory",
                "verdict": verdict,
                "verdict_reason": reason,
                "verification_mode": verification_mode,
                "attempts": attempts,
                "tool_calls": tool_calls_used,
                "citations_valid": citation_check.passed,
                "valid_citations": citation_check.valid_citations,
                "invalid_citations": citation_check.invalid_citations,
                "evidence": summarize_ledger(ledger),
                "searched": list(ledger.searches),
                "support": support_report,
                "rejected_draft": rejected_draft,
                "prompt_tokens_est": prompt_tokens_est,
                "tool_results_cleared": cleared_count,
                "session_summarised": bool(summary_info.get("summarised")),
                "resumed_session": self.resumed,
                "timing_ms": {"total_ms": total_ms},
            }
            self.history.append(
                {
                    "turn_no": turn_no,
                    "question": question,
                    "answer": final_answer,
                    "verdict": verdict,
                    "valid_citations": citation_check.valid_citations,
                    "agent_mode": resolved_mode,
                    "prompt_tokens_est": prompt_tokens_est,
                }
            )
            self._log_chat_turn(
                turn_no=turn_no,
                question=question,
                answer=final_answer,
                verdict=verdict,
                citations=citation_check.valid_citations,
                prompt_tokens_est=prompt_tokens_est,
                tool_results_cleared=cleared_count > 0,
            )
            record_query_telemetry(
                project_id=self.project_id,
                question=question,
                agent_mode=resolved_mode,
                provider=prov,
                model_id=mod,
                verdict=verdict,
                cache_hit=False,
                total_ms=total_ms,
                prompt_tokens_est=prompt_tokens_est,
                completion_tokens_est=completion_tokens_est,
                turn_no=turn_no,
                session_id=self.session_id,
                settings=settings,
            )
            return result
        finally:
            clear_ledger()

    def ask(
        self,
        question: str,
        mode_override: Optional[str] = None,
        provider_override: Optional[str] = None,
        model_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        return asyncio.run(
            self.ask_async(
                question=question,
                mode_override=mode_override,
                provider_override=provider_override,
                model_override=model_override,
            )
        )
