from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from src import mcp_config as mc

YAML = """
servers:
  docs_folder:
    enabled: true
    transport: stdio
    command: npx
    args: ["-y", "@modelcontextprotocol/server-filesystem", "E:/docs"]
    allow_tools: ["read_file"]
    agents: ["qa_knowledge_agent"]
  tracker:
    enabled: true
    transport: http
    url: https://mcp.example.com/mcp
    headers: {Authorization: "Bearer ${TRACKER_TOKEN_TEST}"}
    allow_tools: ["get_issue"]
  off_by_default:
    transport: stdio
    command: node
    allow_tools: ["x"]
  no_allowlist:
    enabled: true
    transport: stdio
    command: node
  plain_http:
    enabled: true
    transport: http
    url: http://mcp.example.com/mcp
    allow_tools: ["x"]
  bad_agent:
    enabled: true
    transport: stdio
    command: node
    allow_tools: ["x"]
    agents: ["not_an_agent"]
"""


@pytest.fixture()
def cfg(tmp_path: Path, monkeypatch) -> Path:
    p = tmp_path / "agent_mcp.yaml"
    p.write_text(YAML, encoding="utf-8")
    monkeypatch.setenv("TRACKER_TOKEN_TEST", "secret-value")
    return p


def test_shipped_config_connects_nothing():
    specs, warnings = mc.load_specs(Path(__file__).resolve().parents[1] / "agent_mcp.yaml")
    assert specs == [] and warnings == []


def test_missing_file_means_no_servers(tmp_path):
    assert mc.mcp_toolsets_for("qa_knowledge_agent", path=tmp_path / "nope.yaml") == []


def test_unsafe_or_incomplete_entries_are_reported(cfg):
    specs, _ = mc.load_specs(cfg)
    problems = {s.name: mc.check_spec(s) for s in specs}
    assert problems["docs_folder"] is None and problems["tracker"] is None and problems["off_by_default"] is None
    assert "allow_tools" in problems["no_allowlist"]
    assert "https" in problems["plain_http"]
    assert "unknown agent" in problems["bad_agent"]


def test_only_valid_enabled_servers_for_the_agent_are_attached(cfg):
    qa = mc.mcp_toolsets_for("qa_knowledge_agent", path=cfg)
    ba = mc.mcp_toolsets_for("ba_specialist_agent", path=cfg)
    assert len(qa) == 2  # docs_folder + tracker; the broken entries are skipped
    assert len(ba) == 1  # docs_folder is limited to qa_knowledge_agent; tracker is for "*"
    assert all(getattr(t, "tool_filter", None) for t in qa)


def test_secret_is_read_from_the_environment_and_a_missing_one_skips_the_server(cfg, monkeypatch):
    monkeypatch.delenv("TRACKER_TOKEN_TEST")
    assert len(mc.mcp_toolsets_for("ba_specialist_agent", path=cfg)) == 0
    with pytest.raises(mc.MissingEnv):
        mc.expand("Bearer ${TRACKER_TOKEN_TEST}", {})
    assert mc.expand("Bearer ${X}", {"X": "abc"}) == "Bearer abc"


def test_windows_npx_is_wrapped_in_cmd(cfg, monkeypatch):
    monkeypatch.setattr(mc.sys, "platform", "win32")
    ts = mc.mcp_toolsets_for("qa_knowledge_agent", path=cfg)[0]
    params = ts._connection_params.server_params
    assert params.command == "cmd" and params.args[:2] == ["/c", "npx"]


def test_with_mcp_adds_tools_and_the_untrusted_note(cfg, monkeypatch):
    settings = SimpleNamespace(agent_mcp_config_path=cfg)
    tools, instruction = mc.with_mcp("qa_knowledge_agent", ["t1"], "base", settings)
    assert tools[0] == "t1" and len(tools) == 3 and "untrusted" in instruction
    tools, instruction = mc.with_mcp("solutions_architect_synthesizer", ["t1"], "base", settings)
    assert len(tools) == 2  # only the "*" server (tracker) applies to an agent that is not named in any list
    assert mc.with_mcp("qa_knowledge_agent", ["t1"], "base", SimpleNamespace(agent_mcp_config_path=cfg.parent / "x.yaml")) == (["t1"], "base")


def test_agent_builder_uses_the_configured_servers(cfg, monkeypatch):
    from src.config import get_settings

    monkeypatch.setenv("AGENT_MCP_CONFIG_PATH", str(cfg))
    get_settings.cache_clear()
    try:
        from qa_agent.agent import build_qa_agent

        agent = build_qa_agent(provider_name="ollama", model_name="llama3")
        native = [t for t in agent.tools if getattr(t, "__module__", "").startswith("src.retrieval")]
        assert len(native) >= 5 and len(agent.tools) == len(native) + 2  # the built-in read tools plus the 2 MCP tools
        assert "External MCP tools" in agent.instruction
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
