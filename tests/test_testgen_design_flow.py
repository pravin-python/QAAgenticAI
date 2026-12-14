"""Offline tests of the Stage 3 flow after the 2026-12-10 rework: evidence prepared by code before the designer (facts,
obligations, code excerpts), auto-fix before the gates, the new gates (data dependency, obligation coverage) and assertion
kinds, the targeted revision merged by code, the judge called only for changed cases, partial writes and the active-time
deadline. No database, no network, no model, no git commits."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, List

from src.qa_gen.agentic import designer as dz
from src.qa_gen.agentic import judge as jz
from src.qa_gen.agentic.design_checks import (autofix_cases, expects_items, issues_for_revision, needs_items,
                                              set_from_output, validate_cases)
from src.qa_gen.agentic.design_stage import (combine_judgement, content_hash, evidence_excerpts, judge_plan,
                                             prepare_evidence, revision_request)
from src.qa_gen.agentic.models import DesignerOutput, JudgeOutput, TestCase, UiTarget
from src.qa_gen.agentic.researcher import Deadline
from src.retrieval.evidence import EvidenceLedger
from tests.test_testgen_design import C, T, _brief, _case, _ledger, _map, repo  # noqa: F401 - `repo` is a fixture

LIST = UiTarget(id="T7", requirement_ids=["R1"], page="/brands", kind="list", locator="page.locator('ul.brand-list li')",
                locator_basis="css", shown_when=["if $collection->count()"], code=[f"{T}:7-7@{C}"])


def _evidence(repo, ledger=None):
    led = ledger if ledger is not None else _ledger(_brief(), _map())
    return prepare_evidence(_brief(), _map(), repo, led, None, {}), led


def _fact(ev, kind, text):
    return next(f for f in ev["facts"] if f.kind == kind and f.text == text)


def _validate(repo, cases, m=None, ledger=None, autofix=True, facts=None, obligations=None, not_covered=(), test_data=None):
    brief, m = _brief(), m or _map()
    out = DesignerOutput.model_validate({"cases": cases, "not_covered": list(not_covered)})
    cs = set_from_output(out, brief, m, {}, test_data)
    led = ledger if ledger is not None else _ledger(brief, m)
    return validate_cases(cs, brief, m, repo, led, test_data, facts=facts, obligations=obligations, autofix=autofix)


def _codes(cs, skip=("duplicate_case",)):
    return sorted((p["case"], p["item"], p["code"]) for p in cs.validation["problems"] if p["code"] not in skip)


def _fixes(cs):
    return sorted({(w["case"], w["code"]) for w in cs.validation["warnings"] if w["code"].startswith("auto_fixed:")})


def _assumed(cs):
    """(case, assertion) pairs the data-dependency gate found: a case that expects results after values it made up.
    The case is kept with an "Assumed store data (not verified)" precondition, and its data-dependent assertions are
    recorded, so the executor reports "needs test data" instead of an app bug (design_checks._check_data_dependency)."""
    out = sorted((w["case"], w["item"]) for w in cs.validation["warnings"]
                 if w["code"] == "auto_fixed:data_dependency_precondition_added")
    for c in cs.cases:
        if any(c.id == x for x, _ in out):
            from src.qa_gen.agentic.design_checks import ASSUMED_DATA_PREFIX

            assert any(p.startswith(ASSUMED_DATA_PREFIX) for p in c.preconditions), c.preconditions
            assert c.review.get("data_assumed") and c.review.get("data_assumed_asserts")
    return out


# ----------------------------------------------------------------------------------------------------------------------
# evidence before the designer, and the prompt
# ----------------------------------------------------------------------------------------------------------------------
def test_evidence_is_prepared_by_code_and_put_in_the_prompt(repo):
    ev, led = _evidence(repo)
    msg = _fact(ev, "message", "Have no brands.")
    assert msg.cite == f"{T}:14-14@{C}" and ev["stats"]["facts"] == len(ev["facts"]) >= 1
    must = [o.id for o in ev["obligations"] if o.level == "must"]
    assert "R2.message_on_no_match.1" in must and "R1.positive_flow.1" in must
    x = ev["excerpts"][0]
    assert x["text"].splitlines()[0] == f"1: {open(repo.repo_dir / T).read().splitlines()[0]}"  # numbered lines
    assert led.covers_code(T, x["start"], x["end"], C)  # whatever the prompt shows may be cited
    assert evidence_excerpts(_brief(), _map(), repo) == ev["excerpts"]  # same inputs, same evidence

    prompt = dz.design_prompt(_brief(), _map(), {}, ev["facts"], ev["obligations"], ev["excerpts"])
    for part in ("STAGE 1 OUTPUT", "STAGE 2 OUTPUT", "USER TEST DATA", "OBLIGATIONS", "FACTS", "CODE EXCERPTS"):
        assert part in prompt
    assert msg.id in prompt and "R2.message_on_no_match.1" in prompt and f"--- {x['cite']}" in prompt
    assert "14: " + open(repo.repo_dir / T).read().splitlines()[13] in prompt
    plain = dz.design_prompt(_brief(), _map(), {})  # without evidence: the old prompt
    assert "OBLIGATIONS" not in plain and "CODE EXCERPTS" not in plain


def test_excerpts_are_capped_and_every_range_gets_its_start(repo):
    brief = _brief()
    brief.requirements[0].code = [f"{T}:1-3@{C}"]
    brief.requirements[1].code = [f"{T}:14-14@{C}"]
    m = _map()
    m.targets, m.pages = [], []
    ex = evidence_excerpts(brief, m, repo, max_lines=8, pad=1)
    assert sum(x["end"] - x["start"] + 1 for x in ex) <= 8
    assert [x["start"] for x in ex] == [1, 13]  # both ranges are shown, in citation order


def test_map_for_prompt_has_new_target_fields_and_map_doubts():
    m = _map()
    m.targets[0].constraints = {"maxlength": 128}
    m.validation["widget_templates_not_used"] = [{"requirement": "R1", "js": "a.js", "templates": ["x.html"]}]
    d = dz.map_for_prompt(m)
    t1 = next(t for t in d["targets"] if t["id"] == "T1")
    assert t1["constraints"] == {"maxlength": 128} and "eid" not in t1  # empty fields are left out
    assert any("widget_templates_not_used" in w for w in d["map_doubts"]["req:R1"])


# ----------------------------------------------------------------------------------------------------------------------
# auto-fix
# ----------------------------------------------------------------------------------------------------------------------
def test_an_assertion_naming_a_fact_gets_its_literal_and_citation_from_code(repo):
    ev, led = _evidence(repo)
    fid = _fact(ev, "message", "Have no brands.").id
    cs = _validate(repo, [
        _case("C1", assertions=[{"kind": "text_equals", "target": "T3", "fact": fid}]),
        _case("C2", steps=[{"action": "goto", "url": "/brands"}], assertions=[{"kind": "text_contains", "target": "T3", "fact": "Fnope"}]),
        _case("C3", steps=[{"action": "goto", "url": "/brands?x=1"}],
              assertions=[{"kind": "text_contains", "target": "T3", "fact": fid, "expected": "No items found"}]),
    ], ledger=led, facts=ev["facts"], obligations=ev["obligations"])
    a = cs.cases[0].assertions[0]
    assert (a.expected, a.source, a.ref) == ("Have no brands.", "kb", f"{T}:14-14@{C}")
    assert ("C1", "auto_fixed:fact_filled") in _fixes(cs) and not cs.cases[0].review["gate_problems"]
    codes = _codes(cs)
    assert ("C2", "A1", "fact_invalid") in codes and ("C3", "A1", "fact_invalid") in codes
    assert "unknown_fact" in next(p["detail"] for p in cs.validation["problems"] if p["case"] == "C2")


def test_a_literal_moves_inside_the_range_read_or_to_the_fact_that_holds_it(repo):
    led = _ledger(_brief(), _map())
    led.add_citation_string(f"{T}:1-16@{C}", origin="read_source")  # the designer read the whole template
    far = [_case("C1", assertions=[{"kind": "text_contains", "target": "T3", "expected": "Have no brands.", "source": "kb",
                                    "ref": f"{T}:1-1@{C}"}])]
    assert _codes(_validate(repo, far, ledger=led, autofix=False)) == [("C1", "A1", "literal_not_in_source")]
    cs = _validate(repo, far, ledger=led)
    assert not _codes(cs) and cs.cases[0].assertions[0].ref == f"{T}:14-14@{C}"
    assert ("C1", "auto_fixed:citation_moved") in _fixes(cs)

    # not read around line 6 (stage 1-2 citations only): no move inside the file ...
    other = [_case("C1", assertions=[{"kind": "text_contains", "target": "T3", "expected": "Have no brands.", "source": "kb",
                                      "ref": f"{T}:6-6@{C}"}])]
    led2 = _ledger(_brief(), _map())
    assert _codes(_validate(repo, other, ledger=led2)) == [("C1", "A1", "literal_not_in_source")]
    # ... but a harvested fact holds it: the citation moves to the fact's line
    from src.qa_gen.agentic.expected_facts import seed_facts

    ev, _ = _evidence(repo, EvidenceLedger())
    led3 = _ledger(_brief(), _map())
    seed_facts(led3, ev["facts"])
    cs = _validate(repo, other, ledger=led3, facts=ev["facts"])
    assert not _codes(cs) and cs.cases[0].assertions[0].ref == f"{T}:14-14@{C}"
    assert ("C1", "auto_fixed:citation_moved_to_fact") in _fixes(cs)


def test_autofix_repairs_aliases_waits_input_text_settings_and_requirement_ids(repo):
    cs = _validate(repo, [
        _case("C1", reqs=("r2",), type="validation", steps=[
            {"action": "navigate", "url": "/brands"}, {"action": "type", "target": "T1", "data": "abc"},
            {"action": "wait", "data": "3 seconds"}, {"action": "scroll"},
            {"action": "click", "target": "T2", "note": "then waitForTimeout(2000)"}],
              assertions=[{"kind": "contains", "target": "T3", "expected": "Have no brands.", "source": "code",
                           "ref": f"{T}:14-14@{C}"},
                          {"kind": "text_contains", "target": "T1", "expected": "abc", "source": "kb", "ref": f"{T}:2-2@{C}"}]),
        _case("C2", reqs=("R1",), type="ui", assertions=[{"kind": "visible", "target": "T5", "source": "kb", "ref": f"{T}:9-9@{C}"}]),
        _case("C3", reqs=("R1",), type="functional", steps=[{"action": "goto", "url": "/brand/result"}],
              assertions=[{"kind": "url_contains", "expected": "keyword=", "source": "kb", "ref": f"{T}:2-2@{C}"}]),
    ])
    c1 = cs.cases[0]
    assert c1.requirement_ids == ["R2"] and c1.type == "negative"
    assert [s.action for s in c1.steps] == ["goto", "fill", "wait_for", "click"] and c1.steps[2].target == "T2"
    assert c1.steps[3].note is None
    assert [a.kind for a in c1.assertions] == ["text_contains", "value"] and c1.assertions[0].source == "kb"
    assert not cs.validation["problems"], cs.validation["problems"]  # settings: preconditions added, not rejected
    assert any("list/show_logo" in p for p in cs.cases[1].preconditions) and cs.cases[1].review["environment_dependent"]
    assert any("brand/result/on" in p for p in cs.cases[2].preconditions)
    fixes = {code for _, code in _fixes(cs)}
    assert {"auto_fixed:alias", "auto_fixed:fixed_wait", "auto_fixed:step_dropped", "auto_fixed:source",
            "auto_fixed:field_text_to_value", "auto_fixed:requirement_id",
            "auto_fixed:setting_precondition_added"} <= fixes
    assert cs.validation["auto_fixed"]["auto_fixed:alias"] >= 4
    # standalone: the same repairs without the gates
    brief, m = _brief(), _map()
    raw = set_from_output(DesignerOutput.model_validate({"cases": [_case("C9", type="edge")]}), brief, m, {}, None)
    res = autofix_cases(raw, brief, m, repo, None)
    assert raw.cases[0].type == "boundary" and res["warnings"][0]["code"] == "auto_fixed:alias"


# ----------------------------------------------------------------------------------------------------------------------
# new gates and assertion kinds
# ----------------------------------------------------------------------------------------------------------------------
def test_results_after_a_made_up_value_need_the_data_stated(repo):
    m = _map()
    m.targets.append(LIST)
    count = {"kind": "count", "target": "T7", "expected": 1, "count_op": "gte", "source": "kb", "ref": f"{T}:7-7@{C}"}
    steps = [{"action": "goto", "url": "/brands"}, {"action": "fill", "target": "T1", "data": "qwerty"},
             {"action": "click", "target": "T2"}]
    cs = _validate(repo, [
        _case("C1", reqs=("R1",), type="functional", steps=steps, assertions=[count]),
        _case("C2", reqs=("R1",), type="functional", steps=steps, assertions=[count],
              preconditions=["At least one item matching 'qwerty' exists in the store"]),
        _case("C3", reqs=("R1",), type="functional", steps=[{"action": "goto", "url": "/brands"},
                                                           {"action": "fill", "target": "T1", "data": "{{data.term}}"},
                                                           {"action": "click", "target": "T2"}], assertions=[count]),
        _case("C4", reqs=("R1",), type="functional", steps=[{"action": "goto", "url": "/brands?keyword=qwerty"}],
              assertions=[{"kind": "visible", "target": "T7", "source": "kb", "ref": f"{T}:7-7@{C}"}]),
        _case("C5", reqs=("R2",), type="negative", steps=steps,  # an empty-result message is not a result
              assertions=[{"kind": "visible", "target": "T3", "source": "kb", "ref": f"{T}:13-13@{C}"}]),
    ], m=m, test_data={"data": {"term": "Acme"}, "secrets": []})
    dd = _assumed(cs)
    assert dd == [("C1", "A1"), ("C4", "A1")]
    assert needs_items("if $collection->count()") and not needs_items("not (if $collection->count())")
    assert not needs_items("if !$collection->count()") and needs_items("foreach ($items as $i)")
    from src.qa_gen.agentic.design_checks import _Ctx

    cx = _Ctx(_brief(), m, repo, None, {})
    assert expects_items(TestCase.model_validate(_case("x", assertions=[count])).assertions[0], cx)
    assert not expects_items(TestCase.model_validate(_case("x", assertions=[{**count, "expected": 0, "count_op": "eq"}])).assertions[0], cx)


def test_new_assertion_kinds_for_filters_and_accessibility(repo):
    m = _map()
    m.targets.append(LIST)
    steps = [{"action": "goto", "url": "/brands"}, {"action": "fill", "target": "T1", "data": "{{data.term}}"},
             {"action": "click", "target": "T2"}]
    cs = _validate(repo, [
        _case("C1", reqs=("R1",), type="functional", steps=steps, assertions=[
            {"kind": "each_text_matches", "target": "T7", "expected": "{{data.term}}", "match": "Starts With",
             "source": "kb", "ref": f"{T}:2-2@{C}"}]),
        _case("C2", reqs=("R1",), type="a11y", steps=[{"action": "goto", "url": "/brands"}], assertions=[
            {"kind": "accessible_name", "target": "T1", "source": "kb", "ref": f"{T}:2-2@{C}"},
            {"kind": "accessible_name", "target": "T1", "expected": "Search brand here...", "source": "kb", "ref": f"{T}:2-2@{C}"},
            {"kind": "role", "target": "T2", "expected": "button", "source": "kb", "ref": f"{T}:3-3@{C}"},
            {"kind": "focused", "target": "T1", "source": "kb", "ref": f"{T}:2-2@{C}"}]),
        _case("C3", reqs=("R1",), type="a11y", steps=[{"action": "goto", "url": "/brands"}, {"action": "press", "target": "T1", "data": "Enter"}],
              assertions=[{"kind": "role", "target": "T2", "expected": "slider", "source": "kb", "ref": f"{T}:3-3@{C}"},
                          {"kind": "each_text_matches", "target": "T7", "expected": "x", "match": "regex", "source": "kb",
                           "ref": f"{T}:2-2@{C}"},
                          {"kind": "accessible_name", "target": "T1", "expected": "Find things", "source": "kb", "ref": f"{T}:2-2@{C}"}]),
    ], m=m, test_data={"data": {"term": "Acme"}, "secrets": []})
    assert _codes(cs) == [("C3", "A1", "literal_not_in_source"), ("C3", "A2", "assertion_incomplete"),
                          ("C3", "A3", "literal_not_in_source")]
    assert cs.cases[0].assertions[0].match == "starts_with"
    assert cs.cases[0].expected[0].startswith("A1: every T7 text does starts with")
    assert cs.cases[1].expected[0] == "A1: T1 does have an accessible name" and "focused" in cs.cases[1].expected[3]


# ----------------------------------------------------------------------------------------------------------------------
# obligation coverage
# ----------------------------------------------------------------------------------------------------------------------
def test_must_obligations_without_a_case_block_the_set_and_go_to_the_revision(repo):
    ev, led = _evidence(repo)
    neg = _case("C1", covers=["R2.message_on_no_match.1", "R2.positive_flow.1"])
    cs = _validate(repo, [neg], ledger=led, facts=ev["facts"], obligations=ev["obligations"])
    set_level = [p for p in cs.validation["problems"] if p["case"] == ""]
    assert [p["item"] for p in set_level] == ["R1.positive_flow.1"] and not cs.validation["ok"]
    assert '"covers": ["R1.positive_flow.1"]' in set_level[0]["detail"]
    assert cs.validation["obligations"]["not_covered_should"]  # should ones: warnings only
    assert any(i.startswith("R1.positive_flow.1: must functional") for i in issues_for_revision(cs))
    assert not cs.cases[0].review["gate_problems"]  # a set-level problem rejects no case
    # a not_covered entry naming the obligation explains it; unknown covers ids are dropped by the auto-fix
    neg2 = {**neg, "covers": [*neg["covers"], "R9.nothing.1"]}
    cs2 = _validate(repo, [neg2], ledger=led, facts=ev["facts"], obligations=ev["obligations"],
                    not_covered=[{"requirement_id": "R1", "reason": "the whole flow needs an admin login"}])
    assert not [p for p in cs2.validation["problems"] if p["case"] == ""]
    assert ("C1", "auto_fixed:unknown_covers_dropped") in _fixes(cs2)
    # a case without covers gets them inferred
    cs3 = _validate(repo, [_case("C1")], ledger=led, facts=ev["facts"], obligations=ev["obligations"])
    assert cs3.cases[0].covers == ["R2.message_on_no_match.1"] and ("C1", "auto_fixed:covers_inferred") in _fixes(cs3)


# ----------------------------------------------------------------------------------------------------------------------
# judge: payload, cache, combination
# ----------------------------------------------------------------------------------------------------------------------
def test_judge_payload_holds_facts_obligations_made_up_values_and_map_doubts(repo):
    ev, led = _evidence(repo)
    m = _map()
    m.validation["widget_templates_not_used"] = [{"requirement": "R2", "js": "w.js", "templates": ["a.html"]}]
    fid = _fact(ev, "message", "Have no brands.").id
    cs = _validate(repo, [_case("C1", assertions=[{"kind": "text_contains", "target": "T3", "fact": fid}]),
                          _case("C2", reqs=("R1",), type="functional", steps=[{"action": "goto", "url": "/brand/result"}],
                                assertions=[{"kind": "url_contains", "expected": "keyword=", "source": "kb", "ref": f"{T}:2-2@{C}"}])],
                   m=m, ledger=led, facts=ev["facts"], obligations=ev["obligations"])
    cs.facts = [f.model_dump() for f in ev["facts"]]
    cs.obligations = [o.model_dump() for o in ev["obligations"]]
    p = jz.judge_payload(cs, _brief(), m, repo, only=["C1"])
    assert [c["id"] for c in p["cases"]] == ["C1"] and p["other_cases_not_to_judge"][0]["id"] == "C2"
    c1 = p["cases"][0]
    assert c1["facts"][0]["id"] == fid and c1["obligations_covered"][0]["id"] == "R2.message_on_no_match.1"
    assert c1["values_the_case_made_up"] == ["zzqxwv"]
    assert any("widget_templates_not_used" in w for w in c1["map_warnings"])
    full = jz.judge_payload(cs, _brief(), m, repo)
    assert any("pages_behind_a_setting" in w for w in full["cases"][1]["map_warnings"])
    assert "other_cases_not_to_judge" not in full
    from src.qa_gen.agentic.models import JudgeOutput

    reply = JudgeOutput.model_validate({"cases": [{"case_id": "C1", "relevance": 5, "assertions_follow_source": 5,
                                                   "clarity": 5, "testability": 5, "verdict": "approve"},
                                                  {"case_id": "C2", "verdict": "approve"}]})
    checked = jz.check_judge(reply, cs, only=["C1"])
    assert [v["case_id"] for v in checked["cases"]] == ["C1"] and checked["unknown_case_ids"] == ["C2"]


def test_verdicts_are_reused_by_content_and_a_failed_judge_keeps_them(repo):
    cs = _validate(repo, [_case("C1"), _case("C2", reqs=("R1",), type="functional", assertions=[
        {"kind": "url_contains", "expected": "keyword=", "source": "kb", "ref": f"{T}:2-2@{C}"}]),
        _case("C3", assertions=[], needs_clarification="Which message?")])
    todo, reused = judge_plan(cs, {})
    assert todo == ["C1", "C2"] and not reused  # a question for a person is not judged
    cache = {content_hash(cs, "C1"): {"case_id": "C1", "verdict": "approve"}}
    todo, reused = judge_plan(cs, cache)
    assert todo == ["C2"] and reused["C1"]["verdict"] == "approve"
    ok = combine_judgement(cs, {"cases": [{"case_id": "C2", "verdict": "revise"}], "coverage_gaps": []}, reused, todo)
    assert [v["case_id"] for v in ok["cases"]] == ["C1", "C2"] and ok["reused"] == ["C1"]
    failed = combine_judgement(cs, {"error": "429", "errors": []}, reused, todo)
    assert "error" not in failed and failed["not_judged"] == ["C2"] and failed["error_this_round"] == "429"
    assert combine_judgement(cs, {"error": "429"}, {}, todo)["error"] == "429"
    last = {"coverage_gaps": [{"requirement_id": "R1", "missing": "x"}]}
    assert combine_judgement(cs, None, reused, [], last)["coverage_gaps"] == last["coverage_gaps"]


# ----------------------------------------------------------------------------------------------------------------------
# the designer loop: targeted revision, merge, partial writes, deadline
# ----------------------------------------------------------------------------------------------------------------------
def test_merge_revision_keeps_frozen_cases_replaces_failing_and_adds_new():
    cur = DesignerOutput.model_validate({"cases": [_case("C1"), _case("C2"), _case("C3")],
                                         "not_covered": [{"requirement_id": "R1", "reason": "a"},
                                                         {"requirement_id": "R2", "reason": "b"}]})
    patch = DesignerOutput.model_validate({"cases": [{**_case("C1"), "title": "changed"}, {**_case("C2"), "title": "fixed"},
                                                     _case("C4")], "not_covered": [{"requirement_id": "R1", "reason": "c"}]})
    out, info = dz.merge_revision(cur, patch, frozen=["C1"], drop=["C3", "R2"])
    assert [c.id for c in out.cases] == ["C1", "C2", "C4"] and out.cases[0].title == "case C1" and out.cases[1].title == "fixed"
    assert info == {"replaced": ["C2"], "added": ["C4"], "ignored_frozen": ["C1"], "dropped": ["C3"], "renamed": [],
                    "ignored_drop": []}
    assert [(n.requirement_id, n.reason) for n in out.not_covered] == [("R1", "c")]
    patch2, drop = dz.parse_patch('{"drop": ["C2"]}')
    assert patch2.cases == [] and drop == ["C2"]


def _run_dir(tmp_path: Path) -> Path:
    run = tmp_path / "run"
    run.mkdir()
    (run / "requirements.json").write_text(json.dumps(_brief().model_dump(mode="json")), encoding="utf-8")
    (run / "ui_map.json").write_text(json.dumps(_map().model_dump(mode="json")), encoding="utf-8")
    return run


def test_targeted_revision_sends_only_failing_cases_and_the_judge_sees_only_changed_ones(repo, tmp_path, monkeypatch):
    from src.qa_gen.agentic import design_stage as st

    run = _run_dir(tmp_path)
    good = _case("C1", covers=["R2.message_on_no_match.1", "R2.positive_flow.1"])
    bad = _case("C2", reqs=("R1",), type="functional", covers=["R1.positive_flow.1"],
                assertions=[{"kind": "url_contains", "expected": "nokey=", "source": "kb", "ref": f"{T}:2-2@{C}"}])
    fixed = {**bad, "assertions": [{"kind": "url_contains", "expected": "keyword=", "source": "kb", "ref": f"{T}:2-2@{C}"}]}
    replies = iter([json.dumps({"cases": [good, bad]}),
                    json.dumps({"cases": [fixed, {**good, "title": "rewritten although frozen"}]})])
    prompts: List[str] = []

    async def turn(text):
        prompts.append(text)
        return next(replies)

    async def fake_run(agent, flow):
        return await flow(turn)

    judged: List[List[str]] = []

    async def fake_judge(cs, brief, m, repo_, prov=None, model=None, only=None):
        judged.append(list(only))
        return {"cases": [{"case_id": cid, "verdict": "approve", "relevance": 5, "assertions_follow_source": 5,
                           "clarity": 5, "testability": 5} for cid in only],
                "coverage_gaps": [], "not_judged": [], "unknown_case_ids": [], "not_covered": [], "not_covered_rejected": []}

    writes: List[Any] = []
    real_write = st.write_outputs

    def spy_write(cs, rounds, run_dir):
        writes.append(cs.stage.get("partial"))
        return real_write(cs, rounds, run_dir)

    monkeypatch.setattr(dz, "build_designer", lambda *a, **k: object())
    monkeypatch.setattr(dz, "_run", fake_run)
    monkeypatch.setattr(jz, "judge_async", fake_judge)
    monkeypatch.setattr(st, "write_outputs", spy_write)
    monkeypatch.setattr("src.qa_gen.agentic.design_stage.RepoAtCommit", lambda d, c: repo)
    res = st.run_design(run, repo_dir=repo.repo_dir)

    assert len(prompts) == 2 and "OBLIGATIONS" in prompts[0] and "CODE EXCERPTS" in prompts[0]
    rev = prompts[1]
    assert "FROZEN (approved or clean" in rev and "C1" in rev.split("FAILING CASES")[0]
    failing = rev.split("FAILING CASES", 1)[1]
    assert '"id": "C2"' in failing and '"id": "C1"' not in failing and "nokey" in failing
    assert judged == [["C1"], ["C2"]]  # round 1: C2 was rejected by the gates; round 2: C1 unchanged, verdict reused
    cs = res["cases"]
    assert {c.id: c.review["status"] for c in cs.cases} == {"C1": "approved", "C2": "approved"}
    assert cs.cases[0].title == "case C1"  # the frozen case was not replaced
    assert cs.stage["rounds"][0]["merge"]["ignored_frozen"] == ["C1"] and cs.stage["evidence"]["obligations"] >= 3
    assert cs.facts and cs.obligations and cs.done_when["every_must_obligation_covered_or_explained"]
    assert writes == [True, True, None]  # a partial file after each evaluated round, then the final one
    data = json.loads((run / "cases.json").read_text(encoding="utf-8"))
    assert "partial" not in data["stage"] and data["stage"]["time"]["paused_s"] >= 0
    assert not (run / "judge.json").exists() and not (run / "cases.csv").exists()  # the judge data is in cases.json
    rounds = data["judge"]["rounds"]
    assert rounds[1]["judge"]["reused"] == ["C1"] and rounds[1]["judge"]["judged_now"] == ["C2"]


def test_revision_request_carries_problems_facts_and_code_lines(repo):
    ev, led = _evidence(repo)
    cs = _validate(repo, [_case("C1", assertions=[{"kind": "text_contains", "target": "T3", "expected": "No items",
                                                   "source": "kb", "ref": f"{T}:14-14@{C}"}]), _case("C2", reqs=("R1",), type="functional", assertions=[
        {"kind": "url_contains", "expected": "keyword=", "source": "kb", "ref": f"{T}:2-2@{C}"}])],
        ledger=led, facts=ev["facts"], obligations=ev["obligations"])
    cs.facts = [f.model_dump() for f in ev["facts"]]
    cs.obligations = [o.model_dump() for o in ev["obligations"]]
    judge = {"cases": [{"case_id": "C2", "verdict": "revise", "problems": ["checks only the URL"], "bad_assertions": []}],
             "coverage_gaps": [{"requirement_id": "R1", "missing": "the list is never checked"}], "not_covered": []}
    rq = revision_request(cs, judge, repo, led)
    by_id = {x["id"]: x for x in rq["failing"]}
    assert set(by_id) == {"C1", "C2"} and not rq["frozen"]
    assert any("literal_not_in_source" in p or "not written" in p for p in by_id["C1"]["problems"])
    assert any(f["text"] == "Have no brands." for f in by_id["C1"]["facts"])
    assert any("14:" in text for text in by_id["C1"]["code"].values())
    assert by_id["C2"]["problems"] == ["(judge: revise): checks only the URL"]
    assert any("coverage gap" in s for s in rq["set_problems"])
    prompt = dz.targeted_revision_prompt(rq)
    assert "FAILING CASES" in prompt and "SET-LEVEL PROBLEMS" in prompt and '"drop"' in prompt


def _loop(monkeypatch, clock: List[float], turn_seconds: float, eval_seconds: float):
    replies = iter([json.dumps({"cases": [_case("C1")]})] * 4)

    async def turn(text):
        clock[0] += turn_seconds
        return next(replies)

    async def fake_run(agent, flow):
        return await flow(turn)

    async def evaluate(out, rnd):
        clock[0] += eval_seconds  # the judge's time
        return f"set{rnd}", [f"problem {rnd}"]

    monkeypatch.setattr(dz, "build_designer", lambda *a, **k: object())
    monkeypatch.setattr(dz, "_run", fake_run)
    monkeypatch.setattr(dz, "Deadline", lambda seconds, hard_factor=2.5: Deadline(seconds, hard_factor, clock=lambda: clock[0]))
    return dz.design("p", _brief(), _map(), {}, evaluate)


def test_judge_time_does_not_count_and_the_soft_limit_skips_revisions(monkeypatch):
    monkeypatch.setenv("QA_DESIGNER_SECONDS", "1800")
    clock = [0.0]
    res, info = _loop(monkeypatch, clock, turn_seconds=10, eval_seconds=5000)
    assert res == "set3" and [r["round"] for r in info["rounds"]] == [1, 2, 3]  # 15000 s of judging, all rounds done
    assert info["time"]["paused_s"] == 15000 and info["time"]["active_s"] == 30
    clock = [0.0]
    res, info = _loop(monkeypatch, clock, turn_seconds=2000, eval_seconds=0)
    assert res == "set1" and len(info["rounds"]) == 1
    assert "time limit" in info["errors"][-1]["error"] and info["errors"][-1]["error"].startswith("designer ")


def test_a_targeted_revision_that_changes_nothing_ends_the_loop(monkeypatch):
    replies = iter([json.dumps({"cases": [_case("C1")]}), json.dumps({"cases": [], "drop": []})])
    prompts: List[str] = []

    async def turn(text):
        prompts.append(text)
        return next(replies)

    async def fake_run(agent, flow):
        return await flow(turn)

    async def evaluate(out, rnd):
        return f"set{rnd}", ["C1 A1: wrong"], {"failing": [{"id": "C1", "problems": ["A1: wrong"]}], "set_problems": [],
                                               "frozen": []}

    monkeypatch.setattr(dz, "build_designer", lambda *a, **k: object())
    monkeypatch.setattr(dz, "_run", fake_run)
    res, info = dz.design("p", _brief(), _map(), {}, evaluate)
    assert res == "set1" and len(prompts) == 2 and info["rounds"][0]["revision_changed_nothing"]


# ----------------------------------------------------------------------------------------------------------------------
# review fixes (2026-12-10): hard cap vs judge time, ids after gate renaming, obligation-level not_covered, gates
# ----------------------------------------------------------------------------------------------------------------------
def _fake_designer(monkeypatch, turn):
    async def fake_run(agent, flow):
        return await flow(turn)

    monkeypatch.setattr(dz, "build_designer", lambda *a, **k: object())
    monkeypatch.setattr(dz, "_run", fake_run)


def test_judge_time_never_makes_the_hard_cap_discard_a_round_and_turns_are_still_capped(monkeypatch):
    import asyncio

    # real clock: hard cap 0.4 s; the evaluation (gates + judge) takes 0.6 s and must not be cancelled
    monkeypatch.setattr(dz, "Deadline", lambda seconds, hard_factor=2.5: Deadline(0.2, 2.0))
    replies = iter([json.dumps({"cases": [_case("C1")]})])

    async def turn(text):
        return next(replies)

    async def slow_evaluate(out, rnd):
        await asyncio.sleep(0.6)
        return f"set{rnd}", []

    _fake_designer(monkeypatch, turn)
    res, info = dz.design("p", _brief(), _map(), {}, slow_evaluate)
    assert res == "set1" and not info["errors"] and info["time"]["paused_s"] >= 0.5

    # a designer TURN that runs past the cap is cut; the round evaluated before it is kept
    replies2 = iter([json.dumps({"cases": [_case("C1")]})])

    async def slow_turn(text):
        if "checker" in text:  # the revision turn hangs
            await asyncio.sleep(5)
        return next(replies2)

    async def evaluate(out, rnd):
        return f"set{rnd}", ["C1 A1: wrong"]

    monkeypatch.setattr(dz, "Deadline", lambda seconds, hard_factor=2.5: Deadline(100, 1.0, clock=_SlowClock()))
    _fake_designer(monkeypatch, slow_turn)
    t0 = __import__("time").monotonic()
    res, info = dz.design("p", _brief(), _map(), {}, evaluate)
    assert res == "set1" and "hard time limit" in info["errors"][-1]["error"]
    assert __import__("time").monotonic() - t0 < 4


class _SlowClock:
    """A clock that reads 99.7 s after its first reading: the hard cap (100 s) has 0.3 s left for the next turn."""

    def __init__(self):
        import time

        self.t0 = time.monotonic()
        self.first = True

    def __call__(self):
        import time

        if self.first:
            self.first = False
            return self.t0
        return time.monotonic() + 99.7


def test_a_round_cut_off_while_judging_keeps_its_gated_set(repo, tmp_path, monkeypatch):
    from src.qa_gen.agentic import design_stage as st

    run = _run_dir(tmp_path)
    _fake_designer(monkeypatch, lambda text: _reply(json.dumps({"cases": [_case("C1")]})))

    async def broken_judge(*a, **k):
        raise RuntimeError("judge process died")

    monkeypatch.setattr(jz, "judge_async", broken_judge)
    monkeypatch.setattr("src.qa_gen.agentic.design_stage.RepoAtCommit", lambda d, c: repo)
    res = st.run_design(run, repo_dir=repo.repo_dir)
    cs = res["cases"]
    assert [c.id for c in cs.cases] == ["C1"] and "failed" not in cs.stage and cs.stage["kept_round"] == 1
    assert cs.cases[0].review["status"] == "not_judged" and "judge process died" in cs.stage["stopped_early"]


async def _reply(text):
    return text


def test_a_failed_judge_call_keeps_the_judges_set_level_answers(repo):
    cs = _validate(repo, [_case("C1"), _case("C2", reqs=("R1",), type="functional", assertions=[
        {"kind": "url_contains", "expected": "keyword=", "source": "kb", "ref": f"{T}:2-2@{C}"}])],
        not_covered=[{"requirement_id": "R1", "reason": "hard to test"}])
    last = {"coverage_gaps": [{"requirement_id": "R2", "missing": "the empty list"}],
            "not_covered": [{"requirement_id": "R1", "accept": False, "reason": "it can be tested",
                             "designer_reasons": ["hard to test"]}],
            "not_covered_rejected": ["R1"]}
    reused = {"C1": {"case_id": "C1", "verdict": "approve"}}
    got = combine_judgement(cs, {"error": "timeout"}, reused, ["C2"], last)
    assert "error" not in got and got["not_judged"] == ["C2"] and got["not_covered_rejected"] == ["R1"]
    assert got["coverage_gaps"] == last["coverage_gaps"]
    assert any("not accepted" in x for x in issues_for_revision(cs, got))  # the loop does not end on an empty list
    whole = combine_judgement(cs, {"error": "timeout"}, {}, ["C1", "C2"], last)  # nothing reused: the failure stands ...
    assert whole["error"] == "timeout" and whole["not_covered_rejected"] == ["R1"]  # ... with the set answers
    from src.qa_gen.agentic.design_stage import summarize

    assert summarize(cs, whole)["not_covered_reasons_rejected_by_judge"] == ["R1"]
    # a rewritten reason was not judged: the old rejection is not carried to it
    cs.not_covered[0].reason = "the e-mail is not on the site"
    assert combine_judgement(cs, {"error": "timeout"}, reused, ["C2"], last)["not_covered_rejected"] == []
    # check_judge records what each not_covered verdict was given on
    checked = jz.check_judge(JudgeOutput.model_validate({"not_covered": [{"requirement_id": "R1", "accept": False}]}), cs)
    assert checked["not_covered"][0]["designer_reasons"] == ["the e-mail is not on the site"]


def test_merge_uses_the_gate_ids_and_reports_renamed_and_ignored_ids():
    from src.qa_gen.agentic.design_checks import unique_case_ids

    cur = DesignerOutput.model_validate({"cases": [{**_case("C3"), "title": "first"}, {**_case("C3"), "title": "second"},
                                                   _case("C1")]})
    assert unique_case_ids(cur.cases) == [("C3", "C3-2")] and [c.id for c in cur.cases] == ["C3", "C3-2", "C1"]
    # (a) the first C3 fails, C3-2 is frozen: only the first is replaced
    patch = DesignerOutput.model_validate({"cases": [{**_case("C3"), "title": "first fixed"}]})
    out, info = dz.merge_revision(cur, patch, frozen=["C3-2", "C1"])
    assert [(c.id, c.title) for c in out.cases] == [("C3", "first fixed"), ("C3-2", "second"), ("C1", "case C1")]
    # (b) C3 frozen, C3-2 fails: its fix replaces it, nothing is left beside it
    patch = DesignerOutput.model_validate({"cases": [{**_case("C3-2"), "title": "second fixed"}]})
    out, info = dz.merge_revision(cur, patch, frozen=["C3", "C1"])
    assert [(c.id, c.title) for c in out.cases] == [("C3", "first"), ("C3-2", "second fixed"), ("C1", "case C1")]
    # new cases: two with one new id, and one reusing a frozen id for another requirement, are all kept
    patch = DesignerOutput.model_validate({"cases": [
        {**_case("C9", covers=["R1.positive_flow.1"]), "title": "a"}, {**_case("C9", covers=["R2.positive_flow.1"]), "title": "b"},
        {**_case("C1", reqs=("R1",)), "title": "new for R1"}, {**_case("C1"), "title": "rewrite of frozen C1"}]})
    out, info = dz.merge_revision(cur, patch, frozen=["C3", "C3-2", "C1"], drop=["C1"])
    assert [(c.id, c.title) for c in out.cases][3:] == [("C9", "a"), ("C9-2", "b"), ("C1-2", "new for R1")]
    assert out.cases[2].title == "case C1" and info["ignored_frozen"] == ["C1"] and info["ignored_drop"] == ["C1"]
    assert [r["to"] for r in info["renamed"]] == ["C9-2", "C1-2"]
    notes = dz.merge_notes(info)
    assert any("C9-2" in n for n in notes) and any("frozen" in n and "C1" in n for n in notes)
    assert "HOW YOUR LAST REPLY WAS MERGED" in dz.targeted_revision_prompt({"failing": [], "frozen": []}, notes)


def test_the_designer_loop_renames_repeated_ids_before_the_gates(monkeypatch):
    replies = iter([json.dumps({"cases": [{**_case("C3"), "title": "bad"}, {**_case("C3"), "title": "good"}]}),
                    json.dumps({"cases": [{**_case("C3"), "title": "fixed"}]})])
    seen: List[List[Any]] = []

    async def turn(text):
        return next(replies)

    async def evaluate(out, rnd):
        seen.append([(c.id, c.title) for c in out.cases])
        if rnd == 1:
            return "set1", ["C3 A1: wrong"], {"failing": [{"id": "C3", "problems": ["A1: wrong"]}], "set_problems": [],
                                               "frozen": ["C3-2"]}
        return f"set{rnd}", []

    _fake_designer(monkeypatch, turn)
    res, info = dz.design("p", _brief(), _map(), {}, evaluate)
    assert seen == [[("C3", "bad"), ("C3-2", "good")], [("C3", "fixed"), ("C3-2", "good")]]
    assert info["renamed_ids"] == [{"from": "C3", "to": "C3-2"}] and res == "set2"


def test_obligation_level_not_covered_entries_are_keyed_by_obligation_end_to_end(repo):
    from src.qa_gen.agentic.design_checks import not_covered_key, whole_requirement_reasons
    from src.qa_gen.agentic.design_stage import summarize

    # merge: one entry per obligation, a later one never deletes the entry of another obligation
    cur = DesignerOutput.model_validate({"cases": [], "not_covered": [{"requirement_id": "R1", "reason": "R1.limit_above.1: no max"}]})
    patch = DesignerOutput.model_validate({"cases": [], "not_covered": [{"requirement_id": "R1", "reason": "R1.limit_below.1: no min"}]})
    out, _ = dz.merge_revision(cur, patch)
    assert [not_covered_key(n) for n in out.not_covered] == [("R1", "R1.limit_above.1"), ("R1", "R1.limit_below.1")]
    again = DesignerOutput.model_validate({"cases": [], "not_covered": [{"requirement_id": "R1", "reason": "R1.limit_above.1: none"}]})
    out2, _ = dz.merge_revision(out, again, drop=["R1.limit_below.1"])
    assert [(n.requirement_id, n.reason) for n in out2.not_covered] == [("R1", "R1.limit_above.1: none")]

    # parsing: an obligation id written as requirement_id, or an obligation_id key, becomes (requirement, "<id>: why")
    planned = {"R1.positive_flow.1": "R1"}
    a = dz.parse_output(json.dumps({"cases": [], "not_covered": [{"requirement_id": "R1.positive_flow.1", "reason": "no data"}]}), planned)
    b = dz.parse_patch(json.dumps({"not_covered": [{"requirement_id": "R1", "obligation_id": "R1.positive_flow.1",
                                                     "reason": "no data"}]}), planned)[0]
    for o in (a, b):
        assert [(n.requirement_id, n.reason) for n in o.not_covered] == [("R1", "R1.positive_flow.1: no data")]

    # the gates: the obligation is explained, the requirement is NOT (it still needs a case or a whole reason)
    ev, led = _evidence(repo)
    cs = _validate(repo, [_case("C1", covers=["R2.message_on_no_match.1", "R2.positive_flow.1"])], ledger=led,
                   facts=ev["facts"], obligations=ev["obligations"],
                   not_covered=[n.model_dump() for n in a.not_covered])
    assert "R1.positive_flow.1" in cs.validation["obligations"]["explained"]
    assert cs.validation["unknown_not_covered_ids"] == [] and cs.validation["requirements_not_covered"] == ["R1"]
    assert whole_requirement_reasons(cs.not_covered) == set()
    assert "R1" in summarize(cs)["requirements_without_approved_case"]
    whole = _validate(repo, [_case("C1")], not_covered=[{"requirement_id": "R1", "reason": "the list is not on the site"}])
    assert whole.validation["requirements_not_covered"] == []


def test_code_added_setting_preconditions_and_bare_exists_do_not_state_store_data(repo):
    m = _map()
    m.targets.append(LIST)
    count = {"kind": "count", "target": "T7", "expected": 1, "count_op": "gte", "source": "kb", "ref": f"{T}:7-7@{C}"}
    every = {"kind": "each_text_matches", "target": "T7", "expected": "qwerty", "match": "contains", "source": "kb",
             "ref": f"{T}:7-7@{C}"}
    steps = [{"action": "goto", "url": "/brands"}, {"action": "fill", "target": "T1", "data": "qwerty"},
             {"action": "click", "target": "T2"}]
    pre = ["Admin setting catalog/search/engine = mysql (the default, etc/config.xml); the live store may have changed it",
           "The search form exists in the header"]
    cs = _validate(repo, [
        _case("C1", reqs=("R1",), type="functional", steps=steps, assertions=[count], preconditions=pre),
        _case("C2", reqs=("R1",), type="functional", steps=steps, assertions=[every]),
        _case("C3", reqs=("R1",), type="functional", steps=steps, assertions=[count],
              preconditions=["A product whose name holds the term exists in the catalog"]),
    ], m=m)
    dd = _assumed(cs)
    assert dd == [("C1", "A1"), ("C2", "A1")]
    from src.qa_gen.agentic.design_checks import _Ctx

    cx = _Ctx(_brief(), m, repo, None, {})
    assert expects_items(TestCase.model_validate(_case("x", assertions=[every])).assertions[0], cx)
    assert not expects_items(TestCase.model_validate(_case("x", assertions=[{**every, "negate": True}])).assertions[0], cx)


def test_a_text_check_on_an_inputs_hint_becomes_an_attribute_check_not_a_value_check(repo):
    cs = _validate(repo, [_case("C1", reqs=("R1",), type="ui", steps=[{"action": "goto", "url": "/brands"}], assertions=[
        {"kind": "text_contains", "target": "T1", "expected": "Search brand here...", "source": "kb", "ref": f"{T}:2-2@{C}"}])])
    a = cs.cases[0].assertions[0]
    assert (a.kind, a.attribute) == ("attribute", "placeholder") and not _codes(cs)
    assert ("C1", "auto_fixed:field_text_to_attribute") in _fixes(cs)


def test_a_citation_moves_only_to_a_line_that_shows_the_value_as_written():
    from src.qa_gen.agentic.design_checks import _nearest_line, holds_as_written

    comment = "<?php $topSearch = $block->getChildHtml('top.search'); // Top Search ?>"
    assert not holds_as_written(comment, "Search") and not holds_as_written("<!-- Search -->", "Search")
    assert holds_as_written("<span><?php echo __('Search'); ?></span>", "Search")
    assert holds_as_written('<a href="http://x/y">Search</a>', "Search")
    assert not holds_as_written("<div>Researching</div>", "Search")
    lines = ["<div>", comment, "<p>x</p>", "<button><?= __('Search') ?></button>"]
    assert _nearest_line(lines, 1, 4, 1, 1, ["Search"]) == 4


def test_zero_tool_budgets_mean_no_tools_not_unlimited(monkeypatch):
    forced: List[str] = []
    monkeypatch.setattr(dz, "force_final", lambda log, reason="": forced.append(reason))
    monkeypatch.setattr(dz, "grant_calls", lambda log, n: forced.append(f"grant {n}"))
    monkeypatch.setenv("QA_DESIGNER_TOOL_BUDGET", "0")
    monkeypatch.setenv("QA_DESIGNER_REVISION_CALLS", "0")
    replies = iter([json.dumps({"cases": [_case("C1")]}), json.dumps({"cases": [{**_case("C1"), "title": "x"}]})])

    async def turn(text):
        return next(replies)

    async def evaluate(out, rnd):
        return f"set{rnd}", ([] if rnd > 1 else ["C1: wrong"])

    _fake_designer(monkeypatch, turn)
    dz.design("p", _brief(), _map(), {}, evaluate)
    assert any("QA_DESIGNER_TOOL_BUDGET=0" in r for r in forced) and any("QA_DESIGNER_REVISION_CALLS=0" in r for r in forced)
    assert not any(r.startswith("grant") for r in forced)


def test_rejudge_drops_partial_marks_and_compares_with_the_designers_model(repo, tmp_path, monkeypatch):
    from src.qa_gen.agentic import design_stage as st

    run = _run_dir(tmp_path)
    _fake_designer(monkeypatch, lambda text: _reply(json.dumps({"cases": [_case("C1")]})))
    monkeypatch.setattr("src.qa_gen.agentic.design_stage.RepoAtCommit", lambda d, c: repo)
    res = st.run_design(run, repo_dir=repo.repo_dir, use_judge=False)
    designer = tuple(res["cases"].stage["designer_model"])
    data = json.loads((run / "cases.json").read_text(encoding="utf-8"))
    data["stage"].update(partial=True, rounds_evaluated=1, designer_model=["provX", "modelX"])
    (run / "cases.json").write_text(json.dumps(data), encoding="utf-8")
    got = []
    monkeypatch.setattr(jz, "resolve_judge_model", lambda jp, jm, d: got.append(d) or ("provX", "modelX"))
    out = st.run_judge(run, repo_dir=repo.repo_dir)
    stage = out["cases"].stage
    assert got == [("provX", "modelX")] and "partial" not in stage and "rounds_evaluated" not in stage
    assert stage["judge_same_model_as_designer"] is True and len(designer) == 2


# ----------------------------------------------------------------------------------------------------------------------
# round 2 (2026-12-10): the hard cap is ACTIVE time; a failed judge with nothing reused keeps the rejection; obligation
# entries with a mismatched requirement id; the stricter data statement; dropped obligations shown
# ----------------------------------------------------------------------------------------------------------------------
def test_the_hard_cap_counts_active_time_so_provider_back_off_does_not_cut_a_turn(monkeypatch):
    import asyncio

    holder = {}

    def make(seconds, hard_factor=2.5):
        holder["d"] = Deadline(0.3, 1.0)  # hard cap 0.3 s of ACTIVE time
        return holder["d"]

    monkeypatch.setattr(dz, "Deadline", make)

    async def turn(text):
        holder["d"].add_wait(0.45)  # the provider's rate-limit back-off, reported by the model wrapper
        await asyncio.sleep(0.5)  # 0.5 s of wall time, hardly any active time
        return json.dumps({"cases": [_case("C1")]})

    async def evaluate(out, rnd):
        return f"set{rnd}", []

    _fake_designer(monkeypatch, turn)
    res, info = dz.design("p", _brief(), _map(), {}, evaluate)
    assert res == "set1" and not info["errors"] and info["time"]["rate_limit_wait_s"] >= 0.4

    # a turn that is really active past the cap is still cut, with the active-time wording, and the best set is kept
    replies = iter([json.dumps({"cases": [_case("C1")]})])

    async def slow(text):
        if "checker" in text:
            await asyncio.sleep(5)
        return next(replies)

    async def bad_eval(out, rnd):
        return f"set{rnd}", ["C1 A1: wrong"]

    monkeypatch.setattr(dz, "Deadline", lambda seconds, hard_factor=2.5: Deadline(0.2, 1.0))
    _fake_designer(monkeypatch, slow)
    t0 = __import__("time").monotonic()
    res, info = dz.design("p", _brief(), _map(), {}, bad_eval)
    assert res == "set1" and "active time" in info["errors"][-1]["error"] and "kept the last evaluated set" in info["errors"][-1]["error"]
    assert __import__("time").monotonic() - t0 < 4


def test_a_precondition_about_the_page_is_not_a_statement_about_store_data(repo):
    from src.qa_gen.agentic.design_checks import DATA_STATED

    not_data = ["The search results page exists", "The page with search results is open",
                "The header has a search box with results dropdown", "The product list page exists",
                "The results list is shown below the form", "The form exists in the header", "The user is on the catalogue page",
                "The catalog/search/engine setting is mysql", "The page shows the search results"]
    data = ["At least one item matching 'abc' exists in the store", "A product named X exists", "The store has 3 products",
            "The catalogue has items matching the term", "Test data: a record called Y is available",
            "An account with that e-mail exists", "At least 2 results exist for the term", "Several matching results exist",
            "The store contains products whose name starts with the letter", "A product 'X' is available",
            "The user 'bob' exists", "Seeded fixture data is loaded"]
    assert [t for t in not_data if DATA_STATED.search(t)] == []
    assert [t for t in data if not DATA_STATED.search(t)] == []

    m = _map()
    m.targets.append(LIST)
    count = {"kind": "count", "target": "T7", "expected": 1, "count_op": "gte", "source": "kb", "ref": f"{T}:7-7@{C}"}
    steps = [{"action": "goto", "url": "/brands"}, {"action": "fill", "target": "T1", "data": "qwerty"},
             {"action": "click", "target": "T2"}]
    cs = _validate(repo, [
        _case("C1", reqs=("R1",), type="functional", steps=steps, assertions=[count],
              preconditions=["The search results page exists", "The page with search results is open"]),
        _case("C2", reqs=("R1",), type="functional", steps=steps, assertions=[count],
              preconditions=["The header has a search box with results dropdown"]),
        _case("C3", reqs=("R1",), type="functional", steps=steps, assertions=[count],
              preconditions=["At least one item matching 'qwerty' exists in the store"]),
        _case("C4", reqs=("R1",), type="functional", steps=steps, assertions=[count],
              preconditions=["A product named qwerty exists"]),
    ], m=m)
    assert _assumed(cs) == [("C1", "A1"), ("C2", "A1")]


def _run_with_judges(repo, tmp_path, monkeypatch, replies, judge):
    from src.qa_gen.agentic import design_stage as st

    run = _run_dir(tmp_path)
    it = iter(replies)
    prompts: List[str] = []

    async def turn(text):
        prompts.append(text)
        return next(it)

    _fake_designer(monkeypatch, turn)
    monkeypatch.setattr(jz, "judge_async", judge)
    monkeypatch.setattr("src.qa_gen.agentic.design_stage.RepoAtCommit", lambda d, c: repo)
    return st.run_design(run, repo_dir=repo.repo_dir), prompts, run


def test_a_failed_judge_with_nothing_reused_keeps_the_rejected_not_covered_reason_alive(repo, tmp_path, monkeypatch):
    good = _case("C1", covers=["R2.message_on_no_match.1", "R2.positive_flow.1"])
    calls: List[Any] = []

    async def judge(cs, brief, m, repo_, prov=None, model=None, only=None):
        calls.append(list(only))
        if len(calls) == 1:  # round 1: C1 needs changes and the reason for R1 is rejected
            return {"cases": [{"case_id": "C1", "verdict": "revise", "problems": ["wording"], "relevance": 4,
                               "assertions_follow_source": 4, "clarity": 4, "testability": 4}],
                    "coverage_gaps": [], "not_judged": [], "unknown_case_ids": [],
                    "not_covered": [{"requirement_id": "R1", "accept": False, "reason": "it can be tested",
                                     "designer_reasons": ["hard to test"]}], "not_covered_rejected": ["R1"]}
        return {"error": "rate limited", "errors": []}  # every later call fails: nothing can be reused

    res, prompts, run = _run_with_judges(repo, tmp_path, monkeypatch, [
        json.dumps({"cases": [good], "not_covered": [{"requirement_id": "R1", "reason": "hard to test"}]}),
        json.dumps({"cases": [{**good, "title": "better wording"}]}),
        json.dumps({"cases": [], "drop": []})], judge)
    # round 2: C1 changed, so nothing is reused and the judge failed; the rejection of the R1 reason still asks for a
    # third turn (before: no issue, the loop ended with the reason silently accepted)
    assert len(prompts) == 3 and "R1" in prompts[2] and "not accepted" in prompts[2]
    cs = res["cases"]
    assert "R1" in cs.judge["set_level"]["not_covered_rejected"]
    # the rejected reason explains nothing: the obligation of R1 is a set-level problem again (once, not twice)
    assert "R1.positive_flow.1" in cs.validation["obligations"]["not_covered_must"]
    assert cs.done_when["every_must_obligation_covered_or_explained"] is False
    assert [x for x in prompts[2].split("\n") if "R1.positive_flow.1" in x and "judge" in x] == []


def test_an_obligation_entry_takes_its_requirement_from_the_obligation_id():
    planned = {"R1.limit_above.1": "R1", "R2.positive_flow.1": "R2"}
    got = dz.parse_output(json.dumps({"cases": [], "not_covered": [
        {"requirement_id": "R2", "obligation_id": "R1.limit_above.1", "reason": "no max"},  # the id wins
        {"requirement_id": "R9", "obligation_id": "R2.positive_flow.1", "reason": "R2.positive_flow.1: no data"},
        {"requirement_id": "R1", "obligation_id": "*", "reason": "nothing on the site"},  # the whole requirement
        {"requirement_id": "R1.limit_above.1", "reason": "x"}]}), planned)
    assert [(n.requirement_id, n.obligation_id) for n in got.not_covered] == [
        ("R1", "R1.limit_above.1"), ("R2", "R2.positive_flow.1"), ("R1", "*"), ("R1", "R1.limit_above.1")]
    assert got.not_covered[0].reason == "R1.limit_above.1: no max" and got.not_covered[2].reason == "nothing on the site"
    # without the planned ids the id's own prefix names the requirement
    again = dz.parse_output(json.dumps({"cases": [], "not_covered": [
        {"requirement_id": "R2", "obligation_id": "R1.limit_above.1", "reason": "no max"}]}))
    assert again.not_covered[0].requirement_id == "R1"
    from src.qa_gen.agentic.design_checks import not_covered_key, whole_requirement_reasons
    from src.qa_gen.agentic.models import NotCovered

    assert NotCovered(requirement_id="R1", reason="x", obligation_id=" R1.a.1 ").obligation_id == "R1.a.1"
    assert NotCovered(requirement_id="R1", reason="x").obligation_id is None
    assert not_covered_key(got.not_covered[2]) == ("R1", None) and whole_requirement_reasons(got.not_covered) == {"R1"}


def test_obligation_coverage_leaves_out_the_reasons_the_judge_rejected(repo):
    from src.qa_gen.agentic.design_checks import recheck_obligations

    ev, led = _evidence(repo)
    nc = [{"requirement_id": "R1", "reason": "hard to test"}]
    case = _case("C1", covers=["R2.message_on_no_match.1", "R2.positive_flow.1"])
    base = _validate(repo, [case], ledger=led, facts=ev["facts"], obligations=ev["obligations"], not_covered=nc)
    assert "R1.positive_flow.1" in base.validation["obligations"]["explained"]
    assert "R1.positive_flow.1" not in base.validation["obligations"]["not_covered_must"]
    out = DesignerOutput.model_validate({"cases": [case], "not_covered": nc})
    brief, m = _brief(), _map()
    cs = set_from_output(out, brief, m, {}, None)
    validate_cases(cs, brief, m, repo, led, None, facts=ev["facts"], obligations=ev["obligations"], autofix=True,
                   judge={"not_covered_rejected": ["R1"]})
    assert "R1.positive_flow.1" in cs.validation["obligations"]["not_covered_must"]
    assert any(p["item"] == "R1.positive_flow.1" and not p["case"] for p in cs.validation["problems"])
    # the judge's answer of THIS round: the same result without validating again
    validate_cases(cs, brief, m, repo, led, None, facts=ev["facts"], obligations=ev["obligations"], autofix=True)
    assert "R1.positive_flow.1" not in cs.validation["obligations"]["not_covered_must"]
    cs.obligations = [o.model_dump(mode="json") for o in ev["obligations"]]  # the stage stores them on the set
    recheck_obligations(cs, {"not_covered": [{"requirement_id": "R1", "accept": False, "reason": "testable"}]})
    assert "R1.positive_flow.1" in cs.validation["obligations"]["not_covered_must"] and not cs.validation["ok"]
    recheck_obligations(cs, {"not_covered": [{"requirement_id": "R1", "accept": True}]})  # accepted again: explained
    assert "R1.positive_flow.1" not in cs.validation["obligations"]["not_covered_must"]
    assert not any(p["item"] == "R1.positive_flow.1" for p in cs.validation["problems"])


def test_obligations_the_planner_dropped_are_logged_shown_to_the_judge_and_listed_in_cases_md(repo, monkeypatch):
    from src.qa_gen.agentic import obligations as ob
    from src.qa_gen.agentic.design_stage import render_md

    real = ob.plan(_brief(), _map(), _evidence(repo)[0]["facts"], {})
    extra = ob.Obligation(id="R1.limit_above.9", requirement_id="R1", type="boundary", kind="limit_above", level="should",
                          title="above the maximum", reason="the max is 9 (not planned: past the caps)")
    monkeypatch.setattr(ob, "plan", lambda *a, **k: ob.PlanResult(list(real), [extra]))
    ev, led = _evidence(repo)
    assert [(d["id"], "past the caps" in d["reason"]) for d in ev["obligations_dropped"]] == [("R1.limit_above.9", True)]
    assert ev["stats"]["obligations_dropped"] == [{"id": "R1.limit_above.9", "reason": ev["obligations_dropped"][0]["reason"]}]
    assert len(ev["obligations"]) == len(real) and extra.id not in {o.id for o in ev["obligations"]}
    # an older caller / stub that returns a plain list: nothing is claimed about drops
    monkeypatch.setattr(ob, "plan", lambda *a, **k: list(real))
    plain, _ = _evidence(repo)
    assert plain["obligations_dropped"] == [] and "obligations_dropped" not in plain["stats"]

    cs = _validate(repo, [_case("C1", covers=["R2.message_on_no_match.1", "R2.positive_flow.1"])],
                   facts=ev["facts"], obligations=ev["obligations"])
    cs.facts, cs.obligations = [f.model_dump(mode="json") for f in ev["facts"]], [o.model_dump(mode="json") for o in ev["obligations"]]
    cs.obligations_dropped = ev["obligations_dropped"]
    payload = jz.judge_payload(cs, _brief(), _map(), repo)
    assert payload["obligations_dropped_by_planner"][0]["id"] == "R1.limit_above.9"
    cs.obligations_dropped = []
    assert "obligations_dropped_by_planner" not in jz.judge_payload(cs, _brief(), _map(), repo)
    cs.obligations_dropped = ev["obligations_dropped"]
    md = render_md(cs)
    assert "NOT planned" in md and "R1.limit_above.9" in md and "past the caps" in md and "## Summary" in md


def _approving_judge(calls):
    async def judge(cs, brief, m, repo_, prov=None, model=None, only=None):
        calls.append(list(only or []))
        return {"cases": [{"case_id": cid, "verdict": "approve", "relevance": 5, "assertions_follow_source": 5,
                           "clarity": 5, "testability": 5} for cid in only or []],
                "coverage_gaps": [], "not_judged": [], "unknown_case_ids": [], "not_covered": [], "not_covered_rejected": []}

    return judge


def test_a_run_writes_two_files_and_cases_json_holds_the_judge_data(repo, tmp_path, monkeypatch):
    calls: List[Any] = []
    good = _case("C1", covers=["R2.message_on_no_match.1", "R2.positive_flow.1"])
    res, _, run = _run_with_judges(repo, tmp_path, monkeypatch, [json.dumps({"cases": [good], "not_covered": [
        {"requirement_id": "R1", "reason": "an email is sent"}]})], _approving_judge(calls))
    assert sorted(f.name for f in run.iterdir()) == ["cases.json", "cases.md", "requirements.json", "ui_map.json"]
    assert set(res["paths"]) == {"cases_json", "cases_md"}
    data = json.loads((run / "cases.json").read_text(encoding="utf-8"))
    j = data["judge"]
    assert data["cases"][0]["review"]["status"] == "approved" and data["cases"][0]["id"] == "C1"  # cases.json as before ...
    assert j["rounds"][0]["judge"]["cases"][0]["case_id"] == "C1" and j["run_id"] == data["run_id"]  # ... plus judge.json
    assert j["final"][0]["case"] == "C1" and j["final"][0]["judge"]["verdict"] == "approve" and j["final"][0]["content_hash"]
    assert j["model"] == data["stage"]["judge_model"] and "set_key" in j and j["set_level"] == {} and j["judged"] is True
    md = (run / "cases.md").read_text(encoding="utf-8")
    for part in ("## Summary", "## Coverage", "## Test obligations (planned by code)", "## Verdicts", "## C1: case C1",
                 "Judge: approve", "Not covered: R1"):
        assert part in md, part


def test_a_rejudge_reuses_verdicts_from_cases_json_and_still_reads_an_old_judge_json(repo, tmp_path, monkeypatch):
    from src.qa_gen.agentic import design_stage as st

    calls: List[Any] = []
    good = _case("C1", covers=["R2.message_on_no_match.1", "R2.positive_flow.1"])
    other = _case("C2", reqs=("R1",), type="functional", covers=["R1.positive_flow.1"], assertions=[
        {"kind": "url_contains", "expected": "keyword=", "source": "kb", "ref": f"{T}:2-2@{C}"}])
    res, _, run = _run_with_judges(repo, tmp_path, monkeypatch, [json.dumps({"cases": [good, other]})], _approving_judge(calls))
    assert calls == [["C1", "C2"]]

    def rejudge(**kw):
        calls.clear()
        out = st.run_judge(run, repo_dir=repo.repo_dir, **kw)
        return [c.review["status"] for c in out["cases"].cases], list(calls)

    # unchanged cases keep their verdict: no judge call
    assert rejudge() == (["approved", "approved"], [])
    assert sorted(f.name for f in run.iterdir()) == ["cases.json", "cases.md", "requirements.json", "ui_map.json"]
    # --fresh judges everything again
    assert rejudge(fresh=True)[1] == [["C1", "C2"]]
    # a person edits one case: only that one is judged
    data = json.loads((run / "cases.json").read_text(encoding="utf-8"))
    data["cases"][1]["title"] = "edited by a person"
    (run / "cases.json").write_text(json.dumps(data), encoding="utf-8")
    assert rejudge() == (["approved", "approved"], [["C2"]])
    # another judge model is asked precisely because its opinion is wanted: nothing is reused
    monkeypatch.setattr(jz, "resolve_judge_model", lambda jp, jm, d: ("provZ", "modelZ"))
    assert rejudge()[1] == [["C1", "C2"]]
    # an old run folder keeps the judge data in judge.json; cases.json has none
    data = json.loads((run / "cases.json").read_text(encoding="utf-8"))
    judge = data.pop("judge")
    (run / "cases.json").write_text(json.dumps(data), encoding="utf-8")
    (run / "judge.json").write_text(json.dumps(judge), encoding="utf-8")
    assert st.load_cases(run).judge["final"][0]["case"] == "C1"
    monkeypatch.setattr(jz, "resolve_judge_model", lambda jp, jm, d: ("provQ", "modelQ"))
    assert rejudge()[1] == [["C1", "C2"]]  # another model than the one judge.json names: asked again
    # (that run wrote cases.json with its own judge data; put the old judge.json back)
    data = json.loads((run / "cases.json").read_text(encoding="utf-8"))
    data.pop("judge")
    (run / "cases.json").write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(jz, "resolve_judge_model", lambda jp, jm, d: tuple(judge["model"].split(": ", 1)))
    assert rejudge()[1] == []  # the model judge.json names: its verdicts are reused


def test_export_makes_a_csv_or_markdown_on_request_and_writes_nothing_by_default(repo, tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from src.cli import app

    good = _case("C1", covers=["R2.message_on_no_match.1", "R2.positive_flow.1"])
    _, _, run = _run_with_judges(repo, tmp_path, monkeypatch, [json.dumps({"cases": [good]})], _approving_judge([]))
    before = sorted(f.name for f in run.iterdir())
    res = CliRunner().invoke(app, ["testgen-export", "--run", str(run), "--format", "csv"])
    assert res.exit_code == 0 and res.output.startswith("id,status,title,type") and "C1,approved" in res.output
    md = CliRunner().invoke(app, ["testgen-export", "--run", str(run), "--format", "md"])
    assert md.exit_code == 0 and md.output.startswith("# Test cases: p")
    assert sorted(f.name for f in run.iterdir()) == before  # nothing written by default
    target = tmp_path / "out.csv"
    res = CliRunner().invoke(app, ["testgen-export", "--run", str(run), "--out", str(target)])
    assert res.exit_code == 0 and target.read_text(encoding="utf-8").startswith("id,status")
    assert CliRunner().invoke(app, ["testgen-export", "--run", str(run), "--format", "xml"]).exit_code == 2
    assert CliRunner().invoke(app, ["testgen-export", "--run", str(tmp_path)]).exit_code == 2
