"""Ask questions about the mycarspares Magento codebase.

An LLM (NVIDIA NIM, OpenAI-compatible API) answers by calling ripgrep / file-read
tools against data/raw/mycarspares/git_mirror until it can cite file:line evidence.

    venv/bin/python rg_test.py "how are TikTok orders repaired?"
    venv/bin/python rg_test.py -v --no-vendor "where is the checkout totals collector?"
    venv/bin/python rg_test.py --mode test "how can an automation script test add to cart?"
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from dotenv import load_dotenv
from openai import OpenAI
from rich.console import Console
from rich.markdown import Markdown

PROJECT_DIR = Path(__file__).resolve().parent
CODE_ROOT = (PROJECT_DIR / "data/raw/mycarspares/git_mirror").resolve()
NVIDIA_API_BASE = "https://integrate.api.nvidia.com/v1"

MAX_TOOL_OUTPUT = 8000  # chars returned to the model per tool call
MAX_READ_LINES = 300

# Files that hold credentials: never searched, never read, never sent to the API.
SECRET_GLOBS = ["!**/auth.json", "!**/.env*", "!app/etc/env.php", "!**/*.pem", "!**/*.key"]
NOISE_GLOBS = ["!var/**", "!generated/**", "!pub/static/**", "!pub/media/**", "!.git/**",
               "!**/*.min.js", "!**/*.min.css", "!**/*.map"]
VENDOR_GLOB = "!vendor/**"
SECRET_NAME_RE = re.compile(r"(^|/)(auth\.json|\.env[^/]*|app/etc/env\.php|[^/]+\.(pem|key))$")

INVESTIGATION_PROMPT = """You answer questions about a Magento 2 e-commerce codebase (mycarspares).
You cannot see the code directly; use the tools to search and read it. Be thorough: the first
file you find is rarely the whole story. Your job is to map every code path that affects the answer.

Where code lives:
- Custom/third-party modules: app/code/<Vendor>/<Module>/ (etc/module.xml, etc/di.xml, etc/events.xml,
  etc/frontend/*.xml, etc/config.xml, etc/adminhtml/system.xml, Block/, Controller/, Model/, Observer/,
  Plugin/, Helper/, view/<area>/layout/*.xml, view/<area>/templates/*.phtml, view/<area>/web/js/*.js,
  view/<area>/web/template/*.html (Knockout templates), view/<area>/requirejs-config.js).
- Themes: app/design/frontend/<Vendor>/<theme>/ (theme.xml declares the parent theme). A theme overrides
  module files at <theme>/<Module_Name>/templates/..., <theme>/<Module_Name>/layout/...,
  <theme>/<Module_Name>/web/...; app/design wins over app/code and vendor.
- Magento core and composer packages: vendor/magento/module-*/, vendor/<vendor>/<package>/.
  Use vendor/ to understand base behaviour that custom code extends, overrides or plugs into.
- Enabled modules: app/etc/config.php. Standalone scripts sit in the repo root.

How to investigate (do all that apply before answering):
1. Find the entry points with specific identifiers (class names, route frontNames, event names,
   config paths, CSS ids/classes, table names). Narrow with `path` and `glob`.
2. Follow every branch, not just the first hit:
   - wiring: di.xml (preferences, plugins, virtualTypes), events.xml observers, routes.xml, layout handles;
   - overrides: does a theme (and its parent chain via theme.xml) override this template/layout/JS?
     Does a di.xml preference or plugin replace or wrap the class? Does a custom module override vendor code?
   - for UI/DOM questions: trace layout XML -> block class -> .phtml template, and jsLayout/uiComponent ->
     JS -> Knockout .html template. Report real ids/classes from the template that is actually rendered.
   - config: the config path, its default in config.xml, and the admin field in system.xml.
   - the base implementation in vendor/ when custom code extends or replaces it.
3. Verify, don't assume: never claim a template/class is used for a route without reading the layout
   or wiring that connects them. Read the file around each match before relying on it.
4. Before answering, ask yourself which branches you have not opened yet, and open them.
"""

# Per-mode extra investigation focus and final-answer format, appended to INVESTIGATION_PROMPT.
ANSWER_FORMATS = {
    "dev": """
Final answer (for a developer): direct and well structured. Cite every claim as path:line (relative to
the repo root). Note conditions (config flags, theme, module enabled) that change behaviour. If the code
doesn't settle something (e.g. a value stored only in the database), say so. Never invent code, ids or URLs.""",

    "test": """
This question comes from testing. The answer is read by a manual tester or by an LLM that drives a real
browser (Playwright): it clicks, types, reads visible text and inspects the DOM. It cannot use code
internals (plugins, controllers, class names, JS widget names, events), so use those only to work out
what the user sees.

Extra investigation focus:
- For every user action, find what appears on screen next: popups/modals and their text and buttons,
  messages, loading states (button text changes, spinners), redirects, counters or totals that change.
  Read the template or JS that renders it.
- Use only selectors from templates that actually render on that page (check the layout handle and theme
  overrides), and check they are unique there: forms and blocks in the header/footer or popups on every
  page can reuse the same id.
- If templates or JS branch on viewport width (mobile vs desktop) or on admin config, cover each variant.

Final answer format (markdown):
1. **Where**: page(s) and URL(s) to open, and any preconditions (logged in, item in cart, viewport).
2. **Steps**: numbered. Each step = action (what to click/type, with selector and visible label) ->
   expected result on screen (visible text, element that appears or changes, URL).
3. **Checks**: assertions to make, with selector and expected text/state.
4. **Variants and negative cases**: empty states, validation errors, mobile vs desktop, config-dependent
   behaviour. When behaviour depends on admin config the tester cannot see, give the visible cue that tells
   which variant is live (e.g. "if a popup with X appears ... otherwise ...").
5. **Selectors**: table of purpose | selector | visible text | notes. Prefer ids and stable classes.
6. **Evidence**: short list of path:line for the templates/JS the above comes from.
Leave out code internals that do not change what the tester does or sees. Never invent ids, text or URLs;
if something is not settled by the code, say so in one line.""",
}

