from __future__ import annotations

from pathlib import Path
from typing import List, Optional

import typer
from dotenv import load_dotenv
from rich.console import Console
from rich.json import JSON
from rich.panel import Panel
from rich.table import Table

from src.config import ROOT_DIR, get_settings
from src.db.schema import init_database
from src.ingestion.living_memory import record_decision, record_lesson, record_task
from src.ingestion.pipeline import ingest_brd, ingest_project, ingest_repository, sync_repository
from src.providers.registry import get_provider_registry
from src.retrieval.tools import list_projects as tool_list_projects
from src.retrieval.tools import query_facts as tool_query_facts
from src.retrieval.tools import search as tool_search

load_dotenv(ROOT_DIR / ".env")

app = typer.Typer(
    name="qa-kb",
    help="QAAgenticAI CLI — Tri-Store Knowledge Engine & Google ADK Multi-Agent Team",
    no_args_is_help=True,
)
console = Console()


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
    console.print(f"[bold cyan]Ingesting repository[/bold cyan] `{repo}` into project `{project}`...")
    stats = ingest_repository(
        project_id=project,
        repo_source=repo,
        branch=branch,
        compile_wiki_with_llm=compile_wiki,
        skip_embeddings=skip_embeddings,
        auto_framework_research=auto_framework_research,
    )
    console.print(Panel(JSON.from_data(stats), title=f"Repo Ingested: {project}"))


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


@app.command("search")
def cmd_search(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    query: str = typer.Argument(..., help="Search query (English or Hinglish)"),
    scope: str = typer.Option("all", "--scope", "-s", help="all | code | brd | book | wiki | framework"),
    top_k: int = typer.Option(6, "--top-k", "-k", help="Number of results"),
) -> None:
    """Test hybrid search + reranker directly without calling the chat agent."""
    res = tool_search(project_id=project, query=query, scope=scope, top_k=top_k)
    console.print(Panel(JSON.from_data(res), title=f"Hybrid Search ({scope})"))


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


@app.command("ask")
def cmd_ask(
    question: str = typer.Argument(..., help="Question about the repo, BRD, or both"),
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    mode: str = typer.Option(
        "auto",
        "--mode",
        help="Agent execution mode: auto (intent-routed) | single (fast) | team (parallel BA+TechLead+QA) | teach (reference book Teacher)",
    ),
    provider: Optional[str] = typer.Option(
        None,
        "--provider",
        help="Override LLM provider dynamically (nvidia | gemini | openai | ollama)",
    ),
    model: Optional[str] = typer.Option(None, "--model", help="Override LLM model name"),
    cache: Optional[bool] = typer.Option(
        None,
        "--cache/--no-cache",
        help="Opt-in exact-match re-verified answer cache (default: ENABLE_QUERY_CACHE from .env, off by default)",
    ),
) -> None:
    """Ask the Google ADK agent (single or parallel multi-agent team) over the project's Knowledge Base."""
    from qa_agent.agent import ask_agent

    console.print(f"[bold green]Asking Google ADK ({mode})[/bold green] (project=`{project}`)...")
    result = ask_agent(
        question=question,
        project_id=project,
        provider_name=provider,
        model_name=model,
        mode=mode,
        use_cache=cache,
    )
    title = (
        f"Grounded Answer [{result.get('agent_mode', mode)}]"
        if result["grounded"]
        else f"Answer ({result['verdict']})"
    )
    console.print(Panel(result["answer"], title=title))
    meta = {
        "agent_mode": result.get("agent_mode"),
        "agents_invoked": result.get("agents_invoked", []),
        "verdict": result["verdict"],
        "verdict_reason": result["verdict_reason"],
        "verification_mode": result["verification_mode"],
        "cache_hit": result.get("cache_hit", False),
        "attempts": result["attempts"],
        "tool_calls": result["tool_calls"],
        "searched": result["searched"],
        "evidence": result["evidence"],
        "valid_citations": result["valid_citations"],
        "invalid_citations": result["invalid_citations"],
        "timing_ms": result.get("timing_ms"),
    }
    console.print(Panel(JSON.from_data(meta), title="Verification & Tool Trace"))


@app.command("record-task")
def cmd_record_task(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    task_id: str = typer.Option(..., "--id", help="Task ID (e.g. TASK-101)"),
    title: str = typer.Option(..., "--title", help="Task title"),
    status: str = typer.Option("planned", "--status", help="planned | in_progress | verified | blocked"),
    reqs: str = typer.Option("", "--reqs", help="Comma-separated REQ-* IDs"),
    commit: Optional[str] = typer.Option(None, "--commit", help="Linked Git commit SHA"),
    test_result: Optional[str] = typer.Option(None, "--test-result", help="QA test status/summary"),
    notes: str = typer.Option("", "--notes", help="Additional notes"),
) -> None:
    """Workflow 3: Record or update a task in tasks/TASK-*.md linked to REQ-* and commits."""
    req_list = [r.strip() for r in reqs.split(",") if r.strip()]
    out = record_task(
        project_id=project,
        task_id=task_id,
        title=title,
        status=status,
        req_ids=req_list,
        commit_sha=commit,
        test_result=test_result,
        notes=notes,
    )
    console.print(Panel(JSON.from_data(out), title=f"Task Recorded: {out['task_id']}"))


