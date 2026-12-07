from __future__ import annotations

"""
Automatic working-memory notes: the system writes them itself, so the notebook is never empty just because the agent forgot to
call `remember`.

Everything here is deterministic (no LLM), best effort (a failure never breaks an ingest, a task update or an answer) and
written with `source='system'`, so people and agents can tell them apart from notes a person wrote. A system note never changes a
note somebody else wrote, and the notes are context, never evidence (see `agent_memory.py`).

What is written, one stable title per subject so a repeat updates the note instead of growing the list:

  * ingest result            `Last ingest: <kind>`       (status)         repo / BRD / book / project: commit, units, frameworks
  * task recorded / updated  `Task <ID>`                 (progress)       status, requirements, test result (`record-task`, test runs, trackers)
  * question that abstained  `Unanswered: <question>`    (open_question)  what was searched; archived again once the same question is answered with evidence
  * concept approved / stale `Concept: <title>`          (note)           who approved it, or why it went stale

Switch everything off with `AUTO_MEMORY_NOTES=false`.
"""

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from src.config import AppSettings, get_settings

MAX_OPEN_QUESTIONS = 30  # active system open_question notes kept; the oldest are archived
MIN_QUESTION_CHARS = 12


def enabled(settings: Optional[AppSettings] = None) -> bool:
    return bool(getattr(settings or get_settings(), "auto_memory_notes", True))


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _write(project_id: str, title: str, body: str, mem_type: str, settings: AppSettings, conn: Any = None) -> Dict[str, Any]:
    """One system note. Returns {} when switched off and {"error": ...} on failure; never raises."""
    if not enabled(settings):
        return {}
    try:
        from src.ingestion.agent_memory import add_memory

        return add_memory(project_id, title, body, mem_type=mem_type, source="system", author="system", settings=settings, conn=conn)
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


def note_ingest(project_id: str, kind: str, stats: Dict[str, Any], settings: Optional[AppSettings] = None, conn: Any = None) -> Dict[str, Any]:
    """`Last ingest: <kind>`: what the newest published snapshot of this kind contains."""
    settings = settings or get_settings()
    parts: List[str] = [f"{_now()}: {kind} ingest published."]
    for key, label in (("commit_sha", "commit"), ("file", "file"), ("version", "version"), ("units_stored", "units stored"), ("incremental", "incremental")):
        if stats.get(key) not in (None, "", False):
            parts.append(f"{label}: {stats[key]}")
    if stats.get("frameworks"):
        fw = stats["frameworks"]
        names = [str(f.get("framework") or f.get("display") or f) if isinstance(f, dict) else str(f) for f in (fw if isinstance(fw, (list, tuple, set)) else [fw])]
        parts.append("frameworks: " + ", ".join(names))
    glossary = (stats.get("glossary_proposals") or {}).get("proposed_added")
    if glossary:
        parts.append(f"{glossary} glossary term(s) waiting for review (glossary_candidates.md)")
    if conn is None:
        return _write(project_id, f"Last ingest: {kind}", "\n".join(parts), "status", settings)
    if not enabled(settings):
        return {}
    try:  # on the ingest's own connection: a savepoint keeps a failed note from aborting the ingest's transaction
        from src.ingestion.agent_memory import add_memory

        with conn.transaction():
            return add_memory(project_id, f"Last ingest: {kind}", "\n".join(parts), mem_type="status", source="system", author="system", settings=settings, conn=conn)
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


def note_task(project_id: str, task_id: str, title: str, status: str, req_ids: Optional[List[str]] = None,
              test_result: Optional[str] = None, settings: Optional[AppSettings] = None) -> Dict[str, Any]:
    """`Task <ID>`: the latest status of a task the team recorded."""
    settings = settings or get_settings()
    lines = [f"{_now()}: {title}", f"status: {status}"]
    if req_ids:
        lines.append("requirements: " + ", ".join(req_ids))
    if test_result:
        lines.append(f"test result: {test_result}")
    return _write(project_id, f"Task {task_id}", "\n".join(lines), "progress", settings)


def _question_title(question: str) -> str:
    return "Unanswered: " + re.sub(r"\s+", " ", question.strip())[:90]


def _worth_noting(question: str) -> bool:
    from src.ingestion.secrets_gate import scan_text_for_secrets

    q = (question or "").strip()
    return len(q) >= MIN_QUESTION_CHARS and not scan_text_for_secrets(q)  # never copy a pasted secret into the notebook


