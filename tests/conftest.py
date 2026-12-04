from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Iterator

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _base_url() -> str:
    try:
        from dotenv import dotenv_values

        values = dotenv_values(ROOT / ".env")
    except Exception:
        values = {}
    return os.environ.get("TEST_DATABASE_URL") or values.get("DATABASE_URL") or os.environ.get(
        "DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/postgres"
    )


def _with_database(url: str, name: str) -> str:
    head, _, _tail = url.rpartition("/")
    return f"{head}/{name}"


SHARED = os.environ.get("TEST_DB_MODE", "").lower() == "shared"


def _project_tables(conn) -> list:
    return [r[0] for r in conn.execute(
        "SELECT DISTINCT c.table_name FROM information_schema.columns c JOIN information_schema.tables t "
        "ON t.table_name = c.table_name AND t.table_schema = c.table_schema "
        "WHERE c.column_name = 'project_id' AND c.table_schema = current_schema() AND t.table_type = 'BASE TABLE'").fetchall()]


def _remove_new_projects(url: str, before: set) -> None:
    """Shared mode only: delete what THIS session created (projects that did not exist at its start) and nothing else."""
    import psycopg

    with psycopg.connect(url, autocommit=True) as conn:
        now = {r[0] for r in conn.execute("SELECT project_id FROM projects").fetchall()}
        new = sorted(now - before)
        if not new:
            return
        parts = [r[0] for r in conn.execute(
            "SELECT c.relname FROM pg_class c WHERE c.relkind = 'r' AND c.relispartition AND (c.relname LIKE 'knowledge_units_p_%' OR c.relname LIKE 'unit_embeddings_p_%')").fetchall()]
        for table in _project_tables(conn):
            if table == "projects":
                continue
            try:
                conn.execute(f'DELETE FROM "{table}" WHERE project_id = ANY(%s)', (new,))
            except Exception:
                pass  # a partitioned parent or a table without the column: the project delete below cascades what it can
        conn.execute("DELETE FROM projects WHERE project_id = ANY(%s)", (new,))
        import re

        for pid in new:
            suffix = re.sub(r"[^a-zA-Z0-9]+", "_", pid.lower()).strip("_")[:40] or "default"
            for kind in ("knowledge_units_p_", "unit_embeddings_p_"):
                if kind + suffix in parts:
                    conn.execute(f'DROP TABLE IF EXISTS "{kind + suffix}"')


@pytest.fixture(scope="session")
def pg_isolated() -> bool:
    """False when the tests run inside the real application database (TEST_DB_MODE=shared)."""
    return not SHARED


@pytest.fixture(scope="session")
def pg_url() -> Iterator[str]:
    """
    A throwaway PostgreSQL database, created for the test session and dropped afterwards. It never touches the
    configured application database. Tests that need it are skipped when no server is reachable or the role may not
    create databases.

    With TEST_DB_MODE=shared the tests run INSIDE the configured database instead (every test uses unique project ids, a
    temporary data directory and a different framework-pack prefix); the projects the session created are removed at the
    end, unless KEEP_TEST_DATA=1. Tests that touch database-wide objects (the HNSW index) are skipped in this mode.
    """
    psycopg = pytest.importorskip("psycopg")
    base = _base_url()
    if SHARED:
        try:
            with psycopg.connect(base, connect_timeout=3) as conn:
                before = {r[0] for r in conn.execute("SELECT project_id FROM projects").fetchall()} if conn.execute("SELECT to_regclass('projects')").fetchone()[0] else set()
        except Exception as exc:  # pragma: no cover
            pytest.skip(f"PostgreSQL not reachable: {type(exc).__name__}")
        yield base
        if os.environ.get("KEEP_TEST_DATA") != "1":
            _remove_new_projects(base, before)
        return
    admin_url = _with_database(base, "postgres")
    name = f"qa_test_{uuid.uuid4().hex[:10]}"
    try:
        admin = psycopg.connect(admin_url, autocommit=True, connect_timeout=3)
    except Exception as exc:  # pragma: no cover - depends on the machine
        pytest.skip(f"PostgreSQL not reachable: {type(exc).__name__}")
    try:
        allowed = admin.execute(
            "SELECT rolcreatedb OR rolsuper FROM pg_roles WHERE rolname = current_user"
        ).fetchone()[0]
        if not allowed:
            pytest.skip("database role cannot create databases")
        admin.execute(f'CREATE DATABASE "{name}"')
    except Exception:
        admin.close()
        raise
    url = _with_database(base, name)
    try:
        yield url
    finally:
        try:
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (name,),
            )
            admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
        finally:
            admin.close()


@pytest.fixture()
def kb_env(pg_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """
    Point the application at the throwaway database and a temporary data directory, and force
    offline providers so no test can call a network service.
    """
    monkeypatch.setenv("DATABASE_URL", pg_url)
    monkeypatch.setenv("FRAMEWORK_PACK_PREFIX", "_fwtest_")  # never the real packs' ids
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ACTIVE_EMBED_PROVIDER", "offline_hash")
    monkeypatch.setenv("ACTIVE_RERANK_PROVIDER", "noop")
    monkeypatch.setenv("ENABLE_HINGLISH_REWRITE", "false")
    monkeypatch.setenv("ENABLE_WIKI_LLM_COMPILE", "false")
    monkeypatch.setenv("AUTO_FRAMEWORK_RESEARCH", "false")
    monkeypatch.setenv("NVIDIA_API_KEY", "")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("GEMINI_API_KEY", "")

    from src.config import get_settings
    from src.providers.registry import get_provider_registry

    get_settings.cache_clear()
    get_provider_registry(refresh=True)
    yield get_settings()
    monkeypatch.undo()  # restore the real environment first, or the caches below would be rebuilt from the test values
    get_settings.cache_clear()
    get_provider_registry(refresh=True)
