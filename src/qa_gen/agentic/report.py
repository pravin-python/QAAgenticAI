from __future__ import annotations

"""Stage 6, the report for people: `report.md` of a run, made from `execution.json` (what happened) and `cases.json` (what the
cases are). Pure text, no model and no browser; `testgen-report` renders it again from `execution.json`.

The report must not make a reader file a bug that is not there, nor trust a pass that proves little:
  * the bottom line separates failures the evidence puts on the site (by confidence) from failures of the tests themselves
    and from failures nobody can decide without a person (`execute_stage` / `failure_cause` decide, this module only says it)
  * every failed check shows its cause and where its expected value comes from (task quote / code citation)
  * every case that ran lists what it checked, so a pass can be weighed
  * requirement coverage shows which requirements were verified, which failed and which no case tested, and why
  * cases the design stage did not approve show the reason of the review, not only their status
  * when `cases.json` changed after the execution (re-designed run), the changed cases are marked stale and shown with the
    steps that really ran, never with the new case's steps

Everything is in the order of the cases file, so the same execution always gives the same report. Secrets never get here:
`execution.json` is already redacted, and the case steps only hold placeholders (`{{secret.x}}`).
"""

import re
from typing import Any, Dict, List, Optional, Sequence, Set

VERDICT_ORDER = ("pass", "fail_app_bug", "fail_test_defect", "fail_needs_review", "blocked", "skipped")
FAILING = ("fail_app_bug", "fail_test_defect", "fail_needs_review")
SIDE_TYPES = ("ui",)  # case types whose failure does not make a functional requirement FAILING
VERDICT_LABEL = {
    "pass": "PASS",
    "fail_app_bug": "FAIL (app bug)",
    "fail_test_defect": "FAIL (test defect)",
    "fail_needs_review": "FAIL (needs review)",
    "blocked": "BLOCKED",
    "skipped": "SKIPPED",
}
VERDICT_MEANING = {
    "pass": "every step and assertion held",
    "fail_app_bug": "the steps ran and a check failed for a reason the evidence puts on the site (the element was read and "
                    "differs from the task / code, a message never appeared, the page answered an error)",
    "fail_test_defect": "the test is at fault, not the site: a step could not act on its element, or a check could never hold "
                        "(it reads back the typed value, looks at a page the test had left, points at the wrong element)",
    "fail_needs_review": "a check failed and the evidence cannot tell the site from the test: a person must look",
    "blocked": "the case could not be run (missing test data, login failed, environment, destructive or data-writing action, "
               "open question)",
    "skipped": "not run on purpose (not automatable, not approved by the review, or not selected)",
}
CAUSE_LABEL = {"app": "the site", "test": "the test", "unknown": "undecided"}


def _cell(text: Any, limit: int = 140) -> str:
    s = " ".join(str(text if text is not None else "").split()).replace("|", "\\|")
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def _val(v: Any, limit: int = 200) -> str:
    if v is None:
        return "(none)"
    s = v if isinstance(v, str) else repr(v) if not isinstance(v, (int, float, bool)) else str(v)
    s = " ".join(str(s).split())
    return f"`{s if len(s) <= limit else s[: limit - 1] + '…'}`"


def _g(o: Any, k: str) -> Any:
    return o.get(k) if isinstance(o, dict) else getattr(o, k, None)


def _step_line(i: int, step: Any) -> str:
    """One step in words, from the case (placeholders only, never a secret value)."""
    action = _g(step, "action") or "?"
    target = _g(step, "locator") or _g(step, "target")
    bits = [f"{i}. {action}"]
    if _g(step, "url"):
        bits.append(str(_g(step, "url")))
    if target:
        bits.append(f"`{target}`")
    if _g(step, "data") not in (None, ""):
        bits.append(f"with {_g(step, 'data')!r}")
    return " ".join(bits)


def _ran_step_line(s: Dict[str, Any]) -> str:
    """One step as the runner recorded it (`steps.json`): used when the case changed after the run."""
    return (f"{s.get('i')}. {s.get('action') or '?'}" + (f" `{s['target']}`" if s.get("target") else "")
            + ("" if s.get("ok", True) else " (failed)"))


