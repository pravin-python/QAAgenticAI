from __future__ import annotations

"""
Hygiene for the shared agent working memory (review item 7: the poisoning path).

A note an agent writes comes back into the next sessions' context, so a wrong, stale or planted note would keep steering
answers. These rules keep that path small and reversible (they sit on top of `agent_memory.py`, which stays the only writer):

* EXPIRY. Every agent note gets `expires_at` (status 3 days, progress 7, open_question 14; `MEMORY_AGENT_TTL_DAYS_<TYPE>`
  overrides). An expired note is never recalled or injected, and `sweep_memory` archives it. A person may give any note a
  `ttl_days`.
* REVIEW QUEUE. An agent note starts as `review_status = 'pending'`. Pending notes are NOT recalled, NOT injected into the
  prompt and NOT mirrored to the wiki `memory/` folder until a person runs `approve_memory`. Changing an approved agent note
  puts it back in the queue. `MEMORY_AGENT_NOTES_NEED_REVIEW=false` is the explicit opt-out (notes are still expiring and
  linked to a snapshot).
* SNAPSHOT / COMMIT LINK. Every note records the snapshot and repository commit it was written against. An agent `status` or
  `progress` note from an older snapshot describes code that has since changed, so it is hidden as soon as a new snapshot is
  published.
* DEDUPE. An agent note with the same text, or near the same text (cosine >= 0.85, the lesson-gate similarity), as an active
  note of the same type updates that note instead of adding another, so a loop cannot flood the notebook.
"""

import os
from typing import Any, Dict, List, Optional, Tuple

from src.config import AppSettings, get_settings
from src.db.connection import get_connection
from src.ingestion.lesson_gate import DEFAULT_DEDUP_COSINE, text_similarity

AGENT_TTL_DAYS = {"status": 3, "progress": 7, "open_question": 14}
PENDING, APPROVED, REJECTED = "pending", "approved", "rejected"

# What a recalled / injected / mirrored note must satisfy. Plain SQL so every reader (list, recall, prompt context, wiki
# mirror) applies the same rule. `agent_memory` is the table name in the query it is appended to.
VISIBLE_SQL = (
    "review_status = 'approved' AND (expires_at IS NULL OR expires_at > now()) "
    "AND NOT (source = 'agent' AND mem_type IN ('status','progress') AND snapshot_id IS NOT NULL "
    "AND snapshot_id < COALESCE((SELECT p.active_snapshot_id FROM projects p WHERE p.project_id = agent_memory.project_id), 0))"
)


def agent_ttl_days(mem_type: str, settings: Any = None) -> int:
    raw = getattr(settings, f"memory_agent_ttl_days_{mem_type}", None) or os.environ.get(f"MEMORY_AGENT_TTL_DAYS_{mem_type.upper()}")
    try:
        return max(1, int(raw)) if raw else AGENT_TTL_DAYS.get(mem_type, 7)
    except (TypeError, ValueError):
        return AGENT_TTL_DAYS.get(mem_type, 7)


