from __future__ import annotations

"""Evaluation, tuning and telemetry commands. Registered on the shared Typer `app` (see src/cli_common.py); `src.cli` imports this module."""

from pathlib import Path
from typing import Optional

from rich.json import JSON
from rich.panel import Panel
import typer

from src.cli_common import app, console
from src.config import get_settings
from src.db.schema import init_database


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
    vector_compare: bool = typer.Option(False, "--vector-compare", help="Also answer every question without the vector branch and compare (paired McNemar)"),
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
        vector_compare=vector_compare,
    )
    console.print(Panel(JSON.from_data(report), title="Evaluation Report"))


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


@app.command("tune-crag")
def cmd_tune_crag(
    project: str = typer.Option(..., "--project", "-p", help="Project slug"),
    file: Path = typer.Option(..., "--file", "-f", help="Golden questions file (JSON Lines) with answerable and near-miss questions"),
    scope: str = typer.Option("all", "--scope", "-s"),
    min_retention: float = typer.Option(0.9, "--min-retention", help="Keep at least this share of the answerable hits"),
    holdout_every: int = typer.Option(4, "--holdout-every", help="Hold out every Nth question to check overfitting (0 = none)"),
    apply: bool = typer.Option(False, "--apply", help="Write crag_threshold.json (a record) when no warning is raised; set CRAG_MIN_TOP3_SCORE yourself"),
) -> None:
    """Calibrate CRAG_MIN_TOP3_SCORE on the golden file from real cross-encoder scores. Refuses without a real reranker. Dry run unless --apply."""
    from src.eval.tune_crag import tune_crag

    out = tune_crag(project, file, scope=scope, min_retention=min_retention, holdout_every=holdout_every, apply=apply)
    out.pop("grid", None)
    console.print(Panel(JSON.from_data(out), title="CRAG threshold calibration"))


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


@app.command("token-usage")
def cmd_token_usage(
    project: Optional[str] = typer.Option(None, "--project", "-p", help="Filter by project slug (omit for all projects)"),
    days: int = typer.Option(30, "--days", "-d", help="Lookback window in days"),
) -> None:
    """Show exact/estimated input, output, and total tokens logged in `model_usage_log` per provider/model."""
    from rich.table import Table
    from src.providers.usage_tracker import summarize_model_usage

    db_url = get_settings().database_url
    init_database(db_url)
    summary = summarize_model_usage(project_id=project, days=days, database_url=db_url)
    totals = summary["totals"]
    console.print(
        f"[bold cyan]Model Usage ({summary['project_id']}, last {days}d)[/bold cyan] — "
        f"calls={totals.get('total_calls', 0)}, "
        f"input_tokens={totals.get('input_tokens', 0):,}, "
        f"output_tokens={totals.get('output_tokens', 0):,}, "
        f"total_tokens={totals.get('total_tokens', 0):,}, "
        f"errors={totals.get('error_calls', 0)}"
    )
    table = Table(title="Token Usage by Provider / Model / Operation")
    table.add_column("Provider", no_wrap=True)
    table.add_column("Model", no_wrap=True)
    table.add_column("Role", no_wrap=True)
    table.add_column("Operation", no_wrap=True)
    table.add_column("Calls", justify="right")
    table.add_column("Items", justify="right")
    table.add_column("Input Tok", justify="right")
    table.add_column("Output Tok", justify="right")
    table.add_column("Total Tok", justify="right")
    table.add_column("Avg ms", justify="right")
    for row in summary["by_model"]:
        table.add_row(
            str(row["provider"]),
            str(row["model_name"]),
            str(row["role"]),
            str(row["operation"]),
            str(row["calls"]),
            str(row["items"]),
            f"{int(row['input_tokens']):,}",
            f"{int(row['output_tokens']):,}",
            f"{int(row['total_tokens']):,}",
            f"{row.get('avg_latency_ms', 0.0):.1f}",
        )
    console.print(table)