def _counts(execution: Dict[str, Any]) -> Dict[str, int]:
    out = {v: 0 for v in VERDICT_ORDER}
    for c in execution.get("cases") or []:
        if c.get("verdict") in out:
            out[c["verdict"]] += 1
    if not execution.get("cases"):
        given = (execution.get("summary") or {}).get("counts") or {}
        out.update({v: int(given.get(v, 0)) for v in VERDICT_ORDER})
    return out


def _link(rel: Optional[str], label: str) -> str:
    return f"[{label}]({rel})" if rel else ""


def _expected_from(a: Any) -> str:
    """Where the expected value of an assertion comes from, in words."""
    if a is None:
        return ""
    src, ref = _g(a, "source") or "", _g(a, "ref") or ""
    if src == "task" and ref:
        return f"task: \"{_cell(ref, 120)}\""
    if src == "kb" and ref:
        return f"code `{ref}`"
    return "no source given"


def _assertion_line(a: Any) -> str:
    kind = _g(a, "kind") or "?"
    exp = _g(a, "expected")
    neg = " not" if _g(a, "negate") else ""
    says = _g(a, "says") or ""
    target = _g(a, "locator") or _g(a, "target")
    body = f"{_g(a, 'id') or '?'} ({kind}{neg})" + (f" {says}" if says else "")
    if exp not in (None, ""):
        body += f": expected {_val(exp, 160)}"
    if target and kind not in ("url_contains", "response_status"):
        body += f" on `{_cell(target, 120)}`"
    src = _expected_from(a)
    return body + (f"; from {src}" if src else "")


def stale_cases(case_set: Any, execution: Dict[str, Any]) -> Dict[str, str]:
    """Case id -> why its execution row no longer describes the case in `cases.json` (re-designed since the run). Rows
    carry the case's content hash (`case_hash`); older executions without one are compared by title."""
    try:
        from src.qa_gen.agentic.design_stage import content_hash
    except Exception:  # pragma: no cover - the report must render even without the design stage
        content_hash = None
    cases = {c.id: c for c in getattr(case_set, "cases", None) or []}
    out: Dict[str, str] = {}
    for r in execution.get("cases") or []:
        c = cases.get(r.get("id"))
        if c is None:
            out[r["id"]] = "the case is no longer in cases.json"
        elif r.get("case_hash") and content_hash is not None:
            if content_hash(case_set, c.id) != r["case_hash"]:
                out[r["id"]] = "the case changed in cases.json after this run"
        elif (r.get("title") or "") != (c.title or ""):
            out[r["id"]] = "the case in cases.json has another title than the one that ran"
    return out


