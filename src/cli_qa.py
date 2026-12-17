from __future__ import annotations

"""Questions, living memory and generated-test commands. Registered on the shared Typer `app` (see src/cli_common.py); `src.cli` imports this module."""

import json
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
    theme: str = typer.Option("", "--theme", help="Live storefront theme, e.g. Vendor/theme (default: testgen.yaml)"),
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
    _print_brief(res)


def _print_brief(res: dict) -> None:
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


@app.command("testgen-explore")
def cmd_testgen_explore(
    run: Path = typer.Option(..., "--run", help="Run folder of stage 1 (holds requirements.json), or that file"),
    provider: Optional[str] = typer.Option(None, "--provider", help="LLM provider override"),
    model: Optional[str] = typer.Option(None, "--model", help="LLM model override"),
) -> None:
    """Test generation, stage 2 (Explorer): from requirements.json, the page, path, elements and locators of each requirement, from the KB only (no browser) -> ui_map.json."""
    from src.qa_gen.agentic.explore_stage import run_explore

    if not (run / "requirements.json").exists() and not (run.is_file() and run.name == "requirements.json"):
        console.print(f"[red]No requirements.json in {run}. Run testgen-context first.[/red]")
        raise typer.Exit(2)
    _print_ui_map(run_explore(run, provider, model))


@app.command("testgen-probe")
def cmd_testgen_probe(
    run: Path = typer.Option(..., "--run", help="Run folder holding ui_map.json (stage 2 done)"),
    url: str = typer.Option(..., "--url", help="Site under test"),
    allow_host: Optional[list[str]] = typer.Option(None, "--allow-host", help="A host other than localhost the probe may visit (repeatable; production hosts are refused unless listed)"),
) -> None:
    """Test generation, stage 2b: open the live pages of ui_map.json once (read-only) and record which targets are hidden when the page loads and what opens them -> live_probe.json and `live` in ui_map.json. Run it before testgen-design."""
    from src.qa_gen.agentic.live_probe import run_probe

    d = run if run.is_dir() else run.parent
    if not (d / "ui_map.json").exists():
        console.print(f"[red]No ui_map.json in {d}. Run testgen-explore first.[/red]")
        raise typer.Exit(2)
    try:
        res = run_probe(d, url, tuple(allow_host or ()))
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(2)
    console.print(Panel(JSON.from_data(res), title="Live probe (read-only page visits)"))


def _print_ui_map(res: dict) -> None:
    m = res["ui_map"]
    v = m.validation
    console.print(Panel(JSON.from_data({
        "ui_map_json": res["path"],
        "targets": [{"id": t.id, "for": t.requirement_ids, "page": t.page, "kind": t.kind, "locator": t.locator,
                     "basis": t.locator_basis, "shown_when": t.shown_when[:2]} for t in m.targets],
        "unmapped": [u.model_dump() for u in m.unmapped],
        "done_when": m.done_when,
        "checks_ok": v.get("ok"),
        "basis_counts": v.get("basis_counts"),
        "locators_fixed_by_code": len(v.get("locators_promoted") or []) + len(v.get("locators_scoped") or []),
    }), title=f"Explorer stage: {m.project}"))


def _print_cases(res: dict, title: str) -> None:
    cs = res["cases"]
    console.print(Panel(JSON.from_data({
        **res["paths"],
        "cases": [{"id": c.id, "status": c.review.get("status"), "type": c.type, "for": c.requirement_ids, "title": c.title,
                   "gate_problems": len(c.review.get("gate_problems") or []),
                   "judge": (c.review.get("judge") or {}).get("verdict")} for c in cs.cases],
        "coverage_approved": cs.coverage,
        "not_covered": [n.model_dump() for n in cs.not_covered],
        "done_when": cs.done_when,
        "rounds": [{"round": r.get("round"), "issues": len(r.get("issues") or [])} for r in (cs.stage.get("rounds") or [])],
        "stopped": cs.stage.get("failed") or cs.stage.get("stopped_early"),
    }), title=title))


