from __future__ import annotations

"""Questions, living memory and generated-test commands. Registered on the shared Typer `app` (see src/cli_common.py); `src.cli` imports this module."""

from pathlib import Path
from typing import Optional

from rich.json import JSON
from rich.panel import Panel
import typer

from src.cli_common import app, console
from src.config import get_settings
from src.ingestion.living_memory import record_decision, record_lesson, record_task
from src.retrieval.tools import list_projects as tool_list_projects
from src.retrieval.tools import query_facts as tool_query_facts
from src.retrieval.tools import search as tool_search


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
    from rich.markdown import Markdown
    from rich.markup import escape

    title = (
        f"Grounded Answer [{result.get('agent_mode', mode)}]"
        if result["grounded"]
        else f"Answer ({result['verdict']})"
    )
    # Markdown, not console markup: citations like [path:1-9@sha] would be eaten as markup tags.
    console.print(Panel(Markdown(result["answer"]), title=escape(title)))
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


def _run_cli(fn, *args, **kwargs):
    """Run one saved-concept / memory call; show a clean message for the expected errors."""
    from src.db.schema import init_database

    init_database(get_settings().database_url)
    try:
        return fn(*args, **kwargs)
    except (KeyError, ValueError) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)


@app.command("propose-concept")
def cmd_propose_concept(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    session: str = typer.Option(..., "--session", "-s", help="Chat session id (see `chat-sessions`)"),
    turn: int = typer.Option(..., "--turn", "-t", help="Turn number inside that session"),
    title: str = typer.Option("", "--title", help="Concept title (default: the question)"),
    by: str = typer.Option("", "--by", help="Who proposes it"),
    allow_volatile: bool = typer.Option(False, "--allow-volatile", help="Save a count or a long listing anyway; it then expires"),
) -> None:
    """Propose a grounded chat answer as a wiki concept. Nothing is written to the wiki until a person approves it.
    Counts and long listings are refused (they go stale at once) unless --allow-volatile is given."""
    from src.ingestion.saved_concepts import propose_concept

    out = _run_cli(propose_concept, project, session, turn, title or None, by or None, None, allow_volatile)
    console.print(Panel(JSON.from_data(out), title=f"Concept proposed: {out['slug']}"))


@app.command("concepts")
def cmd_concepts(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    status: str = typer.Option("", "--status", help="proposed | approved | rejected | stale"),
    show: str = typer.Option("", "--show", help="Show one concept by slug"),
) -> None:
    """List saved concepts (or show one in full)."""
    from src.ingestion.saved_concepts import get_concept, list_concepts

    if show:
        row = _run_cli(get_concept, project, show)
        console.print(Panel(JSON.from_data(row), title=f"Concept: {show}"))
        return
    rows = _run_cli(list_concepts, project, status or None)
    console.print(Panel(JSON.from_data(rows), title=f"Saved concepts ({len(rows)})"))


@app.command("review-concept")
def cmd_review_concept(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    slug: str = typer.Option(..., "--slug", help="Concept slug (see `concepts`)"),
    chars: int = typer.Option(1500, "--chars", help="Max characters of cited text shown per citation"),
) -> None:
    """Read-only: the saved answer, the TEXT each citation points at, whether it still verifies, and whether it supports the claim."""
    from rich.markdown import Markdown
    from rich.markup import escape
    from rich.text import Text

    from src.ingestion.saved_concepts import review_concept

    out = _run_cli(review_concept, project, slug, chars)
    console.print(Panel(Markdown(out["answer"]), title=f"Answer: {out['question'][:80]}"))
    for ev in out["evidence"]:
        mark = "[green]OK[/green]" if ev["verifies"] else f"[red]FAILS: {ev['problem']}[/red]"
        console.print(Panel(Text(ev["text"] or "(cannot read)"), title=f"{escape(ev['citation'])}  {mark}", border_style="green" if ev["verifies"] else "red"))
    sup = out["support"]
    console.print(Panel(JSON.from_data(sup), title="Support check (does the cited text back each claim?)"))
    console.print(f"[bold]{'Can be approved.' if out['can_approve'] else 'NOT ready.'}[/bold]  {out['how_to_approve']}")


