from __future__ import annotations

"""
Phase 5B durability: step checkpoints for multi-step ingestion, and a safe rule for stale `building` snapshots.

What this module is, and is not
-------------------------------
* The atomic snapshot publish (`KnowledgeRepository.publish_snapshot`) stays the ONLY thing that changes what readers see.
  Everything here writes to two bookkeeping tables (`ingest_runs`, `ingest_checkpoints`) that no reader looks at.
* A run records who is building a snapshot (host, pid, heartbeat). A checkpoint records one completed step.
* **Resume** means: a new ingest with the SAME inputs (the fingerprint) re-opens the interrupted snapshot instead of
  starting another one. Once `units` is checkpointed, analysis/parsing, DB writes, and wiki compilation are skipped and
  the staged units are loaded directly from PostgreSQL; embeddings are keyed by content hash, so every batch committed
  before the interruption is a cache hit; once `embed` is checkpointed, embedding is skipped too. The run report says which
  steps completed before resume vs in the resumed attempt.
* A crashed `building` snapshot used to block `reconcile --repair` forever. `clear_stale_building` marks it `failed`
  (never deletes rows, never touches the active snapshot) when its owner is provably gone (same host, pid dead), when it
  was interrupted cleanly, or when nobody has sent a heartbeat for `ingest_stale_building_minutes`.
"""

import hashlib
import json
import logging
import os
import socket
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

log = logging.getLogger("qa_agentic_ai.checkpoints")

DEFAULT_STALE_MINUTES = 120

# Test seam: called with the step name right after a checkpoint is recorded. Raise inside it to simulate an interruption.
FAULT_HOOK: Optional[Callable[[str], None]] = None


class IngestInterrupted(RuntimeError):
    """Raised by a fault hook to simulate a process interruption between two steps."""


# ----------------------------------------------------------------------------------------------------------------------
# Identity and liveness
# ----------------------------------------------------------------------------------------------------------------------
def owner_identity() -> Tuple[str, int]:
    return socket.gethostname(), os.getpid()


