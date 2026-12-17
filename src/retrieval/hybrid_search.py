from __future__ import annotations

import json
import os
import logging
import re
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from src.config import AppSettings, get_settings
from src.db.connection import PostgresCapabilities, detect_capabilities, get_connection
from src.ingestion.glossary import expand_query_with_glossary
from src.providers.registry import ProviderRegistry, get_provider_registry
from src.providers.usage_tracker import usage_scope
from src.providers.temperature import factual_complete
from src.retrieval.evidence import code_citation, doc_citation, get_ledger
from src.retrieval.crag import crag_search, score_kind
from src.retrieval.path_state import disabled_module_for, is_inactive_path, module_roots

logger = logging.getLogger(__name__)

RERANK_ATTEMPTS = 2  # one retry before falling back to the fusion order
# Candidates that go to the reranker. Count / list questions get a wider pool: on wpro only 6-8 of the 11 live events.xml files
# reached a pool of 50. Both can be set by env; the reranker scores the whole pool in one request.
CANDIDATE_POOL = int(os.getenv("SEARCH_CANDIDATE_POOL", "50") or 50)
ENUM_CANDIDATE_POOL = int(os.getenv("SEARCH_ENUM_CANDIDATE_POOL", "150") or 150)
RERANK_RETRY_DELAY_S = 0.8
_NAMES_INACTIVE = re.compile(r"(\bold\b|backup|\bbak\b|view---|dot[- ]?folder|view_preprocessed|pub/static|\.[A-Za-z]\w+/)", re.IGNORECASE)
_DESIGN_THEME_PATH = re.compile(r"^app/design/frontend/([A-Za-z0-9_]+/[A-Za-z0-9_]+)/")
_TEST_CODE_PATH = re.compile(r"(?:^|/)(?:dev/tests|Tests?|MFTF)(?:/|$)|Test\.php$", re.I)
_ADMIN_CODE_PATH = re.compile(r"(?:^|/)(?:adminhtml|Controller/Adminhtml|etc/adminhtml|lib/web/mage/backend)(?:/|$)", re.I)
_QUERY_WANTS_TEST = re.compile(r"\b(?:test|tests|testing|mftf|phpunit|testsuite|acceptance|integration)\b", re.I)
_QUERY_WANTS_ADMIN = re.compile(r"\b(?:admin|adminhtml|backend|system\.xml|acl|backoffice)\b", re.I)


def _active_theme_chain(project_id: str, settings: Optional[AppSettings] = None) -> set:
    """Lower-cased live theme + its theme.xml parent chain for `project_id`, or empty set when unconfigured."""
    try:
        from src.qa_gen.agentic.context_checks import RepoAtCommit
        from src.qa_gen.agentic.themes import chain, configured_theme

        live = configured_theme(project_id)
        if not live:
            return set()
        s = settings or get_settings()
        mirror = getattr(s, "raw_dir", None)
        mirror = (mirror / project_id / "git_mirror") if mirror else None
        if mirror and mirror.exists():
            names = chain(live, RepoAtCommit(mirror, "", worktree_is_commit=True))
            if names:
                return {n.lower() for n in names}
        return {live.lower()}
    except Exception:
        return set()


def _demote_reason(path: Optional[str], query: str, module_roots_map: Dict[str, Dict[str, Any]],
                   active_themes: set) -> Optional[str]:
    """Generic project-independent reason to rank a KB file below live storefront code unless the query asks for it."""
    p = (path or "").split("::")[0].replace("\\", "/").lstrip("./")
    if not p:
        return None
    q_low = (query or "").lower()
    q_compact = q_low.replace(" ", "")
    mod = disabled_module_for(p, module_roots_map)
    if mod and mod.lower() not in q_compact and mod.split("_", 1)[-1].lower() not in q_compact:
        return f"disabled_module:{mod}"
    if active_themes:
        tm = _DESIGN_THEME_PATH.match(p)
        if tm and tm.group(1).lower() not in active_themes and tm.group(1).lower() not in q_low:
            return f"inactive_theme:{tm.group(1)}"
    if _TEST_CODE_PATH.search(p) and not _QUERY_WANTS_TEST.search(query or ""):
        return "test_code"
    if _ADMIN_CODE_PATH.search(p) and not _QUERY_WANTS_ADMIN.search(query or ""):
        return "admin_code"
    return None


# `path/File.php::Vendor\\Module\\Helper\\Data::method` in a context prefix is refused by the provider's content-safety filter
# (measured: 39 of 40 units of one Helper/Data.php; the path alone, the class alone and `path::method` are all accepted), so the
# unit was dropped from the reranked results. The class name is repeated in the path, so it is cut from the prefix sent to the reranker.
_FQCN_SYMBOL = re.compile(r"(\S+\.\w+)::[\w\\]+::(\w+)")


def _rerank_prefix(prefix: Optional[str]) -> str:
    return _FQCN_SYMBOL.sub(r"\1::\2", prefix or "")


def _query_names_inactive(query: str) -> bool:
    """A question that is itself about an old / backup / dot folder must not have those results pushed down."""
    return bool(_NAMES_INACTIVE.search(query or ""))


# Words that are Hindi in practice. One is enough to treat the query as Hinglish.
HINGLISH_STRONG_HINTS = {
    "kya", "kaise", "kahan", "kaun", "kaunse", "kaunsi", "kitne", "kitna",
    "hai", "hain", "batao", "samjhao", "nahi", "kiske", "kiska", "mein",
}
# Words that also occur in English text or identifiers ("kare", "hua"). Two are needed.
HINGLISH_WEAK_HINTS = {"hota", "hoti", "karna", "kare", "karo", "chalta", "hua", "hui"}
HINGLISH_HINTS = HINGLISH_STRONG_HINTS | HINGLISH_WEAK_HINTS

# Share of top_k that generated wiki chunks may take when scope is "all".
WIKI_RESULT_SHARE = 4


def _looks_hinglish(query: str) -> bool:
    tokens = set(re.findall(r"[a-zA-Z]+", query.lower()))
    if tokens & HINGLISH_STRONG_HINTS:
        return True
    return len(tokens & HINGLISH_WEAK_HINTS) >= 2


