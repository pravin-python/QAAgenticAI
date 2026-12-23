"""Offline tests of obligations (the deterministic test-obligation planner and coverage check of Stage 3). Plain dicts and
facts built by hand: no repository, database, network or model."""

from __future__ import annotations

from typing import Any, Dict, List

from src.qa_gen.agentic import obligations as ob
from src.qa_gen.agentic.expected_facts import Fact
from src.qa_gen.agentic.models import NotCovered, TestCase

C = "abc1234567"


def _fact(fid: str, kind: str, text: str, reqs: List[str], **kw: Any) -> Fact:
    kw.setdefault("scores", {r: 10 for r in reqs})
    return Fact(id=fid, kind=kind, text=text, requirement_ids=reqs, cite=kw.pop("cite", f"t.phtml:1-1@{C}"), **kw)


def _brief(reqs: List[Dict[str, Any]], mode: str = "task") -> Dict[str, Any]:
    return {"mode": mode, "requirements": reqs}


REQS = [
    {"id": "R1", "text": "A short term shows the minimum length message.", "code": [f"Block.php:5-12@{C}"]},
    {"id": "R2", "text": "A term with no match shows the empty message.", "code": [f"t.phtml:20-24@{C}"]},
    {"id": "R3", "text": "Reset clears the filter.", "code": [f"t.phtml:10-12@{C}"]},
]
MAP = {"targets": [
    {"id": "T1", "requirement_ids": ["R1", "R2"], "page": "/shop", "kind": "field", "name": "term box",
     "navigation": ["click the filter icon (T5) to open the form"], "code": [f"t.phtml:4-4@{C}"]},
    {"id": "T2", "requirement_ids": ["R1", "R2"], "page": "/shop", "kind": "button", "name": "find",
     "locator": "page.locator('#f button[type=\"submit\"]')", "code": [f"t.phtml:8-8@{C}"]},
    {"id": "T5", "requirement_ids": ["R1"], "page": "/shop", "kind": "button", "name": "filter icon",
     "locator": "page.locator('button.icon-only')", "code": [f"t.phtml:14-14@{C}"]},
    {"id": "T3", "requirement_ids": ["R3"], "page": "/shop", "kind": "button", "name": "Reset",
     "state": ["URL has ?term="], "shown_when": ["if isset($params['term'])"], "code": [f"t.phtml:11-11@{C}"]},
    {"id": "T4", "requirement_ids": ["R2"], "page": "/shop", "kind": "message", "name": "empty", "code": [f"t.phtml:23-23@{C}"]},
    {"id": "T6", "requirement_ids": ["R2"], "page": "/shop", "kind": "list", "name": "items", "code": [f"t.phtml:18-18@{C}"]},
]}
FACTS = [
    _fact("F1", "message", "Minimum term length is %1", ["R1", "R2"], cite=f"Block.php:9-9@{C}", target_ids=["T4"],
          setting_path="a/b/min_term_length", default="3", scores={"R1": 20, "R2": 8}),
    _fact("F2", "limit", "min_term_length", ["R1"], value=3, setting_path="a/b/min_term_length", cite=f"config.xml:6-6@{C}"),
    _fact("F3", "message", "No items found.", ["R1", "R2"], target_ids=["T4"], conditions=["not (if $c->count())"],
          cite=f"t.phtml:23-23@{C}", scores={"R1": 9, "R2": 18}),
    _fact("F4", "label", "", ["R1"], value="missing", target_ids=["T5"], cite=f"t.phtml:14-14@{C}"),
    _fact("F5", "label", "Find", ["R1"], value="title", target_ids=["T2"], cite=f"t.phtml:8-8@{C}"),
    _fact("F6", "js_const", "maxChars", ["R1"], value=40, target_ids=["T1"], cite=f"a.js:3-3@{C}"),
    _fact("F7", "limit", "autocomplete_limit", ["R1"], value=8, setting_path="a/b/autocomplete_limit"),
    _fact("F8", "message", "Products", ["R2"], cite=f"other.phtml:3-3@{C}"),  # no target, not cited: not an obligation
    _fact("F9", "setting", "getListUrl", ["R3"], subtype="url_from_setting", setting_path="a/b/route", default="shop-list",
          target_ids=["T3"]),
]


def _plan(reqs=REQS, m=MAP, facts=FACTS, mode="task") -> List[ob.Obligation]:
    return ob.plan(_brief(reqs, mode), m, facts, {"data": {}})


def _ids(obls: List[ob.Obligation], rid: str) -> List[str]:
    return [o.id for o in obls if o.requirement_id == rid]


