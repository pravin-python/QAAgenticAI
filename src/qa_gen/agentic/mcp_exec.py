from __future__ import annotations

"""Stage 5 (Executor), AI engine: an agent drives the site through Playwright MCP, case by case, and reports what it saw.

For every approved case code starts a FRESH Playwright MCP server (its own in-memory browser, so one case's login, cart or
permissions never reach the next) and an ADK agent (`testgen_executor`, providers.yaml `testgen_stages.executor`) that gets:
the case's steps, data and checks in words, the Playwright MCP tools (an allowlist: no code evaluation, no uploads, no tabs),
and four local tools to report with (`record_step`, `record_check`, `record_observation`, `finish_case`). It never decides a bug:
the expected results come from the case (task or code); the page only shows what happens.

Harness, in code, around the agent:
  * every MCP call is recorded in order (`mcp_evidence.CallRecord`: page URL, page snapshot after the call, output) under
    `artifacts/<case>/calls/`; the agent sees `[call #N]` on every result and cites N in its claims;
  * a request guard (`--init-page`, a `context.route` on the whole browser context) allows only the listed hosts, and only read
    requests unless the run allows writes; payment and mail providers are always refused; each blocked request is logged;
  * a click on a control whose name matches `deny_click_text` is refused before it reaches the browser;
  * secrets reach the browser only by NAME: the agent types the secret's name and Playwright MCP types the value
    (`--secrets`), and the value is masked in every result; the login of an auth profile is a fixed script (`tools/testgen_runner/login.mjs`) run before the cases;
  * budgets: tool calls and ACTIVE time per case (provider rate-limit waits do not count), one nudge if checks are missing;
  * afterwards code collects the console, the network and a screenshot from the same session, and `mcp_evidence` re-checks every
    claim against its cited call (text checks are decided by code from the snapshot) and gives the verdict.

Outputs: `execution.json`, `report.md` and, per case, `artifacts/<case>/{steps,asserts,console,network,page}.json`, a screenshot,
`executor.json` (the claims and the call index) and `calls/`. No Playwright spec or test file is generated or run.
"""

import asyncio
import json
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from src.qa_gen.agentic import mcp_evidence as me
from src.qa_gen.agentic.mcp_evidence import CallRecord

AGENT_NAME = "testgen_executor"
STAGE = "executor"
PLAYWRIGHT_MCP_VERSION = "0.0.87"

# The only Playwright MCP tools the executor gets. Not here, on purpose: browser_evaluate and browser_run_code_unsafe (run
# arbitrary code), browser_file_upload / browser_drop / browser_drag (move files or data in), browser_tabs (a second page),
# browser_close / browser_resize (the harness owns the session), browser_emulate_media, browser_network_request (bodies).
ALLOWED_TOOLS = (
    "browser_navigate", "browser_navigate_back", "browser_snapshot", "browser_click", "browser_type", "browser_fill_form",
    "browser_select_option", "browser_press_key", "browser_hover", "browser_wait_for", "browser_take_screenshot",
    "browser_console_messages", "browser_network_requests", "browser_find", "browser_handle_dialog",
)
# Hosts the browser never reaches, even when a test-data file lists them: payment gateways and message providers.
ALWAYS_BLOCKED_HOSTS = (
    "stripe.com", "js.stripe.com", "paypal.com", "paypalobjects.com", "braintreegateway.com", "adyen.com", "klarna.com",
    "checkout.com", "worldpay.com", "sagepay.com", "opayo.co.uk", "sendgrid.net", "mailgun.org", "twilio.com", "mandrillapp.com",
)
LOCAL_TOOLS = ("record_step", "record_check", "record_observation", "finish_case")
# Tools only the harness calls (the agent never sees them): the page's real state of one element, read by code.
HARNESS_TOOLS = ("browser_evaluate",)
# What a visitor sees of one element at this window size. The accessibility snapshot lists a panel parked off-screen
# (`right:-475px`) or faded out exactly like an open one, so "is it in the snapshot" says nothing about visible / hidden.
STATE_JS = """(el) => {
  const out = (shown, why) => JSON.stringify({ shown, why });
  const r = el.getBoundingClientRect();
  for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
    const cs = getComputedStyle(n);
    if (cs.display === 'none') return out(false, 'display:none on <' + n.tagName.toLowerCase() + (n.id ? '#' + n.id : '') + '>');
    if (n === el && cs.visibility === 'hidden') return out(false, 'visibility:hidden');
    if (parseFloat(cs.opacity) === 0) return out(false, 'opacity:0 on <' + n.tagName.toLowerCase() + '>');
    if (n !== el && getComputedStyle(el).position !== 'fixed' && (cs.overflowX !== 'visible' || cs.overflowY !== 'visible')) {
      const a = n.getBoundingClientRect();
      if (a.width < 1 || a.height < 1 || r.right <= a.left || r.left >= a.right || r.bottom <= a.top || r.top >= a.bottom)
        return out(false, 'clipped by <' + n.tagName.toLowerCase() + '>');
    }
  }
  if (r.width < 1 || r.height < 1) return out(false, 'zero size');
  if (!(r.right > 1 && r.bottom > 1 && r.left < window.innerWidth - 1))
    return out(false, 'off-screen (x ' + Math.round(r.left) + '..' + Math.round(r.right) + ' in a ' + window.innerWidth + 'px window)');
  // a button parked below the window with `position:fixed; bottom:-100px` is hidden; an ordinary (or sticky) element below the fold is not
  // (a visitor scrolls to it), so the vertical test applies only to fixed elements
  let pinned = false;
  for (let n = el; n && n.nodeType === 1; n = n.parentElement) { const ps = getComputedStyle(n).position; if (ps === 'fixed') { pinned = true; break; } }
  if (pinned && r.top >= window.innerHeight - 1)
    return out(false, 'off-screen (y ' + Math.round(r.top) + '..' + Math.round(r.bottom) + ' in a ' + window.innerHeight + 'px window)');
  return out(true, 'on screen (x ' + Math.round(r.left) + '..' + Math.round(r.right) + ')');
}"""
# the same reading for the elements a CSS selector names, taken in the page itself right after an action (no ref needed): the
# element is "shown" when any copy of it is
SAMPLE_JS = ("() => { const f = " + STATE_JS + "; const sels = __SELECTORS__; const out = {};"
             " for (const s of sels) { try { const els = [...document.querySelectorAll(s)].slice(0, 12); if (!els.length) { out[s] = null; continue; }"
             " let first = null, hit = null; for (const el of els) { const r = JSON.parse(f(el)); first = first || r; if (r.shown) { hit = r; break; } }"
             " out[s] = hit || first; } catch (e) { out[s] = null; } } return JSON.stringify(out); }")
SAMPLE_AFTER = ("browser_navigate", "browser_navigate_back", "browser_click", "browser_press_key", "browser_select_option",
                "browser_fill_form", "browser_type", "browser_hover")
_NOT_CSS = re.compile(r">>|text=|role=|:has-text|:text\(|internal:|xpath|nth=|:visible|getBy|\.filter\(|\.nth\(|\.first|\.last", re.I)
_LOC_CHAIN = re.compile(r"page(?:\s*\.\s*locator\(\s*(['\"])((?:(?!\1).)+)\1\s*\))+\s*")


def css_of(locator: Any) -> Optional[str]:
    """`page.locator('div.a').locator('b.c')` -> `div.a b.c`. None for anything that is not a plain CSS chain."""
    s = str(locator or "").strip().rstrip(";")
    if not s or _NOT_CSS.search(s) or not _LOC_CHAIN.fullmatch(s):
        return None
    parts = re.findall(r"locator\(\s*(['\"])((?:(?!\1).)+)\1\s*\)", s)
    return " ".join(p[1] for p in parts) or None


_REF = re.compile(r"\[ref=([\w.-]{1,24})\]")
_STATE_JSON = re.compile(r"\{[^{}]*\\?\"shown\\?\"[^{}]*\}", re.S)


def parse_state(text: str) -> Optional[Dict[str, Any]]:
    """The `{shown, why}` the state script returned. The MCP prints a string result as a JSON string, and the script itself returns
    a JSON string, so the text holds it twice-encoded (`"{\\"shown\\":true}"`); read it however many layers there are."""
    body = text.split("### Result", 1)[-1].split("### Ran Playwright code", 1)[0].strip()
    val: Any = body
    for _ in range(3):
        if not isinstance(val, str):
            break
        try:
            val = json.loads(val)
        except ValueError:
            m = _STATE_JSON.search(val)
            if not m:
                return None
            try:
                val = json.loads(m.group(0).replace('\\"', '"'))
            except ValueError:
                return None
    if isinstance(val, dict) and isinstance(val.get("shown"), bool):
        return val
    return None