def maybe_rewrite_hinglish_query(
    query: str,
    settings: AppSettings,
    registry: ProviderRegistry,
) -> Optional[str]:
    """Rewrite Hinglish/code-switched queries into plain English while keeping code identifiers verbatim.
    Uses `fast_model` when configured (doc 10 §5.3a: rewrite output is never cited; original query always runs).
    """
    if not settings.enable_hinglish_rewrite or not _looks_hinglish(query):
        return None
    try:
        llm = (
            registry.get_fast_llm_client()
            if hasattr(registry, "get_fast_llm_client")
            else registry.get_llm_client()
        )
        rewritten = factual_complete(
            llm,
            prompt=(
                "Restate the following user query in concise plain English for technical search. "
                "Keep all code identifiers, file paths, requirement IDs (e.g. REQ-*), and product names unchanged. "
                "Output ONLY the rewritten English query.\n\n"
                f"Query: {query}"
            ),
            max_tokens=120,
        )
        cleaned = rewritten.strip().strip('"').strip("'")
        if cleaned and cleaned.lower() != query.strip().lower():
            return cleaned
    except Exception as exc:
        logger.warning("Hinglish rewrite failed, searching with the original query only: %s", exc)
        return None
    return None


def _build_or_tsquery(query: str) -> str:
    tokens = [t for t in re.findall(r"[a-zA-Z0-9_]+", query) if len(t) >= 2]
    if not tokens:
        return ""
    return " | ".join(tokens[:24])


DEFAULT_SYMBOL_WEIGHT = 1.2
DEFAULT_RRF_K = 60.0


def fusion_params(settings: Optional[AppSettings] = None) -> Tuple[float, float]:
    """(symbol_weight, rrf_k): `<DATA_DIR>/fusion_weights.json` from `tune-fusion` first, then env, then the defaults."""
    settings = settings or get_settings()
    weight, k = DEFAULT_SYMBOL_WEIGHT, DEFAULT_RRF_K
    if getattr(settings, "fusion_symbol_weight", None) is not None:
        weight = float(settings.fusion_symbol_weight)
    if getattr(settings, "fusion_rrf_k", None) is not None:
        k = float(settings.fusion_rrf_k)
    data_dir = getattr(settings, "resolved_data_dir", None)
    f = data_dir / "fusion_weights.json" if data_dir is not None else None
    if f is not None and f.exists():
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            weight, k = float(data.get("symbol_weight", weight)), float(data.get("rrf_k", k))
        except (ValueError, OSError):
            pass
    return weight, max(1.0, k)


def _scope_unit_types(scope: str) -> Optional[List[str]]:
    s = (scope or "all").lower().strip()
    if s == "code":
        return ["code_symbol", "code_file"]
    if s == "brd":
        return ["brd_section", "brd_table", "outline_node"]
    if s == "wiki":
        return ["wiki_chunk"]
    return None


def maybe_generate_hyde_snippet(
    query: str,
    registry: ProviderRegistry,
) -> Optional[str]:
    """
    Eval-gated HyDE helper: generate a short hypothetical technical code/BRD passage to bridge
    business terms and framework-specific symbols ONLY inside the dense vector branch.
    Never returned to agents as citable evidence.
    """
    try:
        llm = registry.get_llm_client()
        snippet = factual_complete(
            llm,
            prompt=(
                "Write a concise 3-4 line technical code or specification excerpt that would directly answer "
                "this engineering/QA query. Include likely class names, hook/route patterns, or rule terms. "
                "Output ONLY the hypothetical excerpt.\n\n"
                f"Query: {query}"
            ),
            max_tokens=160,
        )
        cleaned = (snippet or "").strip()
        return cleaned[:800] if cleaned else None
    except Exception as exc:
        logger.warning("HyDE generation failed, continuing with original query vectors: %s", exc)
        return None


def _lexical_search(
    conn: Any,
    caps: PostgresCapabilities,
    project_id: str,
    snapshot_id: int,
    query: str,
    unit_types: Optional[List[str]],
    limit: int = 40,
    source_ids: Optional[List[str]] = None,
) -> Tuple[List[Tuple[str, float]], str]:
    """Returns (hits, engine) where engine is 'bm25' or 'fts_or' (built-in ranking, weaker)."""
    or_q = _build_or_tsquery(query)
    if not or_q:
        return [], "none"
    type_clause = "AND unit_type = ANY(%s)" if unit_types else ""
    source_clause = "AND source_id = ANY(%s)" if source_ids else ""
    with conn.cursor() as cur:
        if caps.has_pg_textsearch:
            try:
                cur.execute(
                    f"""
                    SELECT unit_id, -(indexed_text <@> %s) AS score
                    FROM knowledge_units
                    WHERE project_id = %s
                      AND snapshot_id = %s
                      AND valid_until IS NULL
                      {type_clause}
                      {source_clause}
                    ORDER BY indexed_text <@> %s
                    LIMIT %s
                    """,
                    [query, project_id, snapshot_id]
                    + ([unit_types] if unit_types else [])
                    + ([source_ids] if source_ids else [])
                    + [query, limit],
                )
                return [(r["unit_id"], float(r["score"])) for r in cur.fetchall()], "bm25"
            except Exception as exc:
                conn.rollback()
                logger.warning("BM25 query failed, falling back to built-in full-text ranking: %s", exc)

        # Built-in PostgreSQL FTS with OR semantics (never AND semantics, which collapses recall)
        params = [or_q, project_id, snapshot_id]
        if unit_types:
            params.append(unit_types)
        if source_ids:
            params.append(source_ids)
        params.append(or_q)
        params.append(limit)
        cur.execute(
            f"""
            SELECT unit_id,
                   ts_rank_cd(to_tsvector('english', indexed_text), to_tsquery('english', %s)) AS score
            FROM knowledge_units
            WHERE project_id = %s
              AND snapshot_id = %s
              AND valid_until IS NULL
              {type_clause}
              {source_clause}
              AND to_tsvector('english', indexed_text) @@ to_tsquery('english', %s)
            ORDER BY score DESC
            LIMIT %s
            """,
            params,
        )
        return [(r["unit_id"], float(r["score"])) for r in cur.fetchall()], "fts_or"


