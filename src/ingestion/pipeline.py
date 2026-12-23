from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.config import AppSettings, get_settings
from src.db.checkpoints import begin_ingest_run, file_sha256, fingerprint
from src.db.connection import detect_capabilities
from src.db.repository import KnowledgeRepository
from src.db.schema import init_database
from src.ingestion.brd_parser import parse_brd_document
from src.ingestion.code_analyzer import analyze_repository
from src.ingestion.customizations import compile_customizations
from src.ingestion.git_ingestor import extract_repo_manifests, sync_git_repository
from src.ingestion.graph_visualizer import render_graph_html
from src.ingestion.sync_engine import compute_sync_impact
from src.ingestion.lifecycle import record_publish
from src.ingestion.wiki_compiler import WikiCompiler
from src.providers.registry import ProviderRegistry, get_provider_registry
from src.providers.usage_tracker import usage_scope, with_token_usage

logger = logging.getLogger(__name__)


# Units are embedded and flushed to Postgres in slices of this size so vectors are released incrementally instead of
# accumulating in memory for the whole repository (merged from origin/master 75b73fd). The slice size is only a memory
# bound: every unit is always covered, including a project smaller than one slice and a last partial slice.
EMBED_FLUSH_SIZE = 5000


def count_capped_units(units: List[Dict[str, Any]]) -> int:
    """Units whose searchable copy (`indexed_text`) will be capped at insert (see `cap_indexed_text`); reported in the stats."""
    from src.db.repository import MAX_INDEXED_TEXT_CHARS

    # a unit reloaded on a resumed ingest already carries the capped text, so its metadata flag counts too
    return sum(
        1 for u in units
        if len(u.get("indexed_text") or "") > MAX_INDEXED_TEXT_CHARS or (u.get("metadata") or {}).get("indexed_text_truncated")
    )


def _embed_units_with_cache(
    repo: KnowledgeRepository,
    conn: Any,
    project_id: str,
    units: List[Dict[str, Any]],
    registry: ProviderRegistry,
    allow_offline_fallback: bool = True,
    run: Any = None,
    batch_size: Optional[int] = None,
    skip_report: Optional[Dict[str, Any]] = None,
    flush_size: Optional[int] = None,
    retry_only: bool = False,
) -> Tuple[str, int, int]:
    """
    Embed units using the active dynamic embedding provider with a content-addressed vector cache.
    Returns (model_id, newly_embedded_count, cache_hit_count).

    What is embedded (`src/ingestion/embed_text.py`): a unit is embedded as its full text, or, when that cannot work, as a
    REDUCED text (header plus a bounded excerpt for an over-long code unit, header only for generated assets, encoded
    blobs replaced by a marker). A unit the provider refuses (content-safety 400/422) is retried with the first half of its
    text and then with its header alone. Nothing is skipped; `unit_embeddings.content_sha256` holds the hash of the text
    that was actually embedded, so two files with the same content but different paths get their own vector.

    Work is streamed in slices (`flush_size`, else INGEST_EMBED_FLUSH_SIZE, else EMBED_FLUSH_SIZE). With `run` (an
    `IngestRun`, Phase 5B) the new vectors are embedded in batches of `batch_size` and each batch is committed, so an
    interrupted ingest keeps every finished batch and the resumed run finds them in the cache.

    Every unit that is not embedded as its full text is counted, never hidden. `skip_report` receives
    `{"count": reduced + missing, "reduced": n, "missing": n, "reasons": {reason: n}, "examples": [...]}`; `missing` units
    have no vector at all (they stay searchable through the lexical and trigram branches), `reduced` units have a vector of
    their reduced text. A warning is logged when `count` is not zero.
    """
    embedder = registry.get_embedder(allow_offline_fallback=allow_offline_fallback)
    caps = detect_capabilities(conn)

    if flush_size is None:
        try:
            flush_size = get_settings().ingest_embed_flush_size
        except Exception:
            flush_size = None
    flush = max(1, int(flush_size or EMBED_FLUSH_SIZE))
    if batch_size is None:  # the batch is also the unit of progress that survives a crash: never one giant call
        try:
            batch_size = get_settings().ingest_embed_batch_size
        except Exception:
            batch_size = None

    report: Dict[str, Any] = {"count": 0, "reduced": 0, "missing": 0, "reasons": {}, "examples": []}

    def _note(u: Dict[str, Any], reason: str, missing: bool) -> None:
        report["count"] += 1
        report["missing" if missing else "reduced"] += 1
        report["reasons"][reason] = report["reasons"].get(reason, 0) + 1
        if len(report["examples"]) < 5:
            report["examples"].append(
                {"unit_id": u.get("unit_id"), "path": u.get("symbol_or_path"), "unit_type": u.get("unit_type"), "reason": reason}
            )

    with usage_scope(
        project_id=project_id,
        snapshot_id=getattr(run, "snapshot_id", None),
        database_url=getattr(repo, "database_url", None),
    ):
        return _embed_units_loop(
            repo=repo,
            conn=conn,
            project_id=project_id,
            units=units,
            embedder=embedder,
            caps=caps,
            flush=flush,
            batch_size=batch_size,
            run=run,
            skip_report=skip_report,
            report=report,
            _note=_note,
            retry_only=retry_only,
        )


