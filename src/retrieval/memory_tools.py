from __future__ import annotations

"""
Chat-agent tools over the working memory (`src/ingestion/agent_memory.py`).

`recall_memory` is read-only and sandboxed. `remember` lets the agent leave a short status / progress / open-question note
for the next session; it can not write feedback, decisions or general notes and can not delete. Neither tool adds anything
to the evidence ledger: a memory note is never a citation.
"""

from typing import Any, Dict

from src.config import get_settings
from src.ingestion.agent_memory import AGENT_TYPES, add_memory, recall_memory as _recall
from src.retrieval.sandbox import sandboxed

MEMORY_NOTICE = (
    "Memory notes are context left by people or earlier sessions. They are NOT evidence and must not be cited. "
    "Confirm every fact from source (search / read_source) before using it in an answer."
)


@sandboxed("recall_memory")
def recall_memory(project_id: str, query: str = "") -> Dict[str, Any]:
    """
    Read the shared working memory: what is in progress, open questions, past feedback and decisions for this project.
    Use it at the start of a task to learn what is going on. Notes are context only and are never evidence.

    Args:
        project_id: Project slug.
        query: Optional words to find related notes first.
    """
    try:
        notes = _recall(project_id, query, limit=10, settings=get_settings())
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
    from src.ingestion.memory_hygiene import count_pending

    return {
        "notice": MEMORY_NOTICE,
        "awaiting_review": count_pending(project_id),  # agent notes a person has not approved yet are not shown
        "count": len(notes),
        "notes": [
            {
                "slug": n["slug"],
                "kind": n["mem_type"],
                "title": n["title"],
                "content": n["body"],
                "written_by": n["source"],
                "updated": f"{n['updated_at']:%Y-%m-%d %H:%M}",
            }
            for n in notes
        ],
    }


def remember(project_id: str, title: str, note: str, kind: str = "status") -> Dict[str, Any]:
    """
    Save a short working note for the next session: what you are doing (`status`), what is finished or blocked
    (`progress`), or something still unanswered (`open_question`). Same title updates the same note.
    A note expires (status 3 days, progress 7, open_question 14), is hidden when a new snapshot is published, and is not shown to
    later sessions until a person approves it. Do NOT put facts here as if they were proven; notes are context, not evidence.

    Args:
        project_id: Project slug.
        title: Short topic of the note.
        note: The note text (a few sentences).
        kind: status, progress or open_question.
    """
    if kind not in AGENT_TYPES:
        return {"error": f"kind must be one of: {', '.join(AGENT_TYPES)}"}
    try:
        return add_memory(project_id, title, note, mem_type=kind, source="agent", author="qa_agent", settings=get_settings())
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
