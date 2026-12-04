from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import psycopg

from src.db.connection import PostgresCapabilities, detect_capabilities, get_connection
from src.db.schema import ensure_project_partitions

logger = logging.getLogger(__name__)


# `indexed_text` feeds a GIN `to_tsvector` index (or BM25). PostgreSQL refuses a tsvector above 1,048,575 bytes
# ("string is too long for tsvector"), and that error aborts the whole ingest at INSERT. A single generated line can be
# over a million characters (AWS SDK api-2.json.php), so the searchable copy is capped. 100,000 characters can never
# exceed the limit (worst case about 7 bytes per two-character word). `content` is NOT capped and stays verbatim, and
# citations are always checked against git or the PDF page, never against `indexed_text`.
MAX_INDEXED_TEXT_CHARS = 100_000


def cap_indexed_text(text: Optional[str], limit: int = MAX_INDEXED_TEXT_CHARS) -> Optional[str]:
    """Return `text` unchanged when it fits, otherwise its first `limit` characters."""
    if text is None or len(text) <= limit:
        return text
    return text[:limit]


def _with_capped_index(unit: Dict[str, Any]) -> Dict[str, Any]:
    """Copy of `unit` whose `indexed_text` is capped; a capped unit is flagged in its metadata (never silent)."""
    text = unit.get("indexed_text")
    if text is None or len(text) <= MAX_INDEXED_TEXT_CHARS:
        return unit
    meta = dict(unit.get("metadata") or {})
    meta["indexed_text_truncated"] = True
    meta["indexed_text_original_chars"] = len(text)
    return {**unit, "indexed_text": cap_indexed_text(text), "metadata": meta}