@app.command("testgen-design")
def cmd_testgen_design(
    run: Path = typer.Option(..., "--run", help="Run folder holding requirements.json and ui_map.json"),
    test_data: Optional[Path] = typer.Option(None, "--test-data", help="YAML with `data:` (values) and `secrets:` (only the names are used)"),
    provider: Optional[str] = typer.Option(None, "--provider", help="Designer LLM provider override"),
    model: Optional[str] = typer.Option(None, "--model", help="Designer LLM model override"),
    judge_provider: Optional[str] = typer.Option(None, "--judge-provider", help="Judge provider (default QA_JUDGE_PROVIDER, else the designer's)"),
    judge_model: Optional[str] = typer.Option(None, "--judge-model", help="Judge model (default QA_JUDGE_MODEL, else another model of the provider's llm.models list, not the fast one)"),
    no_judge: bool = typer.Option(False, "--no-judge", help="Code gates only, no AI judge"),
) -> None:
    """Test generation, stages 3-4 (Designer + Judge): test cases with cited expected results, checked by code gates and a fresh-context judge, at most 2 revision rounds -> cases.json (for the next agent, with the judge's report under `judge`) and cases.md (for people). A CSV on request: testgen-export."""
    from src.qa_gen.agentic.design_stage import run_design

    d = run if run.is_dir() else run.parent
    if not (d / "requirements.json").exists() or not (d / "ui_map.json").exists():
        console.print(f"[red]{d} needs requirements.json and ui_map.json. Run testgen-context and testgen-explore first.[/red]")
        raise typer.Exit(2)
    _print_cases(run_design(d, test_data, provider, model, judge_provider, judge_model, use_judge=not no_judge),
                 "Designer + Judge stage")


@app.command("testgen-judge")
def cmd_testgen_judge(
    run: Path = typer.Option(..., "--run", help="Run folder holding cases.json"),
    test_data: Optional[Path] = typer.Option(None, "--test-data", help="Test data YAML (default: the names stored in cases.json)"),
    judge_provider: Optional[str] = typer.Option(None, "--judge-provider", help="Judge provider"),
    judge_model: Optional[str] = typer.Option(None, "--judge-model", help="Judge model"),
    no_judge: bool = typer.Option(False, "--no-judge", help="Code gates only"),
    fresh: bool = typer.Option(False, "--fresh", help="Judge every case again (default: cases unchanged since the last judgement by the same judge model keep their verdict)"),
) -> None:
    """Test generation, stage 4 again on an existing cases.json (after edits, or with another judge model): code gates + judge, no designer. The judge reads only the cases changed since its last judgement (cases.json `judge`; judge.json of an older run folder)."""
    from src.qa_gen.agentic.design_stage import run_judge

    d = run if run.is_dir() else run.parent
    if not (d / "cases.json").exists():
        console.print(f"[red]No cases.json in {d}. Run testgen-design first.[/red]")
        raise typer.Exit(2)
    res = run_judge(d, test_data, judge_provider, judge_model, use_judge=not no_judge, fresh=fresh)
    _print_cases(res, "Judge stage (re-run)")
    moved = (res["cases"].stage or {}).get("ui_map_changed_since_design")
    if moved:
        console.print("[yellow]ui_map.json changed since these cases were designed: the expected-result facts were harvested "
                      "again" + (f"; cases {', '.join(moved['cases_retargeted'])} name targets whose locator changed (a re-explore "
                                 "renumbers targets): run testgen-design again" if moved.get("cases_retargeted") else "")
                      + ".[/yellow]")


@app.command("testgen-export")
def cmd_testgen_export(
    run: Path = typer.Option(..., "--run", help="Run folder holding cases.json"),
    format: str = typer.Option("csv", "--format", "-f", help="csv | md"),
    out: Optional[Path] = typer.Option(None, "--out", help="Write to this file (default: print to the terminal; nothing is written)"),
) -> None:
    """Export the test cases of a run as CSV or Markdown, on request. A run itself writes only cases.json and cases.md."""
    import sys

    from src.qa_gen.agentic.design_stage import export_cases

    d = run if run.is_dir() else run.parent
    if format not in ("csv", "md"):
        console.print(f"[red]Unknown format {format!r}: use csv or md.[/red]")
        raise typer.Exit(2)
    if not (d / "cases.json").exists():
        console.print(f"[red]No cases.json in {d}. Run testgen-design first.[/red]")
        raise typer.Exit(2)
    text = export_cases(d, format)
    if out is not None:
        out.write_text(text, encoding="utf-8")
        console.print(f"Wrote {out}")
    else:
        sys.stdout.write(text)


