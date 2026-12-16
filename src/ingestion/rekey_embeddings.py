from __future__ import annotations

"""
One-off: move stored code vectors to the cache keys of the new embed text, without calling the embedding provider.

Code units are now embedded without the line range in their header (`embed_text.strip_line_range`). The vectors already in
`unit_embeddings` were written under the hash of the OLD text, so the first sync after that change would miss the cache for
every code unit and re-embed the whole repository. This rewrites only `unit_embeddings.content_sha256` from the old key to
the new key; the vector, the unit, its `indexed_text` and its `line_start`/`line_end` are not touched.

A row is moved only when its stored key equals the old key computed from the unit's text in the project's active snapshot,
so a vector of other text (a changed unit, a reduced retry text, a row already written under the new key) is left alone.
The kept vector was computed from the header WITH its line range: a negligible difference, and the vector is replaced
the next time that unit's code changes.
"""

from typing import Any, Dict, List, Optional

from src.config import AppSettings, get_settings
from src.db.repository import KnowledgeRepository
from src.ingestion.embed_text import CODE_UNIT_TYPES, embed_key, legacy_plan_embed_text, plan_embed_text

# a sync whose heartbeat is younger than this is treated as still running
RUNNING_HEARTBEAT_MINUTES = 10


def _running_sync(conn: Any, project_id: str) -> Optional[Dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT snapshot_id, kind, heartbeat_at FROM ingest_runs
            WHERE project_id = %s AND state = 'running'
              AND heartbeat_at > now() - make_interval(mins => %s)
            ORDER BY snapshot_id DESC LIMIT 1
            """,
            (project_id, RUNNING_HEARTBEAT_MINUTES),
        )
        return cur.fetchone()


def rekey_project(conn: Any, repo: KnowledgeRepository, project_id: str, dry_run: bool = False) -> Dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute("SELECT active_snapshot_id FROM projects WHERE project_id = %s", (project_id,))
        row = cur.fetchone()
    snapshot_id = row and row["active_snapshot_id"]
    if not snapshot_id:
        return {"project_id": project_id, "skipped": "no active snapshot"}

    units = [u for u in repo.get_snapshot_units(conn, project_id, snapshot_id) if u.get("unit_type") in CODE_UNIT_TYPES]
    uids: List[str] = []
    olds: List[str] = []
    news: List[str] = []
    for u in units:
        old_key = embed_key(legacy_plan_embed_text(u).text)
        new_key = embed_key(plan_embed_text(u).text)
        if old_key != new_key:
            uids.append(u["unit_id"])
            olds.append(old_key)
            news.append(new_key)

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
              count(*) FILTER (WHERE ue.content_sha256 = m.old_key) AS on_old_key,
              count(*) FILTER (WHERE ue.content_sha256 = m.new_key) AS on_new_key,
              count(*) FILTER (WHERE ue.content_sha256 NOT IN (m.old_key, m.new_key)) AS other_key
            FROM unit_embeddings ue
            JOIN unnest(%s::text[], %s::text[], %s::text[]) AS m(unit_id, old_key, new_key) ON ue.unit_id = m.unit_id
            WHERE ue.project_id = %s
            """,
            (uids, olds, news, project_id),
        )
        counts = dict(cur.fetchone())

        moved = 0
        if not dry_run and uids:
            cur.execute(
                """
                UPDATE unit_embeddings ue SET content_sha256 = m.new_key, updated_at = now()
                FROM unnest(%s::text[], %s::text[], %s::text[]) AS m(unit_id, old_key, new_key)
                WHERE ue.project_id = %s AND ue.unit_id = m.unit_id AND ue.content_sha256 = m.old_key
                """,
                (uids, olds, news, project_id),
            )
            moved = cur.rowcount or 0
    conn.commit()

    return {
        "project_id": project_id,
        "snapshot_id": snapshot_id,
        "code_units": len(units),
        "units_with_new_key": len(uids),
        "vectors_on_old_key": counts["on_old_key"],
        "vectors_already_on_new_key": counts["on_new_key"],
        "vectors_of_other_text_left_alone": counts["other_key"],
        "vectors_moved": moved,
        "dry_run": dry_run,
    }


def rekey_embeddings(
    project_ids: Optional[List[str]] = None,
    dry_run: bool = False,
    force: bool = False,
    settings: Optional[AppSettings] = None,
) -> List[Dict[str, Any]]:
    """Re-key the code vectors of `project_ids` (default: every project). A project with a sync still running is skipped
    unless `force`: stop the sync first, the vectors it already committed are kept."""
    settings = settings or get_settings()
    repo = KnowledgeRepository(settings.database_url)
    results: List[Dict[str, Any]] = []
    with repo.connect() as conn:
        if not project_ids:
            with conn.cursor() as cur:
                cur.execute("SELECT project_id FROM projects WHERE active_snapshot_id IS NOT NULL ORDER BY project_id")
                project_ids = [r["project_id"] for r in cur.fetchall()]
        for pid in project_ids:
            running = None if force else _running_sync(conn, pid)
            if running:
                results.append({
                    "project_id": pid,
                    "skipped": f"an ingest/sync is still running (snapshot {running['snapshot_id']}, last heartbeat "
                               f"{running['heartbeat_at']}); stop it first or pass --force",
                })
                continue
            results.append(rekey_project(conn, repo, pid, dry_run=dry_run))
    return results