def test_each_requirement_gets_its_positive_negative_boundary_and_ui_obligations():
    obls = _plan()
    r1 = {o.kind: o for o in obls if o.requirement_id == "R1" and o.level == "must"}
    assert r1["positive_flow"].type == "functional" and r1["positive_flow"].level == "must"
    assert r1["message_on_invalid"].fact_ids == ["F1"] and r1["message_on_invalid"].type == "negative"
    below, at = r1["limit_below"], r1["limit_at"]
    assert (below.data["length"], at.data["length"], below.data["limit"]) == (2, 3, 3)
    assert below.fact_ids == ["F2", "F1"] and below.target_ids == ["T1"] and below.type == "boundary"
    names = {o.target_ids[0]: o.level for o in obls if o.requirement_id == "R1" and o.kind == "accessible_name"}
    assert names == {"T5": "must", "T2": "should"}  # no name in code is a defect; a named button is a check
    # the max pair did not fit the must cap (5): it is kept whole as should, never dropped or half-planned
    assert "limit_above" not in r1
    over = sorted(o.kind for o in obls if o.requirement_id == "R1" and o.level == "should" and o.type == "boundary")
    assert over == ["limit_above", "limit_at"]
    assert not any("autocomplete_limit" in o.title for o in obls)  # a count limit is not an input limit
    # the no-match message is planned once, for the requirement it is most relevant to
    r2 = [o for o in obls if o.requirement_id == "R2"]
    assert [o.fact_ids for o in r2 if o.kind == "message_on_no_match"] == [["F3"]]
    assert not [o for o in obls if "F8" in o.fact_ids]
    # R2 is about the empty result ("no match ... empty message"): that negative is its main flow, no positive_flow
    assert not [o for o in r2 if o.kind == "positive_flow"]
    assert "also its main flow" in [o for o in r2 if o.kind == "message_on_no_match"][0].reason
    # worded as a working flow, R2 gets its positive flow, with the test-data hint of its list target
    r2b = [o for o in _plan(reqs=[REQS[0], {**REQS[1], "text": "A term lists the matching items."}, REQS[2]])
           if o.requirement_id == "R2"]
    assert any("needs test data" in h for o in r2b if o.kind == "positive_flow" for h in o.hints)


def test_should_obligations_state_toggle_accessible_name_and_keyboard():
    obls = _plan()
    r3 = {o.kind: o for o in obls if o.requirement_id == "R3"}
    assert r3["state_hidden_without"].level == "should" and r3["state_hidden_without"].type == "ui"
    assert r3["state_shown_with"].type == "functional" and "?term=" in r3["state_shown_with"].hints[0]
    assert "F9" in r3["state_shown_with"].fact_ids
    assert any("never the default" in h for h in r3["positive_flow"].hints)
    r1 = [o for o in obls if o.requirement_id == "R1"]
    tog = [o for o in r1 if o.kind == "toggle_reveals"]
    assert tog and tog[0].target_ids == ["T5", "T1"]
    kb = [o for o in r1 if o.kind == "keyboard_submit"]
    assert kb and kb[0].target_ids == ["T1", "T2"]  # the submit button, not the icon that opens the form
    # T1 and T2 also belong to R2: their ui obligations are planned once
    assert not [o for o in obls if o.requirement_id == "R2" and o.kind in ("toggle_reveals", "keyboard_submit",
                                                                            "label_present", "accessible_name")]


def test_caps_ids_and_determinism():
    many = [_fact(f"M{i}", "message", f"Error number {i} is not valid.", ["R1"], target_ids=["T1"],
                  scores={"R1": 30 - i}) for i in range(9)]
    a = _plan(facts=FACTS + many)
    b = _plan(facts=list(reversed(FACTS + many)))
    for rid in ("R1", "R2", "R3"):
        assert len([o for o in a if o.requirement_id == rid and o.level == "must"]) <= ob.MAX_MUST
        # should = its own cap plus at most MAX_SHOULD demoted must obligations
        assert len([o for o in a if o.requirement_id == rid and o.level == "should"]) <= 2 * ob.MAX_SHOULD
    assert [o.model_dump() for o in a] == [o.model_dump() for o in _plan(facts=FACTS + many)]
    assert [o.model_dump() for o in a] == [o.model_dump() for o in b]  # input order does not matter
    assert all(o.id.startswith(f"{o.requirement_id}.{o.kind}.") for o in a)
    r1 = [o for o in a if o.requirement_id == "R1"]
    # the best of each type is a must first (positive, negative, boundary pair, accessible-name defect) ...
    assert sorted({o.type for o in r1 if o.level == "must"}) == ["boundary", "functional", "negative", "ui"]
    kept = [o for o in r1 if o.kind == "message_on_invalid"]
    assert [(o.fact_ids, o.level) for o in kept][0] == (["M0"], "must")  # highest score first
    # ... and what is past the must cap is kept as should, best first, not dropped silently
    assert [o.fact_ids for o in kept if o.level == "should"] == [["M1"], ["M2"]]
    assert all("past the cap" in o.reason for o in kept if o.level == "should")