def _run_dir_arg(run: Path) -> Path:
    d = run if run.is_dir() else run.parent
    if not (d / "cases.json").exists():
        console.print(f"[red]No cases.json in {d}. Run testgen-design first.[/red]")
        raise typer.Exit(2)
    return d


def _exec_call(fn, *args, _broad: bool = True, **kwargs):
    """Run an executor function; a usage problem (unknown case id, refused host, missing test data file ...) is a message and exit 2.
    `_broad`: also a malformed test-data file or testgen.yaml block (ValueError) is reported that way."""
    from src.execution.browser_session import ExecutionSafetyError
    from src.qa_gen.agentic.execute_stage import ExecuteError

    try:
        return fn(*args, **kwargs)
    except (ExecuteError, ExecutionSafetyError) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(2)
    except ValueError as exc:  # a malformed test-data file or testgen.yaml block: the message names the problem
        if not _broad:
            raise
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(2)


def _print_execution(res: dict) -> None:
    c = res["counts"]
    console.print(Panel(JSON.from_data({
        "verdicts": {k: v for k, v in c.items() if v}, "failing": res["failing"],
        "cases": [{"id": x["id"], "verdict": x["verdict"], "flaky": x["flaky"] or None, "reason": x["reason"]} for x in res["cases"]],
        "missing_data": res["missing_data"] or None, "login": res["login"]["status"] if res["login"].get("profile") else None,
    }), title=f"Executor stage: {res['base_url']}"))
    console.print(f"Report (people): {res['report_path']}", soft_wrap=True)
    console.print(f"Execution (next agent): {res['execution_path']}", soft_wrap=True)
    if res["failing"]:
        console.print(f"[yellow]Failing: {', '.join(res['failing'])}[/yellow]")


@app.command("testgen-execute")
def cmd_testgen_execute(
    run: Path = typer.Option(..., "--run", help="Run folder holding cases.json"),
    url: str = typer.Option("", "--url", help="Site under test (default: testgen.yaml `execute.base_url`, else the host of cases.json)"),
    test_data: Optional[Path] = typer.Option(None, "--test-data", help="YAML with `data:` / `secrets:` (`${ENV}` references) / `auth_profiles:`"),
    auth: str = typer.Option("", "--auth", help="Name of a login profile of the test data: log in once, run the cases signed in"),
    allow_host: Optional[list[str]] = typer.Option(None, "--allow-host", help="A host other than localhost the run may use (repeatable; production hosts are refused unless listed)"),
    allow_writes: bool = typer.Option(False, "--allow-writes", help="Also run cases that write data (test environments only)"),
    only: str = typer.Option("", "--only", help="Comma-separated case ids (default: all approved cases)"),
    headed: bool = typer.Option(False, "--headed", help="Show the browser"),
    fresh_login: bool = typer.Option(False, "--fresh-login", help="Log in again even when a recent saved session exists"),
    project: str = typer.Option("", "--project", "-p", help="Project slug for testgen.yaml settings (default: the one in cases.json)"),
) -> None:
    """Test generation, stages 5-6: run the approved cases on the site and give every case a verdict (pass, fail_app_bug, fail_test_defect, fail_needs_review, blocked, skipped) -> execution.json (for the next agent) and report.md (for people). An AI executor drives the site through Playwright MCP, one fresh browser per case; code re-checks each of its claims against the saved evidence. No Playwright spec is generated. Failing tests do not make the command fail; usage errors do."""
    from src.qa_gen.agentic.execute_stage import run_execute

    d = _run_dir_arg(run)
    _print_execution(_exec_call(run_execute, d, base_url=url or None, test_data=test_data, auth=auth or None,
                                allow_hosts=tuple(allow_host or ()), allow_writes=allow_writes,
                                only=[o.strip() for o in only.split(",") if o.strip()] or None, headed=headed,
                                fresh_login=fresh_login, project=project or None))