@app.command("record-lesson")
def cmd_record_lesson(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    module: str = typer.Option(..., "--module", "-m", help="Target module slug (scoped lesson file)"),
    symptom: str = typer.Option(..., "--symptom", help="Observed QA failure or bug symptom"),
    root_cause: str = typer.Option(..., "--root-cause", help="Verified root cause"),
    fix: str = typer.Option(..., "--fix", help="Verified fix"),
    evidence: str = typer.Option("", "--evidence", help="Code evidence span, path:lines@commit"),
    test: str = typer.Option("", "--test", help="Test that proves the fix (for example tests/test_pay.py::test_refund)"),
    verified: bool = typer.Option(False, "--verified", help="That test failed before the fix and passes after it"),
) -> None:
    """Workflow 3: Record a lesson through the admission gate. Only test-confirmed fixes reach lessons/<module>.md."""
    out = record_lesson(
        project_id=project,
        module_slug=module,
        symptom=symptom,
        root_cause=root_cause,
        fix=fix,
        evidence_span=evidence,
        test_ref=test,
        verified_by_test=verified,
    )
    console.print(Panel(JSON.from_data(out), title=f"Lesson {out['status']}: {out['module']}"))


@app.command("record-decision")
def cmd_record_decision(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    adr_id: str = typer.Option(..., "--id", help="ADR ID (e.g. ADR-001)"),
    title: str = typer.Option(..., "--title", help="Decision title"),
    context: str = typer.Option(..., "--context", help="Architectural context"),
    decision: str = typer.Option(..., "--decision", help="Chosen decision"),
    consequences: str = typer.Option("", "--consequences", help="Trade-offs and consequences"),
) -> None:
    """Workflow 3: Record an Architecture Decision Record in decisions/ADR-*.md."""
    out = record_decision(
        project_id=project,
        adr_id=adr_id,
        title=title,
        context=context,
        decision=decision,
        consequences=consequences,
    )
    console.print(Panel(JSON.from_data(out), title=f"ADR Recorded: {out['adr_id']}"))


@app.command("eval")
def cmd_eval(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    file: Path = typer.Option(..., "--file", "-f", help="Golden questions file (JSON Lines)"),
    with_agent: bool = typer.Option(
        False, "--with-agent", help="Also run the agent on every question (costs LLM calls)"
    ),
    mode: str = typer.Option("single", "--mode", help="Agent mode for --with-agent: single | team | teach | auto"),
    scope: str = typer.Option("all", "--scope", "-s", help="all | code | brd | book | wiki | framework"),
    top_k: int = typer.Option(8, "--top-k", "-k", help="Results per search"),
    provider: Optional[str] = typer.Option(None, "--provider", help="Override LLM provider for --with-agent"),
    model: Optional[str] = typer.Option(None, "--model", help="Override LLM model for --with-agent"),
) -> None:
    """Measure retrieval hit rate and, with --with-agent, compare single vs multi-agent team grounding."""
    from src.eval.harness import run_eval

    report = run_eval(
        project_id=project,
        golden_file=file,
        with_agent=with_agent,
        scope=scope,
        top_k=top_k,
        provider_name=provider,
        model_name=model,
        mode=mode,
    )
    console.print(Panel(JSON.from_data(report), title="Evaluation Report"))


# ----------------------------------------------------------------------
# Framework knowledge (Framework Knowledge Agent, see docs/architecture/archive/04)
# ----------------------------------------------------------------------
@app.command("framework-detect")
def cmd_framework_detect(
    repo: Path = typer.Option(..., "--repo", "-r", help="Local repository path"),
) -> None:
    """Detect the framework(s), versions and evidence in a repository (no LLM)."""
    from src.frameworks.detector import detect_frameworks
    from src.frameworks.registry import get_seed, pack_id

    out = []
    for f in detect_frameworks(repo):
        d = f.to_dict()
        d["pack_project_id"] = pack_id(f.framework, f.version)
        d["seed_available"] = get_seed(f.framework) is not None
        out.append(d)
    console.print(Panel(JSON.from_data(out), title="Detected frameworks"))


@app.command("framework-brief")
def cmd_framework_brief(
    framework: str = typer.Option(..., "--framework", "-f"),
    version: Optional[str] = typer.Option(None, "--version", "-v"),
) -> None:
    """Print the ten research briefs that the Framework Knowledge Agent hands to its parallel researchers."""
    from qa_agent.framework_team.runner import resolve_fact
    from src.frameworks.briefs import build_briefs
    from src.frameworks.registry import get_seed

    seed = get_seed(framework)
    if seed is None:
        raise typer.BadParameter(f"No seed list for '{framework}'.")
    console.print(Panel(JSON.from_data(build_briefs(resolve_fact(framework, version), seed)), title="Research briefs"))


