from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.config import AppSettings, ROOT_DIR, get_settings
from src.db.connection import get_connection
from src.ingestion.glossary import get_glossary_version
from src.retrieval.citation_verifier import extract_citations
from src.retrieval.hybrid_search import fusion_params


def normalize_question(question: str) -> str:
    """Exact normalisation (doc 10 §4.3): trim, lowercase, collapse whitespace only."""
    return re.sub(r"\s+", " ", (question or "").strip().lower())


def question_sha256(question: str) -> str:
    return hashlib.sha256(normalize_question(question).encode("utf-8")).hexdigest()


def estimate_tokens(text: str) -> int:
    """Fast deterministic token estimate (~4 chars/token) for telemetry when provider omits usage."""
    if not text:
        return 0
    return max(1, len(text) // 4)


def compute_prompt_version(agent_mode: str) -> str:
    """Hash the SKILL.md files governing this agent mode so any prompt edit busts the cache."""
    skill_dir = ROOT_DIR / "src" / "skill"
    mode = (agent_mode or "single").strip().lower()
    if mode == "team":
        names = ["qa-coordinator", "ba-analyst", "tech-lead-architect", "qa-troubleshooter", "solutions-synthesizer"]
    elif mode == "teach":
        names = ["book-teacher"]
    else:
        names = ["qa-knowledge"]

    h = hashlib.sha256()
    for name in names:
        p = skill_dir / name / "SKILL.md"
        if p.exists():
            h.update(name.encode("utf-8"))
            h.update(p.read_bytes())
    return h.hexdigest()[:16]


def compute_retrieval_settings_hash(settings: AppSettings) -> str:
    sym_w, rrf_k = fusion_params(settings)
    payload = {
        "symbol_weight": sym_w,
        "rrf_k": rrf_k,
        "hinglish": bool(settings.enable_hinglish_rewrite),
        "glossary": bool(getattr(settings, "enable_glossary_expansion", True)),
        "glossary_max": int(getattr(settings, "glossary_max_identifiers", 8)),
        "support_check": bool(settings.enable_support_check),
        "strict_support": bool(settings.strict_support),
        "strict_grounding": bool(settings.strict_grounding),
        "rerank_provider": settings.active_rerank_provider or "default",
        "rerank_model": settings.active_rerank_model or "default",
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def get_framework_pack_snapshots(conn: Any, project_id: str, snapshot_id: int) -> List[str]:
    """
    Return sorted `["<pack_project_id>:<active_snapshot_id>", ...]` for every framework pack
    applicable to this project (doc 10 §4.3: a framework pack update does NOT flip the project
    snapshot, so pack snapshot IDs MUST be part of the cache key).
    """
    pack_ids: List[str] = []
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT object_value
                FROM facts
                WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL
                  AND fact_type = 'framework'
                """,
                (project_id, snapshot_id),
            )
            fw_rows = cur.fetchall()

            # Use the registry's own `pack_id()` (honours FRAMEWORK_PACK_PREFIX and the `latest` rule) so the
            # key always names exactly the packs `packs_for_project` / `scope="framework"` search would use.
            from src.frameworks.registry import pack_id

            candidates = set()
            for r in fw_rows:
                val = r.get("object_value") or {}
                if isinstance(val, dict):
                    fw = str(val.get("framework") or "").strip()
                    if fw and fw != "unknown":
                        candidates.add(pack_id(fw, val.get("version")))

            if candidates:
                cur.execute(
                    """
                    SELECT project_id, active_snapshot_id
                    FROM projects
                    WHERE project_id = ANY(%s) AND active_snapshot_id IS NOT NULL
                    ORDER BY project_id
                    """,
                    (sorted(candidates),),
                )
                for row in cur.fetchall():
                    pack_ids.append(f"{row['project_id']}:{int(row['active_snapshot_id'])}")
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    return sorted(pack_ids)


def build_cache_key(
    conn: Any,
    project_id: str,
    question: str,
    agent_mode: str,
    provider: str,
    model_id: str,
    scope: str = "all",
    top_k: int = 8,
    settings: Optional[AppSettings] = None,
) -> Tuple[Optional[str], Optional[int], Dict[str, Any]]:
    """
    Build the full exact-match cache key from Doc 10 §4.3.
    Returns `(cache_key_sha256, active_snapshot_id, key_components)`.
    """
    settings = settings or get_settings()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT active_snapshot_id FROM projects WHERE project_id = %s",
            (project_id,),
        )
        proj = cur.fetchone()
    if not proj or not proj.get("active_snapshot_id"):
        return None, None, {}

    snapshot_id = int(proj["active_snapshot_id"])
    components = {
        "project_id": project_id,
        "active_snapshot_id": snapshot_id,
        "framework_pack_snapshots": get_framework_pack_snapshots(conn, project_id, snapshot_id),
        "glossary_version": get_glossary_version(conn, project_id),
        "agent_mode": (agent_mode or "single").strip().lower(),
        "scope": (scope or "all").strip().lower(),
        "top_k": int(top_k),
        "provider": (provider or "").strip().lower(),
        "model_id": (model_id or "").strip(),
        "prompt_version": compute_prompt_version(agent_mode),
        "retrieval_settings_hash": compute_retrieval_settings_hash(settings),
        "normalised_question": normalize_question(question),
    }
    raw = json.dumps(components, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest(), snapshot_id, components


def _verify_code_span_in_git(repo_dir: Path, path: str, start_line: int, end_line: int, commit: str) -> bool:
    if not repo_dir.exists() or not commit:
        return False
    norm_path = path.replace("\\", "/").lstrip("/")
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "show", f"{commit}:{norm_path}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        return False
    line_count = len(proc.stdout.splitlines())
    return 1 <= start_line <= end_line <= max(1, line_count)


def reverify_cached_citations(
    conn: Any,
    project_id: str,
    snapshot_id: int,
    answer: str,
    citations: List[str],
    settings: AppSettings,
) -> bool:
    """
    Doc 10 §4.4: Cheap, zero-LLM re-verification of EVERY citation in a cached answer.
    Returns True ONLY if every citation still resolves cleanly against the active snapshot's
    pinned Git commit or document page bounds.
    """
    extracted = extract_citations(answer)
    if not extracted:
        # Grounded structured answers (e.g., query_facts / graph-only) carry empty citation lists;
        # only allow if stored citations list was also empty.
        return len(citations) == 0

    repo_dir = settings.raw_dir / project_id / "git_mirror"
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT version_label FROM sources
            WHERE project_id = %s AND source_type = 'github_repo'
            ORDER BY ingested_at DESC LIMIT 1
            """,
            (project_id,),
        )
        rrow = cur.fetchone()
    active_commit = (rrow["version_label"] if rrow and rrow.get("version_label") else "") or ""

    for c in extracted:
        if c.kind == "code":
            if not c.key or c.start is None or c.end is None or not c.commit:
                return False
            if active_commit and not active_commit.startswith(c.commit):
                return False
            if not _verify_code_span_in_git(repo_dir, c.key, int(c.start), int(c.end), active_commit or c.commit):
                return False
        elif c.kind == "doc":
            if not c.key or c.start is None or c.end is None:
                return False
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT 1 FROM knowledge_units
                    WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL
                      AND source_id = %s
                      AND pdf_page_start IS NOT NULL
                      AND pdf_page_start <= %s
                      AND COALESCE(pdf_page_end, pdf_page_start) >= %s
                    LIMIT 1
                    """,
                    (project_id, snapshot_id, c.key, int(c.end), int(c.start)),
                )
                if cur.fetchone() is None:
                    return False
        else:
            # Wiki or legacy ambiguous citations are never accepted on cache replay
            return False
    return True


def lookup_verified_cache(
    project_id: str,
    question: str,
    agent_mode: str,
    provider: str,
    model_id: str,
    scope: str = "all",
    top_k: int = 8,
    settings: Optional[AppSettings] = None,
) -> Optional[Dict[str, Any]]:
    """
    Exact-match lookup in `query_cache` (Doc 10 §4.4).
    Returns a cached grounded response ONLY if:
      1. Exact 12-part key matches,
      2. Stored verdict == 'grounded', AND
      3. Every citation passes zero-LLM re-verification against the active snapshot.
    """
    settings = settings or get_settings()
    try:
        with get_connection(settings.database_url) as conn:
            key, snapshot_id, components = build_cache_key(
                conn, project_id, question, agent_mode, provider, model_id, scope=scope, top_k=top_k, settings=settings
            )
            if not key or snapshot_id is None:
                return None

            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT answer, verdict, citations, metadata, created_at
                    FROM query_cache
                    WHERE cache_key = %s AND verdict = 'grounded'
                    """,
                    (key,),
                )
                row = cur.fetchone()
            if not row:
                return None

            citations = list(row.get("citations") or [])
            if not reverify_cached_citations(conn, project_id, snapshot_id, row["answer"], citations, settings):
                return None

            meta = dict(row.get("metadata") or {})
            return {
                "answer": row["answer"],
                "agent_mode": agent_mode,
                "agents_invoked": meta.get("agents_invoked", ["cache_replay"]),
                "grounded": True,
                "verdict": "grounded",
                "verdict_reason": "cache_replay_verified",
                "verification_mode": "cache_replay",
                "cache_hit": True,
                "cache_key": key,
                "attempts": 0,
                "tool_calls": [],
                "citations_valid": True,
                "valid_citations": citations,
                "invalid_citations": [],
                "evidence": {"cache_replay": True, "reverified_citations": len(citations)},
                "searched": [],
                "support": meta.get("support"),
                "rejected_draft": None,
            }
    except Exception:
        return None