def _symbol_search(
    conn: Any,
    caps: PostgresCapabilities,
    project_id: str,
    snapshot_id: int,
    query: str,
    unit_types: Optional[List[str]],
    limit: int = 25,
    source_ids: Optional[List[str]] = None,
) -> List[Tuple[str, float]]:
    tokens = [t for t in re.findall(r"[A-Za-z0-9_./:-]{3,}", query) if t.lower() not in HINGLISH_HINTS]
    if not tokens:
        return []
    type_clause = "AND unit_type = ANY(%s)" if unit_types else ""
    source_clause = "AND source_id = ANY(%s)" if source_ids else ""
    best_scores: Dict[str, float] = {}
    with conn.cursor() as cur:
        for tok in tokens[:5]:
            like_pat = f"%{tok}%"
            if caps.has_pg_trgm:
                params: List[Any] = [tok, project_id, snapshot_id]
                if unit_types:
                    params.append(unit_types)
                if source_ids:
                    params.append(source_ids)
                params.extend([like_pat, tok, limit])
                cur.execute(
                    f"""
                    SELECT unit_id, similarity(symbol_or_path, %s) AS score
                    FROM knowledge_units
                    WHERE project_id = %s
                      AND snapshot_id = %s
                      AND valid_until IS NULL
                      AND symbol_or_path IS NOT NULL
                      {type_clause}
                      {source_clause}
                      AND (symbol_or_path ILIKE %s OR symbol_or_path %% %s)
                    ORDER BY score DESC
                    LIMIT %s
                    """,
                    params,
                )
            else:
                params = [project_id, snapshot_id]
                if unit_types:
                    params.append(unit_types)
                if source_ids:
                    params.append(source_ids)
                params.extend([like_pat, limit])
                cur.execute(
                    f"""
                    SELECT unit_id, 1.0 AS score
                    FROM knowledge_units
                    WHERE project_id = %s
                      AND snapshot_id = %s
                      AND valid_until IS NULL
                      AND symbol_or_path IS NOT NULL
                      {type_clause}
                      {source_clause}
                      AND symbol_or_path ILIKE %s
                    LIMIT %s
                    """,
                    params,
                )
            for row in cur.fetchall():
                uid = row["unit_id"]
                sc = float(row["score"] or 0.5)
                if sc > best_scores.get(uid, -1.0):
                    best_scores[uid] = sc
    return sorted(best_scores.items(), key=lambda x: x[1], reverse=True)[:limit]


class _EmbedderMismatch(Exception):
    """The embedder that would encode the query is not the one that built the project's vectors."""


def _model_dims(model_id: str) -> Optional[int]:
    """Vector width recorded in a model id (`provider:model:dims`), or None when it carries none."""
    tail = (model_id or "").rsplit(":", 1)[-1]
    return int(tail) if tail.isdigit() else None


_COVERAGE_CACHE: Dict[Tuple[Any, ...], Tuple[float, Dict[str, Any]]] = {}
_COVERAGE_TTL_S = 60.0


def clear_vector_coverage_cache() -> None:
    _COVERAGE_CACHE.clear()