def test_task_specified_unclear_requirement_gets_a_case_obligation_not_a_question():
    req = {"id": "R10", "text": "Watches carousel contains eight products", "source": "task",
           "task_quote": "The carousel contains eight products", "status": "unclear"}
    obls = _plan(reqs=[req], m={"targets": []}, facts=[])
    assert len(obls) == 1 and obls[0].kind == "positive_flow"


def test_vague_unclear_task_requirement_still_asks_for_clarification():
    req = {"id": "R10", "text": "Search works properly", "source": "task",
           "task_quote": "Search should work properly", "status": "unclear"}
    obls = _plan(reqs=[req], m={"targets": []}, facts=[])
    assert len(obls) == 1 and obls[0].kind == "needs_clarification"


def test_max_limits_give_at_and_above_and_value_limits_on_fields():
    facts = [_fact("L1", "limit", "maxlength", ["R1"], value=20, target_ids=["T1"]),
             _fact("L2", "limit", "min", ["R2"], value=1, target_ids=["T1"])]
    obls = _plan(facts=facts)
    mx = {o.kind: o for o in obls if o.requirement_id == "R1" and o.type == "boundary"}
    assert set(mx) == {"limit_at", "limit_above"} and mx["limit_above"].data == {"length": 21, "limit": 20, "side": "max"}
    mn = {o.kind: o for o in obls if o.requirement_id == "R2" and o.type == "boundary"}
    assert mn["limit_below"].data["value"] == 0 and mn["limit_at"].data["value"] == 1


def test_unclear_and_change_mode_requirements():
    reqs = [{"id": "R1", "text": "x", "status": "unclear", "unclear_reason": "no code"},
            {"id": "R2", "text": "Label changed", "source": "change",
             "changed": {"file": "t.phtml", "lines": "3-4", "diff": {"added": ["New label"], "removed": ["Old label"]}}}]
    obls = _plan(reqs=reqs, m={"targets": []}, facts=[_fact("F1", "label", "New label", ["R2"], cite=f"t.phtml:3-3@{C}")],
                 mode="change")
    assert [o.kind for o in obls if o.requirement_id == "R1"] == ["needs_clarification"]
    reg = [o for o in obls if o.kind == "changed_behaviour"][0]
    assert reg.type == "regression" and reg.level == "must" and reg.fact_ids == ["F1"]
    assert "+ New label" in reg.hints and "- Old label" in reg.hints


def test_prompt_rendering_is_compact():
    rows = ob.obligations_for_prompt(_plan())
    assert all({"id", "type", "level", "title"} <= set(r) for r in rows)
    assert not any(v in ([], {}, "", None) for r in rows for v in r.values())


def _case(cid: str, ctype: str, reqs: List[str], covers: List[str] = (), **kw: Any) -> TestCase:
    return TestCase(id=cid, title=cid, type=ctype, requirement_ids=reqs, covers=list(covers), **kw)


def test_check_coverage_problems_warnings_and_explanations():
    obls = _plan()
    must = [o for o in obls if o.level == "must"]
    cases = [_case("C1", "functional", ["R1"], ["R1.positive_flow.1"]),
             _case("C2", "negative", ["R1"], ["R1.limit_below.1"]),  # wrong type: a warning
             _case("C3", "functional", ["R1"], ["R1.nope.1"])]
    res = ob.check_coverage(cases, obls, [NotCovered(requirement_id="R2", reason="the store has no items (R2)")])
    codes = {(p["code"], p["item"]) for p in res["problems"]}
    assert ("unknown_obligation", "R1.nope.1") in codes
    assert ("obligation_not_covered", "R1.limit_at.1") in codes
    assert ("obligation_not_covered", "R1.positive_flow.1") not in codes
    assert not [p for p in res["problems"] if p["item"].startswith("R2.")]  # whole requirement explained
    assert all(i.startswith("R2.") for i in res["explained"]) and res["explained"]
    assert ("covers_type_mismatch", "R1.limit_below.1") in {(w["code"], w["item"]) for w in res["warnings"]}
    assert any(w["code"] == "obligation_not_covered" and w["item"].startswith("R3.state_") for w in res["warnings"])
    assert res["covered"]["R1.positive_flow.1"] == ["C1"]
    assert {o.id for o in must if o.requirement_id == "R3"} <= {p["item"] for p in res["problems"]}
    # naming one obligation explains only that one
    res2 = ob.check_coverage([], obls, [{"requirement_id": "R1", "reason": "R1.accessible_name.1: icon has no name"}])
    assert "R1.accessible_name.1" in res2["explained"] and "R1.positive_flow.1" not in res2["explained"]
    # a needs_clarification case explains its requirement
    res3 = ob.check_coverage([_case("Q", "functional", ["R3"], needs_clarification="which URL?")], obls, [])
    assert not [p for p in res3["problems"] if p["item"].startswith("R3.")]


