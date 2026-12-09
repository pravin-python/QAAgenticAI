from __future__ import annotations

import re
from typing import Optional

from google.adk.agents import LlmAgent, ParallelAgent, SequentialAgent

from qa_agent.team.teacher import build_teacher_agent
from qa_agent.team.specialists import (
    build_ba_agent,
    build_qa_troubleshooter_agent,
    build_synthesizer_agent,
    build_tech_lead_agent,
)
from src.adk_compat import parallel, sequential
from src.config import get_settings
from src.providers.registry import get_provider_registry
from src.providers.temperature import factual_generate_config
from src.retrieval.answer_checks import is_enumeration_question
from src.retrieval.sandbox import SOURCE_DATA_RULE
from src.retrieval.tools import list_projects, query_facts
from src.skill_loader import load_skill


# Deterministic complexity signals for Workflow 2 intent routing (fast path vs parallel fan-out)
_MULTI_DOMAIN_PATTERNS = [
    r"\b(design|architect|architecture|plan|refactor|migrate|migration)\b",
    r"\b(blast\s*radius|impact\s*analysis|what\s+will\s+break|kya\s+break|affected)\b",
    r"\b(audit|contradict|gap|mismatch|compare|drift|vs\.?|versus)\b",
    r"\b(test\s*plan|test\s*cases|edge\s*cases|regression|root\s*cause|troubleshoot|investigate)\b",
    r"\b(brd.*code|code.*brd|requirements?.*implement|implement.*requirements?)\b",
]


# Questions about a reference book are taught by the Teacher agent (Agent 10, teaching mode)
_TEACH_PATTERNS = [
    r"\b(textbook|reference book|from the book|in the book|book mein|kitab)\b",
    r"\b(worked example|worked solution|solve (this|the) exercise|exercise \d|chapter \d+)\b",
    r"\b(teach me|explain step by step|samjhao.*(chapter|theorem|example))\b",
]


_PLANNING_PATTERNS = [
    r"\b(design|architect|architecture|plan|refactor|migrate|migration)\b",
    r"\b(blast\s*radius|impact\s*analysis|what\s+will\s+break|kya\s+break)\b",
    r"\b(test\s*plan|test\s*cases|edge\s*cases|regression)\b",
    r"\b(brd.*code|code.*brd|requirements?.*implement|implement.*requirements?)\b",
]


def classify_query_complexity(question: str) -> str:
    """
    Deterministic intent router for Workflow 2:
    Returns 'teach' for questions about an ingested reference book, 'team' for multi-domain design / audit / blast-radius / QA planning queries,
    or 'single' for fast direct lookups and for count / list questions (exact tools, saving ~3x tokens on simple queries).
    """
    text = (question or "").lower()
    if any(re.search(pat, text) for pat in _TEACH_PATTERNS):
        return "teach"
    if is_enumeration_question(text) and not any(re.search(pat, text) for pat in _PLANNING_PATTERNS):
        return "single"
    hits = sum(1 for pat in _MULTI_DOMAIN_PATTERNS if re.search(pat, text))
    if hits >= 1:
        return "team"
    if len(text.split()) >= 22 and any(w in text for w in ("and", "aur", "both", "dono", "also")):
        return "team"
    return "single"


def _load_project_overview(project_id: Optional[str]) -> str:
    if not project_id:
        return ""
    settings = get_settings()
    overview_file = settings.wiki_dir / project_id / "PROJECT_OVERVIEW.md"
    if not overview_file.exists():
        return ""
    lines = overview_file.read_text(encoding="utf-8", errors="replace").splitlines()[:180]
    return "\n\n## Active Project Overview\n" + "\n".join(lines)


