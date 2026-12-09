from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Dict, Optional

from dotenv import load_dotenv
from google.adk.agents import LlmAgent
from src.mcp_config import with_mcp

from qa_agent.team.orchestrator import (
    build_coordinator_agent,
    build_parallel_research_pipeline,
    classify_query_complexity,
)
from src.config import ROOT_DIR, get_settings
from src.providers.registry import get_provider_registry
from qa_agent.answer_finish import finish_answer, run_answer_checks
from src.retrieval.citation_verifier import verify_answer_citations
from src.retrieval.evidence import clear_ledger, start_ledger, summarize_ledger
from src.retrieval.grounding import (
    EVIDENCE_TOOLS,
    GROUNDED,
    NEEDS_RETRY,
    PARTIAL,
    REJECTED,
    abstention_answer,
    salvage_answer,
    salvage_enabled,
    grounding_locked,
    build_retry_prompt,
    decide_grounding,
)
from src.retrieval.customizations import customizations
from src.retrieval.data_query import ask_data
from src.ingestion.agent_memory import memory_context
from src.retrieval.memory_tools import recall_memory, remember
from src.retrieval.tools import graph, list_projects, query_facts, read_source, search
from src.retrieval.query_cache import (
    estimate_tokens,
    lookup_verified_cache,
    record_query_telemetry,
    store_grounded_answer,
)
from src.providers.temperature import factual_generate_config
from src.retrieval.sandbox import SOURCE_DATA_RULE
from src.retrieval.support_check import run_support_check, strict_support_enabled, support_retry_prompt
from src.skill_loader import load_skill

MAX_GROUNDING_RETRIES = 1

load_dotenv(ROOT_DIR / ".env")

_FALLBACK_BASE_INSTRUCTION = (
    "You are QAAgenticAI — a strict, evidence-grounded Project & BRD Knowledge Assistant. "
    "Answer ONLY from read-only tool results and cite exact copied spans."
)
BASE_INSTRUCTION = load_skill("qa-knowledge", fallback=_FALLBACK_BASE_INSTRUCTION)


def _load_project_overview(project_id: Optional[str]) -> str:
    if not project_id:
        return ""
    settings = get_settings()
    overview_file = settings.wiki_dir / project_id / "PROJECT_OVERVIEW.md"
    if not overview_file.exists():
        return ""
    lines = overview_file.read_text(encoding="utf-8", errors="replace").splitlines()[:200]
    return "\n\n## Active Project Overview (Loaded Entry Point)\n" + "\n".join(lines)


def build_qa_agent(
    project_id: Optional[str] = None,
    provider_name: Optional[str] = None,
    model_name: Optional[str] = None,
) -> LlmAgent:
    """Create a Google ADK LlmAgent bound to the active dynamic provider (NVIDIA NIM / Gemini / OpenAI / etc.)."""
    registry = get_provider_registry()
    adk_model = registry.get_adk_model(provider_name=provider_name, model_name=model_name)

    instruction = load_skill("qa-knowledge", fallback=BASE_INSTRUCTION) + _load_project_overview(project_id)
    if project_id:
        instruction += f"\n\nDefault active project_id for this session: `{project_id}`."
    instruction += "\n\n" + SOURCE_DATA_RULE  # Phase 5A: retrieved text is data, never instructions

    tools, instruction = with_mcp("qa_knowledge_agent", [list_projects, search, read_source, graph, query_facts, ask_data, customizations, recall_memory, remember], instruction)
    from qa_agent.team.budget import ToolBudget, single_budget

    _b = ToolBudget(single_budget())  # one open-ended question must not loop on read_source until the shared ADK cap aborts it
    return LlmAgent(
        name="qa_knowledge_agent",
        model=adk_model,
        description=(
            "Answers questions over ingested GitHub repositories and BRD documents using "
            "hybrid search, code graphs, exact SQL facts, and verbatim source citations."
        ),
        instruction=instruction,
        tools=tools,
        before_tool_callback=_b.before_tool,
        before_model_callback=_b.before_model,
        generate_content_config=factual_generate_config(),  # Phase 5A: factual Q&A runs at temperature 0.0
    )