REVIEW_PROMPT = """Before I accept this answer, review it critically:
- Which claims are not backed by a file you actually read? Verify them now.
- Which branches did you not follow? Check theme overrides (app/design, including parent themes),
  di.xml preferences/plugins, observers, layout handles, JS/Knockout templates, and the vendor/
  base implementation where relevant.
- Is there anything the question asks that you have not answered?"""

REVIEW_EXTRAS = {
    "dev": "",
    "test": """
- For every action, did you say what appears on screen next (popup, message, loading text, redirect,
  count change)? If not, find the template/JS that renders it.
- Is every selector from a template that renders on that page, and unique on it (header/footer/popup
  forms often reuse ids)?
- Did you cover mobile vs desktop and config-dependent variants, with a visible cue for each?
- Remove code internals the tester cannot act on.""",
}

REVIEW_SUFFIX = """
Use the tools to fill the gaps. Then reply with ONLY the complete, corrected final answer in the required
format: no review notes, no list of what you changed."""

MODES = tuple(ANSWER_FORMATS)

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "rg_search",
            "description": "Search the codebase with ripgrep (Rust regex syntax). Returns path:line:text matches.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Regex to search for."},
                    "path": {"type": "string", "description": "Directory or file relative to repo root. Default '.'."},
                    "glob": {"type": "string", "description": "Filename filter, e.g. '*.php' or '*.{xml,phtml}'."},
                    "ignore_case": {"type": "boolean", "description": "Case-insensitive search. Default false."},
                    "fixed_string": {"type": "boolean", "description": "Treat pattern as a literal string. Default false."},
                    "context": {"type": "integer", "description": "Lines of context around each match (0-3). Default 0."},
                    "files_only": {"type": "boolean", "description": "Return only matching file paths. Default false."},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": f"Read a line range of a file (max {MAX_READ_LINES} lines per call). Lines are numbered.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path relative to repo root."},
                    "start_line": {"type": "integer", "description": "First line, 1-based. Default 1."},
                    "end_line": {"type": "integer", "description": "Last line, inclusive. Default start_line+150."},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "List entries of a directory relative to repo root (directories end with '/').",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Directory path. Default '.'."}},
            },
        },
    },
]


