from __future__ import annotations

"""Stage 6, the report for people: `report.md` of a run, made from `execution.json` (what happened) and `cases.json` (what the
cases are). Pure text, no model and no browser; `testgen-report` renders it again from `execution.json`.

Everything is in the order of the cases file, so the same execution always gives the same report. Secrets never get here:
`execution.json` is already redacted, and the case steps only hold placeholders (`{{secret.x}}`).
"""

from typing import Any, Dict, Iterable, List, Optional

VERDICT_ORDER = ("pass", "fail_app_bug", "fail_test_defect", "blocked", "skipped")
VERDICT_LABEL = {
    "pass": "PASS",
    "fail_app_bug": "FAIL (app bug)",
    "fail_test_defect": "FAIL (test defect)",
    "blocked": "BLOCKED",
    "skipped": "SKIPPED",
}
VERDICT_MEANING = {
    "pass": "every step and assertion held",
    "fail_app_bug": "the steps ran and an assertion did not hold (or the page answered an error): the site differs from the expected result",
    "fail_test_defect": "a step could not act on its element (not found, ambiguous or not usable): the UI map or the case is at fault, not necessarily the site",
    "blocked": "the case could not be run (missing test data, login failed, environment, destructive or data-writing action, open question)",
    "skipped": "not run on purpose (not automatable, not approved, or not selected)",
}


def _cell(text: Any, limit: int = 140) -> str:
    s = " ".join(str(text if text is not None else "").split()).replace("|", "\\|")
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def _val(v: Any, limit: int = 200) -> str:
    if v is None:
        return "(none)"
    s = v if isinstance(v, str) else repr(v) if not isinstance(v, (int, float, bool)) else str(v)
    s = " ".join(str(s).split())
    return f"`{s if len(s) <= limit else s[: limit - 1] + '…'}`"


def _step_line(i: int, step: Any) -> str:
    """One step in words, from the case (placeholders only, never a secret value)."""
    g = (lambda k: getattr(step, k, None)) if not isinstance(step, dict) else step.get
    action = g("action") or "?"
    target = g("locator") or g("target")
    bits = [f"{i}. {action}"]
    if g("url"):
        bits.append(str(g("url")))
    if target:
        bits.append(f"`{target}`")
    if g("data") not in (None, ""):
        bits.append(f"with {g('data')!r}")
    return " ".join(bits)


def _counts(execution: Dict[str, Any]) -> Dict[str, int]:
    given = (execution.get("summary") or {}).get("counts")
    if given:
        return {v: int(given.get(v, 0)) for v in VERDICT_ORDER}
    out = {v: 0 for v in VERDICT_ORDER}
    for c in execution.get("cases") or []:
        if c.get("verdict") in out:
            out[c["verdict"]] += 1
    return out


def _link(rel: Optional[str], label: str) -> str:
    return f"[{label}]({rel})" if rel else ""


def next_steps(execution: Dict[str, Any]) -> List[str]:
    """What the person should do next, from what happened (deterministic, no model)."""
    cases = execution.get("cases") or []
    by = {v: [c for c in cases if c.get("verdict") == v] for v in VERDICT_ORDER}
    out: List[str] = []
    if by["fail_app_bug"]:
        ids = ", ".join(c["id"] for c in by["fail_app_bug"])
        out.append(f"Look at the application: {ids} ran every step and an assertion did not hold. Check the expected value "
                   "against the cited code first; if the expectation is right, this is a bug to report.")
    if by["fail_test_defect"]:
        ids = ", ".join(c["id"] for c in by["fail_test_defect"])
        out.append(f"Fix the test, not the site: {ids} could not act on an element (see the failed step and how many elements "
                   "matched). Correct the locator in `ui_map.json` / the case and run `testgen-execute` again.")
    missing = execution.get("missing_data") or {}
    names = sorted(k for k in missing if k)
    if names:
        out.append("Provide test data in the YAML given with `--test-data`: " + ", ".join(f"`{n}`" for n in names)
                   + " (secrets as `${ENV_NAME}` references, never as values in the file).")
    kinds = {c.get("blocked_kind") for c in by["blocked"]}
    if "login" in kinds:
        out.append("Login failed: check the auth profile (`auth_profiles:` in the test-data YAML), the credentials and the "
                   "success check; rerun with `--fresh-login`.")
    if "environment" in kinds:
        out.append("The site could not be reached for some cases: check the URL, the network and `--allow-host`, then rerun.")
    if "destructive" in kinds:
        out.append("A destructive click was refused (delete / pay / order words). Run against a test environment and set "
                   "`destructive_actions: allow` in testgen.yaml if it is intended.")
    if "writes" in kinds:
        out.append("Cases that write data were blocked: use a test environment and pass `--allow-writes` to run them.")
    if "clarification" in kinds:
        out.append("Answer the open questions of the blocked cases (`needs_clarification`) and design them again.")
    if "spec" in kinds:
        out.append("Some cases could not be turned into a spec (unsupported step or assertion): see the reasons below.")
    flaky = [c["id"] for c in cases if c.get("flaky")]
    if flaky:
        out.append(f"Flaky (passed only on the retry): {', '.join(flaky)}. Check waits and test data before trusting them.")
    if not out:
        out.append("Nothing to do: every selected case passed." if by["pass"] else "No case was run.")
    out.append("The generated specs are in `specs/` and run on their own: `npx playwright test --config playwright.config.ts` "
               "from this folder.")
    return out


