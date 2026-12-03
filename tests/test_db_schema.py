from __future__ import annotations

import uuid

import psycopg
import pytest

from src.db.schema import init_database

OLD_KG_EDGES = """
CREATE TABLE kg_edges (
    project_id TEXT NOT NULL, snapshot_id BIGINT NOT NULL,
    src_node_id TEXT NOT NULL, dst_node_id TEXT NOT NULL, edge_kind TEXT NOT NULL,
    provenance_tag TEXT NOT NULL CHECK (provenance_tag IN ('EXTRACTED','LSP_CONFIRMED','INFERRED','AMBIGUOUS','HUMAN_VERIFIED')),
    confidence REAL NOT NULL DEFAULT 1.0, evidence_span TEXT,
    PRIMARY KEY (project_id, snapshot_id, src_node_id, dst_node_id, edge_kind)
)
"""


OLD_FACTS = """
CREATE TABLE facts (
    fact_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, snapshot_id BIGINT NOT NULL, fact_type TEXT NOT NULL,
    subject_key TEXT NOT NULL, object_value TEXT NOT NULL DEFAULT ''
)
"""


def test_old_facts_key_is_widened_to_include_the_project(pg_url: str):
    schema = f"oldf_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(pg_url, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
        conn.execute(f'SET search_path TO "{schema}"')
        conn.execute(OLD_FACTS)
        conn.execute("INSERT INTO facts (fact_id, project_id, snapshot_id, fact_type, subject_key) VALUES ('f1', 'a', 1, 'x', 's')")
        from src.db.schema import MIGRATIONS_SQL

        conn.execute(MIGRATIONS_SQL)
        conn.execute(MIGRATIONS_SQL)
        # the same fact id may now exist in two projects
        conn.execute("INSERT INTO facts (fact_id, project_id, snapshot_id, fact_type, subject_key) VALUES ('f1', 'b', 1, 'x', 's')")
        assert conn.execute("SELECT count(*) FROM facts").fetchone()[0] == 2
        conn.execute(f'DROP SCHEMA "{schema}" CASCADE')


def _tables(conn) -> set:
    return {r[0] for r in conn.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")}


def test_fresh_schema_has_new_columns_and_tables(pg_url: str):
    init_database(pg_url)
    with psycopg.connect(pg_url) as conn:
        cols = {r[0] for r in conn.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'kg_edges'")}
        assert {"scope", "properties"} <= cols
        assert {"events", "tasks", "trace_links", "lessons"} <= _tables(conn)
        pk = conn.execute(
            "SELECT string_agg(a.attname, ',' ORDER BY a.attnum) FROM pg_index i "
            "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey) "
            "WHERE i.indrelid = 'kg_edges'::regclass AND i.indisprimary"
        ).fetchone()[0]
        assert pk.endswith("edge_kind,scope") or "scope" in pk.split(",")


def test_init_is_idempotent(pg_url: str):
    init_database(pg_url)
    init_database(pg_url)


def test_old_kg_edges_table_is_migrated_without_losing_rows(pg_url: str):
    # Build an isolated schema that looks like the previous version, then migrate it.
    schema = f"old_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(pg_url, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
        conn.execute(f'SET search_path TO "{schema}"')
        conn.execute(OLD_KG_EDGES)
        conn.execute(
            "INSERT INTO kg_edges VALUES ('p', 1, 'a', 'b', 'calls', 'EXTRACTED', 1.0, 'x.py:1@abc')"
        )
        from src.db.schema import MIGRATIONS_SQL

        conn.execute(MIGRATIONS_SQL)
        conn.execute(MIGRATIONS_SQL)  # running it twice must be safe
        row = conn.execute("SELECT scope, properties, evidence_span FROM kg_edges").fetchone()
        assert row == ("global", {}, "x.py:1@abc")

        # the same pair of nodes can now hold different wiring per area
        conn.execute(
            "INSERT INTO kg_edges (project_id, snapshot_id, src_node_id, dst_node_id, edge_kind, scope, provenance_tag, properties) "
            "VALUES ('p', 1, 'a', 'b', 'calls', 'frontend', 'ORACLE_CONFIRMED', '{\"k\": 1}')"
        )
        assert conn.execute("SELECT count(*) FROM kg_edges").fetchone()[0] == 2
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(
                "INSERT INTO kg_edges (project_id, snapshot_id, src_node_id, dst_node_id, edge_kind, scope, provenance_tag) "
                "VALUES ('p', 1, 'a', 'b', 'calls', 'frontend', 'EXTRACTED')"
            )
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO kg_edges (project_id, snapshot_id, src_node_id, dst_node_id, edge_kind, scope, provenance_tag) "
                "VALUES ('p', 1, 'a', 'c', 'calls', 'global', 'MADE_UP')"
            )
        conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
