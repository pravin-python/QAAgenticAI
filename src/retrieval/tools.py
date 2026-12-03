from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from src.config import get_settings
from src.db.connection import get_connection
from src.db.repository import KnowledgeRepository
from src.ingestion.git_ingestor import read_repo_lines
from src.retrieval.evidence import code_citation, doc_citation, get_ledger, normalize_path
from src.retrieval.hybrid_search import hybrid_search


def _count(cur: Any, sql: str, params: tuple) -> int:
    cur.execute(sql, params)
    return int(cur.fetchone()["cnt"])


def list_projects() -> Dict[str, Any]:
    """
    List all ingested projects in the Knowledge Base along with their active snapshot IDs
    and source counts. Call this first if the user did not specify a project_id.
    """
    repo = KnowledgeRepository()
    rows = repo.list_projects()
    return {
        "projects": [
            {
                "project_id": r["project_id"],
                "name": r["name"],
                "active_snapshot_id": r["active_snapshot_id"],
                "source_count": int(r["source_count"]),
                "wiki_path": r["wiki_path"],
            }
            for r in rows
        ]
    }


def search(
    project_id: str,
    query: str,
    scope: str = "all",
    top_k: int = 8,
    merge_siblings: bool = False,
) -> Dict[str, Any]:
    """
    Unified hybrid search over the project's active knowledge snapshot.
    Automatically handles Hinglish-to-English rewriting, BM25/FTS keyword search,
    symbol trigram matching, dense vector search, RRF fusion, and cross-encoder reranking.

    Args:
        project_id: Project slug (e.g. 'demo-project').
        query: Natural language, Hinglish, requirement ID, or code symbol query.
        scope: Filter results to 'all', 'code', 'brd', or 'wiki'.
        top_k: Number of top passages to return (1-20).
        merge_siblings: Set True for dense multi-paragraph BRD questions to merge sibling chunks under the same section.
    """
    bounded_k = max(1, min(int(top_k), 20))
    return hybrid_search(
        project_id=project_id,
        query=query,
        scope=scope,
        top_k=bounded_k,
        merge_siblings=bool(merge_siblings),
    )


