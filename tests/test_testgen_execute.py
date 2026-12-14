"""Stage 5-6 (executor + report): verdicts from Playwright results (pure unit tests, hand-made result dicts), case selection,
report parsing and rendering, the CLI, and an end-to-end run of the pinned Playwright runner against a local fixture site
(skipped when the runner is not installed)."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from src.qa_gen.agentic import execute_stage as ex
from src.qa_gen.agentic import report as rp
from src.qa_gen.agentic.models import Assertion, CaseSet, Step, TestCase


# ----------------------------------------------------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------------------------------------------------
def mk_case(cid="C1", *, status="approved", steps=None, assertions=None, **kw) -> TestCase:
    steps = steps if steps is not None else [Step(action="goto", url="/"), Step(action="click", target="T1", locator="page.locator('#go')")]
    assertions = assertions if assertions is not None else [Assertion(id="A1", kind="visible", target="T2", locator="page.locator('#out')",
                                                                      says="the result is shown")]
    return TestCase(id=cid, title=f"title of {cid}", steps=steps, assertions=assertions, review={"status": status}, **kw)


def att(name, data, ctype="application/json"):
    body = json.dumps(data) if not isinstance(data, (str, bytes)) else data
    body = body.encode() if isinstance(body, str) else body
    return {"name": name, "contentType": ctype, "body": base64.b64encode(body).decode()}


def pw_test(status, results, *, file="specs/C1.spec.ts", title="C1: t", case="C1", project="chromium"):
    return {"title": title, "ok": status in ("expected", "flaky"), "file": file,
            "tests": [{"projectName": project, "status": status, "annotations": [{"type": "case", "description": case}],
                       "results": results}]}


def pw_report(*specs):
    return {"suites": [{"title": "x.spec.ts", "file": "x.spec.ts", "specs": list(specs), "suites": []}], "errors": [], "stats": {}}


def result(status, errors=(), atts=(), retry=0, duration=10):
    return {"status": status, "retry": retry, "duration": duration, "errors": [{"message": e} for e in errors],
            "attachments": list(atts)}


def verdict_of(case, status, results, tmp_path=None):
    rep = ex.parse_playwright_report(pw_report(pw_test(status, results, case=case.id)))
    pw = rep["cases"][case.id]
    ev = ex.extract_evidence(pw["attempts"][-1], tmp_path or Path("."))
    return ex.classify(case, pw, ev)


STEP_ERR = "\x1b[31mError: [testgen:step i={i} action={a} found={n}] {m}\x1b[0m\n  at fixtures.ts:1"
ASSERT_ERR = "Error: [testgen:assert id={id} kind={k} found={n}] {m}\n  at x"


# ----------------------------------------------------------------------------------------------------------------------
# classify
# ----------------------------------------------------------------------------------------------------------------------
def test_pass_and_flaky_pass():
    c = mk_case()
    v = verdict_of(c, "expected", [result("passed", atts=[att("steps.json", [{"i": 0, "ok": True}]),
                                                          att("asserts.json", [{"id": "A1", "ok": True}])])])
    assert v["verdict"] == "pass" and v["flaky"] is False and v["confidence"] == "high"
    f = verdict_of(c, "flaky", [result("failed", [ASSERT_ERR.format(id="A1", k="visible", n=0, m="x")]), result("passed", retry=1)])
    assert f["verdict"] == "pass" and f["flaky"] is True and any("flaky" in h for h in f["hints"])


def test_step_not_found_is_a_test_defect_with_the_match_count():
    c = mk_case()
    v = verdict_of(c, "unexpected", [result("failed", [STEP_ERR.format(i=1, a="click", n=0, m="locator not found")], atts=[
        att("steps.json", [{"i": 0, "action": "goto", "ok": True}, {"i": 1, "action": "click", "target": "page.locator('#go')", "ok": False}])])])
    assert v["verdict"] == "fail_test_defect" and v["confidence"] == "high"
    assert v["failed_step"]["i"] == 1 and v["failed_step"]["found"] == 0 and v["failed_step"]["target"] == "page.locator('#go')"
    assert "matched 0 elements" in v["reason"]


def test_step_strict_violation_is_a_test_defect():
    c = mk_case()
    v = verdict_of(c, "unexpected", [result("failed", [STEP_ERR.format(i=1, a="click", n=2, m="strict mode violation")])])
    assert v["verdict"] == "fail_test_defect" and v["failed_step"]["found"] == 2 and "strict mode violation" in v["reason"]


def test_assertion_failure_is_an_app_bug_with_expected_and_actual():
    c = mk_case(preconditions=["Admin setting x/y is enabled (default 1)", "a brand exists"],
                assertions=[Assertion(id="A1", kind="text_equals", target="T2", locator="page.locator('#out')", expected="3 results",
                                      source="kb", ref="a.phtml:3-3@abc", says="the result is shown")])
    v = verdict_of(c, "unexpected", [result("failed", [ASSERT_ERR.format(id="A1", k="text_equals", n=1, m="boom")], atts=[
        att("asserts.json", [{"id": "A1", "kind": "text_equals", "ok": False, "found": 1, "expected": "3 results", "actual": "2 results"}]),
        att("network.json", [{"method": "GET", "url": "http://h/x", "status": 500}]),
        att("console.json", [{"type": "error", "text": "boom", "url": "http://h/"}])])])
    assert v["verdict"] == "fail_app_bug" and v["confidence"] == "high"
    fa = v["failed_asserts"][0]
    assert (fa["id"], fa["expected"], fa["actual"], fa["found"]) == ("A1", "3 results", "2 results", 1)
    assert fa["says"] == "the result is shown"
    assert any(h.startswith("precondition not verified: Admin setting") for h in v["hints"])
    assert not any("a brand exists" in h for h in v["hints"])
    assert any("GET http://h/x -> 500" in h for h in v["hints"]) and any("console error" in h for h in v["hints"])
    assert fa["cause"]["by"] == "app" and fa["cause"]["code"] == "differs_from_source"
    # the same failure with an expected value that has no task quote or code citation is less certain
    c.assertions[0].source, c.assertions[0].ref = "", ""
    v = verdict_of(c, "unexpected", [result("failed", [ASSERT_ERR.format(id="A1", k="text_equals", n=1, m="boom")], atts=[
        att("asserts.json", [{"id": "A1", "kind": "text_equals", "ok": False, "found": 1, "expected": "3 results", "actual": "2 results"}])])])
    assert v["verdict"] == "fail_app_bug" and v["confidence"] == "medium"


def test_assertion_on_absent_target_nobody_ever_saw_needs_review_not_an_app_bug():
    # no UI map / probe evidence: a wrong locator and a missing element look the same
    c = mk_case()
    v = verdict_of(c, "unexpected", [result("failed", [ASSERT_ERR.format(id="A1", k="visible", n=0, m="not found")])])
    assert v["verdict"] == "fail_needs_review" and v["confidence"] == "low"
    assert v["failed_asserts"][0]["cause"]["code"] == "locator_never_seen" and "no element matched" in v["reason"]


def test_missing_results_of_assumed_store_data_need_test_data_not_an_app_bug():
    # the design stage kept a case that expects results for a value it made up, and said so; when only those results
    # are missing, the store may simply hold no such data: blocked (needs test data), never an app bug
    c = mk_case()
    c.review = {"data_assumed": ["qwerty"], "data_assumed_asserts": ["A1"]}
    v = verdict_of(c, "unexpected", [result("failed", [ASSERT_ERR.format(id="A1", k="count", n=0, m="expected >= 1")])])
    assert v["verdict"] == "blocked" and v["blocked_kind"] == "data" and "'qwerty'" in v["reason"]
    # another assertion failing is still evidence: an app bug
    c.review = {"data_assumed": ["qwerty"], "data_assumed_asserts": ["A2"]}
    v = verdict_of(c, "unexpected", [result("failed", [ASSERT_ERR.format(id="A1", k="count", n=0, m="expected >= 1")])])
    assert v["verdict"] in ex.FAILING
    # also without a failure marker (the runner's raw error): the same verdict
    c.review = {"data_assumed": ["qwerty"], "data_assumed_asserts": ["A1"]}
    v = verdict_of(c, "unexpected", [result("failed", ["Error: boom"], atts=[
        att("asserts.json", [{"id": "A1", "kind": "count", "ok": False, "found": 0, "expected": "results"}])])])
    assert v["verdict"] == "blocked" and v["blocked_kind"] == "data"


def test_assertion_strict_violation_is_a_test_defect():
    v = verdict_of(mk_case(), "unexpected", [result("failed", [ASSERT_ERR.format(id="A1", k="visible", n=2, m="strict mode violation: locator resolved to 2 elements")])])
    assert v["verdict"] == "fail_test_defect"


def test_goto_answered_500_is_an_app_bug():
    c = mk_case(steps=[Step(action="goto", url="/boom")], assertions=[])
    v = verdict_of(c, "unexpected", [result("failed", [STEP_ERR.format(i=1, a="goto", n=-1, m="the page answered 500")], atts=[
        att("page.json", {"final_url": "http://h/boom", "title": "", "first_goto_status": 500})])])
    assert v["verdict"] == "fail_app_bug" and "HTTP 500" in v["reason"]


def test_page_that_answered_500_makes_the_failed_assertion_an_app_bug_with_that_reason():
    c = mk_case(steps=[Step(action="goto", url="/boom")])
    v = verdict_of(c, "unexpected", [result("failed", [ASSERT_ERR.format(id="A1", k="visible", n=0, m="not found")], atts=[
        att("page.json", {"final_url": "http://h/boom", "title": "", "first_goto_status": 500})])])
    assert v["verdict"] == "fail_app_bug" and v["reason"].startswith("the page answered HTTP 500") and v["confidence"] == "high"
    assert v["hints"][0] == "the first page answered HTTP 500"


def test_first_goto_unreachable_is_blocked_environment():
    c = mk_case(steps=[Step(action="goto", url="/")])
    v = verdict_of(c, "unexpected", [result("failed", [STEP_ERR.format(i=1, a="goto", n=-1, m="page.goto: net::ERR_CONNECTION_REFUSED at http://x/")])])
    assert v["verdict"] == "blocked" and v["blocked_kind"] == "environment"
    # without a marker too
    v2 = verdict_of(c, "unexpected", [result("failed", ["Error: page.goto: net::ERR_NAME_NOT_RESOLVED at http://nope/\nCall log"])])
    assert v2["verdict"] == "blocked" and v2["blocked_kind"] == "environment"


def test_destructive_refusal_and_login_failure_are_blocked():
    v = verdict_of(mk_case(), "unexpected", [result("failed", ["Error: [testgen:blocked destructive] click on 'Delete account' refused"])])
    assert v["verdict"] == "blocked" and v["blocked_kind"] == "destructive" and "Delete account" in v["reason"]
    v = verdict_of(mk_case(), "unexpected", [result("failed", ["Error: [testgen:login] the site rejected the login"])])
    assert v["verdict"] == "blocked" and v["reason"] == "login failed (the site rejected the login)"
    # a skipped test that carries the marker in its annotation
    rep = pw_report(pw_test("skipped", [result("skipped")], case="C1"))
    rep["suites"][0]["specs"][0]["tests"][0]["annotations"].append({"type": "skip", "description": "[testgen:blocked destructive] x"})
    pw = ex.parse_playwright_report(rep)["cases"]["C1"]
    assert ex.classify(mk_case(), pw, {})["blocked_kind"] == "destructive"


def test_markerless_errors_fall_back_to_low_confidence():
    v = verdict_of(mk_case(), "unexpected", [result("timedOut", ["Test timeout of 60000ms exceeded."])])
    assert v["verdict"] == "fail_test_defect" and v["confidence"] == "low" and "Test timeout" in v["reason"]
    assert ex.classify(mk_case(), None, {})["verdict"] == "blocked"


def test_markers_are_found_through_ansi_codes_and_stack_noise():
    m = ex.parse_markers("\x1b[31mError: [testgen:step i=3 action=fill found=1] x y\x1b[0m\n at")
    assert m == [{"kind": "step", "attrs": {"i": "3", "action": "fill", "found": "1"}, "flags": [], "msg": "x y"}]
    assert ex.parse_markers("[testgen:blocked destructive] why")[0]["flags"] == ["destructive"]


# ----------------------------------------------------------------------------------------------------------------------
# report parsing
# ----------------------------------------------------------------------------------------------------------------------
def test_parse_report_collects_cases_setup_and_attachments(tmp_path):
    shot = tmp_path / "s.png"
    shot.write_bytes(b"\x89PNG")
    rep = pw_report(
        pw_test("expected", [result("passed")], case="C1"),
        pw_test("unexpected", [result("failed", ["e"], atts=[{"name": "screenshot", "contentType": "image/png", "path": str(shot)}])],
                case="R2-C3", file="specs/R2-C3.spec.ts"),
        pw_test("expected", [result("passed")], file="specs/auth.setup.ts", title="testgen login: x", case="", project="setup"))
    rep["suites"][0]["suites"] = [{"title": "n", "specs": [pw_test("skipped", [result("skipped")], title="C9: z", case="C9")], "suites": []}]
    p = ex.parse_playwright_report(rep)
    assert sorted(p["cases"]) == ["C1", "C9", "R2-C3"] and len(p["setup"]) == 1
    ev = ex.extract_evidence(p["cases"]["R2-C3"]["attempts"][-1], tmp_path)
    assert ev["screenshot"] == (b"\x89PNG", ".png")


def test_redacting_inline_bodies_of_the_report(monkeypatch):
    class Fake:
        secrets = {"pw": "s3cr3t-Pa55!"}

    from src.qa_gen.agentic import exec_data as ed

    rep = pw_report(pw_test("expected", [result("passed", atts=[att("steps.json", [{"x": "typed s3cr3t-Pa55! here"}]),
                                                                att("screenshot", b"\x89PNGs3cr3t-Pa55!", "image/png")])]))
    ed_obj = ed.ExecData(secrets={"pw": "s3cr3t-Pa55!"})
    assert ex._redact_report_bodies(rep, ed_obj) is True
    a = rep["suites"][0]["specs"][0]["tests"][0]["results"][0]["attachments"]
    assert b"s3cr3t" not in base64.b64decode(a[0]["body"]) and b"{{secret.pw}}" in base64.b64decode(a[0]["body"])
    assert b"s3cr3t" in base64.b64decode(a[1]["body"])  # binary: left alone (screenshots are not scanned)


# ----------------------------------------------------------------------------------------------------------------------
# which cases run
# ----------------------------------------------------------------------------------------------------------------------
def test_case_selection_reasons_and_order_of_checks():
    cases = [mk_case("C1"), mk_case("C2", automatable=False), mk_case("C3", status="rejected"), mk_case("C4", writes_data=True),
             mk_case("C5"), mk_case("C6", status="needs_clarification", needs_clarification="which one?"),
             mk_case("C7", status="draft"), mk_case("C8")]
    d = ex.decide_cases(cases, only=None, allow_writes=False, missing={"C5": ["data.term", "secret.pw"]})
    assert d["C1"] == {"state": "runnable"} and d["C8"] == {"state": "runnable"}
    assert (d["C2"]["verdict"], d["C2"]["reason"]) == ("skipped", "not automatable")
    assert d["C3"]["verdict"] == "skipped" and "rejected" in d["C3"]["reason"]
    assert d["C7"]["verdict"] == "skipped"
    assert d["C4"]["verdict"] == "blocked" and d["C4"]["reason"].startswith("writes data") and d["C4"]["blocked_kind"] == "writes"
    assert d["C5"]["reason"] == "needs test data data.term, secret.pw" and d["C5"]["blocked_kind"] == "data"
    assert d["C6"]["reason"] == "needs clarification: which one?" and d["C6"]["blocked_kind"] == "clarification"
    assert ex.decide_cases(cases, only=None, allow_writes=True, missing={})["C4"] == {"state": "runnable"}
    o = ex.decide_cases(cases, only=["C1", "C4"], allow_writes=True, missing={})
    assert o["C1"]["state"] == "runnable" and o["C4"]["state"] == "runnable" and o["C8"]["reason"] == "not selected (--only)"
    login = ex.decide_cases([mk_case("C1")], only=None, allow_writes=False, missing={}, login_missing=["secret.pw"])
    assert login["C1"]["reason"] == "needs test data secret.pw"


def test_default_runner_kills_the_process_group_on_timeout(tmp_path):
    import sys
    import time

    t0 = time.time()
    r = ex.default_runner([sys.executable, "-c", "import time,sys; print('hi'); sys.stdout.flush(); time.sleep(60)"],
                          cwd=tmp_path, env={"PATH": "/usr/bin:/bin"}, timeout=1.5)
    assert r.timed_out and time.time() - t0 < 20
    ok = ex.default_runner([sys.executable, "-c", "print('out'); import sys; print('err', file=sys.stderr); sys.exit(3)"],
                           cwd=tmp_path, env={"PATH": "/usr/bin:/bin"}, timeout=30)
    assert (ok.returncode, ok.stdout.strip(), ok.stderr.strip(), ok.timed_out) == (3, "out", "err", False)


# ----------------------------------------------------------------------------------------------------------------------
# report.md
# ----------------------------------------------------------------------------------------------------------------------
def _execution():
    row = lambda i, v, reason, **kw: {"id": i, "title": f"title of {i}", "verdict": v, "reason": reason, "confidence": "high",  # noqa: E731
                                      "flaky": False, "requirement_ids": ["R1"], "failed_step": None, "failed_asserts": [], "hints": [],
                                      "evidence": {}, "blocked_kind": None, "spec": f"specs/{i}.spec.ts", **kw}
    rows = [row("C1", "pass", "ok"),
            row("C2", "fail_app_bug", "assertion A1 did not hold", failed_asserts=[{"id": "A1", "kind": "text_equals", "expected": "3 results",
                                                                                     "actual": "2 results", "found": 1, "says": "count label"}],
                hints=["precondition not verified: admin setting"], evidence={"screenshot": "artifacts/C2/screenshot.png"}),
            row("C3", "fail_test_defect", "step 1 matched 0 elements", failed_step={"i": 1, "action": "click", "target": "#x", "found": 0, "error": "nf"}),
            row("C4", "blocked", "needs test data data.term", blocked_kind="data"),
            row("C5", "skipped", "not automatable"), row("C6", "pass", "flaky pass", flaky=True)]
    counts = {v: sum(1 for r in rows if r["verdict"] == v) for v in ex.VERDICTS}
    return {"run_id": "r1", "project": "p", "base_url": "http://x", "runner": {"playwright": "1.65.2", "node": "24", "duration_s": 3.2},
            "summary": {"counts": counts}, "missing_data": {"data.term": ["C4"]}, "login": {}, "settings": {}, "cases": rows}


def test_report_has_all_sections_and_is_deterministic():
    cs = CaseSet(run_id="r1", project="p", kb={}, stage={}, cases=[mk_case(f"C{i}") for i in range(1, 7)])
    md = rp.render_report(cs, _execution())
    for h in ("# Test execution report: r1", "## Summary", "## Cases that ran", "## Test data needed", "## Blocked and skipped", "## What to do next"):
        assert h in md
    assert "| PASS | 2 |" in md and "| FAIL (app bug) | 1 |" in md and "| BLOCKED | 1 |" in md and "| SKIPPED | 1 |" in md
    assert "expected `3 results`, actual `2 results`" in md and "[screenshot](artifacts/C2/screenshot.png)" in md
    assert "Hint: precondition not verified: admin setting" in md
    assert "| `data.term` | C4 |" in md and "needs test data data.term" in md and "not automatable" in md
    assert "Flaky (passed only on the retry): C6" in md and "title of C1" in md
    assert rp.render_report(cs, _execution()) == md


# ----------------------------------------------------------------------------------------------------------------------
# run_execute with an injected runner (no browser), the pipeline chain and the commands
# ----------------------------------------------------------------------------------------------------------------------
def _write_cases(folder: Path, cases) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    cs = CaseSet(run_id="unit-run", project="unit", kb={}, stage={}, base_url="https://shop.example.com/some/page", cases=cases)
    (folder / "cases.json").write_text(cs.model_dump_json(indent=1), encoding="utf-8")
    return folder


def _fake_report(run: Path, ids_status):
    """A runner that writes a hand-made results.json for `{case id: (pw status, results)}`."""
    specs = [pw_test(st, res, case=i, title=f"{i}: t", file=f"specs/{i}.spec.ts") for i, (st, res) in ids_status.items()]

    def runner(cmd, *, cwd, env, timeout):
        runner.calls.append({"cmd": cmd, "cwd": cwd, "env": env, "timeout": timeout})
        (cwd / "report").mkdir(exist_ok=True)
        (cwd / "report" / "results.json").write_text(json.dumps(pw_report(*specs)), encoding="utf-8")
        return ex.RunnerResult(1, "stdout", "stderr", False, 1.5)

    runner.calls = []
    return runner


def test_run_execute_with_a_fake_runner_writes_both_outputs_and_the_command(tmp_path):
    run = _write_cases(tmp_path / "r", [mk_case("C1"), mk_case("C2"), mk_case("C3", automatable=False)])
    runner = _fake_report(run, {"C1": ("expected", [result("passed")]),
                                "C2": ("unexpected", [result("failed", [ASSERT_ERR.format(id="A1", k="visible", n=1, m="x")])] * 2)})
    res = ex.run_execute(run, base_url="http://127.0.0.1:9", runner=runner)
    assert res["counts"] == {"pass": 1, "fail_app_bug": 1, "fail_test_defect": 0, "fail_needs_review": 0, "blocked": 0, "skipped": 1}
    call = runner.calls[0]
    assert call["cmd"] == ["npx", "--no-install", "playwright", "test", "--config", "playwright.config.ts"] and call["cwd"] == run
    assert call["env"]["TESTGEN_RUN_ID"] == "unit-run" and call["env"]["TESTGEN_UNIQUE"] and call["timeout"] == 1800
    doc = json.loads((run / "execution.json").read_text(encoding="utf-8"))
    assert [c["id"] for c in doc["cases"]] == ["C1", "C2", "C3"] and doc["summary"]["failing"] == ["C2"]
    assert doc["base_url"] == "http://127.0.0.1:9" and doc["run_id"] == "unit-run" and doc["runner"]["exit_code"] == 1
    assert (run / "report.md").is_file() and (run / "logs" / "playwright.stdout.log").read_text() == "stdout"
    assert not (run / "cases.csv").exists() and not (run / "judge.json").exists()


def test_only_keeps_the_last_verdict_of_unchanged_cases_and_inputs_record_what_ran(tmp_path):
    run = _write_cases(tmp_path / "r", [mk_case("C1"), mk_case("C2")])
    first = _fake_report(run, {"C1": ("expected", [result("passed")]),
                               "C2": ("unexpected", [result("failed", [ASSERT_ERR.format(id="A1", k="visible", n=0, m="x")])])})
    ex.run_execute(run, base_url="http://127.0.0.1:9", runner=first)
    doc = json.loads((run / "execution.json").read_text(encoding="utf-8"))
    assert doc["inputs"]["case_hashes"]["C1"] and doc["cases"][0]["case_hash"] == doc["inputs"]["case_hashes"]["C1"]
    assert doc["inputs"]["ui_map_probed"] is False
    again = _fake_report(run, {"C2": ("expected", [result("passed")])})
    res = ex.run_execute(run, base_url="http://127.0.0.1:9", runner=again, only=["C2"])
    rows = {c["id"]: c for c in res["cases"]}
    assert rows["C2"]["verdict"] == "pass" and rows["C1"]["verdict"] == "pass" and "not run again" in rows["C1"]["reason"]
    # a case that changed since is not carried: its old verdict describes another case
    cs = json.loads((run / "cases.json").read_text(encoding="utf-8"))
    cs["cases"][0]["title"] = "changed"
    (run / "cases.json").write_text(json.dumps(cs), encoding="utf-8")
    res = ex.run_execute(run, base_url="http://127.0.0.1:9", runner=again, only=["C2"])
    assert {c["id"]: c["verdict"] for c in res["cases"]}["C1"] == "skipped"


def test_run_execute_cases_json_base_url_is_cut_to_its_origin_and_non_local_hosts_are_refused(tmp_path):
    from src.execution.browser_session import ExecutionSafetyError

    run = _write_cases(tmp_path / "r", [mk_case("C1")])
    with pytest.raises(ExecutionSafetyError):
        ex.run_execute(run, runner=lambda *a, **k: pytest.fail("a browser must not start"))
    res = ex.run_execute(run, allow_hosts=["shop.example.com"], runner=_fake_report(run, {"C1": ("expected", [result("passed")])}))
    assert res["base_url"] == "https://shop.example.com"
    with pytest.raises(ex.ExecuteError):
        ex.run_execute(tmp_path / "empty", base_url="http://localhost")


def test_runner_failures_block_the_cases_with_the_reason_and_redact_the_logs(tmp_path, monkeypatch):
    monkeypatch.setenv("UNIT_SECRET", FAKE_SECRET)
    td = tmp_path / "td.yaml"
    td.write_text("secrets:\n  pw: ${UNIT_SECRET}\n", encoding="utf-8")
    run = _write_cases(tmp_path / "r", [mk_case("C1")])
    seen = {}

    def crashing(cmd, *, cwd, env, timeout):
        seen["env"] = env
        return ex.RunnerResult(1, "", f"boom with {FAKE_SECRET} inside", False, 0.1)

    res = ex.run_execute(run, base_url="http://localhost:1", test_data=td, runner=crashing)
    row = res["cases"][0]
    assert row["verdict"] == "blocked" and row["reason"].startswith("not run: the runner produced no report: boom with")
    assert FAKE_SECRET not in row["reason"] and "{{secret.pw}}" in row["reason"]
    assert seen["env"]["TESTGEN_SECRET_PW"] == FAKE_SECRET  # the child gets it, no file does
    assert _only_text_leaks(run) == []
    assert "no report" in json.loads((run / "execution.json").read_text())["runner"]["problem"]

    res = ex.run_execute(run, base_url="http://localhost:1", test_data=td, runner=lambda *a, **k: ex.RunnerResult(-9, "", "", True, 9))
    assert res["cases"][0]["reason"] == "not run: the run was stopped at its time limit"
    assert json.loads((run / "execution.json").read_text())["runner"]["timed_out"] is True

    def raising(*a, **k):
        raise OSError("npx missing")

    assert "npx missing" in ex.run_execute(run, base_url="http://localhost:1", runner=raising)["cases"][0]["reason"]


def _only_text_leaks(run: Path):
    return [str(p) for p in run.rglob("*") if p.is_file() and "node_modules" not in p.parts and not p.is_symlink()
            and FAKE_SECRET in p.read_text(encoding="utf-8", errors="replace")]


def test_missing_data_blocks_and_is_listed_for_the_report(tmp_path):
    run = _write_cases(tmp_path / "r", [mk_case("C1", steps=[Step(action="goto", url="/"), Step(action="fill", locator="page.locator('#q')", data="{{data.term}}")]),
                                        mk_case("C2")])
    res = ex.run_execute(run, base_url="http://localhost:1", runner=_fake_report(run, {"C2": ("expected", [result("passed")])}))
    assert {c["id"]: c["verdict"] for c in res["cases"]} == {"C1": "blocked", "C2": "pass"}
    assert res["missing_data"] == {"data.term": ["C1"]}
    assert "| `data.term` | C1 |" in (run / "report.md").read_text(encoding="utf-8")


def test_stage_stop_reason_for_the_design_stage():
    from src.qa_gen.agentic.pipeline import stage_stop_reason

    cs = lambda *st: SimpleNamespace(cases=[mk_case(f"C{i}", status=s) for i, s in enumerate(st)])  # noqa: E731
    assert stage_stop_reason("design", {"cases": cs("rejected", "needs_clarification")}) == "stage design produced no approved test case"
    assert stage_stop_reason("design", {"cases": cs("rejected", "approved")}) is None
    assert stage_stop_reason("design", {"run_dir": "x"}) is None  # a stub result never stops the chain


def _stub_stages(monkeypatch, tmp_path, approved: bool):
    import src.qa_gen.agentic.context_stage as cs
    import src.qa_gen.agentic.design_stage as ds
    import src.qa_gen.agentic.execute_stage as es_
    import src.qa_gen.agentic.explore_stage as ex_
    import src.qa_gen.agentic.live_probe as lp

    calls = []
    monkeypatch.setattr(lp, "run_probe", lambda d, url, hosts: calls.append(("probe", url, hosts)) or {"ok": True})
    monkeypatch.setattr(cs, "run_task_context", lambda *a: calls.append("context") or {"run_dir": str(tmp_path)})
    monkeypatch.setattr(ex_, "run_explore", lambda d, p, m: calls.append("explore") or {"run_dir": str(d)})
    monkeypatch.setattr(ds, "run_design", lambda *a, **k: calls.append("design") or {
        "run_dir": str(tmp_path), "cases": SimpleNamespace(cases=[mk_case("C1", status="approved" if approved else "rejected")])})
    monkeypatch.setattr(es_, "run_execute", lambda d, **k: calls.append(("execute", str(d), k)) or {"counts": {}})
    return calls


def test_pipeline_runs_stage_5_only_when_asked_and_when_a_case_is_approved(tmp_path, monkeypatch):
    from src.qa_gen.agentic import pipeline as pl

    calls = _stub_stages(monkeypatch, tmp_path, approved=True)
    pl.run_task_pipeline("car", "https://shop.example/a/page?x=1", "t")
    # default: no execution, but the read-only probe checks the UI map before design (the designer needs what it finds)
    assert calls == ["context", "explore", ("probe", "https://shop.example/a/page?x=1", ()), "design"]
    calls.clear()
    pl.run_task_pipeline("car", "https://shop.example", "t", probe=False)
    assert calls == ["context", "explore", "design"]
    calls.clear()
    seen = []
    res = pl.run_task_pipeline("car", "https://shop.example/a/page", "t", test_data=Path("td.yaml"), execute=True, auth="shop",
                               allow_hosts=("a.example",), report=lambda st, r: seen.append(st))
    assert calls[:2] == ["context", "explore"] and calls[2][0] == "probe" and calls[3] == "design"
    assert calls[4][0] == "execute" and seen[-1] == "execute"
    kw = calls[4][2]
    # the cases' goto paths are relative to the site, as with a standalone testgen-execute
    assert kw["base_url"] == "https://shop.example" and kw["auth"] == "shop" and kw["allow_hosts"] == ("a.example",)
    assert kw["project"] == "car" and kw["test_data"] == Path("td.yaml") and "stopped_after" not in res
    calls.clear()
    _stub_stages(monkeypatch, tmp_path, approved=False)
    res = pl.run_task_pipeline("car", "https://shop.example", "t", execute=True)
    assert res["stopped_after"] == "design" and "no approved test case" in res["stop_reason"]


def test_testgen_command_chains_the_executor_only_with_the_flag(monkeypatch):
    import src.cli_qa as cli
    from src.cli import app
    from src.qa_gen.agentic import pipeline as pl

    got = {}
    monkeypatch.setattr(pl, "run_task_pipeline", lambda project, url, task, expected, **kw: got.update(kw) or {"run_dir": "/tmp/run"})
    monkeypatch.setattr(cli, "tool_list_projects", lambda: {"projects": [{"project_id": "car"}]})
    base = ["testgen", "--url", "https://shop.example", "--project", "car", "--task", "x", "--expected", ""]
    assert CliRunner().invoke(app, base).exit_code == 0
    assert "execute" not in got
    r = CliRunner().invoke(app, [*base, "--execute", "--allow-host", "a.example", "--allow-host", "b.example", "--auth", "shop"])
    assert r.exit_code == 0, r.output
    assert got["execute"] is True and got["auth"] == "shop" and got["allow_hosts"] == ("a.example", "b.example")
    assert "execution.json" in r.output and "report.md" in r.output
    assert CliRunner().invoke(app, [*base, "--auth", "shop"]).exit_code == 2  # --auth needs --execute
    monkeypatch.setattr(pl, "run_task_pipeline", lambda *a, **k: {"run_dir": "/tmp/run", "stopped_after": "design",
                                                                   "stop_reason": "stage design produced no approved test case"})
    r = CliRunner().invoke(app, [*base, "--execute"])
    assert r.exit_code == 1 and "Not executed" in r.output and "Stopped after" not in r.output


def test_testgen_execute_and_specs_commands(tmp_path, monkeypatch):
    import src.qa_gen.agentic.execute_stage as es_
    from src.cli import app

    run = _write_cases(tmp_path / "r", [mk_case("C1")])
    got = {}

    def fake(d, **kw):
        got.update(kw, d=d)
        if kw.get("specs_only"):
            return {"mode": "specs_only", "run_dir": str(d), "base_url": "http://x", "specs": {"C1": "specs/C1.spec.ts"}, "files": [],
                    "blocked": {}, "skipped": {}, "missing_data": {}, "warning": "host not allowed for execution"}
        return {"mode": "executed", "run_dir": str(d), "base_url": "http://x", "counts": {"pass": 1, "fail_app_bug": 1, "fail_test_defect": 0,
                                                                                            "blocked": 0, "skipped": 0},
                "cases": [{"id": "C1", "verdict": "pass", "reason": "ok", "flaky": False}, {"id": "C2", "verdict": "fail_app_bug", "reason": "bad", "flaky": False}],
                "failing": ["C2"], "missing_data": {}, "login": {"profile": None}, "execution_path": str(d / "execution.json"),
                "report_path": str(d / "report.md")}

    monkeypatch.setattr(es_, "run_execute", fake)
    r = CliRunner().invoke(app, ["testgen-execute", "--run", str(run), "--url", "http://x", "--auth", "shop", "--allow-host", "a.example",
                                 "--allow-writes", "--only", "C1, C2", "--headed", "--fresh-login", "--test-data", "td.yaml", "-p", "unit"])
    assert r.exit_code == 0, r.output  # failing tests are not a command failure
    assert "Failing: C2" in r.output and "report.md" in r.output and "execution.json" in r.output
    assert got["base_url"] == "http://x" and got["auth"] == "shop" and got["allow_hosts"] == ("a.example",) and got["allow_writes"] is True
    assert got["only"] == ["C1", "C2"] and got["headed"] and got["fresh_login"] and got["project"] == "unit" and got["test_data"] == Path("td.yaml")
    r = CliRunner().invoke(app, ["testgen-specs", "--run", str(run), "--url", "http://x", "--only", "C1"])
    assert r.exit_code == 0 and got["specs_only"] is True and "host not allowed" in r.output and "C1.spec.ts" in r.output
    assert CliRunner().invoke(app, ["testgen-execute", "--run", str(tmp_path / "nothing")]).exit_code == 2
    assert CliRunner().invoke(app, ["testgen-report", "--run", str(run)]).exit_code == 2  # no execution.json yet


def test_testgen_execute_usage_errors_exit_2_with_a_message(tmp_path):
    from src.cli import app

    run = _write_cases(tmp_path / "r", [mk_case("C1")])
    r = CliRunner().invoke(app, ["testgen-execute", "--run", str(run), "--url", "https://shop.example.com"])
    assert r.exit_code == 2 and "allowlist" in r.output
    r = CliRunner().invoke(app, ["testgen-execute", "--run", str(run), "--url", "http://localhost", "--only", "C9"])
    assert r.exit_code == 2 and "unknown case id" in r.output


# ----------------------------------------------------------------------------------------------------------------------
# end to end: the pinned Playwright runner against the local fixture site
# ----------------------------------------------------------------------------------------------------------------------
import importlib.util  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402
import urllib.parse  # noqa: E402
import zipfile  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "testgen_site"
FAKE_SECRET = "s3cr3t-Pa55!"
EXPECTED = {
    "C1": "pass", "C2": "pass", "C3": "pass", "C4": "pass",
    "C5": "fail_app_bug", "C6": "fail_app_bug",
    "C7": "fail_test_defect", "C8": "fail_test_defect",
    "C9": "blocked", "C10": "blocked", "C11": "blocked", "C12": "blocked",
    "C13": "skipped", "C14": "skipped",
    "C15": "pass", "C16": "pass", "C17": "pass", "C18": "blocked",
}
TEST_DATA = """\
data:
  shop_user: tester