def test_infer_covers_for_cases_without_covers():
    obls = _plan()
    below = _case("B1", "boundary", ["R1"], steps=[{"action": "fill", "target": "T1", "data": "ab"}])
    at = _case("B2", "boundary", ["R1"], steps=[{"action": "fill", "target": "T1", "data": "abc"}])
    assert ob.infer_covers(below, obls) == ["R1.limit_below.1"]
    assert ob.infer_covers(at, obls) == ["R1.limit_at.1"]
    neg = _case("N1", "negative", ["R1"], assertions=[{"kind": "text_contains", "target": "T4", "fact": "F1"}])
    assert ob.infer_covers(neg, obls) == ["R1.message_on_invalid.1"]
    pos = _case("P1", "positive", ["R2"])  # a type alias still maps
    flow = _plan(reqs=[REQS[0], {**REQS[1], "text": "A term lists the matching items."}, REQS[2]])
    assert ob.infer_covers(pos, flow) == ["R2.positive_flow.1"]
    assert ob.infer_covers(_case("X", "regression", ["R1"]), obls) == []
    res = ob.check_coverage([below, at, neg], obls, [])
    assert res["inferred"]["B1"] == ["R1.limit_below.1"] and res["covered"]["R1.limit_at.1"] == ["B2"]


# ----------------------------------------------------------------------------------------------------------------------
# regressions of the independent review
# ----------------------------------------------------------------------------------------------------------------------
def test_instruction_text_and_informational_notices_are_not_negatives():
    def kind(text: str, **kw: Any) -> Any:
        return ob.negative_kind(_fact("X", "message", text, ["R1"], **kw))

    # a static instruction in a template: no condition, no error element -> not an error message
    assert kind("Please enter your email address below to receive a reset link.", source_file_role="template") is None
    # the same words under a condition, or in an error element, are
    assert kind("Please enter a valid email.", source_file_role="template", conditions=["if form.errors"]) == \
        "message_on_invalid"
    assert kind("Please enter a valid email.", source_file_role="template", element="div.message.error") == \
        "message_on_invalid"
    assert kind("No items found.", source_file_role="template", conditions=["not (if $c->count())"]) == "message_on_no_match"
    assert kind("Something went wrong.", source_file_role="template", conditions=["if error"]) == "message_on_error"
    # a feature flag / else branch around a static note is no error state; a condition about the text is
    assert kind("* These Fields are Required.", source_file_role="template",
                conditions=["if $captcha_status == 1", "not (if $captcha_type == 'image')"]) is None
    assert kind("The term is too short.", source_file_role="template", conditions=["if $block->isTooShort()"]) == \
        "message_on_invalid"
    # `!empty(...)` checks that data IS there: not an empty-state branch
    assert kind("Recent items here.", source_file_role="template", conditions=["if !empty($block->getItems())"]) is None
    # notices: only when they read as rejected input / an empty result
    assert kind('The agreement "%1" has been canceled.', subtype="flash_notice", source_file_role="controller") is None
    assert kind("No items match your filter.", subtype="flash_notice", source_file_role="controller") == \
        "message_on_no_match"
    assert kind("That name is taken.", subtype="error_call", source_file_role="js") == "message_on_error"


def test_negatives_use_the_requirements_live_mapped_citation():
    # the requirement cites the module copy; the fact was read in the live theme copy (another path)
    reqs = [{"id": "R1", "text": "A short secret is rejected.", "code": [f"vendor/m/view/t.phtml:254-262@{C}"]}]
    facts = [_fact("V1", "validation", "Minimum length is %1.", ["R1"], value="min-rule", cite=f"lib/v.js:7-7@{C}",
                   cited_by=["R1"]),
             _fact("V2", "validation", "Other rule.", ["R1"], value="x", cite=f"lib/v.js:9-9@{C}")]
    obls = _plan(reqs=reqs, m={"targets": []}, facts=facts)
    assert [o.fact_ids for o in obls if o.type == "negative"] == [["V1"]]  # V2: context only, not an obligation