@app.command("framework-research")
def cmd_framework_research(
    framework: str = typer.Option(..., "--framework", "-f"),
    version: Optional[str] = typer.Option(None, "--version", "-v", help="Defaults to the version found in --repo"),
    repo: Optional[Path] = typer.Option(None, "--repo", "-r", help="Repository to detect the version from"),
    force: bool = typer.Option(False, "--force", help="Research again even if a fresh verified pack exists"),
    topics: Optional[str] = typer.Option(None, "--topics", help="Comma-separated topic ids (default: all ten)"),
    provider: Optional[str] = typer.Option(None, "--provider"),
    researcher_model: Optional[str] = typer.Option(None, "--researcher-model", help="Cheaper model for the parallel researchers"),
    writer_model: Optional[str] = typer.Option(None, "--writer-model", help="Model for report writer and synthesizer"),
    skip_embeddings: bool = typer.Option(False, "--skip-embeddings"),
) -> None:
    """Run the Google ADK Framework Knowledge Agent: parallel research, report, verified pack, search index."""
    from qa_agent.framework_team.runner import build_framework_pack

    init_database(get_settings().database_url)
    result = build_framework_pack(
        framework,
        version,
        repo_dir=repo,
        force=force,
        topics=[t.strip() for t in topics.split(",")] if topics else None,
        provider_name=provider,
        researcher_model_name=researcher_model,
        writer_model_name=writer_model,
        skip_embeddings=skip_embeddings,
    )
    console.print(Panel(JSON.from_data(result), title="Framework pack"))


@app.command("framework-status")
def cmd_framework_status(
    framework: str = typer.Option(..., "--framework", "-f"),
    version: Optional[str] = typer.Option(None, "--version", "-v"),
) -> None:
    """Show a pack's status, verification counts and which rules are approved."""
    from src.frameworks.pack import load_rules, pack_meta
    from src.frameworks.registry import pack_dir

    pdir = pack_dir(framework, version)
    meta = pack_meta(pdir)
    if meta is None:
        console.print(f"[yellow]No pack at {pdir}[/yellow]")
        raise typer.Exit(1)
    summary = {
        "pack_dir": str(pdir),
        "meta": meta,
        "rules": [{"id": r["id"], "status": r["status"], "verified": r["verified"], "text": r["text"]} for r in load_rules(pdir)],
    }
    console.print(Panel(JSON.from_data(summary), title="Framework pack status"))


@app.command("framework-snapshot")
def cmd_framework_snapshot(
    framework: str = typer.Option(..., "--framework", "-f"),
    version: Optional[str] = typer.Option(None, "--version", "-v"),
    url: str = typer.Option(..., "--url", "-u", help="Official page to store (must be on the framework's allowlist)"),
) -> None:
    """Store one official page by hand (for example a page the researchers could not reach)."""
    from src.frameworks.registry import get_seed, pages_dir
    from src.frameworks.snapshots import SnapshotError, SnapshotStore

    seed = get_seed(framework)
    if seed is None:
        raise typer.BadParameter(f"No seed list for '{framework}'.")
    try:
        snap, _links = SnapshotStore(pages_dir(framework, version), seed).fetch(url)
    except SnapshotError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    console.print(Panel(JSON.from_data(snap.__dict__), title="Page stored"))


@app.command("framework-verify")
def cmd_framework_verify(
    framework: str = typer.Option(..., "--framework", "-f"),
    version: Optional[str] = typer.Option(None, "--version", "-v"),
) -> None:
    """Re-check the whole pack (rules, articles, wiring, glossary, oracles) against the stored pages. A rule that fails loses its approval."""
    from src.frameworks.pack import reverify_pack
    from src.frameworks.registry import get_seed, pack_dir, pages_dir
    from src.frameworks.snapshots import SnapshotStore

    seed = get_seed(framework)
    if seed is None:
        raise typer.BadParameter(f"No seed list for '{framework}'.")
    report = reverify_pack(pack_dir(framework, version), SnapshotStore(pages_dir(framework, version), seed))
    console.print(Panel(JSON.from_data({"ok": report.ok, "counts": report.counts, "errors": report.errors[:30]}), title="Pack verification"))
    if not report.ok:
        raise typer.Exit(1)


# ----------------------------------------------------------------------
# Reference books, wiki sync, tuning
# ----------------------------------------------------------------------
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


@app.command("tune-fusion")
def cmd_tune_fusion(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    file: Path = typer.Option(..., "--file", "-f", help="Golden questions file (JSON Lines)"),
    scope: str = typer.Option("all", "--scope", "-s"),
    apply: bool = typer.Option(False, "--apply", help="Write fusion_weights.json when the best setting beats the current one"),
) -> None:
    """Tune the symbol weight and RRF k on the golden file from logged branch ranks. Dry run unless --apply."""
    from src.eval.tune import tune_fusion

    out = tune_fusion(project, file, scope=scope, apply=apply)
    out.pop("grid", None)
    console.print(Panel(JSON.from_data(out), title="Fusion tuning"))