def _requirement_rows(case_set: Any, rows: List[Dict[str, Any]], stale: Dict[str, str],
                      absent_live: Sequence[str] = ()) -> List[Dict[str, Any]]:
    """Per requirement: the verdicts of its cases and one status, verified / partly verified / FAILING / open question /
    not verified / not tested. `partly verified` also when its cases passed but the design checks found something the
    requirement names that no assertion checks (`validation.requirement_gaps`); `open question` when only a question for a
    person stands for it; `absent_live`: requirements none of whose elements the live probe found, said in the reason."""
    reqs = list(getattr(case_set, "requirements", None) or [])
    questions: Dict[str, str] = {}
    for c in getattr(case_set, "cases", None) or []:
        if _g(c, "needs_clarification"):
            for rid in _g(c, "requirement_ids") or []:
                questions.setdefault(rid, str(_g(c, "needs_clarification")))
    gaps: Dict[str, List[Any]] = {}
    for g in ((getattr(case_set, "validation", None) or {}).get("requirement_gaps") or []):
        gaps.setdefault(g.get("requirement_id"), []).append(g.get("value"))
    by_req: Dict[str, List[Dict[str, Any]]] = {}
    case_type = {c.id: str(_g(c, "type") or "") for c in getattr(case_set, "cases", None) or []}
    for r in rows:
        if r["id"] in stale:
            continue
        narrowed = r.get("requirements_failed")
        for rid in r.get("requirement_ids") or []:
            if r.get("verdict") in FAILING and narrowed and rid not in narrowed and not r.get("failed_step"):
                # every check of the case ran, and the failed ones belong to another requirement: this one's held
                by_req.setdefault(rid, []).append({**r, "verdict": "pass", "reason": f"its checks held ({r['id']} failed on "
                                                   f"{', '.join(narrowed)})"})
                continue
            if r.get("verdict") in FAILING and narrowed and rid not in narrowed:
                continue  # a step failed before the checks: nothing of this requirement was checked
            by_req.setdefault(rid, []).append({**r, "kind": case_type.get(r["id"], "")})
    explained = {}
    for nc in getattr(case_set, "not_covered", None) or []:
        rid = _g(nc, "requirement_id")
        if rid and not _g(nc, "obligation_id"):
            explained.setdefault(rid, _g(nc, "reason"))
    out = []
    for q in reqs:
        rid = _g(q, "id")
        got = by_req.get(rid, [])
        # an accessibility or look-and-feel case that fails is a finding about the requirement's element, not proof that
        # the behaviour the requirement names is broken: it never makes the requirement FAILING on its own
        side = [r for r in got if r.get("kind") in SIDE_TYPES and r["verdict"] in FAILING]
        core = [r for r in got if r not in side]
        v = [r["verdict"] for r in core]
        if "fail_app_bug" in v:
            status = "FAILING"
        elif "pass" in v and not any(x in FAILING or x == "blocked" for x in v):
            status = "verified"  # a case that should have run and did not (blocked) leaves part of it unchecked
        elif "pass" in v:
            status = "partly verified"
        elif got:
            status = "not verified"
        else:
            status = "not tested"
        why = ""
        if status in ("not verified", "not tested", "partly verified"):
            left = [r for r in got if r["verdict"] != "pass" and not _duplicate(r)]
            why = "; ".join(f"{r['id']} {VERDICT_LABEL.get(r['verdict'], r['verdict'])}" for r in left[:4])
            if not got:
                why = explained.get(rid) or "no approved case covers it"
        if side:
            note = "; ".join(f"{r['id']} {VERDICT_LABEL.get(r['verdict'], r['verdict'])} ({r.get('kind')})" for r in side[:3])
            why = "; ".join(x for x in (why, f"{_g(side[0], 'kind') or 'ui'} finding, not the behaviour: {note}") if x)
            if status == "not tested":
                status = "not verified"
        if status in ("verified", "partly verified") and gaps.get(rid):
            status = "partly verified"
            why = "; ".join(x for x in (why, "not checked by any case: " + ", ".join(repr(v) for v in gaps[rid][:4])) if x)
        if status in ("not verified", "not tested") and rid in questions:
            status = "open question"
            why = f"a person must answer: {questions[rid]}"
        if rid in set(absent_live) and status not in ("verified", "FAILING"):
            why = "not on the live site (the live probe found none of its elements)" + (f"; {why}" if why else "")
        out.append({"id": rid, "text": _g(q, "text") or "", "status": status,
                    "cases": ", ".join(f"{r['id']} {VERDICT_LABEL.get(r['verdict'], r['verdict'])}" for r in got) or "-",
                    "why": why})
    return out


def _duplicate(row: Dict[str, Any]) -> bool:
    """A case the review rejected as a copy of another one: nothing is lost by not running it."""
    return row.get("verdict") == "skipped" and bool(row.get("duplicate_of"))


def _with_duplicate(row: Dict[str, Any], case: Any, stale: Dict[str, str]) -> Dict[str, Any]:
    """The row, with `duplicate_of` when the review rejected the case only as a copy of another case."""
    if case is None or row["id"] in stale or row.get("verdict") != "skipped":
        return row
    probs = (_g(case, "review") or {}).get("gate_problems") or []
    codes = {p.get("code") for p in probs if isinstance(p, dict)}
    if codes == {"duplicate_case"}:
        import re

        m = re.search(r"\b(C\d+)\b", " ".join(str(p.get("detail") or "") for p in probs))
        return {**row, "duplicate_of": m.group(1) if m else "another case"}
    return row