def render_report(case_set: Any, execution: Dict[str, Any]) -> str:
    """`report.md`: summary, one section per case, test data needed, blocked / skipped with reasons, what to do next."""
    cases_by_id = {c.id: c for c in getattr(case_set, "cases", None) or []}
    counts = _counts(execution)
    rows = execution.get("cases") or []
    total = len(rows)
    ran = [c for c in rows if c.get("verdict") not in ("blocked", "skipped")]
    rt = execution.get("runner") or {}
    settings = execution.get("settings") or {}
    L: List[str] = []
    L.append(f"# Test execution report: {execution.get('run_id') or getattr(case_set, 'run_id', '')}")
    L.append("")
    L.append(f"- Project: {execution.get('project') or getattr(case_set, 'project', '')}")
    L.append(f"- Site under test: {execution.get('base_url') or '(not set)'}")
    if execution.get("mode") == "specs_only":
        L.append("- Mode: specs written, nothing was run")
    if rt.get("playwright") or rt.get("node"):
        L.append(f"- Runner: Playwright {rt.get('playwright') or '?'}, Node {rt.get('node') or '?'}"
                 + (f", {rt['duration_s']} s" if rt.get("duration_s") is not None else ""))
    login = execution.get("login") or {}
    if login.get("profile"):
        L.append(f"- Login: profile `{login['profile']}`, {login.get('status')}"
                 + (f" ({login['reason']})" if login.get("reason") else ""))
    if settings.get("allow_writes"):
        L.append("- Data-writing cases were allowed (`--allow-writes`).")
    if rt.get("timed_out"):
        L.append("- The run was stopped at its time limit; unfinished cases are blocked.")
    L.append("")
    L.append("## Summary")
    L.append("")
    L.append("| Verdict | Cases |")
    L.append("|---|---|")
    for v in VERDICT_ORDER:
        L.append(f"| {VERDICT_LABEL[v]} | {counts[v]} |")
    L.append(f"| Total | {total} |")
    flaky = [c["id"] for c in rows if c.get("flaky")]
    if flaky:
        L.append("")
        L.append(f"Flaky (passed only on the retry): {', '.join(flaky)}.")
    L.append("")
    L.append("| Case | Verdict | Title | Why |")
    L.append("|---|---|---|---|")
    for c in rows:
        L.append(f"| {c['id']} | {VERDICT_LABEL.get(c.get('verdict'), c.get('verdict'))}{' (flaky)' if c.get('flaky') else ''} "
                 f"| {_cell(c.get('title'), 90)} | {_cell(c.get('reason'), 160)} |")
    L.append("")
    L.append("Verdicts: " + "; ".join(f"**{VERDICT_LABEL[v]}**: {VERDICT_MEANING[v]}" for v in VERDICT_ORDER) + ".")
    L.append("")

    L.append("## Cases that ran")
    L.append("")
    if not ran:
        L.append("No case ran.")
        L.append("")
    for c in ran:
        case = cases_by_id.get(c["id"])
        L.append(f"### {c['id']}: {c.get('title') or ''} ({VERDICT_LABEL.get(c['verdict'])})")
        L.append("")
        L.append(f"- Verdict: **{VERDICT_LABEL.get(c['verdict'])}**, confidence {c.get('confidence') or '?'}"
                 + (", flaky (passed on the retry)" if c.get("flaky") else ""))
        L.append(f"- Why: {c.get('reason') or ''}")
        if c.get("requirement_ids"):
            L.append(f"- Requirements: {', '.join(c['requirement_ids'])}")
        if case is not None and case.steps:
            L.append("- Steps:")
            for i, s in enumerate(case.steps, 1):
                L.append(f"  {_step_line(i, s)}")
        fs = c.get("failed_step")
        if fs:
            L.append(f"- Failed step: {fs.get('i')} ({fs.get('action')})"
                     + (f" on `{fs['target']}`" if fs.get("target") else "")
                     + (f", {fs['found']} element(s) matched" if fs.get("found") is not None else "")
                     + (f": {_cell(fs.get('error'), 240)}" if fs.get("error") else ""))
        for a in c.get("failed_asserts") or []:
            L.append(f"- Failed assertion {a.get('id')} ({a.get('kind')})"
                     + (f", {a.get('says')}" if a.get("says") else "")
                     + f": expected {_val(a.get('expected'))}, actual {_val(a.get('actual'))}"
                     + (f", {a['found']} element(s) matched" if a.get("found") is not None else ""))
        ev = c.get("evidence") or {}
        links = [x for x in (_link(ev.get("screenshot"), "screenshot"), _link(ev.get("steps"), "steps"),
                             _link(ev.get("asserts"), "assertions"), _link(ev.get("network"), "network"),
                             _link(ev.get("console"), "console"), _link(ev.get("trace"), "trace"),
                             _link(c.get("spec"), "spec")) if x]
        if links:
            L.append("- Evidence: " + ", ".join(links))
        for h in c.get("hints") or []:
            L.append(f"- Hint: {h}")
        L.append("")

    needs = execution.get("missing_data") or {}
    L.append("## Test data needed")
    L.append("")
    if needs:
        L.append("| Name | Needed by |")
        L.append("|---|---|")
        for name in sorted(needs):
            L.append(f"| `{name}` | {', '.join(needs[name])} |")
    else:
        L.append("None missing.")
    L.append("")

    not_run = [c for c in rows if c.get("verdict") in ("blocked", "skipped")]
    L.append("## Blocked and skipped")
    L.append("")
    if not_run:
        L.append("| Case | Verdict | Title | Reason |")
        L.append("|---|---|---|---|")
        for c in not_run:
            L.append(f"| {c['id']} | {VERDICT_LABEL[c['verdict']]} | {_cell(c.get('title'), 90)} | {_cell(c.get('reason'), 200)} |")
    else:
        L.append("None.")
    L.append("")

    L.append("## What to do next")
    L.append("")
    for s in next_steps(execution):
        L.append(f"- {s}")
    L.append("")
    return "\n".join(L)