# ----------------------------------------------------------------------
# Webhooks, review bot, trackers, generated tests
# ----------------------------------------------------------------------
@app.command("serve-webhook")
def cmd_serve_webhook(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8088, "--port"),
) -> None:
    """Start the webhook listener (GitHub push / PR merge -> incremental sync, PR review comments, Jira / Linear status). Needs WEBHOOK_SECRET."""
    import uvicorn

    from src.webhook.app import create_app

    settings = get_settings()
    if not settings.webhook_secret:
        console.print("[red]WEBHOOK_SECRET is not set in .env; the listener would refuse every request.[/red]")
        raise typer.Exit(1)
    uvicorn.run(create_app(settings), host=host, port=port)


@app.command("review-pr")
def cmd_review_pr(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    repo: Optional[str] = typer.Option(None, "--repo", help="owner/name on GitHub (fetches the changed files of --pr)"),
    pr: Optional[int] = typer.Option(None, "--pr", help="Pull request number"),
    files: Optional[str] = typer.Option(None, "--files", help="Comma-separated changed files (instead of --repo/--pr)"),
    post: bool = typer.Option(False, "--post", help="Post the review as a PR comment (needs GITHUB_TOKEN). Without it the review is only printed."),
) -> None:
    """Review a change against the knowledge base: blast radius, linked requirements, suspect links, wiring, conformance findings."""
    from src.integrations.github import pull_request_files, post_comment
    from src.integrations.pr_review import review_changes

    settings = get_settings()
    if files:
        changed = [f.strip() for f in files.split(",") if f.strip()]
    elif repo and pr:
        if not settings.github_token:
            raise typer.BadParameter("GITHUB_TOKEN is not set in .env")
        changed = [f["filename"] for f in pull_request_files(repo, pr, settings.github_token)]
    else:
        raise typer.BadParameter("give --files, or --repo and --pr")
    result = review_changes(project, changed)
    console.print(result["markdown"])
    if post:
        if not (repo and pr and settings.github_token):
            raise typer.BadParameter("--post needs --repo, --pr and GITHUB_TOKEN")
        console.print(Panel(JSON.from_data(post_comment(repo, pr, result["markdown"], settings.github_token)), title="Comment posted"))


@app.command("tracker-sync")
def cmd_tracker_sync(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    task: str = typer.Option(..., "--task", help="Task id (for example TASK-101)"),
    tracker: str = typer.Option(..., "--tracker", help="jira | linear"),
    apply: bool = typer.Option(False, "--apply", help="Create the issue. Without it nothing is sent (dry run)."),
) -> None:
    """Create a Jira / Linear issue from a recorded task; the issue key is stored as a trace link."""
    from src.integrations.trackers import sync_task

    console.print(Panel(JSON.from_data(sync_task(project, task, tracker, apply=apply)), title="Tracker sync"))


@app.command("generate-tests")
def cmd_generate_tests(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    reqs: str = typer.Option("", "--reqs", help="Comma-separated REQ ids (default: all)"),
    kind: str = typer.Option("both", "--kind", help="pytest | playwright | both"),
    allow_writes: bool = typer.Option(False, "--allow-writes", help="Also generate POST/PUT/PATCH smoke tests (they send requests that may change data; test environments only)"),
) -> None:
    """Traceable test plans (wiki testplans/) and pytest / Playwright files (DATA_DIR/generated_tests/) from requirements, endpoints and workflows."""
    from src.qa_gen.test_generator import generate_tests

    out = generate_tests(project, [r.strip() for r in reqs.split(",") if r.strip()] or None, kind=kind, allow_writes=allow_writes)
    console.print(Panel(JSON.from_data(out), title="Generated tests"))


@app.command("run-generated-tests")
def cmd_run_generated_tests(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    base_url: str = typer.Option(..., "--base-url", help="Application under test, for example http://localhost:8000"),
    kind: str = typer.Option("pytest", "--kind", help="pytest | playwright"),
    timeout: int = typer.Option(600, "--timeout", help="Seconds before the run is stopped"),
    no_record: bool = typer.Option(False, "--no-record", help="Do not feed the result back into the knowledge base"),
) -> None:
    """Run the generated tests against --base-url and record the JUnit result (failures mark requirements failed; verified needs promoted tests)."""
    from src.qa_gen.test_runner import run_generated_tests

    console.print(Panel(JSON.from_data(run_generated_tests(project, base_url, kind, timeout, record=not no_record)), title="Generated test run"))


@app.command("promote-tests")
def cmd_promote_tests(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    to: Path = typer.Option(..., "--to", help="Repository folder for the tests"),
    overwrite: bool = typer.Option(False, "--overwrite"),
) -> None:
    """Copy the generated tests into the repository's tests folder (never overwrites unless --overwrite). Commit and re-ingest afterwards."""
    from src.qa_gen.test_runner import promote_tests

    console.print(Panel(JSON.from_data(promote_tests(project, to, overwrite)), title="Promote tests"))


