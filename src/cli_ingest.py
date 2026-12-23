from __future__ import annotations

"""Ingestion, snapshots and index maintenance commands. Registered on the shared Typer `app` (see src/cli_common.py); `src.cli` imports this module."""

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

from rich.json import JSON
from rich.panel import Panel
from rich.table import Table
import typer

from src.cli_common import app, console
from src.config import get_settings
from src.db.schema import init_database
from src.ingestion.pipeline import ingest_brd, ingest_project, ingest_repository, sync_repository
from src.providers.registry import get_provider_registry
from src.providers.usage_tracker import format_token_usage
from src.retrieval.tools import list_projects as tool_list_projects
from src.retrieval.tools import query_facts as tool_query_facts


def _report_token_usage(stats: Dict[str, Any]) -> None:
    """Print the run's token totals and, when the UI started this job, leave them in its result file (QA_INGEST_RESULT_FILE)."""
    usage = stats.get("token_usage")
    console.print(Panel(format_token_usage(usage), title="Token usage", border_style="green"))
    out = os.environ.get("QA_INGEST_RESULT_FILE")
    if out:
        try:
            Path(out).write_text(json.dumps({"project_id": stats.get("project_id"), "snapshot_id": stats.get("snapshot_id"),
                                             "token_usage": usage}, indent=1), encoding="utf-8")
        except OSError:
            pass


@app.command("init-db")
def cmd_init_db() -> None:
    """Initialize PostgreSQL tables and auto-detect extensions (pgvector, pg_textsearch, pg_trgm)."""
    settings = get_settings()
    caps = init_database(settings.database_url)
    table = Table(title="PostgreSQL Knowledge Engine Initialized")
    table.add_column("Extension / Capability")
    table.add_column("Status")
    table.add_row("pgcrypto", "Enabled" if caps.has_pgcrypto else "Fallback")
    table.add_row("pg_trgm (symbol search)", "Enabled" if caps.has_pg_trgm else "ILIKE Fallback")
    table.add_row("pg_textsearch (BM25)", "Enabled" if caps.has_pg_textsearch else "OR-FTS Fallback")
    table.add_row("pgvector (halfvec)", "Enabled" if caps.has_pgvector else "NumPy Cosine Fallback")
    console.print(table)


@app.command("providers")
def cmd_providers() -> None:
    """Show configured dynamic providers (NVIDIA NIM, Gemini, OpenAI, Ollama) and active selections."""
    registry = get_provider_registry(refresh=True)
    summary = registry.summary()
    console.print(Panel(JSON.from_data(summary), title="Dynamic Provider Configuration"))


@app.command("ingest-repo")
def cmd_ingest_repo(
    project: str = typer.Option(..., "--project", "-p", help="Project slug (e.g. ecommerce-app)"),
    repo: str = typer.Option(..., "--repo", "-r", help="GitHub URL or local repository path"),
    branch: Optional[str] = typer.Option(None, "--branch", "-b", help="Git branch to track"),
    compile_wiki: bool = typer.Option(
        False,
        "--compile-wiki/--no-compile-wiki",
        help="Use active LLM to enrich module wiki summaries (with ETF entity verification)",
    ),
    skip_embeddings: bool = typer.Option(
        False,
        "--skip-embeddings",
        help="Skip dense embedding generation (lexical/graph only)",
    ),
    auto_framework_research: Optional[bool] = typer.Option(
        None,
        "--auto-framework-research/--no-auto-framework-research",
        help="Auto-run parallel Google ADK framework research when a detected framework pack is missing (defaults to AUTO_FRAMEWORK_RESEARCH in .env)",
    ),
) -> None:
    """Clone/update a GitHub repo, build AST code graph, compile wiki, embed chunks, and publish snapshot."""
    from src.ingestion.git_ingestor import redact_url

    console.print(f"[bold cyan]Ingesting repository[/bold cyan] `{redact_url(repo)}` into project `{project}`...")
    stats = ingest_repository(
        project_id=project,
        repo_source=repo,
        branch=branch,
        compile_wiki_with_llm=compile_wiki,
        skip_embeddings=skip_embeddings,
        auto_framework_research=auto_framework_research,
    )
    console.print(Panel(JSON.from_data(stats), title=f"Repo Ingested: {project}"))
    _report_token_usage(stats)