def _vector_coverage(
    conn: Any,
    project_id: str,
    snapshot_id: int,
    model_id: str,
    unit_types: Optional[List[str]],
    source_ids: Optional[List[str]],
) -> Optional[Dict[str, Any]]:
    """Share of the units in scope that have a vector for the active model: {"units", "embedded", "ratio"}. Cached for
    a minute per (project, snapshot, model, scope). Returns None if it cannot be computed (never breaks a search)."""
    key = (project_id, snapshot_id, model_id, tuple(sorted(unit_types or [])), tuple(sorted(source_ids or [])))
    now = time.monotonic()
    hit = _COVERAGE_CACHE.get(key)
    if hit and now - hit[0] < _COVERAGE_TTL_S:
        return dict(hit[1])
    clauses = ["ku.project_id = %s", "ku.snapshot_id = %s", "ku.valid_until IS NULL"]
    params: List[Any] = [model_id, project_id, snapshot_id]
    if unit_types:
        clauses.append("ku.unit_type = ANY(%s)")
        params.append(unit_types)
    if source_ids:
        clauses.append("ku.source_id = ANY(%s)")
        params.append(source_ids)
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT COUNT(*) AS total, COUNT(ue.unit_id) AS embedded
                FROM knowledge_units ku
                LEFT JOIN unit_embeddings ue
                  ON ue.project_id = ku.project_id AND ue.unit_id = ku.unit_id AND ue.model_id = %s
                 AND ue.embed_status = 'ready' AND ue.embedding_arr IS NOT NULL
                WHERE {' AND '.join(clauses)}
                """,
                params,
            )
            row = cur.fetchone()
        total = int(row["total"] or 0)
        embedded = int(row["embedded"] or 0)
    except Exception:  # an odd cursor or a failed query: coverage is information and must never break a search
        try:
            conn.rollback()
        except Exception:
            pass
        return None
    info = {"units": total, "embedded": embedded, "ratio": round(embedded / total, 4) if total else 1.0}
    if len(_COVERAGE_CACHE) > 256:
        _COVERAGE_CACHE.clear()
    _COVERAGE_CACHE[key] = (now, info)
    return dict(info)


def _vector_search(
    conn: Any,
    caps: PostgresCapabilities,
    project_id: str,
    snapshot_id: int,
    model_id: str,
    query_vec: List[float],
    unit_types: Optional[List[str]],
    limit: int = 40,
    source_ids: Optional[List[str]] = None,
) -> Tuple[List[Tuple[str, float]], str]:
    """Returns (hits, engine) where engine is 'pgvector' or 'numpy_scan' (dev fallback)."""
    type_clause = "AND ku.unit_type = ANY(%s)" if unit_types else ""
    source_clause = "AND ku.source_id = ANY(%s)" if source_ids else ""
    with conn.cursor() as cur:
        if caps.has_pgvector:
            vec_literal = "[" + ",".join(f"{x:.6f}" for x in query_vec) + "]"
            try:
                from src.db.ann import ann_dims

                dims = ann_dims(conn, model_id)
                if dims and dims == len(query_vec):
                    over = max(limit * 8, 200)
                    params = [vec_literal, project_id, model_id, vec_literal, over, snapshot_id]
                    if unit_types:
                        params.append(unit_types)
                    if source_ids:
                        params.append(source_ids)
                    cur.execute(
                        f"""
                        WITH cand AS (
                            SELECT ue.unit_id, ue.project_id, 1.0 - (ue.embedding_halfvec::halfvec({int(dims)}) <=> %s::halfvec({int(dims)})) AS score
                            FROM unit_embeddings ue
                            WHERE ue.project_id = %s AND ue.model_id = %s AND ue.embedding_halfvec IS NOT NULL
                            ORDER BY ue.embedding_halfvec::halfvec({int(dims)}) <=> %s::halfvec({int(dims)})
                            LIMIT %s
                        )
                        SELECT cand.unit_id, cand.score FROM cand
                        JOIN knowledge_units ku ON ku.project_id = cand.project_id AND ku.unit_id = cand.unit_id
                        WHERE ku.snapshot_id = %s AND ku.valid_until IS NULL {type_clause} {source_clause}
                        ORDER BY cand.score DESC
                        LIMIT {int(limit)}
                        """,
                        params,
                    )
                    hits = [(r["unit_id"], float(r["score"])) for r in cur.fetchall()]
                    if len(hits) >= min(limit, 5) or not hits:
                        if hits:
                            return hits, "pgvector_hnsw"
            except Exception as exc:
                conn.rollback()
                logger.warning("HNSW query failed, using the exact scan: %s", exc)
            try:
                params: List[Any] = [vec_literal, project_id, snapshot_id, model_id]
                if unit_types:
                    params.append(unit_types)
                if source_ids:
                    params.append(source_ids)
                params.extend([vec_literal, limit])
                cur.execute(
                    f"""
                    SELECT ku.unit_id, 1.0 - (ue.embedding_halfvec <=> %s::halfvec) AS score
                    FROM knowledge_units ku
                    JOIN unit_embeddings ue
                      ON ue.project_id = ku.project_id AND ue.unit_id = ku.unit_id
                    WHERE ku.project_id = %s
                      AND ku.snapshot_id = %s
                      AND ku.valid_until IS NULL
                      AND ue.model_id = %s
                      AND ue.embed_status = 'ready'
                      AND ue.embedding_halfvec IS NOT NULL
                      {type_clause}
                      {source_clause}
                    ORDER BY ue.embedding_halfvec <=> %s::halfvec
                    LIMIT %s
                    """,
                    params,
                )
                return [(r["unit_id"], float(r["score"])) for r in cur.fetchall()], "pgvector"
            except Exception as exc:
                conn.rollback()
                logger.warning("pgvector query failed, falling back to NumPy scan: %s", exc)

        # Portable NumPy cosine similarity fallback (works on local Postgres even without pgvector installed)
        params = [project_id, snapshot_id, model_id]
        if unit_types:
            params.append(unit_types)
        if source_ids:
            params.append(source_ids)
        cur.execute(
            f"""
            SELECT ku.unit_id, ue.embedding_arr
            FROM knowledge_units ku
            JOIN unit_embeddings ue
              ON ue.project_id = ku.project_id AND ue.unit_id = ku.unit_id
            WHERE ku.project_id = %s
              AND ku.snapshot_id = %s
              AND ku.valid_until IS NULL
              AND ue.model_id = %s
              AND ue.embed_status = 'ready'
              AND ue.embedding_arr IS NOT NULL
              {type_clause}
              {source_clause}
            """,
            params,
        )
        rows = cur.fetchall()

    if not rows:
        return [], "numpy_scan"

    q = np.asarray(query_vec, dtype=np.float32)
    q_norm = float(np.linalg.norm(q)) or 1.0
    scored: List[Tuple[str, float]] = []
    for r in rows:
        arr = r["embedding_arr"]
        if not arr or len(arr) != len(q):
            continue
        v = np.asarray(arr, dtype=np.float32)
        v_norm = float(np.linalg.norm(v)) or 1.0
        sim = float(np.dot(q, v) / (q_norm * v_norm))
        scored.append((r["unit_id"], sim))
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:limit], "numpy_scan"


def _select_with_wiki_cap(
    ranked: List[Tuple[Dict[str, Any], float]],
    top_k: int,
    cap_wiki: bool,
) -> List[Tuple[Dict[str, Any], float]]:
    """
    Take the top_k results in rank order. When cap_wiki is set, generated wiki chunks may fill
    at most top_k // WIKI_RESULT_SHARE slots (minimum 1), so navigation aids never crowd out
    raw code and document spans. If raw results run out, remaining wiki chunks fill the gap.
    """
    if not cap_wiki:
        return ranked[:top_k]
    wiki_limit = max(1, top_k // WIKI_RESULT_SHARE)
    chosen: List[Tuple[Dict[str, Any], float]] = []
    overflow: List[Tuple[Dict[str, Any], float]] = []
    wiki_taken = 0
    for unit, score in ranked:
        if len(chosen) >= top_k:
            break
        if unit.get("unit_type") == "wiki_chunk" and not (unit.get("metadata") or {}).get("concept"):
            if wiki_taken >= wiki_limit:
                overflow.append((unit, score))
                continue
            wiki_taken += 1
        chosen.append((unit, score))
    for item in overflow:
        if len(chosen) >= top_k:
            break
        chosen.append(item)
    return chosen


def _one_hop_graph_context(
    conn: Any,
    project_id: str,
    snapshot_id: int,
    results: List[Dict[str, Any]],
    limit: int = 20,
) -> Dict[str, Any]:
    """
    Auto 1-hop graph context bundle for top code search hits:
    pulls directly connected wiring/call edges (`kg_edges`), cross-repo `api_contract_link` edges,
    and admitted module `lessons` in a single read-only query.
    """
    paths = []
    for r in results[:4]:
        if r.get("unit_type") in {"code_symbol", "code_file"} and r.get("symbol_or_path"):
            p = r["symbol_or_path"].split("::")[0]
            if p and p not in paths:
                paths.append(p)
    if not paths:
        return {"edges": [], "cross_repo": [], "lessons": []}

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT node_id, community_id FROM kg_nodes
            WHERE project_id = %s AND snapshot_id = %s AND source_path = ANY(%s)
            LIMIT 30
            """,
            (project_id, snapshot_id, paths),
        )
        hit_nodes = cur.fetchall()
        node_ids = [n["node_id"] for n in hit_nodes]
        communities = sorted({n["community_id"] for n in hit_nodes if n.get("community_id")})
        edges_out: List[Dict[str, Any]] = []
        if node_ids:
            cur.execute(
                """
                SELECT src_node_id, dst_node_id, edge_kind, scope, provenance_tag, evidence_span, properties
                FROM kg_edges
                WHERE project_id = %s AND snapshot_id = %s
                  AND (src_node_id = ANY(%s) OR dst_node_id = ANY(%s))
                LIMIT %s
                """,
                (project_id, snapshot_id, node_ids, node_ids, limit),
            )
            edges_out = [dict(r) for r in cur.fetchall()]
        cross_out: List[Dict[str, Any]] = []
        if node_ids:
            try:
                cur.execute(
                    """
                    SELECT src_project_id, src_node_id, dst_project_id, dst_node_id, edge_kind, api_path, method, evidence_span
                    FROM cross_repo_edges
                    WHERE (src_project_id = %s AND src_node_id = ANY(%s))
                       OR (dst_project_id = %s AND dst_node_id = ANY(%s))
                    LIMIT 10
                    """,
                    (project_id, node_ids, project_id, node_ids),
                )
                cross_out = [dict(r) for r in cur.fetchall()]
            except Exception:
                conn.rollback()
        lessons_out: List[Dict[str, Any]] = []
        if communities:
            try:
                cur.execute(
                    """
                    SELECT lesson_id, module, symptom, root_cause, fix, confirmations, evidence
                    FROM lessons
                    WHERE project_id = %s AND status = 'admitted' AND module = ANY(%s)
                    ORDER BY confirmations DESC
                    LIMIT 10
                    """,
                    (project_id, communities),
                )
                lessons_out = [dict(r) for r in cur.fetchall()]
            except Exception:
                conn.rollback()
    return {"edges": edges_out, "cross_repo": cross_out, "lessons": lessons_out}


