"""Stage 5-6 (executor shared code + report): case selection, `--only` carry-over, requirement attribution, report rendering,
the pipeline chain and the commands. The executor itself (the AI agent on Playwright MCP) is tested in `test_testgen_mcp_exec.py`."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from src.qa_gen.agentic import execute_stage as ex
from src.qa_gen.agentic import report as rp
from src.qa_gen.agentic.models import Assertion, CaseSet, Step, TestCase


def mk_case(cid="C1", *, status="approved", steps=None, assertions=None, **kw) -> TestCase:
    steps = steps if steps is not None else [Step(action="goto", url="/"), Step(action="click", target="T1", locator="page.locator('#go')")]
    assertions = assertions if assertions is not None else [Assertion(id="A1", kind="visible", target="T2", locator="page.locator('#out')",
                                                                      says="the result is shown")]
    return TestCase(id=cid, title=f"title of {cid}", steps=steps, assertions=assertions, review={"status": status}, **kw)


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
                                      "evidence": {}, "blocked_kind": None, **kw}
    rows = [row("C1", "pass", "ok"),
            row("C2", "fail_app_bug", "assertion A1 did not hold", failed_asserts=[{"id": "A1", "kind": "text_equals", "expected": "3 results",
                                                                                     "actual": "2 results", "found": 1, "says": "count label"}],
                hints=["precondition not verified: admin setting"], evidence={"screenshot": "artifacts/C2/screenshot.png"}),
            row("C3", "fail_test_defect", "step 1 matched 0 elements", failed_step={"i": 1, "action": "click", "target": "#x", "found": 0, "error": "nf"}),
            row("C4", "blocked", "needs test data data.term", blocked_kind="data"),
            row("C5", "skipped", "not automatable"), row("C6", "pass", "flaky pass", flaky=True)]
    counts = {v: sum(1 for r in rows if r["verdict"] == v) for v in ex.VERDICTS}
    return {"run_id": "r1", "project": "p", "base_url": "http://x", "runner": {"engine": "mcp", "server": "@playwright/mcp@0.0.87", "model": "m", "tool_calls": 12, "duration_s": 3.2},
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
# the pipeline chain and the commands
# ----------------------------------------------------------------------------------------------------------------------
def _write_cases(folder: Path, cases) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    cs = CaseSet(run_id="unit-run", project="unit", kb={}, stage={}, base_url="https://shop.example.com/some/page", cases=cases)
    (folder / "cases.json").write_text(cs.model_dump_json(indent=1), encoding="utf-8")
    return folder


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


def test_testgen_command_always_stops_after_design_and_hints_at_review_and_execute(monkeypatch):
    import src.cli_qa as cli
    from src.cli import app
    from src.qa_gen.agentic import pipeline as pl

    got = {}
    monkeypatch.setattr(pl, "run_task_pipeline", lambda project, url, task, expected, **kw: got.update(kw) or {"run_dir": "/tmp/run"})
    monkeypatch.setattr(cli, "tool_list_projects", lambda: {"projects": [{"project_id": "car"}]})
    base = ["testgen", "--url", "https://shop.example", "--project", "car", "--task", "x", "--expected", ""]
    r = CliRunner().invoke(app, [*base, "--allow-host", "a.example", "--allow-host", "b.example"])
    assert r.exit_code == 0, r.output
    assert "execute" not in got and "auth" not in got  # there is no --execute/--auth any more: design only
    assert got["allow_hosts"] == ("a.example", "b.example")
    assert "cases.md" in r.output and "cases.json" in r.output
    assert "testgen-review" in r.output and "testgen-execute" in r.output  # next-step hints

    monkeypatch.setattr(pl, "run_task_pipeline", lambda *a, **k: {"run_dir": "/tmp/run", "stopped_after": "design",
                                                                   "stop_reason": "stage design produced no approved test case"})
    r = CliRunner().invoke(app, base)
    assert r.exit_code == 1 and "Stopped after" in r.output


def test_testgen_execute_command_passes_its_options_and_failing_cases_are_not_a_command_failure(tmp_path, monkeypatch):
    import src.qa_gen.agentic.execute_stage as es_
    from src.cli import app

    run = _write_cases(tmp_path / "r", [mk_case("C1")])
    got = {}

    def fake(d, **kw):
        got.update(kw, d=d)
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
    assert "engine" not in got and "specs_only" not in got  # there is one executor: the AI agent on Playwright MCP
    assert CliRunner().invoke(app, ["testgen-execute", "--run", str(run), "--engine", "spec"]).exit_code == 2  # the option is gone
    assert CliRunner().invoke(app, ["testgen-specs", "--run", str(run)]).exit_code == 2  # so is the command
    assert CliRunner().invoke(app, ["testgen-execute", "--run", str(tmp_path / "nothing")]).exit_code == 2
    assert CliRunner().invoke(app, ["testgen-report", "--run", str(run)]).exit_code == 2  # no execution.json yet


def test_testgen_execute_usage_errors_exit_2_with_a_message(tmp_path):
    from src.cli import app

    run = _write_cases(tmp_path / "r", [mk_case("C1")])
    r = CliRunner().invoke(app, ["testgen-execute", "--run", str(run), "--url", "https://shop.example.com"])
    assert r.exit_code == 2 and "allowlist" in r.output
    r = CliRunner().invoke(app, ["testgen-execute", "--run", str(run), "--url", "http://localhost", "--only", "C9"])
    assert r.exit_code == 2 and "unknown case id" in r.output


def test_a_case_with_a_question_is_blocked_on_it_even_when_the_gates_marked_it_not_automatable():
    c = mk_case("C2", status="needs_clarification", needs_clarification="Is View All expected here?", automatable=False)
    d = ex.decide_cases([c], only=None, allow_writes=False, missing={})["C2"]
    assert (d["verdict"], d["blocked_kind"]) == ("blocked", "clarification") and "Is View All expected here?" in d["reason"]


def test_report_says_open_question_not_on_live_site_and_partly_verified_with_code_gaps():
    from src.qa_gen.agentic.models import CaseSet
    from src.qa_gen.agentic.report import render_report

    c1, c2 = mk_case("C1"), mk_case("C2", status="needs_clarification", needs_clarification="Is View All expected here?")
    c1.requirement_ids, c2.requirement_ids = ["R1"], ["R2"]
    cs = CaseSet(run_id="r", project="p", kb={}, stage={}, cases=[c1, c2],
                 requirements=[{"id": "R1", "text": "Clicking A filters and marks it active"},
                               {"id": "R2", "text": "View All returns to the full list"}],
                 validation={"requirement_gaps": [{"requirement_id": "R1", "code": "page_should_unchecked", "value": "active"}]})
    rows = [{"id": "C1", "title": "title of C1", "verdict": "pass", "reason": "ok", "requirement_ids": ["R1"],
             "hints": ["slow page load: https://shop/brand/ was shown, but its load event had not fired 5000 ms after the HTML"]},
            {"id": "C2", "title": "title of C2", "verdict": "blocked", "blocked_kind": "clarification",
             "reason": "needs clarification: Is View All expected here?", "requirement_ids": ["R2"]}]
    md = render_report(cs, {"cases": rows, "inputs": {"requirements_absent_live": ["R2"]}})
    assert "| partly verified |" in md and "not checked by any case: 'active'" in md
    assert "| open question |" in md and "not on the live site (the live probe found none of its elements); a person must answer" in md
    assert "Requirements verified: 0 of 2; partly: R1; open questions: R2" in md
    assert "Answer the open question(s) of C2 (R2)" in md and md.count("Answer the open question") == 1
    assert "Site speed (a finding, not a test failure)" in md
    assert "could not be reached" not in md


# ----------------------------------------------------------------------------------------------------------------------
# per-requirement attribution, the ui side findings, the settings
# ----------------------------------------------------------------------------------------------------------------------
def test_a_failure_counts_only_against_the_requirement_its_failed_check_belongs_to():
    from src.qa_gen.agentic.failure_cause import RunContext

    case = mk_case(steps=[Step(action="goto", url="/brand/"), Step(action="fill", target="T1", locator="page.locator('#q')", data="ford")],
                   assertions=[Assertion(id="A1", kind="url_contains", expected="keyword=ford"),
                               Assertion(id="A2", kind="value", target="T1", locator="page.locator('#q')", expected="ford")])
    case.requirement_ids = ["R1", "R2"]
    ctx = RunContext.from_ui_map({"targets": [{"id": "T1", "locator": "page.locator('#q')", "requirement_ids": ["R2"]}]})
    row = {"verdict": "fail_app_bug", "failed_asserts": [{"id": "A2"}]}
    assert ex.failed_requirements(case, row, ctx, []) == ["R2"]
    # a failed check that names no requirement of the case: no narrowing
    assert ex.failed_requirements(case, {"failed_asserts": [{"id": "A1"}]}, ctx, []) is None
    # a failed step (numbered from 1, as the MCP executor numbers them) narrows to its target's requirement
    assert ex.failed_requirements(case, {"failed_step": {"i": 2, "action": "fill"}}, ctx, []) == ["R2"]
    assert ex.failed_requirements(case, {"failed_step": {"i": 1, "action": "goto"}}, ctx, []) is None

    from src.qa_gen.agentic.report import render_report

    cs = CaseSet(run_id="r", project="p", kb={}, stage={}, cases=[case],
                 requirements=[{"id": "R1", "text": "URL holds the keyword"}, {"id": "R2", "text": "the term stays in the field"}])
    rows = [{"id": "C1", "title": case.title, "verdict": "fail_app_bug", "confidence": "high", "reason": "differs",
             "requirement_ids": ["R1", "R2"], "requirements_failed": ["R2"], "failed_asserts": [{"id": "A2"}]}]
    md = render_report(cs, {"cases": rows})
    assert "| R1: URL holds the keyword | verified |" in md and "| R2: the term stays in the field | FAILING |" in md


def test_an_accessibility_case_never_makes_a_functional_requirement_failing():
    from src.qa_gen.agentic.report import render_report

    c1, c2 = mk_case("C1", type="negative"), mk_case("C2", type="ui")
    c1.requirement_ids = c2.requirement_ids = ["R1"]
    cs = CaseSet(run_id="r", project="p", kb={}, stage={}, cases=[c1, c2],
                 requirements=[{"id": "R1", "text": "Empty Name shows the required message"}])
    rows = [{"id": "C1", "title": "title of C1", "verdict": "pass", "reason": "ok", "requirement_ids": ["R1"]},
            {"id": "C2", "title": "title of C2", "verdict": "fail_app_bug", "confidence": "high", "reason": "name differs",
             "requirement_ids": ["R1"]}]
    md = render_report(cs, {"cases": rows})
    assert "| verified |" in md and "ui finding, not the behaviour: C2 FAIL (app bug) (ui)" in md


def test_write_paths_hold_the_settings_and_every_login_url():
    from src.qa_gen.agentic.exec_data import AuthProfile, ExecSettings

    prof = AuthProfile(name="shop", login_url="https://shop/customer/account/login/", user="{{secret.u}}", password="{{secret.p}}")
    got = ex.write_paths(ExecSettings(write_paths=["/search"]), SimpleNamespace(auth_profiles={"shop": prof}))
    assert got == ["/customer/account/login", "/search"]


def test_cases_the_executor_did_not_finish_are_an_executor_problem_not_a_test_defect():
    from src.qa_gen.agentic.report import next_steps, render_report

    c1, c2 = mk_case("C1"), mk_case("C2")
    cs = CaseSet(run_id="r", project="p", kb={}, stage={}, cases=[c1, c2], requirements=[{"id": "R1", "text": "x"}])
    rows = [{"id": "C1", "title": c1.title, "verdict": "pass", "reason": "ok", "requirement_ids": ["R1"]},
            {"id": "C2", "title": c2.title, "verdict": "blocked", "blocked_kind": "executor", "stop_reason": "time limit of 420 s reached",
             "reason": "the executor stopped before it finished", "requirement_ids": ["R1"]}]
    md = render_report(cs, {"cases": rows})
    assert "executor problem" in md and "Cases the executor did not finish" in md and "C2" in md.split("## Summary")[0]
    assert "Failures caused by the tests themselves (not site bugs): none" in md
    assert any("did not finish C2" in x for x in next_steps({"cases": rows}))


def test_requests_the_host_allow_list_blocked_are_one_line_not_a_wall_of_observations():
    from src.qa_gen.agentic.report import render_report

    c1 = mk_case("C1")
    cs = CaseSet(run_id="r", project="p", kb={}, stage={}, cases=[c1], requirements=[{"id": "R1", "text": "x"}])
    obs = [{"kind": "network", "by": "harness", "text": f"blocked request GET https://fonts.example/{i} (host_not_allowed)"} for i in range(5)]
    obs.append({"kind": "console", "by": "executor", "text": "a real console error"})
    md = render_report(cs, {"cases": [{"id": "C1", "title": c1.title, "verdict": "pass", "reason": "ok", "requirement_ids": ["R1"],
                                       "observations": obs}]})
    assert md.count("host_not_allowed") == 0 and "5 request(s) to other sites (fonts.example)" in md and "a real console error" in md


def test_only_approved_cases_are_ever_runnable_whatever_else_is_asked():
    cases = [mk_case("C1"), mk_case("C2", status="pending_review"), mk_case("C3", status="rejected_by_checks"),
             mk_case("C4", status="rejected_by_user"), mk_case("C5", status="pending_review"),
             mk_case("C6", status="needs_clarification", needs_clarification="which?")]
    for only in (None, ["C1", "C2", "C3", "C4", "C5", "C6"]):  # naming a case with --only does not approve it
        d = ex.decide_cases(cases, only=only, allow_writes=True, missing={})
        assert [c for c, v in d.items() if v.get("state") == "runnable"] == ["C1"]
        assert all(d[c]["verdict"] in ("skipped", "blocked") for c in ("C2", "C3", "C4", "C5", "C6"))
    assert "not approved" in ex.decide_cases(cases, only=None, allow_writes=True, missing={})["C2"]["reason"]


def test_find_npx_searches_the_install_folder_when_path_is_stale(monkeypatch, tmp_path):
    import os

    from src.qa_gen.agentic.execute_stage import find_npx

    node = tmp_path / "nodejs"
    node.mkdir()
    (node / "npx.cmd").write_text("", encoding="utf8")
    monkeypatch.setattr("shutil.which", lambda name: None)
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.setenv("PATH", "C:\\nowhere")
    found = find_npx()
    assert found == str(node / "npx.cmd") and os.environ["PATH"].startswith(str(node))