def pid_alive(pid: Optional[int]) -> bool:
    """Best-effort process liveness for a pid on THIS machine. Unknown pid counts as not alive."""
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            try:
                code = wintypes.DWORD()
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
                return bool(ok) and code.value == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True  # cannot tell: never call a live process dead
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def fingerprint(*parts: Any) -> str:
    """Stable digest of the inputs of one ingest. Two runs with the same fingerprint would build the same snapshot."""
    blob = json.dumps([str(p) for p in parts], ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def file_sha256(path: Any) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _aware(ts: Optional[datetime]) -> Optional[datetime]:
    if ts is None:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


# ----------------------------------------------------------------------------------------------------------------------
# The staleness rule (pure: easy to test)
# ----------------------------------------------------------------------------------------------------------------------
def staleness(
    row: Dict[str, Any],
    now: Optional[datetime] = None,
    stale_minutes: int = DEFAULT_STALE_MINUTES,
    local_host: Optional[str] = None,
    pid_check: Callable[[Optional[int]], bool] = pid_alive,
) -> Tuple[bool, str]:
    """
    Decide whether an in-flight snapshot has lost its owner. `row` carries the snapshot (`created_at`) and, when a run was
    registered, the run (`state`, `owner_host`, `owner_pid`, `heartbeat_at`). Returns (stale, reason).

    Ownership rule, in order:
      1. run state `interrupted` (a clean failure that kept its checkpoints) -> stale, resumable.
      2. run state `running`, owner on THIS host: pid dead -> stale; pid alive -> NOT stale, whatever the heartbeat says
         (a long single step must not get its snapshot cleared under it).
      3. run state `running`, owner on another host (or unknown): stale only when the heartbeat is older than the limit.
      4. no run row (a legacy ingest, or a crash before the run was registered): stale when the snapshot is older than the limit.
    """
    now = now or datetime.now(timezone.utc)
    limit = timedelta(minutes=max(1, int(stale_minutes)))
    local_host = local_host or socket.gethostname()
    state = row.get("state")
    if state in ("completed", "abandoned"):
        return True, f"run_{state}"
    if state == "interrupted":
        return True, "interrupted_cleanly"
    if state == "running":
        host, pid = row.get("owner_host"), row.get("owner_pid")
        heartbeat = _aware(row.get("heartbeat_at")) or _aware(row.get("created_at"))
        if host == local_host and pid:
            if pid_check(pid):
                return False, "owner_alive"
            return True, "owner_process_gone"
        if heartbeat and now - heartbeat > limit:
            return True, f"no_heartbeat_for_{int((now - heartbeat).total_seconds() // 60)}_min"
        return False, "owner_on_other_host_or_recent_heartbeat"
    created = _aware(row.get("created_at"))
    if created and now - created > limit:
        return True, f"legacy_build_older_than_{int(stale_minutes)}_min"
    return False, "recent_build_without_run_record"


# ----------------------------------------------------------------------------------------------------------------------
# Queries
# ----------------------------------------------------------------------------------------------------------------------
def _stale_minutes(settings: Any = None) -> int:
    if settings is None:
        from src.config import get_settings

        settings = get_settings()
    return int(getattr(settings, "ingest_stale_building_minutes", DEFAULT_STALE_MINUTES) or DEFAULT_STALE_MINUTES)


def _active_snapshot(conn: Any, project_id: str) -> Optional[int]:
    with conn.cursor() as cur:
        cur.execute("SELECT active_snapshot_id FROM projects WHERE project_id = %s", (project_id,))
        row = cur.fetchone()
    return int(row["active_snapshot_id"]) if row and row.get("active_snapshot_id") else None


def list_in_flight(conn: Any, project_id: str, settings: Any = None, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Every `building` / `validating` snapshot of a project with its run record and a stale verdict."""
    limit = _stale_minutes(settings)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT s.snapshot_id, s.status, s.trigger_type, s.created_at,
                   r.kind, r.state, r.owner_host, r.owner_pid, r.heartbeat_at, r.attempts, r.fingerprint, r.prev_snapshot_id,
                   (SELECT COUNT(*) FROM ingest_checkpoints c WHERE c.snapshot_id = s.snapshot_id) AS checkpoints
            FROM snapshots s LEFT JOIN ingest_runs r ON r.snapshot_id = s.snapshot_id
            WHERE s.project_id = %s AND s.status IN ('building', 'validating')
            ORDER BY s.snapshot_id
            """,
            (project_id,),
        )
        rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        r["stale"], r["stale_reason"] = staleness(r, now=now, stale_minutes=limit)
    return rows


def completed_steps(conn: Any, snapshot_id: int) -> Dict[str, Dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute("SELECT step, attempt, payload, completed_at FROM ingest_checkpoints WHERE snapshot_id = %s ORDER BY completed_at", (snapshot_id,))
        return {r["step"]: {"attempt": r["attempt"], "payload": r["payload"] or {}, "completed_at": r["completed_at"]} for r in cur.fetchall()}


# ----------------------------------------------------------------------------------------------------------------------
# The run object used by the pipelines
# ----------------------------------------------------------------------------------------------------------------------
class IngestRun:
    """Bookkeeping handle for one build of one snapshot. Every method swallows its own bookkeeping errors (never fails an ingest)."""

    def __init__(self, conn: Any, project_id: str, snapshot_id: int, kind: str, fingerprint_value: str, resumed: bool = False,
                 attempt: int = 1, prior_steps: Optional[Dict[str, Dict[str, Any]]] = None) -> None:
        self.conn = conn
        self.project_id = project_id
        self.snapshot_id = int(snapshot_id)
        self.kind = kind
        self.fingerprint = fingerprint_value
        self.resumed = resumed
        self.attempt = attempt
        self.prior_steps: Dict[str, Dict[str, Any]] = prior_steps or {}
        self.steps_this_attempt: List[str] = []
        self.published = False

    # -- bookkeeping -------------------------------------------------------------------------------------------------
    def _exec(self, sql: str, params: Iterable[Any]) -> None:
        try:
            with self.conn.cursor() as cur:
                cur.execute(sql, tuple(params))
            self.conn.commit()
        except Exception as exc:  # bookkeeping must never take the ingest down
            log.warning("checkpoint bookkeeping failed (%s): %s", self.snapshot_id, exc)
            try:
                self.conn.rollback()
            except Exception:
                pass

    def heartbeat(self) -> None:
        self._exec("UPDATE ingest_runs SET heartbeat_at = now() WHERE snapshot_id = %s", (self.snapshot_id,))

    def is_done(self, step: str) -> bool:
        return step in self.prior_steps

    def payload(self, step: str) -> Dict[str, Any]:
        return (self.prior_steps.get(step) or {}).get("payload") or {}

    def mark(self, step: str, payload: Optional[Dict[str, Any]] = None) -> None:
        """Record that `step` completed in this attempt (and beat the heart). The fault hook runs after the record is committed."""
        self._exec(
            """
            INSERT INTO ingest_checkpoints (snapshot_id, step, attempt, payload) VALUES (%s, %s, %s, %s::jsonb)
            ON CONFLICT (snapshot_id, step) DO UPDATE SET attempt = EXCLUDED.attempt, payload = EXCLUDED.payload, completed_at = now()
            """,
            (self.snapshot_id, step, self.attempt, json.dumps(payload or {}, default=str)),
        )
        self.steps_this_attempt.append(step)
        self.heartbeat()
        if FAULT_HOOK is not None:
            FAULT_HOOK(step)

    def progress(self, step: str, payload: Dict[str, Any]) -> None:
        """Record partial progress inside a long step (for example embedding batches). Does not count as completion."""
        self.mark(f"{step}:progress", payload)

    def interrupted(self, exc: BaseException) -> None:
        """Call from the pipeline's `except`: keeps the checkpoints and lets the next run with the same inputs resume."""
        try:
            self.conn.rollback()
        except Exception:
            pass
        self._exec(
            "UPDATE ingest_runs SET state = 'interrupted', last_error = %s, heartbeat_at = now() WHERE snapshot_id = %s AND state = 'running'",
            (f"{type(exc).__name__}: {exc}"[:1000], self.snapshot_id),
        )

    def complete(self) -> None:
        self.published = True
        self._exec("UPDATE ingest_runs SET state = 'completed', finished_at = now(), heartbeat_at = now() WHERE snapshot_id = %s", (self.snapshot_id,))

    def report(self) -> Dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "kind": self.kind,
            "resumed": self.resumed,
            "attempt": self.attempt,
            "steps_done_before_resume": sorted(k for k in self.prior_steps if not k.endswith(":progress")),
            "steps_this_attempt": [s for s in self.steps_this_attempt if not s.endswith(":progress")],
        }


def _find_resumable(conn: Any, project_id: str, kind: str, fp: str, active: Optional[int], stale_minutes: int) -> Optional[Dict[str, Any]]:
    """Newest unpublished snapshot of the same kind and inputs, built on the SAME active snapshot, whose owner is gone."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT s.snapshot_id, s.status, s.created_at, r.state, r.owner_host, r.owner_pid, r.heartbeat_at, r.attempts
            FROM ingest_runs r JOIN snapshots s ON s.snapshot_id = r.snapshot_id
            WHERE r.project_id = %s AND r.kind = %s AND r.fingerprint = %s
              AND r.state IN ('running', 'interrupted')
              AND s.status IN ('building', 'failed')
              AND r.prev_snapshot_id IS NOT DISTINCT FROM %s
            ORDER BY s.snapshot_id DESC LIMIT 5
            """,
            (project_id, kind, fp, active),
        )
        rows = [dict(r) for r in cur.fetchall()]
    for row in rows:
        stale, _why = staleness(row, stale_minutes=stale_minutes)
        if stale:
            return row
    return None


