from __future__ import annotations

import atexit
import contextlib
import contextvars
import json
import logging
import queue
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple


logger = logging.getLogger(__name__)

_ctx_project_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("usage_project_id", default=None)
_ctx_snapshot_id: contextvars.ContextVar[Optional[int]] = contextvars.ContextVar("usage_snapshot_id", default=None)
_ctx_database_url: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("usage_database_url", default=None)

_FLUSH_BATCH_SIZE = 50
_FLUSH_INTERVAL_SECONDS = 0.75

_ENSURE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS model_usage_log (
    usage_id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id            TEXT,
    snapshot_id           BIGINT,
    provider              TEXT NOT NULL,
    model_name            TEXT NOT NULL,
    role                  TEXT NOT NULL CHECK (role IN ('llm', 'embed', 'rerank')),
    operation             TEXT NOT NULL DEFAULT 'sync',
    input_tokens          INT NOT NULL DEFAULT 0,
    output_tokens         INT NOT NULL DEFAULT 0,
    total_tokens          INT NOT NULL DEFAULT 0,
    tokens_estimated      BOOLEAN NOT NULL DEFAULT FALSE,
    item_count            INT NOT NULL DEFAULT 1,
    latency_ms            DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    status                TEXT NOT NULL DEFAULT 'ok',
    error_message         TEXT,
    metadata              JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_model_usage_proj_role ON model_usage_log (project_id, role, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_model_usage_provider ON model_usage_log (provider, model_name, created_at DESC);
"""

_INSERT_SQL = """
INSERT INTO model_usage_log (
    project_id, snapshot_id, provider, model_name, role, operation,
    input_tokens, output_tokens, total_tokens, tokens_estimated,
    item_count, latency_ms, status, error_message, metadata
)
VALUES (
    %s, %s, %s, %s, %s, %s,
    %s, %s, %s, %s,
    %s, %s, %s, %s, %s::jsonb
)
"""


def estimate_tokens(texts: Iterable[Optional[str]]) -> int:
    """Fast deterministic token estimate (~4 chars/token) when a provider omits usage metadata."""
    total_chars = sum(len(t or "") for t in texts)
    return max(1, total_chars // 4) if total_chars > 0 else 0


@contextlib.contextmanager
def usage_scope(
    project_id: Optional[str] = None,
    snapshot_id: Optional[int] = None,
    database_url: Optional[str] = None,
):
    """Attach project/snapshot/db context across sync and threaded sub-calls without altering signatures."""
    t_proj = _ctx_project_id.set(project_id) if project_id is not None else None
    t_snap = _ctx_snapshot_id.set(snapshot_id) if snapshot_id is not None else None
    t_db = _ctx_database_url.set(database_url) if database_url is not None else None
    try:
        yield
    finally:
        if t_db is not None:
            _ctx_database_url.reset(t_db)
        if t_snap is not None:
            _ctx_snapshot_id.reset(t_snap)
        if t_proj is not None:
            _ctx_project_id.reset(t_proj)


def current_usage_scope() -> Tuple[Optional[str], Optional[int], Optional[str]]:
    return _ctx_project_id.get(), _ctx_snapshot_id.get(), _ctx_database_url.get()


class _AsyncUsageWriter:
    """Single daemon thread draining `queue.SimpleQueue` in micro-batches so callers never block on DB I/O."""

    def __init__(self) -> None:
        self._queue: queue.SimpleQueue = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._started = False
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._ensured_dbs: set[str] = set()

    def _ensure_started(self) -> None:
        if self._started:
            return
        with self._lock:
            if self._started:
                return
            self._thread = threading.Thread(target=self._run, name="qa-model-usage-writer", daemon=True)
            self._thread.start()
            self._started = True

    def enqueue(self, database_url: str, row: tuple) -> None:
        self._ensure_started()
        self._queue.put(("row", database_url, row))

    def flush(self, timeout_seconds: float = 3.0) -> None:
        if not self._started:
            return
        done = threading.Event()
        self._queue.put(("flush", done, None))
        done.wait(timeout=max(0.1, float(timeout_seconds)))

    def _write_batch(self, by_db: Dict[str, List[tuple]]) -> None:
        if not by_db:
            return
        from src.db.connection import get_connection

        for db_url, rows in by_db.items():
            if not rows:
                continue
            try:
                with get_connection(db_url) as conn:
                    with conn.cursor() as cur:
                        if db_url not in self._ensured_dbs:
                            cur.execute(_ENSURE_TABLE_SQL)
                            self._ensured_dbs.add(db_url)
                        cur.executemany(_INSERT_SQL, rows)
                    conn.commit()
            except Exception as exc:
                self._ensured_dbs.discard(db_url)
                logger.debug("Skipping model_usage_log batch (%d rows): %s", len(rows), exc)

    def _run(self) -> None:
        by_db: Dict[str, List[tuple]] = {}
        pending_count = 0
        last_flush = time.monotonic()

        while not self._stop.is_set():
            timeout = max(0.05, _FLUSH_INTERVAL_SECONDS - (time.monotonic() - last_flush))
            try:
                kind, arg1, arg2 = self._queue.get(timeout=timeout)
            except queue.Empty:
                if pending_count > 0:
                    self._write_batch(by_db)
                    by_db.clear()
                    pending_count = 0
                last_flush = time.monotonic()
                continue

            if kind == "row":
                by_db.setdefault(arg1, []).append(arg2)
                pending_count += 1
                if pending_count >= _FLUSH_BATCH_SIZE:
                    self._write_batch(by_db)
                    by_db.clear()
                    pending_count = 0
                    last_flush = time.monotonic()
            elif kind == "flush":
                if pending_count > 0:
                    self._write_batch(by_db)
                    by_db.clear()
                    pending_count = 0
                last_flush = time.monotonic()
                arg1.set()


_WRITER = _AsyncUsageWriter()
atexit.register(_WRITER.flush, 2.0)


def _is_enabled() -> bool:
    try:
        from src.config import get_settings

        return bool(getattr(get_settings(), "enable_model_usage_log", True))
    except Exception:
        return True


def _resolve_db_url(explicit_db_url: Optional[str]) -> Optional[str]:
    if explicit_db_url:
        return explicit_db_url
    ctx_db = _ctx_database_url.get()
    if ctx_db:
        return ctx_db
    try:
        from src.config import get_settings

        return get_settings().database_url
    except Exception:
        return None


def record_model_usage(
    *,
    provider: str,
    model_name: str,
    role: str,
    operation: str = "sync",
    input_tokens: int = 0,
    output_tokens: int = 0,
    total_tokens: Optional[int] = None,
    tokens_estimated: bool = False,
    item_count: int = 1,
    latency_ms: float = 0.0,
    status: str = "ok",
    error_message: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
    project_id: Optional[str] = None,
    snapshot_id: Optional[int] = None,
    database_url: Optional[str] = None,
) -> None:
    """
    Enqueue a model call's exact or estimated token usage in O(1) microseconds.
    Never raises and never blocks the caller on PostgreSQL I/O.
    """
    if not _is_enabled():
        return
    db_url = _resolve_db_url(database_url)
    if not db_url:
        return

    ctx_proj, ctx_snap, _ = current_usage_scope()
    proj = project_id if project_id is not None else ctx_proj
    snap = snapshot_id if snapshot_id is not None else ctx_snap
    in_tok = max(0, int(input_tokens or 0))
    out_tok = max(0, int(output_tokens or 0))
    tot_tok = max(0, int(total_tokens if total_tokens is not None else (in_tok + out_tok)))

    row = (
        proj,
        snap,
        str(provider or "unknown"),
        str(model_name or "unknown"),
        role if role in {"llm", "embed", "rerank"} else "llm",
        str(operation or "sync"),
        in_tok,
        out_tok,
        tot_tok,
        bool(tokens_estimated),
        max(0, int(item_count)),
        round(float(latency_ms or 0.0), 2),
        str(status or "ok"),
        str(error_message)[:500] if error_message else None,
        json.dumps(metadata or {}, ensure_ascii=False),
    )
    _WRITER.enqueue(db_url, row)


def flush_model_usage_logs(timeout_seconds: float = 3.0) -> None:
    """Wait until queued usage rows are flushed to PostgreSQL (primarily for tests & CLI exit)."""
    _WRITER.flush(timeout_seconds=timeout_seconds)


def summarize_model_usage(
    project_id: Optional[str] = None,
    days: int = 30,
    database_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Return aggregated token counts and model breakdown from `model_usage_log`."""
    from src.db.connection import get_connection

    flush_model_usage_logs()
    db_url = _resolve_db_url(database_url)
    where_parts = ["created_at >= now() - make_interval(days => %s)"]
    params: List[Any] = [max(1, int(days))]
    if project_id:
        where_parts.append("project_id = %s")
        params.append(project_id)
    where_sql = " AND ".join(where_parts)

    with get_connection(db_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT
                    COUNT(*) AS total_calls,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(CASE WHEN status <> 'ok' THEN 1 ELSE 0 END), 0) AS error_calls,
                    COALESCE(SUM(CASE WHEN tokens_estimated THEN 1 ELSE 0 END), 0) AS estimated_calls
                FROM model_usage_log
                WHERE {where_sql}
                """,
                params,
            )
            totals = dict(cur.fetchone() or {})
            cur.execute(
                f"""
                SELECT
                    provider,
                    model_name,
                    role,
                    operation,
                    COUNT(*) AS calls,
                    COALESCE(SUM(item_count), 0) AS items,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(CASE WHEN tokens_estimated THEN 1 ELSE 0 END), 0) AS estimated_calls,
                    ROUND(COALESCE(AVG(latency_ms), 0)::numeric, 2) AS avg_latency_ms
                FROM model_usage_log
                WHERE {where_sql}
                GROUP BY provider, model_name, role, operation
                ORDER BY total_tokens DESC, calls DESC
                """,
                params,
            )
            breakdown = [dict(r) for r in cur.fetchall()]

    for row in breakdown:
        if row.get("avg_latency_ms") is not None:
            row["avg_latency_ms"] = float(row["avg_latency_ms"])
    return {
        "project_id": project_id or "all",
        "days": int(days),
        "totals": totals,
        "by_model": breakdown,
    }