def _env_int(name: str, default: int, low: int) -> int:
    try:
        return max(low, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def tool_budget() -> int:
    """Tool calls (browser + local) of one case."""
    return _env_int("QA_EXECUTOR_TOOL_BUDGET", 80, 5)


def case_seconds() -> int:
    """Active seconds of one case (provider rate-limit waits not counted)."""
    return _env_int("QA_EXECUTOR_SECONDS", 420, 30)


def snapshot_chars() -> int:
    """How much of a page snapshot the MODEL sees per result; the saved evidence is always whole."""
    return _env_int("QA_EXECUTOR_SNAPSHOT_CHARS", 30000, 2000)


def mcp_version() -> str:
    return (os.getenv("TESTGEN_PLAYWRIGHT_MCP_VERSION") or PLAYWRIGHT_MCP_VERSION).strip()


# ======================================================================================================================
# the request guard (Playwright MCP --init-page)
# ======================================================================================================================
_GUARD_TS = r"""// Generated by testgen (stage 5, MCP executor). Do not edit by hand.
import * as fs from 'fs';

const CFG = __CONFIG__;

function hostOf(raw: string): { host: string; hostPort: string; path: string; protocol: string } | null {
  try {
    const u = new URL(raw);
    const host = u.hostname.replace(/^\[|\]$/g, '').toLowerCase();
    return { host, hostPort: u.port ? host + ':' + u.port : host, path: u.pathname.toLowerCase(), protocol: u.protocol };
  } catch {
    return null;
  }
}

function listed(host: string, hostPort: string, rules: string[]): boolean {
  for (const raw of rules) {
    const r = raw.replace(/^\[|\]$/g, '').toLowerCase();
    if (r.startsWith('*.')) {
      if (host.endsWith(r.slice(1))) return true;
    } else if (/:\d+$/.test(r) && !r.includes('::')) {
      if (hostPort === r) return true;
    } else if (host === r) {
      return true;
    }
  }
  return false;
}

function inProvider(host: string): boolean {
  return CFG.blocked_hosts.some((h: string) => host === h || host.endsWith('.' + h));
}

function note(entry: Record<string, unknown>) {
  try {
    fs.appendFileSync(CFG.log, JSON.stringify({ at: new Date().toISOString(), ...entry }) + '\n');
  } catch {
    // the log must never break the run
  }
}

export default async ({ page }: { page: any }) => {
  const context = page.context();
  const READ = new Set(['GET', 'HEAD', 'OPTIONS']);
  await context.route('**/*', async (route: any) => {
    const req = route.request();
    const url: string = req.url();
    const h = hostOf(url);
    const navigation = req.isNavigationRequest();
    if (!h) {
      note({ method: req.method(), url: url.slice(0, 300), reason: 'bad_url', navigation });
      await route.abort('blockedbyclient');
      return;
    }
    if (h.protocol === 'data:' || h.protocol === 'about:' || h.protocol === 'blob:') {
      await route.fallback();
      return;
    }
    if (h.protocol !== 'http:' && h.protocol !== 'https:' && h.protocol !== 'ws:' && h.protocol !== 'wss:') {
      note({ method: req.method(), url: url.slice(0, 300), reason: 'protocol_blocked', navigation });
      await route.abort('blockedbyclient');
      return;
    }
    if (inProvider(h.host)) {
      note({ method: req.method(), url: url.slice(0, 300), reason: 'provider_blocked', navigation });
      await route.abort('blockedbyclient');
      return;
    }
    if (!listed(h.host, h.hostPort, CFG.hosts)) {
      note({ method: req.method(), url: url.slice(0, 300), reason: 'host_not_allowed', navigation });
      await route.abort('blockedbyclient');
      return;
    }
    if (!CFG.allow_writes && !READ.has(req.method().toUpperCase()) && !CFG.write_paths.some((p: string) => h.path === p.toLowerCase() || h.path.startsWith(p.toLowerCase().replace(/\/$/, '') + '/'))) {
      note({ method: req.method(), url: url.slice(0, 300), reason: 'write_blocked', navigation });
      await route.abort('blockedbyclient');
      return;
    }
    await route.fallback();
  });
  await context.routeWebSocket((u: URL) => {
    const h = hostOf(u.href);
    return !h || !listed(h.host, h.hostPort, CFG.hosts) || inProvider(h.host);
  }, (ws: any) => ws.close());
};
"""


def host_rules(base_url: str, hosts: Sequence[str]) -> List[str]:
    """Allowed hosts as `host`, `host:port` or `*.suffix` rules, plus the host of the site under test."""
    rules = set()
    for raw in [*hosts, base_url]:
        raw = str(raw or "").strip().lower()
        if not raw:
            continue
        if "://" in raw:
            raw = urlsplit(raw).hostname or ""
        if raw:
            rules.add(raw)
    return sorted(rules)


def render_guard(*, hosts: Sequence[str], allow_writes: bool, write_paths: Sequence[str], log_file: str) -> str:
    cfg = {"hosts": list(hosts), "blocked_hosts": list(ALWAYS_BLOCKED_HOSTS), "allow_writes": bool(allow_writes),
           "write_paths": sorted({str(p).strip() for p in write_paths or () if str(p).strip()}), "log": str(log_file)}
    return _GUARD_TS.replace("__CONFIG__", json.dumps(cfg))


# ======================================================================================================================
# launching the server
# ======================================================================================================================
@dataclass
class Launch:
    workspace: Path  # cwd of the server: relative paths in its results resolve here
    guard_file: Path
    secrets_file: Optional[Path] = None
    storage_state: Optional[Path] = None
    headed: bool = False
    viewport: str = "1280x800"
    action_ms: int = 10000
    navigation_ms: int = 60000

    def args(self) -> List[str]:
        a = ["-y", f"@playwright/mcp@{mcp_version()}", "--isolated", "--init-page", str(self.guard_file), "--output-dir", "out",
             "--viewport-size", self.viewport, "--image-responses", "omit", "--block-service-workers",
             "--timeout-action", str(int(self.action_ms)), "--timeout-navigation", str(int(self.navigation_ms))]
        if not self.headed:
            a.append("--headless")
        if self.secrets_file is not None:
            a += ["--secrets", str(self.secrets_file)]
        if self.storage_state is not None:
            a += ["--storage-state", str(self.storage_state)]
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            a.append("--no-sandbox")  # Chromium refuses to start as root otherwise
        return a

    def env(self) -> Dict[str, str]:
        """Extra environment of the server: only what a browser needs. Never a secret, never an API key."""
        keep = ("PLAYWRIGHT_BROWSERS_PATH", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
                "DISPLAY", "XDG_RUNTIME_DIR")
        return {k: os.environ[k] for k in keep if os.environ.get(k)}


def write_secrets_file(path: Path, secrets: Dict[str, str]) -> None:
    """dotenv file read by `--secrets`: NAME="value". Mode 0600; the caller deletes it after the case."""
    lines = []
    for name, value in sorted(secrets.items()):
        v = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "")
        lines.append(f'{name}="{v}"')
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


# ======================================================================================================================
# what one case records
# ======================================================================================================================
_SNAPSHOT_LINK_LINE = re.compile(r"^- \[Snapshot\]\([^)]*\)\s*$", re.M)
_REF = re.compile(r"\[ref=(?P<r>[A-Za-z0-9_-]+)\]")


FIND_LIMIT = 4
_CLASS_LIKE = re.compile(r"^[#.]?[A-Za-z][\w]*(?:[-_.][\w]+)+$")


def unproductive_call(name: str, args: Dict[str, Any], recorder: "CaseRecorder") -> Optional[Tuple[str, str]]:
    """A call the harness refuses because it can never help the case: a page that is not http(s) (view-source: shows code, and the
    case is about what a user sees), a `browser_find` for a class name or an id (the snapshot has roles, names and text, not
    classes), and a fifth `browser_find` (the snapshot already has what the page shows). Returns (why, reason) or None."""
    if name == "browser_navigate":
        url = str((args or {}).get("url") or "").strip().lower()
        if url and not url.startswith(("http://", "https://")):
            return ("only http(s) pages can be opened; the case is about what a user sees, not the page's code. Use the snapshot "
                    "and screenshot of the page itself", "non_page_navigation")
    if name == "browser_find":
        text = str((args or {}).get("text") or (args or {}).get("query") or "").strip()
        if _CLASS_LIKE.match(text):
            return (f"{text!r} looks like a class name or an id; the page snapshot lists roles, accessible names and visible text, "
                    "not classes. Look for the element by what a user reads on it, or take a screenshot", "class_name_search")
        used = sum(1 for c in recorder.calls if c.tool == "browser_find")
        if used >= FIND_LIMIT:
            return (f"{FIND_LIMIT} browser_find calls are used. Read the last snapshot, take a screenshot, then record the step or "
                    "check as not_found / not_observable with what you saw", "find_limit")
    return None



def ref_label(snapshot: Optional[str], ref: Any) -> str:
    """The snapshot line of the element a `ref` names (its role and accessible name), or ''."""
    r = str(ref or "").strip()
    if not r or not snapshot:
        return ""
    for line in snapshot.splitlines():
        m = _REF.search(line)
        if m and m.group("r") == r:
            return line.strip().lstrip("- ")
    return ""


# After these calls code reads the page's request list itself (it only holds the requests since the last navigation).
NETWORK_AFTER = ("browser_navigate", "browser_navigate_back", "browser_click", "browser_press_key", "browser_select_option",
                 "browser_fill_form", "browser_type")


def deny_hit(texts: Sequence[str], deny: Sequence[str]) -> Optional[str]:
    """The first `deny_click_text` entry that appears in `texts` as whole words (case-insensitive), else None."""
    blob = " ".join(t for t in texts if t).lower()
    for word in deny:
        w = str(word).strip().lower()
        if w and re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", blob):
            return str(word)
    return None