@app.command("record-test-run")
def cmd_record_test_run(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    junit: Path = typer.Option(..., "--junit", help="JUnit XML report (pytest --junitxml, Playwright junit reporter)"),
    label: str = typer.Option("", "--label", help="Run label, for example a CI build number"),
) -> None:
    """Feed a test run back: requirements become failed / verified, tasks get the result, failures become candidate lessons."""
    from src.qa_gen.test_feedback import record_test_run

    out = record_test_run(project, junit.read_text(encoding="utf-8"), label)
    console.print(Panel(JSON.from_data(out), title="Test run recorded"))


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


@app.command("run-qa")
def cmd_run_qa(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    base_url: str = typer.Option(..., "--base-url", help="Allowlisted staging/localhost URL"),
    kind: str = typer.Option("playwright", "--kind", help="playwright | pytest"),
    playbook: str = typer.Option("", "--playbook", help="Optional e-commerce playbook: storefront_e2e | admin_api"),
    framework: str = typer.Option("", "--framework", help="Optional framework route profile (magento2, shopify, shopware6, wordpress)"),
    headed: bool = typer.Option(False, "--headed", help="Run Playwright headed"),
    allow_host: str = typer.Option("", "--allow-host", help="Comma-separated extra staging hostnames beyond localhost"),
    triage: bool = typer.Option(True, "--triage/--no-triage", help="Correlate failures against kg_edges & cross_repo_edges"),
) -> None:
    """Run sandboxed Playwright/Pytest suite, capture failure artifacts, feed JUnit feedback, and optionally triage failures."""
    from src.execution.playwright_runner import ExecutionSafetyError, run_live_qa_suite
    from src.execution.triage_loop import triage_failed_run

    hosts = [h.strip() for h in allow_host.split(",") if h.strip()]
    try:
        summary = run_live_qa_suite(
            project,
            base_url,
            runner_kind=kind,
            playbook_id=playbook or None,
            framework=framework or None,
            headed=headed,
            allow_hosts=hosts,
        )
    except (ExecutionSafetyError, ValueError, KeyError) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    if triage and summary.get("status") == "failed":
        summary["triage"] = triage_failed_run(project, summary)
    console.print(Panel(JSON.from_data(summary), title="Live QA Execution"))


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


@app.command("golden-draft")
def cmd_golden_draft(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    out: Path = typer.Option(Path("golden_draft.jsonl"), "--out", "-o", help="Where to write the draft golden file"),
    count: int = typer.Option(40, "--count", "-n", help="Number of questions (a quarter are unanswerable)"),
    seed: int = typer.Option(7, "--seed"),
) -> None:
    """Draft a golden file from the knowledge base's own facts (endpoints, symbols, requirements, near-misses). A baseline to review, not real user questions."""
    from src.eval.golden_draft import write_golden

    console.print(Panel(JSON.from_data(write_golden(project, out, count, seed)), title="Golden draft"))


@app.command("smoke-test")
def cmd_smoke_test(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    golden: Optional[Path] = typer.Option(None, "--golden", "-g", help="Golden file (see golden-draft)"),
    no_llm: bool = typer.Option(False, "--no-llm", help="Skip the steps that call the language model"),
    mode: str = typer.Option("single", "--mode"),
) -> None:
    """Phase 1 gate on a real project: providers, search quality and degradation, a grounded answer, and an abstention."""
    from src.eval.smoke import run_smoke

    out = run_smoke(project, golden, with_llm=not no_llm, mode=mode)
    console.print(Panel(JSON.from_data(out), title="Smoke test"))
    if not out["passed"]:
        raise typer.Exit(1)


@app.command("trace-links")
def cmd_trace_links(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    status: Optional[str] = typer.Option(None, "--status", help="active | suspect | candidate | closed"),
) -> None:
    """List requirement/task/commit/test links with their status (suspect = an end changed since it was accepted)."""
    from src.db.repository import KnowledgeRepository

    sql = ("SELECT link_id, src_kind, src_key, dst_kind, dst_key, link_type, origin, status, evidence_span FROM trace_links "
           "WHERE project_id = %s AND valid_until IS NULL")
    params = [project]
    if status:
        sql += " AND status = %s"
        params.append(status)
    with KnowledgeRepository(get_settings().database_url).connect() as conn:
        with conn.cursor() as cur:
            cur.execute(sql + " ORDER BY status, src_key LIMIT 500", params)
            rows = list(cur.fetchall())
    console.print(Panel(JSON.from_data({"count": len(rows), "links": rows}), title="Trace links"))


