// Cross-platform launcher for the qa-agentic-knowledge MCP server (.mcp.json runs `node mcp_servers/launch_knowledge_mcp.mjs`).
//
// The old config ran `cmd /c .venv\Scripts\python.exe ...`, which exists only on Windows ("Executable not found in $PATH: cmd"
// on Linux). Node is already required on every machine (Playwright MCP runs through npx), so it picks the interpreter:
//   1. QA_KB_PYTHON, if set (absolute, or relative to the repository root);
//   2. the project venv: .venv\Scripts\python.exe on Windows, .venv/bin/python elsewhere;
//   3. python (Windows) / python3 (elsewhere) from PATH.
// stdin/stdout stay attached to the server: they are the MCP stdio channel. Nothing may be written to stdout here.
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const win = process.platform === "win32";

function pickPython() {
  const fromEnv = process.env.QA_KB_PYTHON;
  if (fromEnv) return path.isAbsolute(fromEnv) ? fromEnv : path.join(root, fromEnv);
  const venv = win ? path.join(root, ".venv", "Scripts", "python.exe") : path.join(root, ".venv", "bin", "python");
  if (existsSync(venv)) return venv;
  return win ? "python" : "python3";
}

const python = pickPython();
const child = spawn(python, ["-m", "mcp_servers.knowledge_mcp.server", ...process.argv.slice(2)], {
  cwd: root,
  stdio: "inherit",
  env: { ...process.env, PYTHONUTF8: "1" },
});
child.on("error", (err) => {
  process.stderr.write(`qa-agentic-knowledge: cannot start ${python}: ${err.message}\n`);
  process.exit(127);
});
for (const sig of ["SIGINT", "SIGTERM"]) process.on(sig, () => child.kill(sig));
child.on("exit", (code, signal) => process.exit(signal ? 1 : code ?? 0));