def read_source(
    project_id: str,
    ref: str,
    start_line: int = 1,
    end_line: int = 120,
) -> Dict[str, Any]:
    """
    Read exact verbatim source evidence from the immutable raw store or active snapshot.
    Always call this before making factual claims so you can cite exact `file:line@commit`
    or exact BRD pages rather than relying on wiki summaries.

    Args:
        project_id: Project slug.
        ref: Either a `unit_id` (starts with 'u_'), a wiki path ('PROJECT_OVERVIEW.md', 'INDEX.md', 'modules/...'),
             a code file path ('src/auth/login.py'), or a BRD page reference ('brd_page:12').
        start_line: 1-based starting line number (for code files).
        end_line: 1-based ending line number (for code files).
    """
    settings = get_settings()
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT active_snapshot_id, wiki_path FROM projects WHERE project_id = %s", (project_id,))
            proj = cur.fetchone()
            if not proj or not proj["active_snapshot_id"]:
                return {"error": f"No active snapshot for project '{project_id}'."}
            snap_id = int(proj["active_snapshot_id"])

            # 1. Exact unit_id lookup
            if ref.startswith("u_"):
                cur.execute(
                    """
                    SELECT unit_id, source_id, unit_type, symbol_or_path, heading_path,
                           content, commit_sha, line_start, line_end, pdf_page_start, pdf_page_end,
                           is_generated, trust_tier
                    FROM knowledge_units
                    WHERE project_id = %s AND unit_id = %s
                      AND snapshot_id = %s AND valid_until IS NULL
                    """,
                    (project_id, ref, snap_id),
                )
                row = cur.fetchone()
                if not row:
                    return {"error": f"Unit '{ref}' not found in the active snapshot of project '{project_id}'."}
                ledger = get_ledger()
                citation = None
                citable = False
                if row["unit_type"] in {"code_symbol", "code_file"} and row["commit_sha"] and row["line_start"]:
                    path_only = (row["symbol_or_path"] or "").split("::")[0]
                    l_end = row["line_end"] or row["line_start"]
                    citation = code_citation(path_only, row["line_start"], l_end, row["commit_sha"])
                    citable = not row["is_generated"]
                    if citable and ledger is not None:
                        ledger.add_code(path_only, row["line_start"], l_end, row["commit_sha"], origin="read_source")
                elif row["pdf_page_start"] and row["unit_type"] != "wiki_chunk":
                    p_end = row["pdf_page_end"] or row["pdf_page_start"]
                    citation = doc_citation(row["source_id"], row["pdf_page_start"], p_end)
                    citable = not row["is_generated"]
                    if citable and ledger is not None:
                        ledger.add_doc(row["source_id"], row["pdf_page_start"], p_end, origin="read_source")
                return {
                    "source_type": row["unit_type"],
                    "ref": row["symbol_or_path"] or row["unit_id"],
                    "citation": citation,
                    "citable": citable,
                    "commit_sha": row["commit_sha"],
                    "line_start": row["line_start"],
                    "line_end": row["line_end"],
                    "pdf_page_start": row["pdf_page_start"],
                    "pdf_page_end": row["pdf_page_end"],
                    "is_generated": row["is_generated"],
                    "content": row["content"],
                }

            # 2. BRD / Document page lookup (accepts 'brd_page:12', 'doc:<source_id> p.12-13',
            #    or 'brd_page:<source_id> p.12-13')
            ref_clean = ref.strip().strip("[]")
            if ref_clean.lower().startswith(("brd_page:", "doc:")):
                import re as _re

                body = ref_clean.split(":", 1)[1].strip()
                m_src_page = _re.match(r"^([A-Za-z0-9_.-]+)\s+p\.?\s*(\d+)(?:\s*-\s*(\d+))?$", body, _re.I)
                m_num = _re.match(r"^(?:p\.?\s*)?(\d+)(?:\s*-\s*(\d+))?$", body, _re.I)
                source_filter: Optional[str] = None
                if m_src_page:
                    source_filter = m_src_page.group(1)
                    page_start = int(m_src_page.group(2))
                    page_end = int(m_src_page.group(3) or page_start)
                elif m_num:
                    page_start = int(m_num.group(1))
                    page_end = int(m_num.group(2) or page_start)
                else:
                    return {
                        "error": f"Invalid BRD/document ref '{ref}'. Use 'brd_page:<page>' or 'doc:<source_id> p.<page>'."
                    }

                sql_params: List[Any] = [project_id, snap_id, page_end, page_start]
                src_clause = ""
                if source_filter:
                    src_clause = "AND source_id = %s"
                    sql_params.append(source_filter)
                cur.execute(
                    f"""
                    SELECT unit_id, source_id, symbol_or_path, heading_path, content,
                           pdf_page_start, pdf_page_end, is_generated
                    FROM knowledge_units
                    WHERE project_id = %s
                      AND snapshot_id = %s
                      AND valid_until IS NULL
                      AND unit_type IN ('brd_section', 'brd_table')
                      AND pdf_page_start <= %s AND pdf_page_end >= %s
                      {src_clause}
                    ORDER BY unit_id
                    """,
                    sql_params,
                )
                rows = cur.fetchall()
                if not rows:
                    return {"error": f"No BRD units found covering pages {page_start}-{page_end}."}
                ledger = get_ledger()
                sections = []
                for r in rows:
                    if ledger is not None and not r["is_generated"]:
                        ledger.add_doc(r["source_id"], r["pdf_page_start"], r["pdf_page_end"], origin="read_source")
                    sections.append(
                        {
                            "unit_id": r["unit_id"],
                            "source_id": r["source_id"],
                            "heading_path": r["heading_path"],
                            "pages": f"{r['pdf_page_start']}-{r['pdf_page_end']}",
                            "citation": doc_citation(r["source_id"], r["pdf_page_start"], r["pdf_page_end"]),
                            "citable": not r["is_generated"],
                            "content": r["content"],
                        }
                    )
                return {
                    "source_type": "brd_page",
                    "page_start": page_start,
                    "page_end": page_end,
                    "sections": sections,
                }

            # 3. Wiki file lookup (PROJECT_OVERVIEW.md, INDEX.md, outline/..., modules/...)
            wiki_dir = Path(proj["wiki_path"]) if proj.get("wiki_path") else (settings.wiki_dir / project_id)
            wiki_candidate = (wiki_dir / ref.lstrip("/")).resolve()
            if (
                str(wiki_candidate).startswith(str(wiki_dir.resolve()))
                and wiki_candidate.is_file()
            ):
                return {
                    "source_type": "wiki_navigation_aid",
                    "warning": "Navigation aid only — cite raw code/BRD spans in final answers.",
                    "ref": ref,
                    "content": wiki_candidate.read_text(encoding="utf-8", errors="replace")[:12000],
                }

            # 4. Raw code file lookup from the Git mirror, pinned to the commit the ACTIVE snapshot
            #    was built from. The newest ingested commit is not used: while a new snapshot is
            #    building, search still serves the old one, and both tools must agree on a version.
            clean_path = normalize_path(ref.split("@")[0].split(":")[0])
            cur.execute(
                """
                SELECT source_id, commit_sha
                FROM knowledge_units
                WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL
                  AND unit_type IN ('code_symbol', 'code_file')
                  AND commit_sha IS NOT NULL
                ORDER BY (symbol_or_path = %s OR symbol_or_path LIKE %s) DESC
                LIMIT 1
                """,
                (project_id, snap_id, clean_path, clean_path + "::%"),
            )
            pinned = cur.fetchone()
            if not pinned:
                return {"error": f"No repository code in the active snapshot of project '{project_id}'."}

            commit_sha = pinned["commit_sha"]
            cur.execute("SELECT metadata FROM sources WHERE source_id = %s", (pinned["source_id"],))
            src = cur.fetchone() or {}
            mirror_dir = Path((src.get("metadata") or {}).get("mirror_dir") or (settings.raw_dir / project_id / "git_mirror"))
            first = max(1, int(start_line))
            last = max(first, int(end_line))
            try:
                numbered = read_repo_lines(
                    mirror_dir,
                    clean_path,
                    start_line=first,
                    end_line=last,
                    commit_sha=commit_sha,
                    allow_worktree_fallback=False,
                )
            except FileNotFoundError as exc:
                return {"error": str(exc)}
            if not numbered:
                return {"error": f"{clean_path} has no lines in range {first}-{last} at commit {commit_sha[:10]}."}

            # Record the range actually returned (the file may be shorter than requested).
            actual_last = int(numbered.rsplit("\n", 1)[-1].split(":", 1)[0])
            ledger = get_ledger()
            if ledger is not None:
                ledger.add_code(clean_path, first, actual_last, commit_sha, origin="read_source")
            return {
                "source_type": "raw_code",
                "citation": code_citation(clean_path, first, actual_last, commit_sha),
                "citable": True,
                "commit_sha": commit_sha,
                "content": numbered,
            }