def begin_ingest_run(repo: Any, conn: Any, project_id: str, kind: str, fingerprint_value: str, trigger_type: str,
                     resume: Optional[bool] = None, settings: Any = None) -> IngestRun:
    """
    Replace `repo.create_staging_snapshot(...)` at the top of an ingest. Resumes an interrupted snapshot of the same inputs when
    there is one (and resuming is on), otherwise creates a new building snapshot. Other stale builders of the project are
    cleared on the way (marked failed), so a crashed ingest never blocks the next one.
    """
    if settings is None:
        from src.config import get_settings

        settings = get_settings()
    do_resume = bool(getattr(settings, "ingest_auto_resume", True)) if resume is None else bool(resume)
    limit = _stale_minutes(settings)
    active = _active_snapshot(conn, project_id)
    candidate = _find_resumable(conn, project_id, kind, fingerprint_value, active, limit) if do_resume else None
    try:
        clear_stale_building(project_id, conn=conn, settings=settings, exclude={int(candidate["snapshot_id"])} if candidate else None)
    except Exception as exc:  # never block the ingest on housekeeping
        log.warning("clearing stale snapshots failed for %s: %s", project_id, exc)
        try:
            conn.rollback()
        except Exception:
            pass
    host, pid = owner_identity()
    try:  # interrupted runs of this project that will not be resumed are closed, so they do not pile up as "resumable"
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE ingest_runs SET state = 'abandoned', finished_at = now() "
                "WHERE project_id = %s AND kind = %s AND state = 'interrupted' AND snapshot_id <> %s",
                (project_id, kind, int(candidate["snapshot_id"]) if candidate else -1),
            )
        conn.commit()
    except Exception as exc:
        log.warning("closing interrupted runs failed for %s: %s", project_id, exc)
        try:
            conn.rollback()
        except Exception:
            pass
    if candidate:
        sid = int(candidate["snapshot_id"])
        with conn.cursor() as cur:
            cur.execute("UPDATE snapshots SET status = 'building', stats_json = stats_json - 'error' WHERE snapshot_id = %s AND status IN ('building','failed')", (sid,))
            cur.execute(
                """
                UPDATE ingest_runs SET state = 'running', owner_host = %s, owner_pid = %s, heartbeat_at = now(),
                       attempts = attempts + 1, last_error = NULL, finished_at = NULL
                WHERE snapshot_id = %s RETURNING attempts
                """,
                (host, pid, sid),
            )
            attempt = int(cur.fetchone()["attempts"])
        conn.commit()
        return IngestRun(conn, project_id, sid, kind, fingerprint_value, resumed=True, attempt=attempt, prior_steps=completed_steps(conn, sid))
    sid = repo.create_staging_snapshot(conn, project_id, trigger_type=trigger_type)
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO ingest_runs (snapshot_id, project_id, kind, fingerprint, prev_snapshot_id, owner_host, owner_pid)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (snapshot_id) DO NOTHING
            """,
            (sid, project_id, kind, fingerprint_value, active, host, pid),
        )
    conn.commit()
    return IngestRun(conn, project_id, sid, kind, fingerprint_value)


# ----------------------------------------------------------------------------------------------------------------------
# Clearing stale builders
# ----------------------------------------------------------------------------------------------------------------------
def clear_stale_building(
    project_id: str,
    conn: Any = None,
    settings: Any = None,
    stale_after_minutes: Optional[int] = None,
    force: bool = False,
    dry_run: bool = False,
    restore: bool = False,
    exclude: Optional[Set[int]] = None,
) -> Dict[str, Any]:
    """
    Mark stale `building` / `validating` snapshots of a project `failed` so they stop blocking `reconcile --repair` and new ingests.

    Safety: never the ACTIVE snapshot; never a snapshot whose owner is alive (same host, live pid) unless `force`; nothing is
    deleted (the failed snapshot's rows stay for `gc` to expire under its own caps); `dry_run` only reports.

    `restore=True` additionally repairs the one thing a crashed re-ingest can damage: knowledge rows of the ACTIVE snapshot that
    the build re-tagged to itself in place. If the archive written when the build started has more rows than the active snapshot
    holds now, the archive is rolled back into a NEW snapshot (the atomic publish is still the only visible change).
    """
    own = conn is None
    if own:
        from src.db.connection import get_connection

        if settings is None:
            from src.config import get_settings

            settings = get_settings()
        conn = get_connection(settings.database_url)
    try:
        limit = int(stale_after_minutes) if stale_after_minutes else _stale_minutes(settings)
        active = _active_snapshot(conn, project_id)
        cleared: List[Dict[str, Any]] = []
        skipped: List[Dict[str, Any]] = []
        for row in list_in_flight(conn, project_id, settings=settings):
            sid = int(row["snapshot_id"])
            if exclude and sid in exclude:
                skipped.append({"snapshot_id": sid, "why": "being_resumed"})
                continue
            if active is not None and sid == active:
                skipped.append({"snapshot_id": sid, "why": "is_the_active_snapshot"})
                continue
            stale, why = staleness(row, stale_minutes=limit)
            if not stale and not force:
                skipped.append({"snapshot_id": sid, "why": why, "owner_host": row.get("owner_host"), "owner_pid": row.get("owner_pid")})
                continue
            entry = {"snapshot_id": sid, "was": row["status"], "reason": "forced" if (force and not stale) else why,
                     "trigger_type": row["trigger_type"], "checkpoints": row["checkpoints"]}
            if not dry_run:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE snapshots SET status = 'failed',
                               stats_json = jsonb_set(stats_json, '{error}', to_jsonb(%s::text))
                        WHERE snapshot_id = %s AND project_id = %s AND status IN ('building','validating')
                        """,
                        (f"stale building snapshot cleared ({entry['reason']})", sid, project_id),
                    )
                    cur.execute("UPDATE ingest_runs SET state = 'abandoned', finished_at = now() WHERE snapshot_id = %s", (sid,))
                conn.commit()
            cleared.append(entry)
        out: Dict[str, Any] = {"project_id": project_id, "dry_run": dry_run, "stale_after_minutes": limit, "cleared": cleared, "skipped": skipped}
        if restore and cleared and not dry_run:
            out["restore"] = restore_active_if_damaged(conn, project_id, settings=settings)
        return out
    finally:
        if own:
            conn.close()


