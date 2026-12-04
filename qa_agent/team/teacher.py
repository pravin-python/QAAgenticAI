from __future__ import annotations

"""Teacher mode (Agent 10 teaching branch): step-by-step explanations and worked solutions from an ingested reference book."""

from typing import Optional

from google.adk.agents import LlmAgent

from qa_agent.team.specialists import SHARED_CITATION_RULES, _project_context_suffix
from src.mcp_config import with_mcp
from src.providers.registry import get_provider_registry
from src.providers.temperature import factual_generate_config
from src.retrieval.sandbox import SOURCE_DATA_RULE
from src.retrieval.tools import list_projects, query_facts, read_source, search
from src.skill_loader import load_skill

_FALLBACK_TEACHER_INSTRUCTION = (
    "You are the Teacher (Agent 10, teaching mode) of the QAAgenticAI team. "
    "Teach only from ingested reference books using exact page citations."
)
TEACHER_INSTRUCTION = load_skill("book-teacher", fallback=_FALLBACK_TEACHER_INSTRUCTION)


def build_teacher_agent(
    project_id: Optional[str] = None,
    provider_name: Optional[str] = None,
    model_name: Optional[str] = None,
) -> LlmAgent:
    adk_model = get_provider_registry().get_adk_model(provider_name=provider_name, model_name=model_name)
    skill = load_skill("book-teacher", fallback=_FALLBACK_TEACHER_INSTRUCTION + "\n" + SHARED_CITATION_RULES)
    instruction = skill + "\n\n" + SOURCE_DATA_RULE + "\n" + _project_context_suffix(project_id)
    tools, instruction = with_mcp("teacher_agent", [list_projects, search, read_source, query_facts], instruction)
    return LlmAgent(
        name="teacher_agent",
        model=adk_model,
        description=(
            "Agent 10 (Teacher mode): navigates a reference book's outline, reads the exact pages and teaches step by step "
            "with worked solutions, citing the book's pages."
        ),
        instruction=instruction,
        tools=tools,
        output_key="teacher_answer",
        generate_content_config=factual_generate_config(),  # Phase 5A: factual answers at temperature 0.0
    )