def graph(
    project_id: str,
    operation: str,
    target: str = "",
    depth: int = 2,
) -> Dict[str, Any]:
    """
    Query the deterministic AST code knowledge graph for structural dependencies.

    Args:
        project_id: Project slug.
        operation: One of 'callers', 'callees', 'affected', 'community_members', 'communities'.
        target: Symbol name, file path, node_id, or community slug.
        depth: Traversal hops (1-4) for 'affected' queries.
    """
    settings = get_settings()
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT active_snapshot_id FROM projects WHERE project_id = %s", (project_id,))
            proj = cur.fetchone()
            if not proj or not proj["active_snapshot_id"]:
                return {"error": f"No active snapshot for project '{project_id}'."}
            snap_id = int(proj["active_snapshot_id"])

            op = operation.lower().strip()
            if op == "communities":
                cur.execute(
                    """
                    SELECT community_id, COUNT(*) AS node_count
                    FROM kg_nodes
                    WHERE project_id = %s AND snapshot_id = %s
                    GROUP BY community_id
                    ORDER BY node_count DESC
                    """,
                    (project_id, snap_id),
                )
                return {"project_id": project_id, "snapshot_id": snap_id, "communities": list(cur.fetchall())}

            if op == "community_members":
                cur.execute(
                    """
                    SELECT node_id, node_kind, name, source_path, line_start, line_end, commit_sha
                    FROM kg_nodes
                    WHERE project_id = %s AND snapshot_id = %s AND community_id ILIKE %s
                    ORDER BY source_path, line_start
                    LIMIT 60
                    """,
                    (project_id, snap_id, f"%{target}%"),
                )
                return {"community": target, "members": list(cur.fetchall())}

            # Resolve target node(s)
            cur.execute(
                """
                SELECT node_id, node_kind, name, source_path, line_start, line_end, community_id
                FROM kg_nodes
                WHERE project_id = %s AND snapshot_id = %s
                  AND (node_id = %s OR name ILIKE %s OR source_path ILIKE %s)
                LIMIT 10
                """,
                (project_id, snap_id, target, f"%{target}%", f"%{target}%"),
            )
            matched_nodes = list(cur.fetchall())
            if not matched_nodes:
                return {"operation": op, "target": target, "matches": [], "message": "No matching code node found."}

            node_ids = [n["node_id"] for n in matched_nodes]

            if op == "callers":
                cur.execute(
                    """
                    SELECT e.edge_kind, e.provenance_tag, e.confidence, e.evidence_span,
                           n.node_id, n.name, n.source_path, n.line_start, n.line_end
                    FROM kg_edges e
                    JOIN kg_nodes n
                      ON n.project_id = e.project_id AND n.snapshot_id = e.snapshot_id AND n.node_id = e.src_node_id
                    WHERE e.project_id = %s AND e.snapshot_id = %s AND e.dst_node_id = ANY(%s)
                    LIMIT 40
                    """,
                    (project_id, snap_id, node_ids),
                )
                return {"operation": op, "matched_nodes": matched_nodes, "callers": list(cur.fetchall())}

            if op == "callees":
                cur.execute(
                    """
                    SELECT e.edge_kind, e.provenance_tag, e.confidence, e.evidence_span,
                           n.node_id, n.name, n.source_path, n.line_start, n.line_end
                    FROM kg_edges e
                    JOIN kg_nodes n
                      ON n.project_id = e.project_id AND n.snapshot_id = e.snapshot_id AND n.node_id = e.dst_node_id
                    WHERE e.project_id = %s AND e.snapshot_id = %s AND e.src_node_id = ANY(%s)
                    LIMIT 40
                    """,
                    (project_id, snap_id, node_ids),
                )
                return {"operation": op, "matched_nodes": matched_nodes, "callees": list(cur.fetchall())}

            if op == "affected":
                hops = max(1, min(int(depth), 4))
                cur.execute(
                    """
                    WITH RECURSIVE impacted(node_id, hop) AS (
                        SELECT unnest(%s::text[]), 0
                        UNION
                        SELECT e.src_node_id, i.hop + 1
                        FROM kg_edges e
                        JOIN impacted i ON e.dst_node_id = i.node_id
                        WHERE e.project_id = %s AND e.snapshot_id = %s AND i.hop < %s
                    )
                    SELECT DISTINCT n.node_id, n.node_kind, n.name, n.source_path,
                                    n.line_start, n.line_end, n.community_id, MIN(i.hop) AS min_hop
                    FROM impacted i
                    JOIN kg_nodes n
                      ON n.project_id = %s AND n.snapshot_id = %s AND n.node_id = i.node_id
                    WHERE i.hop > 0
                    GROUP BY n.node_id, n.node_kind, n.name, n.source_path, n.line_start, n.line_end, n.community_id
                    ORDER BY min_hop, n.source_path
                    LIMIT 60
                    """,
                    (node_ids, project_id, snap_id, hops, project_id, snap_id),
                )
                return {"operation": op, "matched_nodes": matched_nodes, "affected": list(cur.fetchall())}

            return {"error": f"Unknown graph operation '{operation}'. Use callers|callees|affected|community_members|communities."}


