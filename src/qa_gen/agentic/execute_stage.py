from __future__ import annotations

"""Stage 5 (Executor): run the approved test cases of a run folder on the site and give every case a verdict.

No model is used. The cases of `cases.json` become Playwright specs (`spec_gen`, stage 6 codegen), the pinned runner
(`tools/testgen_runner`) runs them with its JSON reporter, and this module reads `report/results.json` plus the evidence the
spec fixtures attached (`steps.json`, `asserts.json`, `console.json`, `network.json`, `page.json`, a screenshot) and decides:

    pass              every step and assertion held (`flaky: true` when it passed only on the retry)
    fail_app_bug      the steps ran and a check failed for a reason the evidence puts on the site (the element was read
                      and differs from the task / code, a message never appeared anywhere, the page answered 4xx / 5xx)
    fail_test_defect  the test is at fault: a step could not act on its element (not found, ambiguous, not usable), or a
                      check could never hold (it reads back the typed value, looks at a page the test left, points at
                      the wrong element while the expected text is elsewhere on the page, expects a `%1` placeholder)
    fail_needs_review a check failed and the evidence cannot tell the site from the test (an element nobody ever saw on
                      the live page matched nothing): a person must look
    blocked           could not be run: missing test data, writes data, destructive click refused, login failed, the
                      first page unreachable, no spec could be made, or a question for a person is open
    skipped           not automatable, not approved by the review, or not in `--only`

`classify` is a pure function of (case, Playwright result, evidence, run context): it reads the `[testgen:...]` markers the
fixtures put in their errors, so no prose is parsed, and `failure_cause` decides who is at fault for each failed check from
the UI map (what the live probe saw), the steps, the URL and the diagnostics the fixtures record. A Playwright error without a
marker falls back to a low-confidence guess.

Outputs in the run folder: `specs/`, `playwright.config.ts`, `artifacts/<case>/` (evidence), `execution.json` (for the next
agent) and `report.md` (for people). Secrets (`exec_data`) never reach any of them: every text file the run wrote is redacted
at the end, also when the run failed. `cases.csv` and `judge.json` are never written here.
"""

import base64
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

VERDICTS = ("pass", "fail_app_bug", "fail_test_defect", "fail_needs_review", "blocked", "skipped")
FAILING = ("fail_app_bug", "fail_test_defect", "fail_needs_review")
DEFAULT_TIMEOUT_S = 1800  # the whole `playwright test` run; env QA_EXEC_TIMEOUT overrides
LOG_LIMIT = 400_000  # bytes of runner output kept in the logs
STEP_INDEX_BASE = 1  # `i` of a `[testgen:step i=..]` marker counts from this number in the case's steps
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_MARKER = re.compile(r"\[testgen:(?P<kind>[A-Za-z_]+)(?P<attrs>(?:\s+[^\]\s=]+(?:=[^\s\]]*)?)*)\][ \t]*(?P<msg>[^\n]*)")
_ENV_ERRORS = re.compile(r"net::ERR_(NAME_NOT_RESOLVED|CONNECTION|INTERNET_DISCONNECTED|TIMED_OUT|ADDRESS_UNREACHABLE|"
                         r"NETWORK_CHANGED|SSL|CERT|PROXY|TUNNEL|EMPTY_RESPONSE|FAILED)|ECONNREFUSED|ENOTFOUND|EAI_AGAIN|"
                         r"ETIMEDOUT|ECONNRESET|getaddrinfo", re.I)
_TIMEOUT_TEXT = re.compile(r"Timeout \d+ms exceeded|TimeoutError|timed out", re.I)
_STATUS_TEXT = re.compile(r"(?:answered|status(?: code)?|HTTP|returned|response)\D{0,12}\b([45]\d\d)\b", re.I)
_SELF_BLOCKED = re.compile(r"ERR_BLOCKED_BY_CLIENT|blocked: host not in the allowed hosts", re.I)
_PRECONDITION_SETTING = re.compile(r"\b(admin|setting|settings|config|configuration|enabled|disabled|default|flag|system\.xml)\b", re.I)


class ExecuteError(ValueError):
    """A usage problem found before any browser starts (no cases.json, unknown case id, unknown auth profile ...)."""


@dataclass
class RunnerResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    duration_s: float = 0.0