@app.command("ingest-brd")
def cmd_ingest_brd(
    project: str = typer.Option(..., "--project", "-p", help="Project slug (same slug as repo to link both)"),
    file: Path = typer.Option(..., "--file", "-f", help="Path to BRD PDF, DOCX, or Markdown file"),
    version: str = typer.Option("v1", "--version", "-v", help="BRD version label (e.g. v1, v2)"),
    skip_embeddings: bool = typer.Option(False, "--skip-embeddings", help="Skip dense embeddings"),
) -> None:
    """Parse a BRD with per-page validation gates, build PageIndex outline, extract REQ-*, and publish snapshot."""
    console.print(f"[bold cyan]Ingesting BRD[/bold cyan] `{file}` ({version}) into project `{project}`...")
    stats = ingest_brd(
        project_id=project,
        brd_file=file,
        version_label=version,
        skip_embeddings=skip_embeddings,
    )
    console.print(Panel(JSON.from_data(stats), title=f"BRD Ingested: {project}"))
    _report_token_usage(stats)


@app.command("status")
def cmd_status(
    project: Optional[str] = typer.Option(None, "--project", "-p", help="Project slug (omit to list all projects)"),
) -> None:
    """Inspect ingested projects, snapshot counts, sources, and parsed coverage."""
    if not project:
        data = tool_list_projects()
        console.print(Panel(JSON.from_data(data), title="Ingested Projects"))
        return
    summary = tool_query_facts(project_id=project, query_type="summary")
    sources = tool_query_facts(project_id=project, query_type="sources")
    console.print(Panel(JSON.from_data({"summary": summary, "sources": sources}), title=f"Project Status: {project}"))


@app.command("sync-repo")
def cmd_sync_repo(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    repo: Optional[str] = typer.Option(None, "--repo", "-r", help="Optional repo URL/path override"),
    branch: Optional[str] = typer.Option(None, "--branch", "-b", help="Git branch to sync"),
    compile_wiki: bool = typer.Option(
        False,
        "--compile-wiki/--no-compile-wiki",
        help="Use active LLM to enrich impacted module wiki summaries",
    ),
    skip_embeddings: bool = typer.Option(False, "--skip-embeddings", help="Skip dense embeddings"),
) -> None:
    """Agent 6 (Sync & Impact): diff body/caller hashes and rebuild only impacted modules."""
    console.print(f"[bold cyan]Incremental Sync (Agent 6)[/bold cyan] for project `{project}`...")
    stats = sync_repository(
        project_id=project,
        repo_source=repo,
        branch=branch,
        compile_wiki_with_llm=compile_wiki,
        skip_embeddings=skip_embeddings,
    )
    console.print(Panel(JSON.from_data(stats), title=f"Incremental Sync Complete: {project}"))
    _report_token_usage(stats)