class CaseRecorder:
    """Everything one case's session produced: the MCP calls, the agent's claims, the harness's findings."""

    def __init__(self, case: Any, *, workspace: Path, case_dir: Path, redact: Callable[[str], str], deny_click_text: Sequence[str] = (),
                 progress: Optional[Callable[[str], None]] = None) -> None:
        self.case = case
        self.workspace = Path(workspace)
        self.case_dir = Path(case_dir)
        self.redact = redact
        self.deny = list(deny_click_text)
        self.progress = progress
        self.calls: List[CallRecord] = []
        self.step_claims: Dict[int, Dict[str, Any]] = {}
        self.check_claims: Dict[str, Dict[str, Any]] = {}
        self.observations: List[Dict[str, Any]] = []
        self.refused: List[Dict[str, Any]] = []
        self.finished = False
        self.finish_asked = 0
        self.summary = ""
        self.last_url: Optional[str] = None
        self.last_snapshot: Optional[str] = None
        self.in_harness = False
        self.raw: Dict[str, Callable[..., Awaitable[Any]]] = {}  # tool name -> the unwrapped run_async (for code's own reads)
        self.assertion_ids = {str(a.id).upper(): str(a.id) for a in getattr(case, "assertions", None) or []}
        self.n_steps = len(getattr(case, "steps", None) or [])
        (self.case_dir / "calls").mkdir(parents=True, exist_ok=True)

    # ---- MCP calls (called by the wrapped tools) -------------------------------------------------------------------
    def _read_snapshot_file(self, link: str) -> Optional[str]:
        try:
            p = (self.workspace / link).resolve()
            if not str(p).startswith(str(self.workspace.resolve())) or not p.is_file():
                return None
            return p.read_text(encoding="utf-8", errors="replace")[:600_000]
        except OSError:
            return None

    def add_call(self, tool: str, args: Dict[str, Any], result: Any, elapsed_ms: int = 0, *, harness: bool = False) -> CallRecord:
        text = self.redact(me.result_text(result))
        page = me.parse_page(text)
        snap = page["inline"] or (self._read_snapshot_file(page["link"]) if page["link"] else None)
        if snap is not None:
            snap = self.redact(snap)
        ok = not me.result_is_error(result) and not page["error"]
        rec = CallRecord(n=len(self.calls) + 1, tool=tool, args=_safe_args(args), ok=ok, text=text, url=page["url"], title=page["title"],
                         snapshot=snap, error=(page["error"] or (text[:400] if not ok else None)), elapsed_ms=elapsed_ms)
        if rec.url:
            self.last_url = rec.url
        if snap:
            self.last_snapshot = snap
        rec.file = f"calls/{rec.n:03d}-{tool}.json"
        data = rec.to_json()
        if harness or self.in_harness:
            data["harness"] = True
        _write_json(self.case_dir / rec.file, data)
        self.calls.append(rec)
        if self.progress:
            self.progress(f"#{rec.n} {tool} {json.dumps(rec.args, ensure_ascii=False)[:110]} -> "
                          f"{'ok' if ok else 'ERROR ' + (rec.error or '')[:80]}")
        return rec

    async def read_network(self, rec: CallRecord) -> None:
        """Attach the page's request list to a call (`CallRecord.network`), read by code, not by the agent. Best effort."""
        raw = self.raw.get("browser_network_requests")
        if raw is None:
            return
        try:
            result = await raw(args={"static": False}, tool_context=None)
            rec.network = self.redact(me.result_text(result))[:40_000] or None
            if rec.network:
                _write_json(self.case_dir / rec.file, rec.to_json())
        except Exception:  # noqa: BLE001 - evidence is best effort
            return

    def refuse(self, tool: str, args: Dict[str, Any], why: str, reason: str) -> Dict[str, Any]:
        self.refused.append({"tool": tool, "args": _safe_args(args), "reason": reason, "why": why})
        return {"content": [{"type": "text", "text": f"### Error\nREFUSED by the test harness: {why}"}], "isError": True}

    # ---- the agent's local tools ---------------------------------------------------------------------------------------
    def _call_no(self, call: Any) -> int:
        try:
            n = int(call)
        except (TypeError, ValueError):
            n = 0
        return n if n > 0 else (self.calls[-1].n if self.calls else 0)

    def record_step(self, step: int, status: str, call: int = 0, note: str = "") -> Dict[str, Any]:
        """Report the result of ONE step of the case, right after you did it. `step` is the number in the case (1-based).
        `status`: done | not_found (the element is not on the live page) | blocked (you could not get there or a rule stopped
        you) | failed (the action ran and did not work). `call`: the `[call #N]` number of the browser call that did it (or
        showed the page the step needed). `note`: what you saw when it is not done (never a guess about the cause)."""
        try:
            i = int(step)
        except (TypeError, ValueError):
            return {"ok": False, "error": f"step must be a number 1..{self.n_steps}"}
        if not 1 <= i <= self.n_steps:
            return {"ok": False, "error": f"this case has steps 1..{self.n_steps}; got {step}"}
        s = str(status or "").strip().lower()
        if s not in me.STEP_STATUSES:
            return {"ok": False, "error": f"status must be one of {', '.join(me.STEP_STATUSES)}"}
        self.step_claims[i] = {"status": s, "call": self._call_no(call), "note": self.redact(str(note or ""))[:500]}
        return {"ok": True, "recorded": f"step {i} {s}", "steps_left": [k for k in range(1, self.n_steps + 1) if k not in self.step_claims]}

    def record_check(self, assertion: str, status: str, call: int = 0, quote: str = "", observed: str = "", ref: str = "") -> Dict[str, Any]:
        """Report the result of ONE check (assertion) of the case, as soon as you looked at the page for it. `assertion`: its id
        (A1, A2 ...). `status`: verified (what the case expects is there) | mismatch (the page shows something else) |
        not_observable (you looked and cannot tell) | blocked (you could not get to the page). `call`: the `[call #N]`
        number whose page snapshot shows it. `quote`: a short piece of that snapshot, copied EXACTLY (needed for every check
        that is not a plain text or URL check; a quote that is not in the snapshot makes the claim unverified). `observed`: what the
        page shows instead, for a mismatch, in a few words. `ref`: for a check that something is visible or hidden, the ref
        (`e62`, from the latest snapshot) of THAT element; for a panel with no name, the container that holds its text. Code then
        reads the element's real state on the page (display, opacity, position in the window), which the snapshot does not show:
        a panel parked off-screen is in the snapshot exactly like an open one."""
        aid = self.assertion_ids.get(str(assertion or "").strip().upper())
        if aid is None:
            return {"ok": False, "error": f"unknown check {assertion!r}; this case has {', '.join(self.assertion_ids.values()) or 'none'}"}
        s = str(status or "").strip().lower()
        if s not in me.CHECK_STATUSES:
            return {"ok": False, "error": f"status must be one of {', '.join(me.CHECK_STATUSES)}"}
        self.check_claims[aid] = {"assertion": aid, "status": s, "call": self._call_no(call), "quote": self.redact(str(quote or ""))[:400],
                                  "observed": self.redact(str(observed or ""))[:400]}
        ref_s = str(ref or "").strip().lstrip("[").rstrip("]")
        ref_s = re.sub(r"^ref=", "", ref_s)
        if ref_s and re.fullmatch(r"[\w.-]{1,24}", ref_s):
            self.check_claims[aid]["ref"] = ref_s
        out = {"ok": True, "recorded": f"{aid} {s}", "checks_left": [v for v in self.assertion_ids.values() if v not in self.check_claims]}
        if (s in ("verified", "mismatch") and self._wants_state(aid) and not self._state_ref(self.check_claims[aid])
                and not self._sampled_state(aid, self.check_claims[aid]["call"])):
            out["warning"] = ("this check is about visible / hidden: record it again with `ref` = the ref (e.g. e62) of the element, so "
                              "code can read its real state on the page. The snapshot alone cannot tell shown from hidden.")
        return out

    # ---- the real state of an element (read by code, not by the agent) ------------------------------------------------
    def _assertion(self, aid: str) -> Any:
        return next((a for a in getattr(self.case, "assertions", None) or [] if str(a.id) == aid), None)

    def _wants_state(self, aid: str) -> bool:
        a = self._assertion(aid)
        return bool(a is not None and str(getattr(a, "kind", "")) in ("visible", "hidden"))

    @staticmethod
    def _state_ref(claim: Dict[str, Any]) -> str:
        if claim.get("ref"):
            return str(claim["ref"])
        m = _REF.search(str(claim.get("quote") or ""))
        return m.group(1) if m else ""

    def _check_selectors(self) -> Dict[str, List[str]]:
        """CSS selector -> ids of the visible / hidden checks that name it (checks whose locator is not plain CSS are left to `ref`)."""
        out: Dict[str, List[str]] = {}
        for a in getattr(self.case, "assertions", None) or []:
            if str(getattr(a, "kind", "")) in ("visible", "hidden"):
                sel = css_of(getattr(a, "locator", None))
                if sel:
                    out.setdefault(sel, []).append(str(a.id))
        return out

    async def sample_states(self, rec: CallRecord) -> None:
        """Right after an action, read (by code) whether each element a visible / hidden check names is shown, and keep it on the call
        (`CallRecord.states`). The agent often records its checks after all its steps; the page it looked at is then gone, but this
        reading was taken when it was there. Best effort, no new call number (the agent cites call numbers)."""
        sels = self._check_selectors()
        raw = self.raw.get("browser_evaluate")
        if not sels or raw is None or not rec.ok:
            return
        self.in_harness = True
        try:
            if rec.tool != "browser_navigate":
                await asyncio.sleep(0.8)  # a panel slides in over about half a second
            fn = SAMPLE_JS.replace("__SELECTORS__", json.dumps(list(sels)))
            try:
                result = await raw(args={"function": fn}, tool_context=None)
            except Exception:  # noqa: BLE001
                return
            if me.result_is_error(result):
                return
            body = (me.result_text(result) or "").split("### Result", 1)[-1].split("### Ran Playwright code", 1)[0].strip()
            val: Any = body
            for _ in range(3):
                if not isinstance(val, str):
                    break
                try:
                    val = json.loads(val)
                except ValueError:
                    return
            if not isinstance(val, dict):
                return
            states: Dict[str, Any] = {}
            for sel, ids in sels.items():
                st = val.get(sel)
                if isinstance(st, dict) and isinstance(st.get("shown"), bool):
                    for aid in ids:
                        states[aid] = {"shown": st["shown"], "why": str(st.get("why") or "")[:200]}
            if states:
                rec.states = states
                _write_json(self.case_dir / rec.file, rec.to_json())
        finally:
            self.in_harness = False

    def _sampled_state(self, aid: str, call_no: int) -> Optional[Dict[str, Any]]:
        """The reading taken after the latest action at or before the call the claim cites: the page the agent looked at."""
        for c in reversed(self.calls):
            if c.n <= call_no and c.states and aid in c.states:
                return {**c.states[aid], "call": c.n, "taken": "right after the action of call #%d" % c.n}
        return None

    async def read_state(self, aid: str) -> Optional[Dict[str, Any]]:
        """Read the real on-screen state of the element a visible / hidden claim points at (`claim.state = {shown, why, ref}`).
        Best effort: no ref, no `browser_evaluate`, a page that refuses script, or a ref that is gone leave the claim as it is."""
        claim = self.check_claims.get(aid)
        raw = self.raw.get("browser_evaluate")
        if not claim or raw is None or not self._wants_state(aid):
            return None
        sampled = self._sampled_state(aid, int(claim.get("call") or 0))
        if sampled:  # taken when the page looked as the agent says it did, not now
            claim["state"] = {"shown": sampled["shown"], "why": sampled["why"], "ref": self._state_ref(claim), "taken": sampled["taken"]}
            return claim["state"]
        ref = self._state_ref(claim)
        if not ref:
            return None
        self.in_harness = True
        try:
            wait = self.raw.get("browser_wait_for")
            if wait is not None:  # a panel slides in over about half a second
                try:
                    await wait(args={"time": 0.6}, tool_context=None)
                except Exception:  # noqa: BLE001 - the reading is still worth taking
                    pass
            args = {"function": STATE_JS, "target": ref, "element": "the element of the check"}
            t0 = time.monotonic()
            try:
                result = await raw(args=args, tool_context=None)
            except Exception as exc:  # noqa: BLE001
                result = {"content": [{"type": "text", "text": f"### Error\n{type(exc).__name__}: {str(exc)[:300]}"}], "isError": True}
            self.add_call("browser_evaluate", {"target": ref, "function": "(state of the element)"}, result, int((time.monotonic() - t0) * 1000),
                          harness=True)
            if me.result_is_error(result):
                return None
            data = parse_state(me.result_text(result) or "")
            if data is None:
                return None
            claim["state"] = {"shown": data["shown"], "why": str(data.get("why") or "")[:200], "ref": ref}
            return claim["state"]
        finally:
            self.in_harness = False

    def record_observation(self, kind: str, text: str, call: int = 0) -> Dict[str, Any]:
        """Report something you saw that the case did not ask about but a person should know: `discrepancy` (the page contradicts
        what the case describes), `console` (an error in the browser console), `network` (a failed request or a 4xx/5xx
        answer), `content` (content the case does not know), `other`. One short factual sentence, with the `[call #N]` it is from."""
        k = str(kind or "other").strip().lower()
        k = k if k in me.OBSERVATION_KINDS else "other"
        self.observations.append({"kind": k, "text": self.redact(str(text or ""))[:500], "call": self._call_no(call), "by": "executor"})
        return {"ok": True, "recorded": k}

    def finish_case(self, summary: str = "") -> Dict[str, Any]:
        """Call this when every step and check has a recorded result (or you cannot continue). It lists what is still missing the
        first time you call it; call it again to end the case as it is."""
        self.finish_asked += 1
        steps_left = [k for k in range(1, self.n_steps + 1) if k not in self.step_claims]
        checks_left = [v for v in self.assertion_ids.values() if v not in self.check_claims]
        if (steps_left or checks_left) and self.finish_asked == 1:
            return {"ok": False, "missing_steps": steps_left, "missing_checks": checks_left,
                    "note": "Record these (record_step / record_check) or call finish_case again to end the case with them missing."}
        self.finished = True
        self.summary = self.redact(str(summary or ""))[:600]
        return {"ok": True, "finished": True}

    def local_tools(self) -> List[Callable[..., Any]]:
        """The four local tools as plain functions bound to this recorder (ADK builds their schemas from the signatures)."""
        rec = self

        def record_step(step: int, status: str, call: int = 0, note: str = "") -> dict:
            return rec.record_step(step, status, call, note)

        async def record_check(assertion: str, status: str, call: int = 0, quote: str = "", observed: str = "", ref: str = "") -> dict:
            out = rec.record_check(assertion, status, call, quote, observed, ref)
            if out.get("ok"):
                aid = rec.assertion_ids.get(str(assertion or "").strip().upper())
                state = await rec.read_state(aid) if aid else None
                if state:
                    out["page_state"] = f"code read the element: {'shown' if state['shown'] else 'not shown'} ({state['why']})"
            return out

        def record_observation(kind: str, text: str, call: int = 0) -> dict:
            return rec.record_observation(kind, text, call)

        def finish_case(summary: str = "") -> dict:
            return rec.finish_case(summary)

        for fn, src in ((record_step, self.record_step), (record_check, self.record_check),
                        (record_observation, self.record_observation), (finish_case, self.finish_case)):
            fn.__doc__ = src.__doc__
        return [record_step, record_check, record_observation, finish_case]


