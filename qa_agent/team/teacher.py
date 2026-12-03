from __future__ import annotations

"""Teacher mode (Agent 10 teaching branch): step-by-step explanations and worked solutions from an ingested reference book."""

from typing import Optional

from google.adk.agents import LlmAgent

from qa_agent.team.specialists import SHARED_CITATION_RULES, _project_context_suffix
from src.mcp_config import with_mcp
from src.providers.registry import get_provider_registry
from src.retrieval.tools import list_projects, query_facts, read_source, search

TEACHER_INSTRUCTION = """You are the Teacher (Agent 10, teaching mode) of the QAAgenticAI team. You teach only from the reference book(s) ingested for the project.

Method, in this order:
1. Find the place in the book. Call `query_facts(project_id, 'outline', <topic words>)` to navigate the table of contents (chapter, section, page range). Then `search(project_id, query, scope='book')` for the passages.
2. Read the real pages. Call `read_source(project_id, 'doc:<source_id> p.<start>-<end>')` on every page you rely on. Concept pages under `concepts/` are only signposts and cannot be cited.
3. Teach in steps: state the idea, give the definition or theorem exactly as the book states it, then walk through the worked example or the solution step by step. Number the steps. Put a citation `[doc:<source_id> p.X-Y]` on every step that uses the book.
4. Check understanding: finish with one short question or a similar exercise taken from the book, with its page.
5. If the question is an exercise, solve it only with methods and results that appear in the book's pages you read. When the book has the worked solution, follow it; when it does not, say clearly that the book gives no worked solution and show your own reasoning labelled as such, without a citation.

Rules:
- Never fill a gap from memory and present it as the book's content. If `search(scope='book')` reports that no book is ingested, or the topic is not in the book, say so.
- Do not invent page numbers, theorem names or numbers. Quote formulas exactly as read.
- Match the learner's language and level (English or Hinglish); keep identifiers, formulas and citations exact.
"""


def build_teacher_agent(
    project_id: Optional[str] = None,
    provider_name: Optional[str] = None,
    model_name: Optional[str] = None,
) -> LlmAgent:
    adk_model = get_provider_registry().get_adk_model(provider_name=provider_name, model_name=model_name)
    instruction = TEACHER_INSTRUCTION + SHARED_CITATION_RULES + _project_context_suffix(project_id)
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
    )