@app.command("trace-confirm")
def cmd_trace_confirm(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    link: str = typer.Option(..., "--link", help="link_id from trace-links"),
    by: str = typer.Option(..., "--by", help="Name of the person who re-checked the link"),
) -> None:
    """A person re-validates a suspect link: its fingerprints are renewed and requirement status is recomputed."""
    from src.db.repository import KnowledgeRepository
    from src.ingestion.lifecycle import confirm_link, refresh_suspect_links

    try:
        with KnowledgeRepository(get_settings().database_url).connect() as conn:
            out = confirm_link(conn, project, link, by)
            out["refresh"] = refresh_suspect_links(conn, project)
    except (KeyError, ValueError) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    console.print(Panel(JSON.from_data(out), title="Link confirmed"))


@app.command("framework-check")
def cmd_framework_check(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    linters: bool = typer.Option(False, "--linters", help="Also run allowlisted linters (phpcs, eslint, ruff, ...) from rules whose check kind is linter"),
) -> None:
    """Conformance Runner: check a project against the APPROVED rules of its framework pack(s)."""
    from src.frameworks.conformance import run_conformance

    out = run_conformance(project, run_linters=linters)
    console.print(Panel(JSON.from_data(out), title="Conformance"))


@app.command("framework-suggest-checks")
def cmd_framework_suggest_checks(
    framework: str = typer.Option(..., "--framework", "-f"),
    version: Optional[str] = typer.Option(None, "--version", "-v"),
) -> None:
    """Fill rules that have no check with deterministic suggestions (marked origin: suggested). A changed rule must be approved again."""
    from src.frameworks.checks import apply_suggestions
    from src.frameworks.registry import pack_dir

    console.print(Panel(JSON.from_data(apply_suggestions(pack_dir(framework, version))), title="Suggested checks"))


@app.command("framework-index")
def cmd_framework_index(
    framework: str = typer.Option(..., "--framework", "-f"),
    version: Optional[str] = typer.Option(None, "--version", "-v"),
    skip_embeddings: bool = typer.Option(False, "--skip-embeddings"),
) -> None:
    """(Re)index an existing pack so `search(scope="framework")` can find it. No research is run."""
    from src.frameworks.pack_index import index_pack
    from src.frameworks.registry import get_seed, pages_dir
    from src.frameworks.snapshots import SnapshotStore

    seed = get_seed(framework)
    if seed is None:
        raise typer.BadParameter(f"No seed list for '{framework}'.")
    init_database(get_settings().database_url)
    out = index_pack(framework, version, SnapshotStore(pages_dir(framework, version), seed), skip_embeddings=skip_embeddings)
    console.print(Panel(JSON.from_data(out), title="Pack indexed"))


@app.command("framework-approve")
def cmd_framework_approve(
    framework: str = typer.Argument(...),
    version: str = typer.Argument(...),
    rule_id: str = typer.Argument(...),
    by: str = typer.Option(..., "--by", help="Name of the person approving the rule"),
    reject: bool = typer.Option(False, "--reject", help="Reject instead of approve"),
) -> None:
    """A person approves (or rejects) one verified rule. Rules are never active without this."""
    from src.frameworks.pack import approve_rule, reject_rule
    from src.frameworks.registry import pack_dir

    try:
        rule = (reject_rule if reject else approve_rule)(pack_dir(framework, version), rule_id, by)
    except (KeyError, ValueError) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    console.print(Panel(JSON.from_data(rule), title=f"Rule {rule['status']}"))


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