@app.command("testgen-report")
def cmd_testgen_report(
    run: Path = typer.Option(..., "--run", help="Run folder holding cases.json and execution.json"),
) -> None:
    """Write report.md again from execution.json (for example after editing it); runs nothing."""
    from src.qa_gen.agentic.design_stage import load_cases
    from src.qa_gen.agentic.report import render_report

    d = _run_dir_arg(run)
    if not (d / "execution.json").exists():
        console.print(f"[red]No execution.json in {d}. Run testgen-execute first.[/red]")
        raise typer.Exit(2)
    from src.qa_gen.agentic.report import stale_cases

    execution = json.loads((d / "execution.json").read_text(encoding="utf-8"))
    cs = load_cases(d)
    (d / "report.md").write_text(render_report(cs, execution), encoding="utf-8")
    console.print(f"Wrote {d / 'report.md'}")
    stale = stale_cases(cs, execution)
    if stale:
        console.print(f"[yellow]{len(stale)} case(s) changed in cases.json after execution.json was written "
                      f"({', '.join(sorted(stale))}): the report marks them stale. Run testgen-execute again.[/yellow]")


def _ask_lines(label: str, optional: bool = False) -> str:
    """Several lines from the terminal; an empty line ends the answer. `optional`: an empty first line means no answer."""
    hint = "one or more lines, then Enter on an empty line" + ("; Enter alone to skip" if optional else "")
    console.print(f"[bold]{label}[/bold] [dim]({hint})[/dim]")
    lines = []
    while True:
        try:
            line = input("> ")
        except EOFError:
            break
        if not line.strip():
            if lines or optional:
                break
            continue
        lines.append(line.rstrip())
    return "\n".join(lines).strip()


