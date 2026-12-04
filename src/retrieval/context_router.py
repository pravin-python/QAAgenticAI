from __future__ import annotations

"""
CAG + RAG Tiered Context Router (`< 100K` tokens).

Safety contract (docs/reports/universal_knowledge_engine_multi_agent_system_architecture_execution_flow.md Sec 6 & 12):
  * Preloaded CAG units are NEVER dumped into the system prompt.
  * They are returned strictly as structured `tool_result` spans carrying exact citations
    (`[path:start-end@commit]` or `[doc:<source_id> p.X-Y]`) and registered into the
    per-question Evidence Ledger so the Citation Verifier checks every claim identically to RAG.
"""

from typing import Any, Dict, List, Optional

from src.config import AppSettings, get_settings
from src.db.connection import get_connection
from src.retrieval.evidence import code_citation, doc_citation, get_ledger

DEFAULT_CAG_TOKEN_THRESHOLD = 100_000
CHARS_PER_TOKEN = 4


def estimate_tokens_from_chars(total_chars: int) -> int:
    return max(0, int(total_chars) // CHARS_PER_TOKEN)


def estimate_snapshot_tokens(
    conn: Any,
    project_id: str,
    snapshot_id: int,
    unit_types: Optional[List[str]] = None,
    source_ids: Optional[List[str]] = None,
) -> int:
    """Estimate total tokens across active non-generated units in a snapshot."""
    clauses = ["project_id = %s", "snapshot_id = %s", "valid_until IS NULL", "is_generated = FALSE"]
    params: List[Any] = [project_id, snapshot_id]
    if unit_types:
        clauses.append("unit_type = ANY(%s)")
        params.append(unit_types)
    if source_ids:
        clauses.append("source_id = ANY(%s)")
        params.append(source_ids)
    with conn.cursor() as cur:
        cur.execute(f"SELECT COALESCE(SUM(LENGTH(content)), 0) AS chars FROM knowledge_units WHERE {' AND '.join(clauses)}", params)
        row = cur.fetchone()
    return estimate_tokens_from_chars(int((row or {}).get("chars") or 0))


def choose_retrieval_mode(estimated_tokens: int, *, cag_enabled: bool = False, threshold: int = DEFAULT_CAG_TOKEN_THRESHOLD) -> str:
    """
    Decide between 'cag' (full module/project preload as tool_result spans) and 'rag' (hybrid search).
    Eval-gated: `cag_enabled` defaults to False until golden-set eval validates the gain.
    """
    if cag_enabled and 0 < estimated_tokens <= threshold:
        return "cag"
    return "rag"


def build_cag_tool_results(
    project_id: str,
    *,
    scope: str = "all",
    source_ids: Optional[List[str]] = None,
    max_tokens: int = DEFAULT_CAG_TOKEN_THRESHOLD,
    settings: Optional[AppSettings] = None,
) -> Dict[str, Any]:
    """
    Preload all active raw units for a small project/module (< max_tokens) as citable `tool_result` blocks.
    Records every span into the active Evidence Ledger so citations stay strictly verified.
    """
    from src.retrieval.hybrid_search import _scope_unit_types

    settings = settings or get_settings()
    unit_types = _scope_unit_types(scope)

    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT active_snapshot_id FROM projects WHERE project_id = %s", (project_id,))
            proj = cur.fetchone()
            if not proj or not proj["active_snapshot_id"]:
                return {"project_id": project_id, "mode": "cag", "estimated_tokens": 0, "results": []}
            snap_id = int(proj["active_snapshot_id"])
            est = estimate_snapshot_tokens(conn, project_id, snap_id, unit_types, source_ids)
            if est > max_tokens:
                return {
                    "project_id": project_id,
                    "snapshot_id": snap_id,
                    "mode": "rag_required",
                    "estimated_tokens": est,
                    "threshold": max_tokens,
                    "results": [],
                }

            clauses = ["project_id = %s", "snapshot_id = %s", "valid_until IS NULL", "is_generated = FALSE"]
            params: List[Any] = [project_id, snap_id]
            if unit_types:
                clauses.append("unit_type = ANY(%s)")
                params.append(unit_types)
            if source_ids:
                clauses.append("source_id = ANY(%s)")
                params.append(source_ids)

            cur.execute(
                f"""
                SELECT unit_id, source_id, unit_type, symbol_or_path, heading_path,
                       content, commit_sha, line_start, line_end, pdf_page_start, pdf_page_end, trust_tier
                FROM knowledge_units
                WHERE {' AND '.join(clauses)}
                ORDER BY source_id, symbol_or_path, line_start NULLS LAST, pdf_page_start NULLS LAST, unit_id
                """,
                params,
            )
            rows = cur.fetchall()

    ledger = get_ledger()
    results: List[Dict[str, Any]] = []
    for u in rows:
        citable = False
        if u["unit_type"] in {"code_symbol", "code_file"} and u.get("commit_sha") and u.get("line_start"):
            path_only = (u.get("symbol_or_path") or "").split("::")[0]
            l_end = u.get("line_end") or u["line_start"]
            citation = code_citation(path_only, u["line_start"], l_end, u["commit_sha"])
            citable = True
            if ledger is not None:
                ledger.add_code(path_only, u["line_start"], l_end, u["commit_sha"], origin="cag_preload")
        elif u.get("pdf_page_start"):
            p_end = u.get("pdf_page_end") or u["pdf_page_start"]
            citation = doc_citation(u["source_id"], u["pdf_page_start"], p_end)
            citable = True
            if ledger is not None:
                ledger.add_doc(u["source_id"], u["pdf_page_start"], p_end, origin="cag_preload")
        else:
            citation = f"wiki:{u.get('symbol_or_path') or u['unit_id']} (navigation aid - verify raw source)"

        results.append({
            "unit_id": u["unit_id"],
            "unit_type": u["unit_type"],
            "citation": citation,
            "citable": citable,
            "symbol_or_path": u.get("symbol_or_path"),
            "heading_path": u.get("heading_path"),
            "trust_tier": u.get("trust_tier"),
            "excerpt": u["content"],
        })

    return {
        "project_id": project_id,
        "snapshot_id": snap_id,
        "mode": "cag",
        "estimated_tokens": est,
        "engines": {"routing": "cag_preload"},
        "degraded": [],
        "citation_rule": "Copy a result's `citation` string verbatim inside [ ]. Only results with citable=true are evidence.",
        "results": results,
    }


def should_use_cag(
    project_id: str,
    scope: str = "all",
    source_ids: Optional[List[str]] = None,
    settings: Optional[AppSettings] = None,
) -> bool:
    """
    Tier decision (Phase 5A item 3, eval-gated, OFF unless ENABLE_CAG_TIER): preload a scope with CAG only when it is ONE
    source (a single module / repo) and fits under CAG_TOKEN_THRESHOLD tokens. A scope with several sources (multi-repo)
    always goes to hybrid search (with the CRAG loop when that is on). Any error means "no": retrieval keeps working.
    """
    settings = settings or get_settings()
    if not getattr(settings, "enable_cag_tier", False):
        return False
    from src.retrieval.hybrid_search import _scope_unit_types

    try:
        unit_types = _scope_unit_types(scope)
        with get_connection(settings.database_url) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT active_snapshot_id FROM projects WHERE project_id = %s", (project_id,))
                proj = cur.fetchone()
                if not proj or not proj["active_snapshot_id"]:
                    return False
                clauses = ["project_id = %s", "snapshot_id = %s", "valid_until IS NULL", "is_generated = FALSE"]
                params: List[Any] = [project_id, int(proj["active_snapshot_id"])]
                if unit_types:
                    clauses.append("unit_type = ANY(%s)")
                    params.append(unit_types)
                if source_ids:
                    clauses.append("source_id = ANY(%s)")
                    params.append(source_ids)
                cur.execute(
                    f"SELECT COUNT(DISTINCT source_id) AS sources, COALESCE(SUM(LENGTH(content)), 0) AS chars "
                    f"FROM knowledge_units WHERE {' AND '.join(clauses)}",
                    params,
                )
                row = cur.fetchone() or {}
        if int(row.get("sources") or 0) != 1:
            return False
        tokens = estimate_tokens_from_chars(int(row.get("chars") or 0))
        return choose_retrieval_mode(tokens, cag_enabled=True, threshold=int(getattr(settings, "cag_token_threshold", DEFAULT_CAG_TOKEN_THRESHOLD))) == "cag"
    except Exception:
        return False
