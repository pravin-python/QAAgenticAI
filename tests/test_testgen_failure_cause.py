"""Who is at fault for a failed check (`failure_cause`) and the verdict `execute_stage.classify` gives with it. Each case
is the shape of a real false verdict seen on a live run (the reading of a typed value as a message, a check after leaving
the page, an expected missing accessible name, a truncated query in the URL, a click on a locator two targets share)."""

from __future__ import annotations

import base64
import json
from pathlib import Path

from src.qa_gen.agentic import execute_stage as ex
from src.qa_gen.agentic import failure_cause as fc
from src.qa_gen.agentic import report as rp
from src.qa_gen.agentic.models import Assertion, CaseSet, Step, TestCase

CREATE = "/customer/account/create/"
UI_MAP = {"targets": [
    {"id": "T1", "kind": "field", "name": "Email field", "page": CREATE, "locator": "page.locator('#email')", "live": {"count": 1, "visible": True}},
    {"id": "T2", "kind": "message", "name": "Email message", "page": CREATE, "locator": "page.locator('#email-error')", "runtime": True,
     "for_target": "T1"},
    {"id": "T3", "kind": "button", "name": "Create button", "page": CREATE, "locator": "page.locator('#create')", "live": {"count": 1}},
    {"id": "T4", "kind": "link", "name": "Back link", "page": CREATE, "locator": "page.locator('a.back')", "live": {"count": 1}},
    {"id": "T5", "kind": "element", "name": "Banner", "page": CREATE, "locator": "page.locator('.banner')", "live": {"count": 1}},
    {"id": "T6", "kind": "element", "name": "Never probed", "page": CREATE, "locator": "page.locator('.ghost')"},
]}
CTX = fc.RunContext.from_ui_map(UI_MAP)
ASSERT_ERR = "Error: [testgen:assert id={id} kind={k} found={n}] boom\n  at x"
STEP_ERR = "Error: [testgen:step i={i} action={a} found={n}] boom"


def att(name, data):
    return {"name": name, "contentType": "application/json", "body": base64.b64encode(json.dumps(data).encode()).decode()}


def run(case, errors, asserts=None, steps=None, page=None):
    atts = [att("asserts.json", asserts or []), att("steps.json", steps or []), att("page.json", page or {})]
    rep = ex.parse_playwright_report({"suites": [{"file": "x.spec.ts", "specs": [{"title": f"{case.id}: t", "file": "x", "tests": [
        {"status": "unexpected", "annotations": [{"type": "case", "description": case.id}],
         "results": [{"status": "failed", "retry": 0, "errors": [{"message": e} for e in errors], "attachments": atts}]}]}]}]})
    pw = rep["cases"][case.id]
    return ex.classify(case, pw, ex.extract_evidence(pw["attempts"][-1], Path(".")), CTX)


def case(steps, assertions, cid="C1"):
    return TestCase(id=cid, title="t", steps=steps, assertions=assertions, review={"status": "approved"})


GOTO = Step(action="goto", url=CREATE)
GOTO_EV = {"i": 1, "action": "goto", "target": "https://shop.test/customer/account/create/", "ok": True}


def test_value_check_that_reads_back_the_typed_input_is_a_test_defect():
    c = case([GOTO, Step(action="fill", target="T1", locator="page.locator('#email')", data="invalid-email"),
              Step(action="click", target="T3", locator="page.locator('#create')")],
             [Assertion(id="A1", kind="value", target="T1", locator="page.locator('#email')", expected="Please enter a valid email.",
                        source="kb", ref="v.js:1-1@abc")])
    v = run(c, [ASSERT_ERR.format(id="A1", k="value", n=1)],
            [{"id": "A1", "kind": "value", "ok": False, "found": 1, "actual": "invalid-email"}])
    assert v["verdict"] == "fail_test_defect" and v["confidence"] == "high"
    assert v["failed_asserts"][0]["cause"]["code"] == "reads_typed_input"


def test_check_of_an_element_of_a_page_the_test_left_is_a_test_defect():
    c = case([GOTO, Step(action="click", target="T4", locator="page.locator('a.back')"),
              Step(action="wait_for", url="/customer/account/login")],
             [Assertion(id="A1", kind="visible", target="T4", locator="page.locator('a.back')", says="Back link is present")])
    v = run(c, [ASSERT_ERR.format(id="A1", k="visible", n=0)],
            [{"id": "A1", "kind": "visible", "ok": False, "found": 0, "url": "https://shop.test/customer/account/login/"}],
            steps=[GOTO_EV, {"i": 2, "action": "click", "target": "locator('a.back')", "ok": True}])
    assert v["verdict"] == "fail_test_defect" and v["failed_asserts"][0]["cause"]["code"] == "checked_after_leaving_page"