def note_open_question(project_id: str, question: str, verdict: str, reason: str, searched: Optional[List[str]] = None,
                       settings: Optional[AppSettings] = None) -> Dict[str, Any]:
    """`Unanswered: <question>`: a question the knowledge base could not answer with evidence."""
    settings = settings or get_settings()
    if not enabled(settings) or not _worth_noting(question):
        return {}
    body = [f"{_now()}: the knowledge base could not answer this with evidence ({verdict}: {reason}).", f"question: {question.strip()[:400]}"]
    if searched:
        body.append("searched: " + "; ".join(f'"{q}"' for q in searched[:6]))
    body.append("next: ingest the missing source (repo / BRD) or ask a narrower question; the note is archived when the question gets an evidence-backed answer.")
    out = _write(project_id, _question_title(question), "\n".join(body), "open_question", settings)
    if out and not out.get("error"):
        _trim_open_questions(project_id, settings)
    return out


def resolve_open_question(project_id: str, question: str, settings: Optional[AppSettings] = None) -> bool:
    """Archive the `Unanswered` note of a question that has now been answered with evidence. True when a note was archived."""
    settings = settings or get_settings()
    if not enabled(settings) or not (question or "").strip():
        return False
    try:
        from src.ingestion.agent_memory import _active_rows, _write_wiki
        from src.ingestion.living_memory import _slug
        from src.db.connection import get_connection

        slug = _slug(_question_title(question))[:80]
        with get_connection(settings.database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE agent_memory SET status = 'archived', updated_at = now() WHERE project_id = %s AND slug = %s AND source = 'system' AND status = 'active'",
                    (project_id, slug),
                )
                changed = cur.rowcount > 0
            conn.commit()
            rows = _active_rows(conn, project_id) if changed else []
        if changed:
            _write_wiki(settings, project_id, rows, f"memory: question answered '{slug}' (system)")
        return changed
    except Exception:
        return False


def _trim_open_questions(project_id: str, settings: AppSettings) -> int:
    """Keep the newest MAX_OPEN_QUESTIONS system open_question notes active; archive the rest (rows stay for audit)."""
    try:
        from src.ingestion.agent_memory import _active_rows, _write_wiki
        from src.db.connection import get_connection

        with get_connection(settings.database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE agent_memory SET status = 'archived', updated_at = now()
                    WHERE memory_id IN (
                        SELECT memory_id FROM agent_memory
                        WHERE project_id = %s AND source = 'system' AND mem_type = 'open_question' AND status = 'active'
                        ORDER BY updated_at DESC OFFSET %s
                    )
                    """,
                    (project_id, MAX_OPEN_QUESTIONS),
                )
                trimmed = cur.rowcount
            conn.commit()
            rows = _active_rows(conn, project_id) if trimmed else []
        if trimmed:
            _write_wiki(settings, project_id, rows, f"memory: archive {trimmed} old unanswered question(s) (system)")
        return trimmed
    except Exception:
        return 0


def note_concept(project_id: str, title: str, event: str, detail: str = "", settings: Optional[AppSettings] = None) -> Dict[str, Any]:
    """`Concept: <title>`: a saved concept was approved by a person, or went stale because its cited code changed."""
    settings = settings or get_settings()
    text = f"{_now()}: concept {event}." + (f" {detail.strip()[:500]}" if detail else "")
    if event == "stale":
        text += " Re-check it against source before relying on it."
    return _write(project_id, f"Concept: {title}", text, "note", settings)


def note_turn_outcome(project_id: Optional[str], question: str, verdict: str, reason: str, searched: Optional[List[str]] = None,
                      settings: Optional[AppSettings] = None) -> None:
    """Called once per finished question: an abstained / rejected question becomes an open_question note, an evidence-backed
    answer closes the note of the same question. Status questions (answered from the working memory) are not unanswered ones."""
    if not project_id:
        return
    try:
        settings = settings or get_settings()
        if verdict in ("grounded", "partial"):
            resolve_open_question(project_id, question, settings)
        elif verdict in ("abstained", "rejected", "needs_retry"):
            from src.retrieval.working_memory_answer import is_status_question

            if not is_status_question(question):
                note_open_question(project_id, question, verdict, reason, searched, settings)
    except Exception:
        pass
