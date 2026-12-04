from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.config import AppSettings, get_settings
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


# Units are embedded and flushed to Postgres in slices of this size so vectors are
# released incrementally instead of accumulating in memory for the whole repository.
EMBED_FLUSH_SIZE = 5000

# Generated/minified/fixture assets carry no QA signal and are the dominant source of
# provider content-safety rejections, each of which costs a full bisection retry chain.
_SKIP_EMBED_PATH_RE = re.compile(
    r"(\.min\.(?:js|css)$|/i18n/[^/]+\.csv$|/dev/tests/_files/)",
    re.IGNORECASE,
)
_BASE64_BLOB_RE = re.compile(r"[A-Za-z0-9+/=]{512,}")

# Hand-written source wraps its lines; anything wider is a generated data dump
# (AWS SDK api-2.json.php reaches 1.19M chars on one line, emojiimages.js 410K).
# Chunking those yields meaningless fragments that providers reject outright.
_MAX_SOURCE_LINE = 5000


def _is_embeddable(unit: Dict[str, Any]) -> bool:
    """False for generated assets and encoded blobs that should never reach the embedding API."""
    path = (unit.get("symbol_or_path") or "").replace("\\", "/")
    if _SKIP_EMBED_PATH_RE.search("/" + path.lstrip("/")):
        return False
    text = unit.get("indexed_text") or ""
    if any(len(line) > _MAX_SOURCE_LINE for line in text.split("\n")):
        return False
    return not _BASE64_BLOB_RE.search(text)