def _review_reason(case: Any) -> str:
    """Why the design stage did not approve a case: the first gate problem or judge finding."""
    review = _g(case, "review") or {}
    for p in review.get("gate_problems") or []:
        d = p.get("detail") if isinstance(p, dict) else str(p)
        code = p.get("code") if isinstance(p, dict) else ""
        return f"code check {code}: {d}" if code else str(d)
    j = review.get("judge") or {}
    for key in ("bad_assertions", "problems"):
        for p in j.get(key) or []:
            text = p.get("reason") or p.get("problem") if isinstance(p, dict) else str(p)
            if text:
                return f"judge: {text}"
    return ""


def sure_bug(row: Dict[str, Any], execution: Dict[str, Any]) -> bool:
    """An app-bug verdict a reader may report: high confidence, which the executor's evidence check only gives to a mismatch
    code confirmed from the saved page (or the page itself answering 4xx / 5xx)."""
    return row.get("verdict") == "fail_app_bug" and row.get("confidence") == "high"


def next_steps(execution: Dict[str, Any], *, stale: Optional[Dict[str, str]] = None,
               untested: Optional[List[str]] = None, questions: Optional[List[str]] = None) -> List[str]:
    """What the person should do next, from what happened (deterministic, no model)."""
    cases = execution.get("cases") or []
    stale = stale or {}
    by = {v: [c for c in cases if c.get("verdict") == v and c["id"] not in stale] for v in VERDICT_ORDER}
    out: List[str] = []
    if stale:
        out.append(f"Run `testgen-execute` again: {', '.join(sorted(stale))} changed in cases.json after this run, so their "
                   "verdicts below describe the old cases.")
    bugs = by["fail_app_bug"]
    sure = [c["id"] for c in bugs if sure_bug(c, execution)]
    likely = [c["id"] for c in bugs if c["id"] not in sure]
    if sure:
        out.append(f"Report to the developers: {', '.join(sure)} read the element and it differs from the value the task or "
                   "the cited code gives. Check the expected value against its source first.")
    if likely:
        out.append(f"Reproduce by hand before reporting: {', '.join(likely)} failed on the site's side, but the evidence is "
                   "indirect (see each case's cause).")
    if by["fail_needs_review"]:
        ids = [c["id"] for c in by["fail_needs_review"]]
        unbacked = [c["id"] for c in by["fail_needs_review"] if "not backed" in (c.get("reason") or "") or "code read" in (c.get("reason") or "")
                    or any((a.get("error") or "").startswith("the executor said") for a in c.get("failed_asserts") or [])]
        out.append(f"Look at the screenshot and the cause of {', '.join(ids)}: the evidence cannot tell a site bug from a test problem."
                   + (f" For {', '.join(unbacked)} the executor's claim and the page disagree (the cause says what code read): if the "
                      "screenshot shows what the case expects, the executor misread it and a rerun with "
                      f"`--only {','.join(unbacked)}` usually settles it; if it does not, it is a site bug to reproduce by hand." if unbacked else ""))
    if by["fail_test_defect"]:
        ids = ", ".join(c["id"] for c in by["fail_test_defect"])
        out.append(f"Fix the tests, not the site: {ids}. Each case's cause says what is wrong. The executor uses the case's own "
                   "locators and expected values: correct them in `cases.json` (or fix `ui_map.json` and run `testgen-design` "
                   "again), then run `testgen-execute` again.")
    missing = execution.get("missing_data") or {}
    names = sorted(k for k in missing if k)
    if names:
        out.append("Provide test data in the YAML given with `--test-data`: " + ", ".join(f"`{n}`" for n in names)
                   + " (secrets as `${ENV_NAME}` references, never as values in the file).")
    kinds = {c.get("blocked_kind") for c in by["blocked"]}
    assumed = [c["id"] for c in by["blocked"] if c.get("blocked_kind") == "data" and c.get("failed_asserts")]
    if assumed:
        out.append(f"Give real test data for {', '.join(assumed)}: they searched for made-up values the store may not hold "
                   "(`data:` in the test data file).")
    if "login" in kinds:
        out.append("Login failed: check the auth profile (`auth_profiles:` in the test-data YAML), the credentials and the "
                   "success check; rerun with `--fresh-login`.")
    if "setting_off" in kinds:
        off = [c["id"] for c in by["blocked"] if c.get("blocked_kind") == "setting_off"]
        out.append(f"{', '.join(off)} not run: the admin setting that shows these elements is off on the live site (not a bug). "
                   "Turn it on, or point the run at a site where it is on, then rerun.")
    if "environment" in kinds:
        env = [c["id"] for c in by["blocked"] if c.get("blocked_kind") == "environment"]
        if any(c.get("verdict") not in ("blocked", "skipped") for c in cases):  # other cases loaded the site: it was slow
            out.append(f"The site did not answer in time for {', '.join(env)} while other cases loaded it (a slow or busy "
                       f"site, not a bug): rerun them with `--only {','.join(env)}`.")
        else:
            out.append("The site could not be reached: check the URL, the network and `--allow-host`, then rerun.")
    if "slow_page" in kinds:
        slow = [c["id"] for c in by["blocked"] if c.get("blocked_kind") == "slow_page"]
        out.append(f"The site answered but was too slow for {', '.join(slow)} (not a bug verdict): rerun them with "
                   f"`--only {','.join(slow)}`, or raise the action timeout.")
    if "executor" in kinds:
        ex = [c["id"] for c in by["blocked"] if c.get("blocked_kind") == "executor"]
        out.append(f"The executor did not finish {', '.join(ex)} (it ran out of time or stopped without a final report), so these say "
                   f"nothing about the site. See `executor claims and calls` of each to find where its calls went, then rerun "
                   f"them with `--only {','.join(ex)}`; if the same cases stall again the executor model is the problem.")
    if "runner" in kinds:
        out.append("The runner gave no result for some cases (time limit, crash): see `logs/` and rerun them with `--only`.")
    if "destructive" in kinds or "refused" in kinds:
        out.append("A click was refused (delete / pay / order words). Run against a test environment and set "
                   "`destructive_actions: allow` in testgen.yaml if it is intended.")
    if "writes" in kinds:
        out.append("Cases that write data were blocked: use a test environment and pass `--allow-writes` to run them.")
    if "clarification" in kinds:
        asked = [c["id"] for c in by["blocked"] if c.get("blocked_kind") == "clarification"]
        out.append(f"Answer the open question(s) of {', '.join(asked)}"
                   + (f" ({', '.join(questions)})" if questions else "") + " and run `testgen-design` again.")
    review = [c["id"] for c in by["skipped"] if "review status" in (c.get("reason") or "") and not _duplicate(c)]
    if review:
        out.append(f"{', '.join(review)} {'was' if len(review) == 1 else 'were'} not approved by the design review and did not run: see their reasons under "
                   "Blocked and skipped, then run `testgen-design` again.")
    if questions and "clarification" not in kinds:  # otherwise said above, with the blocked cases
        out.append(f"Answer the open question(s) of {', '.join(questions)} (see Requirement coverage), then run "
                   "`testgen-design` again.")
    if untested:
        out.append(f"No case verified {', '.join(untested)}: see Requirement coverage.")
    slow_pages = sorted({h for c in cases for h in c.get("hints") or [] if str(h).startswith("slow page load:")})
    if slow_pages:
        out.append(f"Site speed (a finding, not a test failure): {slow_pages[0]}"
                   + (f" (+{len(slow_pages) - 1} more)" if len(slow_pages) > 1 else ""))
    flaky = [c["id"] for c in cases if c.get("flaky")]
    if flaky:
        out.append(f"Flaky (passed only on the retry): {', '.join(flaky)}. Check waits and test data before trusting them.")
    if not out:
        if by["pass"] and len(by["pass"]) == len(cases):
            out.append("Nothing to do: every case passed.")
        elif by["pass"]:
            out.append("Nothing to fix: every case that ran passed.")
        else:
            out.append("No case was run.")
    return out


