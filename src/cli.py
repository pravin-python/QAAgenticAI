from __future__ import annotations

"""QAAgenticAI command line entry point. The commands live in command-group modules that register on the shared `app`:

  cli_ingest  ingestion, snapshots, indexes, graph export
  cli_qa      search / ask / chat, living memory, generated tests, QA runs
  cli_eval    eval, tuning, smoke test, telemetry
  cli_kb      framework packs, business glossary, reconcile / gc, webhook and tracker integrations
"""

from src.cli_common import app, console  # noqa: F401  (re-exported: tests and qa_kb.py import `app` from here)
from src import cli_ingest, cli_qa, cli_eval, cli_kb  # noqa: F401,E402,I001  (importing registers the commands; the order is the --help order)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