@app.command("testgen")
def cmd_testgen(
    url: str = typer.Option("", "--url", help="Site under test (asked when missing)"),
    task: str = typer.Option("", "--task", help="What to test (asked when missing)"),
    expected: Optional[str] = typer.Option(None, "--expected", help="The behaviour you expect (asked when missing; '' for none)"),
    project: str = typer.Option("", "--project", "-p", help="Project slug (default: the project whose testgen.yaml `sites` lists the URL, else asked)"),
    test_data: Optional[Path] = typer.Option(None, "--test-data", help="YAML with `data:` (values) and `secrets:` (only the names are used)"),
    run_id: str = typer.Option("", "--run-id", help="Run folder name (default: time + task)"),
    out: Optional[Path] = typer.Option(None, "--out", help="Base folder for runs (default DATA_DIR/testgen)"),
    provider: Optional[str] = typer.Option(None, "--provider", help="LLM provider override"),
    model: Optional[str] = typer.Option(None, "--model", help="LLM model override"),
    judge_provider: Optional[str] = typer.Option(None, "--judge-provider", help="Judge provider"),
    judge_model: Optional[str] = typer.Option(None, "--judge-model", help="Judge model"),
    no_judge: bool = typer.Option(False, "--no-judge", help="Code gates only, no AI judge"),
    theme: str = typer.Option("", "--theme", help="Live storefront theme, e.g. Vendor/theme (default: testgen.yaml)"),
    execute: bool = typer.Option(True, "--execute/--no-execute", help="Run the approved cases on the site after design (stage 5: the browser run, verdicts, execution.json, report.md). Default: yes. Pass --no-execute to stop after cases.json."),
    allow_host: Optional[list[str]] = typer.Option(None, "--allow-host", help="A host other than localhost the run may use (repeatable; production hosts are refused unless listed)"),
    auth: str = typer.Option("", "--auth", help="Name of a login profile in the test-data file"),
    probe: bool = typer.Option(True, "--probe/--no-probe", help="Check the UI map on the live site before design (read-only page visits; also with --no-execute). Default: yes."),
    thorough: bool = typer.Option(False, "--thorough", help="Generate the full thorough suite (accessibility, boundaries, keyboard and minor UI cases) instead of main flows only."),
) -> None:
    """Test generation from a task, all 6 stages in one go: asks for the URL, the task and the expected behaviour, then
    Context -> Explorer -> Designer + Judge -> Executor -> cases.md, execution.json and report.md.
    Pass --no-execute to stop after stage 4 (cases.json only; the site is only read by the live probe, --no-probe skips it)."""
    from src.qa_gen.agentic.pipeline import check_url, run_task_pipeline, stage_stop_reason
    from src.qa_gen.agentic.themes import project_for_url

    while True:
        url = url or typer.prompt("Site URL")
        try:
            url = check_url(url)
            break
        except ValueError as exc:
            console.print(f"[red]{exc}[/red]")
            url = ""
    known = [p["project_id"] for p in tool_list_projects().get("projects", [])]
    if not known:  # no answer could leave the prompt below
        console.print("[red]No ingested projects in the knowledge base. Ingest a project first.[/red]")
        raise typer.Exit(2)
    project = project or project_for_url(url) or ""
    while project not in known:
        if project:
            console.print(f"[red]Unknown project {project!r}.[/red]")
        project = typer.prompt(f"Project ({', '.join(known)})", default=known[0] if len(known) == 1 else "")
    task = task.strip() or _ask_lines("Task: what should be tested?")
    while not task:
        task = _ask_lines("Task: what should be tested?")
    if expected is None:
        expected = _ask_lines("Expected behaviour: what should happen?", optional=True)
    if auth and not execute:
        console.print("[red]--auth needs --execute.[/red]")
        raise typer.Exit(2)
    console.print(Panel(JSON.from_data({"project": project, "url": url, "task": task, "expected": expected or None,
                                        **({"execute": True, "auth": auth or None} if execute else {})}),
                        title="Test generation: stages 1-5" if execute else "Test generation: stages 1-4"))

    # stage_logger already prints start/completion banners with timing and tokens.
    # The report() callback adds the structured output panel after each stage.
    stages = {"context": _print_brief, "explore": _print_ui_map,
              "design": lambda r: _print_cases(r, "Designer + Judge stage"),
              "execute": _print_execution,
              "probe": lambda r: console.print(Panel(JSON.from_data(r), title="Live probe (read-only page visits)"))}

    def report(stage: str, res: dict) -> None:
        stages[stage](res)

    extra = {"execute": True, "auth": auth or None} if execute else {}
    extra.update(allow_hosts=tuple(allow_host or ()), probe=probe, thorough=thorough)
    res = _exec_call(run_task_pipeline, project, url, task, expected or "", run_id=run_id or None, out_base=out,
                     test_data=test_data, provider_name=provider, model_name=model, judge_provider=judge_provider,
                     judge_model=judge_model, use_judge=not no_judge, theme=theme or None, report=report, _broad=False, **extra)
    if res.get("stopped_after") == "design":
        console.print(f"[red]Not executed: {res.get('stop_reason')}. Test cases: {Path(res['run_dir']) / 'cases.md'}[/red]")
        raise typer.Exit(1)
    if res.get("stopped_after"):
        console.print(f"[red]Stopped after the {res['stopped_after']} stage: {res.get('stop_reason')}. No test cases were "
                      f"written. Run folder: {res['run_dir']}[/red]")
        raise typer.Exit(1)
    run_dir = Path(res["run_dir"])
    console.print(f"\n[bold green]Done.[/bold green]  Run folder: [cyan]{run_dir}[/cyan]")
    console.print(f"  Cases (people):     {run_dir / 'cases.md'}")
    console.print(f"  Cases (next agent): {run_dir / 'cases.json'}")
    if execute:
        console.print(f"  Report (people):    {run_dir / 'report.md'}")
        console.print(f"  Execution (agent):  {run_dir / 'execution.json'}")