def test_boundaries_go_to_a_requirement_with_the_field_and_the_field_the_limit_names():
    reqs = [{"id": "R1", "text": "The minimum length applies.", "code": [f"c.xml:5-5@{C}"]},
            {"id": "R2", "text": "Registration with email and secret works.", "code": [f"t.phtml:1-20@{C}"]}]
    m = {"targets": [
        {"id": "T1", "requirement_ids": ["R2"], "page": "/r", "kind": "field", "name": "email field",
         "locator": "page.locator('#email_address')", "code": [f"t.phtml:4-4@{C}"]},
        {"id": "T2", "requirement_ids": ["R2"], "page": "/r", "kind": "field", "name": "secret field",
         "locator": "page.locator('#secret')", "code": [f"t.phtml:8-8@{C}"]}]}
    lim = _fact("L1", "limit", "minimum_secret_length", ["R1", "R2"], value=8, subtype="config_xml",
                setting_path="acct/secret/minimum_secret_length", scores={"R1": 24, "R2": 10})
    obls = _plan(reqs=reqs, m=m, facts=[lim])
    pair = [o for o in obls if o.type == "boundary"]
    # R1 owns the limit by score but has no field: the pair goes to R2, on the field the setting names
    assert sorted(o.kind for o in pair) == ["limit_at", "limit_below"] and {o.requirement_id for o in pair} == {"R2"}
    assert all(o.target_ids == ["T2"] for o in pair)
    # a setting that names no field leaves the field open instead of taking the first one
    other = _fact("L2", "limit", "max_query_length", ["R2"], value=50, subtype="config_xml",
                  setting_path="a/b/max_query_length")
    open_pair = [o for o in _plan(reqs=reqs, m=m, facts=[other]) if o.type == "boundary"]
    assert open_pair and all(o.target_ids == [] and "applies to" in o.hints[-1] for o in open_pair)


def test_not_covered_for_a_requirement_explains_only_what_it_speaks_of():
    obls = _plan()
    cases = [_case("C1", "negative", ["R1"], ["R1.message_on_invalid.1"])]
    nc = [NotCovered(requirement_id="R1", reason="the browser truncates input at maxlength 41, so 41 characters cannot "
                                                 "be typed")]
    res = ob.check_coverage(cases, obls, nc)
    assert "R1.limit_above.1" in res["explained"]  # its words / value
    assert not [i for i in res["explained"] if i.startswith("R1.limit_below") or i.startswith("R1.accessible_name")]
    assert ("obligation_not_covered", "R1.limit_below.1") in {(p["code"], p["item"]) for p in res["problems"]}
    # explicit whole-requirement entries still work
    res2 = ob.check_coverage(cases, obls, [{"requirement_id": "R1", "obligation_id": "*", "reason": "no store data"}])
    assert not [p for p in res2["problems"] if p["item"].startswith("R1.")]


def test_dropped_obligations_are_reported_and_do_not_block_later_requirements():
    many = [_fact(f"M{i}", "message", f"Error number {i} is not valid.", ["R1"], target_ids=["T1"],
                  scores={"R1": 30 - i}) for i in range(12)]
    obls = _plan(facts=FACTS + many)
    assert isinstance(obls, list) and obls.dropped and ob.last_plan_dropped == obls.dropped
    assert all("not planned" in o.reason for o in obls.dropped)
    assert not {o.id for o in obls.dropped} & {o.id for o in obls}
    # a ui obligation capped away for one requirement can be planned for the next one that has the target
    m = {"targets": [{"id": f"T{i}", "requirement_ids": ["R1", "R2"], "page": "/p", "kind": "button", "name": f"b{i}",
                      "code": [f"t.phtml:{i}-{i}@{C}"]} for i in range(1, 8)]}
    two = [{"id": "R1", "text": "Page one.", "code": []}, {"id": "R2", "text": "Page two.", "code": []}]
    o2 = _plan(reqs=two, m=m, facts=[])
    names = sorted(o.target_ids[0] for o in o2 if o.kind == "accessible_name")
    assert names == [f"T{i}" for i in range(1, 8)]  # 4 for R1, the other 3 for R2
    assert len([o for o in o2 if o.requirement_id == "R1" and o.kind == "accessible_name"]) == ob.MAX_SHOULD


def test_infer_covers_compares_values_for_value_boundaries():
    facts = [_fact("Q1", "limit", "min", ["R1"], value=1, target_ids=["T1"])]
    obls = _plan(facts=facts)
    below = _case("B0", "boundary", ["R1"], steps=[{"action": "fill", "target": "T1", "data": "0"}])
    at = _case("B1", "boundary", ["R1"], steps=[{"action": "fill", "target": "T1", "data": "1"}])
    assert ob.infer_covers(below, obls) == ["R1.limit_below.1"]
    assert ob.infer_covers(at, obls) == ["R1.limit_at.1"]


