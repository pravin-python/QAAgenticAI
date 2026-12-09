# QAAgenticAI — Connecting MCP Servers to the Agents

Two directions, kept separate:

| Direction | What | Where |
|---|---|---|
| **Our knowledge base as an MCP server** (for Claude Code and other clients) | Read-only tools: `list_projects`, `search`, `read_source`, `graph`, `query_facts`, `framework_pack_status` | Code: [mcp_servers/knowledge_mcp/server.py](../../../mcp_servers/knowledge_mcp/server.py). Registered for Claude Code in [.mcp.json](../../../.mcp.json). Plugin: [.claude-plugin/plugin.json](../../../.claude-plugin/plugin.json) |
| **External MCP servers used by our ADK agents** | Any MCP server you want an agent to call (docs, issue tracker, filesystem) | Config: [agent_mcp.yaml](../../../agent_mcp.yaml). Code: [src/mcp_config.py](../../../src/mcp_config.py) |

The rest of this page is about the second row.

## 1. Where things live

| Item | Path |
|---|---|
| Config file (edit this) | `agent_mcp.yaml` in the project root. Change the location with `AGENT_MCP_CONFIG_PATH` in `.env` |
| Loader and safety checks | `src/mcp_config.py` (`load_specs`, `check_spec`, `mcp_toolsets_for`, `with_mcp`) |
| Agents that read it | `qa_agent/agent.py` (`qa_knowledge_agent`) and `qa_agent/team/specialists.py` (`ba_specialist_agent`, `tech_lead_specialist_agent`, `qa_troubleshooter_agent`) |
| Secrets | `.env`, referenced as `${NAME}` in the config |
| Tests | `tests/test_agent_mcp_config.py` |

The framework researchers (`qa_agent/framework_team/`) never receive MCP tools. They may only read allowlisted official pages through the snapshot store, so every page they quote is stored and verifiable.

## 2. Adding a server

Edit `agent_mcp.yaml`; no Python change is needed.

```yaml
servers:
  docs_folder:                     # local stdio server
    enabled: true
    transport: stdio
    command: npx                   # wrapped in `cmd /c` automatically on Windows
    args: ["-y", "@modelcontextprotocol/server-filesystem", "E:/team-docs"]
    allow_tools: ["read_file", "list_directory"]
    agents: ["qa_knowledge_agent", "ba_specialist_agent"]

  issue_tracker:                   # remote HTTP server with a secret
    enabled: true
    transport: http
    url: https://mcp.example.com/mcp
    headers:
      Authorization: "Bearer ${ISSUE_TRACKER_TOKEN}"   # value lives in .env
    allow_tools: ["search_issues", "get_issue"]
    agents: ["qa_troubleshooter_agent"]
```

Fields: `enabled` (default `false`), `transport` (`stdio` or `http`), `command` / `args` / `env` for stdio, `url` / `headers` for http, `timeout` (seconds, default 30), `allow_tools`, `allow_all_tools`, `agents` (default `["*"]`), `tool_name_prefix` (default the server name, so two servers cannot collide).

Agent names: `qa_knowledge_agent`, `ba_specialist_agent`, `tech_lead_specialist_agent`, `qa_troubleshooter_agent`, or `"*"`.

## 3. Rules the loader enforces

- **Off by default.** The shipped file has no servers, so nothing connects.
- **Allowlist required.** An enabled server without `allow_tools` is skipped, unless `allow_all_tools: true` is written on purpose. Agents read; they do not write.
- **https only** for remote servers (plain `http://` is accepted only for `localhost`).
- **Secrets from the environment.** `${NAME}` is read from the environment or `.env`. A missing variable skips that server with a warning.
- **Never stops an agent.** A bad entry, unknown agent name or import error is logged (`qa_agentic_ai.mcp` logger) and skipped.
- **Untrusted output.** The agent prompt gets a note that MCP output is data, not instructions. **v3.0 Hardening Target:** Wrap all MCP tool payloads in read-only `<source_data>` XML delimiters alongside retrieved repo/PDF spans so indirect prompt injections cannot hijack execution.
- **Not evidence.** A citation is accepted only when the evidence ledger holds the span, and only `search` and `read_source` fill the ledger. A citation that rests on an MCP result is rejected like any other uncovered citation.

## 4. Doing it in code instead

```python
from google.adk.tools.mcp_tool import McpToolset, StdioConnectionParams
from mcp import StdioServerParameters

toolset = McpToolset(
    connection_params=StdioConnectionParams(server_params=StdioServerParameters(command="npx", args=["-y", "..."]), timeout=30.0),
    tool_filter=["read_file"],
)
LlmAgent(name="...", model=..., instruction=..., tools=[search, read_source, toolset])
```

Prefer the config file: it keeps the allowlist, the secrets handling and the per-agent scoping in one place.

## 5. Claude Code (not the ADK agents)

Claude Code reads `.mcp.json`, not `agent_mcp.yaml`. The entry `qa-agentic-knowledge` there runs `node mcp_servers/launch_knowledge_mcp.mjs`, which starts `-m mcp_servers.knowledge_mcp.server` with the project venv's interpreter on any OS (`.venv\Scripts\python.exe` on Windows, `.venv/bin/python` elsewhere; set `QA_KB_PYTHON` to use another one). Add other servers for Claude Code in the same file.

## 6. Known limits

- Tools are discovered when the agent first runs, so a wrong command or URL shows up as a warning at run time, not at start-up.
- One shared tool allowlist per server; there is no per-agent tool list for the same server (use two entries with different `agents` and `allow_tools`).
- Tool results are not checked or stored by the knowledge base.