def _embed_units_loop(
    *,
    repo: KnowledgeRepository,
    conn: Any,
    project_id: str,
    units: List[Dict[str, Any]],
    embedder: Any,
    caps: Any,
    flush: int,
    batch_size: Optional[int],
    run: Any,
    skip_report: Optional[Dict[str, Any]],
    report: Dict[str, Any],
    _note: Any,
    retry_only: bool = False,
) -> Tuple[str, int, int]:
    from src.ingestion.embed_text import (
        PROVIDER_PIECE_POOLED,
        PROVIDER_REJECTED,
        body_pieces,
        embed_key,
        plan_embed_text,
        pool_vectors,
        retry_plans,
    )

    new_count = 0
    cache_hits = 0
    registered_id: Optional[str] = None

    def _register() -> None:
        nonlocal registered_id
        registered_id = embedder.model_id
        repo.register_embedding_model(
            conn,
            model_id=embedder.model_id,
            provider=embedder.provider_name,
            model_name=embedder.model_name,
            dimensions=embedder.dimensions,
        )

    for start in range(0, len(units), flush):
        slice_units = units[start : start + flush]
        plans = [plan_embed_text(u) for u in slice_units]
        keys = [embed_key(pl.text) for pl in plans]
        cached = repo.get_cached_embeddings(conn, project_id, embedder.model_id, keys)
        vec_by_key: Dict[str, List[float]] = dict(cached)

        units_by_key: Dict[str, List[Dict[str, Any]]] = {}
        text_by_key: Dict[str, str] = {}
        for u, pl, k in zip(slice_units, plans, keys):
            units_by_key.setdefault(k, []).append(u)
            if k not in vec_by_key:
                text_by_key.setdefault(k, pl.text)

        # ---- main pass: every uncached text once, in batches; every batch is written and committed before the next one
        # starts (all callers, not only the resumable ingest), so a crash loses at most the batch that was in flight
        pending = [] if retry_only else list(text_by_key.keys())  # retry_only: the full text was already refused once, go straight to the ladder
        use_full_slice = bool(getattr(embedder, "uses_async_batch_api", False))
        step = max(1, len(pending)) if (use_full_slice or not batch_size) else max(1, int(batch_size))
        for b in range(0, len(pending), step):
            chunk = pending[b : b + step]
            vecs = embedder.embed_texts([text_by_key[k] for k in chunk], input_type="passage")
            if len(vecs) != len(chunk):  # a short reply must never shift vectors onto the wrong texts: fail the whole batch
                logger.error("Embedder returned %d vector(s) for %d text(s); the batch is treated as refused.", len(vecs), len(chunk))
                vecs = [None] * len(chunk)
            fresh = {k: v for k, v in zip(chunk, vecs) if v}
            vec_by_key.update(fresh)
            new_count += len(fresh)
            if fresh:
                if registered_id != embedder.model_id:
                    _register()
                repo.upsert_embeddings(
                    conn,
                    [(project_id, u["unit_id"], embedder.model_id, k, fresh[k]) for k in fresh for u in units_by_key[k]],
                    caps=caps,
                )
                if run is not None:
                    run.progress("embed", {"vectors_committed": new_count, "slice_start": start})

        # ---- retry pass: texts the provider refused are retried reduced (first half, then header only)
        retried: Dict[str, Tuple[str, List[float], str]] = {}  # refused key -> (retry key, vector, reason)
        refused = [k for k in text_by_key if k not in vec_by_key]
        if refused:
            from src.ingestion.embed_text import EmbedPlan

            ladders = {k: retry_plans(EmbedPlan(text_by_key[k])) for k in refused}
            for stage in range(3):
                todo = {k: ladders[k][stage] for k in refused if k not in retried and len(ladders[k]) > stage}
                if not todo:
                    continue
                rkeys = {k: embed_key(rt) for k, (_reason, rt) in todo.items()}
                rcached = repo.get_cached_embeddings(conn, project_id, embedder.model_id, list(rkeys.values()))
                need = {rk: todo[k][1] for k, rk in rkeys.items() if rk not in rcached}
                rfresh: Dict[str, List[float]] = {}
                if need:
                    order = list(need.keys())
                    rvecs = embedder.embed_texts([need[rk] for rk in order], input_type="passage")
                    if len(rvecs) != len(order):
                        rvecs = [None] * len(order)
                    rfresh = {rk: v for rk, v in zip(order, rvecs) if v}
                    new_count += len(rfresh)
                for k, rk in rkeys.items():
                    vec = rcached.get(rk) or rfresh.get(rk)
                    if vec:
                        retried[k] = (rk, vec, todo[k][0])

            # last resort: the body as a whole is refused, so embed it in small line pieces, drop the pieces the provider refuses
            # and average the rest. A vector of part of the unit finds it far better than no vector at all.
            still = [k for k in refused if k not in retried]
            piece_texts = {k: body_pieces(text_by_key[k]) for k in still}
            flat = [(k, pt) for k, pts in piece_texts.items() for pt in pts]
            if flat:
                pvecs = embedder.embed_texts([pt for _k, pt in flat], input_type="passage")
                if len(pvecs) != len(flat):
                    pvecs = [None] * len(flat)
                accepted: Dict[str, List[Tuple[str, List[float]]]] = {}
                for (k, pt), v in zip(flat, pvecs):
                    if v:
                        accepted.setdefault(k, []).append((pt, v))
                for k, got in accepted.items():
                    pooled = pool_vectors([v for _pt, v in got])
                    retried[k] = (embed_key("\n".join(pt for pt, _v in got)), pooled, PROVIDER_PIECE_POOLED)
                    new_count += 1

        # ---- store one row per unit and account for every unit that is not embedded as its full text
        rows = []
        missing_ids: List[str] = []
        for u, pl, k in zip(slice_units, plans, keys):
            if k in vec_by_key:
                if k in cached:
                    cache_hits += 1
                rows.append((project_id, u["unit_id"], embedder.model_id, k, vec_by_key[k]))
                if pl.reason:
                    _note(u, pl.reason, missing=False)
            elif k in retried:
                rk, vec, reason = retried[k]
                rows.append((project_id, u["unit_id"], embedder.model_id, rk, vec))
                _note(u, reason, missing=False)
            else:
                _note(u, PROVIDER_REJECTED, missing=True)
                missing_ids.append(u["unit_id"])

        if registered_id != embedder.model_id and (rows or missing_ids):
            _register()
        if rows:
            repo.upsert_embeddings(conn, rows, caps=caps)
        if missing_ids:
            # unit ids are stable across snapshots: a changed unit that can no longer be embedded must not keep the vector
            # of its old text (search, coverage and reconcile would count it as embedded while the report says it is not)
            repo.delete_embeddings(conn, project_id, embedder.model_id, missing_ids)

    if registered_id is None:
        _register()

    if report["count"]:
        logger.warning(
            "%d unit(s) were not embedded as their full text (%d reduced, %d with no vector: %s). Examples: %s",
            report["count"],
            report["reduced"],
            report["missing"],
            ", ".join(f"{k}={v}" for k, v in sorted(report["reasons"].items())),
            "; ".join(str(e.get("path") or e.get("unit_id")) for e in report["examples"]),
        )
    if units and len(units) >= 10 and report["missing"] / len(units) > 0.5:
        # a wrong model name, an auth problem or an oversized request refuses (nearly) everything: say so loudly
        report["systemic_failure"] = True
        logger.error(
            "%d of %d units have NO vector. This looks systemic (model name, credentials, request size), not content: check the "
            "embedding provider before trusting vector search on this project.", report["missing"], len(units),
        )
    if skip_report is not None:
        skip_report.clear()
        skip_report.update(report)
    return embedder.model_id, new_count, cache_hits


def _fetch_project_overview_inputs(conn: Any, project_id: str, snapshot_id: int) -> Tuple[List[Dict], List[Dict], int, int]:
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM sources WHERE project_id = %s ORDER BY ingested_at DESC", (project_id,))
        sources = list(cur.fetchall())
        cur.execute(
            "SELECT * FROM facts WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL",
            (project_id, snapshot_id),
        )
        facts = list(cur.fetchall())
        cur.execute(
            "SELECT COUNT(*) AS cnt FROM requirements WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL",
            (project_id, snapshot_id),
        )
        req_count = int(cur.fetchone()["cnt"])
        cur.execute(
            "SELECT COUNT(DISTINCT community_id) AS cnt FROM kg_nodes WHERE project_id = %s AND snapshot_id = %s",
            (project_id, snapshot_id),
        )
        mod_count = int(cur.fetchone()["cnt"])
    return sources, facts, req_count, mod_count


