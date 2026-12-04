#!/usr/bin/env python
"""
Simple script-based interactive Q&A loop over your QAAgenticAI Knowledge Base.

Usage:
    .\.venv\Scripts\python.exe ask_loop.py
    .\.venv\Scripts\python.exe ask_loop.py --project student-skill-swap --mode auto
"""
from __future__ import annotations

import argparse
import asyncio
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from dotenv import load_dotenv
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel

from qa_agent.chat_session import KnowledgeChatSession
from src.config import ROOT_DIR, get_settings
from src.retrieval.tools import list_projects, query_facts

load_dotenv(ROOT_DIR / ".env")
console = Console()


def main() -> None:
    settings = get_settings()
    parser = argparse.ArgumentParser(description="Interactive Q&A loop over QAAgenticAI Knowledge Base")
    parser.add_argument(
        "--project",
        "-p",
        default=settings.default_project_slug,
        help=f"Project slug (default: {settings.default_project_slug})",
    )
    parser.add_argument(
        "--mode",
        "-m",
        default="auto",
        choices=["auto", "single", "team", "teach"],
        help="Agent mode: auto | single | team | teach",
    )
    parser.add_argument(
        "--provider",
        default=None,
        help="Optional provider override (nvidia | gemini | openai | ollama)",
    )
    parser.add_argument("--model", default=None, help="Optional model name override")
    parser.add_argument(
        "--resume",
        default=None,
        help="Resume a logged chat session by id (list them with `qa_kb.py chat-sessions`); evidence is NOT reused",
    )
    args = parser.parse_args()

    if args.resume:
        try:
            session = KnowledgeChatSession.resume(
                args.resume,
                project_id=args.project if "--project" in sys.argv or "-p" in sys.argv else None,
                mode=args.mode,
                provider_name=args.provider,
                model_name=args.model,
            )
        except LookupError as exc:
            console.print(f"[red]{exc}[/red]")
            raise SystemExit(1)
        console.print(f"[green]Resumed session `{args.resume}` with {len(session.history)} earlier turn(s) (no evidence restored).[/green]")
    else:
        session = KnowledgeChatSession(
            project_id=args.project,
            mode=args.mode,
            provider_name=args.provider,
            model_name=args.model,
        )

    projects_data = list_projects().get("projects", [])
    proj_names = ", ".join(p["project_id"] for p in projects_data) or "(none)"

    console.print(
        Panel(
            f"[bold green]QAAgenticAI — Interactive Q&A Loop[/bold green]\n"
            f"Active Project : [cyan]{session.project_id}[/cyan]\n"
            f"Session ID     : [cyan]{session.session_id}[/cyan]\n"
            f"Available KBs  : [dim]{proj_names}[/dim]\n"
            f"Mode / Provider: [cyan]{session.mode}[/cyan] / [cyan]{session.provider_name or 'default (.env)'}[/cyan]\n\n"
            f"[dim]Commands: /project <slug>  /mode <auto|single|team|teach>  /provider <name>  /status  /clear  exit[/dim]",
            title="Grounded Knowledge Base Q&A",
        )
    )

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        while True:
            try:
                question = console.input(
                    f"\n[bold cyan]{session.project_id}[/bold cyan] [dim]({session.mode})[/dim] > "
                ).strip()
            except (EOFError, KeyboardInterrupt):
                console.print("\n[dim]Bye![/dim]")
                break

            if not question:
                continue

            low = question.lower()
            if low in {"exit", "quit", "/exit", "/quit"}:
                console.print("[dim]Session ended.[/dim]")
                break
            if low == "/clear":
                session.reset()
                console.print("[yellow]Conversation cleared (fresh session).[/yellow]")
                continue
            if low == "/status":
                st = query_facts(project_id=session.project_id, query_type="summary")
                console.print(Panel(str(st), title=f"Status: {session.project_id}"))
                continue
            if low.startswith("/project "):
                new_proj = question.split(None, 1)[1].strip()
                session.reset(project_id=new_proj)
                console.print(f"[green]Switched project -> `{new_proj}`[/green]")
                continue
            if low.startswith("/mode "):
                new_mode = question.split(None, 1)[1].strip().lower()
                if new_mode not in {"auto", "single", "team", "teach"}:
                    console.print("[red]Invalid mode. Choose: auto | single | team | teach[/red]")
                else:
                    session.mode = new_mode
                    console.print(f"[green]Switched mode -> `{new_mode}`[/green]")
                continue
            if low.startswith("/provider "):
                new_prov = question.split(None, 1)[1].strip().lower()
                session.provider_name = None if new_prov == "default" else new_prov
                console.print(f"[green]Switched provider -> `{session.provider_name or 'default'}`[/green]")
                continue

            with console.status(f"[bold cyan]Searching `{session.project_id}` KB & verifying citations...[/bold cyan]"):
                try:
                    res = loop.run_until_complete(session.ask_async(question))
                except Exception as exc:
                    console.print(f"[red]Error:[/red] {type(exc).__name__}: {exc}")
                    continue

            verdict = res["verdict"]
            border = "green" if res["grounded"] else ("yellow" if verdict == "abstained" else "red")
            console.print(
                Panel(
                    Markdown(res["answer"]),
                    title=f"{verdict.upper()} | mode={res['agent_mode']} | tools={len(res['tool_calls'])}",
                    border_style=border,
                )
            )
            cites = res.get("valid_citations") or []
            if cites:
                console.print("[dim]Verified Citations:[/dim] " + ", ".join(f"[cyan]{c}[/cyan]" for c in cites))
            if res.get("invalid_citations"):
                console.print("[red]Rejected Citations:[/red] " + str(res["invalid_citations"]))
    finally:
        loop.close()


if __name__ == "__main__":
    main()