# ----------------------------------------------------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------------------------------------------------
def safe_name(case_id: str) -> str:
    """A case id as a file / folder name (C1, R2-C3 stay as they are)."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(case_id)).strip("._") or "case"


def strip_ansi(text: str) -> str:
    return _ANSI.sub("", text or "")


def _first_line(text: str, limit: int = 300) -> str:
    for line in strip_ansi(text or "").splitlines():
        line = line.strip()
        if line:
            return line if len(line) <= limit else line[: limit - 1] + "…"
    return ""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _origin(url: str) -> str:
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}" if p.scheme and p.netloc else url.rstrip("/")


def _ed():
    from src.qa_gen.agentic import exec_data

    return exec_data


def _sg():
    from src.qa_gen.agentic import spec_gen

    return spec_gen


# ----------------------------------------------------------------------------------------------------------------------
# which cases run
# ----------------------------------------------------------------------------------------------------------------------
def _verdict(verdict: str, reason: str, confidence: str = "high", *, blocked_kind: Optional[str] = None, flaky: bool = False,
             failed_step: Optional[Dict[str, Any]] = None, failed_asserts: Optional[List[Dict[str, Any]]] = None,
             hints: Optional[List[str]] = None) -> Dict[str, Any]:
    return {"verdict": verdict, "reason": reason, "confidence": confidence, "blocked_kind": blocked_kind, "flaky": flaky,
            "failed_step": failed_step, "failed_asserts": failed_asserts or [], "hints": hints or []}


def decide_cases(cases: Sequence[Any], *, only: Optional[Sequence[str]], allow_writes: bool,
                 missing: Dict[str, List[str]], login_missing: Sequence[str] = ()) -> Dict[str, Dict[str, Any]]:
    """case id -> `{"state": "runnable"}` or a final verdict dict (skipped / blocked) with the exact reason. Order of checks:
    not selected, not automatable, question open, not approved, writes data, missing test data."""
    wanted = {o.strip() for o in only or [] if o and o.strip()}
    out: Dict[str, Dict[str, Any]] = {}
    for c in cases:
        status = (c.review or {}).get("status")
        if wanted and c.id not in wanted:
            out[c.id] = _verdict("skipped", "not selected (--only)")
        elif not c.automatable:
            out[c.id] = _verdict("skipped", "not automatable")
        elif status == "needs_clarification" or (status == "approved" and c.needs_clarification):
            out[c.id] = _verdict("blocked", f"needs clarification: {c.needs_clarification or 'a question is open'}",
                                 blocked_kind="clarification")
        elif status != "approved":
            out[c.id] = _verdict("skipped", f"review status is {status or 'missing'}, not approved")
        elif c.writes_data and not allow_writes:
            out[c.id] = _verdict("blocked", "writes data: needs --allow-writes (test environments only)", blocked_kind="writes")
        elif missing.get(c.id) or login_missing:
            names = list(missing.get(c.id) or []) + [n for n in login_missing if n not in (missing.get(c.id) or [])]
            out[c.id] = _verdict("blocked", "needs test data " + ", ".join(names), blocked_kind="data")
        else:
            out[c.id] = {"state": "runnable"}
    return out


# ----------------------------------------------------------------------------------------------------------------------
# reading the Playwright JSON report
# ----------------------------------------------------------------------------------------------------------------------
def _attempt(r: Dict[str, Any]) -> Dict[str, Any]:
    errors = []
    for e in r.get("errors") or ([r["error"]] if r.get("error") else []):
        msg = e.get("message") if isinstance(e, dict) else str(e)
        if msg:
            errors.append(strip_ansi(msg))
    atts = []
    for a in r.get("attachments") or []:
        atts.append({"name": a.get("name"), "content_type": a.get("contentType") or a.get("content_type"),
                     "path": a.get("path"), "body": a.get("body")})
    return {"retry": r.get("retry", 0), "status": r.get("status"), "duration": r.get("duration", 0), "errors": errors,
            "attachments": atts}


def _case_id_of(spec: Dict[str, Any], test: Dict[str, Any]) -> Optional[str]:
    for a in test.get("annotations") or []:
        if a.get("type") == "case" and a.get("description"):
            return str(a["description"]).strip()
    m = re.match(r"^\s*([^:\s][^:]*?):\s", spec.get("title") or "")
    return m.group(1).strip() if m else None


def parse_playwright_report(report: Dict[str, Any]) -> Dict[str, Any]:
    """The JSON reporter output as `{cases: {case id: result}, setup: [result], errors: [text], stats}`. A result is
    `{status (expected|unexpected|flaky|skipped), file, title, annotations, attempts: [{retry, status, duration, errors,
    attachments}]}`; the last attempt is the one that counts."""
    cases: Dict[str, Dict[str, Any]] = {}
    setup: List[Dict[str, Any]] = []

    def walk(suite: Dict[str, Any], file: Optional[str]) -> None:
        file = suite.get("file") or file
        for spec in suite.get("specs") or []:
            for t in spec.get("tests") or []:
                res = {"status": t.get("status") or ("expected" if spec.get("ok") else "unexpected"),
                       "file": spec.get("file") or file or "", "title": spec.get("title") or "",
                       "project": t.get("projectName") or "", "annotations": t.get("annotations") or [],
                       "attempts": sorted((_attempt(r) for r in t.get("results") or []), key=lambda a: a["retry"])}
                is_setup = str(res["file"]).endswith(".setup.ts") or res["project"] == "setup"
                if is_setup:
                    setup.append(res)
                    continue
                cid = _case_id_of(spec, t)
                if cid:
                    cases[cid] = res
        for s in suite.get("suites") or []:
            walk(s, file)

    for s in report.get("suites") or []:
        walk(s, None)
    errors = [strip_ansi((e.get("message") if isinstance(e, dict) else str(e)) or "") for e in report.get("errors") or []]
    return {"cases": cases, "setup": setup, "errors": [e for e in errors if e], "stats": report.get("stats") or {}}


def _attachment_bytes(att: Dict[str, Any], base: Path) -> Optional[bytes]:
    if att.get("body"):
        try:
            return base64.b64decode(att["body"])
        except Exception:
            return None
    if att.get("path"):
        p = Path(att["path"])
        p = p if p.is_absolute() else base / p
        try:
            return p.read_bytes()
        except OSError:
            return None
    return None


EVIDENCE_NAMES = ("steps", "asserts", "console", "network", "page")


def extract_evidence(attempt: Dict[str, Any], base: Path) -> Dict[str, Any]:
    """The evidence of one attempt: parsed JSON for steps / asserts / console / network / page, and `screenshot` /
    `trace` as `(bytes, extension)` when attached. Missing or broken parts are left out."""
    ev: Dict[str, Any] = {}
    for att in attempt.get("attachments") or []:
        name = (att.get("name") or "").lower()
        stem = name[:-5] if name.endswith(".json") else name
        data = _attachment_bytes(att, base)
        if data is None:
            continue
        if stem in EVIDENCE_NAMES:
            try:
                ev[stem] = json.loads(data.decode("utf-8", "replace"))
            except ValueError:
                continue
        elif (att.get("content_type") or "").startswith("image/") or name.startswith("screenshot"):
            ev["screenshot"] = (data, ".jpg" if "jpeg" in (att.get("content_type") or "") else ".png")
        elif name == "trace" or name.endswith(".zip"):
            ev["trace"] = (data, ".zip")
    return ev


# ----------------------------------------------------------------------------------------------------------------------
# the verdict (pure)
# ----------------------------------------------------------------------------------------------------------------------
def parse_markers(text: str) -> List[Dict[str, Any]]:
    """`[testgen:step i=2 action=click found=0] msg` -> `{kind: step, attrs: {i, action, found}, flags: [], msg}`."""
    out = []
    for m in _MARKER.finditer(strip_ansi(text or "")):
        attrs: Dict[str, str] = {}
        flags: List[str] = []
        for tok in m.group("attrs").split():
            if "=" in tok:
                k, v = tok.split("=", 1)
                attrs[k] = v
            else:
                flags.append(tok)
        out.append({"kind": m.group("kind"), "attrs": attrs, "flags": flags, "msg": m.group("msg").strip()})
    return out


def _int(v: Any) -> Optional[int]:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _case_step(case: Any, i: Optional[int]) -> Any:
    if i is None:
        return None
    k = i - STEP_INDEX_BASE
    steps = getattr(case, "steps", None) or []
    return steps[k] if 0 <= k < len(steps) else None


def _hints(case: Any, ev: Dict[str, Any], verdict: str) -> List[str]:
    hints: List[str] = []
    if verdict in ("fail_app_bug", "fail_test_defect"):
        n = 0
        for p in getattr(case, "preconditions", None) or []:
            if _PRECONDITION_SETTING.search(p) and n < 3:
                hints.append(f"precondition not verified: {p.strip()[:240]}")
                n += 1
    net = [x for x in (ev.get("network") or []) if isinstance(x, dict)]
    # requests the run itself refused (hosts outside the allow-list) and the console noise they cause say nothing about the
    # site: they are counted once, never listed as failures
    ours = [x for x in net if str(x.get("failure") or "").startswith("blocked")]
    bad = [x for x in net if x not in ours and ((x.get("status") or 0) >= 400 or x.get("failure"))]
    for x in bad[:3]:
        hints.append(f"request failed: {x.get('method', 'GET')} {x.get('url')} -> {x.get('status') or x.get('failure')}")
    errs = [x for x in (ev.get("console") or []) if isinstance(x, dict) and x.get("type") == "error"
            and not _SELF_BLOCKED.search(str(x.get("text") or ""))]
    if errs:
        hints.append(f"{len(errs)} console error(s), first: {str(errs[0].get('text'))[:200]}")
    if ours and verdict != "pass":
        hints.append(f"{len(ours)} request(s) to hosts outside the allow-list were not loaded on purpose (fonts, analytics); "
                     "not a site error")
    return hints


def _assert_rows(case: Any, ev: Dict[str, Any], marker: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_id = {a.id: a for a in getattr(case, "assertions", None) or []}
    rows = []
    for a in ev.get("asserts") or []:
        if isinstance(a, dict) and a.get("ok") is False:
            ca = by_id.get(a.get("id"))
            # the spec records `expected` as words (the case's `says`); the literal value is the case's own
            literal = ca.expected if ca is not None and ca.expected is not None else a.get("expected")
            rows.append({"id": a.get("id"), "kind": a.get("kind") or (ca.kind if ca else None),
                         "expected": literal, "actual": a.get("actual"),
                         "found": a.get("found"), "says": (ca.says if ca else "") or (a.get("expected") if literal is not a.get("expected") else None) or None,
                         "target": (ca.locator or ca.target) if ca else None, "error": _first_line(a.get("error") or "") or None,
                         "url": a.get("url"), "elsewhere": a.get("elsewhere")})
    if not rows and marker is not None:
        aid = marker["attrs"].get("id")
        ca = by_id.get(aid)
        rows.append({"id": aid, "kind": marker["attrs"].get("kind") or (ca.kind if ca else None),
                     "expected": ca.expected if ca else None, "actual": None, "found": _int(marker["attrs"].get("found")),
                     "says": (ca.says if ca else "") or None, "target": (ca.locator or ca.target) if ca else None,
                     "error": marker["msg"] or None})
    return rows


def _fc():
    from src.qa_gen.agentic import failure_cause

    return failure_cause


def _assumed_data(case: Any, rows: List[Dict[str, Any]], why: str, hints: List[str]) -> Optional[Dict[str, Any]]:
    """Only the results of made-up values are missing: the store may simply hold no matching data (the design stage said so
    in an "Assumed store data" precondition), so it is not evidence of an app bug: blocked, needs test data."""
    review = getattr(case, "review", None) or {}
    assumed = set(review.get("data_assumed_asserts") or [])
    if not assumed or not {r.get("id") for r in rows} <= assumed:
        return None
    vals = ", ".join(repr(v) for v in (review.get("data_assumed") or [])[:3])
    return _verdict("blocked", f"needs test data: no results for the made-up value(s) {vals} the case assumed the store "
                    f"holds ({why})", "medium", blocked_kind="data", failed_asserts=rows, hints=hints)


def _from_causes(case: Any, rows: List[Dict[str, Any]], ev: Dict[str, Any], page: Dict[str, Any], ctx: Any,
                 hints: List[str]) -> Dict[str, Any]:
    """The verdict of failed checks: each row gets its `cause` ({by: app|test|unknown, code, why, confidence})."""
    fc = _fc()
    by_id = {a.id: a for a in getattr(case, "assertions", None) or []}
    for r in rows:
        r["cause"] = fc.assert_cause(r, by_id.get(r.get("id")), case, ctx, steps_ev=ev.get("steps") or [], page=page)
    cc = fc.case_cause([r["cause"] for r in rows])
    lead = next((r for r in rows if r["cause"]["code"] == cc["code"]), rows[0])
    more = f" (+{len(rows) - 1} more failed check(s))" if len(rows) > 1 else ""
    why = (f"assertion {lead.get('id')} ({lead.get('kind')}) did not hold: {lead['cause']['why']}; expected "
           f"{_short(lead.get('expected'))}, actual "
           f"{'(no element matched)' if lead.get('found') == 0 else _short(lead.get('actual')) if lead.get('actual') is not None else '(not recorded)'}"
           f"{more}")
    return _verdict(cc["verdict"], why, cc["confidence"], failed_asserts=rows, hints=hints)


def classify(case: Any, pw_result: Optional[Dict[str, Any]], evidence: Optional[Dict[str, Any]] = None,
             ctx: Any = None) -> Dict[str, Any]:
    """The verdict of a case that was run (pure). `pw_result` is one entry of `parse_playwright_report(...)["cases"]`;
    `evidence` the parsed attachments of the attempt that counts (`extract_evidence`); `ctx` a `failure_cause.RunContext`
    (the UI map with what the live probe saw; without it the rules that need it stay silent). Returns `{verdict, reason,
    confidence (high|medium|low), blocked_kind, flaky, failed_step, failed_asserts, hints}`."""
    ev = evidence or {}
    if not pw_result or not (pw_result.get("attempts") or pw_result.get("status")):
        return _verdict("blocked", "not run: the runner gave no result for this case", "medium", blocked_kind="runner")
    attempts = pw_result.get("attempts") or []
    last = attempts[-1] if attempts else {}
    last_status = last.get("status")
    status = pw_result.get("status")
    passed = last_status == "passed" if last_status else status in ("expected", "flaky")
    earlier_failed = any(a.get("status") in ("failed", "timedOut", "interrupted") for a in attempts[:-1])
    flaky = bool(passed and (status == "flaky" or earlier_failed))
    if passed and status != "skipped":
        nsteps, nas = len(ev.get("steps") or []), len(ev.get("asserts") or [])
        why = "all steps and assertions held" + (f" ({nsteps} step(s), {nas} assertion(s))" if nsteps or nas else "")
        if flaky:
            why = "passed only on the retry: " + why
        return _verdict("pass", why, "high" if not flaky else "medium", flaky=flaky,
                        hints=["flaky: failed first, passed on the retry"] if flaky else [])

    texts = list(last.get("errors") or [])
    for a in pw_result.get("annotations") or []:
        if a.get("type") in ("skip", "fixme", "blocked") and a.get("description"):
            texts.append(str(a["description"]))
    text = "\n".join(texts)
    markers = parse_markers(text)

    for m in markers:  # a refusal or a failed login is not a verdict on the app
        if m["kind"] == "blocked":
            what = m["flags"][0] if m["flags"] else (m["attrs"].get("reason") or "refused")
            return _verdict("blocked", f"{what} action refused: {m['msg']}" if what == "destructive" else f"{what}: {m['msg']}",
                            "high", blocked_kind=what if what in ("destructive", "environment") else "refused",
                            hints=_hints(case, ev, "blocked")[:1])
        if m["kind"] == "login":
            return _verdict("blocked", f"login failed ({m['msg'] or 'no reason given'})", "high", blocked_kind="login")

    if status == "skipped" and not markers:
        return _verdict("blocked", "skipped by the runner" + (f": {_first_line(text)}" if text else ""), "medium",
                        blocked_kind="runner")

    step_m = next((m for m in markers if m["kind"] == "step"), None)
    assert_m = next((m for m in markers if m["kind"] == "assert"), None)
    page = ev.get("page") if isinstance(ev.get("page"), dict) else {}
    goto_ok = any(isinstance(s, dict) and s.get("action") == "goto" and s.get("ok") for s in ev.get("steps") or [])

    if step_m is not None and (assert_m is None or text.find("[testgen:step") < text.find("[testgen:assert")):
        a = step_m["attrs"]
        i, found, action = _int(a.get("i")), _int(a.get("found")), a.get("action") or "?"
        ev_step = next((s for s in ev.get("steps") or [] if isinstance(s, dict) and _int(s.get("i")) == i), None) or {}
        cs = _case_step(case, i)
        target = ev_step.get("target") or (getattr(cs, "locator", None) or getattr(cs, "target", None) or getattr(cs, "url", None)
                                           if cs is not None else None)
        msg = step_m["msg"] or _first_line(ev_step.get("error") or "")
        fstep = {"i": i, "action": action, "target": target, "found": found, "error": msg}
        status_code = _int(page.get("first_goto_status"))
        m_status = _STATUS_TEXT.search(msg)
        if action == "goto":
            code = status_code if status_code and status_code >= 400 else _int(m_status.group(1)) if m_status else None
            if code:
                return _verdict("fail_app_bug", f"step {i} (goto {target or ''}): the page answered HTTP {code}".replace("  ", " "),
                                "high", failed_step=fstep, hints=_hints(case, ev, "fail_app_bug"))
            if not goto_ok and (_ENV_ERRORS.search(msg) or _TIMEOUT_TEXT.search(msg)):
                return _verdict("blocked", f"environment: the first page could not be loaded ({_first_line(msg, 160)})", "medium",
                                blocked_kind="environment", failed_step=fstep)
        if action == "wait_for" and cs is not None and getattr(cs, "url", None) and not (getattr(cs, "target", None)
                                                                                     or getattr(cs, "locator", None)):
            c = _fc().url_step_cause(case, i, ctx, steps_ev=ev.get("steps") or [], page=page, step_base=STEP_INDEX_BASE)
            fstep["cause"] = c
            return _verdict({"app": "fail_app_bug", "test": "fail_test_defect"}.get(c["by"], "fail_needs_review"),
                            f"step {i} (wait for the URL): {c['why']}",
                            c["confidence"], failed_step=fstep, hints=_hints(case, ev, "fail_app_bug"))
        t = ctx.target_of(getattr(cs, "target", None), getattr(cs, "locator", None)) if ctx is not None and cs is not None else None
        if found == 0 and action == "wait_for" and _fc().appears_on_action(t):
            c = {"by": "unknown", "code": "runtime_element_absent", "confidence": "low",
                 "why": f"{t.get('name') or t['id']} only appears after an action and never appeared: either the site did not "
                        "show it or its locator is wrong (it was never seen on the live page)"}
            fstep["cause"] = c
            return _verdict("fail_needs_review", f"step {i} (wait_for) failed: {c['why']}", "low", failed_step=fstep,
                            hints=_hints(case, ev, "fail_needs_review"))
        if found == 0:
            return _verdict("fail_test_defect", f"step {i} ({action}) failed: its locator matched 0 elements"
                            + (f" ({target})" if target else ""), "high", failed_step=fstep,
                            hints=_hints(case, ev, "fail_test_defect"))
        if found is not None and found > 1 or "strict mode violation" in msg:
            return _verdict("fail_test_defect", f"step {i} ({action}) failed: its locator matched "
                            f"{found if found else 'several'} elements (strict mode violation, ambiguous)"
                            + (f" ({target})" if target else ""), "high", failed_step=fstep,
                            hints=_hints(case, ev, "fail_test_defect"))
        if found and found >= 1 and _TIMEOUT_TEXT.search(msg) and action in ("wait_for", "click", "fill", "type", "hover", "select"):
            # the element is in the page but never became visible/usable: hidden on load (an icon, menu or tab opens it)
            return _verdict("fail_test_defect", f"step {i} ({action}) failed: the element is on the page ({found} match) but not "
                            "visible or usable in time; it is probably hidden until another control (icon, menu, tab) is "
                            "used. Add the step that opens it, or run testgen-probe before testgen-design"
                            + (f" ({target})" if target else ""), "medium", failed_step=fstep,
                            hints=["hidden_until_interaction: matched but not visible"] + _hints(case, ev, "fail_test_defect"))
        return _verdict("fail_test_defect", f"step {i} ({action}) failed: {_first_line(msg, 200)}", "medium",
                        failed_step=fstep, hints=_hints(case, ev, "fail_test_defect"))

    if assert_m is not None:
        rows = _assert_rows(case, ev, assert_m)
        if "strict mode violation" in assert_m["msg"]:
            r = rows[0] if rows else {}
            return _verdict("fail_test_defect", f"assertion {r.get('id')} ({r.get('kind')}): its locator is ambiguous "
                            "(strict mode violation)", "high", failed_asserts=rows, hints=_hints(case, ev, "fail_test_defect"))
        first = rows[0]
        hints = _hints(case, ev, "fail_app_bug")
        more = f" (+{len(rows) - 1} more)" if len(rows) > 1 else ""
        code = _int(page.get("first_goto_status"))
        why = (f"assertion {first.get('id')} ({first.get('kind')}) did not hold: expected {_short(first.get('expected'))}, "
               f"actual {_short(first.get('actual'))}{more}")
        if code and code >= 400:
            return _verdict("fail_app_bug", f"the page answered HTTP {code}; {why}", "high", failed_asserts=rows,
                            hints=[f"the first page answered HTTP {code}"] + hints)
        return _assumed_data(case, rows, why, hints) or _from_causes(case, rows, ev, page, ctx, hints)

    # no marker: use the evidence, then the raw Playwright error
    bad_assert = _assert_rows(case, ev, None)
    if bad_assert:
        f0 = bad_assert[0]
        blocked = _assumed_data(case, bad_assert, f"assertion {f0.get('id')} ({f0.get('kind')}) did not hold",
                                _hints(case, ev, "blocked"))
        if blocked:
            return blocked
        v = _from_causes(case, bad_assert, ev, page, ctx, _hints(case, ev, "fail_app_bug"))
        if v["confidence"] == "high":  # no marker: the runner's own error is not fully understood
            v["confidence"] = "medium"
        return v
    bad_step = next((s for s in ev.get("steps") or [] if isinstance(s, dict) and s.get("ok") is False), None)
    raw = _first_line(text) or f"the test ended as {last_status or status}"
    if bad_step is not None:
        return _verdict("fail_test_defect", f"step {bad_step.get('i')} ({bad_step.get('action')}) failed: "
                        f"{_first_line(bad_step.get('error') or raw, 200)}", "medium",
                        failed_step={"i": _int(bad_step.get("i")), "action": bad_step.get("action"), "target": bad_step.get("target"),
                                     "found": None, "error": _first_line(bad_step.get("error") or raw)},
                        hints=_hints(case, ev, "fail_test_defect"))
    if (_ENV_ERRORS.search(text) or (_TIMEOUT_TEXT.search(text) and "goto" in text)) and not goto_ok:
        return _verdict("blocked", f"environment: the first page could not be loaded ({raw[:160]})", "medium",
                        blocked_kind="environment")
    return _verdict("fail_test_defect", f"test failed without a step or assertion marker: {raw}", "low",
                    hints=_hints(case, ev, "fail_test_defect"))


def _short(v: Any, limit: int = 120) -> str:
    if v is None:
        return "(nothing)"
    s = " ".join(str(v).split())
    return repr(s if len(s) <= limit else s[: limit - 1] + "…") if isinstance(v, str) else s


# ----------------------------------------------------------------------------------------------------------------------
# running Playwright
# ----------------------------------------------------------------------------------------------------------------------
def default_runner(cmd: List[str], *, cwd: Path, env: Dict[str, str], timeout: float) -> RunnerResult:
    """Run `cmd` in its own process group with a hard timeout (the whole group is killed), output captured, nothing printed."""
    t0 = time.monotonic()
    p = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         encoding="utf-8", errors="replace", start_new_session=True)
    timed_out = False
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(p.pid, sig)
            except (ProcessLookupError, PermissionError):
                break
            try:
                out, err = p.communicate(timeout=5)
                break
            except subprocess.TimeoutExpired:
                continue
        else:
            out, err = "", ""
        if p.poll() is None:
            out, err = "", ""
    return RunnerResult(p.returncode if p.returncode is not None else -9, out or "", err or "", timed_out,
                        round(time.monotonic() - t0, 2))


def _as_runner_result(r: Any) -> RunnerResult:
    if isinstance(r, RunnerResult):
        return r
    if isinstance(r, tuple):
        return RunnerResult(*r)
    if isinstance(r, dict):
        return RunnerResult(r.get("returncode", 0), r.get("stdout", ""), r.get("stderr", ""), bool(r.get("timed_out")),
                            r.get("duration_s", 0.0))
    return RunnerResult(getattr(r, "returncode", 0), getattr(r, "stdout", "") or "", getattr(r, "stderr", "") or "",
                        bool(getattr(r, "timed_out", False)), getattr(r, "duration_s", 0.0) or 0.0)


_NODE_VERSION: Optional[str] = None


def runner_versions() -> Dict[str, Optional[str]]:
    global _NODE_VERSION
    pw = None
    try:
        pkg = _sg().runner_dir() / "node_modules" / "@playwright" / "test" / "package.json"
        pw = json.loads(pkg.read_text(encoding="utf-8")).get("version")
    except Exception:
        pass
    if _NODE_VERSION is None:
        try:
            _NODE_VERSION = subprocess.run(["node", "--version"], capture_output=True, text=True, timeout=15).stdout.strip().lstrip("v")
        except Exception:
            _NODE_VERSION = ""
    return {"playwright": pw, "node": _NODE_VERSION or None}


def _timeout_seconds() -> float:
    try:
        return max(5.0, float(os.getenv("QA_EXEC_TIMEOUT") or DEFAULT_TIMEOUT_S))
    except ValueError:
        return float(DEFAULT_TIMEOUT_S)


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _redact_report_bodies(report: Any, exec_data: Any) -> bool:
    """Inline attachment bodies are base64: the secret is not visible to a text search of results.json, so every text body
    is decoded, redacted and encoded again. True when something changed."""
    changed = False
    ed = _ed()

    def walk(x: Any) -> None:
        nonlocal changed
        if isinstance(x, dict):
            body, ctype = x.get("body"), str(x.get("contentType") or "")
            if isinstance(body, str) and body and not ctype.startswith(("image/", "video/")) and "zip" not in ctype:
                try:
                    raw = base64.b64decode(body, validate=True).decode("utf-8")
                except Exception:
                    raw = None
                if raw is not None:
                    red = ed.redact(raw, exec_data)
                    if red != raw:
                        x["body"] = base64.b64encode(red.encode("utf-8")).decode("ascii")
                        changed = True
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(report)
    return changed


def redact_run_files(run_dir: Path, exec_data: Any) -> int:
    """`redact_dir` on the run folder (every text file the run wrote; the symlinked node_modules is not followed)."""
    try:
        return len(_ed().redact_dir(run_dir, exec_data))
    except Exception:
        return 0


# ----------------------------------------------------------------------------------------------------------------------
# stage 5
# ----------------------------------------------------------------------------------------------------------------------
def _spec_context(sg: Any, *, base_url: str, hosts: List[str], exec_data: Any, settings: Any, headed: bool,
                  storage_state: Optional[str], auth_setup_file: Optional[str]) -> Any:
    t = dict(getattr(settings, "timeouts", None) or {})
    kw: Dict[str, Any] = {}
    for key, field in (("action_ms", "action_timeout_ms"), ("expect_ms", "expect_timeout_ms"), ("test_ms", "test_timeout_ms")):
        if t.get(key):
            kw[field] = int(t[key])
    deny = [] if getattr(settings, "destructive_actions", "deny") == "allow" else list(getattr(settings, "deny_click_text", None) or [])
    return sg.SpecContext(base_url=base_url, allowed_hosts=hosts, data=dict(exec_data.data), secret_names=sorted(exec_data.secrets),
                          storage_state=storage_state, auth_setup_file=auth_setup_file, deny_click_text=deny,
                          capture_trace=bool(os.getenv("QA_EXEC_TRACE")) and not exec_data.secrets, headed=headed, **kw)


def _clean_previous(run_dir: Path, ids: Iterable[str], *, results: bool = True) -> None:
    """Remove what an earlier run left that would be read as part of this one (`results=False`: only the stale specs)."""
    specs = run_dir / "specs"
    if specs.is_dir():
        for p in specs.glob("*.ts"):
            p.unlink()
    if not results:
        return
    rep = run_dir / "report"
    if rep.is_dir():
        shutil.rmtree(rep, ignore_errors=True)
    for cid in ids:
        d = run_dir / "artifacts" / safe_name(cid)
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)
    for d in (run_dir / "test-results", run_dir / "artifacts" / "_pw"):
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)


def run_execute(run_dir: Path, *, base_url: Optional[str] = None, test_data: Optional[Path] = None, auth: Optional[str] = None,
                allow_hosts: Sequence[str] = (), allow_writes: bool = False, only: Optional[Sequence[str]] = None,
                headed: bool = False, specs_only: bool = False, fresh_login: bool = False, project: Optional[str] = None,
                runner: Optional[Callable[..., Any]] = None) -> Dict[str, Any]:
    """Stage 5: run the approved cases of `run_dir` and write `execution.json` and `report.md`. See the module docstring.
    Raises `ExecuteError` / `ExecutionSafetyError` for usage problems before any browser starts. `runner(cmd, cwd=, env=,
    timeout=)` replaces the real Playwright process (tests); it returns a `RunnerResult` after writing `report/results.json`."""
    from src.execution.browser_session import validate_target_url
    from src.qa_gen.agentic.design_stage import load_cases
    from src.qa_gen.agentic.report import render_report

    ed, sg = _ed(), _sg()
    run_dir = Path(run_dir)
    run_dir = run_dir.parent if run_dir.is_file() else run_dir
    if not (run_dir / "cases.json").is_file():
        raise ExecuteError(f"No cases.json in {run_dir}. Run testgen-design first.")
    started = time.monotonic()
    t_start = _now()
    case_set = load_cases(run_dir)
    ids = [c.id for c in case_set.cases]
    wanted = [o.strip() for o in only or [] if o and o.strip()]
    unknown = [o for o in wanted if o not in ids]
    if unknown:
        raise ExecuteError(f"--only names unknown case id(s): {', '.join(unknown)} (the run has {', '.join(ids)})")

    project_id = project or case_set.project
    settings = ed.load_exec_settings(project_id)
    base = (base_url or getattr(settings, "base_url", None) or (_origin(case_set.base_url) if case_set.base_url else "")).strip()
    if not base:
        raise ExecuteError("No site URL: pass --url, or set base_url in cases.json / testgen.yaml.")
    hosts = sorted({h.strip().lower() for h in [*(getattr(settings, "allowed_hosts", None) or []), *allow_hosts] if h and h.strip()})
    warning = None
    try:
        base = validate_target_url(base, hosts)  # raises before any browser starts
    except ValueError as exc:  # ExecutionSafetyError
        if not specs_only:
            raise
        base = base.rstrip("/")  # writing specs opens nothing: the refusal applies when they are run
        warning = f"{exc} The specs are written, but testgen-execute refuses this host unless it is listed with --allow-host."
    host = (urlsplit(base).hostname or "").lower()
    spec_hosts = sorted({host, *hosts})
    allow_writes = bool(allow_writes or getattr(settings, "allow_writes", False))

    td = Path(test_data) if test_data else None
    src = (case_set.test_data or {}).get("source")
    if td is None and src:  # the path the design stage was given: relative to where it ran, or to the run folder
        td = next((p for p in (Path(str(src)), run_dir / str(src)) if p.is_file()), None)
    if td is not None and not td.is_file():
        raise ExecuteError(f"Test data file not found: {td}")
    exec_data = ed.load_exec_data(td)
    for k, v in sorted(((case_set.test_data or {}).get("data") or {}).items()):  # values the designer saw (never secrets)
        if isinstance(v, (str, int, float)) and not isinstance(v, bool):
            exec_data.data.setdefault(str(k), str(v))

    auth_name = auth or getattr(settings, "auth", None)
    profile = None
    login_missing: List[str] = []
    if auth_name:
        profile = exec_data.auth_profiles.get(auth_name)
        if profile is None:
            have = ", ".join(sorted(exec_data.auth_profiles)) or "none"
            raise ExecuteError(f"Unknown auth profile {auth_name!r} (test data defines: {have}).")
        login_missing = ed.profile_missing(profile, exec_data)

    try:
        return _execute(run_dir, case_set, settings=settings, base=base, spec_hosts=spec_hosts, allow_writes=allow_writes,
                        exec_data=exec_data, profile=profile, login_missing=login_missing, only=wanted, headed=headed,
                        specs_only=specs_only, fresh_login=fresh_login, runner=runner, t_start=t_start, started=started,
                        test_data=td, project_id=project_id, ed=ed, sg=sg, render_report=render_report, warning=warning)
    finally:
        redact_run_files(run_dir, exec_data)  # also when the run failed or raised


def _execute(run_dir: Path, case_set: Any, *, settings: Any, base: str, spec_hosts: List[str], allow_writes: bool, exec_data: Any,
             profile: Any, login_missing: List[str], only: List[str], headed: bool, specs_only: bool, fresh_login: bool,
             runner: Optional[Callable[..., Any]], t_start: str, started: float, test_data: Optional[Path], project_id: str,
             ed: Any, sg: Any, render_report: Callable[..., str], warning: Optional[str] = None) -> Dict[str, Any]:
    cases = list(case_set.cases)
    missing = ed.missing_for_cases(cases, exec_data)
    decisions = decide_cases(cases, only=only, allow_writes=allow_writes, missing=missing, login_missing=login_missing)
    runnable = [c.id for c in cases if decisions[c.id].get("state") == "runnable"]

    # login: a setup project that saves the storage state, or a fresh stored one
    storage_rel = "artifacts/_auth/storage_state.json" if profile else None
    reuse = bool(profile and not fresh_login and ed.storage_state_fresh(run_dir / storage_rel))
    setup_rel = "specs/auth.setup.ts" if profile and not reuse else None
    ctx = _spec_context(sg, base_url=base, hosts=spec_hosts, exec_data=exec_data, settings=settings, headed=headed,
                        storage_state=storage_rel, auth_setup_file=setup_rel)
    previous = _read_json(run_dir / "execution.json") if only else None  # --only keeps the other cases' last verdicts
    # without --only every case gets a new row: evidence of cases that do not run now would describe an older run
    _clean_previous(run_dir, runnable if only else [c.id for c in cases], results=not specs_only)
    state_file = run_dir / storage_rel if storage_rel else None
    if state_file is not None and not reuse and not specs_only and state_file.is_file():
        state_file.unlink()  # a failed login must not leave an old session that the next run would reuse
    plan = sg.write_specs(run_dir, case_set, ctx, only=runnable)
    for cid, why in sorted(plan.unsupported.items()):
        if cid in runnable:
            runnable.remove(cid)
            decisions[cid] = _verdict("blocked", f"spec could not be generated: {why}", blocked_kind="spec")
    if profile and setup_rel and runnable:
        (run_dir / setup_rel).parent.mkdir(parents=True, exist_ok=True)
        try:
            setup_ts = ed.render_auth_setup(profile, base_url=base, storage_state=storage_rel, data=exec_data.data,
                                            timeout_ms=int((getattr(settings, "timeouts", None) or {}).get("login_ms") or 15000))
        except ValueError as exc:
            raise ExecuteError(f"Auth profile {profile.name!r} cannot be used: {exc}") from None
        (run_dir / setup_rel).write_text(setup_ts, encoding="utf-8")
    if profile:
        (run_dir / "artifacts" / "_auth").mkdir(parents=True, exist_ok=True)

    missing_data: Dict[str, List[str]] = {}
    for cid, names in missing.items():
        for n in names:
            missing_data.setdefault(n, []).append(cid)
    for n in login_missing:
        missing_data.setdefault(n, []).append(f"login:{profile.name}")
    missing_data = {k: missing_data[k] for k in sorted(missing_data)}

    if specs_only:
        return {"mode": "specs_only", "run_dir": str(run_dir), "base_url": base, "specs": dict(sorted(plan.specs.items())),
                "files": sorted(plan.files), "blocked": {c: d["reason"] for c, d in decisions.items() if d.get("verdict") == "blocked"},
                "skipped": {c: d["reason"] for c, d in decisions.items() if d.get("verdict") == "skipped"},
                "missing_data": missing_data, "warning": warning, "execution_path": None, "report_path": None}

    if runnable and runner is None:
        ready, why = sg.runner_ready()
        if not ready:
            raise ExecuteError(f"The Playwright runner is not ready: {why}")
    unique = os.getenv("TESTGEN_UNIQUE") or (datetime.now(timezone.utc).strftime("%m%d%H%M%S") + os.urandom(2).hex())
    env = dict(os.environ)
    env.update(ed.runner_env(exec_data, unique=unique, run_id=case_set.run_id))
    env.update({"NO_COLOR": "1", "FORCE_COLOR": "0"})
    cmd = ["npx", "--no-install", "playwright", "test", "--config", "playwright.config.ts"]
    result = RunnerResult(0)
    run_info: Dict[str, Any] = {"command": " ".join(cmd), "exit_code": None, "timed_out": False, "duration_s": 0.0, **runner_versions()}
    report: Optional[Dict[str, Any]] = None
    if runnable:
        timeout = _timeout_seconds()
        try:
            result = _as_runner_result((runner or default_runner)(cmd, cwd=run_dir, env=env, timeout=timeout))
        except Exception as exc:  # a runner that could not even start is a result, not a crash of the stage
            result = RunnerResult(-1, "", f"runner failed to start: {type(exc).__name__}: {exc}")
        run_info.update(exit_code=result.returncode, timed_out=result.timed_out, duration_s=round(result.duration_s, 2))
        logs = run_dir / "logs"
        logs.mkdir(exist_ok=True)
        (logs / "playwright.stdout.log").write_text(ed.redact(result.stdout[-LOG_LIMIT:], exec_data), encoding="utf-8")
        (logs / "playwright.stderr.log").write_text(ed.redact(result.stderr[-LOG_LIMIT:], exec_data), encoding="utf-8")
        rpath = run_dir / "report" / "results.json"
        if rpath.is_file():
            try:
                report = json.loads(rpath.read_text(encoding="utf-8"))
            except ValueError:
                report = None
        if report is not None and _redact_report_bodies(report, exec_data):
            rpath.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    parsed = parse_playwright_report(report or {})
    setup_failed = next((s for s in parsed["setup"] if _attempt_failed(s)), None)
    login_info: Dict[str, Any] = {"profile": profile.name if profile else None, "status": "none", "reason": None}
    if profile:
        if reuse:
            login_info["status"] = "reused"
        elif login_missing:
            login_info.update(status="blocked", reason="needs test data " + ", ".join(login_missing))
        elif not runnable:
            login_info["status"] = "not run"
        elif setup_failed is not None:
            login_info.update(status="failed", reason=_login_reason(setup_failed))
        elif parsed["setup"]:
            login_info["status"] = "ok"
        else:
            login_info.update(status="failed", reason="the login setup did not run" if report is not None else "the runner gave no report")

    inputs = run_inputs(run_dir, case_set)
    run_ctx = _fc().RunContext.from_ui_map(_read_json(run_dir / "ui_map.json") or {})
    rows: List[Dict[str, Any]] = []
    for c in cases:
        row = _case_row(c, decisions[c.id], parsed["cases"].get(c.id), run_dir=run_dir, plan=plan, login=login_info,
                        result=result, report=report, exec_data=exec_data, ed=ed, ctx=run_ctx)
        row["case_hash"] = inputs["case_hashes"].get(c.id)
        kept = _carried(row, previous, only)
        if kept is not None:  # its spec was rewritten only for the selected cases: drop links to files that are gone
            kept["spec"] = kept.get("spec") if kept.get("spec") and (run_dir / kept["spec"]).is_file() else None
            kept["evidence"] = {k: v for k, v in (kept.get("evidence") or {}).items() if (run_dir / v).is_file()}
        rows.append(kept or row)

    counts = {v: sum(1 for r in rows if r["verdict"] == v) for v in VERDICTS}
    execution = {
        "schema": 1, "run_id": case_set.run_id, "project": project_id, "base_url": base, "mode": "executed",
        "settings": {"allowed_hosts": spec_hosts, "allow_writes": allow_writes, "only": only or None, "headed": headed,
                     "fresh_login": fresh_login, "auth": profile.name if profile else None,
                     "destructive_actions": getattr(settings, "destructive_actions", "deny"),
                     "deny_click_text": list(getattr(settings, "deny_click_text", None) or []),
                     "timeouts": dict(getattr(settings, "timeouts", None) or {}),
                     "run_timeout_s": _timeout_seconds(), "retries": ctx.retries,
                     "test_data": {"source": str(test_data) if test_data else None, "data_names": sorted(exec_data.data),
                                   "secret_names": sorted(exec_data.secrets),
                                   "missing_secrets": sorted(exec_data.missing_secrets)}},
        "runner": run_info, "login": login_info, "inputs": inputs,
        "summary": {"counts": counts, "total": len(rows), "flaky": [r["id"] for r in rows if r["flaky"]],
                    "failing": [r["id"] for r in rows if r["verdict"] in FAILING]},
        "missing_data": missing_data,
        "timings": {"started": t_start, "finished": _now(), "duration_s": round(time.monotonic() - started, 2)},
        "cases": rows,
    }
    if report is None and runnable:
        execution["runner"]["problem"] = ("timed out" if result.timed_out else "no report/results.json was written: "
                                          + (_first_line(result.stderr) or _first_line(result.stdout) or "no output"))
    elif parsed["errors"]:
        execution["runner"]["errors"] = [_first_line(e, 400) for e in parsed["errors"][:5]]
    execution = ed.redact_tree(execution, exec_data)
    _write_json(run_dir / "execution.json", execution)
    (run_dir / "report.md").write_text(ed.redact(render_report(case_set, execution), exec_data), encoding="utf-8")
    storage = run_dir / "artifacts" / "_auth" / "storage_state.json"
    if storage.is_file():
        os.chmod(storage, 0o600)
        os.chmod(storage.parent, 0o700)
    return ed.redact_tree({"mode": "executed", "run_dir": str(run_dir), "base_url": base,
                           "execution_path": str(run_dir / "execution.json"), "report_path": str(run_dir / "report.md"),
                           "counts": counts,
                           "cases": [{"id": r["id"], "verdict": r["verdict"], "reason": r["reason"], "flaky": r["flaky"]} for r in rows],
                           "failing": execution["summary"]["failing"], "missing_data": missing_data, "login": login_info},
                          exec_data)


def _attempt_failed(res: Dict[str, Any]) -> bool:
    a = (res.get("attempts") or [{}])[-1]
    return a.get("status") not in ("passed",) or res.get("status") in ("unexpected", "skipped")


def _login_reason(res: Dict[str, Any]) -> str:
    text = "\n".join((res.get("attempts") or [{}])[-1].get("errors") or [])
    for m in parse_markers(text):
        if m["kind"] == "login":
            return m["msg"] or "no reason given"
    return _first_line(text, 200) or "the login setup failed"


def _carried(row: Dict[str, Any], previous: Any, only: Sequence[str]) -> Optional[Dict[str, Any]]:
    """With --only, a case that was not selected keeps its verdict of the previous run when the case did not change since
    (same content hash): one rerun never erases the other results. The row says it was carried over."""
    if not previous or row["id"] in set(only or ()) or row.get("reason") != "not selected (--only)":
        return None
    old = next((r for r in previous.get("cases") or [] if r.get("id") == row["id"]), None)
    if not old or not old.get("case_hash") or old.get("case_hash") != row.get("case_hash"):
        return None
    if old.get("reason") == "not selected (--only)":
        return None
    if old.get("verdict") == "skipped":  # not run then either (not approved, not automatable): its reason still holds
        return dict(old)
    when = old.get("carried_from") or (previous.get("timings") or {}).get("finished")
    return {**old, "carried_from": when, "reason": f"{old.get('reason')} (from the run of {when}, not run again)"
            if not old.get("carried_from") else old.get("reason")}


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    except (OSError, ValueError):
        return None


def _file_sha(path: Path) -> Optional[str]:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16] if path.is_file() else None
    except OSError:
        return None


def run_inputs(run_dir: Path, case_set: Any) -> Dict[str, Any]:
    """What an execution was made from: hashes of `cases.json` / `ui_map.json` and of every case's content (the design
    stage's `content_hash`), and whether the UI map was checked on the live site. The report compares them with the files
    it is rendered from, so a re-designed or re-explored run never shows old verdicts under new cases."""
    from src.qa_gen.agentic.design_stage import content_hash

    ui = _read_json(run_dir / "ui_map.json") or {}
    probed = any((t.get("live") or {}) for t in ui.get("targets") or [] if isinstance(t, dict))
    map_sha = _file_sha(run_dir / "ui_map.json")
    designed = ((getattr(case_set, "stage", None) or {}).get("ui_map") or {})
    return {"cases_json": _file_sha(run_dir / "cases.json"), "ui_map_json": map_sha, "ui_map_probed": probed,
            "designed_with_probe": designed.get("probed"),
            "ui_map_changed_since_design": bool(designed.get("sha") and map_sha and designed["sha"] != map_sha),
            "case_hashes": {c.id: content_hash(case_set, c.id) for c in case_set.cases}}


def _case_row(case: Any, decision: Dict[str, Any], pw: Optional[Dict[str, Any]], *, run_dir: Path, plan: Any, login: Dict[str, Any],
              result: RunnerResult, report: Optional[Dict[str, Any]], exec_data: Any, ed: Any, ctx: Any = None) -> Dict[str, Any]:
    ev: Dict[str, Any] = {}
    if decision.get("state") == "runnable":
        if login.get("status") == "failed":
            v = _verdict("blocked", f"login failed ({ed.redact(login.get('reason') or 'no reason given', exec_data)})", "high",
                         blocked_kind="login")
        elif pw is None:
            if report is None:
                why = ("the run was stopped at its time limit" if result.timed_out
                       else "the runner produced no report: " + (_first_line(ed.redact(result.stderr or result.stdout, exec_data), 200) or "no output"))
            else:
                why = "the runner did not report this case"
            v = _verdict("blocked", f"not run: {why}", "medium", blocked_kind="runner")
        else:
            attempts = pw.get("attempts") or []
            ev = extract_evidence(attempts[-1], run_dir) if attempts else {}
            v = classify(case, pw, ev, ctx)
    else:
        v = decision
    paths = _write_evidence(run_dir, case.id, ev) if ev else {}
    row: Dict[str, Any] = {
        "id": case.id, "title": case.title, "type": case.type, "priority": case.priority, "requirement_ids": list(case.requirement_ids),
        "verdict": v["verdict"], "reason": v["reason"], "confidence": v["confidence"], "blocked_kind": v.get("blocked_kind"),
        "flaky": bool(v.get("flaky")), "failed_step": v.get("failed_step"), "failed_asserts": v.get("failed_asserts") or [],
        "hints": v.get("hints") or [], "spec": plan.specs.get(case.id),
        "evidence": paths,
        "steps": ev.get("steps") if isinstance(ev.get("steps"), list) else [],
        "asserts": ev.get("asserts") if isinstance(ev.get("asserts"), list) else [],
        "duration_ms": int(sum(a.get("duration") or 0 for a in (pw or {}).get("attempts") or [])),
        "attempts": len((pw or {}).get("attempts") or []),
    }
    return row


def _write_evidence(run_dir: Path, case_id: str, ev: Dict[str, Any]) -> Dict[str, str]:
    """Evidence files of a case under `artifacts/<case>/`, paths relative to the run folder."""
    folder = run_dir / "artifacts" / safe_name(case_id)
    paths: Dict[str, str] = {}
    for name in EVIDENCE_NAMES:
        if name in ev:
            _write_json(folder / f"{name}.json", ev[name])
            paths[name] = f"artifacts/{safe_name(case_id)}/{name}.json"
    for name in ("screenshot", "trace"):
        if name in ev:
            data, ext = ev[name]
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"{name}{ext}").write_bytes(data)
            paths[name] = f"artifacts/{safe_name(case_id)}/{name}{ext}"
    return paths