def _auto_path_state_and_lint(project_id: str, settings: AppSettings) -> Dict[str, Any]:
    """After publish: flag units of leftover copies / disabled modules in their metadata, and store the Magento wiring lint as
    `lint_finding` facts. Both are deterministic and cheap; neither ever fails an ingest."""
    out: Dict[str, Any] = {}
    try:
        from src.ingestion import lifecycle as lc
        from src.retrieval.path_state import mark_unit_states

        with KnowledgeRepository(settings.database_url).connect() as conn:
            snap = lc.active_snapshot(conn, project_id)
            out["unit_path_state"] = mark_unit_states(conn, project_id, int(snap)) if snap is not None else {"status": "no_active_snapshot"}
    except Exception as exc:
        out["unit_path_state"] = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
    try:
        from src.ingestion.magento_lint import run_lint

        out["wiring_lint"] = run_lint(project_id, settings)
    except Exception as exc:
        out["wiring_lint"] = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
    return out


def _auto_conformance(project_id: str, settings: AppSettings) -> Dict[str, Any]:
    """Re-run the cheap conformance checks (regex and graph rules, no linters) against the new snapshot. Never fails an ingest."""
    try:
        from src.frameworks.conformance import run_conformance

        res = run_conformance(project_id, settings, run_linters=False)
        return {k: res.get(k) for k in ("status", "rules_checked", "findings", "active_rules")}
    except Exception as exc:
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}


def _auto_framework_research(
    detected_frameworks: List[Any],
    repo_dir: Path,
    settings: AppSettings,
    enabled: Optional[bool] = None,
    skip_embeddings: bool = False,
) -> List[Dict[str, Any]]:
    """
    Safe auto-trigger for Framework Knowledge Agent during repo ingestion.
    Reuses fresh packs with 0 LLM calls, skips unknown frameworks without seed lists,
    runs parallel Google ADK research only for missing/stale packs, and never breaks an ingest.
    """
    should_run = settings.auto_framework_research if enabled is None else bool(enabled)
    if not should_run or not detected_frameworks:
        return []
    try:
        from qa_agent.framework_team.runner import ensure_framework_packs_for_repo

        return ensure_framework_packs_for_repo(
            detected_frameworks=detected_frameworks,
            repo_dir=repo_dir,
            settings=settings,
            skip_embeddings=skip_embeddings,
        )
    except Exception as exc:
        return [{"status": "failed", "error": f"{type(exc).__name__}: {exc}"}]


def _reconstruct_frameworks(items: List[Dict[str, Any]]) -> List[Any]:
    """Rebuild FrameworkFact objects from checkpoint payload dicts (used when resuming past analyze)."""
    if not items:
        return []
    from src.frameworks.detector import FrameworkFact

    fields = {"framework", "display", "sub_root", "role", "version", "version_source", "edition", "language", "evidence", "secondary"}
    out = []
    for item in items:
        if isinstance(item, dict) and item.get("framework"):
            out.append(FrameworkFact(**{k: v for k, v in item.items() if k in fields}))
    return out


def _fail_snapshot(
    repo_db: KnowledgeRepository,
    conn: Any,
    project_id: str,
    prev_snapshot_id: Optional[int],
    snapshot_id: int,
    replaced_source_type: str,
    exc: Exception,
    replaced_source_id: Optional[str] = None,
) -> None:
    """Give carried-forward rows back to the active snapshot, then record the failure."""
    try:
        repo_db.restore_carried_rows(
            conn,
            project_id=project_id,
            prev_snapshot_id=prev_snapshot_id,
            failed_snapshot_id=snapshot_id,
            replaced_source_type=replaced_source_type,
            replaced_source_id=replaced_source_id,
        )
    finally:
        repo_db.mark_snapshot_failed(conn, snapshot_id, str(exc))