class KnowledgeRepository:
    """Transactional data access layer over PostgreSQL for QAAgenticAI Phase 1."""

    def __init__(self, database_url: Optional[str] = None) -> None:
        self.database_url = database_url

    def connect(self) -> psycopg.Connection:
        return get_connection(self.database_url)

    # ------------------------------------------------------------------
    # Projects & Snapshots
    # ------------------------------------------------------------------
    def ensure_project(
        self,
        conn: psycopg.Connection,
        project_id: str,
        name: Optional[str] = None,
        wiki_path: Optional[str] = None,
        caps: Optional[PostgresCapabilities] = None,
    ) -> Dict[str, Any]:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO projects (project_id, name, wiki_path)
                VALUES (%s, %s, %s)
                ON CONFLICT (project_id) DO UPDATE
                SET wiki_path = COALESCE(EXCLUDED.wiki_path, projects.wiki_path)
                RETURNING *
                """,
                (project_id, name or project_id, wiki_path),
            )
            proj = cur.fetchone()
        conn.commit()
        ensure_project_partitions(conn, project_id, caps=caps)
        return proj

    def list_projects(self) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT p.project_id, p.name, p.active_snapshot_id, p.active_embed_model,
                           p.wiki_path, p.created_at,
                           (SELECT COUNT(*) FROM sources s WHERE s.project_id = p.project_id) AS source_count
                    FROM projects p
                    ORDER BY p.created_at DESC
                    """
                )
                return list(cur.fetchall())

    def get_project(self, project_id: str) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM projects WHERE project_id = %s", (project_id,))
                return cur.fetchone()

    def create_staging_snapshot(
        self,
        conn: psycopg.Connection,
        project_id: str,
        trigger_type: str,
    ) -> int:
        # Re-ingesting rewrites rows in place (same unit ids move to the new snapshot), so the state being replaced has to be
        # archived now, before the build inserts anything. Never blocks the build.
        from src.db.snapshot_archive import archive_snapshot

        with conn.cursor() as cur:
            cur.execute("SELECT active_snapshot_id FROM projects WHERE project_id = %s", (project_id,))
            current = cur.fetchone()
        if current and current["active_snapshot_id"]:
            archive_snapshot(conn, project_id, int(current["active_snapshot_id"]))
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO snapshots (project_id, status, trigger_type)
                VALUES (%s, 'building', %s)
                RETURNING snapshot_id
                """,
                (project_id, trigger_type),
            )
            snap_id = int(cur.fetchone()["snapshot_id"])
        conn.commit()
        return snap_id

    def carry_forward_other_sources(
        self,
        conn: psycopg.Connection,
        project_id: str,
        prev_snapshot_id: Optional[int],
        new_snapshot_id: int,
        replaced_source_type: str,
        commit: bool = True,
        replaced_source_id: Optional[str] = None,
    ) -> None:
        """
        Keep previously ingested sources of other types (e.g., preserve BRD units when ingesting a new repo commit,
        or preserve GitHub code units when ingesting a new BRD) visible inside the new atomic snapshot.
        When commit=False, executes inside the caller's publish transaction so active queries never lose rows mid-build.
        """
        if not prev_snapshot_id:
            return
        with conn.cursor() as cur:
            # Find source_ids from other source types
            # `replaced_source_id` lets several sources of one type (for example books) live side by side:
            # only that one source is replaced, the others of the same type are carried forward too.
            cur.execute(
                """
                SELECT source_id FROM sources
                WHERE project_id = %s AND (source_type <> %s OR (%s::text IS NOT NULL AND source_id <> %s))
                """,
                (project_id, replaced_source_type, replaced_source_id, replaced_source_id),
            )
            keep_ids = [r["source_id"] for r in cur.fetchall()]
            if not keep_ids:
                return

            cur.execute(
                """
                UPDATE knowledge_units ku
                SET snapshot_id = %s
                WHERE ku.project_id = %s
                  AND ku.snapshot_id = %s
                  AND ku.source_id = ANY(%s)
                  AND ku.valid_until IS NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM knowledge_units dup
                      WHERE dup.project_id = ku.project_id
                        AND dup.snapshot_id = %s
                        AND dup.unit_id = ku.unit_id
                  )
                """,
                (new_snapshot_id, project_id, prev_snapshot_id, keep_ids, new_snapshot_id),
            )
            cur.execute(
                """
                UPDATE outline_nodes o
                SET snapshot_id = %s
                WHERE o.project_id = %s
                  AND o.snapshot_id = %s
                  AND o.source_id = ANY(%s)
                  AND NOT EXISTS (
                      SELECT 1 FROM outline_nodes dup
                      WHERE dup.snapshot_id = %s AND dup.node_id = o.node_id
                  )
                """,
                (new_snapshot_id, project_id, prev_snapshot_id, keep_ids, new_snapshot_id),
            )
            cur.execute(
                """
                UPDATE requirements
                SET snapshot_id = %s
                WHERE project_id = %s
                  AND snapshot_id = %s
                  AND source_id = ANY(%s)
                  AND valid_until IS NULL
                """,
                (new_snapshot_id, project_id, prev_snapshot_id, keep_ids),
            )
            cur.execute(
                """
                UPDATE facts f
                SET snapshot_id = %s
                WHERE f.project_id = %s
                  AND f.snapshot_id = %s
                  AND f.valid_until IS NULL
                  AND f.fact_type <> %s
                  AND NOT EXISTS (
                      SELECT 1 FROM facts dup
                      WHERE dup.project_id = f.project_id
                        AND dup.snapshot_id = %s
                        AND dup.fact_id = f.fact_id
                  )
                """,
                (
                    new_snapshot_id,
                    project_id,
                    prev_snapshot_id,
                    "repo_fact" if replaced_source_type == "github_repo" else "brd_fact",
                    new_snapshot_id,
                ),
            )
            if replaced_source_type != "github_repo":
                cur.execute(
                    """
                    UPDATE kg_nodes SET snapshot_id = %s
                    WHERE project_id = %s AND snapshot_id = %s
                    """,
                    (new_snapshot_id, project_id, prev_snapshot_id),
                )
                cur.execute(
                    """
                    UPDATE kg_edges SET snapshot_id = %s
                    WHERE project_id = %s AND snapshot_id = %s
                    """,
                    (new_snapshot_id, project_id, prev_snapshot_id),
                )
        if commit:
            conn.commit()

    def restore_carried_rows(
        self,
        conn: psycopg.Connection,
        project_id: str,
        prev_snapshot_id: Optional[int],
        failed_snapshot_id: int,
        replaced_source_type: str,
        replaced_source_id: Optional[str] = None,
    ) -> None:
        """
        Undo carry_forward_other_sources after a failed build.

        carry_forward moves rows of the untouched sources into the building snapshot and commits.
        If the build then fails, those rows would stay attached to a snapshot that is never
        published, and the still-active previous snapshot would silently lose them. This moves
        them back so the active snapshot is whole again.
        """
        if not prev_snapshot_id:
            return
        try:
            conn.rollback()
        except Exception as exc:  # the statements below then fail loudly with the real cause; keep a trace of this one
            logger.warning("rollback before restoring carried rows failed: %s", exc)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT source_id FROM sources WHERE project_id = %s AND (source_type <> %s OR (%s::text IS NOT NULL AND source_id <> %s))",
                (project_id, replaced_source_type, replaced_source_id, replaced_source_id),
            )
            keep_ids = [r["source_id"] for r in cur.fetchall()]
            if not keep_ids:
                return
            cur.execute(
                """
                UPDATE knowledge_units SET snapshot_id = %s
                WHERE project_id = %s AND snapshot_id = %s
                  AND source_id = ANY(%s) AND valid_until IS NULL
                """,
                (prev_snapshot_id, project_id, failed_snapshot_id, keep_ids),
            )
            cur.execute(
                """
                UPDATE outline_nodes SET snapshot_id = %s
                WHERE project_id = %s AND snapshot_id = %s AND source_id = ANY(%s)
                """,
                (prev_snapshot_id, project_id, failed_snapshot_id, keep_ids),
            )
            cur.execute(
                """
                UPDATE requirements SET snapshot_id = %s
                WHERE project_id = %s AND snapshot_id = %s
                  AND source_id = ANY(%s) AND valid_until IS NULL
                """,
                (prev_snapshot_id, project_id, failed_snapshot_id, keep_ids),
            )
            cur.execute(
                """
                UPDATE facts SET snapshot_id = %s
                WHERE project_id = %s AND snapshot_id = %s
                  AND valid_until IS NULL AND fact_type <> %s
                """,
                (
                    prev_snapshot_id,
                    project_id,
                    failed_snapshot_id,
                    "repo_fact" if replaced_source_type == "github_repo" else "brd_fact",
                ),
            )
            if replaced_source_type != "github_repo":
                cur.execute(
                    "UPDATE kg_nodes SET snapshot_id = %s WHERE project_id = %s AND snapshot_id = %s",
                    (prev_snapshot_id, project_id, failed_snapshot_id),
                )
                cur.execute(
                    "UPDATE kg_edges SET snapshot_id = %s WHERE project_id = %s AND snapshot_id = %s",
                    (prev_snapshot_id, project_id, failed_snapshot_id),
                )
        conn.commit()

    def get_snapshot_kg_state(
        self,
        conn: psycopg.Connection,
        project_id: str,
        snapshot_id: Optional[int],
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Fetch kg_nodes and kg_edges for a snapshot (used by Agent 6 hash-diff sync)."""
        if not snapshot_id:
            return [], []
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT node_id, node_kind, name, community_id, source_path,
                       line_start, line_end, commit_sha, body_sha256, callers_sha256
                FROM kg_nodes
                WHERE project_id = %s AND snapshot_id = %s
                """,
                (project_id, snapshot_id),
            )
            nodes = list(cur.fetchall())
            cur.execute(
                """
                SELECT src_node_id, dst_node_id, edge_kind, provenance_tag, evidence_span
                FROM kg_edges
                WHERE project_id = %s AND snapshot_id = %s
                """,
                (project_id, snapshot_id),
            )
            edges = list(cur.fetchall())
        return nodes, edges

    def publish_snapshot(
        self,
        conn: psycopg.Connection,
        project_id: str,
        snapshot_id: int,
        active_embed_model: Optional[str],
        wiki_git_commit: Optional[str],
        stats: Dict[str, Any],
        prev_snapshot_id: Optional[int] = None,
        replaced_source_type: Optional[str] = None,
        replaced_source_id: Optional[str] = None,
    ) -> None:
        now = datetime.now(timezone.utc)
        if prev_snapshot_id and replaced_source_type:
            self.carry_forward_other_sources(
                conn,
                project_id=project_id,
                prev_snapshot_id=prev_snapshot_id,
                new_snapshot_id=snapshot_id,
                replaced_source_type=replaced_source_type,
                commit=False,
                replaced_source_id=replaced_source_id,
            )
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE snapshots
                SET status = 'published',
                    wiki_git_commit = %s,
                    stats_json = %s::jsonb,
                    published_at = %s
                WHERE snapshot_id = %s AND project_id = %s
                """,
                (wiki_git_commit, json.dumps(stats), now, snapshot_id, project_id),
            )
            cur.execute(
                """
                UPDATE projects
                SET active_snapshot_id = %s,
                    active_embed_model = COALESCE(%s, active_embed_model)
                WHERE project_id = %s
                """,
                (snapshot_id, active_embed_model, project_id),
            )
            # Retire superseded rows of the previous snapshot inside this SAME atomic commit
            # (prev_snapshot_id was archived to disk before the build started; untouched sources
            # were already carried forward above, so only replaced rows remain on prev_snapshot_id).
            if prev_snapshot_id and int(prev_snapshot_id) != int(snapshot_id):
                cur.execute(
                    "DELETE FROM knowledge_units WHERE project_id = %s AND snapshot_id = %s",
                    (project_id, prev_snapshot_id),
                )
                cur.execute(
                    "DELETE FROM outline_nodes WHERE project_id = %s AND snapshot_id = %s",
                    (project_id, prev_snapshot_id),
                )
                cur.execute(
                    "DELETE FROM facts WHERE project_id = %s AND snapshot_id = %s",
                    (project_id, prev_snapshot_id),
                )
        conn.commit()

    def mark_snapshot_failed(self, conn: psycopg.Connection, snapshot_id: int, error: str) -> None:
        # A failed statement leaves the transaction aborted; clear it or this UPDATE fails too.
        try:
            conn.rollback()
        except Exception as exc:  # the UPDATE below then fails loudly with the real cause; keep a trace of this one
            logger.warning("rollback before marking snapshot %s failed: %s", snapshot_id, exc)
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE snapshots
                SET status = 'failed',
                    stats_json = jsonb_set(stats_json, '{error}', to_jsonb(%s::text))
                WHERE snapshot_id = %s AND status <> 'published'
                """,
                (error[:1000], snapshot_id),
            )
        conn.commit()

    # ------------------------------------------------------------------
    # Sources, Units, Outline, Embeddings
    # ------------------------------------------------------------------
    def upsert_source(self, conn: psycopg.Connection, source: Dict[str, Any]) -> None:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO sources (
                    source_id, project_id, source_type, display_name, uri,
                    version_label, content_sha256, parser_name, parser_version,
                    page_count, pages_passed_gates, quarantined_pages, trust_tier, metadata
                ) VALUES (
                    %(source_id)s, %(project_id)s, %(source_type)s, %(display_name)s, %(uri)s,
                    %(version_label)s, %(content_sha256)s, %(parser_name)s, %(parser_version)s,
                    %(page_count)s, %(pages_passed_gates)s, %(quarantined_pages)s, %(trust_tier)s, %(metadata)s::jsonb
                )
                ON CONFLICT (source_id) DO UPDATE SET
                    version_label = EXCLUDED.version_label,
                    content_sha256 = EXCLUDED.content_sha256,
                    parser_name = EXCLUDED.parser_name,
                    parser_version = EXCLUDED.parser_version,
                    page_count = EXCLUDED.page_count,
                    pages_passed_gates = EXCLUDED.pages_passed_gates,
                    quarantined_pages = EXCLUDED.quarantined_pages,
                    metadata = EXCLUDED.metadata,
                    ingested_at = now()
                """,
                {
                    **source,
                    "metadata": json.dumps(source.get("metadata", {})),
                    "quarantined_pages": source.get("quarantined_pages", []),
                    "trust_tier": source.get("trust_tier", "raw_authoritative"),
                },
            )
        conn.commit()

    def register_embedding_model(
        self,
        conn: psycopg.Connection,
        model_id: str,
        provider: str,
        model_name: str,
        dimensions: int,
    ) -> None:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO embedding_models (model_id, provider, model_name, dimensions)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (model_id) DO UPDATE SET dimensions = EXCLUDED.dimensions
                """,
                (model_id, provider, model_name, dimensions),
            )
        conn.commit()

    def insert_units(self, conn: psycopg.Connection, units: List[Dict[str, Any]]) -> None:
        if not units:
            return
        units = [_with_capped_index(u) for u in units]
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO knowledge_units (
                    unit_id, project_id, snapshot_id, source_id, unit_type,
                    parent_unit_id, outline_node_id, symbol_or_path, heading_path,
                    content, context_prefix, indexed_text, content_sha256,
                    commit_sha, line_start, line_end, pdf_page_start, pdf_page_end,
                    printed_page_label, bbox_json, parser_version, is_generated,
                    trust_tier, scope, metadata
                ) VALUES (
                    %(unit_id)s, %(project_id)s, %(snapshot_id)s, %(source_id)s, %(unit_type)s,
                    %(parent_unit_id)s, %(outline_node_id)s, %(symbol_or_path)s, %(heading_path)s,
                    %(content)s, %(context_prefix)s, %(indexed_text)s, %(content_sha256)s,
                    %(commit_sha)s, %(line_start)s, %(line_end)s, %(pdf_page_start)s, %(pdf_page_end)s,
                    %(printed_page_label)s, %(bbox_json)s::jsonb, %(parser_version)s, %(is_generated)s,
                    %(trust_tier)s, %(scope)s, %(metadata)s::jsonb
                )
                ON CONFLICT (project_id, snapshot_id, unit_id) DO UPDATE SET
                    content = EXCLUDED.content,
                    context_prefix = EXCLUDED.context_prefix,
                    indexed_text = EXCLUDED.indexed_text,
                    content_sha256 = EXCLUDED.content_sha256,
                    trust_tier = EXCLUDED.trust_tier,
                    metadata = EXCLUDED.metadata,
                    valid_until = NULL
                """,
                [
                    {
                        "parent_unit_id": None,
                        "outline_node_id": None,
                        "symbol_or_path": None,
                        "heading_path": None,
                        "context_prefix": None,
                        "commit_sha": None,
                        "line_start": None,
                        "line_end": None,
                        "pdf_page_start": None,
                        "pdf_page_end": None,
                        "printed_page_label": None,
                        "is_generated": False,
                        "trust_tier": "raw_authoritative",
                        "scope": "default",
                        **u,
                        "bbox_json": json.dumps(u["bbox_json"]) if u.get("bbox_json") else None,
                        "metadata": json.dumps(u.get("metadata", {})),
                    }
                    for u in units
                ],
            )
        conn.commit()

    def get_cached_embeddings(
        self,
        conn: psycopg.Connection,
        project_id: str,
        model_id: str,
        hashes: List[str],
    ) -> Dict[str, List[float]]:
        """Return already-computed vectors keyed by content_sha256 to avoid redundant embedding API calls."""
        if not hashes:
            return {}
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT ON (content_sha256) content_sha256, embedding_arr
                FROM unit_embeddings
                WHERE project_id = %s
                  AND model_id = %s
                  AND content_sha256 = ANY(%s)
                  AND embed_status = 'ready'
                  AND embedding_arr IS NOT NULL
                """,
                (project_id, model_id, list(set(hashes))),
            )
            return {r["content_sha256"]: list(r["embedding_arr"]) for r in cur.fetchall()}

    def upsert_embeddings(
        self,
        conn: psycopg.Connection,
        rows: List[Tuple[str, str, str, str, List[float]]],
        caps: Optional[PostgresCapabilities] = None,
    ) -> None:
        """Upsert (project_id, unit_id, model_id, content_sha256, vector) rows."""
        if not rows:
            return
        caps = caps or detect_capabilities(conn)
        with conn.cursor() as cur:
            if caps.has_pgvector:
                cur.executemany(
                    """
                    INSERT INTO unit_embeddings (
                        project_id, unit_id, model_id, content_sha256,
                        embedding_arr, embedding_halfvec, embed_status, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s::halfvec, 'ready', now())
                    ON CONFLICT (project_id, unit_id, model_id) DO UPDATE SET
                        content_sha256 = EXCLUDED.content_sha256,
                        embedding_arr = EXCLUDED.embedding_arr,
                        embedding_halfvec = EXCLUDED.embedding_halfvec,
                        embed_status = 'ready',
                        updated_at = now()
                    """,
                    [
                        (
                            pid,
                            uid,
                            mid,
                            chash,
                            vec,
                            "[" + ",".join(f"{x:.6f}" for x in vec) + "]",
                        )
                        for pid, uid, mid, chash, vec in rows
                    ],
                )
            else:
                cur.executemany(
                    """
                    INSERT INTO unit_embeddings (
                        project_id, unit_id, model_id, content_sha256,
                        embedding_arr, embed_status, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, 'ready', now())
                    ON CONFLICT (project_id, unit_id, model_id) DO UPDATE SET
                        content_sha256 = EXCLUDED.content_sha256,
                        embedding_arr = EXCLUDED.embedding_arr,
                        embed_status = 'ready',
                        updated_at = now()
                    """,
                    rows,
                )
        conn.commit()

    def delete_embeddings(self, conn: psycopg.Connection, project_id: str, model_id: str, unit_ids: List[str]) -> int:
        """Remove the vectors of these units for one model. Used for a unit whose new text could not be embedded at all, so
        that it does not keep a stale vector of its OLD text while every report says it has none."""
        if not unit_ids:
            return 0
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM unit_embeddings WHERE project_id = %s AND model_id = %s AND unit_id = ANY(%s)",
                (project_id, model_id, list(unit_ids)),
            )
            n = cur.rowcount or 0
        conn.commit()
        return n

    def insert_outline_nodes(self, conn: psycopg.Connection, nodes: List[Dict[str, Any]]) -> None:
        if not nodes:
            return
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO outline_nodes (
                    node_id, project_id, snapshot_id, source_id, parent_node_id,
                    section_number, title, level, page_start, page_end,
                    printed_page_label, summary, is_generated
                ) VALUES (
                    %(node_id)s, %(project_id)s, %(snapshot_id)s, %(source_id)s, %(parent_node_id)s,
                    %(section_number)s, %(title)s, %(level)s, %(page_start)s, %(page_end)s,
                    %(printed_page_label)s, %(summary)s, %(is_generated)s
                )
                ON CONFLICT (snapshot_id, node_id) DO UPDATE SET
                    title = EXCLUDED.title,
                    page_start = EXCLUDED.page_start,
                    page_end = EXCLUDED.page_end,
                    summary = EXCLUDED.summary
                """,
                nodes,
            )
        conn.commit()

    def insert_kg(
        self,
        conn: psycopg.Connection,
        nodes: List[Dict[str, Any]],
        edges: List[Dict[str, Any]],
    ) -> None:
        with conn.cursor() as cur:
            if nodes:
                cur.executemany(
                    """
                    INSERT INTO kg_nodes (
                        project_id, snapshot_id, node_id, node_kind, name,
                        community_id, source_path, line_start, line_end,
                        commit_sha, body_sha256, callers_sha256, properties
                    ) VALUES (
                        %(project_id)s, %(snapshot_id)s, %(node_id)s, %(node_kind)s, %(name)s,
                        %(community_id)s, %(source_path)s, %(line_start)s, %(line_end)s,
                        %(commit_sha)s, %(body_sha256)s, %(callers_sha256)s, %(properties)s::jsonb
                    )
                    ON CONFLICT (project_id, snapshot_id, node_id) DO NOTHING
                    """,
                    [{**n, "properties": json.dumps(n.get("properties", {}))} for n in nodes],
                )
            if edges:
                cur.executemany(
                    """
                    INSERT INTO kg_edges (
                        project_id, snapshot_id, src_node_id, dst_node_id,
                        edge_kind, scope, provenance_tag, confidence, evidence_span, properties
                    ) VALUES (
                        %(project_id)s, %(snapshot_id)s, %(src_node_id)s, %(dst_node_id)s,
                        %(edge_kind)s, %(scope)s, %(provenance_tag)s, %(confidence)s, %(evidence_span)s,
                        %(properties)s::jsonb
                    )
                    ON CONFLICT (project_id, snapshot_id, src_node_id, dst_node_id, edge_kind, scope) DO NOTHING
                    """,
                    [
                        {
                            **e,
                            "scope": e.get("scope", "global"),
                            "properties": json.dumps(e.get("properties") or {}, default=str),
                        }
                        for e in edges
                    ],
                )
        conn.commit()

    def insert_requirements(self, conn: psycopg.Connection, reqs: List[Dict[str, Any]]) -> None:
        if not reqs:
            return
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO requirements (
                    req_uid, project_id, snapshot_id, source_id, section_anchor,
                    title, statement, normative_sha256, category, status,
                    pdf_page_start, pdf_page_end, evidence_unit_id
                ) VALUES (
                    %(req_uid)s, %(project_id)s, %(snapshot_id)s, %(source_id)s, %(section_anchor)s,
                    %(title)s, %(statement)s, %(normative_sha256)s, %(category)s, %(status)s,
                    %(pdf_page_start)s, %(pdf_page_end)s, %(evidence_unit_id)s
                )
                ON CONFLICT (project_id, req_uid, valid_from) DO NOTHING
                """,
                reqs,
            )
        conn.commit()

    def insert_facts(self, conn: psycopg.Connection, facts: List[Dict[str, Any]]) -> None:
        if not facts:
            return
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO facts (
                    fact_id, project_id, snapshot_id, fact_type, subject_key,
                    predicate, object_value, evidence_unit_id, evidence_span,
                    confidence_tag, scope
                ) VALUES (
                    %(fact_id)s, %(project_id)s, %(snapshot_id)s, %(fact_type)s, %(subject_key)s,
                    %(predicate)s, %(object_value)s::jsonb, %(evidence_unit_id)s, %(evidence_span)s,
                    %(confidence_tag)s, %(scope)s
                )
                ON CONFLICT (project_id, snapshot_id, fact_id) DO UPDATE SET
                    object_value = EXCLUDED.object_value
                """,
                [{**f, "object_value": json.dumps(f.get("object_value"))} for f in facts],
            )
        conn.commit()

    def get_snapshot_units(
        self,
        conn: psycopg.Connection,
        project_id: str,
        snapshot_id: int,
    ) -> List[Dict[str, Any]]:
        """Fetch persisted knowledge_units for a staging/active snapshot (used when resuming after the units step)."""
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT unit_id, source_id, unit_type, symbol_or_path, heading_path,
                       content, context_prefix, indexed_text, content_sha256,
                       pdf_page_start, pdf_page_end, is_generated, trust_tier, metadata
                FROM knowledge_units
                WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL
                ORDER BY unit_id
                """,
                (project_id, snapshot_id),
            )
            return [dict(r) for r in cur.fetchall()]

    def get_snapshot_brd_state(
        self,
        conn: psycopg.Connection,
        project_id: str,
        snapshot_id: int,
        source_id: str,
    ) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Fetch persisted source, outline_nodes, and requirements for a staged BRD snapshot on resume."""
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM sources WHERE project_id = %s AND source_id = %s",
                (project_id, source_id),
            )
            src = cur.fetchone()
            cur.execute(
                """
                SELECT * FROM outline_nodes
                WHERE project_id = %s AND snapshot_id = %s AND source_id = %s
                ORDER BY page_start, node_id
                """,
                (project_id, snapshot_id, source_id),
            )
            outline = [dict(r) for r in cur.fetchall()]
            cur.execute(
                """
                SELECT * FROM requirements
                WHERE project_id = %s AND snapshot_id = %s AND source_id = %s AND valid_until IS NULL
                ORDER BY req_uid
                """,
                (project_id, snapshot_id, source_id),
            )
            reqs = [dict(r) for r in cur.fetchall()]
        return (dict(src) if src else None), outline, reqs