@app.command("chat")
def cmd_chat(
    project: Optional[str] = typer.Option(
        None, "--project", "-p", help="Project slug (defaults to DEFAULT_PROJECT_SLUG from .env)"
    ),
    mode: str = typer.Option(
        "auto",
        "--mode",
        help="Agent execution mode: auto | single | team | teach",
    ),
    provider: Optional[str] = typer.Option(
        None, "--provider", help="Override LLM provider dynamically (nvidia | gemini | openai | ollama)"
    ),
    model: Optional[str] = typer.Option(None, "--model", help="Override LLM model name"),
    resume: Optional[str] = typer.Option(
        None, "--resume", help="Resume a logged chat session by id (see `chat-sessions`); evidence is NOT reused, each turn re-retrieves"
    ),
) -> None:
    """Interactive multi-turn terminal Q&A chat over your Knowledge Base (with live slash commands)."""
    from rich.markdown import Markdown
    from qa_agent.chat_session import KnowledgeChatSession

    settings = get_settings()
    active_project = project or settings.default_project_slug
    if resume:
        try:
            session = KnowledgeChatSession.resume(
                resume, project_id=project, mode=mode, provider_name=provider, model_name=model
            )
        except LookupError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        console.print(f"[green]Resumed session `{resume}` with {len(session.history)} earlier turn(s) (no evidence restored).[/green]")
    else:
        session = KnowledgeChatSession(
            project_id=active_project,
            mode=mode,
            provider_name=provider,
            model_name=model,
        )

    console.print(
        Panel(
            f"[bold green]QAAgenticAI Interactive Q&A Chat[/bold green]\n"
            f"Project: [cyan]{session.project_id}[/cyan] · Session: [cyan]{session.session_id}[/cyan] · Mode: [cyan]{session.mode}[/cyan] · "
            f"Provider: [cyan]{session.provider_name or 'default (.env)'}[/cyan]\n"
            f"[dim]Commands: /mode <auto|single|team|teach>  /provider <name>  /project <slug>  /projects  /status  /clear  /exit[/dim]",
            title="Live Grounded Knowledge Base",
        )
    )

    while True:
        try:
            user_input = console.input(f"\n[bold cyan]{session.project_id}[/bold cyan] [dim]({session.mode})[/dim] > ").strip()
        except (EOFError, KeyboardInterrupt):
            console.print("\n[dim]Bye![/dim]")
            break

        if not user_input:
            continue
        low = user_input.lower()
        if low in {"/exit", "/quit", "exit", "quit"}:
            console.print("[dim]Chat session ended.[/dim]")
            break
        if low == "/clear":
            session.reset()
            console.print("[yellow]Started fresh conversation session.[/yellow]")
            continue
        if low == "/projects":
            console.print(Panel(JSON.from_data(tool_list_projects()), title="Ingested Projects"))
            continue
        if low == "/status":
            summary = tool_query_facts(project_id=session.project_id, query_type="summary")
            console.print(Panel(JSON.from_data(summary), title=f"Status: {session.project_id}"))
            continue
        if low.startswith("/mode "):
            new_mode = user_input.split(None, 1)[1].strip().lower()
            if new_mode not in {"auto", "single", "team", "teach"}:
                console.print("[red]Invalid mode. Use: auto | single | team | teach[/red]")
            else:
                session.mode = new_mode
                console.print(f"[green]Switched mode to `{new_mode}`.[/green]")
            continue
        if low.startswith("/provider "):
            new_prov = user_input.split(None, 1)[1].strip().lower()
            session.provider_name = None if new_prov == "default" else new_prov
            console.print(f"[green]Switched provider to `{session.provider_name or 'default'}`.[/green]")
            continue
        if low.startswith("/project "):
            new_proj = user_input.split(None, 1)[1].strip()
            session.reset(project_id=new_proj)
            console.print(f"[green]Switched active project to `{new_proj}` (fresh session).[/green]")
            continue

        with console.status(f"[bold cyan]Searching `{session.project_id}` KB & verifying citations...[/bold cyan]"):
            try:
                res = session.ask(user_input)
            except Exception as exc:
                console.print(f"[red]Error:[/red] {type(exc).__name__}: {exc}")
                continue

        verdict = res["verdict"]
        border = "green" if res["grounded"] else ("yellow" if verdict == "abstained" else "red")
        console.print(
            Panel(
                Markdown(res["answer"]),
                title=f"{verdict.upper()} · mode={res['agent_mode']} · tools={len(res['tool_calls'])}",
                border_style=border,
            )
        )
        cites = res.get("valid_citations") or []
        if cites:
            console.print("[dim]Verified Citations:[/dim] " + ", ".join(f"[cyan]{c}[/cyan]" for c in cites))
        if res.get("invalid_citations"):
            console.print("[red]Rejected Citations:[/red] " + str(res["invalid_citations"]))


@app.command("glossary-propose")
def cmd_glossary_propose(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    limit: int = typer.Option(20, "--limit", "-n", help="Max candidate entries to propose"),
) -> None:
    """Propose candidate business glossary terms from BRD & code symbols (status='proposed', never active until human-approved)."""
    from src.ingestion.glossary import propose_glossary_entries

    init_database(get_settings().database_url)
    out = propose_glossary_entries(project_id=project, limit=limit)
    console.print(Panel(JSON.from_data(out), title=f"Glossary Proposals: {project}"))


@app.command("glossary-add")
def cmd_glossary_add(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    term: str = typer.Option(..., "--term", "-t", help="Client/domain term (e.g. 'COD Wallet')"),
    maps_to: List[str] = typer.Option(
        ..., "--maps-to", "-m", help="Target in kind:value form (symbol:..., path:..., table:..., req:...); repeatable"
    ),
    alias: List[str] = typer.Option([], "--alias", "-a", help="Alias / Hinglish spelling (repeatable)"),
    false_friend: List[str] = typer.Option([], "--false-friend", help="Unrelated lookalike symbol (repeatable)"),
    note: str = typer.Option("", "--note", help="Short explanation or disambiguation note"),
    approve_by: Optional[str] = typer.Option(
        None, "--approve-by", help="Optionally approve immediately as this person (human-only)"
    ),
) -> None:
    """Add a human-authored business glossary entry, validated immediately against the active snapshot."""
    from src.ingestion.glossary import add_glossary_entry, parse_maps_to_specs

    init_database(get_settings().database_url)
    try:
        parsed_targets = parse_maps_to_specs(maps_to)
        out = add_glossary_entry(
            project_id=project,
            term=term,
            maps_to=parsed_targets,
            aliases=alias,
            false_friends=false_friend,
            note=note,
            approved_by=approve_by,
        )
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    console.print(Panel(JSON.from_data(out), title=f"Glossary Entry ({out['status']}): {out['term']}"))