@app.command("approve-concept")
def cmd_approve_concept(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    slug: str = typer.Option(..., "--slug", help="Concept slug (see `concepts`)"),
    by: str = typer.Option(..., "--by", help="Name of the person approving/rejecting"),
    reject: bool = typer.Option(False, "--reject", help="Reject instead of approve"),
    note: str = typer.Option("", "--note", help="Optional reason"),
    accept_unsupported: bool = typer.Option(
        False, "--accept-unsupported", help="Approve although the support check found claims the cited text does not back (you read it yourself)"
    ),
) -> None:
    """Human-only approval. Every cited span is re-read, each claim is checked against its span, then concepts/<slug>.md is written
    and the concept becomes searchable. Run `review-concept` first to see the evidence."""
    from src.ingestion.saved_concepts import approve_concept

    out = _run_cli(approve_concept, project, slug, by, reject, note, accept_unsupported)
    console.print(Panel(JSON.from_data(out), title=f"Concept {out['status']}: {slug}"))


@app.command("concept-check")
def cmd_concept_check(project: str = typer.Option(..., "--project", "-p", help="Project slug")) -> None:
    """Re-check approved concepts against the active snapshot; mark the ones whose cited code changed as stale."""
    from src.ingestion.saved_concepts import check_concepts

    out = _run_cli(check_concepts, project)
    console.print(Panel(JSON.from_data(out), title="Concept check"))


@app.command("memory-add")
def cmd_memory_add(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    title: str = typer.Option(..., "--title", help="Short topic"),
    body: str = typer.Option(..., "--body", help="The note"),
    kind: str = typer.Option("note", "--kind", help="status | progress | open_question | feedback | decision | note"),
    by: str = typer.Option("", "--by", help="Who writes it"),
    ttl_days: int = typer.Option(0, "--ttl-days", help="Expire the note after this many days (default: never, for notes written by a person)"),
) -> None:
    """Write a working-memory note that agents can recall in later chats (context only, never evidence)."""
    from src.ingestion.agent_memory import add_memory

    out = _run_cli(add_memory, project, title, body, kind, "human", by or None, None, None, None, ttl_days or None)
    console.print(Panel(JSON.from_data(out), title=f"Memory saved: {out['slug']}"))


@app.command("memory")
def cmd_memory(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    kind: str = typer.Option("", "--kind", help="Only this kind of note"),
    archived: bool = typer.Option(False, "--archived", help="Include archived notes"),
) -> None:
    """List the working-memory notes (what is going on, what is open)."""
    from src.ingestion.agent_memory import list_memory

    rows = _run_cli(list_memory, project, kind or None, archived)
    console.print(Panel(JSON.from_data(rows), title=f"Agent memory ({len(rows)})"))


@app.command("memory-review")
def cmd_memory_review(project: str = typer.Option(..., "--project", "-p", help="Project slug")) -> None:
    """The review queue: notes written by agents that no later session sees until a person approves them."""
    from src.ingestion.memory_hygiene import review_queue

    rows = _run_cli(review_queue, project)
    console.print(Panel(JSON.from_data(rows), title=f"Agent notes waiting for review ({len(rows)})"))


@app.command("memory-approve")
def cmd_memory_approve(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    slug: str = typer.Option(..., "--slug", help="Note slug (see `memory-review`)"),
    by: str = typer.Option(..., "--by", help="Name of the person approving"),
    reject: bool = typer.Option(False, "--reject", help="Reject (archive) the note instead"),
    reason: str = typer.Option("", "--reason", help="Why it was rejected"),
) -> None:
    """Approve (or reject) a pending agent note. Approved notes are recalled, injected and mirrored to the wiki until they expire."""
    from src.ingestion.memory_hygiene import approve_memory, reject_memory

    out = _run_cli(reject_memory, project, slug, by, reason) if reject else _run_cli(approve_memory, project, slug, by)
    console.print(Panel(JSON.from_data(out), title=f"Memory note {out['review_status']}"))


@app.command("memory-sweep")
def cmd_memory_sweep(project: str = typer.Option(..., "--project", "-p", help="Project slug")) -> None:
    """Archive expired notes and agent status/progress notes written against an older snapshot (also runs after every ingest)."""
    from src.ingestion.memory_hygiene import sweep_memory

    console.print(Panel(JSON.from_data(_run_cli(sweep_memory, project)), title="Memory sweep"))


@app.command("memory-forget")
def cmd_memory_forget(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    slug: str = typer.Option(..., "--slug", help="Note slug (see `memory`)"),
    by: str = typer.Option(..., "--by", help="Name of the person archiving it"),
) -> None:
    """Archive a note (human-only). Agents can not delete notes."""
    from src.ingestion.agent_memory import forget_memory

    out = _run_cli(forget_memory, project, slug, by)
    console.print(Panel(JSON.from_data(out), title="Memory archived"))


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