def render_report(case_set: Any, execution: Dict[str, Any]) -> str:
    """`report.md`: bottom line, summary, requirement coverage, one section per case, test data needed, blocked / skipped
    with reasons, what to do next."""
    cases_by_id = {c.id: c for c in getattr(case_set, "cases", None) or []}
    counts = _counts(execution)
    rows = execution.get("cases") or []
    total = len(rows)
    ran = [c for c in rows if c.get("verdict") not in ("blocked", "skipped")]
    rt = execution.get("runner") or {}
    settings = execution.get("settings") or {}
    inputs = execution.get("inputs") or {}
    stale = stale_cases(case_set, execution)
    rows = [_with_duplicate(r, cases_by_id.get(r["id"]), stale) for r in rows]
    execution = {**execution, "cases": rows}
    req_rows = _requirement_rows(case_set, rows, stale, inputs.get("requirements_absent_live") or ())
    untested = [r["id"] for r in req_rows if r["status"] in ("not verified", "not tested")]
    questions = [r["id"] for r in req_rows if r["status"] == "open question"]
    L: List[str] = []
    L.append(f"# Test execution report: {execution.get('run_id') or getattr(case_set, 'run_id', '')}")
    L.append("")
    L.append(f"- Project: {execution.get('project') or getattr(case_set, 'project', '')}")
    L.append(f"- Site under test: {execution.get('base_url') or '(not set)'}")
    if getattr(case_set, "task", None):
        L.append(f"- Task: {_cell(case_set.task, 300)}")
    if rt.get("server") or rt.get("engine") == "mcp":
        L.append(f"- Runner: AI executor on Playwright MCP ({rt.get('server') or '?'}), model {rt.get('model') or '?'}, "
                 f"{rt.get('tool_calls', 0)} browser calls in {rt.get('duration_s', 0)} s. The executor reports what it saw; "
                 "every claim was re-checked by code against its saved evidence, and an unbacked claim is never a pass or a bug.")
    login = execution.get("login") or {}
    if login.get("profile"):
        L.append(f"- Login: profile `{login['profile']}`, {login.get('status')}"
                 + (f" ({login['reason']})" if login.get("reason") else ""))
    if settings.get("allow_writes"):
        L.append("- Data-writing cases were allowed (`--allow-writes`).")
    if rt.get("timed_out"):
        L.append("- The run was stopped at its time limit; unfinished cases are blocked.")
    if inputs.get("ui_map_changed_since_design"):
        L.append("- `ui_map.json` changed after the cases were designed (re-explored or re-probed): the cases ran with the "
                 "locators they were designed with; run `testgen-design` again to use the new map.")
    if inputs.get("designed_with_probe") is False and inputs.get("ui_map_probed"):
        L.append("- The cases were designed before the live probe ran: hidden elements and live validation rules were not "
                 "known to the designer.")
    if inputs and inputs.get("ui_map_probed") is False:
        L.append("- The UI map was not checked on the live site (`testgen-probe` did not run): locators are unverified, so "
                 "more failures stay undecided.")
    L.append("")
    if stale:
        L.append(f"> **Stale:** {len(stale)} case(s) changed in `cases.json` after this run ({', '.join(sorted(stale))}). Their "
                 "verdicts describe the cases as they ran, shown with the steps that ran; run `testgen-execute` again.")
        L.append("")

    # the bottom line: what a reader should act on
    live_rows = [r for r in rows if r["id"] not in stale]
    bugs = [r for r in live_rows if r.get("verdict") == "fail_app_bug"]
    sure = [r["id"] for r in bugs if sure_bug(r, execution)]
    likely = [r["id"] for r in bugs if r["id"] not in sure]
    tdef = [r["id"] for r in live_rows if r.get("verdict") == "fail_test_defect"]
    rev = [r["id"] for r in live_rows if r.get("verdict") == "fail_needs_review"]
    L.append("## Bottom line")
    L.append("")
    L.append(f"- Site bugs found: {', '.join(sure) if sure else 'none'}"
             + (f"; likely, to reproduce by hand: {', '.join(likely)}" if likely else ""))
    L.append(f"- Failures caused by the tests themselves (not site bugs): {', '.join(tdef) if tdef else 'none'}")
    if rev:
        L.append(f"- Failures a person must review (site or test undecided): {', '.join(rev)}")
    unfinished = [r["id"] for r in live_rows if r.get("verdict") == "blocked" and r.get("blocked_kind") == "executor"]
    if unfinished:
        L.append(f"- Cases the executor did not finish, so nothing is known about them (executor problem: time limit or no final "
                 f"report; not a site bug, not a test defect): {', '.join(unfinished)}")
    L.append(f"- Passed: {counts['pass']} of {len(ran)} case(s) that ran"
             + (f"; {total - len(ran)} did not run (blocked or skipped)" if total - len(ran) else ""))
    if req_rows:
        done = sum(1 for r in req_rows if r["status"] == "verified")
        partly = [r["id"] for r in req_rows if r["status"] == "partly verified"]
        L.append(f"- Requirements verified: {done} of {len(req_rows)}"
                 + (f"; partly: {', '.join(partly)}" if partly else "")
                 + (f"; open questions: {', '.join(questions)}" if questions else "")
                 + (f"; not verified: {', '.join(untested)}" if untested else ""))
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
        conf = f" ({c.get('confidence')})" if c.get("verdict") in FAILING and c.get("confidence") else ""
        L.append(f"| {c['id']} | {VERDICT_LABEL.get(c.get('verdict'), c.get('verdict'))}{conf}{' (flaky)' if c.get('flaky') else ''}"
                 f"{' (stale)' if c['id'] in stale else ''} | {_cell(c.get('title'), 90)} | {_cell(c.get('reason'), 160)} |")
    L.append("")
    L.append("Verdicts: " + "; ".join(f"**{VERDICT_LABEL[v]}**: {VERDICT_MEANING[v]}" for v in VERDICT_ORDER) + ".")
    L.append("")

    if req_rows:
        L.append("## Requirement coverage")
        L.append("")
        L.append("| Requirement | Status | Cases | Why not verified |")
        L.append("|---|---|---|---|")
        for r in req_rows:
            L.append(f"| {r['id']}: {_cell(r['text'], 110)} | {r['status']} | {_cell(r['cases'], 120)} | {_cell(r['why'], 160)} |")
        L.append("")

    L.append("## Cases that ran")
    L.append("")
    if not ran:
        L.append("No case ran.")
        L.append("")
    for c in ran:
        case = cases_by_id.get(c["id"])
        is_stale = c["id"] in stale
        L.append(f"### {c['id']}: {c.get('title') or ''} ({VERDICT_LABEL.get(c['verdict'])})")
        L.append("")
        if is_stale:
            L.append(f"- **Stale:** {stale[c['id']]}; below is what ran.")
        L.append(f"- Verdict: **{VERDICT_LABEL.get(c['verdict'])}**, confidence {c.get('confidence') or '?'}"
                 + (", flaky (passed on the retry)" if c.get("flaky") else ""))
        L.append(f"- Why: {c.get('reason') or ''}")
        if c.get("requirement_ids"):
            L.append(f"- Requirements: {', '.join(c['requirement_ids'])}")
        if case is not None and not is_stale and case.preconditions:
            L.append("- Preconditions (not checked by the run): " + "; ".join(_cell(p, 160) for p in case.preconditions[:4]))
        if case is not None and not is_stale and case.steps:
            L.append("- Steps:")
            for i, s in enumerate(case.steps, 1):
                L.append(f"  {_step_line(i, s)}")
        elif c.get("steps"):
            L.append("- Steps that ran:")
            for s in c["steps"]:
                if isinstance(s, dict):
                    L.append(f"  {_ran_step_line(s)}")
        if case is not None and not is_stale and case.assertions:
            L.append("- Checked:")
            failed_ids: Set[str] = {a.get("id") for a in c.get("failed_asserts") or []}
            held_ids: Set[str] = {x.get("id") for x in c.get("asserts") or [] if isinstance(x, dict) and x.get("ok")}
            for a in case.assertions:
                if a.id in failed_ids:
                    mark = "failed"
                elif a.id in held_ids or c["verdict"] == "pass":
                    mark = "held"
                else:
                    mark = "not run"  # a step failed before the checks
                L.append(f"  - [{mark}] {_assertion_line(a)}")
        fs = c.get("failed_step")
        if fs:
            L.append(f"- Failed step: {fs.get('i')} ({fs.get('action')})"
                     + (f" on `{fs['target']}`" if fs.get("target") else "")
                     + (f", {fs['found']} element(s) matched" if fs.get("found") is not None and fs.get("found") >= 0 else "")
                     + (f": {_cell(fs.get('error'), 240)}" if fs.get("error") else ""))
            if isinstance(fs.get("cause"), dict):
                L.append(f"  - Cause: {CAUSE_LABEL.get(fs['cause'].get('by'), '?')} ({fs['cause'].get('code')}): "
                         f"{_cell(fs['cause'].get('why'), 300)}")
        for a in c.get("failed_asserts") or []:
            actual = ("(no element matched)" if a.get("found") == 0 else _val(a.get("actual")) if a.get("actual") is not None
                      else "(not recorded)")
            L.append(f"- Failed assertion {a.get('id')} ({a.get('kind')})"
                     + (f", {a.get('says')}" if a.get("says") else "")
                     + f": expected {_val(a.get('expected'))}, actual {actual}"
                     + (f", {a['found']} element(s) matched" if a.get("found") not in (None, 0) else ""))
            cause = a.get("cause")
            if isinstance(cause, dict):
                L.append(f"  - Cause: {CAUSE_LABEL.get(cause.get('by'), '?')} ({cause.get('code')}): {_cell(cause.get('why'), 300)}")
        ev = c.get("evidence") or {}
        links = [x for x in (_link(ev.get("screenshot"), "screenshot"), _link(ev.get("steps"), "steps"),
                             _link(ev.get("asserts"), "assertions"), _link(ev.get("network"), "network"),
                             _link(ev.get("console"), "console"),
                             _link(ev.get("executor"), "executor claims and calls")) if x]
        step_shots = ev.get("step_screenshots") or {}
        for sk in sorted(step_shots, key=lambda x: int(x) if str(x).isdigit() else 9999):
            lk = _link(step_shots[sk], f"step {sk}")
            if lk:
                links.append(lk)
        if links:
            L.append("- Evidence: " + ", ".join(links))
        obs = list(c.get("observations") or [])
        walled = [o for o in obs if "(host_not_allowed)" in str(o.get("text") or "")]
        if walled:  # third-party fonts, analytics and the like that the allow-list keeps out: one line, not a wall of them
            hosts = sorted({m.group(1) for o in walled for m in [re.search(r"https?://([^/\s]+)", str(o.get("text") or ""))] if m})
            L.append(f"- Not a finding: {len(walled)} request(s) to other sites ({', '.join(hosts[:6])}) were blocked by the host "
                     "allow-list of this run; the page works without them")
        for o in [o for o in obs if o not in walled][:8]:
            L.append(f"- Observation ({o.get('kind') or 'other'}, {o.get('by') or 'executor'}): {_cell(o.get('text'), 240)}")
        if c.get("stop_reason") and c.get("verdict") in ("blocked", "fail_needs_review"):
            L.append(f"- The executor stopped: {_cell(c['stop_reason'], 240)}")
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
            reason = c.get("reason") or ""
            case = cases_by_id.get(c["id"])
            if c.get("duplicate_of"):
                reason = f"duplicate of {c['duplicate_of']} (rejected by the review; nothing is lost: that case covers it)"
            elif case is not None and c["id"] not in stale and "review status" in reason:
                extra = _review_reason(case)
                if extra:
                    reason = f"{reason}; {extra}"
            L.append(f"| {c['id']} | {VERDICT_LABEL[c['verdict']]} | {_cell(c.get('title'), 90)} | {_cell(reason, 260)} |")
    else:
        L.append("None.")
    L.append("")

    L.append("## What to do next")
    L.append("")
    for s in next_steps(execution, stale=stale, untested=untested, questions=questions):
        L.append(f"- {s}")
    L.append("")
    return "\n".join(L)
