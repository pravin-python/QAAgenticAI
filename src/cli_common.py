from __future__ import annotations

"""Shared Typer app and console for the CLI command modules (cli_ingest, cli_qa, cli_eval, cli_kb)."""

import typer
from dotenv import load_dotenv
from rich.console import Console

from src.config import ROOT_DIR

load_dotenv(ROOT_DIR / ".env")

app = typer.Typer(
    name="qa-kb",
    help="QAAgenticAI CLI — Tri-Store Knowledge Engine & Google ADK Multi-Agent Team",
    no_args_is_help=True,
)
console = Console()