def _safe_args(args: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in (args or {}).items():
        out[str(k)] = v if isinstance(v, (int, float, bool, type(None))) else (str(v)[:300] if not isinstance(v, (list, dict)) else v)
    return out


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")


# ======================================================================================================================
# the model's view of a result, and the wrapped tools
# ======================================================================================================================
def model_view(result: Any, rec: CallRecord, limit: int) -> Dict[str, Any]:
    """What the agent sees of one MCP result: text only, `[call #N]` first, the page snapshot inline (cut at `limit`
    characters; the saved evidence is whole), wrapped as untrusted data."""
    from src.retrieval.sandbox import sandbox_mcp_result

    text = rec.text
    snap = rec.snapshot
    if snap and _SNAPSHOT_LINK_LINE.search(text):
        shown = snap if len(snap) <= limit else snap[:limit] + f"\n... [snapshot cut: {limit} of {len(snap)} characters; use browser_find or scroll to see the rest]"
        text = _SNAPSHOT_LINK_LINE.sub("```yaml\n" + shown.replace("\\", "\\\\") + "\n```", text, count=1)
    elif snap and len(text) > limit + 2000:
        text = text[: limit + 2000] + f"\n... [output cut at {limit + 2000} of {len(text)} characters]"
    view = {"content": [{"type": "text", "text": f"[call #{rec.n}]\n{text}"}], "isError": not rec.ok}
    return sandbox_mcp_result(view, origin="mcp:playwright")


def recording_toolset_class() -> Any:
    from google.adk.tools.mcp_tool import McpToolset

    class RecordingToolset(McpToolset):
        """McpToolset whose tools record every call, refuse destructive clicks and answer in `model_view` form."""

        def __init__(self, *args: Any, recorder: CaseRecorder, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._recorder = recorder

        async def get_tools(self, readonly_context: Any = None) -> List[Any]:
            tools = await super().get_tools(readonly_context)
            wrapped = [wrap_tool(t, self._recorder) for t in tools]  # also keeps each tool's raw call (`recorder.raw`)
            return [t for t in wrapped if getattr(t, "name", "") not in HARNESS_TOOLS]

    return RecordingToolset


def wrap_tool(tool: Any, recorder: CaseRecorder) -> Any:
    """Make one MCP tool record its calls (idempotent)."""
    if getattr(tool, "_qa_exec_wrapped", False):
        return tool
    original = tool.run_async
    recorder.raw[getattr(tool, "name", "tool")] = original

    async def run_async(*, args: Dict[str, Any], tool_context: Any = None) -> Any:
        name = getattr(tool, "name", "tool")
        if name == "browser_click" and recorder.deny:
            label = ref_label(recorder.last_snapshot, args.get("target") or args.get("ref"))
            hit = deny_hit([label, str(args.get("element") or ""), str(args.get("target") or "")], recorder.deny)
            if hit:
                return recorder.refuse(name, args, f"a click on {label or args.get('element') or 'this control'!r} is a destructive action "
                                                   f"({hit!r} is on the deny list); the case is blocked", "destructive_click")
        why = unproductive_call(name, args, recorder)
        if why:
            return recorder.refuse(name, args, why[0], why[1])
        t0 = time.monotonic()
        try:
            result = await original(args=args, tool_context=tool_context)
        except Exception as exc:  # noqa: BLE001 - a failed call is evidence, not a crash of the case
            result = {"content": [{"type": "text", "text": f"### Error\n{type(exc).__name__}: {str(exc)[:400]}"}], "isError": True}
        rec = recorder.add_call(name, args, result, int((time.monotonic() - t0) * 1000))
        if name in NETWORK_AFTER and not recorder.in_harness:
            await recorder.read_network(rec)
        if name in SAMPLE_AFTER and not recorder.in_harness:
            await recorder.sample_states(rec)
        return model_view(result, rec, snapshot_chars())

    tool.run_async = run_async
    tool._qa_exec_wrapped = True
    return tool


# ======================================================================================================================
# the prompt
# ======================================================================================================================
_PLACEHOLDER = re.compile(r"\{\{\s*(?:(data|secret)\.([\w.\-]+)|(unique|run_id|chars:\d{1,4}))\s*\}\}")


def resolve_template(text: Any, *, data: Dict[str, str], unique: str, run_id: str, secret_names: Sequence[str] = ()) -> Tuple[str, bool]:
    """`{{data.x}}` -> the value, `{{unique}}`, `{{run_id}}` -> their values, `{{chars:N}}` -> N characters of filler text, `{{secret.x}}` -> the secret's NAME (the agent types the
    name; Playwright MCP types the value). Returns (text, uses_secret)."""
    used = False

    def repl(m: "re.Match[str]") -> str:
        nonlocal used
        kind, name, special = m.group(1), m.group(2), m.group(3)
        if special == "unique":
            return unique
        if special == "run_id":
            return run_id
        if special and special.startswith("chars:"):
            from src.qa_gen.agentic.models import filler_text

            return filler_text(int(special.split(":", 1)[1]))
        if kind == "secret":
            used = True
            return name
        return str(data.get(name, m.group(0)))

    return _PLACEHOLDER.sub(repl, str(text if text is not None else "")), used


def absolute_url(raw: str, base: str) -> str:
    raw = (raw or "").strip()
    if re.match(r"^https?://", raw, re.I):
        return raw
    return base.rstrip("/") + "/" + raw.lstrip("/")


def target_words(t: Dict[str, Any]) -> str:
    """The element as the executor can find it: what the live probe saw (role plus visible name, or the text it holds), else the
    map's name. A name taken from a class ("nav-toggle button") is not on the page, so the probe's words win."""
    live = t.get("live") if isinstance(t.get("live"), dict) else {}
    return str(live.get("described") or t.get("name") or "")


def _target_hint(case_step: Any, targets: Dict[str, Any]) -> str:
    """The element in words. No selector goes to the agent: it finds the element in the page's accessibility tree."""
    tid = getattr(case_step, "target", None)
    t = targets.get(str(tid)) if tid else None
    if not t:
        return str(tid or "")
    nm = target_words(t)
    return f"the {nm}" if nm else ""


def case_prompt(case: Any, *, base_url: str, data: Dict[str, str], unique: str, run_id: str, targets: Dict[str, Any],
                writes_allowed: bool) -> Tuple[str, bool]:
    """The task for one case (text) and whether it uses a secret."""
    uses_secret = False
    L: List[str] = [f"# Case {case.id}: {case.title}", f"Type: {case.type}; priority: {case.priority}", f"Site: {base_url}", ""]

    def fill(text: Any) -> str:
        nonlocal uses_secret
        out, used = resolve_template(text, data=data, unique=unique, run_id=run_id)
        uses_secret = uses_secret or used
        return out

    if case.preconditions:
        L += ["## Preconditions (facts about the site; do not try to create them)"] + [f"- {fill(p)}" for p in case.preconditions] + [""]
    if case.state_requirements or case.setup:
        L += ["## State and setup"] + [f"- {fill(p)}" for p in [*case.state_requirements, *case.setup]] + [""]
    L.append("## Steps (record each with record_step)")
    L.append("(Find each element by its role and its visible name or text in the page snapshot. A word in brackets or a name like "
             "nav-toggle is not on the page. If a name fits two elements, e.g. a mobile and a desktop copy, take the one that is "
             "shown at this window size.)")
    for i, s in enumerate(case.steps, 1):
        line = f"{i}. {s.action}"
        if s.action == "goto" and s.url:
            line += f" {absolute_url(fill(s.url), base_url)}"
        hint = _target_hint(s, targets)
        if hint:
            line += f" on {hint}"
        if s.data not in (None, ""):
            value = fill(s.data)
            line += f" with the value {json.dumps(value, ensure_ascii=False)}"
            if "{{secret." in str(s.data):
                line += " (this is a SECRET NAME: type exactly this name, the tool puts the real value in)"
        if s.note:
            line += f"  -- {fill(s.note)}"
        L.append(line)
    seen_words: List[str] = []
    for tid in dict.fromkeys([*(getattr(case.trace, "ui_target_ids", None) or []), *[str(x.target) for x in case.steps if x.target],
                              *[str(a.target) for a in case.assertions if a.target]]):
        t = targets.get(str(tid))
        live = (t or {}).get("live") if isinstance((t or {}).get("live"), dict) else {}
        w = str(live.get("described") or "")
        if w and w not in seen_words:
            seen_words.append(w + (" (off-screen until something opens it)" if live.get("hidden_by") else ""))
    if seen_words:
        L += ["", "## The elements this case uses, as a probe of the live page found them (before your run)",
              "An element with no visible name is a real control: an icon-only button is `button [ref=..]` in the snapshot with only an "
              "icon inside it. Pick it by where it is."] + [f"- {w}" for w in seen_words]
    L += ["", "## Checks (record each with record_check; the expected result is fixed, you only look)"]
    for a in case.assertions:
        exp = me.expected_text(a)
        line = f"- {a.id} [{a.kind}{', must NOT hold' if a.negate else ''}]"
        if getattr(a, "after_step", None):
            line += f" (look right after step {a.after_step}, before the next step)"
        t = targets.get(str(a.target)) if a.target else None
        if t and target_words(t):
            line += f" on the {target_words(t)}"
        elif a.target:
            line += f" on {a.target}"
        if exp is not None:
            line += f": expected {json.dumps(fill(exp), ensure_ascii=False)}"
        elif a.derived is not None:
            line += f": expected is computed: {a.derived.formula} (inputs: {json.dumps(a.derived.inputs, ensure_ascii=False)[:300]}); compute it from the values on the page"
        if a.attribute:
            line += f" (attribute {a.attribute})"
        if a.says:
            line += f" -- {fill(a.says)}"
        if a.kind in ("visible", "hidden"):
            line += " [give `ref` in record_check: the element's [ref=eNN] from a fresh snapshot; code reads its real state]"
        L.append(line)
    if case.cleanup:
        L += ["", "## Cleanup (do after the checks)"] + [f"- {fill(c)}" for c in case.cleanup]
    L += ["", "Writes to the site are " + ("allowed on this test environment only where the case asks for them." if writes_allowed
                                           else "NOT allowed in this run: requests that change data are blocked."),
          "Start now. Record every step and every check as you go, then call finish_case."]
    return "\n".join(L), uses_secret


# ======================================================================================================================
# running one case
# ======================================================================================================================
@dataclass
class CaseHandle:
    """What a scripted driver (tests, offline replays) gets instead of an LLM: the recorder and the wrapped tools."""

    case: Any
    recorder: CaseRecorder
    tools: Dict[str, Any]

    async def call(self, tool: str, args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if tool not in self.tools:
            raise KeyError(f"tool {tool} is not available to the executor")
        return await self.tools[tool].run_async(args=args or {}, tool_context=None)


Driver = Callable[[CaseHandle], Awaitable[None]]
ToolFactory = Callable[[Launch, CaseRecorder], Awaitable[Tuple[Dict[str, Any], Callable[[], Awaitable[None]]]]]


async def _open_real(launch: Launch, recorder: CaseRecorder) -> Tuple[Dict[str, Any], Callable[[], Awaitable[None]], Any]:
    from google.adk.tools.mcp_tool import StdioConnectionParams
    from mcp import StdioServerParameters

    command, args = "npx", launch.args()
    if sys.platform == "win32":
        command, args = "cmd", ["/c", "npx", *args]
    params = StdioConnectionParams(server_params=StdioServerParameters(command=command, args=args, env=launch.env() or None,
                                                                          cwd=str(launch.workspace)),
                                   timeout=float(_env_int("QA_EXECUTOR_START_TIMEOUT", 180, 10)))
    toolset = recording_toolset_class()(connection_params=params, tool_filter=[*ALLOWED_TOOLS, *HARNESS_TOOLS], recorder=recorder)
    tools = {t.name: t for t in await toolset.get_tools()}

    async def close() -> None:
        try:
            await toolset.close()
        except Exception:  # noqa: BLE001 - closing a dead server must not fail the case
            pass

    return tools, close, toolset


def build_agent(case: Any, recorder: CaseRecorder, toolset: Any, log: Any, *, provider_name: Optional[str] = None,
                model_name: Optional[str] = None) -> Any:
    from google.adk.agents import LlmAgent

    from src.providers.registry import get_provider_registry
    from src.providers.temperature import factual_generate_config
    from src.qa_gen.agentic.researcher import bound_model, run_budget
    from src.retrieval.sandbox import SOURCE_DATA_RULE
    from src.skill_loader import load_skill

    # provider_name / model_name are already resolved by `models_to_try` (stage config or the provider's default)
    model = bound_model(get_provider_registry().get_adk_model(provider_name=provider_name, model_name=model_name), stage=STAGE)
    instruction = load_skill("testgen-executor", fallback="Run the case in the browser and record every step and check.")
    instruction += f"\n\n{SOURCE_DATA_RULE}"
    budget = run_budget(tool_budget())
    callbacks = executor_callbacks(log, budget)
    return LlmAgent(name=AGENT_NAME, model=model,
                    description="Stage 5 of test generation: runs one case in a browser through Playwright MCP and reports what it saw.",
                    instruction=lambda _ctx, _text=instruction: _text, tools=[toolset, *recorder.local_tools()],
                    generate_content_config=factual_generate_config(), **callbacks)


def executor_callbacks(log: Any, budget: Any) -> Dict[str, Any]:
    """ADK callbacks of the executor: the tool budget, the active-time deadline (then tools are removed and the agent is told to
    stop), tool errors as results, and the call log. Browser calls are recorded by `wrap_tool`, not here."""
    from src.qa_gen.agentic.researcher import (_safe, force_final, forced_reason, is_forced, strip_tools, supports_on_tool_error,
                                               tool_error_callback)

    log.budget = budget
    budget._qa_log = log

    def before_model(callback_context: Any, llm_request: Any) -> None:
        deadline = log.deadline
        if deadline is not None and not is_forced(log) and deadline.soft_reached():
            force_final(log, f"time limit of {deadline.seconds:.0f} s reached")
        if is_forced(log):
            strip_tools(llm_request, f"STOP: {forced_reason(log)}. Tools are no longer available. Reply with one short sentence; "
                                     "what you did not record stays unrecorded.")
            return None
        return budget.before_model(callback_context, llm_request)

    kwargs: Dict[str, Any] = {
        "before_tool_callback": [_safe(budget.before_tool)],
        "after_tool_callback": [_safe(log.after_tool)],
        "before_model_callback": _safe(before_model, label="before_model"),
    }
    if supports_on_tool_error():
        kwargs["on_tool_error_callback"] = tool_error_callback
    return kwargs


NUDGE = ("You have not finished. Missing results: steps {steps}; checks {checks}. Do them now (or record them as not_found / "
         "blocked / not_observable with the reason) and call finish_case.")


async def run_case(case: Any, recorder: CaseRecorder, launch: Launch, prompt: str, *, driver: Optional[Driver] = None,
                   tool_factory: Optional[Callable[..., Any]] = None, provider_name: Optional[str] = None,
                   model_name: Optional[str] = None, seconds: Optional[int] = None) -> Dict[str, Any]:
    """Run one case's session. Returns `{"stop_reason", "agent": {...stats}}`. Never raises for an agent or server failure: the
    reason is returned and the verdict is decided from what was recorded."""
    info: Dict[str, Any] = {"stop_reason": None, "agent": {}}
    close: Callable[[], Awaitable[None]] = _noop
    try:
        if tool_factory is not None:
            tools, close = await tool_factory(launch, recorder)
            toolset = None
        else:
            tools, close, toolset = await _open_real(launch, recorder)
    except Exception as exc:  # noqa: BLE001 - the server did not start: the case is blocked with the reason
        info["stop_reason"] = f"the browser server did not start: {type(exc).__name__}: {str(exc)[:300]}"
        info["start_failed"] = True
        return info
    try:
        if driver is not None:
            await driver(CaseHandle(case, recorder, tools))
        else:
            await _run_agent(case, recorder, toolset, prompt, info, provider_name=provider_name, model_name=model_name, seconds=seconds)
        await _harness_evidence(recorder, tools)
    except Exception as exc:  # noqa: BLE001
        info["stop_reason"] = info["stop_reason"] or f"{type(exc).__name__}: {str(exc)[:300]}"
    finally:
        await close()
    return info


async def _noop() -> None:
    return None


_UNAVAILABLE = re.compile(r"DEGRADED function|function [^\n]{0,60}cannot be invoked|\b410\b|model[^\n]{0,80}(not found|does not exist|retired|deprecated)", re.I)


_UNAVAILABLE_MODELS: set = set()  # (provider, model) pairs that could not answer in this process


def error_text(exc: BaseException) -> str:
    """The text of an error and of the errors under it (ADK wraps the provider's error), including the provider's response body:
    litellm's own message is only `Error code: 400`."""
    parts: List[str] = []
    seen = set()
    cur: Optional[BaseException] = exc
    for _ in range(6):
        if cur is None or id(cur) in seen:
            break
        seen.add(id(cur))
        parts.append(str(cur))
        body = getattr(cur, "body", None)
        if body:
            parts.append(str(body))
        text = getattr(getattr(cur, "response", None), "text", None)
        if isinstance(text, str) and text:
            parts.append(text[:500])
        cur = cur.__cause__ or cur.__context__
    return " | ".join(p for p in parts if p)


def model_unavailable(exc: BaseException) -> bool:
    """A model that cannot answer at all (retired, or DEGRADED at the provider), as opposed to a rate limit or a bad request."""
    try:
        from src.providers.model_fallback import is_gone_error

        if is_gone_error(exc):
            return True
    except Exception:  # noqa: BLE001
        pass
    return bool(_UNAVAILABLE.search(error_text(exc)))


def models_to_try(provider_name: Optional[str], model_name: Optional[str]) -> List[Tuple[Optional[str], Optional[str]]]:
    """The stage's model first, then the provider's default model (None = the registry default): an explicit stage model has no
    fallback of its own, so a model that is DEGRADED at the provider would block every case."""
    try:
        from src.providers.model_fallback import stage_model, stage_provider

        first = (stage_provider(STAGE, provider_name), stage_model(STAGE, model_name))
    except Exception:  # noqa: BLE001
        first = (provider_name, model_name)
    out: List[Tuple[Optional[str], Optional[str]]] = [first]
    if not model_name and first[1]:
        out.append((first[0], None))
    return out


async def _run_agent(case: Any, recorder: CaseRecorder, toolset: Any, prompt: str, info: Dict[str, Any], *, provider_name: Optional[str],
                     model_name: Optional[str], seconds: Optional[int]) -> None:
    from src.qa_gen.agentic.researcher import CallLog, Deadline, _run, grant_calls, run_bounded

    attempts = models_to_try(provider_name, model_name)
    attempts = [a for a in attempts if a not in _UNAVAILABLE_MODELS] or attempts[-1:]  # skip a model already found unavailable
    for k, (prov, model) in enumerate(attempts):
        log = CallLog(label=f"executor {case.id}")
        info["model"] = f"{prov or 'default'}:{model or 'default'}"
        try:
            agent = build_agent(case, recorder, toolset, log, provider_name=prov, model_name=model)
        except Exception as exc:  # noqa: BLE001 - no key, unknown provider: the case is blocked with the reason
            info["stop_reason"] = f"the executor model could not be set up: {type(exc).__name__}: {str(exc)[:300]}"
            return
        deadline = Deadline(float(seconds or case_seconds()), hard_factor=2.0)

        async def flow(turn: Any, log: Any = log, deadline: Any = deadline) -> None:
            await turn(prompt)
            if not recorder.finished:
                steps = [i for i in range(1, recorder.n_steps + 1) if i not in recorder.step_claims]
                checks = [v for v in recorder.assertion_ids.values() if v not in recorder.check_claims]
                if (steps or checks) and not deadline.soft_reached() and recorder.calls:
                    grant_calls(log, 12)
                    await turn(NUDGE.format(steps=steps or "none", checks=checks or "none"))

        try:
            await run_bounded(agent, flow, deadline, log)
            info["stop_reason"] = None
        except asyncio.TimeoutError:
            info["stop_reason"] = f"the case reached its time limit ({deadline.hard_seconds:.0f} s of active time)"
        except Exception as exc:  # noqa: BLE001 - a model/API failure ends the case, what was recorded stays
            if model_unavailable(exc) and not recorder.calls and k + 1 < len(attempts):
                _UNAVAILABLE_MODELS.add((prov, model))
                info.setdefault("model_fallback", []).append({"from": info["model"], "why": error_text(exc)[:200]})
                continue
            info["stop_reason"] = f"the executor model failed: {type(exc).__name__}: {error_text(exc)[:300]}"
        if log.final_forced and not info["stop_reason"] and not recorder.finished:
            info["stop_reason"] = log.final_forced
        info["agent"] = log.stats()
        return


async def _harness_evidence(recorder: CaseRecorder, tools: Dict[str, Any]) -> None:
    """After the agent: the console, the network and a screenshot of the session, collected by code (calls flagged `harness`)."""
    if not recorder.calls:
        return
    recorder.in_harness = True
    try:
        for name, args in (("browser_console_messages", {"level": "error"}), ("browser_network_requests", {"static": False, "all": True}),
                           ("browser_take_screenshot", {"type": "png"})):
            tool = tools.get(name)
            if tool is None:
                continue
            try:
                await tool.run_async(args=args, tool_context=None)
            except Exception:  # noqa: BLE001 - evidence is best effort
                continue
    finally:
        recorder.in_harness = False


# ======================================================================================================================
# evidence files and the case row
# ======================================================================================================================
_FAILED = re.compile(r"\[(?P<m>[A-Z]+)\]\s+(?P<u>\S+)\s+=>\s+\[FAILED\]\s*(?P<why>.*)")
_CONSOLE_LINE = re.compile(r"^\s*-\s*\[(?P<t>[A-Za-z]+)\]\s*(?P<m>.*)$")


def console_rows(calls: Sequence[CallRecord]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for c in calls:
        if c.tool != "browser_console_messages":
            continue
        for line in (c.text or "").splitlines():
            m = _CONSOLE_LINE.match(line)
            if m and len(rows) < 100:
                rows.append({"type": m.group("t").lower(), "text": m.group("m")[:500], "call": c.n})
    return rows


def network_rows(calls: Sequence[CallRecord], guard_blocks: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    seen = set()
    for c in calls:
        for blob in (c.network, c.text if c.tool == "browser_network_requests" else None):
            for m in me._STATUS.finditer(blob or ""):
                key = (m.group("m"), m.group("u"), m.group("s"))
                if key in seen or len(rows) >= 300:
                    continue
                seen.add(key)
                rows.append({"method": m.group("m"), "url": m.group("u")[:300], "status": int(m.group("s")), "call": c.n})
            for m in _FAILED.finditer(blob or ""):
                key = (m.group("m"), m.group("u"), "failed")
                if key in seen or len(rows) >= 300:
                    continue
                seen.add(key)
                rows.append({"method": m.group("m"), "url": m.group("u")[:300], "failure": m.group("why")[:200], "call": c.n})
    for b in guard_blocks:
        rows.append({"method": b.get("method"), "url": b.get("url"), "failure": f"blocked: {b.get('reason')}",
                     "navigation": b.get("navigation")})
    return rows


def read_guard_log(path: Path) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    except OSError:
        pass
    return out


def screenshot_of(recorder: CaseRecorder) -> Optional[Path]:
    for c in reversed(recorder.calls):
        if c.tool == "browser_take_screenshot":
            m = re.search(r"\]\((?P<p>[^)]+\.(?:png|jpe?g))\)", c.text or "")
            if m:
                p = (recorder.workspace / m.group("p")).resolve()
                if str(p).startswith(str(recorder.workspace.resolve())) and p.is_file():
                    return p
    return None


def judge_case(case: Any, recorder: CaseRecorder, info: Dict[str, Any], guard_blocks: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """claims + evidence -> `{verdict..., steps, asserts, observations}` (pure given the recorder)."""
    calls = recorder.calls
    steps = [me.evaluate_step(i, s, recorder.step_claims.get(i), calls) for i, s in enumerate(case.steps, 1)]
    checks = [me.evaluate_check(a, recorder.check_claims.get(str(a.id)), calls) for a in case.assertions]
    guard = list(guard_blocks) + list(recorder.refused)
    v = me.classify(case, steps, checks, calls, finished=recorder.finished, guard_blocks=guard, stop_reason=info.get("stop_reason"),
                    case_steps=case.steps)
    destructive = next((r for r in recorder.refused if r.get("reason") == "destructive_click"), None)
    if destructive is not None and v["verdict"] != "pass":
        v = me._verdict("blocked", f"a destructive click was refused: {destructive['why']}", "high", blocked_kind="destructive")
    if info.get("start_failed"):
        v = me._verdict("blocked", info["stop_reason"], "high", blocked_kind="runner")
    return {**v, "steps": steps, "asserts": checks}


# ======================================================================================================================
# the stage
# ======================================================================================================================
def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _secrets_used(case: Any, exec_data: Any) -> Dict[str, str]:
    """The secrets (name -> value) a case's text mentions as `{{secret.name}}`: only those go into the case's `--secrets` file."""
    try:
        blob = json.dumps(case.model_dump(), ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001
        blob = str(case)
    names = {m.group(2) for m in _PLACEHOLDER.finditer(blob) if m.group(1) == "secret"}
    return {n: exec_data.secrets[n] for n in sorted(names) if n in exec_data.secrets}


def _ui_targets(run_dir: Path) -> Dict[str, Any]:
    try:
        data = json.loads((run_dir / "ui_map.json").read_text(encoding="utf-8"))
        return {str(t.get("id")): t for t in data.get("targets") or [] if isinstance(t, dict)}
    except (OSError, ValueError):
        return {}


def setting_off_reason(case: Any, run_dir: Path) -> Optional[str]:
    """A case whose every element is decided by an admin setting, and the live probe found none of them on the page: the setting is
    off on this site (seen: the cookie notice banner of a store with cookie restriction off). Nothing can be tested there, so the case
    is blocked with that reason, not run; a model asked to check a banner that is not on the page can only say it is absent."""
    try:
        data = json.loads((run_dir / "ui_map.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    tmap = {str(t.get("id")): t for t in data.get("targets") or [] if isinstance(t, dict)}
    ids = [t for t in dict.fromkeys([getattr(s, "target", None) for s in case.steps] + [getattr(a, "target", None) for a in case.assertions])
           if t and str(t) in tmap]
    if not ids:
        return None
    dep = {str(x.get("target")): x for x in (data.get("validation") or {}).get("config_dependent") or [] if isinstance(x, dict)}

    def conditions(i: Any) -> List[str]:  # what the code says decides whether the element is rendered at all
        return [c.strip() for c in tmap[str(i)].get("shown_when") or [] if isinstance(c, str) and c.strip().startswith("if ")]

    if any(str(i) not in dep and not conditions(i) for i in ids):
        return None
    if any((tmap[str(i)].get("live") or {}).get("count") or not (tmap[str(i)].get("live") or {}).get("matches_nothing") for i in ids):
        return None  # the probe saw one of them, or did not look
    settings = sorted({str(d.get("setting")) for i in ids for d in (dep.get(str(i)) or {}).get("defaults") or [] if d.get("setting")})
    names = ", ".join(str(tmap[str(i)].get("name") or i) for i in ids)
    if settings:
        what = f"the admin setting {', '.join(settings)}"
    else:
        conds = list(dict.fromkeys(c[3:90] for i in ids for c in conditions(i)))[:2]
        what = "the condition the code puts on it (" + "; ".join(conds) + ")"
    return (f"not testable on this site: {what} appears not to hold on the live store (the live probe found none of: {names}); "
            "turn it on, or run against a site where it is on")


def _login(run_dir: Path, *, es: Any, ed: Any, profile: Any, base: str, settings: Any, exec_data: Any, run_id: str,
           runner: Optional[Callable[..., Any]]) -> Dict[str, Any]:
    """Log in once with `tools/testgen_runner/login.mjs` (a fixed script, not a generated test; secrets come from the
    environment, never from the model) and save the session as a storage state the MCP browsers start from. Returns the `login`
    block."""
    from src.qa_gen.agentic.node_runner import runner_dir, runner_ready

    storage_rel = "artifacts/_auth/storage_state.json"
    state = run_dir / storage_rel
    if state.is_file():
        state.unlink()  # a failed login must not leave an old session behind
    try:
        cfg = ed.login_config(profile, base_url=base, storage_state=storage_rel, data=exec_data.data,
                              timeout_ms=int((getattr(settings, "timeouts", None) or {}).get("login_ms") or 15000))
    except ValueError as exc:
        raise es.ExecuteError(f"Auth profile {profile.name!r} cannot be used: {exc}") from None
    cfg["storage_state"] = str(state.resolve())
    (run_dir / "artifacts" / "_auth").mkdir(parents=True, exist_ok=True)
    if runner is None:
        ready, why = runner_ready()
        if not ready:
            raise es.ExecuteError(f"The Playwright runner is not ready (it runs the login): {why}")
    cfg_path, out_path = (run_dir / "artifacts" / "_auth" / n for n in ("login_in.json", "login_out.json"))
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")  # no secret value: only the names of environment variables
    out_path.unlink(missing_ok=True)
    env = dict(os.environ)
    env.update(ed.runner_env(exec_data, unique=os.getenv("TESTGEN_UNIQUE") or "login", run_id=run_id))
    env.update({"NO_COLOR": "1", "FORCE_COLOR": "0"})
    cmd = ["node", "login.mjs", str(cfg_path.resolve()), str(out_path.resolve())]
    try:
        res = es._as_runner_result((runner or es.default_runner)(cmd, cwd=runner_dir() if runner is None else run_dir, env=env,
                                                                  timeout=min(es._timeout_seconds(), 300.0)))
    except Exception as exc:  # noqa: BLE001
        res = es.RunnerResult(-1, "", f"runner failed to start: {type(exc).__name__}: {exc}")
    finally:
        cfg_path.unlink(missing_ok=True)
    logs = run_dir / "logs"
    logs.mkdir(exist_ok=True)
    (logs / "login.stdout.log").write_text(ed.redact(res.stdout[-es.LOG_LIMIT:], exec_data), encoding="utf-8")
    (logs / "login.stderr.log").write_text(ed.redact(res.stderr[-es.LOG_LIMIT:], exec_data), encoding="utf-8")
    result = es._read_json(out_path)
    out_path.unlink(missing_ok=True)
    info: Dict[str, Any] = {"profile": profile.name, "status": "ok", "reason": None}
    if not isinstance(result, dict):
        tail = (res.stderr or res.stdout or "").strip().splitlines()
        why = "the login script timed out" if res.timed_out else (ed.redact(tail[-1], exec_data) if tail else "the login script gave no result")
        info.update(status="failed", reason=why[:300])
    elif not result.get("ok"):
        info.update(status="failed", reason=ed.redact(str(result.get("reason") or "no reason given"), exec_data)[:300])
    elif not state.is_file():
        info.update(status="failed", reason="the login did not save a session")
    else:
        os.chmod(state, 0o600)
    return info


def execute_mcp(run_dir: Path, case_set: Any, *, settings: Any, base: str, allowed_hosts: List[str], allow_writes: bool, exec_data: Any,
                profile: Any, login_missing: List[str], only: List[str], headed: bool, fresh_login: bool, t_start: str, started: float,
                test_data: Optional[Path], project_id: str, ed: Any, render_report: Callable[..., str],
                driver: Optional[Driver] = None, tool_factory: Optional[Callable[..., Any]] = None,
                login_runner: Optional[Callable[..., Any]] = None, provider_name: Optional[str] = None,
                model_name: Optional[str] = None, seconds: Optional[int] = None, progress: bool = True) -> Dict[str, Any]:
    """Stage 5: the AI executor. Writes `execution.json`, `report.md` and `artifacts/<case>/` evidence; see `execute_stage`."""
    from src.qa_gen.agentic import execute_stage as es

    cases = list(case_set.cases)
    missing = ed.missing_for_cases(cases, exec_data)
    decisions = es.decide_cases(cases, only=only, allow_writes=allow_writes, missing=missing, login_missing=login_missing)
    runnable = [c.id for c in cases if decisions[c.id].get("state") == "runnable"]
    by_case = {c.id: c for c in cases}
    previous = es._read_json(run_dir / "execution.json") if only else None
    es._clean_previous(run_dir, runnable if only else [c.id for c in cases])
    shutil.rmtree(run_dir / "artifacts" / "_mcp", ignore_errors=True)

    storage_rel = "artifacts/_auth/storage_state.json" if profile else None
    reuse = bool(profile and not fresh_login and ed.storage_state_fresh(run_dir / storage_rel))
    login_info: Dict[str, Any] = {"profile": profile.name if profile else None, "status": "none", "reason": None}
    if profile:
        if reuse:
            login_info["status"] = "reused"
        elif login_missing:
            login_info.update(status="blocked", reason="needs test data " + ", ".join(login_missing))
        elif not runnable:
            login_info["status"] = "not run"
        else:
            login_info = _login(run_dir, es=es, ed=ed, profile=profile, base=base, settings=settings, exec_data=exec_data,
                                run_id=case_set.run_id, runner=login_runner)
    login_ok = login_info["status"] in ("ok", "reused")

    unique = os.getenv("TESTGEN_UNIQUE") or (datetime.now(timezone.utc).strftime("%m%d%H%M%S") + os.urandom(2).hex())
    deny = [] if getattr(settings, "destructive_actions", "deny") == "allow" else list(getattr(settings, "deny_click_text", None) or [])
    write_paths = es.write_paths(settings, exec_data)
    targets = _ui_targets(run_dir)
    timeouts = dict(getattr(settings, "timeouts", None) or {})
    hosts = host_rules(base, allowed_hosts)
    redact = lambda t: ed.redact(t, exec_data)  # noqa: E731
    totals = {"tool_calls": 0, "cases_run": 0}
    run_ctx = es._fc().RunContext.from_ui_map(es._read_json(run_dir / "ui_map.json") or {})
    inputs = es.run_inputs(run_dir, case_set)
    rows: List[Dict[str, Any]] = []
    for c in cases:
        dec = decisions[c.id]
        case_row: Dict[str, Any]
        if dec.get("state") == "runnable" and profile and not login_ok:
            dec = es._verdict("blocked", f"login failed ({redact(login_info.get('reason') or 'no reason given')})", "high", blocked_kind="login")
        if dec.get("state") == "runnable":
            off = setting_off_reason(c, run_dir)
            if off:
                dec = es._verdict("blocked", off, "high", blocked_kind="setting_off")
        if dec.get("state") == "runnable":
            case_row = _run_one(c, run_dir, base=base, hosts=hosts, allow_writes=allow_writes, write_paths=write_paths, deny=deny,
                                exec_data=exec_data, ed=ed, redact=redact, unique=unique, run_id=case_set.run_id, targets=targets,
                                storage=(run_dir / storage_rel) if profile and login_ok else None, headed=headed, timeouts=timeouts,
                                driver=driver, tool_factory=tool_factory, provider_name=provider_name, model_name=model_name,
                                seconds=seconds, progress=progress, totals=totals, es=es)
        else:
            case_row = _row(c, dec, run_dir=run_dir)
        case_row["case_hash"] = inputs["case_hashes"].get(c.id)
        kept = es._carried(case_row, previous, only)
        if kept is not None:
            kept.pop("spec", None)
            kept["evidence"] = {k: v for k, v in (kept.get("evidence") or {}).items() if (run_dir / v).is_file()}
        rows.append(kept or case_row)

    for r in rows:
        if r["verdict"] in es.FAILING and r["id"] in by_case and not r.get("carried_from"):
            got = es.failed_requirements(by_case[r["id"]], r, run_ctx, case_set.facts or [])
            if got is not None:
                r["requirements_failed"] = got
    missing_data: Dict[str, List[str]] = {}
    for cid, names in missing.items():
        for n in names:
            missing_data.setdefault(n, []).append(cid)
    for n in login_missing:
        missing_data.setdefault(n, []).append(f"login:{profile.name}")
    missing_data = {k: missing_data[k] for k in sorted(missing_data)}
    counts = {v: sum(1 for r in rows if r["verdict"] == v) for v in es.VERDICTS}
    used = sorted({str(r["model"]) for r in rows if r.get("model")})
    model = ", ".join(used) or _executor_model(provider_name, model_name)  # the model(s) that really answered, else the configured one
    execution = {
        "schema": 1, "run_id": case_set.run_id, "project": project_id, "base_url": base, "mode": "executed", "engine": "mcp",
        "settings": {"allowed_hosts": allowed_hosts, "allow_writes": allow_writes, "only": only or None, "headed": headed,
                     "fresh_login": fresh_login, "auth": profile.name if profile else None,
                     "destructive_actions": getattr(settings, "destructive_actions", "deny"),
                     "deny_click_text": list(getattr(settings, "deny_click_text", None) or []), "timeouts": timeouts,
                     "case_seconds": seconds or case_seconds(), "tool_budget": tool_budget(),
                     "test_data": {"source": str(test_data) if test_data else None, "data_names": sorted(exec_data.data),
                                   "secret_names": sorted(exec_data.secrets), "missing_secrets": sorted(exec_data.missing_secrets)}},
        "runner": {"engine": "mcp", "server": f"@playwright/mcp@{mcp_version()}", "model": model,
                   "tools": list(ALLOWED_TOOLS), "tool_calls": totals["tool_calls"], "cases_run": totals["cases_run"],
                   "duration_s": round(time.monotonic() - started, 2), "exit_code": None, "timed_out": False},
        "login": login_info, "inputs": inputs,
        "summary": {"counts": counts, "total": len(rows), "flaky": [], "failing": [r["id"] for r in rows if r["verdict"] in es.FAILING]},
        "missing_data": missing_data,
        "timings": {"started": t_start, "finished": _now(), "duration_s": round(time.monotonic() - started, 2)},
        "cases": rows,
    }
    try:
        (run_dir / "artifacts" / "_mcp").rmdir()  # the per-case session folders are gone; the empty parent too
    except OSError:
        pass
    execution = ed.redact_tree(execution, exec_data)
    es._write_json(run_dir / "execution.json", execution)
    (run_dir / "report.md").write_text(ed.redact(render_report(case_set, execution), exec_data), encoding="utf-8")
    storage = run_dir / "artifacts" / "_auth" / "storage_state.json"
    if storage.is_file():
        os.chmod(storage, 0o600)
        os.chmod(storage.parent, 0o700)
    return ed.redact_tree({"mode": "executed", "engine": "mcp", "run_dir": str(run_dir), "base_url": base,
                           "execution_path": str(run_dir / "execution.json"), "report_path": str(run_dir / "report.md"),
                           "counts": counts, "cases": [{"id": r["id"], "verdict": r["verdict"], "reason": r["reason"], "flaky": r["flaky"]} for r in rows],
                           "failing": execution["summary"]["failing"], "missing_data": missing_data, "login": login_info}, exec_data)


def _executor_model(provider_name: Optional[str], model_name: Optional[str]) -> Optional[str]:
    try:
        from src.providers.model_fallback import stage_model, stage_provider

        return f"{stage_provider(STAGE, provider_name) or 'default'}:{stage_model(STAGE, model_name) or 'default'}"
    except Exception:  # noqa: BLE001
        return None


def _row(case: Any, v: Dict[str, Any], *, run_dir: Path, steps: Optional[List[Dict[str, Any]]] = None, asserts: Optional[List[Dict[str, Any]]] = None,
         evidence: Optional[Dict[str, str]] = None, duration_ms: int = 0, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    row = {"id": case.id, "title": case.title, "type": case.type, "priority": case.priority, "requirement_ids": list(case.requirement_ids),
           "verdict": v["verdict"], "reason": v["reason"], "confidence": v["confidence"], "blocked_kind": v.get("blocked_kind"),
           "flaky": False, "failed_step": v.get("failed_step"), "failed_asserts": v.get("failed_asserts") or [],
           "hints": v.get("hints") or [], "evidence": evidence or {}, "steps": steps or [], "asserts": asserts or [],
           "duration_ms": duration_ms, "attempts": 1 if steps or asserts else 0, "engine": "mcp"}
    row.update(extra or {})
    return row


def _run_one(case: Any, run_dir: Path, *, base: str, hosts: List[str], allow_writes: bool, write_paths: List[str], deny: List[str],
             exec_data: Any, ed: Any, redact: Callable[[str], str], unique: str, run_id: str, targets: Dict[str, Any],
             storage: Optional[Path], headed: bool, timeouts: Dict[str, int], driver: Optional[Driver],
             tool_factory: Optional[Callable[..., Any]], provider_name: Optional[str], model_name: Optional[str], seconds: Optional[int],
             progress: bool, totals: Dict[str, int], es: Any) -> Dict[str, Any]:
    """One case: a fresh session, the agent, the evidence files, the verdict row."""
    name = es.safe_name(case.id)
    case_dir = run_dir / "artifacts" / name
    work = run_dir / "artifacts" / "_mcp" / name
    shutil.rmtree(case_dir, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    case_dir.mkdir(parents=True, exist_ok=True)
    guard_log = work / "guard.jsonl"
    guard_file = work / "guard.ts"
    guard_file.write_text(render_guard(hosts=hosts, allow_writes=allow_writes, write_paths=write_paths, log_file=str(guard_log)), encoding="utf-8")
    prompt, _uses_secret = case_prompt(case, base_url=base, data=dict(exec_data.data), unique=unique, run_id=run_id, targets=targets,
                                       writes_allowed=allow_writes)
    secrets = _secrets_used(case, exec_data)
    secrets_file = None
    if secrets:
        secrets_file = work / "secrets.env"
        write_secrets_file(secrets_file, secrets)
    launch = Launch(workspace=work, guard_file=guard_file, secrets_file=secrets_file, storage_state=storage, headed=headed,
                    action_ms=int(timeouts.get("action_ms") or 10000))
    label = f"executor {case.id}"
    recorder = CaseRecorder(case, workspace=work, case_dir=case_dir, redact=redact, deny_click_text=deny,
                            progress=(lambda m: print(f"[{label}] {m}", file=sys.stderr, flush=True)) if progress else None)
    t0 = time.monotonic()
    try:
        info = asyncio.run(run_case(case, recorder, launch, prompt, driver=driver, tool_factory=tool_factory,
                                    provider_name=provider_name, model_name=model_name, seconds=seconds))
    finally:
        if secrets_file is not None:
            try:
                secrets_file.unlink()
            except OSError:
                pass
    duration_ms = int((time.monotonic() - t0) * 1000)
    totals["tool_calls"] += len(recorder.calls)
    totals["cases_run"] += 1
    guard_blocks = read_guard_log(guard_log)
    judged = judge_case(case, recorder, info, guard_blocks)
    evidence = _write_case_files(case_dir, case, recorder, judged, info, guard_blocks, redact)
    shutil.rmtree(work, ignore_errors=True)
    observations = list(recorder.observations)
    for b in guard_blocks[:20]:
        observations.append({"kind": "network", "text": f"blocked request {b.get('method')} {b.get('url')} ({b.get('reason')})", "by": "harness"})
    errors = [r for r in console_rows(recorder.calls) if r["type"] == "error"][:5]
    for r in errors:
        observations.append({"kind": "console", "text": r["text"][:300], "by": "harness", "call": r["call"]})
    return _row(case, judged, run_dir=run_dir, steps=judged["steps"], asserts=judged["asserts"], evidence=evidence, duration_ms=duration_ms,
                extra={"observations": observations, "tool_calls": len(recorder.calls), "executor_summary": recorder.summary or None,
                       "stop_reason": info.get("stop_reason"), "model": info.get("model")})


def _write_case_files(case_dir: Path, case: Any, recorder: CaseRecorder, judged: Dict[str, Any], info: Dict[str, Any],
                      guard_blocks: Sequence[Dict[str, Any]], redact: Callable[[str], str]) -> Dict[str, str]:
    """`steps.json` ... `executor.json` and the screenshot under `artifacts/<case>/`; returns the evidence paths (relative to the run)."""
    rel = f"artifacts/{case_dir.name}"
    last = next((c for c in reversed(recorder.calls) if c.url and not c.url.startswith('chrome-error:')), None)
    page = {"final_url": last.url if last else None, "title": last.title if last else None, "engine": "mcp",
            "blocked_requests": len(guard_blocks), "stop_reason": info.get("stop_reason")}
    files = {"steps": judged["steps"], "asserts": judged["asserts"], "console": console_rows(recorder.calls),
             "network": network_rows(recorder.calls, guard_blocks), "page": page}
    paths: Dict[str, str] = {}
    for key, data in files.items():
        _write_json(case_dir / f"{key}.json", data)
        paths[key] = f"{rel}/{key}.json"
    executor = {
        "claims": {"steps": {str(k): v for k, v in sorted(recorder.step_claims.items())}, "checks": recorder.check_claims},
        "observations": recorder.observations, "summary": recorder.summary, "finished": recorder.finished,
        "refused": recorder.refused, "stop_reason": info.get("stop_reason"), "agent": info.get("agent"), "model": info.get("model"),
        "model_fallback": info.get("model_fallback"),
        "calls": [{"n": c.n, "tool": c.tool, "args": c.args, "ok": c.ok, "url": c.url, "file": c.file, "error": c.error} for c in recorder.calls],
    }
    _write_json(case_dir / "executor.json", executor)
    paths["executor"] = f"{rel}/executor.json"
    shot = screenshot_of(recorder)
    if shot is not None:
        shutil.copyfile(shot, case_dir / "screenshot.png")
        paths["screenshot"] = f"{rel}/screenshot.png"
    return paths