@with_token_usage
def ingest_repository(
    project_id: str,
    repo_source: str,
    branch: Optional[str] = None,
    compile_wiki_with_llm: Optional[bool] = None,
    skip_embeddings: bool = False,
    incremental: bool = False,
    auto_framework_research: Optional[bool] = None,
    settings: Optional[AppSettings] = None,
    registry: Optional[ProviderRegistry] = None,
    resume: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    End-to-end GitHub repository ingestion pipeline with atomic snapshot cut-over.
    Step checkpoints (Phase 5B): an interrupted ingest with the same inputs resumes its snapshot (`resume=None` follows
    INGEST_AUTO_RESUME, `False` always starts fresh); only the final atomic publish changes what readers see.
    When `incremental=True` (Agent 6 Sync & Impact), computes `body_sha256` / `callers_sha256`
    diffs against the active snapshot and recompiles only affected module wiki articles.
    """
    settings = settings or get_settings()
    registry = registry or get_provider_registry()
    init_database(settings.database_url)

    repo_db = KnowledgeRepository(settings.database_url)
    mirror_dir = settings.raw_dir / project_id / "git_mirror"
    wiki_dir = settings.wiki_dir / project_id

    mirror = sync_git_repository(repo_source, mirror_dir, branch=branch)
    repo_source = mirror.remote_uri  # from here on only the URL WITHOUT credentials: it is stored, hashed, logged and printed
    if mirror.checkout_warnings:
        logger.warning("%d file(s) could not be written into the mirror's working tree (%s ...); they stay in the git objects", len(mirror.checkout_warnings), mirror.checkout_warnings[0])
    source_id = f"src_repo_{hashlib.sha256(f'{project_id}:{repo_source}'.encode()).hexdigest()[:12]}"

    with repo_db.connect() as conn, usage_scope(project_id=project_id, database_url=settings.database_url):
        caps = detect_capabilities(conn)
        proj = repo_db.ensure_project(conn, project_id, name=project_id, wiki_path=str(wiki_dir), caps=caps)
        prev_snapshot_id = proj.get("active_snapshot_id")
        prev_nodes, prev_edges = (
            repo_db.get_snapshot_kg_state(conn, project_id, prev_snapshot_id)
            if incremental and prev_snapshot_id
            else ([], [])
        )
        run = begin_ingest_run(
            repo_db, conn, project_id, "repo",
            fingerprint("repo", repo_source, mirror.commit_sha, mirror.tree_sha256, incremental, skip_embeddings),
            trigger_type="github_sync" if incremental else "github_ingest",
            resume=resume, settings=settings,
        )
        snapshot_id = run.snapshot_id

        try:
            if run.is_done("units"):
                # Resuming after `units` already committed: skip re-analyzing, DB writes, and LLM wiki compile.
                analyze_meta = run.payload("analyze")
                all_units = repo_db.get_snapshot_units(conn, project_id, snapshot_id)
                kg_nodes, kg_edges = repo_db.get_snapshot_kg_state(conn, project_id, snapshot_id)
                parsed_file_count = int(analyze_meta.get("files") or 0)
                quarantined_file_count = int(analyze_meta.get("quarantined_files") or 0)
                kg_node_count = int(analyze_meta.get("nodes") or len(kg_nodes))
                kg_edge_count = int(analyze_meta.get("edges") or len(kg_edges))
                community_count = int(analyze_meta.get("communities") or 0)
                framework_dicts = list(analyze_meta.get("frameworks") or [])
                detected_frameworks = _reconstruct_frameworks(framework_dicts)
                wiring_findings_count = int(analyze_meta.get("wiring_findings") or 0)
                analysis_warnings = list(analyze_meta.get("analysis_warnings") or [])
                impact_dict = analyze_meta.get("impact")
                compiler = WikiCompiler(wiki_dir)
            else:
                analysis = analyze_repository(
                    project_id=project_id,
                    snapshot_id=snapshot_id,
                    source_id=source_id,
                    repo_dir=mirror.repo_dir,
                    commit_sha=mirror.commit_sha,
                )
                impact = (
                    compute_sync_impact(prev_nodes, prev_edges, analysis.nodes, analysis.edges)
                    if incremental and prev_nodes
                    else None
                )
                impact_dict = impact.to_dict() if impact is not None else None
                framework_dicts = [f.to_dict() for f in analysis.frameworks]
                detected_frameworks = analysis.frameworks
                parsed_file_count = analysis.parsed_file_count
                quarantined_file_count = len(analysis.quarantined_files)
                kg_nodes, kg_edges = analysis.nodes, analysis.edges
                kg_node_count, kg_edge_count = len(analysis.nodes), len(analysis.edges)
                community_count = len(analysis.communities)
                wiring_findings_count = len(analysis.wiring_notes)
                analysis_warnings = analysis.warnings[:20]
                run.mark(
                    "analyze",
                    {
                        "files": parsed_file_count,
                        "quarantined_files": quarantined_file_count,
                        "nodes": kg_node_count,
                        "edges": kg_edge_count,
                        "communities": community_count,
                        "frameworks": framework_dicts,
                        "wiring_findings": wiring_findings_count,
                        "analysis_warnings": analysis_warnings,
                        "impact": impact_dict,
                    },
                )

                manifest_facts = extract_repo_manifests(mirror.repo_dir, mirror.commit_sha)
                for mf in manifest_facts:
                    mf["project_id"] = project_id
                    mf["snapshot_id"] = snapshot_id

                source_record = {
                    "source_id": source_id,
                    "project_id": project_id,
                    "source_type": "github_repo",
                    "display_name": Path(repo_source.rstrip("/")).name or project_id,
                    "uri": repo_source,
                    "version_label": mirror.commit_sha,
                    "content_sha256": mirror.tree_sha256,
                    "parser_name": analysis.parser_version.split(":")[0],
                    "parser_version": analysis.parser_version,
                    "page_count": analysis.parsed_file_count,
                    "pages_passed_gates": analysis.parsed_file_count,
                    "quarantined_pages": [],
                    "metadata": {
                        "branch": mirror.branch,
                        "mirror_dir": str(mirror.repo_dir),
                        "quarantined_file_count": len(analysis.quarantined_files),
                    },
                }
                combined_facts = manifest_facts + analysis.facts
                if not run.is_done("db_write"):
                    repo_db.upsert_source(conn, source_record)
                    repo_db.insert_kg(conn, analysis.nodes, analysis.edges)
                    repo_db.insert_facts(conn, combined_facts)
                    run.mark("db_write", {"facts": len(combined_facts)})

                # Compile Git-backed Markdown Wiki (Agent 4 <-> Agent 5 with max 2 retries)
                use_llm = (
                    settings.enable_wiki_llm_compile
                    if compile_wiki_with_llm is None
                    else compile_wiki_with_llm
                )
                llm_client = None
                if use_llm:
                    try:
                        llm_client = registry.get_llm_client()
                    except Exception:
                        llm_client = None

                compiler = WikiCompiler(wiki_dir, llm_client=llm_client)
                compiler.write_source_card(source_record)
                only_comms = impact.impacted_communities if impact is not None else None
                module_chunks = compiler.compile_code_modules(
                    project_id=project_id,
                    snapshot_id=snapshot_id,
                    commit_sha=mirror.commit_sha,
                    nodes=analysis.nodes,
                    edges=analysis.edges,
                    communities=analysis.communities,
                    use_llm=bool(llm_client),
                    only_communities=only_comms,
                )
                arch_wf_chunks = compiler.compile_architecture_and_workflows(
                    project_id=project_id,
                    snapshot_id=snapshot_id,
                    commit_sha=mirror.commit_sha,
                    nodes=analysis.nodes,
                    edges=analysis.edges,
                    facts=combined_facts,
                )
                custom_chunks = compile_customizations(
                    compiler, project_id, snapshot_id, mirror.commit_sha,
                    analysis.nodes, analysis.edges, analysis.wiring_notes,
                )
                wiki_chunks = module_chunks + arch_wf_chunks + custom_chunks
                run.mark("wiki_compile", {"wiki_chunks": len(wiki_chunks)})

                all_units = analysis.units + wiki_chunks
                repo_db.insert_units(conn, all_units)
                run.mark("units", {"units": len(all_units)})

            model_id = None
            new_embs = 0
            cache_hits = 0
            embed_skips: Dict[str, Any] = {}
            if run.is_done("embed"):
                embed_meta = run.payload("embed")
                model_id = embed_meta.get("model_id")
                new_embs = int(embed_meta.get("new") or 0)
                cache_hits = int(embed_meta.get("cache_hits") or 0)
                embed_skips = dict(embed_meta.get("skipped") or {})
            else:
                if not skip_embeddings and all_units:
                    model_id, new_embs, cache_hits = _embed_units_with_cache(
                        repo_db, conn, project_id, all_units, registry, allow_offline_fallback=True,
                        run=run, batch_size=getattr(settings, "ingest_embed_batch_size", 128),
                        skip_report=embed_skips,
                    )
                run.mark("embed", {"model_id": model_id, "new": new_embs, "cache_hits": cache_hits, "skipped": embed_skips})

            # Publish atomically (carries forward untouched BRD/other sources inside the SAME commit!)
            stats = {
                "commit_sha": mirror.commit_sha,
                "incremental": incremental,
                "parsed_files": parsed_file_count,
                "quarantined_files": quarantined_file_count,
                "kg_nodes": kg_node_count,
                "kg_edges": kg_edge_count,
                "communities": community_count,
                "units_stored": len(all_units),
                "embed_model": model_id,
                "new_embeddings": new_embs,
                "cached_embeddings": cache_hits,
                "embedding_skipped": embed_skips,
                "mirror_warnings": mirror.checkout_warnings[:20],
                "indexed_text_truncated": count_capped_units(all_units),
                "frameworks": framework_dicts,
                "wiring_findings": wiring_findings_count,
                "analysis_warnings": analysis_warnings,
            }
            if impact_dict is not None:
                stats["impact"] = impact_dict
            stats["run"] = run.report()

            repo_db.publish_snapshot(
                conn,
                project_id=project_id,
                snapshot_id=snapshot_id,
                active_embed_model=model_id,
                wiki_git_commit=None,
                stats=stats,
                prev_snapshot_id=prev_snapshot_id,
                replaced_source_type="github_repo",
            )
            run.complete()
            stats["lifecycle"] = record_publish(conn, project_id, "repo", stats)
            try:
                from src.ingestion.glossary import check_glossary, propose_glossary_entries

                stats["glossary_check"] = check_glossary(
                    project_id, conn=conn, snapshot_id=snapshot_id, settings=settings
                )
                if getattr(settings, "auto_glossary_propose", True):
                    stats["glossary_proposals"] = propose_glossary_entries(
                        project_id, conn=conn, snapshot_id=snapshot_id, settings=settings
                    )
                conn.commit()
            except Exception as exc:
                stats["glossary_check"] = {"error": f"{type(exc).__name__}: {exc}"}
            try:
                from src.ingestion.saved_concepts import sync_concepts

                stats["saved_concepts"] = sync_concepts(project_id, snapshot_id, settings)
            except Exception as exc:
                stats["saved_concepts"] = {"error": f"{type(exc).__name__}: {exc}"}
            try:
                from src.ingestion.memory_hygiene import sweep_memory

                stats["memory_sweep"] = sweep_memory(project_id, settings)
            except Exception as exc:
                stats["memory_sweep"] = {"error": f"{type(exc).__name__}: {exc}"}
            fw_research = _auto_framework_research(
                detected_frameworks,
                mirror.repo_dir,
                settings,
                enabled=auto_framework_research,
                skip_embeddings=skip_embeddings,
            )
            if fw_research:
                stats["framework_research"] = fw_research
            stats["conformance"] = _auto_conformance(project_id, settings)
            stats.update(_auto_path_state_and_lint(project_id, settings))

            sources, facts, req_count, mod_count = _fetch_project_overview_inputs(conn, project_id, snapshot_id)
            graph_html_path = render_graph_html(
                project_id=project_id,
                snapshot_id=snapshot_id,
                commit_sha=mirror.commit_sha,
                nodes=kg_nodes,
                edges=kg_edges,
                output_path=wiki_dir / "graph.html",
            )
            stats["graph_html"] = str(graph_html_path)
            mode_label = "Synced (incremental)" if incremental else "Ingested"
            compiler.append_log(
                f"{mode_label} repo `{repo_source}` @ `{mirror.commit_sha[:10]}` "
                f"({parsed_file_count} files, {kg_node_count} nodes, {community_count} modules)"
            )
            wiki_commit = compiler.rebuild_index_and_overview(
                project_id=project_id,
                snapshot_id=snapshot_id,
                sources=sources,
                facts=facts,
                req_count=req_count,
                module_count=mod_count,
            )
            stats["wiki_commit"] = wiki_commit
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE snapshots SET wiki_git_commit = %s WHERE snapshot_id = %s",
                    (wiki_commit, snapshot_id),
                )
            conn.commit()
            return {"project_id": project_id, "snapshot_id": snapshot_id, **stats}

        except Exception as exc:
            if not run.published:
                run.interrupted(exc)
            repo_db.mark_snapshot_failed(conn, snapshot_id, str(exc))
            raise


def sync_repository(
    project_id: str,
    repo_source: Optional[str] = None,
    branch: Optional[str] = None,
    compile_wiki_with_llm: Optional[bool] = None,
    skip_embeddings: bool = False,
    settings: Optional[AppSettings] = None,
    registry: Optional[ProviderRegistry] = None,
) -> Dict[str, Any]:
    """Agent 6 (Sync & Impact): incrementally pull latest commits and recompile only impacted modules."""
    settings = settings or get_settings()
    if not repo_source:
        repo_db = KnowledgeRepository(settings.database_url)
        with repo_db.connect() as conn, usage_scope(project_id=project_id, database_url=settings.database_url):
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT uri FROM sources
                    WHERE project_id = %s AND source_type = 'github_repo'
                    ORDER BY ingested_at DESC LIMIT 1
                    """,
                    (project_id,),
                )
                row = cur.fetchone()
                if not row:
                    raise ValueError(
                        f"No existing github_repo source found for project '{project_id}'. "
                        f"Pass --repo or run `ingest-repo` first."
                    )
                repo_source = row["uri"]
    return ingest_repository(
        project_id=project_id,
        repo_source=repo_source,
        branch=branch,
        compile_wiki_with_llm=compile_wiki_with_llm,
        skip_embeddings=skip_embeddings,
        incremental=True,
        settings=settings,
        registry=registry,
    )


