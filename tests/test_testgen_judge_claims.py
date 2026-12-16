"""Design + judge stage robustness: the judge's claims are checked against what code proved (judge_claims), live
validation rules reach the facts, and a message read as a field's value is moved to the message element.

Every case here is one seen in live runs (registration form of a Magento store, run after run): the judge rejected the
empty-form case with claims the code evidence contradicts, the designer's rewrite broke it, and it was never executed.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Dict, List

from src.qa_gen.agentic.context_checks import RepoAtCommit
from src.qa_gen.agentic.judge_claims import check_claim, evidence_lines, verify_claims
from src.qa_gen.agentic.live_probe import live_rules
from src.qa_gen.agentic.models import Assertion, CaseSet, Step, TestCase, UiMap

C = "abc1234567"
RULES = "lib/web/mage/validation.js"
CITE = f"{RULES}:3-3@{C}"
MSG = "This is a required field."


def _repo(tmp_path: Path) -> RepoAtCommit:
    p = tmp_path / RULES
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("rules = {\n  'validate-email': [ ],\n  required: $.mage.__('This is a required field.'),\n};\n",
                 encoding="utf-8")
    return RepoAtCommit(tmp_path, C, worktree_is_commit=True)


def _map() -> UiMap:
    t = lambda **k: {"page": "/account/create", "requirement_ids": ["R1"], "code": [], **k}  # noqa: E731
    return UiMap(run_id="t", project="p", kb={"commit": C}, stage={}, targets=[
        t(id="T1", kind="field", name="First Name field", locator="page.locator('#firstname')"),
        t(id="T1-msg", kind="message", name="First Name message", locator="page.locator('#firstname-error')",
          for_target="T1", runtime=True, navigation=["leave T1 empty and submit its form"]),
        t(id="T2", kind="field", name="Last Name field", locator="page.locator('#lastname')"),
        t(id="T2-msg", kind="message", name="Last Name message", locator="page.locator('#lastname-error')",
          for_target="T2", runtime=True, navigation=["leave T2 empty and submit its form"]),
        t(id="T3", kind="button", name="Create button", locator="page.getByRole('button', { name: 'Create' })"),
        t(id="T4", kind="field", name="Terms checkbox", locator="page.locator('#terms')")])


def _fact(targets: List[str]) -> Dict[str, Any]:
    return {"id": "Freq", "kind": "validation", "text": MSG, "value": "required", "cite": CITE, "target_ids": targets,
            "requirement_ids": ["R1"]}


def _empty_form_case(fill_first_name: bool = False, kind: str = "text_contains") -> TestCase:
    steps = [Step(action="goto", url="/account/create")]
    if fill_first_name:
        steps.append(Step(action="fill", target="T1", data="Jane"))
    steps.append(Step(action="click", target="T3"))
    return TestCase(id="C1", title="Empty form shows required messages", requirement_ids=["R1"], steps=steps, assertions=[
        Assertion(id="A1", kind="visible", target="T3", source="task", ref="the form stays"),
        Assertion(id="A2", kind=kind, target="T1-msg", expected=MSG, source="kb", ref=CITE, fact="Freq"),
        Assertion(id="A3", kind=kind, target="T2-msg", expected=MSG, source="kb", ref=CITE, fact="Freq")])


def _set(case: TestCase, fact_targets: List[str]) -> CaseSet:
    return CaseSet(run_id="t", project="p", kb={"commit": C}, stage={}, cases=[case], facts=[_fact(fact_targets)])


def _verdict(problems=(), bad=()) -> Dict[str, Any]:
    return {"cases": [{"case_id": "C1", "relevance": 3, "assertions_follow_source": 2, "clarity": 3, "testability": 2,
                       "priority_ok": True, "verdict": "revise", "problems": list(problems),
                       "bad_assertions": list(bad)}]}


RULE_DEF = "{}: expects 'This is a required field.' but the cited line is the rule definition, not the message shown for {}"
NO_FILL = ("{'severity': 'testability', 'reason': 'The steps click the button without filling any fields first, so "
           "they do not set up the empty state.'}")


def test_false_claims_against_code_proven_assertions_are_overruled_and_the_case_approved(tmp_path):
    repo, m = _repo(tmp_path), _map()
    cs = _set(_empty_form_case(), ["T1", "T2"])
    out = verify_claims(_verdict(problems=[NO_FILL], bad=[{"id": "A2", "reason": RULE_DEF.format("A2", "First Name")},
                                                          {"id": "A3", "reason": RULE_DEF.format("A3", "Last Name")}]),
                        cs, m, repo)
    v = out["cases"][0]
    assert v["verdict"] == "approve" and v["judge_verdict"] == "revise"
    assert len(v["overruled_by_code"]) == 3 and not v["bad_assertions"] and not v["problems"]
    assert all(o["why"] for o in v["overruled_by_code"])  # each overrule says why, for audit


def test_a_claim_stands_when_code_did_not_tie_the_fact_to_the_field(tmp_path):
    # the rule message is not linked to the Last Name field (its rules were computed and not read live): A3's claim stands
    repo, m = _repo(tmp_path), _map()
    cs = _set(_empty_form_case(), ["T1"])
    v = verify_claims(_verdict(bad=[{"id": "A2", "reason": RULE_DEF.format("A2", "First Name")},
                                    {"id": "A3", "reason": RULE_DEF.format("A3", "Last Name")}]), cs, m, repo)["cases"][0]
    assert v["verdict"] == "revise" and [b["id"] for b in v["bad_assertions"]] == ["A3"]
    assert [o["claim"][:2] for o in v["overruled_by_code"]] == ["A2"]


def test_the_empty_state_claim_stands_when_a_step_fills_the_field_before_the_submit(tmp_path):
    repo, m = _repo(tmp_path), _map()
    cs = _set(_empty_form_case(fill_first_name=True), ["T1", "T2"])
    v = verify_claims(_verdict(problems=[NO_FILL]), cs, m, repo)["cases"][0]
    assert v["verdict"] == "revise" and v["problems"] == [NO_FILL] and "overruled_by_code" not in v


def test_a_message_read_as_the_fields_value_is_never_defended(tmp_path):
    # the claim is vague, but the assertion really is wrong: a field's value is what was typed, never its message
    repo, m = _repo(tmp_path), _map()
    case = _empty_form_case()
    for a in case.assertions[1:]:
        a.kind, a.target = "value", {"T1-msg": "T1", "T2-msg": "T2"}[a.target]
    cs = _set(case, ["T1", "T2"])
    claim = ("{'severity': 'bad_assertion', 'message': 'A2: the cited line is for the required rule generally; the "
             "assertion does not follow the source for that field. Additionally, the case depends on admin settings.'}")
    v = verify_claims(_verdict(problems=[claim]), cs, m, repo)["cases"][0]
    assert v["verdict"] == "revise" and v["problems"] == [claim]


def test_claims_code_cannot_decide_always_stand(tmp_path):
    repo, m = _repo(tmp_path), _map()
    cs = _set(_empty_form_case(), ["T1", "T2"])
    for claim in ("A2 depends on store data that is not stated", "the locator of T1-msg is ambiguous (map_warning)",
                  "A2 is the rule definition, but the message is only shown when the field is hidden",
                  "the assertion checks the URL only, a weaker version of the requirement",
                  "the steps never open the account menu"):  # not a claim kind code checks: stands
        assert check_claim(claim, cs.cases[0], ["A2"], cs, m, repo) is None, claim


def test_a_settings_claim_is_overruled_only_when_the_preconditions_name_every_setting(tmp_path):
    repo, m = _repo(tmp_path), _map()
    case = _empty_form_case()
    case.preconditions = ["gdpr/general/active and gdpr/register/active are enabled"]
    cs = _set(case, ["T1", "T2"])
    claim = "the steps do not name the admin preconditions (gdpr/general/active and gdpr/register/active)"
    assert check_claim(claim, case, ["A1"], cs, m, repo)
    claim2 = "the case needs the admin setting gdpr/register/label set"
    assert check_claim(claim2, case, ["A1"], cs, m, repo) is None
    # a file path in a citation is never read as a setting path
    assert check_claim(f"the case needs the admin setting named at {CITE}", case, ["A1"], cs, m, repo) is None


def test_the_judge_is_told_what_code_proved_and_sees_the_field_of_each_message(tmp_path):
    from src.qa_gen.agentic.judge import judge_payload
    from src.qa_gen.agentic.models import ContextBrief

    repo, m = _repo(tmp_path), _map()
    cs = _set(_empty_form_case(), ["T1", "T2"])
    for c in cs.cases:
        c.trace.ui_target_ids = ["T1-msg", "T2-msg", "T3"]
    lines = evidence_lines(cs.cases[0], cs, m, repo)
    assert any(x.startswith("A2:") and "cited line" in x and "T1, the field of T1-msg" in x for x in lines)
    brief = ContextBrief(run_id="t", project="p", mode="task", kb={"commit": C}, stage={},
                         requirements=[{"id": "R1", "text": "Required fields show a message."}])
    p = judge_payload(cs, brief, m, repo)
    assert {"T1", "T2"} <= {t["id"] for t in p["ui_targets"]}  # the fields behind the message targets
    assert p["cases"][0]["verified_by_code"] == lines


def test_a_recorded_verdict_is_not_changed_when_nothing_is_refuted(tmp_path):
    repo, m = _repo(tmp_path), _map()
    cs = _set(_empty_form_case(), ["T1", "T2"])
    j = _verdict(problems=["A1 checks the wrong button: Create is not the submit control (wrong element)"])
    before = copy.deepcopy(j)
    assert verify_claims(j, cs, m, repo) == before


# ---- live validation rules ------------------------------------------------------------------------------------------
def test_live_rules_read_the_required_flag_classes_and_data_validate():
    assert live_rules({"required": True}) == ["required"]
    assert live_rules({"cls": "input-text required-entry validate-length"}) == ["required-entry", "validate-length"]
    assert live_rules({"validate": "{required:true, 'validate-email':true, 'validate-zip':false}"}) == [
        "required", "validate-email"]
    assert live_rules({"cls": "input-text", "validate": ""}) == [] and live_rules(None) == []


def test_live_rules_tie_the_rule_message_to_fields_whose_template_computes_their_rules(tmp_path):
    from src.qa_gen.agentic.expected_facts import Fact, _Resolver, link_live_rules

    repo, m = _repo(tmp_path), _map()
    m.targets[2].live = {"validation_rules": ["required-entry"]}  # Last Name: rules computed by the template, read live
    f = Fact(id="Freq", kind="validation", text=MSG, value="required", cite=CITE, target_ids=["T1"],
             requirement_ids=["R1"], note="rule `required` on field `firstname`")
    out = link_live_rules(_Resolver(repo, []), [f], m.targets, [{"id": "R1"}])
    assert out[0].target_ids == ["T1", "T2", "T2-msg"]
    # a rule message shared by several fields names them all (one named field made the judge read it as that field's)
    assert "T1 (First Name field)" in out[0].note and "T2 (Last Name field)" in out[0].note
    assert "read on the live page" in out[0].note


# ---- gates: a message expected as the field's value moves to the message element ------------------------------------
def _ctx(repo, m, facts):
    from src.qa_gen.agentic.design_checks import _Ctx
    from src.qa_gen.agentic.models import ContextBrief

    brief = ContextBrief(run_id="t", project="p", mode="task", kb={"commit": C}, stage={},
                         requirements=[{"id": "R1", "text": "Required fields show a message."}])
    return _Ctx(brief, m, repo, None, {}, facts=facts, autofix=True)


def test_a_message_expected_as_a_fields_value_moves_to_its_message_target(tmp_path):
    from src.qa_gen.agentic.design_checks import _autofix_case

    repo, m = _repo(tmp_path), _map()
    case = _empty_form_case()
    a = case.assertions[1]
    a.kind, a.target, a.locator = "value", "T1", None
    out: Dict[str, List[Any]] = {"problems": [], "warnings": []}
    _autofix_case(case, _ctx(repo, m, [_fact(["T1", "T2"])]), out)
    assert (a.kind, a.target, a.locator) == ("text_contains", "T1-msg", "page.locator('#firstname-error')")
    assert any(w["code"] == "auto_fixed:field_message_to_message_target" for w in out["warnings"])
    assert not out["problems"]


def test_a_message_expected_as_a_fields_value_with_no_message_target_is_a_problem(tmp_path):
    from src.qa_gen.agentic.design_checks import _autofix_case

    repo, m = _repo(tmp_path), _map()
    case = _empty_form_case()
    a = case.assertions[1]
    a.kind, a.target, a.locator, a.fact = "value", "T4", None, None  # the terms box has no message target; no fact named
    out: Dict[str, List[Any]] = {"problems": [], "warnings": []}
    _autofix_case(case, _ctx(repo, m, [_fact(["T1", "T2", "T4"])]), out)
    assert [p["code"] for p in out["problems"]] == ["message_read_as_value"] and a.kind == "value"
    # a value that is not a message (what was typed) is left alone
    case2 = _empty_form_case()
    b = case2.assertions[1]
    b.kind, b.target, b.locator, b.fact, b.expected, b.source = "value", "T1", None, None, "Jane", "task"
    out2: Dict[str, List[Any]] = {"problems": [], "warnings": []}
    _autofix_case(case2, _ctx(repo, m, [_fact(["T1", "T2"])]), out2)
    assert b.kind == "value" and not out2["problems"]


def test_a_bad_assertion_entry_whose_reason_says_it_follows_its_source_is_dropped(tmp_path):
    repo, m = _repo(tmp_path), _map()
    cs = _set(_empty_form_case(), ["T1", "T2"])
    j = _verdict(bad=[{"id": "A2", "reason": "The fact Freq confirms the text, so this assertion follows its source."}])
    v = verify_claims(j, cs, m, repo)["cases"][0]
    assert v["verdict"] == "approve" and v["overruled_by_code"][0]["why"].startswith("the judge's own reason")
    j2 = _verdict(bad=[{"id": "A2", "reason": "A2 follows its source, but it checks the wrong element"}])
    assert verify_claims(j2, cs, m, repo)["cases"][0]["verdict"] == "revise"


def test_a_task_quote_differing_only_by_an_article_is_the_tasks_own_words():
    from src.qa_gen.agentic.design_checks import task_span

    task = "Clicking the Back link navigates to the login page."
    assert task_span("navigates to login page", task) == "navigates to the login page."
    assert task_span("navigates to a login page", task) == "navigates to the login page."
    assert task_span("navigates to account page", task) is None  # a content word differs: not a quote
    assert task_span("login", task) == "login"


def test_a_computed_label_is_shown_as_an_existing_name_not_a_missing_one():
    from src.qa_gen.agentic.expected_facts import Fact, facts_for_prompt

    f = Fact(id="Fl", kind="label", text="", value="computed", cite="x.phtml:1-1@abc", target_ids=["T2"])
    assert "a name exists" in facts_for_prompt([f])[0]["text"]
    g = Fact(id="Fm", kind="label", text="", value="missing", cite="x.phtml:1-1@abc", target_ids=["T2"])
    assert facts_for_prompt([g])[0]["text"] == "(no accessible name in code)"


# ----------------------------------------------------------------------------------------------------------------------
# claims about the platform the judge got wrong live (contact form): wrong field, Enter does not submit
# ----------------------------------------------------------------------------------------------------------------------
def _contact_map() -> UiMap:
    t = lambda **k: {"page": "/contact/", "requirement_ids": ["R1"], "code": [], **k}  # noqa: E731
    return UiMap(run_id="t", project="p", kb={"commit": C}, stage={}, targets=[
        t(id="T1", kind="field", name="Name field", locator="page.locator('#name')", constraints={"type": "text"}),
        t(id="T2", kind="message", name="Name message", locator="page.locator('#name-error')", for_target="T1", runtime=True),
        t(id="T4", kind="field", name="Email field", locator="page.locator('#email')", constraints={"type": "email"}),
        t(id="T6", kind="field", name="Content field", locator="page.locator('#comment')", constraints={"type": "textarea"}),
        t(id="T7", kind="message", name="Content message", locator="page.locator('#comment-error')", for_target="T6",
          runtime=True),
        t(id="T3", kind="button", name="Send", locator="page.getByRole('button', { name: 'Send' })")])


def _contact_set(case: TestCase) -> CaseSet:
    return CaseSet(run_id="t", project="p", kb={"commit": C}, stage={}, cases=[case], facts=[_fact(["T1", "T4", "T6"])])


def test_filling_the_other_fields_of_an_empty_field_test_is_not_the_wrong_field(tmp_path):
    repo, m = _repo(tmp_path), _contact_map()
    case = TestCase(id="C1", title="Empty Content shows the required message", requirement_ids=["R1"], steps=[
        Step(action="goto", url="/contact/"), Step(action="fill", target="T1", data="Jo"),
        Step(action="fill", target="T4", data="a@b.co"), Step(action="click", target="T3")],
        assertions=[Assertion(id="A1", kind="text_contains", target="T7", expected=MSG, source="kb", ref=CITE, fact="Freq")])
    claim = ("C1 expects 'This is a required field.' in T7 but filled T1 (Name) and T4 (Email) instead of T6 (Content). "
             "The case filled the wrong fields, so the assertion does not follow the source for this case's target.")
    v = verify_claims(_verdict(bad=[{"id": "A1", "reason": claim}]), _contact_set(case), m, repo)["cases"][0]
    assert v["verdict"] == "approve" and v["overruled_by_code"]
    # it stands when the case really filled the field whose empty message it checks
    case.steps.insert(3, Step(action="fill", target="T6", data="hello"))
    v = verify_claims(_verdict(bad=[{"id": "A1", "reason": claim}]), _contact_set(case), m, repo)["cases"][0]
    assert v["verdict"] == "revise"


def test_enter_in_a_single_line_field_submits_but_not_in_a_textarea(tmp_path):
    repo, m = _repo(tmp_path), _contact_map()

    def case(field: str) -> TestCase:
        return TestCase(id="C1", title="Enter submits like Send", requirement_ids=["R1"], steps=[
            Step(action="goto", url="/contact/"), Step(action="press", target=field, data="Enter")],
            assertions=[Assertion(id="A1", kind="text_contains", target="T2", expected=MSG, source="kb", ref=CITE, fact="Freq")])

    claim = "pressing Enter in the Email field does not submit the form in standard HTML"
    v = verify_claims(_verdict(problems=[claim]), _contact_set(case("T4")), m, repo)["cases"][0]
    assert v["verdict"] == "approve" and "implicit submission" in v["overruled_by_code"][0]["why"]
    v = verify_claims(_verdict(problems=[claim]), _contact_set(case("T6")), m, repo)["cases"][0]
    assert v["verdict"] == "revise" and v["problems"] == [claim]  # true for a textarea: it stands


def test_the_second_opinion_drops_only_the_claims_the_verifier_cannot_ground():
    from src.qa_gen.agentic.judge import apply_second_opinion, held_claims

    judged = {"cases": [
        {"case_id": "C1", "verdict": "revise", "priority_ok": True, "problems": ["a score below 3 (code rule)", "p1"],
         "bad_assertions": [{"id": "A1", "reason": "b1"}]},
        {"case_id": "C2", "verdict": "revise", "priority_ok": True, "problems": ["p2"], "bad_assertions": []},
        {"case_id": "C3", "verdict": "approve", "problems": [], "bad_assertions": []}]}
    claims = held_claims(judged)
    assert [(c["case_id"], c["claim"]) for c in claims] == [("C1", "assertion A1: b1"), ("C1", "p1"), ("C2", "p2")]
    # C1: both claims ungrounded -> approved; C2: the verifier did not answer -> the claim stands
    out = apply_second_opinion(judged, claims, {1: {"holds": False, "evidence": "line 3 says X"}, 2: {"holds": False}})
    c1, c2 = out["cases"][0], out["cases"][1]
    assert c1["verdict"] == "approve" and c1["judge_verdict"] == "revise" and len(c1["second_opinion_dropped"]) == 2
    assert c2["verdict"] == "revise" and c2["problems"] == ["p2"]
    judged2 = {"cases": [{"case_id": "C1", "verdict": "revise", "priority_ok": True, "problems": ["p1", "p2"], "bad_assertions": []}]}
    out = apply_second_opinion(judged2, held_claims(judged2), {1: {"holds": False}, 2: {"holds": True}})
    assert out["cases"][0]["verdict"] == "revise" and out["cases"][0]["problems"] == ["p2"]