def test_message_shown_nowhere_on_the_page_is_an_app_bug_but_a_shared_message_elsewhere_needs_review():
    c = case([GOTO, Step(action="fill", target="T1", locator="page.locator('#email')", data="x"),
              Step(action="click", target="T3", locator="page.locator('#create')")],
             [Assertion(id="A1", kind="text_contains", target="T2", locator="page.locator('#email-error')", expected="Please enter",
                        source="kb", ref="v.js:1-1@abc")])
    row = {"id": "A1", "kind": "text_contains", "ok": False, "found": 0, "elsewhere": 0, "url": "https://shop.test" + CREATE}
    v = run(c, [ASSERT_ERR.format(id="A1", k="text_contains", n=0)], [row], steps=[GOTO_EV])
    assert v["verdict"] == "fail_app_bug" and v["confidence"] == "medium"
    assert v["failed_asserts"][0]["cause"]["code"] == "message_not_shown"
    # validators write the same text next to every failing field: the text elsewhere may be another field's message
    v = run(c, [ASSERT_ERR.format(id="A1", k="text_contains", n=0)], [{**row, "elsewhere": 3}], steps=[GOTO_EV])
    assert v["verdict"] == "fail_needs_review" and v["failed_asserts"][0]["cause"]["code"] == "shared_message_elsewhere"


def test_expected_text_shown_elsewhere_while_the_locator_matches_nothing_is_a_wrong_locator():
    c = case([GOTO], [Assertion(id="A1", kind="text_contains", target="T5", locator="page.locator('.banner')", expected="Sale",
                                source="task", ref="shows Sale")])
    v = run(c, [ASSERT_ERR.format(id="A1", k="text_contains", n=0)],
            [{"id": "A1", "kind": "text_contains", "ok": False, "found": 0, "elsewhere": 1}], steps=[GOTO_EV])
    assert v["verdict"] == "fail_test_defect" and v["failed_asserts"][0]["cause"]["code"] == "text_elsewhere"


def test_absent_element_the_probe_saw_on_load_is_an_app_bug_one_nobody_saw_needs_review():
    c = case([GOTO, Step(action="click", target="T3", locator="page.locator('#create')")],
             [Assertion(id="A1", kind="visible", target="T5", locator="page.locator('.banner')"),
              Assertion(id="A2", kind="visible", target="T6", locator="page.locator('.ghost')")])
    gone = run(c, [ASSERT_ERR.format(id="A1", k="visible", n=0)], [{"id": "A1", "kind": "visible", "ok": False, "found": 0}],
               steps=[GOTO_EV], page={"final_url": "https://shop.test" + CREATE})
    assert gone["verdict"] == "fail_app_bug" and gone["failed_asserts"][0]["cause"]["code"] == "element_gone"
    never = run(c, [ASSERT_ERR.format(id="A2", k="visible", n=0)], [{"id": "A2", "kind": "visible", "ok": False, "found": 0}],
                steps=[GOTO_EV], page={"final_url": "https://shop.test" + CREATE})
    assert never["verdict"] == "fail_needs_review" and never["failed_asserts"][0]["cause"]["code"] == "locator_never_seen"


def test_expecting_no_accessible_name_and_finding_one_is_never_an_app_bug():
    c = case([GOTO], [Assertion(id="A1", kind="accessible_name", target="T3", locator="page.locator('#create')", negate=True,
                                says="the button has no accessible name", source="kb", ref="h.phtml:9-9@abc")])
    v = run(c, [ASSERT_ERR.format(id="A1", k="accessible_name", n=1)],
            [{"id": "A1", "kind": "accessible_name", "ok": False, "found": 1, "actual": '- button "Search"'}])
    assert v["verdict"] == "fail_test_defect" and v["failed_asserts"][0]["cause"]["code"] == "expected_missing_name_exists"