@app.command("testgen-catalogue")
def cmd_testgen_catalogue(
    area: str = typer.Option("", "--area", "-a", help="Page / functionality to test: cart, homepage, search ... (see --list)"),
    url: str = typer.Option("", "--url", help="The site (its base URL) or the page itself"),
    page: str = typer.Option("", "--page", help="Page path or URL (default: the area's page in catalogues/areas.yaml)"),
    project: str = typer.Option("", "--project", "-p", help="Project slug (default: the project whose testgen.yaml `sites` lists the URL)"),
    catalogue: Optional[list[str]] = typer.Option(None, "--catalogue", help="Catalogue name (repeatable; default: magento and universal)"),
    items: str = typer.Option("", "--items", help="Comma-separated catalogue row ids to use (default: the recommended pick of the area)"),
    limit: int = typer.Option(12, "--limit", help="Catalogue rows in the default pick (no upper limit)"),
    allow_host: Optional[list[str]] = typer.Option(None, "--allow-host", help="A host other than localhost the run may visit (repeatable)"),
    allow_writes: bool = typer.Option(False, "--allow-writes", help="Also pick rows that write data (cart, compare ...): test environments only. The exploration stays read-only."),
    auth: bool = typer.Option(False, "--with-login", help="Also pick rows that need a logged-in customer (run them with testgen-execute --auth)"),
    explore_seconds: int = typer.Option(300, "--explore-seconds", help="Time limit of the live exploration (always done, read-only)"),
    fresh: bool = typer.Option(False, "--fresh", help="Ignore the page's saved cases: no retest, generate for everything picked"),
    test_data: Optional[Path] = typer.Option(None, "--test-data", help="YAML with `data:` / `secrets:` (only the names are used)"),
    list_only: bool = typer.Option(False, "--list", help="Only show the areas, or the rows of --area (picked / usable / not possible), and exit"),
    run_id: str = typer.Option("", "--run-id", help="Run folder name (default: time + catalogue + area)"),
) -> None:
    """Catalogue mode: generate test cases for ONE page / functionality from the general QA catalogues (catalogues/*.yaml) AND
    from what the live page does (always explored first, read-only, through Playwright MCP), with the KB code of that area.
    No AI judge: code gates check the cases and you decide. When the page was tested before (cases you approved or rejected
    are saved per page), this is a retest: the approved cases run again automatically, rejected ones never, and new cases
    are generated only for what changed (live behaviour, code, catalogue rows not decided before). Stops after the cases: approve or reject them with testgen-review (or the UI page "Catalogue"), then run the approved ones with testgen-execute."""
    from src.qa_gen.agentic import catalogue as cat

    areas = cat.load_areas()
    cats = list(catalogue or cat.DEFAULT_CATALOGUES)
    if list_only and not area:
        for a in areas.values():
            console.print(f"[bold]{a.id}[/bold]  {a.label}  [dim]{a.path or '(give the page URL)'}[/dim]")
        return
    if area not in areas:
        console.print(f"[red]Give --area, one of: {', '.join(areas)}[/red]")
        raise typer.Exit(2)
    try:
        sel = cat.select_items(area, catalogues=cats, allow_writes=allow_writes, have=cat.run_has(allow_writes=allow_writes, auth=auth),
                               include=[x for x in items.split(",") if x.strip()] or None, limit=limit)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(2)
    chosen = {it.id for it in sel["chosen"]}
    console.print(f"[bold]{areas[area].label}[/bold]: {len(sel['chosen'])} row(s) picked, {len(sel['usable'])} usable, "
                  f"{len(sel['skipped'])} not possible here")
    for it in sel["usable"]:
        console.print(f"  {'[green]✔[/green]' if it.id in chosen else ' '} {it.id:<15} {it.priority:<6} {it.name}")
    if list_only:
        for s in sel["skipped"]:
            console.print(f"  [dim]✖ {s['id']:<15} {s['name']}: {s['reason']}[/dim]")
        return
    from src.qa_gen.agentic.pipeline import check_url
    from src.qa_gen.agentic.themes import project_for_url

    url = url or typer.prompt("Site URL")
    try:
        url = check_url(url)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(2)
    known = [p["project_id"] for p in tool_list_projects().get("projects", [])]
    project = project or project_for_url(url) or ""
    if project not in known:
        console.print(f"[red]Unknown project {project!r}; pass --project ({', '.join(known)}).[/red]")
        raise typer.Exit(2)

    def report(stage: str, res: dict) -> None:
        if stage == "previous":
            console.print(Panel(JSON.from_data({k: res.get(k) for k in ("cases", "counts", "rejected_not_run")}
                                               | {"sources": [{k: r.get(k) for k in ("run", "cases", "counts", "left_out", "error") if r.get(k)}
                                                              for r in res.get("sources") or []]}),
                                title="Previous cases (approved before; rejected ones are not run)"))
        elif stage == "code_changes":
            console.print(Panel(JSON.from_data({k: v for k, v in res.items() if k != "changes"}
                                               | {"changes": [f"{c['id']}: {c['text']}" for c in res.get("changes") or []]}),
                                title="Code changed since the saved cases (reaching this page)"))
        elif stage == "live_explore":
            console.print(Panel(JSON.from_data(res), title="Live explore (Playwright MCP, read-only)"))
        elif stage == "design":
            _print_cases(res, "Design (code checks, no AI review)")
        elif stage == "context":
            _print_brief(res)
        elif stage == "explore":
            _print_ui_map(res)
        elif stage == "probe":
            console.print(Panel(JSON.from_data(res), title="Live probe (read-only page visits)"))

    res = _exec_call(cat.run_catalogue, project, url, area, page=page, catalogues=cats,
                     include=[x for x in items.split(",") if x.strip()] or None, limit=limit, allow_hosts=tuple(allow_host or ()),
                     allow_writes=allow_writes, auth=auth, explore_seconds=explore_seconds, test_data=test_data,
                     report=report, run_id=run_id or None, fresh=fresh)
    run_dir = Path(res["run_dir"])
    if res.get("nothing_new"):
        prev = (res.get("catalogue") or {}).get("previous") or {}
        console.print(f"\n[bold green]Nothing changed on this page[/bold green]: no new case to generate. "
                      f"{prev.get('cases', 0)} saved case(s) ran again: {prev.get('counts') or {}}. Run folder: [cyan]{run_dir}[/cyan]")
        return
    if res.get("stopped_after"):
        console.print(f"[red]Stopped after {res['stopped_after']}: {res.get('stop_reason')}. Run folder: {run_dir}[/red]")
        raise typer.Exit(1)
    links = (res.get("catalogue") or {}).get("links") or {}
    console.print(f"\n[bold green]Cases generated.[/bold green] Run folder: [cyan]{run_dir}[/cyan]  (cases.md, catalogue.json)")
    if links.get("not_kept"):
        console.print(f"[yellow]Not kept as a requirement: {', '.join(links['not_kept'])}[/yellow]")
    console.print(f"Next: qa_kb.py testgen-review --run {run_dir} --approve C1,C2 --reject C3   then   "
                  f"qa_kb.py testgen-execute --run {run_dir}{''.join(f' --allow-host {h}' for h in allow_host or ())}")