def restore_active_if_damaged(conn: Any, project_id: str, settings: Any = None) -> Dict[str, Any]:
    """Compare the active snapshot's row counts with the archive made when the failed build started; roll the archive back if rows are missing."""
    from src.db import snapshot_archive

    active = _active_snapshot(conn, project_id)
    if active is None:
        return {"restored": False, "reason": "no_active_snapshot"}
    data_dir = getattr(settings, "resolved_data_dir", None) if settings is not None else None
    archives = {a["snapshot_id"]: a for a in snapshot_archive.list_archives(project_id, data_dir)}
    arch = archives.get(active)
    if not arch:
        return {"restored": False, "reason": "no_archive_for_active_snapshot"}
    missing: Dict[str, int] = {}
    with conn.cursor() as cur:
        for table, where in snapshot_archive.TABLES:
            cur.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE project_id = %s AND snapshot_id = %s AND {where}", (project_id, active))
            have = int(cur.fetchone()["n"])
            want = int((arch.get("counts") or {}).get(table, 0))
            if have < want:
                missing[table] = want - have
    if not missing:
        return {"restored": False, "reason": "active_snapshot_intact", "snapshot_id": active}
    res = snapshot_archive.rollback(conn, project_id, active, data_dir=data_dir)
    return {"restored": True, "missing_rows_before": missing, "new_snapshot_id": res.get("new_snapshot_id"), "restored_from": active}


def list_ingest_runs(project_id: str, conn: Any = None, settings: Any = None, limit: int = 20) -> List[Dict[str, Any]]:
    own = conn is None
    if own:
        from src.db.connection import get_connection

        if settings is None:
            from src.config import get_settings

            settings = get_settings()
        conn = get_connection(settings.database_url)
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT r.snapshot_id, r.kind, r.state, s.status AS snapshot_status, r.attempts, r.owner_host, r.owner_pid,
                       r.started_at, r.heartbeat_at, r.finished_at, r.last_error,
                       (SELECT array_agg(c.step ORDER BY c.completed_at) FROM ingest_checkpoints c WHERE c.snapshot_id = r.snapshot_id) AS steps
                FROM ingest_runs r JOIN snapshots s ON s.snapshot_id = r.snapshot_id
                WHERE r.project_id = %s ORDER BY r.snapshot_id DESC LIMIT %s
                """,
                (project_id, int(limit)),
            )
            return [dict(r) for r in cur.fetchall()]
    finally:
        if own:
            conn.close()
