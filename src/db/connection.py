from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import psycopg
from psycopg.rows import dict_row

from src.config import get_settings


@dataclass
class PostgresCapabilities:
    has_pgvector: bool = False
    has_pg_textsearch: bool = False
    has_pg_trgm: bool = False
    has_pgcrypto: bool = False


def get_connection(database_url: Optional[str] = None) -> psycopg.Connection:
    url = database_url or get_settings().database_url
    return psycopg.connect(url, row_factory=dict_row)


def detect_capabilities(conn: psycopg.Connection) -> PostgresCapabilities:
    """Detect which PostgreSQL extensions are installed/available on this server."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT name, installed_version
            FROM pg_available_extensions
            WHERE name IN ('vector', 'pg_textsearch', 'pg_trgm', 'pgcrypto')
            """
        )
        rows = {r["name"]: r for r in cur.fetchall()}

    def _try_enable(ext_name: str) -> bool:
        if ext_name not in rows:
            return False
        if rows[ext_name]["installed_version"]:
            return True
        try:
            with conn.cursor() as cur:
                cur.execute(f"CREATE EXTENSION IF NOT EXISTS {ext_name}")
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            return False

    return PostgresCapabilities(
        has_pgcrypto=_try_enable("pgcrypto"),
        has_pg_trgm=_try_enable("pg_trgm"),
        has_pgvector=_try_enable("vector"),
        has_pg_textsearch=_try_enable("pg_textsearch"),
    )