def test_a_paraphrased_error_requirement_has_its_negative_as_main_flow_ranked_first():
    reqs = [{"id": "R1", "text": "Login rejects an invalid email.", "code": [f"t.phtml:1-9@{C}"]}]
    m = {"targets": [{"id": "T1", "requirement_ids": ["R1"], "page": "/login", "kind": "field", "name": "email",
                      "code": [f"t.phtml:3-3@{C}"]}]}
    facts = [_fact("E1", "message", "Invalid email or password.", ["R1"], target_ids=["T1"], scores={"R1": 9}),
             _fact("E2", "validation", "This is a required field.", ["R1"], value="required", target_ids=["T1"],
                   scores={"R1": 30})]
    obls = _plan(reqs=reqs, m=m, facts=facts)
    assert not [o for o in obls if o.kind == "positive_flow"]
    main = [o for o in obls if "also its main flow" in o.reason]
    assert len(main) == 1 and main[0].level == "must" and obls[0].id == main[0].id
    assert main[0].fact_ids == ["E1"]  # the message that shares the requirement's words, not the best-scored rule
    # a working-flow requirement keeps its positive flow
    flow = _plan(reqs=[{**reqs[0], "text": "Login with a valid email opens the account."}], m=m, facts=facts)
    assert [o.kind for o in flow][0] == "positive_flow"


# ----------------------------------------------------------------------------------------------------------------------
# round 2: suppression of positive_flow, negated error conditions, which not_covered entry explains what
# ----------------------------------------------------------------------------------------------------------------------
_FLOW_M = {"targets": [{"id": "T1", "requirement_ids": ["R1"], "page": "/f", "kind": "field", "name": "email",
                        "code": [f"t.phtml:3-3@{C}"]}]}
_FLOW_FACTS = [_fact("E1", "message", "Please enter a valid email address.", ["R1"], target_ids=["T1"], scores={"R1": 9}),
               _fact("E2", "message", "No results were found.", ["R1"], target_ids=["T1"], scores={"R1": 8},
                     conditions=["not (if $c->count())"], source_file_role="template")]


def _flow_kinds(text: str, contain=(), facts=None) -> List[str]:
    req = {"id": "R1", "text": text, "code": [f"t.phtml:1-9@{C}"], "page_should": {"contain": list(contain)}}
    return [o.kind for o in _plan(reqs=[req], m=_FLOW_M, facts=facts or _FLOW_FACTS) if o.requirement_id == "R1"]


def test_a_working_flow_that_only_mentions_an_error_or_empty_state_keeps_its_positive_flow():
    for text in ("The newsletter form accepts a valid email and rejects an invalid one.",
                 "Submitting valid credentials logs the customer in without any error.",
                 "Searching a valid term shows matching products, never an empty page.",
                 "The subscribe form saves the email; the error message is hidden by default.",
                 "A valid email is accepted and an invalid email shows an error."):
        kinds = _flow_kinds(text)
        assert "positive_flow" in kinds, text
        assert any(k.startswith("message_on") for k in kinds), text  # its negatives are still planned
    # the message is named and the wording also describes the working flow: still a positive flow
    mixed = _flow_kinds("A valid email is accepted; an invalid one shows the message.",
                        contain=["Please enter a valid email address."])
    assert "positive_flow" in mixed


def test_a_requirement_about_the_message_itself_has_no_separate_positive_flow():
    facts = [_fact("N1", "message", "Your search returned no results.", ["R1"], target_ids=["T1"], scores={"R1": 9},
                   conditions=["not (if $c->count())"], source_file_role="template")]
    # names the message literal in page_should.contain, no working-flow wording (S4 R2 / S5 R4 style)
    kinds = _flow_kinds("A search that matches no products shows the no-results message.",
                        contain=["Your search returned no results."], facts=facts)
    assert "positive_flow" not in kinds and "message_on_no_match" in kinds
    kinds = _flow_kinds("A search with no matching brand shows the empty message.",
                        contain=["Your search returned no results."], facts=facts)
    assert "positive_flow" not in kinds
    # wording alone (a rejection stated as the outcome)
    assert "positive_flow" not in _flow_kinds("Login rejects an invalid email.")
    assert "positive_flow" not in _flow_kinds("A search for nothing shows the empty result message.", facts=[facts[0]])
    # a negated mention does not make the requirement about that state
    assert "positive_flow" in _flow_kinds("The form submits with no error and no wrong data.")


def _kind(text: str, conds: List[str], **kw: Any) -> Any:
    return ob.negative_kind(_fact("X", "message", text, ["R1"], source_file_role="template", conditions=conds, **kw))