def review_required(settings: Any = None) -> bool:
    raw = getattr(settings, "memory_agent_notes_need_review", None)
    if raw is None:
        raw = os.environ.get("MEMORY_AGENT_NOTES_NEED_REVIEW", "true")
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def snapshot_link(conn: Any, project_id: str) -> Tuple[Optional[int], Optional[str]]:
    """The active snapshot and the repository commit it was built from (None when the project has none yet)."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT p.active_snapshot_id AS sid, s.stats_json->>'commit_sha' AS sha FROM projects p "
            "LEFT JOIN snapshots s ON s.snapshot_id = p.active_snapshot_id WHERE p.project_id = %s", (project_id,))
        row = cur.fetchone()
    if not row or not row["sid"]:
        return None, None
    return int(row["sid"]), row["sha"]


def find_duplicate(conn: Any, project_id: str, mem_type: str, body: str, source: str, threshold: float = DEFAULT_DEDUP_COSINE) -> Optional[str]:
    """Slug of an active note of the same type and source with the same or nearly the same text, else None."""
    norm = " ".join((body or "").lower().split())
    with conn.cursor() as cur:
        cur.execute(
            "SELECT slug, body FROM agent_memory WHERE project_id = %s AND status = 'active' AND source = %s AND mem_type = %s "
            "ORDER BY updated_at DESC LIMIT 100", (project_id, source, mem_type))
        rows = cur.fetchall()
    best, best_score = None, 0.0
    for r in rows:
        if " ".join((r["body"] or "").lower().split()) == norm:
            return r["slug"]
        score = text_similarity(body, r["body"])
        if score >= threshold and score > best_score:
            best, best_score = r["slug"], score
    return best


def stamp(conn: Any, project_id: str, slug: str, *, source: str, mem_type: str, ttl_days: Optional[int] = None, settings: Any = None) -> Dict[str, Any]:
    """After a note was written (same transaction): expiry, review state and the snapshot/commit link."""
    sid, sha = snapshot_link(conn, project_id)
    if source == "agent":
        days = ttl_days or agent_ttl_days(mem_type, settings)
        review = PENDING if review_required(settings) else APPROVED
    else:
        days = ttl_days  # people and the system: no expiry unless asked for one
        review = APPROVED
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE agent_memory SET review_status = %s, reviewed_by = NULL, reviewed_at = NULL, snapshot_id = %s, commit_sha = %s, "
            "expires_at = CASE WHEN %s::int IS NULL THEN NULL ELSE now() + make_interval(days => %s::int) END "
            "WHERE project_id = %s AND slug = %s RETURNING expires_at", (review, sid, sha, days, days, project_id, slug))
        row = cur.fetchone()
    return {"review_status": review, "expires_at": row["expires_at"].isoformat(timespec="seconds") if row and row["expires_at"] else None,
            "snapshot_id": sid, "commit_sha": sha}


def _mirror(settings: AppSettings, conn: Any, project_id: str, message: str) -> None:
    from src.ingestion.agent_memory import _active_rows, _write_wiki

    _write_wiki(settings, project_id, _active_rows(conn, project_id), message)


def review_queue(project_id: str, settings: Optional[AppSettings] = None) -> List[Dict[str, Any]]:
    """Agent notes waiting for a person (newest first), not yet expired."""
    settings = settings or get_settings()
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT slug, mem_type, title, body, author, session_id, snapshot_id, commit_sha, expires_at, updated_at FROM agent_memory "
                "WHERE project_id = %s AND status = 'active' AND review_status = 'pending' AND (expires_at IS NULL OR expires_at > now()) "
                "ORDER BY updated_at DESC", (project_id,))
            return [dict(r) for r in cur.fetchall()]


def count_pending(project_id: str, settings: Optional[AppSettings] = None) -> int:
    try:
        return len(review_queue(project_id, settings))
    except Exception:
        return 0


def approve_memory(project_id: str, slug: str, by: str, settings: Optional[AppSettings] = None) -> Dict[str, Any]:
    """A person accepts a pending agent note. The expiry restarts from now (approval does not make it permanent)."""
    settings = settings or get_settings()
    if not (by or "").strip():
        raise ValueError("--by (person's name) is required.")
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT mem_type FROM agent_memory WHERE project_id = %s AND slug = %s AND status = 'active' AND review_status = 'pending'",
                        (project_id, slug))
            row = cur.fetchone()
            if not row:
                raise KeyError(f"No pending note '{slug}' in project '{project_id}'.")
            days = agent_ttl_days(row["mem_type"], settings)
            cur.execute(
                "UPDATE agent_memory SET review_status = 'approved', reviewed_by = %s, reviewed_at = now(), "
                "expires_at = CASE WHEN source = 'agent' THEN now() + make_interval(days => %s::int) ELSE expires_at END "
                "WHERE project_id = %s AND slug = %s", (by.strip(), days, project_id, slug))
        conn.commit()
        _mirror(settings, conn, project_id, f"memory: approve '{slug}' ({by.strip()})")
    return {"slug": slug, "review_status": APPROVED, "reviewed_by": by.strip(), "expires_in_days": days}


def reject_memory(project_id: str, slug: str, by: str, reason: str = "", settings: Optional[AppSettings] = None) -> Dict[str, Any]:
    """A person turns a pending agent note down: it is archived (the row stays for audit) and never recalled."""
    settings = settings or get_settings()
    if not (by or "").strip():
        raise ValueError("--by (person's name) is required.")
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE agent_memory SET review_status = 'rejected', status = 'archived', reviewed_by = %s, reviewed_at = now(), updated_at = now() "
                "WHERE project_id = %s AND slug = %s AND status = 'active' AND review_status = 'pending'", (by.strip(), project_id, slug))
            if cur.rowcount == 0:
                raise KeyError(f"No pending note '{slug}' in project '{project_id}'.")
        conn.commit()
        _mirror(settings, conn, project_id, f"memory: reject '{slug}' ({by.strip()})")
    return {"slug": slug, "review_status": REJECTED, "reviewed_by": by.strip(), "reason": reason}


def sweep_memory(project_id: str, settings: Optional[AppSettings] = None) -> Dict[str, Any]:
    """Archive what is no longer visible: expired notes, and agent status/progress notes of an older snapshot. Never raises
    (it runs after every ingest). Notes that are only waiting for review are left alone until they expire."""
    settings = settings or get_settings()
    try:
        with get_connection(settings.database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE agent_memory SET status = 'archived', updated_at = now() WHERE project_id = %s AND status = 'active' AND ("
                    "(expires_at IS NOT NULL AND expires_at <= now()) OR "
                    "(source = 'agent' AND mem_type IN ('status','progress') AND snapshot_id IS NOT NULL "
                    "AND snapshot_id < COALESCE((SELECT p.active_snapshot_id FROM projects p WHERE p.project_id = agent_memory.project_id), 0))) "
                    "RETURNING slug, mem_type, expires_at <= now() AS expired", (project_id,))
                rows = cur.fetchall()
            conn.commit()
            if rows:
                _mirror(settings, conn, project_id, f"memory: archive {len(rows)} expired or outdated note(s)")
        return {"archived": len(rows), "expired": sum(1 for r in rows if r["expired"]), "outdated": sum(1 for r in rows if not r["expired"]),
                "slugs": [r["slug"] for r in rows][:20]}
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