@with_token_usage
def ingest_brd(
    project_id: str,
    brd_file: Path,
    version_label: str = "v1",
    skip_embeddings: bool = False,
    settings: Optional[AppSettings] = None,
    registry: Optional[ProviderRegistry] = None,
    resume: Optional[bool] = None,
) -> Dict[str, Any]:
    """End-to-end Phase 1 BRD (PDF/DOCX/MD) ingestion pipeline with per-page gates & PageIndex outline (resumable, see ingest_repository)."""
    settings = settings or get_settings()
    registry = registry or get_provider_registry()
    init_database(settings.database_url)

    if not brd_file.exists():
        raise FileNotFoundError(f"BRD file not found: {brd_file}")

    repo_db = KnowledgeRepository(settings.database_url)
    raw_docs_dir = settings.raw_dir / project_id / "docs"
    wiki_dir = settings.wiki_dir / project_id
    source_id = f"src_brd_{hashlib.sha256(f'{project_id}:{brd_file.name}:{version_label}'.encode()).hexdigest()[:12]}"

    with repo_db.connect() as conn, usage_scope(project_id=project_id, database_url=settings.database_url):
        caps = detect_capabilities(conn)
        proj = repo_db.ensure_project(conn, project_id, name=project_id, wiki_path=str(wiki_dir), caps=caps)
        prev_snapshot_id = proj.get("active_snapshot_id")
        run = begin_ingest_run(
            repo_db, conn, project_id, "brd",
            fingerprint("brd", source_id, file_sha256(brd_file), version_label, skip_embeddings),
            trigger_type="brd_ingest", resume=resume, settings=settings,
        )
        snapshot_id = run.snapshot_id

        try:
            if run.is_done("units"):
                # Resuming after `units` committed: skip re-parsing the PDF/DOCX (including Docling/OCR) and DB inserts.
                parse_meta = run.payload("parse")
                brd_units = repo_db.get_snapshot_units(conn, project_id, snapshot_id)
                source_record, brd_outline_nodes, brd_requirements = repo_db.get_snapshot_brd_state(
                    conn, project_id, snapshot_id, source_id
                )
                parser_version = str(parse_meta.get("parser_version") or (source_record or {}).get("parser_version") or "")
                page_count = int(parse_meta.get("pages") if parse_meta.get("pages") is not None else (source_record or {}).get("page_count") or 0)
                pages_passed_gates = int(
                    parse_meta.get("pages_passed_gates")
                    if parse_meta.get("pages_passed_gates") is not None
                    else (source_record or {}).get("pages_passed_gates") or 0
                )
                quarantined_pages = list(
                    parse_meta.get("quarantined_pages")
                    if parse_meta.get("quarantined_pages") is not None
                    else (source_record or {}).get("quarantined_pages") or []
                )
            else:
                parsed = parse_brd_document(
                    project_id=project_id,
                    snapshot_id=snapshot_id,
                    source_id=source_id,
                    input_file=brd_file,
                    raw_docs_dir=raw_docs_dir,
                    version_label=version_label,
                )
                parser_version = parsed.parser_version
                page_count = parsed.page_count
                pages_passed_gates = parsed.pages_passed_gates
                quarantined_pages = list(parsed.quarantined_pages)
                brd_outline_nodes = parsed.outline_nodes
                brd_units = parsed.units
                brd_requirements = parsed.requirements
                run.mark(
                    "parse",
                    {
                        "pages": page_count,
                        "pages_passed_gates": pages_passed_gates,
                        "quarantined_pages": quarantined_pages,
                        "parser_version": parser_version,
                    },
                )

                source_record = {
                    "source_id": source_id,
                    "project_id": project_id,
                    "source_type": "brd",
                    "display_name": brd_file.name,
                    "uri": str(parsed.stored_raw_path),
                    "version_label": version_label,
                    "content_sha256": parsed.source_sha256,
                    "parser_name": parsed.parser_name,
                    "parser_version": parsed.parser_version,
                    "page_count": parsed.page_count,
                    "pages_passed_gates": parsed.pages_passed_gates,
                    "quarantined_pages": parsed.quarantined_pages,
                    "metadata": {"original_name": brd_file.name, **getattr(parsed, "source_metadata", {})},
                }
                repo_db.upsert_source(conn, source_record)
                repo_db.insert_outline_nodes(conn, brd_outline_nodes)
                repo_db.insert_units(conn, brd_units)
                repo_db.insert_requirements(conn, brd_requirements)
                run.mark("units", {"units": len(brd_units), "requirements": len(brd_requirements)})

            model_id = None
            new_embs = 0
            cache_hits = 0
            embed_skips: Dict[str, Any] = {}
            if run.is_done("embed"):
                embed_meta = run.payload("embed")
                model_id = embed_meta.get("model_id")
                new_embs = int(embed_meta.get("new") or 0)
                cache_hits = int(embed_meta.get("cache_hits") or 0)
                embed_skips = dict(embed_meta.get("skipped") or {})
            else:
                if not skip_embeddings and brd_units:
                    model_id, new_embs, cache_hits = _embed_units_with_cache(
                        repo_db, conn, project_id, brd_units, registry, allow_offline_fallback=True,
                        run=run, batch_size=getattr(settings, "ingest_embed_batch_size", 128),
                        skip_report=embed_skips,
                    )
                run.mark("embed", {"model_id": model_id, "new": new_embs, "cache_hits": cache_hits, "skipped": embed_skips})

            compiler = WikiCompiler(wiki_dir)
            if run.is_done("wiki_compile"):
                wiki_meta = run.payload("wiki_compile")
                outline_rel = str(wiki_meta.get("outline_wiki") or "")
                req_rel = str(wiki_meta.get("requirements_wiki") or "")
            else:
                if source_record:
                    compiler.write_source_card(source_record)
                outline_rel, req_rel = compiler.compile_brd_wiki(
                    source_id=source_id,
                    brd_name=brd_file.name,
                    version_label=version_label,
                    outline_nodes=brd_outline_nodes,
                    requirements=brd_requirements,
                )
                run.mark("wiki_compile", {"outline_wiki": outline_rel, "requirements_wiki": req_rel})

            stats = {
                "file": brd_file.name,
                "version": version_label,
                "parser": parser_version,
                "page_count": page_count,
                "pages_passed_gates": pages_passed_gates,
                "quarantined_pages": quarantined_pages,
                "outline_sections": len(brd_outline_nodes),
                "units_stored": len(brd_units),
                "requirements_extracted": len(brd_requirements),
                "outline_wiki": outline_rel,
                "requirements_wiki": req_rel,
                "embed_model": model_id,
                "new_embeddings": new_embs,
                "cached_embeddings": cache_hits,
                "embedding_skipped": embed_skips,
                "indexed_text_truncated": count_capped_units(brd_units),
                "run": run.report(),
            }
            repo_db.publish_snapshot(
                conn,
                project_id=project_id,
                snapshot_id=snapshot_id,
                active_embed_model=model_id,
                wiki_git_commit=None,
                stats=stats,
                prev_snapshot_id=prev_snapshot_id,
                replaced_source_type="brd",
            )
            run.complete()
            stats["lifecycle"] = record_publish(conn, project_id, "brd", stats)
            try:
                from src.ingestion.glossary import check_glossary, propose_glossary_entries

                stats["glossary_check"] = check_glossary(
                    project_id, conn=conn, snapshot_id=snapshot_id, settings=settings
                )
                if getattr(settings, "auto_glossary_propose", True):
                    stats["glossary_proposals"] = propose_glossary_entries(
                        project_id, conn=conn, snapshot_id=snapshot_id, settings=settings
                    )
                conn.commit()
            except Exception as exc:
                stats["glossary_check"] = {"error": f"{type(exc).__name__}: {exc}"}
            try:
                from src.ingestion.saved_concepts import sync_concepts

                stats["saved_concepts"] = sync_concepts(project_id, snapshot_id, settings)
            except Exception as exc:
                stats["saved_concepts"] = {"error": f"{type(exc).__name__}: {exc}"}
            try:
                from src.ingestion.memory_hygiene import sweep_memory

                stats["memory_sweep"] = sweep_memory(project_id, settings)
            except Exception as exc:
                stats["memory_sweep"] = {"error": f"{type(exc).__name__}: {exc}"}

            sources, facts, req_count, mod_count = _fetch_project_overview_inputs(conn, project_id, snapshot_id)
            compiler.append_log(
                f"Ingested BRD `{brd_file.name}` ({version_label}): "
                f"{page_count} pages ({pages_passed_gates} passed gates), "
                f"{len(brd_outline_nodes)} outline sections, {len(brd_requirements)} requirements"
            )
            wiki_commit = compiler.rebuild_index_and_overview(
                project_id=project_id,
                snapshot_id=snapshot_id,
                sources=sources,
                facts=facts,
                req_count=req_count,
                module_count=mod_count,
            )
            stats["wiki_commit"] = wiki_commit
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE snapshots SET wiki_git_commit = %s WHERE snapshot_id = %s",
                    (wiki_commit, snapshot_id),
                )
            conn.commit()
            return {"project_id": project_id, "snapshot_id": snapshot_id, **stats}

        except Exception as exc:
            if not run.published:
                run.interrupted(exc)
            repo_db.mark_snapshot_failed(conn, snapshot_id, str(exc))
            raise


