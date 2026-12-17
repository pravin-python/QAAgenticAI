from __future__ import annotations

"""Stage 5 (Executor), AI engine: an agent drives the site through Playwright MCP, case by case, and reports what it saw.

For every approved case code starts a FRESH Playwright MCP server (its own in-memory browser, so one case's login, cart or
permissions never reach the next) and an ADK agent (`testgen_executor`, providers.yaml `testgen_stages.executor`) that gets:
a preamble (`global_preamble`, once per run, in front of every case's prompt) with the site's description, the rules that bind
every case and defects already known about: first the intro of the original task-mode checklist itself (`task_preamble`, the
text before its first numbered section, carried from `ContextBrief.task` into `CaseSet.task`, i.e. the output of the stage
before this one), then `testgen.yaml execute.site_description` / `scope_rules` / `known_issues`, then a fixed severity rubric;
then the case's steps, data and checks in words (`case_prompt`); the Playwright MCP tools (an allowlist: no code evaluation, no
uploads, no tabs); and four local tools to report with (`record_step`, `record_check`, `record_observation`, `finish_case`).
It never decides a bug: the expected results come from the case (task or code); the page only shows what happens.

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

# The only Playwright MCP tools the executor gets. browser_drag is here: it moves one page element onto another (a carousel
# swipe, a slider), and anything such a drag tries to save is still stopped by the request guard (writes are blocked).
# Not here, on purpose: browser_evaluate and browser_run_code_unsafe (run arbitrary code), browser_file_upload /
# browser_drop (move files or data in from outside the page), browser_tabs (a second page),
# browser_close / browser_resize (the harness owns the session), browser_emulate_media, browser_network_request (bodies).
ALLOWED_TOOLS = (
    "browser_navigate", "browser_navigate_back", "browser_snapshot", "browser_click", "browser_type", "browser_fill_form",
    "browser_select_option", "browser_press_key", "browser_hover", "browser_drag", "browser_wait_for", "browser_take_screenshot",
    "browser_console_messages", "browser_network_requests", "browser_find", "browser_handle_dialog",
)
# Hosts the browser never reaches, even when a test-data file lists them: payment gateways and message providers.
ALWAYS_BLOCKED_HOSTS = (
    "stripe.com", "js.stripe.com", "paypal.com", "paypalobjects.com", "braintreegateway.com", "adyen.com", "klarna.com",
    "checkout.com", "worldpay.com", "sagepay.com", "opayo.co.uk", "sendgrid.net", "mailgun.org", "twilio.com", "mandrillapp.com",
)
LOCAL_TOOLS = ("record_step", "record_check", "record_observation", "finish_case")
# Tools only the harness calls (the agent never sees them): the page's real state of one element, read by code.
HARNESS_TOOLS = ("browser_evaluate", "browser_mouse_move_xy", "browser_mouse_down", "browser_mouse_up")
# A drag is done by the harness, in small mouse moves, not by Playwright MCP's browser_drag: that moves the mouse once from the
# start element to the end element, and a carousel (Owl Carousel, Slick, Swiper ...) reads the drag only from several moves. Measured
# on a live Owl Carousel: one move left it where it was, 10 moves swiped it by 4 logos. The mouse tools (`--caps vision`) are
# harness-only: the agent never sees them.
DRAG_STEPS = 12
DRAG_SETTLE_SECONDS = 0.8  # the carousel slides to its new position after the release
_DRAG_POINT_JS = ("(el) => { __SCROLL__ const r = el.getBoundingClientRect();"
                  " return JSON.stringify({x: r.left + r.width / 2, y: r.top + r.height / 2, w: r.width, h: r.height,"
                  " vw: window.innerWidth, vh: window.innerHeight}); }")
DRAG_START_JS = _DRAG_POINT_JS.replace("__SCROLL__", "el.scrollIntoView({block: 'center', inline: 'nearest'});")
DRAG_END_JS = _DRAG_POINT_JS.replace("__SCROLL__", "")
# Tools the harness calls itself after the case (the console, the network, one screenshot) and the model never needs: the run
# sends no images (`--image-responses omit`), so a screenshot tells it nothing, and the harness collects the other two. Measured on
# 18 real cases: the model spent about a quarter of its calls on them, and each screenshot waited 10 s for fonts.
WAIT_VISIBLE_SECONDS = 4.0  # how long code looks for a visible copy of a text after a plain `browser_wait_for` failed
EVIDENCE_TOOLS = ("browser_take_screenshot", "browser_console_messages", "browser_network_requests")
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
# Layout of repeated items, measured in the page itself: how many are shown, and how many stand side by side in one row. The
# accessibility snapshot has no positions, so "4 per row" cannot be read from it (seen live: the executor counted the 8 items of a
# 2-row grid and called it a mismatch for "4 items per row"). Items whose tops fall within half the first one's height share a row.
_MEASURE_JS = ("const f = " + STATE_JS + "; const measure = (all) => { const els = all.slice(0, 400);"
               " const shown = els.filter(e => JSON.parse(f(e)).shown);"
               " const boxes = shown.map(e => { const r = e.getBoundingClientRect(); return { top: r.top + window.scrollY, h: r.height, left: r.left }; })"
               ".sort((a, b) => a.top - b.top || a.left - b.left);"
               " const rows = []; let cur = null;"
               " for (const b of boxes) { if (cur && b.top < cur.top + Math.max(cur.h * 0.5, 2)) cur.n++; else { cur = { top: b.top, h: b.h, n: 1 }; rows.push(cur); } }"
               " return { total: all.length, shown: shown.length, rows: rows.map(r => r.n), width: window.innerWidth }; };")
LAYOUT_SAMPLE_JS = ("() => { " + _MEASURE_JS + " const sels = __SELECTORS__; const out = {};"
                    " for (const s of sels) { try { out[s] = measure([...document.querySelectorAll(s)]); } catch (e) { out[s] = null; } }"
                    " return JSON.stringify(out); }")
# one item by ref -> its look-alike siblings (same tag and classes under the same parent; else under the grandparent)
LAYOUT_REF_JS = ("(el) => { " + _MEASURE_JS + " const same = (p) => p ? [...p.children].filter(n => n.tagName === el.tagName && n.className === el.className) : [];"
                 " let sib = same(el.parentElement); if (sib.length < 2 && el.parentElement && el.parentElement.parentElement)"
                 " sib = [...el.parentElement.parentElement.querySelectorAll(el.tagName.toLowerCase())].filter(n => n.className === el.className);"
                 " return JSON.stringify(measure(sib.length ? sib : [el])); }")
LAYOUT_KINDS = ("count", "per_row")
SAMPLE_AFTER = ("browser_navigate", "browser_navigate_back", "browser_click", "browser_press_key", "browser_select_option",
                "browser_fill_form", "browser_type", "browser_hover", "browser_drag")
_NOT_CSS = re.compile(r">>|text=|role=|:has-text|:text\(|internal:|xpath|nth=|:visible|getBy|\.filter\(|\.nth\(|\.first|\.last", re.I)
_LOC_CHAIN = re.compile(r"page(?:\s*\.\s*locator\(\s*(['\"])((?:(?!\1).)+)\1\s*\))+\s*")


def css_of(locator: Any) -> Optional[str]:
    """`page.locator('div.a').locator('b.c')` -> `div.a b.c`. None for anything that is not a plain CSS chain."""
    s = str(locator or "").strip().rstrip(";")
    if not s or _NOT_CSS.search(s) or not _LOC_CHAIN.fullmatch(s):
        return None
    parts = re.findall(r"locator\(\s*(['\"])((?:(?!\1).)+)\1\s*\)", s)
    return " ".join(p[1] for p in parts) or None


_WORDS = re.compile(r"[a-z]{3,}")
_STOP = frozenset("the and for with that this from only icon one top right left bottom into when then page".split())
ACT_TOOLS = ("browser_click", "browser_hover", "browser_type", "browser_select_option", "browser_drag")
_NOT_ACTIONABLE = re.compile(r"outside of the viewport|not visible|is not enabled|intercepts pointer|waiting for locator\('aria-ref", re.I)
REPEAT_FAILS = 2  # the same action on the same target that failed this often in a row is refused
_REF_TARGET = re.compile(r"^(?:f\d+)?e\d+$")
# a ref written the way the snapshot prints it (`ref=e30`, `[ref=e30]`): the server reads it as a selector with an unknown
# engine and fails (seen live: 3 of 16 explorer calls lost to it)
_REF_WRITTEN = re.compile(r"^\[?\s*ref\s*=\s*((?:f\d+)?e\d+)\s*\]?$")
# One element by ref: is it on screen? When it is not, is there exactly one SHOWN element of the same tag with the same label (text or
# aria-label)? That one is tagged `data-qa-pick` so the next click can name it by selector. (Playwright counts an opacity:0 link as
# clickable, so a click on the hidden mobile / register copy "works" and does nothing the case means.)
PICK_JS = ("(el) => { const f = " + STATE_JS + "; const st = JSON.parse(f(el));"
           " document.querySelectorAll('[data-qa-pick]').forEach(n => n.removeAttribute('data-qa-pick'));"
           " if (st.shown) return JSON.stringify({ shown: true, pick: false });"
           " const lab = n => (n.getAttribute('aria-label') || n.innerText || n.textContent || '').replace(/\\s+/g, ' ').trim().toLowerCase();"
           " const want = lab(el); if (!want || want.length > 60) return JSON.stringify({ shown: false, pick: false, why: st.why });"
           " const hit = [...document.querySelectorAll(el.tagName)].filter(n => n !== el && lab(n) === want && JSON.parse(f(n)).shown);"
           " if (hit.length !== 1) return JSON.stringify({ shown: false, pick: false, why: st.why });"
           " hit[0].setAttribute('data-qa-pick', '1'); return JSON.stringify({ shown: false, pick: true, why: st.why }); }")
PICK_SELECTOR = "[data-qa-pick='1']"
# The click happened, then Playwright waited 10 s for the navigation it started and gave up ("waiting for scheduled navigations to
# finish"): the SITE is slow, the action is done. Seen live on a store search: the model read it as a failed click, clicked again, and the
# next snapshot timed out at 30 s because the page was still loading.
_NAV_PENDING = re.compile(r"action done[\s\S]{0,200}waiting for scheduled navigations to finish", re.I)
_COVERED_BY = re.compile(r"-\s*(<[a-z0-9]+[^>]{0,240}>)[^\n]{0,120}?intercepts pointer events", re.I)
NAV_SETTLE_SECONDS = 30.0  # how long code waits for a page that a finished click sent off to load
SNAPSHOT_TRY_SECONDS = 10.0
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
    return _env_int("QA_EXECUTOR_SECONDS", 600, 30)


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
    action_ms: int = 6000  # a click that cannot be done in 6 s is covered or hidden: 10 s only made each failure slower
    navigation_ms: int = 90000  # a store search took 63 s to answer: 60 s failed it and the retry cost another minute

    def args(self) -> List[str]:
        a = ["-y", f"@playwright/mcp@{mcp_version()}", "--isolated", "--init-page", str(self.guard_file), "--output-dir", "out",
             "--viewport-size", self.viewport, "--image-responses", "omit", "--block-service-workers", "--caps", "vision",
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
                    "of the page itself", "non_page_navigation")
    if name == "browser_find":
        text = str((args or {}).get("text") or (args or {}).get("query") or "").strip()
        if _CLASS_LIKE.match(text):
            return (f"{text!r} looks like a class name or an id; the page snapshot lists roles, accessible names and visible text, "
                    "not classes. Look for the element by what a user reads on it", "class_name_search")
        used = sum(1 for c in recorder.calls if c.tool == "browser_find")
        if used >= FIND_LIMIT:
            return (f"{FIND_LIMIT} browser_find calls are used. Read the last snapshot, then record the step or "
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
        self.step_screenshots: Dict[int, str] = {}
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
        self.hidden_tools: Dict[str, Any] = {}  # EVIDENCE_TOOLS, wrapped: for the harness only
        self.ui_targets: Dict[str, Any] = {}  # ui_map.json targets, for `recover_control`
        self.failed_acts: Dict[Tuple[str, str], int] = {}  # (tool, target) -> failed tries in a row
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

    async def capture_step_screenshot(self, step: int) -> Optional[str]:
        """Capture a best-effort screenshot right after `step` is recorded, saved as `step_XX.png` in `case_dir`."""
        raw = self.raw.get("browser_take_screenshot")
        if raw is None:
            return None
        dest = self.case_dir / f"step_{step:02d}.png"
        self.in_harness = True
        try:
            try:
                out = await raw(args={"type": "png"}, tool_context=None)
            except Exception:  # noqa: BLE001
                out = None
            if out is not None and not me.result_is_error(out):
                m = re.search(r"\]\((?P<p>[^)]+\.(?:png|jpe?g))\)", me.result_text(out) or "")
                if m:
                    p = (self.workspace / m.group("p")).resolve()
                    if str(p).startswith(str(self.workspace.resolve())) and p.is_file():
                        shutil.copyfile(p, dest)
                        self.step_screenshots[step] = dest.name
                        return dest.name
            run_code = self.raw.get("browser_run_code")
            if run_code is not None:
                code = f"async (page) => {{ await page.screenshot({{ path: {json.dumps(str(dest))}, timeout: 5000 }}); }}"
                try:
                    res = await run_code(args={"code": code}, tool_context=None)
                    if not me.result_is_error(res) and dest.is_file():
                        self.step_screenshots[step] = dest.name
                        return dest.name
                except Exception:  # noqa: BLE001
                    pass
            return None
        finally:
            self.in_harness = False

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
                elif st is None and sel in val:
                    # nothing on the page matches: a visitor sees no such element, so a "hidden" check holds (an error message that
                    # never appears is not in the page at all). Without this the agent's ref (often the field itself) was read instead.
                    for aid in ids:
                        a_ = self._assertion(aid)
                        if a_ is not None and str(getattr(a_, "kind", "")) == "hidden":
                            states[aid] = {"shown": False, "why": "no element on the page matches it"}
            if states:
                rec.states = states
                _write_json(self.case_dir / rec.file, rec.to_json())
        finally:
            self.in_harness = False

    def _wants_layout(self, aid: str) -> bool:
        a = self._assertion(aid)
        return bool(a is not None and str(getattr(a, "kind", "")) in LAYOUT_KINDS)

    def _layout_selectors(self) -> Dict[str, List[str]]:
        """CSS selector -> ids of the count / per_row checks that name it (a locator that is not plain CSS is left to `ref`)."""
        out: Dict[str, List[str]] = {}
        for a in getattr(self.case, "assertions", None) or []:
            if str(getattr(a, "kind", "")) in LAYOUT_KINDS:
                sel = css_of(getattr(a, "locator", None))
                if sel:
                    out.setdefault(sel, []).append(str(a.id))
        return out

    @staticmethod
    def _json_result(result: Any) -> Any:
        """The value a `browser_evaluate` result prints (a JSON string, itself inside a JSON string), or None."""
        body = (me.result_text(result) or "").split("### Result", 1)[-1].split("### Ran Playwright code", 1)[0].strip()
        val: Any = body
        for _ in range(3):
            if not isinstance(val, str):
                break
            try:
                val = json.loads(val)
            except ValueError:
                return None
        return val

    async def sample_layouts(self, rec: CallRecord) -> None:
        """Right after an action, measure (by code) the items each count / per_row check names, and keep it on the call
        (`CallRecord.layouts`), the way `sample_states` keeps what is shown. Best effort; no new call number."""
        sels = self._layout_selectors()
        raw = self.raw.get("browser_evaluate")
        if not sels or raw is None or not rec.ok:
            return
        self.in_harness = True
        try:
            await asyncio.sleep(1.0 if rec.tool == "browser_navigate" else 0.8)  # lists fill in, panels slide in
            try:
                result = await raw(args={"function": LAYOUT_SAMPLE_JS.replace("__SELECTORS__", json.dumps(list(sels)))}, tool_context=None)
            except Exception:  # noqa: BLE001
                return
            if me.result_is_error(result):
                return
            val = self._json_result(result)
            if not isinstance(val, dict):
                return
            got: Dict[str, Any] = {}
            for sel, ids in sels.items():
                m_ = val.get(sel)
                if isinstance(m_, dict) and isinstance(m_.get("shown"), int):
                    for aid in ids:
                        got[aid] = {k: m_.get(k) for k in ("total", "shown", "rows", "width")}
            if got:
                rec.layouts = got
                _write_json(self.case_dir / rec.file, rec.to_json())
        finally:
            self.in_harness = False

    def _sampled_layout(self, aid: str, call_no: int) -> Optional[Dict[str, Any]]:
        for c in reversed(self.calls):
            if c.n <= call_no and c.layouts and aid in c.layouts:
                return {**c.layouts[aid], "call": c.n, "taken": "right after the action of call #%d" % c.n}
        return None

    async def read_layout(self, aid: str) -> Optional[Dict[str, Any]]:
        """Measure the items a count / per_row claim is about (`claim.layout = {total, shown, rows, width}`): the reading taken after
        the action the claim cites, or else the look-alike siblings of the item the claim's `ref` points at. None when neither exists."""
        claim = self.check_claims.get(aid)
        raw = self.raw.get("browser_evaluate")
        if not claim or raw is None or not self._wants_layout(aid):
            return None
        sampled = self._sampled_layout(aid, int(claim.get("call") or 0))
        if sampled:
            claim["layout"] = sampled
            return sampled
        ref = self._state_ref(claim)
        a_ = self._assertion(aid)
        if not ref or str(getattr(a_, "kind", "")) != "per_row":
            # a count by ref would be the look-alike SIBLINGS of one item, not the items the check means (a slider's slides, a
            # grid split in blocks): only a plain CSS locator, measured whole, can decide a count; else the claim stays a quote check
            return None
        self.in_harness = True
        try:
            t0 = time.monotonic()
            try:
                result = await raw(args={"function": LAYOUT_REF_JS, "target": ref, "element": "one of the items of the check"}, tool_context=None)
            except Exception as exc:  # noqa: BLE001
                result = {"content": [{"type": "text", "text": f"### Error\n{type(exc).__name__}: {str(exc)[:300]}"}], "isError": True}
            self.add_call("browser_evaluate", {"target": ref, "function": "(layout of the items)"}, result, int((time.monotonic() - t0) * 1000),
                          harness=True)
            if me.result_is_error(result):
                return None
            val = self._json_result(result)
            if not isinstance(val, dict) or not isinstance(val.get("shown"), int):
                return None
            claim["layout"] = {k: val.get(k) for k in ("total", "shown", "rows", "width")} | {"ref": ref}
            return claim["layout"]
        finally:
            self.in_harness = False

    def recover_control(self, args: Dict[str, Any]) -> Optional[str]:
        """The page often holds two copies of a control (a hidden mobile one, a shown desktop one) and the snapshot lists both; the
        model took the hidden one and retried it 30 times. When an action on a ref failed and the step's words name exactly one control
        the live probe found (two or more of its words, and clearly more than any other), return the CSS of the copy the page SHOWS
        (`<css>:visible`, which the MCP accepts as a target); else None. Code picks it from the run's own UI map, never from the page."""
        desc = " ".join(str(args.get(k) or "") for k in ("element", "description")).lower()
        words = set(w for w in _WORDS.findall(desc) if w not in _STOP)
        if not words:
            return None
        scored: List[Tuple[int, str]] = []
        for t in self.ui_targets.values():
            live = t.get("live") if isinstance(t.get("live"), dict) else {}
            if str(t.get("kind") or "") not in ("button", "link", "element", "widget") or live.get("count") == 0:
                continue
            css = css_of(t.get("locator"))
            if not css:
                continue
            tw = set(w for w in _WORDS.findall(str(t.get("name") or "").lower()) if w not in _STOP)
            if tw:
                scored.append((len(tw & words), css))
        scored.sort(reverse=True)
        if not scored or scored[0][0] < 2 or (len(scored) > 1 and scored[1][0] >= scored[0][0]):
            return None
        return scored[0][1] + ":visible"

    async def stepped_drag(self, args: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Do the agent's `browser_drag` as a person would: press on the start element, move in `DRAG_STEPS` small steps to the end
        element, release, and answer with the page snapshot after it. None when it cannot (a tool is missing, an element has no box
        on screen): the caller then runs Playwright MCP's own browser_drag."""
        ev, mv, dn, up, snap = (self.raw.get(n) for n in ("browser_evaluate", "browser_mouse_move_xy", "browser_mouse_down",
                                                           "browser_mouse_up", "browser_snapshot"))
        if None in (ev, mv, dn, up, snap) or not args.get("startTarget") or not args.get("endTarget"):
            return None
        self.in_harness = True
        pressed = False
        try:
            pts = []
            for key, fn in (("startTarget", DRAG_START_JS), ("endTarget", DRAG_END_JS)):
                el = str(args.get(key.replace("Target", "Element")) or "the element of the drag")
                res = await ev(args={"function": fn, "target": args[key], "element": el}, tool_context=None)
                box = None if me.result_is_error(res) else self._json_result(res)
                if not isinstance(box, dict) or not box.get("w") or not box.get("h"):
                    return None
                x, y = float(box["x"]), float(box["y"])
                if not (0 <= x <= float(box.get("vw") or 0) and 0 <= y <= float(box.get("vh") or 0)):
                    return None  # off screen: a point there is not on the element
                pts.append((x, y))
            (x0, y0), (x1, y1) = pts
            await mv(args={"x": x0, "y": y0}, tool_context=None)
            await dn(args={}, tool_context=None)
            pressed = True
            for i in range(1, DRAG_STEPS + 1):
                await mv(args={"x": round(x0 + (x1 - x0) * i / DRAG_STEPS, 1), "y": round(y0 + (y1 - y0) * i / DRAG_STEPS, 1)},
                         tool_context=None)
            await up(args={}, tool_context=None)
            pressed = False
            await asyncio.sleep(DRAG_SETTLE_SECONDS)
            result = await snap(args={}, tool_context=None)
            if me.result_is_error(result):
                return None
            note = (f"### Note\nDragged from ({x0:.0f}, {y0:.0f}) to ({x1:.0f}, {y1:.0f}) in {DRAG_STEPS} small mouse moves and released. "
                    "This is the page after the drag.\n")
            return {**result, "content": [{"type": "text", "text": note + (me.result_text(result) or "")}]}
        except Exception:  # noqa: BLE001 - the caller falls back to Playwright MCP's drag
            return None
        finally:
            if pressed:
                try:
                    await up(args={}, tool_context=None)
                except Exception:  # noqa: BLE001
                    pass
            self.in_harness = False

    async def shown_copy_of(self, ref: str) -> Optional[str]:
        """The agent is about to act on `ref`. When the page does not show that element but shows exactly one other element of the same
        kind with the same label (the Register form's hidden "Close" link beside the open Login form's), return a selector for the shown
        one; else None (the ref is shown, has no label, or there is no single shown twin, so the agent's choice stands)."""
        raw = self.raw.get("browser_evaluate")
        if raw is None or not _REF_TARGET.match(str(ref or "")):
            return None
        self.in_harness = True
        try:
            try:
                result = await raw(args={"function": PICK_JS, "target": ref, "element": "the element of the step"}, tool_context=None)
            except Exception:  # noqa: BLE001
                return None
            if me.result_is_error(result):
                return None
            data = parse_state(me.result_text(result) or "")
            return PICK_SELECTOR if data and data.get("pick") is True else None
        finally:
            self.in_harness = False

    async def settle_after_action(self, seconds: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """An action that finished but whose navigation was still running when Playwright's wait ended: wait for the page (a snapshot
        that answers means it has loaded) and answer as the action would have. None when the page never settles in time."""
        snap = self.raw.get("browser_snapshot")
        if snap is None:
            return None
        deadline = time.monotonic() + (NAV_SETTLE_SECONDS if seconds is None else seconds)
        self.in_harness = True
        try:
            while time.monotonic() < deadline:
                await asyncio.sleep(2.0)
                try:
                    shot = await asyncio.wait_for(snap(args={}, tool_context=None), timeout=SNAPSHOT_TRY_SECONDS)
                except Exception:  # noqa: BLE001 - still loading (a timeout) or gone: try again until the deadline
                    continue
                if not me.result_is_error(shot):
                    note = ("### Note\nThe action was done. The site took longer than 10 s to load the page it opened, so the harness "
                            "waited for it and took this snapshot of the loaded page.\n")
                    return {"content": [{"type": "text", "text": note + me.result_text(shot)}], "isError": False}
            return None
        finally:
            self.in_harness = False

    async def retry_snapshot(self) -> Optional[Dict[str, Any]]:
        """A snapshot that timed out (the page was busy loading): once more after a short wait."""
        snap = self.raw.get("browser_snapshot")
        if snap is None:
            return None
        self.in_harness = True
        try:
            await asyncio.sleep(3.0)
            try:
                shot = await asyncio.wait_for(snap(args={}, tool_context=None), timeout=SNAPSHOT_TRY_SECONDS * 2)
            except Exception:  # noqa: BLE001
                return None
            return None if me.result_is_error(shot) else shot
        finally:
            self.in_harness = False

    async def wait_for_visible_text(self, text: str, seconds: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """`browser_wait_for {text}` waits for the FIRST element with that text in the page, and fails when that copy is hidden even
        though another copy is on screen (a page with a hidden Register form and an open Login form has two "Close" links: the wait
        resolved to the hidden one for 10 s and the case was lost). After such a failure code looks for ANY visible copy, and when
        there is one answers as the wait would have, with a fresh snapshot. None when no visible copy exists (the failure stands)."""
        raw = self.raw.get("browser_evaluate")
        snap = self.raw.get("browser_snapshot")
        needle = str(text or "").strip()
        if raw is None or snap is None or not needle:
            return None
        fn = ("() => { const f = " + STATE_JS + "; const t = " + json.dumps(needle.lower()) + "; let n = 0;"
              " for (const e of document.body.querySelectorAll('*')) { if (['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE'].includes(e.tagName)) continue;"
              " const own = [...e.childNodes].filter(c => c.nodeType === 3).map(c => c.textContent).join(' ').toLowerCase();"
              " if (!own.includes(t)) continue; n++; if (n > 60) break; if (JSON.parse(f(e)).shown) return 'yes'; } return 'no'; }")
        deadline = time.monotonic() + (WAIT_VISIBLE_SECONDS if seconds is None else seconds)
        self.in_harness = True
        try:
            while True:
                try:
                    result = await raw(args={"function": fn}, tool_context=None)
                except Exception:  # noqa: BLE001
                    return None
                if me.result_is_error(result):
                    return None
                if "yes" in (me.result_text(result) or "").split("### Result", 1)[-1].split("### Ran Playwright code", 1)[0]:
                    break
                if time.monotonic() >= deadline:
                    return None
                await asyncio.sleep(0.5)
            try:
                shot = await snap(args={}, tool_context=None)
            except Exception:  # noqa: BLE001
                return None
            if me.result_is_error(shot):
                return None
            note = (f"### Result\nWaited for the text {needle!r}: a visible copy of it is on the page (the page also holds hidden copies "
                    "of this text, which the plain wait stops at). Checked by the test harness.\n")
            return {"content": [{"type": "text", "text": note + me.result_text(shot)}], "isError": False}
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

        async def record_step(step: int, status: str, call: int = 0, note: str = "") -> dict:
            out = rec.record_step(step, status, call, note)
            if out.get("ok"):
                await rec.capture_step_screenshot(int(step))
            return out

        async def record_check(assertion: str, status: str, call: int = 0, quote: str = "", observed: str = "", ref: str = "") -> dict:
            out = rec.record_check(assertion, status, call, quote, observed, ref)
            if out.get("ok"):
                aid = rec.assertion_ids.get(str(assertion or "").strip().upper())
                state = await rec.read_state(aid) if aid else None
                if state:
                    out["page_state"] = f"code read the element: {'shown' if state['shown'] else 'not shown'} ({state['why']})"
                lay = await rec.read_layout(aid) if aid else None
                if lay:
                    a_ = rec._assertion(aid)
                    out["page_layout"] = "code measured the page: " + me.describe_layout(str(getattr(a_, "kind", "count")), lay)
                elif aid and rec._wants_layout(aid) and out.get("recorded", "").endswith(("verified", "mismatch")):
                    out["warning"] = ("this check counts items or items per row: record it again with `ref` = the ref (e.g. e62) of ONE of the "
                                      "repeated items, so code can measure the real page. The snapshot has no positions.")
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
            self._recorder.hidden_tools = {t.name: t for t in wrapped if getattr(t, "name", "") in EVIDENCE_TOOLS}
            return [t for t in wrapped if getattr(t, "name", "") not in (*HARNESS_TOOLS, *EVIDENCE_TOOLS)]

    return RecordingToolset


def _with_hint(result: Any, hint: str) -> Dict[str, Any]:
    """The same failed result with one more line for the agent (the error stays an error)."""
    text = me.result_text(result)
    return {"content": [{"type": "text", "text": text + "\n\n### Hint\n" + hint}], "isError": True}


def wrap_tool(tool: Any, recorder: CaseRecorder) -> Any:
    """Make one MCP tool record its calls (idempotent)."""
    if getattr(tool, "_qa_exec_wrapped", False):
        return tool
    original = tool.run_async
    recorder.raw[getattr(tool, "name", "tool")] = original

    async def run_async(*, args: Dict[str, Any], tool_context: Any = None) -> Any:
        name = getattr(tool, "name", "tool")
        for key in ("target", "ref"):
            m = _REF_WRITTEN.match(str(args.get(key) or "").strip())
            if m:
                args = {**args, key: m.group(1)}
        if name == "browser_click" and recorder.deny:
            label = ref_label(recorder.last_snapshot, args.get("target") or args.get("ref"))
            hit = deny_hit([label, str(args.get("element") or ""), str(args.get("target") or "")], recorder.deny)
            if hit:
                return recorder.refuse(name, args, f"a click on {label or args.get('element') or 'this control'!r} is a destructive action "
                                                   f"({hit!r} is on the deny list); the case is blocked", "destructive_click")
        why = unproductive_call(name, args, recorder)
        if why:
            return recorder.refuse(name, args, why[0], why[1])
        if name == "browser_drag" and recorder.deny:
            labels = [ref_label(recorder.last_snapshot, args.get(k)) for k in ("startTarget", "endTarget")]
            hit = deny_hit([*labels, str(args.get("startElement") or ""), str(args.get("endElement") or "")], recorder.deny)
            if hit:
                return recorder.refuse(name, args, f"a drag onto or from a destructive control ({hit!r} is on the deny list); the "
                                                   "case is blocked", "destructive_click")
        act_key = (name, str(args.get("target") or args.get("ref") or args.get("startTarget")
                             or (args.get("url") if name == "browser_navigate" else "") or ""))
        if name == "browser_navigate" and act_key[1] and recorder.failed_acts.get(act_key, 0) >= REPEAT_FAILS and not recorder.in_harness:
            last = next((c.error for c in reversed(recorder.calls) if c.tool == name and not c.ok and c.error), "")
            return recorder.refuse(name, args, f"opening {act_key[1]!r} already failed {REPEAT_FAILS} times ({str(last)[:200]!r}): the site is not "
                                               "answering for this address. Do not open it again; record the step as failed with that error "
                                               "and finish the case.", "repeated_failing_navigation")
        if name in ACT_TOOLS and act_key[1] and recorder.failed_acts.get(act_key, 0) >= REPEAT_FAILS and not recorder.in_harness:
            last = next((c.error for c in reversed(recorder.calls) if c.tool == name and not c.ok and c.error), "")
            return recorder.refuse(name, args, f"the same {name} on {act_key[1]!r} already failed {REPEAT_FAILS} times ({str(last)[:260]!r}). "
                                               "It will fail again: that is another element than the one the step means (often a hidden copy "
                                               "of a control). Read the last snapshot, take the copy the page shows, or record the step as "
                                               "`not_found` / `failed` with what you saw and go on.", "repeated_failing_action")
        swapped = None
        if name in ("browser_click", "browser_hover") and not recorder.in_harness:
            twin = await recorder.shown_copy_of(act_key[1])
            if twin and not deny_hit([str(args.get("element") or ""), twin], recorder.deny):
                swapped = act_key[1]
                args = {**args, "target": twin, "recovered_from": swapped}
        t0 = time.monotonic()
        try:
            result = await recorder.stepped_drag(args) if name == "browser_drag" and not recorder.in_harness else None
            if result is None:
                result = await original(args={k: v for k, v in args.items() if k != "recovered_from"}, tool_context=tool_context)
        except Exception as exc:  # noqa: BLE001 - a failed call is evidence, not a crash of the case
            result = {"content": [{"type": "text", "text": f"### Error\n{type(exc).__name__}: {str(exc)[:400]}"}], "isError": True}
        if swapped and not me.result_is_error(result):
            note = (f"### Note\nThe element you named ({swapped}) is not shown on the page; the page shows another element with the same "
                    "name, and the harness clicked that one. Use the refs of this snapshot for the rest of the case.\n")
            result = {**result, "content": [{"type": "text", "text": note + me.result_text(result)}]}
        if (name in ("browser_click", "browser_hover") and me.result_is_error(result) and not recorder.in_harness
                and _NOT_ACTIONABLE.search(me.result_text(result) or "")):
            sel = recorder.recover_control(args)
            if sel and not deny_hit([str(args.get("element") or ""), sel], recorder.deny):
                try:
                    again = await original(args={k: v for k, v in {**args, "target": sel}.items() if k != "recovered_from"},
                                           tool_context=tool_context)
                except Exception:  # noqa: BLE001
                    again = None
                if again is not None and not me.result_is_error(again):
                    args = {**args, "target": sel, "recovered_from": act_key[1]}
                    result = again
        if name == "browser_wait_for" and args.get("text") and me.result_is_error(result) and not recorder.in_harness:
            better = await recorder.wait_for_visible_text(str(args.get("text")))
            if better is not None:
                result = better
        if me.result_is_error(result) and not recorder.in_harness:
            err = me.result_text(result) or ""
            if name in ACT_TOOLS and _NAV_PENDING.search(err):
                better = await recorder.settle_after_action()
                if better is not None:
                    result = better
                else:
                    result = _with_hint(result, "The click itself was done; the page it opened was still loading (a slow site), so this is "
                                                "not a failed click. Do not click again: wait with browser_wait_for {time}, then read a snapshot.")
            elif name == "browser_snapshot" and "Timeout" in err:
                better = await recorder.retry_snapshot()
                if better is not None:
                    result = better
            elif name in ("browser_click", "browser_hover") and "intercepts pointer events" in err:
                m = _COVERED_BY.search(err)
                cover = (m.group(1)[:200] if m else "another element")
                result = _with_hint(result, f"Not clicked: {cover} is on top of this element (a menu or panel that an earlier click or hover "
                                            "opened). The same click will fail again. Close that panel first (its Close control, or click "
                                            "the button that opened it again), take a snapshot, then act.")
        rec = recorder.add_call(name, args, result, int((time.monotonic() - t0) * 1000))
        if (name in ACT_TOOLS or name == "browser_navigate") and act_key[1]:
            recorder.failed_acts[act_key] = 0 if rec.ok else recorder.failed_acts.get(act_key, 0) + 1
        if name in NETWORK_AFTER and not recorder.in_harness:
            await recorder.read_network(rec)
        if name in SAMPLE_AFTER and not recorder.in_harness:
            await recorder.sample_states(rec)
            await recorder.sample_layouts(rec)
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
    return _hint_for(getattr(case_step, "target", None), targets)


def _hint_for(tid: Any, targets: Dict[str, Any]) -> str:
    """A UI target id (or the words the designer wrote) -> the element in words."""
    t = targets.get(str(tid)) if tid else None
    if not t:
        return str(tid or "")
    nm = target_words(t)
    return f"the {nm}" if nm else ""


SEVERITY_RUBRIC = (
    "## Severity, when you note a defect (record_observation)\n"
    "- critical: blocks a core action (buying, signing in, checkout) or breaks the page\n"
    "- high: a feature customers use is broken\n"
    "- medium: a visible defect or wrong content\n"
    "- low: cosmetic, or a minor accessibility issue\n"
    "Say the severity word in the observation text."
)
# A task-mode checklist's first numbered section, e.g. "1. Homepage Rendering" or "# 1. Page Basics": where its own
# site-description / scope-rules / known-issues intro ends and its per-section detail (already distilled into the cases
# themselves) begins.
_FIRST_SECTION = re.compile(r"^\s*(?:#{1,3}\s*)?1\.\s+\S", re.M)
TASK_PREAMBLE_CHARS = 4000  # the intro is site context and rules, not a case's own steps; it need not be large


def task_preamble(task: Optional[str]) -> str:
    """The part of a task-mode checklist that comes before its first numbered section: the site's own description, the
    rules that bind every section and defects it already names as known -- written once by whoever gave the task (see
    `cmd_testgen --task`), carried verbatim from `ContextBrief.task` into `CaseSet.task` (`cases.json`), and from there into
    every case's exec prompt by `global_preamble`, the way a human checklist states them once instead of inside each
    numbered section. Empty when the task has no text before a first numbered section (a short one-line goal, or no
    checklist at all)."""
    text = str(task or "").strip()
    if not text:
        return ""
    m = _FIRST_SECTION.search(text)
    intro = text[: m.start()].strip() if m else ""
    if not intro:
        return ""
    if len(intro) > TASK_PREAMBLE_CHARS:
        intro = intro[:TASK_PREAMBLE_CHARS] + f"\n... [the task's intro is cut here: {TASK_PREAMBLE_CHARS} of {len(intro)} characters]"
    return intro


def global_preamble(settings: Any, task: Optional[str] = None) -> str:
    """What every case's prompt opens with, once, instead of inside every case: the kind of preface a human checklist gives
    before its numbered sections. First the task's own intro (`task_preamble`, from `CaseSet.task`: the output of the stage
    before this one), then `testgen.yaml execute.site_description` / `scope_rules` / `known_issues` (a project may add to, or
    stand in for, what the task said), then the fixed severity rubric. Empty string when none of these four has anything to
    say (the severity rubric alone is not worth repeating on every case otherwise)."""
    intro = task_preamble(task)
    desc = str(getattr(settings, "site_description", None) or "").strip()
    rules = list(getattr(settings, "scope_rules", None) or [])
    known = list(getattr(settings, "known_issues", None) or [])
    if not (intro or desc or rules or known):
        return ""
    parts: List[str] = []
    if intro:
        parts.append("## About this site and its rules (from the task)\n" + intro)
    if desc:
        parts.append("## About this site\n" + desc)
    if rules:
        parts.append("## Scope rules for every case\n" + "\n".join(f"- {r}" for r in rules))
    if known:
        parts.append("## Known issues (report these as \"known issue\", not as a new finding, unless they got worse)\n"
                     + "\n".join(f"- {k}" for k in known))
    parts.append(SEVERITY_RUBRIC)
    return "\n\n".join(parts)


def case_prompt(case: Any, *, base_url: str, data: Dict[str, str], unique: str, run_id: str, targets: Dict[str, Any],
                writes_allowed: bool, preamble: str = "") -> Tuple[str, bool]:
    """The task for one case (text) and whether it uses a secret. `preamble` (from `global_preamble`) is the site context and
    rules that apply to every case; it goes in front, once, the way a human checklist states them before its numbered
    sections rather than inside each one."""
    uses_secret = False
    L: List[str] = []
    if preamble:
        L += [preamble, ""]
    L += [f"# Case {case.id}: {case.title}", f"Type: {case.type}; priority: {case.priority}", f"Site: {base_url}", ""]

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
        if s.action == "drag":
            end = _hint_for(getattr(s, "to", None), targets)
            line += f" and drop it on {end or 'the element named in the note'} (browser_drag: startTarget = the first element, endTarget = the second)"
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
        if a.kind in LAYOUT_KINDS:
            op = str(getattr(a, "count_op", None) or "eq").lower()
            line += f" (count_op {op}: {'items standing side by side in ONE row of the desktop window' if a.kind == 'per_row' else 'items a visitor sees'})"
            line += " [give `ref` in record_check: ONE repeated item's [ref=eNN] from a fresh snapshot; code measures the real page, you do not count]"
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
    tools.update(recorder.hidden_tools)  # the harness's own evidence calls; the agent was not given them

    async def close() -> None:
        try:
            await toolset.close()
        except Exception:  # noqa: BLE001 - closing a dead server must not fail the case
            pass

    return tools, close, toolset


def build_agent(case: Any, recorder: CaseRecorder, toolset: Any, log: Any, *, provider_name: Optional[str] = None,
                model_name: Optional[str] = None, skill: str = "testgen-executor") -> Any:
    from google.adk.agents import LlmAgent

    from src.providers.registry import get_provider_registry
    from src.providers.temperature import factual_generate_config
    from src.qa_gen.agentic.researcher import bound_model, run_budget
    from src.retrieval.sandbox import SOURCE_DATA_RULE
    from src.skill_loader import load_skill

    # provider_name / model_name are already resolved by `models_to_try` (stage config or the provider's default)
    model = bound_model(get_provider_registry().get_adk_model(provider_name=provider_name, model_name=model_name), stage=STAGE)
    instruction = load_skill(skill, fallback="Run the case in the browser and record every step and check.")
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
                   model_name: Optional[str] = None, seconds: Optional[int] = None, skill: str = "testgen-executor") -> Dict[str, Any]:
    """Run one case's session (`skill`: the agent's instructions; the page explorer of catalogue mode passes its own). Returns `{"stop_reason", "agent": {...stats}}`. Never raises for an agent or server failure: the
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
            await _run_agent(case, recorder, toolset, prompt, info, provider_name=provider_name, model_name=model_name, seconds=seconds,
                             skill=skill)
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
                     model_name: Optional[str], seconds: Optional[int], skill: str = "testgen-executor") -> None:
    from src.qa_gen.agentic.researcher import CallLog, Deadline, _run, grant_calls, run_bounded

    attempts = models_to_try(provider_name, model_name)
    attempts = [a for a in attempts if a not in _UNAVAILABLE_MODELS] or attempts[-1:]  # skip a model already found unavailable
    for k, (prov, model) in enumerate(attempts):
        log = CallLog(label=f"executor {case.id}")
        info["model"] = f"{prov or 'default'}:{model or 'default'}"
        try:
            agent = build_agent(case, recorder, toolset, log, provider_name=prov, model_name=model, skill=skill)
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


_SHOT_FAILS = {"n": 0}


async def _harness_evidence(recorder: CaseRecorder, tools: Dict[str, Any]) -> None:
    """After the agent: the console, the network and a screenshot of the session, collected by code (calls flagged `harness`)."""
    if not recorder.calls:
        return
    recorder.in_harness = True
    try:
        for name, args in (("browser_console_messages", {"level": "error"}), ("browser_network_requests", {"static": False, "all": True}),
                           ("browser_take_screenshot", {"type": "png"})):
            tool = tools.get(name)
            if tool is None or (name == "browser_take_screenshot" and _SHOT_FAILS["n"] >= 2):
                continue
            try:
                out = await tool.run_async(args=args, tool_context=None)
            except Exception:  # noqa: BLE001 - evidence is best effort
                out = None
            if name == "browser_take_screenshot":
                # a screenshot waits 10 s for page fonts, and a font host the run blocks never answers: after two such failures in
                # this process the rest would only add 10 s to every case (9 cases: 90 s)
                _SHOT_FAILS["n"] = 0 if (out is not None and not me.result_is_error(out)) else _SHOT_FAILS["n"] + 1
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
    # only an approved case is ever run: `decide_cases` already skips the rest (also with --only); this is the second lock
    runnable = [c.id for c in cases if decisions[c.id].get("state") == "runnable" and (c.review or {}).get("status") == "approved"]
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
    preamble = global_preamble(settings, task=case_set.task)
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
                                seconds=seconds, progress=progress, totals=totals, es=es, preamble=preamble)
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
             progress: bool, totals: Dict[str, int], es: Any, preamble: str = "") -> Dict[str, Any]:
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
                                       writes_allowed=allow_writes, preamble=preamble)
    secrets = _secrets_used(case, exec_data)
    secrets_file = None
    if secrets:
        secrets_file = work / "secrets.env"
        write_secrets_file(secrets_file, secrets)
    launch = Launch(workspace=work, guard_file=guard_file, secrets_file=secrets_file, storage_state=storage, headed=headed,
                    action_ms=int(timeouts.get("action_ms") or 6000))
    label = f"executor {case.id}"
    recorder = CaseRecorder(case, workspace=work, case_dir=case_dir, redact=redact, deny_click_text=deny,
                            progress=(lambda m: print(f"[{label}] {m}", file=sys.stderr, flush=True)) if progress else None)
    recorder.ui_targets = targets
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
                      guard_blocks: Sequence[Dict[str, Any]], redact: Callable[[str], str]) -> Dict[str, Any]:
    """`steps.json` ... `executor.json` and the screenshots under `artifacts/<case>/`; returns the evidence paths (relative to the run)."""
    rel = f"artifacts/{case_dir.name}"
    last = next((c for c in reversed(recorder.calls) if c.url and not c.url.startswith('chrome-error:')), None)
    page = {"final_url": last.url if last else None, "title": last.title if last else None, "engine": "mcp",
            "blocked_requests": len(guard_blocks), "stop_reason": info.get("stop_reason")}
    step_shots = {str(k): f"{rel}/{fname}" for k, fname in sorted(recorder.step_screenshots.items())}
    steps_data = []
    for idx, s in enumerate(judged["steps"], 1):
        row = dict(s) if isinstance(s, dict) else s
        if isinstance(row, dict):
            step_key = str(row.get("i") or idx)
            if step_key in step_shots:
                row["screenshot"] = step_shots[step_key]
        steps_data.append(row)
    files = {"steps": steps_data, "asserts": judged["asserts"], "console": console_rows(recorder.calls),
             "network": network_rows(recorder.calls, guard_blocks), "page": page}
    paths: Dict[str, Any] = {}
    for key, data in files.items():
        _write_json(case_dir / f"{key}.json", data)
        paths[key] = f"{rel}/{key}.json"
    executor = {
        "claims": {"steps": {str(k): v for k, v in sorted(recorder.step_claims.items())}, "checks": recorder.check_claims},
        "observations": recorder.observations, "summary": recorder.summary, "finished": recorder.finished,
        "refused": recorder.refused, "stop_reason": info.get("stop_reason"), "agent": info.get("agent"), "model": info.get("model"),
        "model_fallback": info.get("model_fallback"),
        "step_screenshots": step_shots,
        "calls": [{"n": c.n, "tool": c.tool, "args": c.args, "ok": c.ok, "url": c.url, "file": c.file, "error": c.error} for c in recorder.calls],
    }
    _write_json(case_dir / "executor.json", executor)
    paths["executor"] = f"{rel}/executor.json"
    if step_shots:
        paths["step_screenshots"] = step_shots
    shot = screenshot_of(recorder)
    if shot is not None:
        shutil.copyfile(shot, case_dir / "screenshot.png")
        paths["screenshot"] = f"{rel}/screenshot.png"
    elif recorder.step_screenshots:
        last_fname = recorder.step_screenshots[max(recorder.step_screenshots)]
        last_path = case_dir / last_fname
        if last_path.is_file():
            shutil.copyfile(last_path, case_dir / "screenshot.png")
            paths["screenshot"] = f"{rel}/screenshot.png"
    return paths