def store_grounded_answer(
    project_id: str,
    question: str,
    agent_mode: str,
    provider: str,
    model_id: str,
    result: Dict[str, Any],
    scope: str = "all",
    top_k: int = 8,
    settings: Optional[AppSettings] = None,
) -> bool:
    """
    Store a verified `grounded` answer in `query_cache` (Doc 10 §4.4).
    Strictly refuses to store abstained or rejected answers.
    """
    if result.get("verdict") != "grounded" or not result.get("grounded"):
        return False
    settings = settings or get_settings()
    try:
        with get_connection(settings.database_url) as conn:
            key, snapshot_id, components = build_cache_key(
                conn, project_id, question, agent_mode, provider, model_id, scope=scope, top_k=top_k, settings=settings
            )
            if not key or snapshot_id is None:
                return False

            meta = {
                "agents_invoked": result.get("agents_invoked") or [],
                "support": result.get("support"),
            }
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO query_cache (
                        cache_key, project_id, snapshot_id, normalised_question,
                        key_components, answer, verdict, citations, metadata, created_at
                    )
                    VALUES (%s, %s, %s, %s, %s::jsonb, %s, 'grounded', %s::jsonb, %s::jsonb, now())
                    ON CONFLICT (cache_key) DO UPDATE SET
                        answer = EXCLUDED.answer,
                        citations = EXCLUDED.citations,
                        metadata = EXCLUDED.metadata,
                        created_at = now()
                    """,
                    (
                        key,
                        project_id,
                        snapshot_id,
                        components["normalised_question"],
                        json.dumps(components),
                        result["answer"],
                        json.dumps(result.get("valid_citations") or []),
                        json.dumps(meta, default=str),
                    ),
                )
            conn.commit()
            return True
    except Exception:
        return False


def record_query_telemetry(
    project_id: str,
    question: str,
    agent_mode: str,
    provider: str,
    model_id: str,
    verdict: str,
    cache_hit: bool = False,
    rewrite_ms: Optional[float] = None,
    search_ms: Optional[float] = None,
    rerank_ms: Optional[float] = None,
    generation_ms: Optional[float] = None,
    verification_ms: Optional[float] = None,
    total_ms: Optional[float] = None,
    prompt_tokens_est: Optional[int] = None,
    completion_tokens_est: Optional[int] = None,
    turn_no: Optional[int] = None,
    session_id: Optional[str] = None,
    settings: Optional[AppSettings] = None,
) -> None:
    """Doc 10 §4.5 & §6.3: Log hashed question (never raw text) + span timing + token estimates."""
    settings = settings or get_settings()
    try:
        with get_connection(settings.database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT active_snapshot_id FROM projects WHERE project_id = %s",
                    (project_id,),
                )
                proj = cur.fetchone()
                snap_id = int(proj["active_snapshot_id"]) if proj and proj.get("active_snapshot_id") else None
                cur.execute(
                    """
                    INSERT INTO query_telemetry (
                        project_id, snapshot_id, question_sha256, agent_mode, provider, model_id,
                        verdict, cache_hit, rewrite_ms, search_ms, rerank_ms, generation_ms,
                        verification_ms, total_ms, prompt_tokens_est, completion_tokens_est,
                        turn_no, session_id
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        project_id,
                        snap_id,
                        question_sha256(question),
                        agent_mode,
                        provider,
                        model_id,
                        verdict,
                        bool(cache_hit),
                        rewrite_ms,
                        search_ms,
                        rerank_ms,
                        generation_ms,
                        verification_ms,
                        total_ms,
                        prompt_tokens_est,
                        completion_tokens_est,
                        turn_no,
                        session_id,
                    ),
                )
            conn.commit()
    except Exception:
        pass


