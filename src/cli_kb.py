from __future__ import annotations

"""Framework packs, business glossary, reconciliation and integrations. Registered on the shared Typer `app` (see src/cli_common.py); `src.cli` imports this module."""

from pathlib import Path
from typing import List, Optional

from rich.json import JSON
from rich.panel import Panel
import typer

from src.cli_common import app, console
from src.config import get_settings
from src.db.schema import init_database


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


@app.command("embed-missing")
def cmd_embed_missing(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    limit: int = typer.Option(0, "--limit", help="Only try the first N missing units (0 = all)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Only count the units that have no vector"),
) -> None:
    """Give a vector to units the provider's content filter refused (no vector, so the vector branch never finds them).
    Goes straight to the reduced-text ladder (half, body without header, header, pooled line pieces): it does not re-send the full text
    that was already refused, and it never touches units that already have a vector."""
    from src.db.connection import get_connection
    from src.db.repository import KnowledgeRepository
    from src.ingestion.pipeline import _embed_units_with_cache
    from src.providers.registry import get_provider_registry

    settings = get_settings()
    init_database(settings.database_url)
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT active_snapshot_id, active_embed_model FROM projects WHERE project_id = %s", (project,))
            proj = cur.fetchone()
            if not proj or not proj["active_snapshot_id"] or not proj["active_embed_model"]:
                console.print("[red]No active snapshot or embedding model for this project.[/red]")
                raise typer.Exit(1)
            cur.execute(
                """
                SELECT u.unit_id, u.unit_type, u.symbol_or_path, u.content, u.indexed_text, u.metadata
                FROM knowledge_units u
                LEFT JOIN unit_embeddings e ON e.unit_id = u.unit_id AND e.project_id = u.project_id AND e.model_id = %s
                WHERE u.project_id = %s AND u.snapshot_id = %s AND u.valid_until IS NULL AND e.unit_id IS NULL
                ORDER BY u.unit_id
                """,
                (proj["active_embed_model"], project, proj["active_snapshot_id"]),
            )
            missing = [dict(r) for r in cur.fetchall()]
        total_missing = len(missing)
        if limit and limit > 0:
            missing = missing[:limit]
        if dry_run or not missing:
            console.print(Panel(JSON.from_data({"project": project, "missing_vectors": total_missing, "would_try": len(missing)}), title="embed-missing"))
            return
        skips: dict = {}
        model_id, new, _hits = _embed_units_with_cache(
            KnowledgeRepository(), conn, project, missing, get_provider_registry(), allow_offline_fallback=False,
            skip_report=skips, retry_only=True,
        )
        conn.commit()
    console.print(Panel(JSON.from_data({"project": project, "model_id": model_id, "missing_before": total_missing, "tried": len(missing),
                                        "new_vectors": new, "report": skips}), title="embed-missing"))


@app.command("embed-status")
def cmd_embed_status(project: str = typer.Option(..., "--project", "-p", help="Project slug")) -> None:
    """Units with and without a vector in the active embedding model (pending = invisible to the vector branch)."""
    from src.retrieval.tools import query_facts

    out = query_facts.__wrapped__(project, "summary")
    console.print(Panel(JSON.from_data(out.get("embeddings") or out), title=f"embed-status: {project}"))


@app.command("lint")
def cmd_lint(project: str = typer.Option(..., "--project", "-p", help="Project slug")) -> None:
    """Run the deterministic Magento wiring lint on the active snapshot and store it as `lint_finding` facts
    (duplicate cron names, cron jobs without a default schedule, module-name case mismatches, plugin-name collisions with
    vendor plugins, no-op plugins, duplicated modules). Read the result with query_facts 'lint'."""
    from src.ingestion.magento_lint import run_lint

    out = run_lint(project, get_settings())
    console.print(Panel(JSON.from_data(out), title=f"lint: {project}"))
    if out.get("status") not in {"ok"}:
        raise typer.Exit(1)


@app.command("mark-path-state")
def cmd_mark_path_state(project: str = typer.Option(..., "--project", "-p", help="Project slug")) -> None:
    """Flag the active snapshot's units that are leftover copies (inactive_path) or belong to a module config.php disables
    (module_enabled=false). Runs after every ingest; use this to backfill a snapshot ingested before the step existed."""
    from src.db.repository import KnowledgeRepository
    from src.ingestion import lifecycle as lc
    from src.retrieval.path_state import mark_unit_states

    settings = get_settings()
    with KnowledgeRepository(settings.database_url).connect() as conn:
        snap = lc.active_snapshot(conn, project)
        if snap is None:
            console.print("[red]No active snapshot.[/red]")
            raise typer.Exit(1)
        out = mark_unit_states(conn, project, int(snap))
    console.print(Panel(JSON.from_data({"project": project, "snapshot_id": int(snap), **out}), title="mark-path-state"))
