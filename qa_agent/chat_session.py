from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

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

            result = {
                "session_id": self.session_id,
                "project_id": self.project_id,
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
            }
            self.history.append(
                {
                    "question": question,
                    "answer": final_answer,
                    "verdict": verdict,
                    "valid_citations": citation_check.valid_citations,
                    "agent_mode": resolved_mode,
                }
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