def query_facts(
    project_id: str,
    query_type: str,
    filter_value: str = "",
) -> Dict[str, Any]:
    """
    Execute exact deterministic SQL queries for counting, listing, and structured lookups
    (never approximate counts with vector search).

    Args:
        project_id: Project slug.
        query_type: One of 'summary', 'sources', 'requirements', 'outline', 'endpoints', 'tech_stack', 'files', 'modules'.
        filter_value: Optional substring filter (e.g., requirement ID 'REQ-001', category, or file path filter).
    """
    settings = get_settings()
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT active_snapshot_id, active_embed_model FROM projects WHERE project_id = %s", (project_id,))
            proj = cur.fetchone()
            if not proj or not proj["active_snapshot_id"]:
                return {"error": f"No active snapshot for project '{project_id}'."}
            snap_id = int(proj["active_snapshot_id"])
            qt = query_type.lower().strip()
            flt = filter_value.strip()

            if qt == "summary":
                cur.execute("SELECT COUNT(*) AS cnt FROM sources WHERE project_id = %s", (project_id,))
                src_cnt = int(cur.fetchone()["cnt"])
                cur.execute(
                    "SELECT COUNT(*) AS cnt FROM knowledge_units WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL",
                    (project_id, snap_id),
                )
                unit_cnt = int(cur.fetchone()["cnt"])
                cur.execute(
                    "SELECT COUNT(*) AS cnt FROM requirements WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL",
                    (project_id, snap_id),
                )
                req_cnt = int(cur.fetchone()["cnt"])
                cur.execute(
                    "SELECT COUNT(*) AS cnt FROM kg_nodes WHERE project_id = %s AND snapshot_id = %s AND node_kind = 'file'",
                    (project_id, snap_id),
                )
                file_cnt = int(cur.fetchone()["cnt"])
                cur.execute(
                    "SELECT COUNT(DISTINCT community_id) AS cnt FROM kg_nodes WHERE project_id = %s AND snapshot_id = %s",
                    (project_id, snap_id),
                )
                mod_cnt = int(cur.fetchone()["cnt"])
                return {
                    "project_id": project_id,
                    "active_snapshot_id": snap_id,
                    "active_embed_model": proj["active_embed_model"],
                    "counts": {
                        "sources": src_cnt,
                        "files": file_cnt,
                        "modules": mod_cnt,
                        "requirements": req_cnt,
                        "knowledge_units": unit_cnt,
                    },
                }

            if qt == "sources":
                cur.execute(
                    """
                    SELECT source_id, source_type, display_name, version_label,
                           parser_version, page_count, pages_passed_gates, quarantined_pages
                    FROM sources WHERE project_id = %s ORDER BY ingested_at DESC
                    """,
                    (project_id,),
                )
                return {"sources": list(cur.fetchall())}

            if qt == "requirements":
                like = f"%{flt}%"
                where = """
                    FROM requirements
                    WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL
                      AND (%s = '' OR req_uid ILIKE %s OR statement ILIKE %s OR title ILIKE %s OR category ILIKE %s)
                """
                params = (project_id, snap_id, flt, like, like, like, like)
                total = _count(cur, "SELECT COUNT(*) AS cnt " + where, params)
                cur.execute(
                    """
                    SELECT req_uid, source_id, category, status, title, statement,
                           section_anchor, pdf_page_start, pdf_page_end, evidence_unit_id
                    """
                    + where
                    + " ORDER BY req_uid LIMIT 60",
                    params,
                )
                rows = [dict(r) for r in cur.fetchall()]
                ledger = get_ledger()
                for r in rows:
                    if r.get("pdf_page_start"):
                        p_end = r.get("pdf_page_end") or r["pdf_page_start"]
                        r["citation"] = doc_citation(r["source_id"], r["pdf_page_start"], p_end)
                        if ledger is not None:
                            ledger.add_doc(r["source_id"], r["pdf_page_start"], p_end, origin="facts")
                return {
                    "count": total,
                    "returned": len(rows),
                    "truncated": total > len(rows),
                    "requirements": rows,
                }

            if qt == "outline":
                cur.execute(
                    """
                    SELECT node_id, section_number, title, level, page_start, page_end, summary
                    FROM outline_nodes
                    WHERE project_id = %s AND snapshot_id = %s
                      AND (%s = '' OR title ILIKE %s OR section_number ILIKE %s)
                    ORDER BY page_start, node_id
                    LIMIT 100
                    """,
                    (project_id, snap_id, flt, f"%{flt}%", f"%{flt}%"),
                )
                return {"outline": list(cur.fetchall())}

            if qt in {"endpoints", "tech_stack"}:
                ft = "endpoint" if qt == "endpoints" else "tech_stack"
                where = """
                    FROM facts
                    WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL AND fact_type = %s
                      AND (%s = '' OR subject_key ILIKE %s)
                """
                params = (project_id, snap_id, ft, flt, f"%{flt}%")
                total = _count(cur, "SELECT COUNT(*) AS cnt " + where, params)
                cur.execute(
                    "SELECT subject_key, predicate, object_value, evidence_span, confidence_tag "
                    + where
                    + " ORDER BY subject_key LIMIT 100",
                    params,
                )
                rows = list(cur.fetchall())
                ledger = get_ledger()
                if ledger is not None:
                    for r in rows:
                        # evidence_span is a parser-written `path:line@commit` pointer
                        ledger.add_citation_string(r.get("evidence_span"), origin="facts")
                return {"count": total, "returned": len(rows), "truncated": total > len(rows), qt: rows}

            if qt == "files":
                where = """
                    FROM kg_nodes
                    WHERE project_id = %s AND snapshot_id = %s AND node_kind = 'file'
                      AND (%s = '' OR source_path ILIKE %s)
                """
                params = (project_id, snap_id, flt, f"%{flt}%")
                total = _count(cur, "SELECT COUNT(*) AS cnt " + where, params)
                cur.execute(
                    "SELECT source_path, community_id, line_end AS line_count, commit_sha "
                    + where
                    + " ORDER BY source_path LIMIT 200",
                    params,
                )
                rows = list(cur.fetchall())
                return {"count": total, "returned": len(rows), "truncated": total > len(rows), "files": rows}

            if qt == "modules":
                cur.execute(
                    """
                    SELECT community_id AS module,
                           COUNT(*) FILTER (WHERE node_kind = 'file') AS file_count,
                           COUNT(*) FILTER (WHERE node_kind <> 'file') AS symbol_count
                    FROM kg_nodes
                    WHERE project_id = %s AND snapshot_id = %s
                    GROUP BY community_id
                    ORDER BY symbol_count DESC
                    """,
                    (project_id, snap_id),
                )
                rows = list(cur.fetchall())
                return {"count": len(rows), "modules": rows}

            return {
                "error": (
                    f"Unknown query_type '{query_type}'. "
                    "Use: summary | sources | requirements | outline | endpoints | tech_stack | files | modules."
                )
            }