def summarize_telemetry(
    project_id: str,
    settings: Optional[AppSettings] = None,
) -> Dict[str, Any]:
    """Summarize repeat rate, latency breakdown, and session token stats (Doc 10 §4.5 & §6.3)."""
    settings = settings or get_settings()
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    COUNT(*) AS total_queries,
                    COUNT(DISTINCT (snapshot_id, question_sha256)) AS unique_queries,
                    COUNT(*) FILTER (WHERE cache_hit) AS cache_hits,
                    ROUND(AVG(rewrite_ms)::numeric, 2) AS avg_rewrite_ms,
                    ROUND(AVG(search_ms)::numeric, 2) AS avg_search_ms,
                    ROUND(AVG(rerank_ms)::numeric, 2) AS avg_rerank_ms,
                    ROUND(AVG(generation_ms)::numeric, 2) AS avg_generation_ms,
                    ROUND(AVG(verification_ms)::numeric, 2) AS avg_verification_ms,
                    ROUND(AVG(total_ms)::numeric, 2) AS avg_total_ms,
                    ROUND(AVG(prompt_tokens_est)::numeric, 1) AS avg_prompt_tokens,
                    MAX(turn_no) AS max_session_turn
                FROM query_telemetry
                WHERE project_id = %s
                """,
                (project_id,),
            )
            row = dict(cur.fetchone() or {})
    total = int(row.get("total_queries") or 0)
    unique = int(row.get("unique_queries") or 0)
    repeat_rate = round(((total - unique) / total), 4) if total > 0 else 0.0
    for k in list(row.keys()):
        if hasattr(row[k], "__float__") and not isinstance(row[k], (int, float, bool)):
            row[k] = float(row[k])
    row["project_id"] = project_id
    row["exact_repeat_rate"] = repeat_rate
    return row
