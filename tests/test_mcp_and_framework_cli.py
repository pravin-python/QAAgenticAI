from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from src.frameworks import pack as pk
from src.frameworks.registry import pack_dir
from src.frameworks.snapshots import SnapshotStore
from tests.test_framework_pack import PAGE_HTML, PAGE_URL, SEED, _draft_json, fake_fetcher

ROOT = Path(__file__).resolve().parents[1]


def test_mcp_server_exposes_only_read_tools():
    from mcp_servers.knowledge_mcp.server import server

    tools = asyncio.run(server.list_tools())
    names = {t.name for t in tools}
    assert names == {"list_projects", "search", "read_source", "graph", "query_facts", "framework_pack_status"}
    manifest = json.loads((ROOT / "mcp_servers/knowledge_mcp/tools.json").read_text(encoding="utf-8"))
    assert {t["name"] for t in manifest["tools"]} == names and manifest["access"] == "read-only"


def test_project_mcp_and_plugin_config_point_at_real_files():
    mcp = json.loads((ROOT / ".mcp.json").read_text(encoding="utf-8"))
    entry = mcp["mcpServers"]["qa-agentic-knowledge"]
    # one config for Linux, macOS and Windows: node runs a launcher that picks the venv interpreter for the platform
    assert entry["command"] == "node" and entry["args"] == ["mcp_servers/launch_knowledge_mcp.mjs"]
    launcher = (ROOT / entry["args"][0]).read_text(encoding="utf-8")
    assert "mcp_servers.knowledge_mcp.server" in launcher and "Scripts" in launcher and "bin" in launcher
    assert (ROOT / "src/skill/deep-research/SKILL.md").is_file()  # the skill the Framework Knowledge Agent loads
    plugin_file = ROOT / ".claude-plugin/plugin.json"
    if plugin_file.is_file():  # not tracked in git: present only where the plugin was set up
        plugin = json.loads(plugin_file.read_text(encoding="utf-8"))
        assert (ROOT / plugin["skills"]).is_dir() and (ROOT / plugin["mcpServers"]).is_file()
    if (ROOT / ".claude/skills").is_dir():  # not tracked in git either
        assert (ROOT / ".claude/skills/qa-kb-framework/SKILL.md").is_file()


def _make_pack(kb_env):
    store = SnapshotStore(kb_env.resolved_data_dir / "pages", SEED, fetcher=fake_fetcher({PAGE_URL: PAGE_HTML}))
    store.fetch(PAGE_URL)
    draft, _ = pk.parse_draft(json.dumps(_draft_json()))
    pdir = pack_dir("magento2", "2.4", kb_env)
    pk.write_pack(pdir, "magento2", "2.4", draft, pk.verify_draft(draft, store), store)
    return pdir, store


def test_reverify_drops_approval_when_the_stored_page_no_longer_supports_the_rule(kb_env):
    pdir, store = _make_pack(kb_env)
    pk.approve_rule(pdir, "magento2-cust-001", "Asha")
    assert pk.reverify_rules(pdir, store).ok and len(pk.active_rules(pdir)) == 1
    # the stored page is replaced by one that no longer contains the sentence
    (store.pages_dir / store.snapshots()[0].path).write_text("The docs changed.", encoding="utf-8")
    report = pk.reverify_rules(pdir, store)
    assert not report.ok and pk.active_rules(pdir) == []


def test_cli_approve_requires_a_name_and_status_lists_rules(kb_env):
    from src.cli import app

    pdir, _ = _make_pack(kb_env)
    runner = CliRunner()
    res = runner.invoke(app, ["framework-approve", "magento2", "2.4", "magento2-cust-001"])
    assert res.exit_code != 0  # --by is required
    res = runner.invoke(app, ["framework-approve", "magento2", "2.4", "magento2-cust-001", "--by", "Asha"])
    assert res.exit_code == 0 and len(pk.active_rules(pdir)) == 1
    res = runner.invoke(app, ["framework-approve", "magento2", "2.4", "missing", "--by", "Asha"])
    assert res.exit_code == 1
    res = runner.invoke(app, ["framework-status", "-f", "magento2", "-v", "2.4"])
    assert res.exit_code == 0 and "magento2-cust-001" in res.output
    res = runner.invoke(app, ["framework-research", "-f", "no-such-framework"])
    assert res.exit_code != 0