def test_text_in_the_else_branch_of_an_error_condition_is_not_an_error_message():
    # the no-error branch of an error condition, in the condition syntaxes generic_condition_events and ui_scan produce
    for c in ("not (if error)", "unless form.errors", "if !$block->hasError()", "if !form.hasErrors", "not (if errors.length)",
              "ifnot errors", "if not form.errors", "if empty($errors)", "if errors.length === 0", "empty errors",
              "if count($errors) == 0", "if !$form->hasInvalid()", "elseif $x (after if $this->hasError())",
              "not (if $block->hasError())", "if $messages->isEmpty() && !$error"):
        assert _kind("Fill in all fields please.", [c]) is None, c
        assert _kind("Enter your details below.", [c]) is None, c
    # the error branch itself
    for c, want in (("if error", "message_on_error"), ("if errors.length", "message_on_error"),
                    ("if $block->hasError()", "message_on_error"), ("if !empty($errors)", "message_on_error"), ("if errors.length > 0", "message_on_error"),
                    ("not (if !$block->hasError())", "message_on_error"), ("error form.field", "message_on_error"),
                    ("if hasError", "message_on_error")):
        assert _kind("Something went wrong with that.", [c]) == want, c
    assert _kind("Something went wrong with that.", ["elseif $other (after if $a)"]) is None
    # a negated data check without an error word is still an empty state
    assert _kind("No items found.", ["not (if $c->count())"]) == "message_on_no_match"
    assert _kind("No items found.", ["not (if items.length)"]) == "message_on_no_match"


def test_a_not_covered_entry_that_names_another_requirements_obligation_excuses_nothing_here():
    obls = _plan()
    cases = [_case("C1", "functional", ["R1"], ["R1.limit_at.1"])]
    res = ob.check_coverage(cases, obls, [{"requirement_id": "R1", "reason": "R2.positive_flow.1 cannot be tested"}])
    assert not [i for i in res["explained"] if i.startswith("R1.")]  # R1.positive_flow.1 stays a problem
    assert ("obligation_not_covered", "R1.positive_flow.1") in {(p["code"], p["item"]) for p in res["problems"]}
    for nc in ({"requirement_id": "R1", "reason": "R2.message_on_no_match.1 has no data (invalid input?)"},
               {"requirement_id": "R1", "reason": "R3.state_shown_with.1 needs a parameter"}):
        assert not [i for i in ob.check_coverage(cases, obls, [nc])["explained"] if i.startswith("R1.")], nc
    # the id it does name is explained, wherever the entry is filed
    res = ob.check_coverage(cases, obls, [{"requirement_id": "R1", "reason": "R2.message_on_no_match.1 has no data"}])
    assert "R2.message_on_no_match.1" in res["explained"]


def test_a_not_covered_obligation_id_explains_exactly_that_obligation():
    obls = _plan()
    nc = [{"requirement_id": "R1", "obligation_id": "R1.limit_above.1", "reason": "positive flow, invalid input, "
                                                                                    "state of the page"}]
    res = ob.check_coverage([], obls, nc)
    assert list(res["explained"]) == ["R1.limit_above.1"]
    # an obligation id that is not planned explains nothing; a None id is a whole-requirement entry only when no case exists
    assert not ob.check_coverage([_case("C", "functional", ["R1"], ["R1.positive_flow.1"])], obls,
                                 [{"requirement_id": "R1", "obligation_id": "R1.nope.9", "reason": "the whole of R1"}]
                                 )["explained"]
    whole = ob.check_coverage([], obls, [{"requirement_id": "R3", "obligation_id": "all", "reason": "no data"}])
    assert all(i.startswith("R3.") for i in whole["explained"]) and whole["explained"]
    whole = ob.check_coverage([_case("C", "functional", ["R3"], ["R3.positive_flow.1"])], obls,
                              [{"requirement_id": "R3", "obligation_id": None, "reason": "positive flow only"}])
    assert "R3.state_shown_with.1" not in whole["explained"]


def _name_kinds(targets: List[Dict[str, Any]]) -> List[str]:
    m = {"targets": targets}
    reqs = [{"id": "R1", "text": "Add to cart works.", "code": [f"t.phtml:1-9@{C}"]}]
    obls = ob.plan(_brief(reqs), m, [], {"data": {}})
    return [t for o in obls if o.type == "ui" and o.kind in ("accessible_name", "label_present") for t in o.target_ids]