def test_unfilled_placeholder_in_the_expected_text_is_a_test_defect():
    c = case([GOTO], [Assertion(id="A1", kind="text_contains", target="T5", locator="page.locator('.banner')",
                                expected="at least %1 symbols", source="kb", ref="v.js:1-1@abc")])
    v = run(c, [ASSERT_ERR.format(id="A1", k="text_contains", n=1)],
            [{"id": "A1", "kind": "text_contains", "ok": False, "found": 1, "actual": "at least 6 symbols"}])
    assert v["verdict"] == "fail_test_defect" and v["failed_asserts"][0]["cause"]["code"] == "unfilled_placeholder"


def test_url_wait_with_a_truncated_typed_value_is_a_test_defect_not_a_locator_problem():
    long = "a" * 150
    c = case([GOTO, Step(action="fill", target="T1", locator="page.locator('#email')", data=long),
              Step(action="press", target="T1", locator="page.locator('#email')", data="Enter"),
              Step(action="wait_for", url=f"/catalogsearch/result/?q={long}")], [])
    v = run(c, [STEP_ERR.format(i=4, a="wait_for", n=0)], steps=[GOTO_EV],
            page={"final_url": "https://shop.test/catalogsearch/result/?q=" + "a" * 128})
    assert v["verdict"] == "fail_test_defect" and v["failed_step"]["cause"]["code"] == "value_truncated"
    assert "matched 0 elements" not in v["reason"]


def test_url_never_reached_after_a_click_on_a_probed_link_is_an_app_bug_on_a_shared_locator_a_test_defect():
    c = case([GOTO, Step(action="click", target="T4", locator="page.locator('a.back')"),
              Step(action="wait_for", url="/customer/account/login")], [])
    v = run(c, [STEP_ERR.format(i=3, a="wait_for", n=0)], steps=[GOTO_EV], page={"final_url": "https://shop.test" + CREATE})
    assert v["verdict"] == "fail_app_bug" and v["failed_step"]["cause"]["code"] == "navigation_not_reached"
    shared = fc.RunContext.from_ui_map({"targets": UI_MAP["targets"] + [
        {"id": "T9", "kind": "button", "name": "Submit", "page": CREATE, "locator": "page.locator('a.back')"}]})
    c2 = case([GOTO, Step(action="click", target="T4", locator="page.locator('a.back')")],
              [Assertion(id="A1", kind="url_contains", expected="/customer/account/login", source="task", ref="goes to login")])
    row = {"id": "A1", "kind": "url_contains", "ok": False, "found": 1, "actual": "https://shop.test" + CREATE}
    cause = fc.assert_cause(row, c2.assertions[0], c2, shared, steps_ev=[GOTO_EV])
    assert (cause["by"], cause["code"]) == ("test", "acted_on_shared_locator")


def test_target_ids_are_trusted_only_while_the_locator_still_matches():
    # explore renumbers T1..Tn: a case designed against an older map must not borrow another element's live evidence
    assert CTX.target_of("T5", "page.locator('.banner')")["id"] == "T5"
    assert CTX.target_of("T5", "page.locator('.renamed')") is None
    assert CTX.target_of("T1", "page.locator('.banner')")["id"] == "T5"  # the locator decides
    assert CTX.target_of("T1")["id"] == "T1"


def test_hints_leave_out_requests_the_run_blocked_itself():
    c = case([GOTO], [Assertion(id="A1", kind="visible", target="T5", locator="page.locator('.banner')")])
    v = ex._hints(c, {"network": [{"url": "https://fonts.example/x", "failure": "blocked: host not in the allowed hosts"},
                                  {"url": "https://shop.test/api", "status": 500}],
                      "console": [{"type": "error", "text": "net::ERR_BLOCKED_BY_CLIENT"}]}, "fail_app_bug")
    assert any("api -> 500" in h for h in v) and not any("fonts.example" in h for h in v)
    assert not any("console error" in h for h in v) and any("not loaded on purpose" in h for h in v)


# ----------------------------------------------------------------------------------------------------------------------
# the report: bottom line, coverage, stale rows, causes
# ----------------------------------------------------------------------------------------------------------------------
def _set(cases):
    return CaseSet(run_id="r", project="p", kb={}, stage={}, cases=cases,
                   requirements=[{"id": "R1", "text": "invalid email shows a message"}, {"id": "R2", "text": "back goes to login"},
                                 {"id": "R3", "text": "untested thing"}])