def build_parallel_research_pipeline(
    project_id: Optional[str] = None,
    provider_name: Optional[str] = None,
    model_name: Optional[str] = None,
) -> SequentialAgent:
    """
    Workflow 2 Parallel Fan-Out Pipeline:
      ParallelAgent([BA Agent, Tech Lead Agent, QA Troubleshooter Agent])
        -> Solutions Architect Synthesizer

    Strict context isolation (Phase 5A item 4): each specialist works in its own context window. When one finishes, its
    `after_agent_callback` (qa_agent/team/ledger_handoff.py) replaces its free-text brief in the session state by a structured
    Evidence Ledger JSON of VERIFIED (claim, citation) findings, and the synthesizer is built with `include_contents="none"`:
    it reads only that JSON and the user question, never the specialists' prose, reasoning or chat history. The shared
    per-question evidence ledger (a context variable) stays as it was, so every citation is still verified at the end.
    """
    ba = build_ba_agent(project_id=project_id, provider_name=provider_name, model_name=model_name)
    tech_lead = build_tech_lead_agent(
        project_id=project_id, provider_name=provider_name, model_name=model_name
    )
    qa = build_qa_troubleshooter_agent(
        project_id=project_id, provider_name=provider_name, model_name=model_name
    )
    fanout = parallel(
        name="specialist_parallel_fanout",
        description=(
            "Runs Business Analyst (Agent 8), Tech Lead (Agent 9), and QA Troubleshooter (Agent 10) "
            "concurrently to gather grounded evidence from BRDs, code graphs, and QA lessons."
        ),
        sub_agents=[ba, tech_lead, qa],
    )
    synthesizer = build_synthesizer_agent(
        project_id=project_id, provider_name=provider_name, model_name=model_name
    )
    # a sub-agent of the coordinator: ADK cannot nest a Workflow there yet, so it stays a (quiet) legacy SequentialAgent
    return sequential(
        name="multi_agent_analysis_team",
        description=(
            "End-to-end multi-agent workflow: fans out to BA, Tech Lead, and QA Troubleshooter in "
            "parallel, then synthesizes one citation-verified technical answer or plan."
        ),
        sub_agents=[fanout, synthesizer],
    )


def build_coordinator_agent(
    single_agent: LlmAgent,
    project_id: Optional[str] = None,
    provider_name: Optional[str] = None,
    model_name: Optional[str] = None,
) -> LlmAgent:
    """
    Agent 7 — Project Coordinator & PM Agent (Root Agent for `adk web .`).
    Routes simple lookups to `qa_knowledge_agent` (fast path) and complex multi-domain
    design, BRD-vs-code audit, blast-radius, or QA planning queries to `multi_agent_analysis_team`.
    """
    adk_model = get_provider_registry().get_adk_model(
        provider_name=provider_name, model_name=model_name
    )
    team_pipeline = build_parallel_research_pipeline(
        project_id=project_id,
        provider_name=provider_name,
        model_name=model_name,
    )
    coordinator_skill = load_skill(
        "qa-coordinator",
        fallback=(
            "You are Agent 7 (Project Coordinator & PM Agent) for QAAgenticAI. "
            "Route simple lookups to `qa_knowledge_agent`, complex multi-domain requests to "
            "`multi_agent_analysis_team`, and reference-book questions to `teacher_agent`."
        ),
    )
    instruction = coordinator_skill + "\n\n" + SOURCE_DATA_RULE + _load_project_overview(project_id)
    if project_id:
        instruction += f"\n\nDefault active `project_id`: `{project_id}`."

    return LlmAgent(
        name="qa_coordinator_agent",
        model=adk_model,
        description=(
            "Agent 7 (Project Coordinator & PM): routes simple queries to the fast Q&A agent "
            "and complex design/audit/QA queries to the parallel multi-agent specialist team."
        ),
        instruction=instruction,
        tools=[list_projects, query_facts],
        generate_content_config=factual_generate_config(),
        sub_agents=[
            single_agent,
            team_pipeline,
            build_teacher_agent(project_id=project_id, provider_name=provider_name, model_name=model_name),
        ],
    )