def _hybrid_search_core(
    project_id: str,
    query: str,
    scope: str = "all",
    top_k: int = 8,
    merge_siblings: bool = False,
    settings: Optional[AppSettings] = None,
    registry: Optional[ProviderRegistry] = None,
    source_ids: Optional[List[str]] = None,
    expand_parent: bool = False,
    use_hyde: bool = False,
    expand_graph: bool = False,
    use_cag: bool = False,
) -> Dict[str, Any]:
    """
    Unified Hybrid Search Router:
    1. Optional CAG (<100K tokens) preload as citable `tool_result` spans (eval-gated)
    2. Optional Hinglish -> English dual-branch rewrite + optional HyDE vector query
    3. BM25/FTS (OR semantics) + pg_trgm Symbol Search + Vector Cosine Search (filtered by `source_ids`)
    4. Reciprocal Rank Fusion (RRF)
    5. Cross-Encoder Reranking (NVIDIA NIM default / NoOp fallback)
    6. Optional HiChunk sibling auto-merge / single-hit parent expansion & auto 1-hop graph context bundle
    """
    settings = settings or get_settings()
    registry = registry or get_provider_registry()
    unit_types = _scope_unit_types(scope)

    if use_cag:
        from src.retrieval.context_router import build_cag_tool_results

        cag_res = build_cag_tool_results(project_id, scope=scope, source_ids=source_ids, settings=settings)
        if cag_res.get("mode") == "cag" and cag_res.get("results"):
            return cag_res

    with get_connection(settings.database_url) as conn, usage_scope(project_id=project_id, database_url=settings.database_url):
        caps = detect_capabilities(conn)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT active_snapshot_id, active_embed_model FROM projects WHERE project_id = %s",
                (project_id,),
            )
            proj = cur.fetchone()
        if not proj or not proj["active_snapshot_id"]:
            return {
                "project_id": project_id,
                "snapshot_id": None,
                "rewritten_query": None,
                "results": [],
                "message": f"Project '{project_id}' has no published knowledge snapshot yet.",
            }

        snapshot_id = int(proj["active_snapshot_id"])
        active_model_id = proj.get("active_embed_model")

        t_total_start = time.perf_counter()
        ledger = get_ledger()
        if ledger is not None:
            ledger.note_search(query)

        t_rw = time.perf_counter()
        rewritten = maybe_rewrite_hinglish_query(query, settings, registry)
        rewrite_ms = round((time.perf_counter() - t_rw) * 1000.0, 2)
        queries = [query] + ([rewritten] if rewritten else [])

        # Doc 10 §2.4: Project Business Glossary expansion (lexical & symbol branches ONLY;
        # original query still runs on every branch; vector branch keeps original wording).
        glossary_info: Dict[str, Any] = {
            "identifiers": [],
            "matched_entries": [],
            "broken_count": 0,
            "glossary_version": "v0",
        }
        if getattr(settings, "enable_glossary_expansion", False):
            glossary_info = expand_query_with_glossary(
                conn,
                project_id,
                query,
                rewritten_query=rewritten,
                max_identifiers=getattr(settings, "glossary_max_identifiers", 8),
            )
        glossary_ids: List[str] = glossary_info["identifiers"]

        hyde_snippet = maybe_generate_hyde_snippet(rewritten or query, registry) if use_hyde else None

        rrf_scores: Dict[str, float] = defaultdict(float)
        branch_ranks: Dict[str, Dict[str, int]] = defaultdict(dict)
        symbol_weight, rrf_k = fusion_params(settings)
        engines: Dict[str, str] = {"lexical": "none", "vector": "off", "reranker": "none"}
        if hyde_snippet:
            engines["hyde"] = "active"
        if glossary_ids:
            engines["glossary"] = "expanded"
        degraded: List[str] = []
        if glossary_info.get("broken_count", 0) > 0:
            degraded.append(f"glossary_broken:{glossary_info['broken_count']}")

        t_search = time.perf_counter()
        # Lexical & Symbol branches (original/rewritten queries + optional glossary-expanded identifiers)
        lex_sym_queries = list(queries)
        if glossary_ids:
            lex_sym_queries.append(" ".join(glossary_ids))
        for q_idx, qtext in enumerate(lex_sym_queries):
            lex_hits, lex_engine = _lexical_search(
                conn, caps, project_id, snapshot_id, qtext, unit_types, limit=40, source_ids=source_ids
            )
            if lex_engine != "none":
                engines["lexical"] = lex_engine
            for rank, (uid, _score) in enumerate(lex_hits, start=1):
                rrf_scores[uid] += 1.0 / (rrf_k + rank)
                branch_ranks[uid][f"lexical_q{q_idx}"] = rank

            sym_hits = _symbol_search(
                conn, caps, project_id, snapshot_id, qtext, unit_types, limit=25, source_ids=source_ids
            )
            for rank, (uid, _score) in enumerate(sym_hits, start=1):
                rrf_scores[uid] += symbol_weight / (rrf_k + rank)
                branch_ranks[uid][f"symbol_q{q_idx}"] = rank

        # Vector branch (matched to the snapshot's active embedding model)
        vector_enabled = bool(getattr(settings, "enable_vector_branch", True))
        if active_model_id and vector_enabled:
            try:
                embed_provider = active_model_id.split(":")[0]
                embedder = registry.get_embedder(
                    provider_name=embed_provider,
                    allow_offline_fallback=True,
                )
                # A query encoded by a different model than the index is meaningless (cosine over unrelated spaces, or a
                # width mismatch): with no API key the registry falls back to the offline hash embedder. Never search with it.
                if getattr(embedder, "provider_name", embed_provider) != embed_provider:
                    raise _EmbedderMismatch(f"embedder_mismatch:{embedder.provider_name}_for_{embed_provider}_index")
                model_name = getattr(embedder, "model_name", None)
                if model_name and not active_model_id.startswith(f"{embed_provider}:{model_name}:"):
                    # e.g. ACTIVE_EMBED_MODEL was changed after the index was built: same provider, unrelated vector space
                    raise _EmbedderMismatch(f"embedder_model_mismatch:{model_name}_for_{active_model_id}_index")
                expected_dims = _model_dims(active_model_id)
                vec_queries = list(queries) + ([hyde_snippet] if hyde_snippet else [])
                for q_idx, qtext in enumerate(vec_queries):
                    qvec = embedder.embed_query(qtext)
                    if expected_dims and len(qvec) != expected_dims:
                        raise _EmbedderMismatch(f"dimension_mismatch:query_{len(qvec)}_index_{expected_dims}")
                    vec_hits, vec_engine = _vector_search(
                        conn, caps, project_id, snapshot_id, active_model_id, qvec, unit_types, limit=40, source_ids=source_ids
                    )
                    engines["vector"] = vec_engine
                    for rank, (uid, _score) in enumerate(vec_hits, start=1):
                        rrf_scores[uid] += 1.0 / (rrf_k + rank)
                        branch_ranks[uid][f"vector_q{q_idx}"] = rank
            except _EmbedderMismatch as exc:
                engines["vector"] = "off"
                degraded.append(f"vector_branch_off:{exc}")
                logger.warning("Vector branch off for project %s: %s", project_id, exc)
            except Exception as exc:
                try:
                    conn.rollback()
                except Exception:
                    pass
                engines["vector"] = "failed"
                degraded.append(f"vector_branch_failed:{type(exc).__name__}")
                logger.warning("Vector branch failed for project %s: %s", project_id, exc)
        elif active_model_id:
            degraded.append("vector_branch_off:disabled_by_setting")
        else:
            degraded.append("vector_branch_off:no_embedding_model")

        # Units without a vector are invisible to the vector branch (lexical and trigram still find them). Say how many.
        vector_coverage = None
        if active_model_id and vector_enabled and engines.get("vector") not in (None, "off", "failed"):
            vector_coverage = _vector_coverage(conn, project_id, snapshot_id, active_model_id, unit_types, source_ids)
            if (
                vector_coverage
                and vector_coverage["units"] >= int(getattr(settings, "vector_coverage_min_units", 20))
                and vector_coverage["ratio"] < float(getattr(settings, "vector_coverage_warn", 0.9))
            ):
                degraded.append(f"vector_coverage_low:{vector_coverage['ratio']}")
        search_ms = round((time.perf_counter() - t_search) * 1000.0, 2)

        if engines["lexical"] == "fts_or":
            degraded.append("lexical_fallback:builtin_fts_ranking")

        if not rrf_scores:
            reranker = registry.get_reranker()
            rerank_used = f"{reranker.provider_name}:{reranker.model_name}"
            engines["reranker"] = rerank_used
            kind = score_kind(rerank_used)
            return {
                "project_id": project_id,
                "snapshot_id": snapshot_id,
                "rewritten_query": rewritten,
                "reranker": rerank_used,
                "score_kind": kind,
                "rerank_scores": [],
                "engines": engines,
                "degraded": degraded,
                "vector_coverage": vector_coverage,
                "results": [],
                "message": "No matching units found.",
            }

        # Candidate pool. A count / list question gets a wider pool (the answer needs breadth, not the best 8), and leftover copies
        # are removed BEFORE the pool is cut, so they no longer take slots from live code.
        from src.retrieval.answer_checks import is_enumeration_question

        enumeration = is_enumeration_question(query)
        pool_size = ENUM_CANDIDATE_POOL if enumeration else CANDIDATE_POOL
        ranked_all = [uid for uid, _ in sorted(rrf_scores.items(), key=lambda x: x[1], reverse=True)]
        prefetch = ranked_all[: pool_size * 3]

        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT unit_id, source_id, unit_type, parent_unit_id, outline_node_id,
                       symbol_or_path, heading_path, content, context_prefix,
                       commit_sha, line_start, line_end, pdf_page_start, pdf_page_end,
                       printed_page_label, is_generated, trust_tier, metadata
                FROM knowledge_units
                WHERE project_id = %s AND snapshot_id = %s AND unit_id = ANY(%s)
                """,
                (project_id, snapshot_id, prefetch),
            )
            by_id = {r["unit_id"]: r for r in cur.fetchall()}
            module_roots_map = module_roots(cur, project_id, snapshot_id)

        names_inactive = _query_names_inactive(query)
        excluded_inactive = 0
        if not names_inactive:
            kept_ids = []
            for uid in prefetch:
                u = by_id.get(uid)
                if u is not None and (is_inactive_path((u.get("symbol_or_path") or "").split("::")[0]) or (u.get("metadata") or {}).get("inactive_path")):
                    excluded_inactive += 1
                    continue
                kept_ids.append(uid)
            if kept_ids:  # only leftover copies matched: keep them (each result is labelled inactive_path) rather than return nothing
                prefetch = kept_ids
            else:
                excluded_inactive = 0
        rerank_query = rewritten or query
        active_themes = _active_theme_chain(project_id, settings)
        # Rank live storefront candidates ahead of disabled modules, inactive themes, tests and adminhtml BEFORE cutting
        # pool_size and rerank_pool so noise files cannot crowd out live code.
        pre_demote = {
            uid for uid in prefetch
            if by_id.get(uid) is not None and _demote_reason(by_id[uid].get("symbol_or_path"), rerank_query, module_roots_map, active_themes)
        }
        if pre_demote and len(pre_demote) < len(prefetch):
            prefetch = [uid for uid in prefetch if uid not in pre_demote] + [uid for uid in prefetch if uid in pre_demote]
        fused_ids = prefetch[:pool_size]
        ordered_units = [by_id[uid] for uid in fused_ids if uid in by_id]

        # Cross-Encoder Reranking over top candidates
        t_rerank = time.perf_counter()
        reranker = registry.get_reranker()
        rerank_used = f"{reranker.provider_name}:{reranker.model_name}"
        cap_wiki = unit_types is None
        # Rerank a wider pool than top_k so wiki caps and post-rerank demotions never starve live results.
        rerank_pool = min(len(ordered_units), max(top_k * 3, 20))
        retrieval_warning: Optional[str] = None
        passages = [
            f"{_rerank_prefix(u.get('context_prefix'))}\n{u['content'][:3500]}".strip()
            for u in ordered_units
        ]
        ranked_pairs = []
        rerank_error: Optional[Exception] = None
        for attempt in range(RERANK_ATTEMPTS):  # a transient 5xx / timeout used to silently drop to the far weaker RRF order
            try:
                reranked = reranker.rerank(rerank_query, passages, top_k=rerank_pool)
                ranked_pairs = [(ordered_units[item.index], item.score) for item in reranked]
                rerank_error = None
                break
            except Exception as exc:
                rerank_error = exc
                logger.warning("Reranker attempt %d/%d failed: %s", attempt + 1, RERANK_ATTEMPTS, exc)
                if attempt + 1 < RERANK_ATTEMPTS:
                    time.sleep(RERANK_RETRY_DELAY_S * (attempt + 1))
        if rerank_error is not None:
            rerank_used = "rrf_fallback"
            degraded.append(f"rerank_failed:{type(rerank_error).__name__}")
            retrieval_warning = (
                "The reranker failed, so these passages are in un-reranked fusion order (measurably weaker). "
                "Treat a missing item as 'not found yet', not as 'does not exist', and cross-check with query_facts / graph."
            )
            ranked_pairs = [(u, rrf_scores[u["unit_id"]]) for u in ordered_units[:rerank_pool]]
        demote = {
            u["unit_id"] for u, _s in ranked_pairs
            if _demote_reason(u.get("symbol_or_path"), rerank_query, module_roots_map, active_themes)
        }
        if demote and len(demote) < len(ranked_pairs):
            ranked_pairs = [p for p in ranked_pairs if p[0]["unit_id"] not in demote] + [p for p in ranked_pairs if p[0]["unit_id"] in demote]
        rerank_ms = round((time.perf_counter() - t_rerank) * 1000.0, 2)
        engines["reranker"] = rerank_used
        final_pairs = _select_with_wiki_cap(ranked_pairs, top_k, cap_wiki)
        kind = score_kind(rerank_used)
        rerank_scores = [round(float(sc), 4) for _u, sc in final_pairs[:10]]
        logger.info("rerank scores (%s, %s): %s", rerank_used, kind, rerank_scores)

        # Optional HiChunk Auto-Merge (merge_siblings: >=2 hits under same outline; expand_parent: >=1 hit)
        merged_outline_content: Dict[str, str] = {}
        if merge_siblings or expand_parent:
            min_hits = 1 if expand_parent else 2
            outline_counts: Dict[str, int] = defaultdict(int)
            for u, _ in final_pairs:
                if u.get("outline_node_id"):
                    outline_counts[u["outline_node_id"]] += 1
            dense_outlines = [oid for oid, cnt in outline_counts.items() if cnt >= min_hits]
            if dense_outlines:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT outline_node_id, content
                        FROM knowledge_units
                        WHERE project_id = %s AND snapshot_id = %s AND outline_node_id = ANY(%s)
                        ORDER BY unit_id
                        """,
                        (project_id, snapshot_id, dense_outlines),
                    )
                    grouped: Dict[str, List[str]] = defaultdict(list)
                    for row in cur.fetchall():
                        grouped[row["outline_node_id"]].append(row["content"])
                    for oid, parts in grouped.items():
                        merged_outline_content[oid] = "\n\n".join(parts)[:6000]

        results = []
        seen_outlines = set()
        for u, score in final_pairs:
            oid = u.get("outline_node_id")
            content_out = u["content"][:1800]
            if oid and oid in merged_outline_content:
                if oid in seen_outlines:
                    continue
                seen_outlines.add(oid)
                content_out = merged_outline_content[oid]

            # Only raw, non-generated spans are citable evidence. Wiki chunks are navigation aids.
            citable = False
            is_generated = bool(u.get("is_generated"))
            if (
                u["unit_type"] in {"code_symbol", "code_file"}
                and u.get("commit_sha")
                and u.get("line_start")
            ):
                path_only = (u.get("symbol_or_path") or "").split("::")[0]
                l_end = u.get("line_end") or u["line_start"]
                citation = code_citation(path_only, u["line_start"], l_end, u["commit_sha"])
                citable = not is_generated
                if citable and ledger is not None:
                    ledger.add_code(path_only, u["line_start"], l_end, u["commit_sha"], origin="search")
            elif u.get("pdf_page_start") and u["unit_type"] != "wiki_chunk":
                p_end = u.get("pdf_page_end") or u["pdf_page_start"]
                citation = doc_citation(u["source_id"], u["pdf_page_start"], p_end)
                citable = not is_generated
                if citable and ledger is not None:
                    ledger.add_doc(u["source_id"], u["pdf_page_start"], p_end, origin="search")
            else:
                citation = f"wiki:{u.get('symbol_or_path') or u['unit_id']} (navigation aid - verify raw source)"

            u_meta = u.get("metadata") or {}
            entry: Dict[str, Any] = {
                "unit_id": u["unit_id"],
                "unit_type": u["unit_type"],
                "citation": citation,
                "citable": citable,
                "symbol_or_path": u.get("symbol_or_path"),
                "heading_path": u.get("heading_path"),
                "is_generated": bool(u.get("is_generated")),
                "trust_tier": u.get("trust_tier"),
                "score": round(float(score), 4),
                "branch_ranks": branch_ranks.get(u["unit_id"], {}),
                "excerpt": content_out,
            }
            path_only_for_state = (u.get("symbol_or_path") or "").split("::")[0]
            if is_inactive_path(path_only_for_state):
                entry["inactive_path"] = True
                entry["inactive_note"] = "Leftover copy (dot-prefixed, old or backup folder): Magento does not load it. Do not present it as live behaviour."
            disabled_mod = disabled_module_for(path_only_for_state, module_roots_map)
            if disabled_mod:
                entry["module_state"] = "disabled"
                entry["module"] = disabled_mod
                entry["module_note"] = f"{disabled_mod} is set to 0 in app/etc/config.php: this code is not active. Say 'disabled' when you mention it."
            if u_meta.get("concept"):
                entry["saved_concept"] = {
                    "slug": u_meta["concept"],
                    "approved_by": u_meta.get("approved_by"),
                    "saved_citations": list(u_meta.get("saved_citations") or []),
                    "next_step": (
                        "A person approved this saved answer, but it is a shortcut, NOT evidence. Call read_source on the "
                        "saved_citations paths and lines, then cite the spans read_source returns (their commit may be newer)."
                    ),
                }
            if u_meta.get("quarantined"):
                entry["quarantined"] = True
                if u_meta.get("quarantined_pages"):
                    entry["quarantined_pages"] = list(u_meta["quarantined_pages"])
            if u_meta.get("ocr"):
                entry["ocr"] = True
            results.append(entry)

        total_ms = round((time.perf_counter() - t_total_start) * 1000.0, 2)
        out: Dict[str, Any] = {
            "project_id": project_id,
            "snapshot_id": snapshot_id,
            "rewritten_query": rewritten,
            "reranker": rerank_used,
            "engines": engines,
            "degraded": degraded,
            "glossary_version": glossary_info.get("glossary_version", "v0"),
            "vector_coverage": vector_coverage,
            "timing_ms": {
                "rewrite_ms": rewrite_ms,
                "search_ms": search_ms,
                "rerank_ms": rerank_ms,
                "total_ms": total_ms,
            },
            "citation_rule": "Copy a result's `citation` string verbatim inside [ ]. Only results with citable=true are evidence.",
            "score_kind": kind,
            "rerank_scores": rerank_scores,
            "results": results,
        }
        if excluded_inactive:
            out["excluded_inactive"] = excluded_inactive
        out["candidate_pool"] = {"size": len(fused_ids), "enumeration_question": enumeration}
        out["coverage_note"] = (
            f"partial: {len(results)} of {len(fused_ids)} candidates returned ({len(ranked_all)} matched). Search ranks the best passages, "
            "it is NOT an exhaustive list"
            + (f"; {excluded_inactive} leftover-copy passages (dot / old / backup folders) were left out" if excluded_inactive else "")
            + ". "
            "For counts and 'all / which / how many' questions use query_facts (observers, di_plugins, cron_jobs, module_state, disabled_modules, ...), "
            "ask_data or graph instead of counting passages."
        )
        if retrieval_warning:
            out["retrieval_warning"] = retrieval_warning
        if glossary_info.get("matched_entries"):
            out["glossary_matches"] = glossary_info["matched_entries"]
        if expand_graph:
            out["graph_context"] = _one_hop_graph_context(conn, project_id, snapshot_id, results)
        return out


