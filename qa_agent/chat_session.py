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
from qa_agent.team.orchestrator import (
    build_parallel_research_pipeline,
    classify_query_complexity,
)
from src.config import get_settings
from src.db.connection import get_connection
from src.providers.registry import get_provider_registry
from src.retrieval.citation_verifier import verify_answer_citations
from src.retrieval.evidence import clear_ledger, start_ledger, summarize_ledger
from src.retrieval.grounding import (
    EVIDENCE_TOOLS,
    GROUNDED,
    NEEDS_RETRY,
    REJECTED,
    abstention_answer,
    build_retry_prompt,
    decide_grounding,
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
        turn_no = len(self.history) + 1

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

            prompt_text = f"[project_id: {self.project_id}]\n{question}"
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
            if verdict == NEEDS_RETRY:
                verdict = REJECTED
                if settings.strict_grounding:
                    rejected_draft = final_answer
                    final_answer = abstention_answer(reason, citation_check, ledger)

            total_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
            prompt_tokens_est = session_tokens_after + estimate_tokens(prompt_text)
            completion_tokens_est = estimate_tokens(final_answer)

            result = {
                "session_id": self.session_id,
                "project_id": self.project_id,
                "turn_no": turn_no,
                "question": question,
                "answer": final_answer,
                "agent_mode": resolved_mode,
                "agents_invoked": agents_invoked,
                "grounded": verdict == GROUNDED,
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
            try:
                reg = get_provider_registry()
                prov, mod = reg.resolve_llm_model(
                    provider_name=self.provider_name, model_name=self.model_name, fast=False
                )
            except Exception:
                prov = self.provider_name or "default"
                mod = self.model_name or "default"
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