@with_token_usage
def ingest_project(
    project_id: str,
    repo_source: str,
    brd_file: Path,
    branch: Optional[str] = None,
    version_label: str = "v1",
    compile_wiki_with_llm: Optional[bool] = None,
    skip_embeddings: bool = False,
    auto_framework_research: Optional[bool] = None,
    settings: Optional[AppSettings] = None,
    registry: Optional[ProviderRegistry] = None,
    resume: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    Workflow 1 Combined Runner (resumable, see ingest_repository):
      Step 1 [Sequential]: Agent 1 syncs Git mirror + validates BRD path.
      Step 2 [Parallel]: Agent 2 (BRD parsing + 5 gates) || Agent 3 (Code AST + Louvain graph).
      Step 3-5 [Sequential]: Compile wiki + embed + atomic snapshot publish.
    """
    settings = settings or get_settings()
    registry = registry or get_provider_registry()
    if not brd_file.exists():
        raise FileNotFoundError(f"BRD file not found: {brd_file}")

    init_database(settings.database_url)
    repo_db = KnowledgeRepository(settings.database_url)
    mirror_dir = settings.raw_dir / project_id / "git_mirror"
    raw_docs_dir = settings.raw_dir / project_id / "docs"
    wiki_dir = settings.wiki_dir / project_id

    # Step 1: Sequential raw store lock
    mirror = sync_git_repository(repo_source, mirror_dir, branch=branch)
    repo_source = mirror.remote_uri  # from here on only the URL WITHOUT credentials: it is stored, hashed, logged and printed
    if mirror.checkout_warnings:
        logger.warning("%d file(s) could not be written into the mirror's working tree (%s ...); they stay in the git objects", len(mirror.checkout_warnings), mirror.checkout_warnings[0])
    repo_source_id = f"src_repo_{hashlib.sha256(f'{project_id}:{repo_source}'.encode()).hexdigest()[:12]}"
    brd_source_id = f"src_brd_{hashlib.sha256(f'{project_id}:{brd_file.name}:{version_label}'.encode()).hexdigest()[:12]}"

    with repo_db.connect() as conn, usage_scope(project_id=project_id, database_url=settings.database_url):
        caps = detect_capabilities(conn)
        proj = repo_db.ensure_project(conn, project_id, name=project_id, wiki_path=str(wiki_dir), caps=caps)
        prev_snapshot_id = proj.get("active_snapshot_id")
        run = begin_ingest_run(
            repo_db, conn, project_id, "project",
            fingerprint("project", repo_source, mirror.commit_sha, mirror.tree_sha256, brd_source_id,
                        file_sha256(brd_file), version_label, skip_embeddings),
            trigger_type="project_ingest", resume=resume, settings=settings,
        )
        snapshot_id = run.snapshot_id

        try:
            if run.is_done("units"):
                meta = run.payload("analyze_and_parse")
                wiki_meta = run.payload("wiki_compile")
                all_units = repo_db.get_snapshot_units(conn, project_id, snapshot_id)
                kg_nodes, kg_edges = repo_db.get_snapshot_kg_state(conn, project_id, snapshot_id)
                parsed_file_count = int(meta.get("files") or 0)
                kg_node_count = int(meta.get("nodes") or len(kg_nodes))
                kg_edge_count = int(meta.get("edges") or len(kg_edges))
                community_count = int(meta.get("communities") or 0)
                brd_page_count = int(meta.get("pages") or 0)
                brd_pages_passed = int(meta.get("pages_passed_gates") or 0)
                req_extracted_count = int(meta.get("requirements") or 0)
                detected_frameworks = _reconstruct_frameworks(list(meta.get("frameworks") or []))
                outline_rel = str(wiki_meta.get("outline_wiki") or "")
                req_rel = str(wiki_meta.get("requirements_wiki") or "")
                compiler = WikiCompiler(wiki_dir)
            else:
                # Step 2: Parallel execution — Agent 2 (BRD Analyst) || Agent 3 (Code Analyst)
                with ThreadPoolExecutor(max_workers=2) as pool:
                    fut_code = pool.submit(
                        analyze_repository,
                        project_id,
                        snapshot_id,
                        repo_source_id,
                        mirror.repo_dir,
                        mirror.commit_sha,
                    )
                    fut_brd = pool.submit(
                        parse_brd_document,
                        project_id,
                        snapshot_id,
                        brd_source_id,
                        brd_file,
                        raw_docs_dir,
                        version_label,
                    )
                    analysis = fut_code.result()
                    parsed = fut_brd.result()
                parsed_file_count = analysis.parsed_file_count
                kg_nodes, kg_edges = analysis.nodes, analysis.edges
                kg_node_count, kg_edge_count = len(analysis.nodes), len(analysis.edges)
                community_count = len(analysis.communities)
                brd_page_count = parsed.page_count
                brd_pages_passed = parsed.pages_passed_gates
                req_extracted_count = len(parsed.requirements)
                detected_frameworks = analysis.frameworks
                run.mark(
                    "analyze_and_parse",
                    {
                        "files": parsed_file_count,
                        "nodes": kg_node_count,
                        "edges": kg_edge_count,
                        "communities": community_count,
                        "pages": brd_page_count,
                        "pages_passed_gates": brd_pages_passed,
                        "requirements": req_extracted_count,
                        "frameworks": [f.to_dict() for f in analysis.frameworks],
                    },
                )

                manifest_facts = extract_repo_manifests(mirror.repo_dir, mirror.commit_sha)
                for mf in manifest_facts:
                    mf["project_id"] = project_id
                    mf["snapshot_id"] = snapshot_id

                repo_src_record = {
                    "source_id": repo_source_id,
                    "project_id": project_id,
                    "source_type": "github_repo",
                    "display_name": Path(repo_source.rstrip("/")).name or project_id,
                    "uri": repo_source,
                    "version_label": mirror.commit_sha,
                    "content_sha256": mirror.tree_sha256,
                    "parser_name": analysis.parser_version.split(":")[0],
                    "parser_version": analysis.parser_version,
                    "page_count": analysis.parsed_file_count,
                    "pages_passed_gates": analysis.parsed_file_count,
                    "quarantined_pages": [],
                    "metadata": {
                        "branch": mirror.branch,
                        "mirror_dir": str(mirror.repo_dir),
                        "quarantined_file_count": len(analysis.quarantined_files),
                    },
                }
                brd_src_record = {
                    "source_id": brd_source_id,
                    "project_id": project_id,
                    "source_type": "brd",
                    "display_name": brd_file.name,
                    "uri": str(parsed.stored_raw_path),
                    "version_label": version_label,
                    "content_sha256": parsed.source_sha256,
                    "parser_name": parsed.parser_name,
                    "parser_version": parsed.parser_version,
                    "page_count": parsed.page_count,
                    "pages_passed_gates": parsed.pages_passed_gates,
                    "quarantined_pages": parsed.quarantined_pages,
                    "metadata": {"original_name": brd_file.name, **getattr(parsed, "source_metadata", {})},
                }

                combined_facts = manifest_facts + analysis.facts
                if not run.is_done("db_write"):
                    repo_db.upsert_source(conn, repo_src_record)
                    repo_db.upsert_source(conn, brd_src_record)
                    repo_db.insert_kg(conn, analysis.nodes, analysis.edges)
                    repo_db.insert_facts(conn, combined_facts)
                    repo_db.insert_outline_nodes(conn, parsed.outline_nodes)
                    repo_db.insert_requirements(conn, parsed.requirements)
                    run.mark("db_write", {"facts": len(combined_facts), "requirements": req_extracted_count})

                # Step 3 & 4: Sequential Wiki Compilation + ETF Verification Gate
                use_llm = (
                    settings.enable_wiki_llm_compile
                    if compile_wiki_with_llm is None
                    else compile_wiki_with_llm
                )
                llm_client = None
                if use_llm:
                    try:
                        llm_client = registry.get_llm_client()
                    except Exception:
                        llm_client = None

                compiler = WikiCompiler(wiki_dir, llm_client=llm_client)
                compiler.write_source_card(repo_src_record)
                compiler.write_source_card(brd_src_record)
                module_chunks = compiler.compile_code_modules(
                    project_id=project_id,
                    snapshot_id=snapshot_id,
                    commit_sha=mirror.commit_sha,
                    nodes=analysis.nodes,
                    edges=analysis.edges,
                    communities=analysis.communities,
                    use_llm=bool(llm_client),
                )
                arch_wf_chunks = compiler.compile_architecture_and_workflows(
                    project_id=project_id,
                    snapshot_id=snapshot_id,
                    commit_sha=mirror.commit_sha,
                    nodes=analysis.nodes,
                    edges=analysis.edges,
                    facts=combined_facts,
                )
                outline_rel, req_rel = compiler.compile_brd_wiki(
                    source_id=brd_source_id,
                    brd_name=brd_file.name,
                    version_label=version_label,
                    outline_nodes=parsed.outline_nodes,
                    requirements=parsed.requirements,
                )
                run.mark("wiki_compile", {"outline_wiki": outline_rel, "requirements_wiki": req_rel})

                all_units = analysis.units + parsed.units + module_chunks + arch_wf_chunks
                repo_db.insert_units(conn, all_units)
                run.mark("units", {"units": len(all_units)})

            model_id = None
            new_embs = 0
            cache_hits = 0
            embed_skips: Dict[str, Any] = {}
            if run.is_done("embed"):
                embed_meta = run.payload("embed")
                model_id = embed_meta.get("model_id")
                new_embs = int(embed_meta.get("new") or 0)
                cache_hits = int(embed_meta.get("cache_hits") or 0)
                embed_skips = dict(embed_meta.get("skipped") or {})
            else:
                if not skip_embeddings and all_units:
                    model_id, new_embs, cache_hits = _embed_units_with_cache(
                        repo_db, conn, project_id, all_units, registry, allow_offline_fallback=True,
                        run=run, batch_size=getattr(settings, "ingest_embed_batch_size", 128),
                        skip_report=embed_skips,
                    )
                run.mark("embed", {"model_id": model_id, "new": new_embs, "cache_hits": cache_hits, "skipped": embed_skips})

            sources, facts, req_count, mod_count = _fetch_project_overview_inputs(conn, project_id, snapshot_id)
            graph_html_path = render_graph_html(
                project_id=project_id,
                snapshot_id=snapshot_id,
                commit_sha=mirror.commit_sha,
                nodes=kg_nodes,
                edges=kg_edges,
                output_path=wiki_dir / "graph.html",
            )
            compiler.append_log(
                f"Parallel ingest `{repo_source}` @ `{mirror.commit_sha[:10]}` + BRD `{brd_file.name}` ({version_label})"
            )
            wiki_commit = compiler.rebuild_index_and_overview(
                project_id=project_id,
                snapshot_id=snapshot_id,
                sources=sources,
                facts=facts,
                req_count=req_count,
                module_count=mod_count,
            )

            stats = {
                "commit_sha": mirror.commit_sha,
                "parsed_files": parsed_file_count,
                "kg_nodes": kg_node_count,
                "kg_edges": kg_edge_count,
                "communities": community_count,
                "brd_file": brd_file.name,
                "brd_pages": brd_page_count,
                "brd_pages_passed_gates": brd_pages_passed,
                "requirements_extracted": req_extracted_count,
                "outline_wiki": outline_rel,
                "requirements_wiki": req_rel,
                "graph_html": str(graph_html_path),
                "units_stored": len(all_units),
                "embed_model": model_id,
                "new_embeddings": new_embs,
                "cached_embeddings": cache_hits,
                "embedding_skipped": embed_skips,
                "mirror_warnings": mirror.checkout_warnings[:20],
                "indexed_text_truncated": count_capped_units(all_units),
                "wiki_commit": wiki_commit,
                "run": run.report(),
            }
            repo_db.publish_snapshot(conn, project_id, snapshot_id, model_id, wiki_commit, stats, prev_snapshot_id=prev_snapshot_id)
            run.complete()
            stats["lifecycle"] = record_publish(conn, project_id, "project", stats)
            try:
                from src.ingestion.glossary import check_glossary, propose_glossary_entries

                stats["glossary_check"] = check_glossary(
                    project_id, conn=conn, snapshot_id=snapshot_id, settings=settings
                )
                if getattr(settings, "auto_glossary_propose", True):
                    stats["glossary_proposals"] = propose_glossary_entries(
                        project_id, conn=conn, snapshot_id=snapshot_id, settings=settings
                    )
                conn.commit()
            except Exception as exc:
                stats["glossary_check"] = {"error": f"{type(exc).__name__}: {exc}"}
            try:
                from src.ingestion.saved_concepts import sync_concepts

                stats["saved_concepts"] = sync_concepts(project_id, snapshot_id, settings)
            except Exception as exc:
                stats["saved_concepts"] = {"error": f"{type(exc).__name__}: {exc}"}
            try:
                from src.ingestion.memory_hygiene import sweep_memory

                stats["memory_sweep"] = sweep_memory(project_id, settings)
            except Exception as exc:
                stats["memory_sweep"] = {"error": f"{type(exc).__name__}: {exc}"}
            fw_research = _auto_framework_research(
                detected_frameworks,
                mirror.repo_dir,
                settings,
                enabled=auto_framework_research,
                skip_embeddings=skip_embeddings,
            )
            if fw_research:
                stats["framework_research"] = fw_research
            stats["conformance"] = _auto_conformance(project_id, settings)
            stats.update(_auto_path_state_and_lint(project_id, settings))
            return {"project_id": project_id, "snapshot_id": snapshot_id, **stats}
        except Exception as exc:
            if not run.published:
                run.interrupted(exc)
            repo_db.mark_snapshot_failed(conn, snapshot_id, str(exc))
            raise
