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


@pytest.fixture(scope="session")
def pg_url() -> Iterator[str]:
    """
    A throwaway PostgreSQL database, created for the test session and dropped afterwards.
    It never touches the configured application database. Tests that need it are skipped when
    no server is reachable or the role may not create databases.
    """
    psycopg = pytest.importorskip("psycopg")
    base = _base_url()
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
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ACTIVE_EMBED_PROVIDER", "offline_hash")
    monkeypatch.setenv("ACTIVE_RERANK_PROVIDER", "noop")
    monkeypatch.setenv("ENABLE_HINGLISH_REWRITE", "false")
    monkeypatch.setenv("ENABLE_WIKI_LLM_COMPILE", "false")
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
