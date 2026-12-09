from __future__ import annotations

"""
Knowledge MCP server: read-only access to the QAAgenticAI knowledge base for any MCP client
(Claude Code, Claude Desktop, other agents).

Run (project root):   .venv\\Scripts\\python.exe -m mcp_servers.knowledge_mcp.server

Only READ tools are exposed. Approving framework rules, recording lessons or ingesting sources stay in the
CLI (`qa_kb.py`), because those are decisions for a person or for the deterministic pipeline.
"""

import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from src.retrieval import tools as kb  # noqa: E402

try:  # mcp 2.x
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server  # type: ignore

server = _Server("qa-agentic-knowledge")


@server.tool()
def list_projects() -> Dict[str, Any]:
    """List ingested projects, their active snapshot and source counts. Call first when no project_id is known."""
    return kb.list_projects()


@server.tool()
def search(project_id: str, query: str, scope: str = "all", top_k: int = 8) -> Dict[str, Any]:
    """
    Hybrid search (BM25/FTS + symbol + vector, fused and reranked) over a project's active snapshot.
    scope: all | code | brd | wiki | framework. 'framework' searches the stored official documentation of the
    project's framework. Copy a result's `citation` verbatim; only citable=true results are evidence.
    """
    return kb.search(project_id, query, scope=scope, top_k=top_k)


@server.tool()
def read_source(project_id: str, ref: str, start_line: int = 1, end_line: int = 300) -> Dict[str, Any]:
    """Read verbatim lines (`path`, pinned to the active commit; 300 lines by default, at most 600 per call) or document pages (`doc:<source_id> p.N`). Read before citing."""
    return kb.read_source(project_id, ref, start_line, end_line)


@server.tool()
def graph(project_id: str, operation: str, target: str = "", depth: int = 2) -> Dict[str, Any]:
    """
    Code graph. operation: callers | callees | affected | community_members | communities, and framework wiring:
    plugins_for | preference_for | observers_for | route_trace | template_chain | mixins_for | wiring.
    Exact lists by name prefix (use for "list all / how many"): list_events | list_observers | list_cron | list_plugins |
    list_preferences | list_routes (target = prefix such as 'checkout_' or 'Dolphin_', '' = all).
    Wiring rows are declared configuration; read the cited lines with read_source before citing.
    """
    return kb.graph(project_id, operation, target, depth)


@server.tool()
def query_facts(project_id: str, query_type: str, filter_value: str = "") -> Dict[str, Any]:
    """Exact rows for counting and listing (requirements, endpoints, files, tech stack, frameworks, outline, summary)."""
    return kb.query_facts(project_id, query_type, filter_value)


@server.tool()
def framework_pack_status(project_id: str) -> Dict[str, Any]:
    """Which framework packs apply to a project and whether each one is indexed for `search(scope='framework')`."""
    from src.frameworks.pack import load_rules, pack_meta
    from src.frameworks.pack_index import packs_for_project
    from src.frameworks.registry import pack_dir

    packs = packs_for_project(project_id)
    for p in packs:
        pdir = pack_dir(p["framework"], p["version"])
        meta = pack_meta(pdir)
        rules = load_rules(pdir) if meta else []
        p["status"] = (meta or {}).get("status", "missing")
        p["rules_total"] = len(rules)
        p["rules_active"] = sum(1 for r in rules if r.get("status") == "approved" and r.get("verified"))
    return {"project_id": project_id, "packs": packs}


def main(transport: Optional[str] = None) -> None:
    from src.config import get_settings

    cfg = get_settings()  # defaults: stdio, 127.0.0.1, 8000; a real environment variable still wins over `.env`
    chosen = (transport or os.getenv("MCP_TRANSPORT") or cfg.mcp_transport or "stdio").strip().lower()
    if chosen == "stdio":
        server.run("stdio")
        return
    host = os.getenv("MCP_HOST") or cfg.mcp_host
    port = int(os.getenv("MCP_PORT") or cfg.mcp_port)
    server.run(chosen, host=host, port=port)


if __name__ == "__main__":
    main()