@app.command("rekey-embeddings")
def cmd_rekey_embeddings(
    project: Optional[list[str]] = typer.Option(None, "--project", "-p", help="Project slug (repeatable); default: every project"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Only count what would move"),
    force: bool = typer.Option(False, "--force", help="Run even when a sync of the project looks like it is still running"),
) -> None:
    """One-off after the embed-text change: move stored code vectors to their new cache keys (no embedding API calls)."""
    from src.ingestion.rekey_embeddings import rekey_embeddings

    results = rekey_embeddings(project_ids=project or None, dry_run=dry_run, force=force)
    console.print(Panel(JSON.from_data(results), title="Re-key embeddings" + (" (dry run)" if dry_run else "")))


@app.command("ingest-project")
def cmd_ingest_project(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    repo: str = typer.Option(..., "--repo", "-r", help="GitHub URL or local repository path"),
    brd: Path = typer.Option(..., "--brd", "-f", help="Path to BRD PDF, DOCX, or Markdown file"),
    branch: Optional[str] = typer.Option(None, "--branch", "-b", help="Git branch to track"),
    version: str = typer.Option("v1", "--version", "-v", help="BRD version label"),
    compile_wiki: bool = typer.Option(False, "--compile-wiki/--no-compile-wiki", help="LLM wiki enrichment"),
    skip_embeddings: bool = typer.Option(False, "--skip-embeddings", help="Skip dense embeddings"),
    auto_framework_research: Optional[bool] = typer.Option(
        None,
        "--auto-framework-research/--no-auto-framework-research",
        help="Auto-run parallel Google ADK framework research when a detected framework pack is missing (defaults to AUTO_FRAMEWORK_RESEARCH in .env)",
    ),
) -> None:
    """Workflow 1: Parse GitHub repo & BRD in parallel (Agent 2 || Agent 3) and publish one atomic snapshot."""
    console.print(f"[bold cyan]Parallel Workflow 1 Ingest[/bold cyan] for `{project}`...")
    stats = ingest_project(
        project_id=project,
        repo_source=repo,
        brd_file=brd,
        branch=branch,
        version_label=version,
        compile_wiki_with_llm=compile_wiki,
        skip_embeddings=skip_embeddings,
        auto_framework_research=auto_framework_research,
    )
    console.print(Panel(JSON.from_data(stats), title=f"Project Ingested: {project}"))
    _report_token_usage(stats)


@app.command("ingest-book")
def cmd_ingest_book(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    file: Path = typer.Option(..., "--file", "-f", help="Book PDF / DOCX / Markdown"),
    title: Optional[str] = typer.Option(None, "--title", help="Book title (default: file name)"),
    version: str = typer.Option("v1", "--version", help="Edition label"),
    skip_embeddings: bool = typer.Option(False, "--skip-embeddings"),
) -> None:
    """Reference book mode: page gates, PageIndex outline, concepts/ (definitions, theorems, worked examples). Teach with `ask --mode teach`."""
    from src.ingestion.book_ingestor import ingest_book

    out = ingest_book(project, file, title=title, version_label=version, skip_embeddings=skip_embeddings)
    console.print(Panel(JSON.from_data(out), title="Book ingested"))


@app.command("push-wiki")
def cmd_push_wiki(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    remote: str = typer.Option(..., "--remote", help="Team KB repository URL or path (a separate repo, never the application's)"),
    branch: str = typer.Option("main", "--branch"),
) -> None:
    """Push knowledge/<project> to a dedicated team KB repository. Runs only when you call it."""
    from src.ingestion.wiki_sync import push_wiki

    out = push_wiki(project, remote, branch)
    console.print(Panel(JSON.from_data(out), title="Wiki push"))
    if not out["pushed"]:
        raise typer.Exit(1)


@app.command("link-repos")
def cmd_link_repos(
    frontend: str = typer.Option(..., "--frontend", help="Frontend project slug (React/Next/Angular/Hydrogen)"),
    backend: str = typer.Option(..., "--backend", help="Backend project slug (Node/Laravel/Django/FastAPI/Magento)"),
    workspace: str = typer.Option("default", "--workspace", help="Logical workspace name"),
) -> None:
    """Link frontend `calls_api` edges to backend `endpoint` facts via `cross_repo_edges` (`api_contract_link`)."""
    from src.ingestion.cross_repo import link_cross_repo_contracts

    out = link_cross_repo_contracts(frontend, backend, workspace_id=workspace)
    console.print(Panel(JSON.from_data(out), title="Cross-repo API contract links"))


@app.command("ann-status")
def cmd_ann_status() -> None:
    """pgvector version, embedding models and whether each has an HNSW index."""
    from src.db.ann import ann_status

    console.print(Panel(JSON.from_data(ann_status(get_settings().database_url)), title="ANN index status"))


@app.command("create-ann-index")
def cmd_create_ann_index(
    model: str = typer.Option(..., "--model", help="embedding model id (see ann-status)"),
    force: bool = typer.Option(False, "--force", help="Build even on pgvector older than 0.8.4 (throwaway databases only)"),
    drop: bool = typer.Option(False, "--drop", help="Drop the model's HNSW index instead"),
) -> None:
    """Build (or drop) the HNSW index for one embedding model. Search uses it automatically and falls back to the exact scan."""
    from src.db.ann import create_ann_index, drop_ann_index

    url = get_settings().database_url
    try:
        out = drop_ann_index(model, url) if drop else create_ann_index(model, url, force=force)
    except (RuntimeError, ValueError) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    console.print(Panel(JSON.from_data(out), title="ANN index"))


@app.command("snapshots")
def cmd_snapshots(project: str = typer.Option(..., "--project", "-p", help="Project slug")) -> None:
    """Snapshots of a project and which of them have an archive (for --as-of queries and rollback)."""
    from src.db.repository import KnowledgeRepository
    from src.db.snapshot_archive import list_archives

    with KnowledgeRepository(get_settings().database_url).connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT snapshot_id, status, trigger_type, created_at, published_at FROM snapshots WHERE project_id = %s ORDER BY snapshot_id DESC LIMIT 50", (project,))
            rows = list(cur.fetchall())
            cur.execute("SELECT active_snapshot_id FROM projects WHERE project_id = %s", (project,))
            active = (cur.fetchone() or {}).get("active_snapshot_id")
    archived = {a["snapshot_id"]: a for a in list_archives(project)}
    for r in rows:
        r["active"] = r["snapshot_id"] == active
        r["archive"] = archived.get(r["snapshot_id"])
    console.print(Panel(JSON.from_data({"active_snapshot": active, "snapshots": rows}), title="Snapshots"))


@app.command("snapshot-show")
def cmd_snapshot_show(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    snapshot: int = typer.Option(..., "--snapshot", "-s", help="Archived snapshot id"),
    query: str = typer.Option("summary", "--query", "-q", help="summary | endpoints | tech_stack | frameworks | conformance | requirements | files | modules"),
    filter_value: str = typer.Option("", "--filter"),
) -> None:
    """Ask a structured question about an older, archived snapshot ("as of")."""
    from src.db.snapshot_archive import query_as_of

    try:
        out = query_as_of(project, snapshot, query, filter_value)
    except FileNotFoundError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    console.print(Panel(JSON.from_data(out), title=f"As of snapshot {snapshot}"))


@app.command("snapshot-rollback")
def cmd_snapshot_rollback(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    snapshot: int = typer.Option(..., "--snapshot", "-s", help="Archived snapshot id to make active again"),
    wiki: bool = typer.Option(False, "--wiki", help="Also reset the wiki files to the commit that snapshot recorded"),
) -> None:
    """Roll the project back to an archived snapshot (a new snapshot is published; the replaced state is archived first)."""
    from src.db.repository import KnowledgeRepository
    from src.db.snapshot_archive import rollback

    settings = get_settings()
    try:
        with KnowledgeRepository(settings.database_url).connect() as conn:
            out = rollback(conn, project, snapshot, reset_wiki=wiki, wiki_dir=settings.wiki_dir / project)
    except (FileNotFoundError, KeyError) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    console.print(Panel(JSON.from_data(out), title="Rolled back"))


@app.command("export-graph")
def cmd_export_graph(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    output: Optional[Path] = typer.Option(
        None, "--output", "-o", help="Output HTML file path (default: data/wiki/<project>/graph.html)"
    ),
) -> None:
    """Export an interactive HTML5 Canvas Knowledge Graph (graph.html) for the active snapshot."""
    from src.ingestion.graph_visualizer import export_project_graph_html

    out = export_project_graph_html(project_id=project, output_path=output)
    console.print(Panel(JSON.from_data(out), title=f"Interactive Graph Exported: {project}"))


@app.command("ingest-runs")
def cmd_ingest_runs(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    limit: int = typer.Option(20, "--limit", help="How many runs to list (newest first)"),
) -> None:
    """Show ingest runs with their step checkpoints and in-flight snapshots with a stale verdict (Phase 5B durability)."""
    from src.db.checkpoints import list_in_flight, list_ingest_runs
    from src.db.connection import get_connection

    settings = get_settings()
    init_database(settings.database_url)
    with get_connection(settings.database_url) as conn:
        out = {"runs": list_ingest_runs(project, conn=conn, limit=limit), "in_flight": list_in_flight(conn, project, settings=settings)}
    console.print(Panel(JSON.from_data(out, default=str), title=f"Ingest runs: {project}"))


@app.command("clear-stale-snapshots")
def cmd_clear_stale_snapshots(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Only report what would be marked failed"),
    stale_minutes: Optional[int] = typer.Option(None, "--stale-minutes", help="No-heartbeat limit (default INGEST_STALE_BUILDING_MINUTES)"),
    force: bool = typer.Option(False, "--force", help="Also clear a build whose owner still looks alive (never the active snapshot)"),
    restore: bool = typer.Option(False, "--restore", help="If the crashed build damaged the ACTIVE snapshot, roll its archive back into a NEW snapshot"),
) -> None:
    """Mark crashed `building` snapshots failed so they stop blocking `reconcile --repair`. Never deletes rows or the active snapshot."""
    from src.db.checkpoints import clear_stale_building

    settings = get_settings()
    init_database(settings.database_url)
    out = clear_stale_building(project, settings=settings, stale_after_minutes=stale_minutes, force=force, dry_run=dry_run, restore=restore)
    console.print(Panel(JSON.from_data(out, default=str), title=f"Clear stale building snapshots: {project}"))