_DOC_SOURCE = re.compile(r"doc:([A-Za-z0-9_.\-]+)\s")


def _book_source_ids(project_id: str, settings: AppSettings) -> set:
    with get_connection(settings.database_url) as conn, usage_scope(project_id=project_id, database_url=settings.database_url):
        with conn.cursor() as cur:
            cur.execute("SELECT source_id FROM sources WHERE project_id = %s AND source_type = 'book'", (project_id,))
            return {r["source_id"] for r in cur.fetchall()}


def _hybrid_search_once(
    project_id: str,
    query: str,
    scope: str = "all",
    top_k: int = 8,
    merge_siblings: bool = False,
    settings: Optional[AppSettings] = None,
    registry: Optional[ProviderRegistry] = None,
    source_ids: Optional[List[str]] = None,
    expand_parent: bool = False,
    use_hyde: bool = False,
    expand_graph: bool = False,
    use_cag: bool = False,
) -> Dict[str, Any]:
    """
    One retrieval pass (see `_hybrid_search_core`). Scope `book` returns only reference-book pages and scope `brd` only BRD
    pages; both share the document unit types, so they are told apart by their source after the search.
    """
    settings = settings or get_settings()
    wanted = (scope or "all").lower().strip()
    if wanted not in {"book", "brd"}:
        return _hybrid_search_core(
            project_id, query, scope, top_k, merge_siblings, settings, registry,
            source_ids=source_ids, expand_parent=expand_parent, use_hyde=use_hyde,
            expand_graph=expand_graph, use_cag=use_cag,
        )
    books = _book_source_ids(project_id, settings)
    if wanted == "book" and not books:
        return {"project_id": project_id, "results": [], "engines": {}, "degraded": ["no_book_ingested"],
                "message": "No reference book is ingested for this project. Say so instead of teaching from memory."}
    res = _hybrid_search_core(
        project_id, query, "brd", min(20, max(top_k * 3, top_k)), merge_siblings, settings, registry,
        source_ids=source_ids, expand_parent=expand_parent, use_hyde=use_hyde,
        expand_graph=expand_graph, use_cag=use_cag,
    )
    kept = []
    for r in res.get("results", []):
        m = _DOC_SOURCE.search(r.get("citation") or "")
        is_book = bool(m and m.group(1) in books)
        if (wanted == "book") == is_book:
            kept.append(r)
    res["results"] = kept[:top_k]
    return res