@app.command("testgen-review")
def cmd_testgen_review(
    run: Path = typer.Option(..., "--run", help="Run folder holding cases.json"),
    approve: str = typer.Option("", "--approve", help="Comma-separated case ids to approve ('all': every case that can be approved)"),
    reject: str = typer.Option("", "--reject", help="Comma-separated case ids to reject"),
    reset: str = typer.Option("", "--reset", help="Comma-separated case ids: back to the automatic status"),
    note: str = typer.Option("", "--note", help="Why (kept with the decision)"),
) -> None:
    """Your decision on the generated cases: approve or reject each one. Only approved cases are executed (testgen-execute).
    Without options it lists the cases with their status."""
    from src.qa_gen.agentic.design_stage import load_cases
    from src.qa_gen.agentic.user_review import apply_decisions, parse_ids, statuses

    d = _run_dir_arg(run)
    decisions: dict = {}
    if approve.strip().lower() == "all":
        decisions.update({r["id"]: "approve" for r in statuses(load_cases(d)) if r["approvable"]})
    else:
        decisions.update({i: "approve" for i in parse_ids(approve)})
    decisions.update({i: "reject" for i in parse_ids(reject)})
    decisions.update({i: "reset" for i in parse_ids(reset)})
    if decisions:
        out = apply_decisions(d, decisions, note=note)
        rows = out["statuses"]
        for cid, why in out["refused"].items():
            console.print(f"[yellow]{cid} not approved: {why}[/yellow]")
        if out["unknown"]:
            console.print(f"[red]Unknown case id(s): {', '.join(out['unknown'])}[/red]")
        if out.get("suite"):
            console.print(f"Saved for this page: {out['suite']['approved']} approved case(s) (run again on every retest), "
                          f"{out['suite']['rejected']} rejected (never run).")
    else:
        rows = statuses(load_cases(d))
    for r in rows:
        mark = {"approved": "[green]approved[/green]", "rejected_by_user": "[red]rejected by you[/red]"}.get(r["status"], r["status"])
        who = " (you)" if r["user_decision"] else ""
        console.print(f"  {r['id']:<5} {mark}{who:<7} [dim]auto: {r['auto_status']}[/dim]  {r['title']}")
    n = sum(1 for r in rows if r["status"] == "approved")
    console.print(f"{n} approved case(s) will run with: qa_kb.py testgen-execute --run {d}")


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