def test_hidden_inputs_get_no_accessible_name_obligation():
    got = _name_kinds([
        {"id": "T1", "requirement_ids": ["R1"], "page": "/p", "kind": "field", "name": "product hidden field",
         "locator": "page.locator('input[name=\"product\"]')", "code": [f"t.phtml:2-2@{C}"]},
        {"id": "T2", "requirement_ids": ["R1"], "page": "/p", "kind": "field", "name": "uenc",
         "locator": "page.locator('input[type=\"hidden\"]')", "code": [f"t.phtml:3-3@{C}"]},
        {"id": "T3", "requirement_ids": ["R1"], "page": "/p", "kind": "button", "name": "Add to Cart",
         "locator": "page.getByRole('button', { name: 'Add to Cart' })", "code": [f"t.phtml:4-4@{C}"]},
    ])
    assert got == ["T3"]


def test_targets_with_the_same_locator_share_one_accessible_name_obligation():
    loc = "page.getByRole('button', { name: 'Add to Cart' })"
    got = _name_kinds([
        {"id": f"T{i}", "requirement_ids": ["R1"], "page": "/p", "kind": "button", "name": f"Add to Cart {i}",
         "locator": loc, "code": [f"t.phtml:{i}-{i}@{C}"]} for i in (4, 6, 7)])
    assert got == ["T4"]


def test_a_ui_case_does_not_stand_in_for_the_main_flow_of_a_requirement():
    obls = _plan()
    ui = ob.check_coverage([_case("C1", "ui", ["R1"], ["R1.positive_flow.1"])], obls)
    assert ("obligation_not_covered", "R1.positive_flow.1") in {(p["code"], p["item"]) for p in ui["problems"]}
    assert "positive_flow_needs_functional_case" in {w["code"] for w in ui["warnings"]}
    ok = ob.check_coverage([_case("C1", "functional", ["R1"], ["R1.positive_flow.1"]),
                            _case("C2", "ui", ["R1"], ["R1.positive_flow.1"])], obls)
    assert ok["covered"]["R1.positive_flow.1"] == ["C1"]


def test_accessibility_is_not_a_case_type_of_its_own():
    from src.qa_gen.agentic.design_checks import CASE_TYPES, TYPE_ALIASES as DESIGN_ALIASES
    from src.qa_gen.agentic.obligations import OBLIGATION_TYPES, TYPE_ALIASES

    assert "a11y" not in CASE_TYPES and "a11y" not in OBLIGATION_TYPES
    assert "a11y" not in DESIGN_ALIASES and "a11y" not in TYPE_ALIASES
    assert DESIGN_ALIASES["accessibility"] == TYPE_ALIASES["accessibility"] == "ui"


def test_an_unclear_requirement_whose_quoted_text_the_live_probe_found_is_planned_as_a_normal_flow():
    from src.qa_gen.agentic.models import UiMap, UiTarget
    from src.qa_gen.agentic.obligations import plan

    req = {"id": "R1", "text": 'Each hero slide has a "Shop Now" button', "status": "unclear", "code": ["a.xml:1-2@abc"],
           "unclear_reason": "the demo file has no such button", "pages": ["/"]}
    brief = {"requirements": [req], "mode": "task"}
    t = UiTarget(id="T1", requirement_ids=["R1"], page="/", kind="button", name='the "Shop Now" text on the page',
                 locator="page.getByRole('button', { name: \"Shop Now\" })", code=["a.xml:1-2@abc"],
                 note='found by the live probe from the text "Shop Now" the task quotes: 5 shown (button)', live={"visible": True})
    kinds = [o.kind for o in plan(brief, UiMap(run_id="r", project="p", kb={}, stage={}, targets=[t]), [])]
    assert "needs_clarification" not in kinds and "positive_flow" in kinds
    plain = [o.kind for o in plan(brief, UiMap(run_id="r", project="p", kb={}, stage={}, targets=[]), [])]
    assert plain == ["needs_clarification"]


def test_main_mode_plans_only_core_flows_and_skips_noise_obligations():
    core_reqs = [
        {"id": "R1", "text": "Search finds matching products.", "code": [f"Block.php:5-12@{C}"]},
        REQS[1],
        REQS[2],
    ]
    brief = {"mode": "task", "kb": {"thorough": False}, "requirements": core_reqs}
    obls = ob.plan(brief, MAP, FACTS, {"data": {}})
    kinds = {o.kind for o in obls}
    assert "positive_flow" in kinds and "message_on_no_match" in kinds
    assert not (kinds & {"accessible_name", "label_present", "keyboard_submit", "toggle_reveals",
                         "state_hidden_without", "state_shown_with", "limit_below", "limit_above"})
    # When a requirement explicitly mentions a length limit, main mode keeps its boundary pair.
    lim_req = [{"id": "R1", "text": "Minimum length is 3 chars.", "code": [f"Block.php:5-12@{C}"]}]
    lim_obls = ob.plan({"mode": "task", "kb": {"thorough": False}, "requirements": lim_req}, MAP, FACTS, {"data": {}})
    assert any(o.kind == "limit_below" for o in lim_obls)