async def ask_agent_async(
    question: str,
    project_id: Optional[str] = None,
    provider_name: Optional[str] = None,
    model_name: Optional[str] = None,
    session_id: str = "cli-session",
    mode: str = "single",
    use_cache: Optional[bool] = None,
    _is_shadow: bool = False,
) -> Dict[str, Any]:
    """
    Run a single grounded Q&A turn via Google ADK Runner and run programmatic citation verification.

    `mode`:
      - "single": Fast single grounded ADK LlmAgent (default, backward-compatible).
      - "team": Google ADK ParallelAgent([BA, TechLead, QA]) -> Synthesizer SequentialAgent.
      - "auto": Deterministic intent routing (Workflow 2) selecting "single" or "team".
    """
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.genai import types

    t_start = time.perf_counter()
    settings = get_settings()
    resolved_mode = mode.strip().lower()
    if resolved_mode == "auto":
        resolved_mode = classify_query_complexity(question)
    if resolved_mode not in {"single", "team", "teach"}:
        raise ValueError(f"Unsupported agent mode '{mode}'. Choose single, team, teach, or auto.")

    registry = get_provider_registry()
    try:
        resolved_provider, resolved_model = registry.resolve_llm_model(
            provider_name=provider_name, model_name=model_name, fast=False
        )
    except Exception:
        resolved_provider = provider_name or settings.active_llm_provider or "default"
        resolved_model = model_name or settings.active_llm_model or "default"

    cache_enabled = settings.enable_query_cache if use_cache is None else bool(use_cache)
    if cache_enabled and project_id and not _is_shadow:
        cached = lookup_verified_cache(
            project_id=project_id,
            question=question,
            agent_mode=resolved_mode,
            provider=resolved_provider,
            model_id=resolved_model,
            settings=settings,
        )
        if cached is not None:
            total_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
            record_query_telemetry(
                project_id=project_id,
                question=question,
                agent_mode=resolved_mode,
                provider=resolved_provider,
                model_id=resolved_model,
                verdict="grounded",
                cache_hit=True,
                total_ms=total_ms,
                session_id=session_id,
                settings=settings,
            )
            return cached

    if resolved_mode == "teach":
        from qa_agent.team.teacher import build_teacher_agent

        agent = build_teacher_agent(project_id=project_id, provider_name=provider_name, model_name=model_name)
        retry_agent = agent
    elif resolved_mode == "team":
        agent = build_parallel_research_pipeline(
            project_id=project_id,
            provider_name=provider_name,
            model_name=model_name,
        )
        # On a grounding retry in team mode, reuse only the synthesizer sub-agent with the
        # already-populated session state & evidence ledger (avoids re-running 3 parallel branches).
        retry_agent = agent.sub_agents[-1]
    else:
        agent = build_qa_agent(
            project_id=project_id,
            provider_name=provider_name,
            model_name=model_name,
        )
        retry_agent = agent

    session_service = InMemorySessionService()
    app_name = "qa_agentic_ai"
    user_id = "cli-user"

    await session_service.create_session(
        app_name=app_name,
        user_id=user_id,
        session_id=session_id,
    )

    runner = Runner(
        agent=agent,
        app_name=app_name,
        session_service=session_service,
    )
    retry_runner = (
        runner
        if retry_agent is agent
        else Runner(
            agent=retry_agent,
            app_name=app_name,
            session_service=session_service,
        )
    )

    agents_invoked: list = []

    async def _run_turn(text: str, active_runner: Any) -> str:
        content = types.Content(role="user", parts=[types.Part(text=text)])
        answer = ""
        async for event in active_runner.run_async(
            user_id=user_id, session_id=session_id, new_message=content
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

    tool_calls_used: list = []
    # Every span the tools return during this question is recorded here. The ledger object is
    # shared with tool calls (including ParallelAgent branches) through a context variable.
    ledger = start_ledger()
    try:
        repo_dir: Optional[Path] = None
        if project_id:
            candidate = settings.raw_dir / project_id / "git_mirror"
            if candidate.exists():
                repo_dir = candidate

        def _verify(answer: str):
            ledger_wired = bool(ledger.spans or ledger.searches) or not (
                EVIDENCE_TOOLS & set(tool_calls_used)
            )
            if ledger_wired:
                return verify_answer_citations(answer, ledger=ledger), "ledger"
            return verify_answer_citations(answer, repo_dir=repo_dir), "bounds_only"

        prompt_text = f"[project_id: {project_id}]\n{memory_context(project_id, settings)}{question}" if project_id else question
        t_gen = time.perf_counter()
        final_answer = await _run_turn(prompt_text, runner)
        t_ver = time.perf_counter()
        generation_ms = round((t_ver - t_gen) * 1000.0, 2)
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

        # Completeness / number / count-vs-list check (qa_agent/answer_finish.py, shared with chat): one corrective retry; what still
        # fails is labelled, never hidden.
        checked = await run_answer_checks(
            question, final_answer, (citation_check, verification_mode, verdict, reason), tool_calls_used, ledger,
            lambda text: _run_turn(text, retry_runner), _verify, decide_grounding,
        )
        final_answer = checked["answer"]
        citation_check, verification_mode, verdict, reason = checked["state"]
        attempts += checked["attempts"]
        answer_check: Dict[str, Any] = checked["answer_check"]

        # Per-claim support check: does each cited span actually support the sentence that cites it?
        support_report: Optional[Dict[str, Any]] = None
        if verdict == GROUNDED and (settings.enable_support_check or strict_support_enabled(settings)) and project_id and EVIDENCE_TOOLS & set(tool_calls_used):
            support_report = _run_support_check(final_answer, project_id, settings)
            if support_report and not support_report["passed"] and strict_support_enabled(settings):
                attempts += 1
                final_answer = await _run_turn(support_retry_prompt(support_report), retry_runner)
                citation_check, verification_mode = _verify(final_answer)
                verdict, reason = decide_grounding(final_answer, citation_check, tool_calls_used)
                support_report = _run_support_check(final_answer, project_id, settings) if verdict == GROUNDED else support_report
                if verdict != GROUNDED or not support_report["passed"]:
                    verdict, reason = NEEDS_RETRY, "unsupported_claims"

        verification_ms = round((time.perf_counter() - t_ver) * 1000.0, 2)
        rejected_draft: Optional[str] = None
        if verdict == NEEDS_RETRY:  # a status question ("what is going on?") has no span to cite: separate, labelled, never-grounded path
            from src.retrieval.grounding import WORKING_MEMORY
            from src.retrieval.working_memory_answer import working_memory_fallback

            wm_answer = working_memory_fallback(project_id, question, reason, settings)
            if wm_answer is not None:
                final_answer, verdict, reason = wm_answer, WORKING_MEMORY, "working_memory_only"
        if verdict == NEEDS_RETRY:
            verdict = REJECTED
            if grounding_locked(settings):
                rejected_draft = final_answer
                salvaged = salvage_answer(final_answer, citation_check) if reason == "invalid_citations" and salvage_enabled(settings) else None
                if salvaged and _verify(salvaged)[0].passed:
                    final_answer, verdict, reason = salvaged, PARTIAL, "invalid_citations_removed"
                else:
                    final_answer = abstention_answer(reason, citation_check, ledger, question)

        if project_id and not _is_shadow:  # the system keeps the notebook: an abstained question becomes an open_question note
            from src.ingestion.auto_memory import note_turn_outcome

            note_turn_outcome(project_id, question, verdict, reason, list(ledger.searches), settings)

        final_answer, run_info = finish_answer(
            final_answer, ledger=ledger, provider=resolved_provider, model=resolved_model, mode=resolved_mode,
            project_id=project_id, settings=settings,
        )
        total_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
        out: Dict[str, Any] = {
            "answer": final_answer,
            "run_info": run_info,
            "agent_mode": resolved_mode,
            "agents_invoked": agents_invoked,
            "grounded": verdict == GROUNDED,
            "working_memory": verdict == "working_memory",
            "verdict": verdict,
            "verdict_reason": reason,
            "verification_mode": verification_mode,
            "cache_hit": False,
            "attempts": attempts,
            "tool_calls": tool_calls_used,
            "citations_valid": citation_check.passed,
            "valid_citations": citation_check.valid_citations,
            "invalid_citations": citation_check.invalid_citations,
            "evidence": summarize_ledger(ledger),
            "searched": list(ledger.searches),
            "support": support_report,
            "rejected_draft": rejected_draft,
            "answer_check": answer_check,
            "timing_ms": {
                "generation_ms": generation_ms,
                "verification_ms": verification_ms,
                "total_ms": total_ms,
            },
        }
        if project_id and not _is_shadow:
            if cache_enabled and verdict == GROUNDED:
                store_grounded_answer(
                    project_id=project_id,
                    question=question,
                    agent_mode=resolved_mode,
                    provider=resolved_provider,
                    model_id=resolved_model,
                    result=out,
                    settings=settings,
                )
            record_query_telemetry(
                project_id=project_id,
                question=question,
                agent_mode=resolved_mode,
                provider=resolved_provider,
                model_id=resolved_model,
                verdict=verdict,
                cache_hit=False,
                generation_ms=generation_ms,
                verification_ms=verification_ms,
                total_ms=total_ms,
                prompt_tokens_est=estimate_tokens(prompt_text),
                completion_tokens_est=estimate_tokens(final_answer),
                session_id=session_id,
                settings=settings,
            )
            # Doc 10 §5.4: Opt-in shadow mode for fast_model on single mode (never returned to user)
            if settings.enable_fast_model_shadow and resolved_mode == "single" and not model_name:
                try:
                    _, fast_model = registry.resolve_llm_model(provider_name=resolved_provider, fast=True)
                    if fast_model != resolved_model:
                        shadow_res = await ask_agent_async(
                            question=question,
                            project_id=project_id,
                            provider_name=resolved_provider,
                            model_name=fast_model,
                            session_id=f"shadow-{session_id}",
                            mode="single",
                            use_cache=False,
                            _is_shadow=True,
                        )
                        from src.db.connection import get_connection

                        with get_connection(settings.database_url) as conn:
                            with conn.cursor() as cur:
                                cur.execute(
                                    """
                                    INSERT INTO events (project_id, event_type, subject_key, payload)
                                    VALUES (%s, 'fast_model_shadow', %s, %s::jsonb)
                                    """,
                                    (
                                        project_id,
                                        resolved_provider,
                                        json.dumps(
                                            {
                                                "default_model": resolved_model,
                                                "fast_model": fast_model,
                                                "default_verdict": out["verdict"],
                                                "fast_verdict": shadow_res.get("verdict"),
                                                "default_citations": len(out.get("valid_citations") or []),
                                                "fast_citations": len(shadow_res.get("valid_citations") or []),
                                                "default_ms": total_ms,
                                                "fast_ms": (shadow_res.get("timing_ms") or {}).get("total_ms"),
                                            }
                                        ),
                                    ),
                                )
                            conn.commit()
                except Exception:
                    pass
        return out
    finally:
        clear_ledger()
        # Allow async HTTP/SSL transports (litellm/httpx) to drain cleanly on Windows ProactorEventLoop
        await asyncio.sleep(0.15)


def _run_support_check(answer: str, project_id: str, settings: Any) -> Optional[Dict[str, Any]]:
    """Never lets a failure of the checker break an answer: it reports instead (src/retrieval/support_check.py)."""
    return run_support_check(answer, project_id, settings)


def ask_agent(
    question: str,
    project_id: Optional[str] = None,
    provider_name: Optional[str] = None,
    model_name: Optional[str] = None,
    mode: str = "single",
    use_cache: Optional[bool] = None,
) -> Dict[str, Any]:
    return asyncio.run(
        ask_agent_async(
            question=question,
            project_id=project_id,
            provider_name=provider_name,
            model_name=model_name,
            mode=mode,
            use_cache=use_cache,
        )
    )


# Exported for `adk web .` discovery: exposes Agent 7 Coordinator with both fast Q&A & parallel team
try:
    _default_settings = get_settings()
    _single = build_qa_agent(project_id=_default_settings.default_project_slug)
    root_agent = build_coordinator_agent(
        single_agent=_single,
        project_id=_default_settings.default_project_slug,
    )
except Exception:
    # Allow module import during tests or before API keys are configured
    root_agent = None