secrets:
  shop_password: ${FAKE_ENV}
auth_profiles:
  shop:
    login_url: /login
    user: "{{data.shop_user}}"
    password: "{{secret.shop_password}}"
    success_url_contains: /account
    failure_visible: "page.locator('#login-error')"
"""


def _runner_ready():
    from src.qa_gen.agentic import spec_gen

    return spec_gen.runner_ready()


def _site_module():
    spec = importlib.util.spec_from_file_location("testgen_fixture_site", FIXTURE / "server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _forms(secret: str):
    raw = secret.encode()
    forms = {secret.encode(), urllib.parse.quote(secret, safe="").encode(), urllib.parse.quote_plus(secret).encode(),
             json.dumps(secret)[1:-1].encode()}
    for pad in range(3):  # base64 of the secret at each alignment inside a longer text is checked by the body decoder below
        forms.add(base64.b64encode(raw))
        forms.add(base64.b64encode(raw).rstrip(b"="))
    return {f for f in forms if f}


def _leaks(run_dir: Path, secret: str):
    """Every file under the run folder (also inside .zip) that holds the secret raw, encoded, or inside a decoded
    base64 body of a JSON file."""
    bad = []
    forms = _forms(secret)

    def check(name: str, data: bytes):
        if any(f in data for f in forms):
            bad.append(name)
            return
        if name.endswith(".json"):
            try:
                doc = json.loads(data.decode("utf-8", "replace"))
            except ValueError:
                return

            def walk(x):
                if isinstance(x, dict):
                    b = x.get("body")
                    if isinstance(b, str):
                        try:
                            if secret.encode() in base64.b64decode(b):
                                bad.append(name + " (decoded body)")
                        except Exception:
                            pass
                    for v in x.values():
                        walk(v)
                elif isinstance(x, list):
                    for v in x:
                        walk(v)

            walk(doc)

    for root, dirs, files in os.walk(run_dir, followlinks=False):
        dirs[:] = [d for d in dirs if d != "node_modules"]
        for f in files:
            p = Path(root) / f
            if p.is_symlink():
                continue
            data = p.read_bytes()
            check(str(p.relative_to(run_dir)), data)
            if zipfile.is_zipfile(p):
                with zipfile.ZipFile(p) as z:
                    for n in z.namelist():
                        check(f"{p.relative_to(run_dir)}!{n}", z.read(n))
    return bad


@pytest.fixture(scope="module")
def e2e(tmp_path_factory):
    ok, why = _runner_ready()
    if not ok:
        pytest.skip(f"Playwright runner not ready: {why}")
    base = tmp_path_factory.mktemp("e2e")
    mp = pytest.MonkeyPatch()
    mp.setenv("FAKE_ENV", FAKE_SECRET)
    from src.qa_gen.agentic import exec_data as ed

    # short timeouts: the failing cases wait for their element (twice, with the retry)
    mp.setattr(ed, "load_exec_settings", lambda project_id, path=None: ed.ExecSettings(
        timeouts={"action_ms": 1500, "expect_ms": 1500, "test_ms": 30000, "login_ms": 8000}))
    mod = _site_module()
    site, _t = mod.serve(FAKE_SECRET)
    run = base / "run"
    run.mkdir()
    shutil.copy(FIXTURE / "cases.json", run / "cases.json")
    td = base / "test_data.yaml"
    td.write_text(TEST_DATA, encoding="utf-8")
    try:
        first = ex.run_execute(run, base_url=site.url, test_data=td, auth="shop")
        v1 = {c["id"]: c["verdict"] for c in first["cases"]}
        flaky1 = [c["id"] for c in first["cases"] if c["flaky"]]
        snapshot = json.loads((run / "execution.json").read_text(encoding="utf-8"))
        site.reset()
        second = ex.run_execute(run, base_url=site.url, test_data=td, auth="shop")  # same folder, saved login reused
        yield SimpleNamespace(site=site, run=run, base=base, td=td, first=first, second=second, v1=v1, flaky1=flaky1,
                              execution=snapshot, mod=mod)
    finally:
        site.shutdown()
        mp.undo()


def test_e2e_every_case_gets_the_expected_verdict(e2e):
    got = {c["id"]: c["verdict"] for c in e2e.first["cases"]}
    assert got == EXPECTED, {k: (got.get(k), v, next(c["reason"] for c in e2e.first["cases"] if c["id"] == k)) for k, v in EXPECTED.items() if got.get(k) != v}
    assert e2e.flaky1 == ["C17"]
    assert e2e.first["counts"] == {"pass": 7, "fail_app_bug": 2, "fail_test_defect": 2, "fail_needs_review": 0, "blocked": 5, "skipped": 2}
    assert sorted(e2e.first["failing"]) == ["C5", "C6", "C7", "C8"]


def test_e2e_reasons_and_evidence(e2e):
    rows = {c["id"]: c for c in e2e.execution["cases"]}
    assert "needs test data data.missing_term" == rows["C9"]["reason"]
    assert rows["C10"]["reason"].startswith("writes data") and rows["C12"]["reason"].startswith("needs clarification: Is there a maximum")
    assert rows["C11"]["blocked_kind"] == "destructive" and "Delete account" in rows["C11"]["reason"]
    assert rows["C13"]["reason"] == "not automatable" and "rejected" in rows["C14"]["reason"]
    assert rows["C18"]["reason"].startswith("spec could not be generated") and "swipe" in rows["C18"]["reason"]
    assert "matched 0 elements" in rows["C7"]["reason"] and rows["C7"]["failed_step"]["found"] == 0
    assert rows["C8"]["failed_step"]["found"] == 2 and "strict mode" in rows["C8"]["reason"]
    a = rows["C5"]["failed_asserts"][0]
    assert (a["id"], a["expected"], a["actual"]) == ("A1", "3 results", "4 results") and rows["C5"]["confidence"] == "high"
    assert any(h.startswith("precondition not verified: Admin setting") for h in rows["C5"]["hints"])
    assert "HTTP 500" in rows["C6"]["reason"]
    assert rows["C17"]["flaky"] is True and rows["C17"]["attempts"] == 2
    assert rows["C1"]["evidence"]["steps"] == "artifacts/C1/steps.json" and (e2e.run / rows["C1"]["evidence"]["steps"]).is_file()
    assert (e2e.run / rows["C5"]["evidence"]["screenshot"]).is_file()
    ex_ = e2e.execution
    assert ex_["login"] == {"profile": "shop", "status": "ok", "reason": None}
    assert ex_["runner"]["playwright"] == "1.65.2" and ex_["runner"]["node"] and ex_["base_url"] == e2e.site.url
    assert ex_["missing_data"] == {"data.missing_term": ["C9"]}
    assert ex_["settings"]["test_data"]["secret_names"] == ["shop_password"]
    assert [c["id"] for c in ex_["cases"]] == list(EXPECTED)  # file order


def test_e2e_second_run_gives_identical_verdicts_and_reuses_the_login(e2e):
    assert {c["id"]: (c["verdict"], c["flaky"]) for c in e2e.second["cases"]} == {c["id"]: (c["verdict"], c["flaky"]) for c in e2e.first["cases"]}
    assert e2e.second["login"]["status"] == "reused"
    state = e2e.run / "artifacts" / "_auth" / "storage_state.json"
    assert state.is_file() and (state.stat().st_mode & 0o777) == 0o600


def test_e2e_no_secret_in_any_file_and_only_the_two_outputs(e2e):
    assert _leaks(e2e.run, FAKE_SECRET) == []
    names = {p.name for p in e2e.run.rglob("*") if p.is_file() and "node_modules" not in p.parts}
    assert {"execution.json", "report.md", "results.json", "playwright.config.ts", "C1.spec.ts"} <= names
    assert "cases.csv" not in names and "judge.json" not in names
    md = (e2e.run / "report.md").read_text(encoding="utf-8")
    assert "needs test data" in md and "data.missing_term" in md and "3 results" in md and "4 results" in md
    # the secret is only ever read from the environment by the spec that types it
    assert "TESTGEN_SECRET_SHOP_PASSWORD" in (e2e.run / "specs" / "C16.spec.ts").read_text(encoding="utf-8")


def test_e2e_testgen_report_command_renders_the_same_report(e2e):
    from typer.testing import CliRunner

    from src.cli import app

    before = (e2e.run / "report.md").read_text(encoding="utf-8")
    r = CliRunner().invoke(app, ["testgen-report", "--run", str(e2e.run)])
    assert r.exit_code == 0, r.output
    assert (e2e.run / "report.md").read_text(encoding="utf-8") == before


def test_e2e_a_non_local_host_is_refused_before_any_browser_starts(e2e):
    from src.execution.browser_session import ExecutionSafetyError

    called = []
    with pytest.raises(ExecutionSafetyError):
        ex.run_execute(e2e.run, base_url="https://shop.example.com", runner=lambda *a, **k: called.append(1))
    assert called == []
    # listed explicitly it passes validation (the fake runner stands in for the browser)
    copy = e2e.base / "copy_listed"
    copy.mkdir()
    shutil.copy(FIXTURE / "cases.json", copy / "cases.json")
    res = ex.run_execute(copy, base_url="https://shop.example.com", allow_hosts=["shop.example.com"], specs_only=True)
    assert res["mode"] == "specs_only" and res["base_url"] == "https://shop.example.com"


def test_e2e_only_filters_and_specs_only_runs_nothing(e2e):
    run = e2e.base / "only"
    run.mkdir()
    shutil.copy(FIXTURE / "cases.json", run / "cases.json")
    specs = ex.run_execute(run, base_url=e2e.site.url, specs_only=True, only=["C2", "C4"])
    assert sorted(specs["specs"]) == ["C2", "C4"] and not (run / "execution.json").exists() and not (run / "report.md").exists()
    assert (run / "playwright.config.ts").is_file() and not (run / "report").exists()
    res = ex.run_execute(run, base_url=e2e.site.url, only=["C2", "C13"])
    got = {c["id"]: c["verdict"] for c in res["cases"]}
    assert got["C2"] == "pass" and got["C13"] == "skipped" and got["C1"] == "skipped"
    assert next(c for c in res["cases"] if c["id"] == "C1")["reason"] == "not selected (--only)"
    assert sorted(p.name for p in (run / "specs").glob("*.spec.ts")) == ["C2.spec.ts"]
    with pytest.raises(ex.ExecuteError):
        ex.run_execute(run, base_url=e2e.site.url, only=["C99"])
    with pytest.raises(ex.ExecuteError):
        ex.run_execute(run, base_url=e2e.site.url, auth="nope", test_data=e2e.td)


def test_e2e_wrong_password_blocks_every_case_with_a_redacted_reason(e2e, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_ENV", "wr0ng-Pa55!")
    run = tmp_path / "run"
    run.mkdir()
    shutil.copy(FIXTURE / "cases.json", run / "cases.json")
    res = ex.run_execute(run, base_url=e2e.site.url, test_data=e2e.td, auth="shop", only=["C1", "C2", "C13"])
    rows = {c["id"]: c for c in res["cases"]}
    assert res["login"]["status"] == "failed" and rows["C1"]["verdict"] == rows["C2"]["verdict"] == "blocked"
    assert rows["C1"]["reason"].startswith("login failed (") and rows["C13"]["verdict"] == "skipped"
    assert _leaks(run, "wr0ng-Pa55!") == []