@app.command("testgen-context")
def cmd_testgen_context(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    task: str = typer.Option("", "--task", help="Task mode: the task description"),
    url: str = typer.Option("", "--url", help="Site under test (staging URL)"),
    from_sha: str = typer.Option("", "--from", help="Change mode: old commit"),
    to_sha: str = typer.Option("", "--to", help="Change mode: new commit"),
    patch: Optional[Path] = typer.Option(None, "--patch", help="Change mode: a unified diff file instead of two commits (its '-' side must be the KB commit)"),
    pr_title: str = typer.Option("", "--pr-title", help="Change mode: PR title"),
    pr_body: str = typer.Option("", "--pr-body", help="Change mode: PR body"),
    run_id: str = typer.Option("", "--run-id", help="Run folder name (default: time + task)"),
    out: Optional[Path] = typer.Option(None, "--out", help="Base folder for runs (default DATA_DIR/testgen)"),
    provider: Optional[str] = typer.Option(None, "--provider", help="LLM provider override (task mode)"),
    model: Optional[str] = typer.Option(None, "--model", help="LLM model override (task mode)"),
    theme: str = typer.Option("", "--theme", help="Live storefront theme, e.g. Mgs/unero (default: testgen.yaml)"),
) -> None:
    """Test generation, stage 1 (Context): requirements with code citations -> requirements.json. Task mode (--task) or change mode (--from/--to or --patch)."""
    from src.qa_gen.agentic.context_stage import run_change_context, run_task_context

    if bool(task) == bool(from_sha or to_sha or patch):
        console.print("[red]Give either --task (task mode) or --from/--to or --patch (change mode).[/red]")
        raise typer.Exit(2)
    if task:
        res = run_task_context(project, task, url or None, run_id or None, out, provider, model, theme or None)
    else:
        res = run_change_context(project, from_sha or None, to_sha or None,
                                 patch.read_text(encoding="utf-8") if patch else None, pr_title, pr_body, url or None,
                                 run_id or None, out, theme or None)
    b = res["brief"]
    v = b.validation
    console.print(Panel(JSON.from_data({
        "requirements_json": res["path"],
        "requirements": [{"id": r.id, "status": r.status, "text": r.text, "citations": len(r.code), "pages": r.pages} for r in b.requirements],
        "not_ui_testable": [n.item for n in b.not_ui_testable],
        "done_when": b.done_when,
        "checks_ok": v.get("ok"),
        "citations_dropped": len(v.get("citations_dropped") or []),
        "urls_needing_attention": v.get("urls_needing_attention"),
    }), title=f"Context stage: {b.project} ({b.mode})"))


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
            f"[dim]Commands: /mode <auto|single|team|teach>  /provider <name>  /project <slug>  /projects  /status  /save [title]  /remember <note>  /memory  /clear  /exit[/dim]",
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
        if low == "/save" or low.startswith("/save "):
            from src.ingestion.saved_concepts import propose_concept

            last = session.history[-1] if session.history else None
            if not last:
                console.print("[yellow]Nothing to save yet: ask a question first.[/yellow]")
                continue
            try:
                out = propose_concept(
                    session.project_id, session.session_id, int(last["turn_no"]),
                    title=user_input[5:].strip() or None,
                )
                console.print(Panel(JSON.from_data(out), title="Concept proposed (not in the wiki until a person approves it)"))
                console.print(f"[dim]Next: qa_kb.py review-concept -p {session.project_id} --slug {out['slug']}[/dim]")
            except (KeyError, ValueError) as exc:
                console.print(f"[red]{exc}[/red]")
            continue
        if low.startswith("/remember "):
            from src.ingestion.agent_memory import add_memory

            text = user_input.split(None, 1)[1].strip()
            try:
                out = add_memory(session.project_id, text[:80], text, "note", "human", None, session.session_id)
                console.print(f"[green]Remembered `{out['slug']}`. Agents can recall it in later chats.[/green]")
            except (KeyError, ValueError) as exc:
                console.print(f"[red]{exc}[/red]")
            continue
        if low == "/memory":
            from src.ingestion.agent_memory import list_memory

            console.print(Panel(JSON.from_data(list_memory(session.project_id)), title=f"Agent memory: {session.project_id}"))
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