def hybrid_search(
    project_id: str,
    query: str,
    scope: str = "all",
    top_k: int = 8,
    merge_siblings: bool = False,
    settings: Optional[AppSettings] = None,
    registry: Optional[ProviderRegistry] = None,
    source_ids: Optional[List[str]] = None,
    expand_parent: bool = False,
    use_hyde: bool = False,
    expand_graph: bool = False,
    use_cag: bool = False,
) -> Dict[str, Any]:
    """
    Hybrid search with the two eval-gated Phase 5A routes, both OFF by default:
      * ENABLE_CAG_TIER: a single small scope (< CAG_TOKEN_THRESHOLD tokens, one source) is preloaded as citable spans;
      * ENABLE_CRAG: a low-confidence first pass triggers a HyDE second pass, then abstain / clarify (src/retrieval/crag.py).
    With both off this is exactly one `_hybrid_search_once` call.
    """
    settings = settings or get_settings()
    if getattr(settings, "enable_cag_tier", False) and not use_cag:
        from src.retrieval.context_router import should_use_cag

        use_cag = should_use_cag(project_id, scope, source_ids, settings)

    def run_once(hyde: bool) -> Dict[str, Any]:
        return _hybrid_search_once(
            project_id, query, scope, top_k, merge_siblings, settings, registry,
            source_ids=source_ids, expand_parent=expand_parent, use_hyde=hyde,
            expand_graph=expand_graph, use_cag=use_cag,
        )

    if not getattr(settings, "enable_crag", False) or use_cag:
        return run_once(use_hyde)
    return crag_search(run_once, settings, already_hyde=use_hyde, ledger=get_ledger(), query=query)