def _embed_units_with_cache(
    repo: KnowledgeRepository,
    conn: Any,
    project_id: str,
    units: List[Dict[str, Any]],
    registry: ProviderRegistry,
    allow_offline_fallback: bool = True,
) -> Tuple[str, int, int]:
    """
    Embed units using the active dynamic embedding provider with SHA-256 content-hash caching.

    Work is streamed in EMBED_FLUSH_SIZE slices: each slice is looked up in the cache,
    embedded, written to Postgres, then dropped. Because the cache is keyed on
    content_sha256 and read back from unit_embeddings, duplicate chunks flushed by an
    earlier slice are still reused by later slices.

    Returns (model_id, newly_embedded_count, cache_hit_count).
    """
    embedder = registry.get_embedder(allow_offline_fallback=allow_offline_fallback)
    caps = detect_capabilities(conn)

    new_count = 0
    cache_hits = 0
    model_registered = False

    for start in range(0, len(units), EMBED_FLUSH_SIZE):
        slice_units = units[start : start + EMBED_FLUSH_SIZE]
        cached = repo.get_cached_embeddings(
            conn,
            project_id,
            embedder.model_id,
            [u["content_sha256"] for u in slice_units],
        )

        # Deduplicate identical hashes inside this slice and drop non-embeddable assets.
        unique_map: Dict[str, str] = {}
        for u in slice_units:
            if u["content_sha256"] in cached or not _is_embeddable(u):
                continue
            unique_map.setdefault(u["content_sha256"], u["indexed_text"])

        new_vectors_by_hash: Dict[str, List[float]] = {}
        if unique_map:
            hash_list = list(unique_map.keys())
            vecs = embedder.embed_texts(
                [unique_map[h] for h in hash_list], input_type="passage"
            )
            for h, v in zip(hash_list, vecs):
                if v:
                    new_vectors_by_hash[h] = v
            new_count += len(new_vectors_by_hash)

        rows = []
        for u in slice_units:
            chash = u["content_sha256"]
            if chash in cached:
                vec = cached[chash]
                cache_hits += 1
            elif chash in new_vectors_by_hash:
                vec = new_vectors_by_hash[chash]
            else:
                continue
            rows.append((project_id, u["unit_id"], embedder.model_id, chash, vec))

        if not rows:
            continue

        # Registered lazily: embed_texts settles the true vector width on its first call,
        # and model_id embeds that width, so this must run after it and before the FK insert.
        if not model_registered:
            repo.register_embedding_model(
                conn,
                model_id=embedder.model_id,
                provider=embedder.provider_name,
                model_name=embedder.model_name,
                dimensions=embedder.dimensions,
            )
            model_registered = True

        repo.upsert_embeddings(conn, rows, caps=caps)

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
) -> Dict[str, Any]:
    """
    End-to-end GitHub repository ingestion pipeline with atomic snapshot cut-over.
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
    source_id = f"src_repo_{hashlib.sha256(f'{project_id}:{repo_source}'.encode()).hexdigest()[:12]}"

    with repo_db.connect() as conn:
        caps = detect_capabilities(conn)
        proj = repo_db.ensure_project(conn, project_id, name=project_id, wiki_path=str(wiki_dir), caps=caps)
        prev_snapshot_id = proj.get("active_snapshot_id")
        prev_nodes, prev_edges = (
            repo_db.get_snapshot_kg_state(conn, project_id, prev_snapshot_id)
            if incremental and prev_snapshot_id
            else ([], [])
        )
        snapshot_id = repo_db.create_staging_snapshot(
            conn, project_id, trigger_type="github_sync" if incremental else "github_ingest"
        )

        try:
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
            repo_db.upsert_source(conn, source_record)
            repo_db.insert_kg(conn, analysis.nodes, analysis.edges)
            combined_facts = manifest_facts + analysis.facts
            repo_db.insert_facts(conn, combined_facts)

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

            all_units = analysis.units + wiki_chunks
            repo_db.insert_units(conn, all_units)

            model_id = None
            new_embs = 0
            cache_hits = 0
            if not skip_embeddings and all_units:
                model_id, new_embs, cache_hits = _embed_units_with_cache(
                    repo_db, conn, project_id, all_units, registry, allow_offline_fallback=True
                )

            # Publish atomically (carries forward untouched BRD/other sources inside the SAME commit!)
            stats = {
                "commit_sha": mirror.commit_sha,
                "incremental": incremental,
                "parsed_files": analysis.parsed_file_count,
                "quarantined_files": len(analysis.quarantined_files),
                "kg_nodes": len(analysis.nodes),
                "kg_edges": len(analysis.edges),
                "communities": len(analysis.communities),
                "units_stored": len(all_units),
                "embed_model": model_id,
                "new_embeddings": new_embs,
                "cached_embeddings": cache_hits,
                "frameworks": [f.to_dict() for f in analysis.frameworks],
                "wiring_findings": len(analysis.wiring_notes),
                "analysis_warnings": analysis.warnings[:20],
            }
            if impact is not None:
                stats["impact"] = impact.to_dict()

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
            fw_research = _auto_framework_research(
                analysis.frameworks,
                mirror.repo_dir,
                settings,
                enabled=auto_framework_research,
                skip_embeddings=skip_embeddings,
            )
            if fw_research:
                stats["framework_research"] = fw_research
            stats["conformance"] = _auto_conformance(project_id, settings)

            sources, facts, req_count, mod_count = _fetch_project_overview_inputs(conn, project_id, snapshot_id)
            graph_html_path = render_graph_html(
                project_id=project_id,
                snapshot_id=snapshot_id,
                commit_sha=mirror.commit_sha,
                nodes=analysis.nodes,
                edges=analysis.edges,
                output_path=wiki_dir / "graph.html",
            )
            stats["graph_html"] = str(graph_html_path)
            mode_label = "Synced (incremental)" if incremental else "Ingested"
            compiler.append_log(
                f"{mode_label} repo `{repo_source}` @ `{mirror.commit_sha[:10]}` "
                f"({analysis.parsed_file_count} files, {len(analysis.nodes)} nodes, {len(analysis.communities)} modules)"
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
        with repo_db.connect() as conn:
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


def ingest_brd(
    project_id: str,
    brd_file: Path,
    version_label: str = "v1",
    skip_embeddings: bool = False,
    settings: Optional[AppSettings] = None,
    registry: Optional[ProviderRegistry] = None,
) -> Dict[str, Any]:
    """End-to-end Phase 1 BRD (PDF/DOCX/MD) ingestion pipeline with per-page gates & PageIndex outline."""
    settings = settings or get_settings()
    registry = registry or get_provider_registry()
    init_database(settings.database_url)

    if not brd_file.exists():
        raise FileNotFoundError(f"BRD file not found: {brd_file}")

    repo_db = KnowledgeRepository(settings.database_url)
    raw_docs_dir = settings.raw_dir / project_id / "docs"
    wiki_dir = settings.wiki_dir / project_id
    source_id = f"src_brd_{hashlib.sha256(f'{project_id}:{brd_file.name}:{version_label}'.encode()).hexdigest()[:12]}"

    with repo_db.connect() as conn:
        caps = detect_capabilities(conn)
        proj = repo_db.ensure_project(conn, project_id, name=project_id, wiki_path=str(wiki_dir), caps=caps)
        prev_snapshot_id = proj.get("active_snapshot_id")
        snapshot_id = repo_db.create_staging_snapshot(conn, project_id, trigger_type="brd_ingest")

        try:
            parsed = parse_brd_document(
                project_id=project_id,
                snapshot_id=snapshot_id,
                source_id=source_id,
                input_file=brd_file,
                raw_docs_dir=raw_docs_dir,
                version_label=version_label,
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
                "metadata": {"original_name": brd_file.name},
            }
            repo_db.upsert_source(conn, source_record)
            repo_db.insert_outline_nodes(conn, parsed.outline_nodes)
            repo_db.insert_units(conn, parsed.units)
            repo_db.insert_requirements(conn, parsed.requirements)

            model_id = None
            new_embs = 0
            cache_hits = 0
            if not skip_embeddings and parsed.units:
                model_id, new_embs, cache_hits = _embed_units_with_cache(
                    repo_db, conn, project_id, parsed.units, registry, allow_offline_fallback=True
                )

            compiler = WikiCompiler(wiki_dir)
            compiler.write_source_card(source_record)
            outline_rel, req_rel = compiler.compile_brd_wiki(
                source_id=source_id,
                brd_name=brd_file.name,
                version_label=version_label,
                outline_nodes=parsed.outline_nodes,
                requirements=parsed.requirements,
            )

            stats = {
                "file": brd_file.name,
                "version": version_label,
                "parser": parsed.parser_version,
                "page_count": parsed.page_count,
                "pages_passed_gates": parsed.pages_passed_gates,
                "quarantined_pages": parsed.quarantined_pages,
                "outline_sections": len(parsed.outline_nodes),
                "units_stored": len(parsed.units),
                "requirements_extracted": len(parsed.requirements),
                "outline_wiki": outline_rel,
                "requirements_wiki": req_rel,
                "embed_model": model_id,
                "new_embeddings": new_embs,
                "cached_embeddings": cache_hits,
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

            sources, facts, req_count, mod_count = _fetch_project_overview_inputs(conn, project_id, snapshot_id)
            compiler.append_log(
                f"Ingested BRD `{brd_file.name}` ({version_label}): "
                f"{parsed.page_count} pages ({parsed.pages_passed_gates} passed gates), "
                f"{len(parsed.outline_nodes)} outline sections, {len(parsed.requirements)} requirements"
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
            repo_db.mark_snapshot_failed(conn, snapshot_id, str(exc))
            raise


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
) -> Dict[str, Any]:
    """
    Workflow 1 Combined Runner:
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
    repo_source_id = f"src_repo_{hashlib.sha256(f'{project_id}:{repo_source}'.encode()).hexdigest()[:12]}"
    brd_source_id = f"src_brd_{hashlib.sha256(f'{project_id}:{brd_file.name}:{version_label}'.encode()).hexdigest()[:12]}"

    with repo_db.connect() as conn:
        caps = detect_capabilities(conn)
        repo_db.ensure_project(conn, project_id, name=project_id, wiki_path=str(wiki_dir), caps=caps)
        snapshot_id = repo_db.create_staging_snapshot(conn, project_id, trigger_type="project_ingest")

        try:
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
                "metadata": {"original_name": brd_file.name},
            }

            repo_db.upsert_source(conn, repo_src_record)
            repo_db.upsert_source(conn, brd_src_record)
            repo_db.insert_kg(conn, analysis.nodes, analysis.edges)
            combined_facts = manifest_facts + analysis.facts
            repo_db.insert_facts(conn, combined_facts)
            repo_db.insert_outline_nodes(conn, parsed.outline_nodes)
            repo_db.insert_requirements(conn, parsed.requirements)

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

            all_units = analysis.units + parsed.units + module_chunks + arch_wf_chunks
            repo_db.insert_units(conn, all_units)

            model_id = None
            new_embs = 0
            cache_hits = 0
            if not skip_embeddings and all_units:
                model_id, new_embs, cache_hits = _embed_units_with_cache(
                    repo_db, conn, project_id, all_units, registry, allow_offline_fallback=True
                )

            sources, facts, req_count, mod_count = _fetch_project_overview_inputs(conn, project_id, snapshot_id)
            graph_html_path = render_graph_html(
                project_id=project_id,
                snapshot_id=snapshot_id,
                commit_sha=mirror.commit_sha,
                nodes=analysis.nodes,
                edges=analysis.edges,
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
                "parsed_files": analysis.parsed_file_count,
                "kg_nodes": len(analysis.nodes),
                "kg_edges": len(analysis.edges),
                "communities": len(analysis.communities),
                "brd_file": brd_file.name,
                "brd_pages": parsed.page_count,
                "brd_pages_passed_gates": parsed.pages_passed_gates,
                "requirements_extracted": len(parsed.requirements),
                "outline_wiki": outline_rel,
                "requirements_wiki": req_rel,
                "graph_html": str(graph_html_path),
                "units_stored": len(all_units),
                "embed_model": model_id,
                "new_embeddings": new_embs,
                "cached_embeddings": cache_hits,
                "wiki_commit": wiki_commit,
            }
            repo_db.publish_snapshot(conn, project_id, snapshot_id, model_id, wiki_commit, stats)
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
            fw_research = _auto_framework_research(
                analysis.frameworks,
                mirror.repo_dir,
                settings,
                enabled=auto_framework_research,
                skip_embeddings=skip_embeddings,
            )
            if fw_research:
                stats["framework_research"] = fw_research
            stats["conformance"] = _auto_conformance(project_id, settings)
            return {"project_id": project_id, "snapshot_id": snapshot_id, **stats}
        except Exception as exc:
            repo_db.mark_snapshot_failed(conn, snapshot_id, str(exc))
            raise