class ToolError(Exception):
    pass


class CodeTools:
    def __init__(self, root: Path, include_vendor: bool = True) -> None:
        self.root = root
        self.include_vendor = include_vendor

    def _resolve(self, rel: str | None) -> Path:
        target = (self.root / (rel or ".").lstrip("/")).resolve()
        if target != self.root and not target.is_relative_to(self.root):
            raise ToolError(f"path is outside the repository: {rel}")
        rel_posix = target.relative_to(self.root).as_posix()
        if SECRET_NAME_RE.search(rel_posix):
            raise ToolError(f"access to credential file is blocked: {rel_posix}")
        if not self.include_vendor and (rel_posix == "vendor" or rel_posix.startswith("vendor/")):
            raise ToolError("vendor/ is disabled for this run (--no-vendor)")
        if not target.exists():
            raise ToolError(f"no such path: {rel}")
        return target

    def rg_search(self, pattern: str, path: str = ".", glob: str | None = None, ignore_case: bool = False,
                  fixed_string: bool = False, context: int = 0, files_only: bool = False) -> str:
        target = self._resolve(path)
        cmd = ["rg", "--no-ignore", "--no-heading", "--line-number", "--color", "never",
               "--max-columns", "300", "--max-columns-preview", "--max-filesize", "2M",
               "--max-count", "20"]
        for g in SECRET_GLOBS + NOISE_GLOBS + ([] if self.include_vendor else [VENDOR_GLOB]):
            cmd += ["--glob", g]
        if glob:
            cmd += ["--glob", glob]
        if ignore_case:
            cmd.append("--ignore-case")
        if fixed_string:
            cmd.append("--fixed-strings")
        if files_only:
            cmd.append("--files-with-matches")
        elif context:
            cmd += ["--context", str(max(0, min(int(context), 3)))]
        cmd += ["-e", pattern, "--", os.path.relpath(target, self.root)]

        try:
            proc = subprocess.run(cmd, cwd=self.root, capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            raise ToolError("search timed out; narrow it with path or glob")
        if proc.returncode == 1:
            return "No matches."
        if proc.returncode != 0:
            raise ToolError(proc.stderr.strip()[:500] or f"rg exited {proc.returncode}")
        return proc.stdout

    def read_file(self, path: str, start_line: int = 1, end_line: int | None = None) -> str:
        target = self._resolve(path)
        if not target.is_file():
            raise ToolError(f"not a file: {path}")
        start = max(1, int(start_line or 1))
        end = int(end_line) if end_line else start + 150
        end = min(end, start + MAX_READ_LINES - 1)
        lines = target.read_text(errors="replace").splitlines()
        if start > len(lines):
            return f"File has only {len(lines)} lines."
        chunk = lines[start - 1:end]
        body = "\n".join(f"{start + i:>5}  {line[:400]}" for i, line in enumerate(chunk))
        return f"{path} (lines {start}-{start + len(chunk) - 1} of {len(lines)})\n{body}"

    def list_dir(self, path: str = ".") -> str:
        target = self._resolve(path)
        if not target.is_dir():
            raise ToolError(f"not a directory: {path}")
        entries = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        names = [p.name + ("/" if p.is_dir() else "") for p in entries
                 if not SECRET_NAME_RE.search(p.relative_to(self.root).as_posix())]
        more = f"\n... {len(names) - 200} more" if len(names) > 200 else ""
        return "\n".join(names[:200]) + more

    def call(self, name: str, raw_args: str) -> str:
        try:
            args = json.loads(raw_args or "{}")
            fn = {"rg_search": self.rg_search, "read_file": self.read_file, "list_dir": self.list_dir}.get(name)
            if fn is None:
                raise ToolError(f"unknown tool: {name}")
            out = fn(**args)
        except (ToolError, json.JSONDecodeError, TypeError, ValueError, OSError) as exc:
            return f"ERROR: {exc}"
        if len(out) > MAX_TOOL_OUTPUT:
            out = out[:MAX_TOOL_OUTPUT] + "\n... [truncated: narrow the search with path/glob]"
        return out


def _strip_reasoning(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL).strip()


def ask(question: str, model: str | None = None, max_turns: int = 500,
        include_vendor: bool = True, verbose: bool = False, review: bool = True,
        review_turns: int = 10, mode: str = "dev") -> str:
    """Answer a question about the mycarspares codebase using rg-backed tool calls.

    mode="dev" answers with code paths and citations; mode="test" answers with steps, visible results
    and selectors for a manual tester or a browser-driving LLM.
    """
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}, got {mode!r}")
    load_dotenv(PROJECT_DIR / ".env")
    api_key = os.getenv("NVIDIA_API_KEY")
    if not api_key:
        raise SystemExit("NVIDIA_API_KEY is not set in .env")
    model = model or os.getenv("ACTIVE_LLM_MODEL")
    if not model:
        raise SystemExit("No model: pass --model or set ACTIVE_LLM_MODEL in .env")

    client = OpenAI(base_url=NVIDIA_API_BASE, api_key=api_key)
    tools = CodeTools(CODE_ROOT, include_vendor=include_vendor)
    messages: list[dict] = [
        {"role": "system", "content": INVESTIGATION_PROMPT + ANSWER_FORMATS[mode]},
        {"role": "user", "content": question},
    ]

    limit = max_turns  # grows by review_turns when the review round starts
    turn = 0
    while turn < limit:
        turn += 1
        last = turn == limit
        if last:
            messages.append({"role": "user", "content": "Search budget exhausted. Give your final answer now "
                                                        "from the evidence gathered, in the required format."})
        resp = client.chat.completions.create(
            model=model,
            messages=messages,
            tools=None if last else TOOLS,
            temperature=0.1,
            max_tokens=4096,
        )
        msg = resp.choices[0].message
        if not msg.tool_calls:
            answer = _strip_reasoning(msg.content)
            if review:
                # One review round per question, with its own budget so it runs even when the
                # initial search used every turn.
                review = False
                limit = turn + review_turns
                if verbose:
                    print(f"[turn {turn}] draft answer ({len(answer)} chars) -> review round "
                          f"(+{review_turns} turns)", file=sys.stderr)
                messages.append({"role": "assistant", "content": answer})
                messages.append({"role": "user", "content": REVIEW_PROMPT + REVIEW_EXTRAS[mode] + REVIEW_SUFFIX})
                continue
            return answer

        messages.append({
            "role": "assistant",
            "content": msg.content or "",
            "tool_calls": [{"id": tc.id, "type": "function",
                            "function": {"name": tc.function.name, "arguments": tc.function.arguments}}
                           for tc in msg.tool_calls],
        })
        for tc in msg.tool_calls:
            result = tools.call(tc.function.name, tc.function.arguments)
            if verbose:
                print(f"[turn {turn}] {tc.function.name}({tc.function.arguments}) -> "
                      f"{len(result)} chars{' (error)' if result.startswith('ERROR') else ''}", file=sys.stderr)
            messages.append({"role": "tool", "tool_call_id": tc.id, "content": result})

    return "(no answer)"


def main() -> None:
    parser = argparse.ArgumentParser(description="Ask the mycarspares codebase a question (rg + NVIDIA LLM).")
    parser.add_argument("question", nargs="+")
    parser.add_argument("--model", help="Override ACTIVE_LLM_MODEL from .env")
    parser.add_argument("--max-turns", type=int, default=30)
    parser.add_argument("--no-vendor", action="store_true", help="Exclude vendor/ (Magento core, libs)")
    parser.add_argument("--no-review", action="store_true", help="Skip the self-review round")
    parser.add_argument("--review-turns", type=int, default=10, help="Extra turns for the self-review round")
    parser.add_argument("--mode", choices=MODES, default="dev",
                        help="dev: code paths with citations; test: steps, visible results and selectors")
    parser.add_argument("-v", "--verbose", action="store_true", help="Print each tool call to stderr")
    args = parser.parse_args()
    console = Console()
    console.print(Markdown(ask(" ".join(args.question), model=args.model, max_turns=args.max_turns,
              include_vendor=not args.no_vendor, verbose=args.verbose, review=not args.no_review,
              review_turns=args.review_turns, mode=args.mode)))


if __name__ == "__main__":
    main()