@app.command("glossary-approve")
def cmd_glossary_approve(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    term: str = typer.Argument(..., help="Glossary term to approve or reject"),
    by: str = typer.Option(..., "--by", help="Name of the person approving/rejecting"),
    reject: bool = typer.Option(False, "--reject", help="Reject instead of approve"),
) -> None:
    """Human-only approval (or rejection) of a business glossary entry after active-snapshot validation."""
    from src.ingestion.glossary import approve_glossary_entry

    init_database(get_settings().database_url)
    try:
        out = approve_glossary_entry(project_id=project, term=term, approved_by=by, reject=reject)
    except (KeyError, ValueError) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    console.print(Panel(JSON.from_data(out), title=f"Glossary {out['status']}: {out['term']}"))


@app.command("glossary-check")
def cmd_glossary_check(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
) -> None:
    """Re-validate all approved glossary entries against the active snapshot; mark unresolved entries 'broken'."""
    from src.ingestion.glossary import check_glossary

    init_database(get_settings().database_url)
    out = check_glossary(project_id=project)
    console.print(Panel(JSON.from_data(out), title=f"Glossary Check: {project}"))


@app.command("glossary-sync")
def cmd_glossary_sync(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
) -> None:
    """Regenerate data/wiki/<project>/glossary.md from approved PostgreSQL business_glossary rows."""
    from src.ingestion.glossary import sync_glossary_wiki

    init_database(get_settings().database_url)
    out = sync_glossary_wiki(project_id=project)
    console.print(Panel(JSON.from_data(out), title=f"Glossary Wiki Synced: {project}"))


@app.command("glossary-list")
def cmd_glossary_list(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    status: Optional[str] = typer.Option(None, "--status", help="proposed | approved | rejected | broken"),
) -> None:
    """List business glossary entries for a project."""
    from src.ingestion.glossary import list_glossary_entries

    init_database(get_settings().database_url)
    rows = list_glossary_entries(project_id=project, status=status)
    console.print(Panel(JSON.from_data({"count": len(rows), "entries": rows}), title=f"Glossary: {project}"))


@app.command("reconcile")
def cmd_reconcile(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    repair: bool = typer.Option(
        False, "--repair", help="Rebuild derived state into a NEW atomic snapshot when drift is detected"
    ),
    skip_embeddings: bool = typer.Option(False, "--skip-embeddings", help="Skip embeddings during --repair"),
) -> None:
    """Deterministic KB Reconciler (Doc 10 §3): report-only by default; Pass B --repair builds a new snapshot."""
    from src.ingestion.reconciler import reconcile_project

    init_database(get_settings().database_url)
    try:
        out = reconcile_project(project_id=project, repair=repair, skip_embeddings=skip_embeddings)
    except KeyError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    console.print(Panel(JSON.from_data(out), title=f"Reconcile [{out.get('status')}]: {project}"))


@app.command("gc")
def cmd_gc(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    action: str = typer.Option("expire", "--action", "-a", help="expire | purge (separate capped runs)"),
    retention_days: int = typer.Option(14, "--retention-days", help="Retention grace period before purge"),
    max_share: float = typer.Option(0.20, "--max-share", help="Refuse if candidate share exceeds this fraction (default 0.20)"),
) -> None:
    """Capped Garbage Collection (Doc 10 §3 Pass C): expire retired snapshots first, purge only after retention."""
    from src.ingestion.reconciler import run_gc

    init_database(get_settings().database_url)
    try:
        out = run_gc(project_id=project, action=action, retention_days=retention_days, max_share=max_share)
    except (KeyError, ValueError) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    console.print(Panel(JSON.from_data(out), title=f"GC ({action}): {project}"))


@app.command("telemetry")
def cmd_telemetry(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
) -> None:
    """Show exact repeat rate, span timing breakdown, and session token stats (Doc 10 §4.5 & §6.3)."""
    from src.retrieval.query_cache import summarize_telemetry

    init_database(get_settings().database_url)
    out = summarize_telemetry(project_id=project)
    console.print(Panel(JSON.from_data(out), title=f"Query Telemetry: {project}"))


@app.command("chat-sessions")
def cmd_chat_sessions(
    project: Optional[str] = typer.Option(None, "--project", "-p", help="Only sessions of this project"),
    limit: int = typer.Option(20, "--limit", help="How many sessions to list (newest first)"),
) -> None:
    """List logged chat sessions (from chat_turn_log) that `chat --resume <session_id>` can continue (Phase 5B/5F)."""
    from qa_agent.session_memory import list_chat_sessions

    init_database(get_settings().database_url)
    rows = list_chat_sessions(project_id=project, limit=limit)
    console.print(Panel(JSON.from_data({"count": len(rows), "sessions": rows}, default=str), title="Chat sessions"))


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


def main() -> None:
    app()


if __name__ == "__main__":
    main()