def _row(cid, verdict, **kw):
    return {"id": cid, "title": "t", "verdict": verdict, "reason": kw.pop("reason", verdict), "confidence": kw.pop("confidence", "high"),
            "flaky": False, "requirement_ids": kw.pop("reqs", ["R1"]), "failed_step": None, "failed_asserts": [], "hints": [],
            "evidence": {}, "blocked_kind": None, **kw}


def test_report_bottom_line_separates_site_bugs_from_test_problems_and_shows_causes_and_coverage():
    from src.qa_gen.agentic.design_stage import content_hash

    c1 = case([GOTO], [Assertion(id="A1", kind="value", target="T1", expected="msg", source="kb", ref="v.js:1-1@abc")], "C1")
    c2 = case([GOTO], [Assertion(id="A1", kind="url_contains", expected="/login", source="task", ref="goes to login")], "C2")
    c2.requirement_ids = ["R2"]
    c1.requirement_ids = ["R1"]
    cs = _set([c1, c2])
    rows = [_row("C1", "fail_test_defect", failed_asserts=[{"id": "A1", "kind": "value", "expected": "msg", "actual": "typed", "found": 1,
                                                            "cause": {"by": "test", "code": "reads_typed_input", "why": "reads what it typed"}}]),
            _row("C2", "pass", reqs=["R2"], asserts=[{"id": "A1", "ok": True}])]
    for r, c in zip(rows, (c1, c2)):
        r["case_hash"] = content_hash(cs, c.id)
    md = rp.render_report(cs, {"run_id": "r", "cases": rows, "inputs": {"ui_map_probed": True}})
    assert "- Site bugs found: none" in md and "not site bugs): C1" in md
    assert "Cause: the test (reads_typed_input): reads what it typed" in md
    assert "[held] A1 (url_contains): expected `/login`; from task: \"goes to login\"" in md
    assert "| R2: back goes to login | verified |" in md and "| R3: untested thing | not tested |" in md
    assert "| R1: invalid email shows a message | not verified |" in md
    assert "Stale" not in md and "Nothing to do" not in md
    assert "correct them in `cases.json`" in md


def test_report_marks_rows_of_a_redesigned_case_stale_and_shows_the_steps_that_ran():
    c1 = case([GOTO], [Assertion(id="A1", kind="visible", target="T5")], "C1")
    cs = _set([c1])
    row = _row("C1", "fail_app_bug", case_hash="0000", steps=[{"i": 1, "action": "click", "target": "locator('a.old')", "ok": True}])
    md = rp.render_report(cs, {"run_id": "r", "cases": [row]})
    assert "**Stale:** 1 case(s) changed" in md and "| C1 | FAIL (app bug) (high) (stale) |" in md
    assert "Steps that ran:" in md and "locator('a.old')" in md and "- Site bugs found: none" in md
    assert "Run `testgen-execute` again: C1" in md


def test_next_steps_never_says_all_passed_when_cases_did_not_run():
    ex_ = {"cases": [_row("C1", "pass"), _row("C2", "blocked", blocked_kind="data", failed_asserts=[{"id": "A1"}])]}
    steps = rp.next_steps(ex_)
    assert not any(s.startswith("Nothing to do") for s in steps) and any("made-up values" in s for s in steps)
    assert rp.next_steps({"cases": [_row("C1", "pass")]})[0] == "Nothing to do: every case passed."


def test_report_calls_review_duplicates_harmless_and_a_lone_timeout_a_slow_site():
    dup = case([GOTO], [Assertion(id="A1", kind="visible", target="T5")], "C2")
    dup.review = {"status": "rejected_by_checks", "gate_problems": [{"code": "duplicate_case", "detail": "same steps and checks as C1"}]}
    cs = _set([case([GOTO], [Assertion(id="A1", kind="visible", target="T5")], "C1"), dup,
               case([GOTO], [Assertion(id="A1", kind="visible", target="T5")], "C3")])
    rows = [_row("C1", "pass"), _row("C2", "skipped", reason="review status is rejected_by_checks, not approved"),
            _row("C3", "blocked", blocked_kind="environment", reason="environment: timeout")]
    md = rp.render_report(cs, {"run_id": "r", "cases": rows})
    assert "duplicate of C1 (rejected by the review; nothing is lost" in md
    assert "not approved by the design review" not in md
    assert "did not answer in time for C3 while other cases loaded it" in md and "`--only C3`" in md
    assert "| R1: invalid email shows a message | partly verified |" in md  # C3 never ran
