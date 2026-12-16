"""Offline tests of test-generation stages 3-4 (Designer + Judge): the deterministic gates, the judge's reply checks and
final statuses, the designer's revision loop and the stage runner. No database, no network, no model, no git commits."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from src.qa_gen.agentic import designer as dz
from src.qa_gen.agentic import judge as jz
from src.qa_gen.agentic.context_checks import RepoAtCommit
from src.qa_gen.agentic.design_checks import (issues_for_revision, literal_fragments, load_test_data, set_from_output,
                                              validate_cases)
from src.qa_gen.agentic.design_stage import render_csv, render_md, run_design, seed_ledger
from src.qa_gen.agentic.models import (ContextBrief, DesignerOutput, JudgeOutput, Requirement, UiMap, UiPage, UiTarget)
from src.retrieval.evidence import EvidenceLedger

C = "abc1234567"
T = "app/design/frontend/V/child/Acme_Brand/templates/list.phtml"
CFG = "app/code/Acme/Brand/etc/config.xml"
ROUTES = "app/code/Acme/Brand/etc/frontend/routes.xml"

LIST_T = """<form id="brand_form" action="" method="get">
    <input id="brand_q" type="text" name="keyword" placeholder="<?php echo __('Search brand here...'); ?>"/>
    <button type="submit" title="Search" class="action search"><span><?php echo __('Search'); ?></span></button>
</form>
<?php if ($collection->count()): ?>
    <ul class="brand-list">
        <li class="item"><a class="name" href="<?= $b->getUrl() ?>"><?= $b->getName() ?></a>
            <?php if ($this->getConfig('list/show_count')) { ?><div class="count">n</div><?php } ?>
            <?php if ($this->getConfig('list/show_logo')) { ?><img class="logo" src="x"/><?php } ?>
        </li>
    </ul>
<?php else: ?>
    <div class="message warning">
        <div><?php echo __('Have no brands.') ?></div>
    </div>
<?php endif; ?>
"""
CFG_T = """<?xml version="1.0"?>
<config>
    <default>
        <brand>
            <list>
                <show_count>1</show_count>
            </list>
        </brand>
    </default>
</config>
"""
TASK = "Check the brands page: the brand search box filters brands by name and a search with no match shows the empty message."


def _w(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture()
def repo(tmp_path: Path) -> RepoAtCommit:
    from src.qa_gen.agentic import explore_checks as ec
    from src.qa_gen.agentic import themes as th
    from src.qa_gen.agentic.context_checks import _module_dirs

    _w(tmp_path, "app/code/Acme/Brand/registration.php",
       "<?php\nComponentRegistrar::register(ComponentRegistrar::MODULE, 'Acme_Brand', __DIR__);\n")
    _w(tmp_path, "app/etc/config.php", "<?php\nreturn ['modules' => [\n'Acme_Brand' => 1,\n]];\n")
    _w(tmp_path, "app/design/frontend/V/child/theme.xml", "<theme><title>c</title></theme>\n")
    _w(tmp_path, T, LIST_T)
    _w(tmp_path, CFG, CFG_T)
    th._themes.cache_clear()
    _module_dirs.cache_clear()
    ec._config_defaults.cache_clear()
    return RepoAtCommit(tmp_path, C, worktree_is_commit=True)


def _brief() -> ContextBrief:
    reqs = [
        Requirement(id="R1", text="The brand search box filters brands by name.", task_quote="the brand search box filters brands by name",
                    pages=["/brands"], code=[f"{T}:1-3@{C}"]),
        Requirement(id="R2", text="A search with no match shows the empty message.", task_quote="a search with no match shows the empty message",
                    pages=["/brands"], code=[f"{T}:12-14@{C}"]),
    ]
    return ContextBrief(run_id="r", project="p", mode="task", task=TASK, url="https://shop.test/brands",
                        kb={"theme": "V/child", "commit": C, "snapshot": 1}, stage={}, requirements=reqs, candidate_urls=["/brands"])


def _map() -> UiMap:
    targets = [
        UiTarget(id="T1", requirement_ids=["R1"], page="/brands", kind="field", locator="page.locator('#brand_q')",
                 locator_basis="kb_selector", code=[f"{T}:2-2@{C}"]),
        UiTarget(id="T2", requirement_ids=["R1"], page="/brands", kind="button", locator="page.locator('#brand_form').getByRole('button', { name: 'Search' })",
                 alternatives=["page.locator('button.action.search')"], locator_basis="semantic", code=[f"{T}:3-3@{C}"]),
        UiTarget(id="T3", requirement_ids=["R2"], page="/brands", kind="message", locator="page.locator('div.message.warning')",
                 locator_basis="css", code=[f"{T}:13-13@{C}"]),
        UiTarget(id="T4", requirement_ids=["R1"], page="/brands", kind="element", locator="page.locator('ul.brand-list div.count')",
                 locator_basis="css", code=[f"{T}:8-8@{C}"]),
        UiTarget(id="T5", requirement_ids=["R1"], page="/brands", kind="element", locator="page.locator('img.logo')",
                 locator_basis="css", code=[f"{T}:9-9@{C}"]),
        UiTarget(id="T6", requirement_ids=["R1"], page="/brand/result", kind="list", locator="page.locator('ul.brand-list')",
                 locator_basis="css", code=[f"{T}:6-6@{C}"]),
    ]
    return UiMap(run_id="r", project="p", kb={"commit": C}, stage={}, targets=targets,
                 pages=[UiPage(path="/brands", how_to_reach=["open /brands"]), UiPage(path="/brand/result")],
                 validation={
                     "config_dependent": [{"target": "T4", "conditions": ["if $this->getConfig('list/show_count')"]},
                                          {"target": "T5", "conditions": ["if $this->getConfig('list/show_logo')"]}],
                     "pages_behind_a_setting": [{"page": "/brand/result", "conditions": ["if getStoreConfig('brand/result/on')"],
                                                 "defaults": [{"setting": "brand/result/on", "default": None}],
                                                 "default_takes_this_branch": False}],
                 })


def _ledger(brief: ContextBrief, m: UiMap) -> EvidenceLedger:
    led = EvidenceLedger()
    seed_ledger(led, brief, m)
    return led


def _case(cid="C1", reqs=("R2",), steps=None, assertions=None, **kw):
    return {"id": cid, "title": f"case {cid}", "type": kw.pop("type", "negative"), "requirement_ids": list(reqs),
            "steps": steps if steps is not None else [{"action": "goto", "url": "/brands"},
                                                       {"action": "fill", "target": "T1", "data": "zzqxwv"},
                                                       {"action": "click", "target": "T2"}],
            "assertions": assertions if assertions is not None else [
                {"kind": "text_contains", "target": "T3", "expected": "Have no brands.", "source": "kb", "ref": f"{T}:14-14@{C}"}],
            **kw}


def _gate(repo, cases, not_covered=(), test_data=None, ledger=None):
    brief, m = _brief(), _map()
    out = DesignerOutput.model_validate({"cases": cases, "not_covered": list(not_covered)})
    cs = set_from_output(out, brief, m, {}, test_data)
    return validate_cases(cs, brief, m, repo, ledger if ledger is not None else _ledger(brief, m), test_data)


def _codes(cs, skip=("duplicate_case",)):
    """Problems as (case, item, code); cases built from the same default steps are duplicates, skipped unless asked."""
    return sorted((p["case"], p["item"], p["code"]) for p in cs.validation["problems"] if p["code"] not in skip)


# ----------------------------------------------------------------------------------------------------------------------
# assertions: sources and literal values
# ----------------------------------------------------------------------------------------------------------------------
def test_expected_values_must_be_written_in_their_cited_code_or_task_quote(repo):
    cs = _gate(repo, [
        _case("C1"),  # right: the message is on the cited line
        _case("C2", assertions=[{"kind": "text_contains", "target": "T3", "expected": "No brands found", "source": "kb", "ref": f"{T}:14-14@{C}"}]),
        _case("C3", assertions=[{"kind": "visible", "target": "T3", "source": "observed", "ref": "live site, 2026-12-09"}]),
        # C4: a behaviour (visible) assertion with an explicit source:"task" whose ref merely describes the check
        # instead of quoting the task - there is no literal to quote for a behaviour kind, so this passes.
        _case("C4", assertions=[{"kind": "visible", "target": "T3", "source": "task", "ref": "shows a friendly empty message"}]),
        _case("C5", reqs=("R1",), assertions=[{"kind": "url_contains", "expected": "keyword=", "source": "task", "ref": "filters brands by name"}]),
        _case("C6", reqs=("R1",), assertions=[{"kind": "url_contains", "expected": "keyword=", "source": "kb", "ref": f"{T}:2-2@{C}"}]),
        _case("C7", assertions=[{"kind": "visible", "target": "T3", "source": "kb", "ref": f"{T}:1-99@{C}"}]),
    ])
    assert _codes(cs) == [("C2", "A1", "literal_not_in_source"), ("C3", "A1", "source_not_task_or_kb"),
                          ("C5", "A1", "literal_not_in_source"), ("C7", "A1", "citation_invalid")]
    c1 = cs.cases[0]
    assert c1.steps[1].locator == "page.locator('#brand_q')" and c1.trace.ui_target_ids == ["T1", "T2", "T3"]
    assert c1.trace.kb_citations == [f"{T}:14-14@{C}"] and c1.expected[0].startswith("A1: ")
    assert literal_fragments("Search results for: '{{data.term}}'", "text_contains") == ["Search results for:"]
    assert literal_fragments("/catalogsearch/result/?q=", "url_contains") == ["catalogsearch/result/?q"]


def test_a_citation_next_to_the_value_moves_to_the_line_that_holds_it(repo):
    led = _ledger(_brief(), _map())  # stage 1 read lines 12-14
    cs = _gate(repo, [_case("C1", assertions=[{"kind": "text_contains", "target": "T3", "expected": "Have no brands.",
                                                 "source": "kb", "ref": f"{T}:12-12@{C}"}])], ledger=led)
    assert not cs.validation["problems"]
    assert cs.cases[0].assertions[0].ref == f"{T}:12-14@{C}"
    far = _gate(repo, [_case("C1", assertions=[{"kind": "text_contains", "target": "T3", "expected": "Have no brands.",
                                                  "source": "kb", "ref": f"{T}:2-2@{C}"}])], ledger=led)
    assert _codes(far) == [("C1", "A1", "literal_not_in_source")]
    assert [w["code"] for w in cs.validation["warnings"]].count("citation_widened") == 1


def test_a_value_not_read_in_this_run_is_not_accepted(repo):
    led = EvidenceLedger()  # nothing read
    cs = _gate(repo, [_case("C1")], ledger=led)
    assert _codes(cs) == [("C1", "A1", "citation_invalid")]
    assert "not_retrieved" in cs.validation["problems"][0]["detail"]


def test_derived_values_need_a_formula_cited_inputs_and_a_cited_rule(repo):
    good = {"kind": "text_contains", "target": "T3", "source": "kb", "ref": f"{T}:13-13@{C}",
            "derived": {"formula": "round(subtotal * (1 - pct / 100), 2)",
                        "inputs": [{"name": "pct", "value": 1, "source": "kb", "ref": f"{CFG}:6-6@{C}"},
                                   {"name": "subtotal", "data": "subtotal"}], "rule_ref": f"{T}:8-8@{C}"}}
    bad = {**good, "derived": {"formula": "__import__('os').system('x') + pct", "inputs": [{"name": "pct", "value": 7, "source": "kb", "ref": f"{CFG}:6-6@{C}"}],
                               "rule_ref": "nowhere"}}
    led = _ledger(_brief(), _map())
    led.add_citation_string(f"{CFG}:1-11@{C}", origin="read_source")
    cs = _gate(repo, [_case("C1", assertions=[good]), _case("C2", assertions=[bad])], test_data={"data": {"subtotal": 50}, "secrets": []}, ledger=led)
    assert _codes(cs) == [("C2", "A1", "derived_invalid")]
    detail = cs.validation["problems"][0]["detail"]
    assert "may call only" in detail and "rule_ref" in detail and "pct=7" in detail


# ----------------------------------------------------------------------------------------------------------------------
# steps, targets, pages, data
# ----------------------------------------------------------------------------------------------------------------------
def test_steps_must_use_map_targets_known_pages_and_no_fixed_waits(repo):
    cs = _gate(repo, [_case("C1", steps=[
        {"action": "goto", "url": "/shop-by-brand"},
        {"action": "goto", "url": "https://evil.test/brands"},
        {"action": "wait", "data": "3 seconds"},
        {"action": "click", "note": "then waitForTimeout(2000)", "target": "T2"},
        {"action": "click", "target": "the search button"},
        {"action": "fill", "target": "page.locator('#nope')", "data": "x"},
        {"action": "fill", "target": "page.locator('input[name=\"keyword\"]')", "data": "abc"},
        {"action": "fill", "target": "T1"},
        {"action": "teleport", "target": "T1"},
        {"action": "goto"},
        {"action": "click", "target": "T2"},
    ])])
    assert _codes(cs) == [("C1", "step 1", "page_not_in_map"), ("C1", "step 10", "goto_without_url"),
                          ("C1", "step 2", "page_not_in_map"), ("C1", "step 3", "fixed_wait"), ("C1", "step 4", "fixed_wait"),
                          ("C1", "step 6", "target_not_found"), ("C1", "step 7", "target_not_found"),
                          ("C1", "step 8", "data_missing"), ("C1", "step 9", "bad_action")]
    # selector code is refused whatever it matches; the element is named in words (step 5 is accepted)
    assert cs.cases[0].steps[4].locator is None
    assert "T2" in cs.validation["resolve_live"]


def test_test_data_names_secret_names_and_generated_values(repo, tmp_path):
    f = tmp_path / "data.yaml"
    f.write_text("data:\n  term: filter\nsecrets:\n  admin_pass: hunter2-not-shown\n", encoding="utf-8")
    td = load_test_data(f)
    assert td["data"] == {"term": "filter"} and td["secrets"] == ["admin_pass"] and "hunter2" not in json.dumps(td)
    cs = _gate(repo, [_case("C1", steps=[
        {"action": "goto", "url": "/brands"},
        {"action": "fill", "target": "T1", "data": "{{data.term}}"},
        {"action": "fill", "target": "T1", "data": "filter"},
        {"action": "fill", "target": "T1", "data": "{{secret.admin_pass}}"},
        {"action": "fill", "target": "T1", "data": "zzqxwv"},
        {"action": "fill", "target": "T1", "data": "{{data.nope}} {{secret.other}}"},
        {"action": "press", "target": "T1", "data": "Enter"},
    ])], test_data=td)
    # unknown_data_name is now auto-fixed (warning, not problem): {{data.nope}} → {{unique}}
    # unknown_secret_name is still a problem (secrets cannot be invented)
    assert _codes(cs) == [("C1", "step 6", "unknown_secret_name")]
    # Step 6 has both {{unique}} (auto-replaced from {{data.nope}}) and {{secret.other}};
    # "secret" wins when both kinds are present.
    assert [s.data_source for s in cs.cases[0].steps[1:6]] == ["user", "user", "secret", "generated", "secret"]
    assert cs.cases[0].data_generated == ["zzqxwv"] and cs.validation["data_generated"] == ["zzqxwv"]
    assert "hunter2" not in json.dumps(cs.model_dump(mode="json"))


def test_admin_settings_need_a_precondition_or_are_marked_when_on_by_default(repo):
    cs = _gate(repo, [
        _case("C1", reqs=("R1",), assertions=[{"kind": "visible", "target": "T4", "source": "kb", "ref": f"{T}:8-8@{C}"}]),
        _case("C2", reqs=("R1",), assertions=[{"kind": "visible", "target": "T5", "source": "kb", "ref": f"{T}:9-9@{C}"}]),
        _case("C3", reqs=("R1",), preconditions=["Admin: brand/list/show_logo = 1"],
              assertions=[{"kind": "visible", "target": "T5", "source": "kb", "ref": f"{T}:9-9@{C}"}]),
        _case("C4", reqs=("R1",), steps=[{"action": "goto", "url": "/brand/result"}],
              assertions=[{"kind": "count", "target": "T6", "expected": 1, "count_op": "gte", "source": "kb", "ref": f"{T}:6-6@{C}"}]),
    ])
    assert _codes(cs) == [("C2", "A1", "setting_precondition_missing"), ("C4", "step 1", "setting_precondition_missing")]
    pre = cs.cases[0].preconditions  # on by default (config.xml): code adds the precondition with its citation
    assert len(pre) == 1 and "brand/list/show_count = 1" in pre[0] and f"{CFG}:6@" in pre[0]
    assert not cs.cases[2].review["gate_problems"]


def test_coverage_duplicates_writes_and_cases_that_check_nothing(repo):
    cs = _gate(repo, [
        _case("C1"),
        _case("C2"),  # same steps and checks
        _case("C1", reqs=("R9",), type="smoke"),  # duplicate id, unknown requirement, unknown type
        _case("C4", assertions=[], writes_data=True),
        _case("C5", assertions=[], needs_clarification="What should an empty keyword do?"),
        _case("C6", reqs=(), assertions=[{"kind": "count", "target": "T3", "expected": "many", "source": "kb", "ref": f"{T}:13-13@{C}"},
                                         {"kind": "glows", "target": "T3", "source": "kb", "ref": f"{T}:13-13@{C}"}]),
    ])
    ids = [c.id for c in cs.cases]
    assert ids == ["C1", "C2", "C1-2", "C4", "C5", "C6"]
    assert _codes(cs, skip=()) == [("C1-2", "case", "bad_type"), ("C1-2", "case", "duplicate_case"), ("C1-2", "case", "no_requirement"),
                          ("C1-2", "case", "unknown_requirement_ids"), ("C2", "case", "duplicate_case"),
                          ("C4", "case", "nothing_checked"), ("C4", "case", "writes_without_cleanup"),
                          ("C6", "A1", "assertion_incomplete"), ("C6", "A2", "bad_assertion_kind"), ("C6", "case", "no_requirement")]
    assert cs.cases[4].automatable is False
    assert cs.validation["requirements_not_covered"] == ["R1"] and not cs.validation["ok"]
    assert _gate(repo, [_case("C1")], not_covered=[{"requirement_id": "R1", "reason": "manual"}]).validation["ok"]
    issues = issues_for_revision(cs)
    assert any(i.startswith("R1: no case") for i in issues) and any("C2 case: same steps" in i for i in issues)


# ----------------------------------------------------------------------------------------------------------------------
# judge
# ----------------------------------------------------------------------------------------------------------------------
def test_judge_sees_the_cited_lines_and_its_reply_is_checked(repo):
    cs = _gate(repo, [_case("C1"), _case("C2", reqs=("R1",), assertions=[
        {"kind": "url_contains", "expected": "keyword=", "source": "kb", "ref": f"{T}:2-2@{C}"}]), _case("C3", assertions=[])])
    payload = jz.judge_payload(cs, _brief(), _map(), repo)
    assert "Have no brands." in payload["cited_code"][f"{T}:14-14@{C}"] and payload["cited_code"][f"{T}:14-14@{C}"].startswith("14: ")
    assert [t["id"] for t in payload["ui_targets"]] == ["T1", "T2", "T3"]
    assert payload["cases"][2]["already_found_by_code"] == ["case: no assertion and no needs_clarification question"]
    reply = JudgeOutput.model_validate({"cases": [
        {"case_id": "C1", "relevance": 5, "assertions_follow_source": 5, "clarity": 9, "testability": 4, "verdict": "APPROVE"},
        {"case_id": "C2", "relevance": 5, "assertions_follow_source": 2, "clarity": 5, "testability": 5, "verdict": "approve"},
        {"case_id": "C9", "relevance": 5, "verdict": "approve"}],
        "coverage_gaps": [{"requirement_id": "R1", "missing": "no positive search"}, {"requirement_id": "R7", "missing": "x"}]})
    checked = jz.check_judge(reply, cs)
    v = {c["case_id"]: c for c in checked["cases"]}
    assert v["C1"]["verdict"] == "approve" and v["C1"]["clarity"] == 5
    assert v["C2"]["verdict"] == "revise"  # a score below 3 cannot approve
    assert checked["not_judged"] == ["C3"] and checked["unknown_case_ids"] == ["C9"] and len(checked["coverage_gaps"]) == 1
    jz.finalize(cs, checked)
    assert [c.review["status"] for c in cs.cases] == ["approved", "revise", "rejected_by_checks"]
    assert cs.coverage == {"R1": [], "R2": ["C1"]}
    issues = issues_for_revision(cs, checked)
    assert any(i.startswith("C2 (judge: revise)") for i in issues) and any("coverage gap" in i for i in issues)
    md, csv_text = render_md(cs), render_csv(cs)
    assert "## C1: case C1" in md and "**approved**" in md and csv_text.splitlines()[0].startswith("id,status,title")


# ----------------------------------------------------------------------------------------------------------------------
# designer loop and stage runner
# ----------------------------------------------------------------------------------------------------------------------
def test_designer_repairs_json_and_revises_at_most_twice(monkeypatch):
    good = json.dumps({"cases": [_case("C1")]})
    replies = iter(["not json", good, good, good, good])
    prompts = []

    async def turn(text):
        prompts.append(text)
        return next(replies)

    async def fake_run(agent, flow):
        return await flow(turn)

    monkeypatch.setattr(dz, "build_designer", lambda *a, **k: object())
    monkeypatch.setattr(dz, "_run", fake_run)
    rounds = []

    async def evaluate(out, rnd):
        rounds.append(rnd)
        return f"set{rnd}", [f"problem in round {rnd}"]

    res, info = dz.design("p", _brief(), _map(), {}, evaluate)
    assert res == "set3" and rounds == [1, 2, 3]  # first design + 2 revisions (QA_DESIGN_ROUNDS default 2)
    assert "STAGE 2 OUTPUT" in prompts[0] and "USER TEST DATA" in prompts[0]
    assert "problem in round 1" in prompts[2] and "problem in round 2" in prompts[3] and len(prompts) == 4


def test_stage_runner_writes_exactly_cases_json_and_cases_md(repo, tmp_path, monkeypatch):
    run = tmp_path / "run"
    run.mkdir()
    (run / "requirements.json").write_text(json.dumps(_brief().model_dump(mode="json")), encoding="utf-8")
    (run / "ui_map.json").write_text(json.dumps(_map().model_dump(mode="json")), encoding="utf-8")

    def fake_design(project, brief, m, test_data, evaluate, *a, **k):
        # code now plans obligations: R2's main flow is its empty-message check, so the one case covers both (2026-12-10)
        case = _case("C1", covers=["R2.positive_flow.1", "R2.message_on_no_match.1"])
        out = DesignerOutput.model_validate({"cases": [case], "not_covered": [{"requirement_id": "R1", "reason": "x"}]})
        res = asyncio.run(evaluate(out, 1))
        return res[0], {"rounds": [{"round": 1, "issues": res[1]}], "kb_calls": [], "seconds": 1.0}

    monkeypatch.setattr(dz, "design", fake_design)
    monkeypatch.setattr("src.qa_gen.agentic.design_stage.RepoAtCommit", lambda d, c: repo)
    res = run_design(run, use_judge=False, repo_dir=repo.repo_dir)
    data = json.loads((run / "cases.json").read_text(encoding="utf-8"))
    assert set(res["paths"]) == {"cases_json", "cases_md"}
    assert sorted(f.name for f in run.iterdir()) == ["cases.json", "cases.md", "requirements.json", "ui_map.json"]
    assert data["stage"]["n"] == 3 and data["cases"][0]["review"]["status"] == "not_judged"
    assert data["validation"]["ok"] and data["done_when"]["every_case_passes_the_code_gates"]
    assert (run / "cases.md").read_text(encoding="utf-8").startswith("# Test cases: p")
    assert data["judge"]["rounds"][0]["judge"] is None and data["judge"]["final"][0]["case"] == "C1"


# ----------------------------------------------------------------------------------------------------------------------
# fixes from the review of 2026-12-10
# ----------------------------------------------------------------------------------------------------------------------
def test_secret_values_never_become_names(tmp_path):
    for body, names in (("secrets:\n  admin_pass: hunter2\n", ["admin_pass"]),
                        ("secrets:\n  - admin_pass: hunter2\n  - api_key\n", ["admin_pass", "api_key"]),
                        ("secrets:\n  - {name: admin_pass, value: hunter2}\n", ["admin_pass"])):
        f = tmp_path / "td.yaml"
        f.write_text(body, encoding="utf-8")
        td = load_test_data(f)
        assert td["secrets"] == names and "hunter2" not in json.dumps(td)
    f.write_text("secrets: admin_pass\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_test_data(f)


def test_gate_holes_found_by_the_review_are_closed(repo):
    rule = {"formula": "n", "inputs": [{"name": "n", "value": 1, "source": "kb", "ref": f"{CFG}:6-6@{C}"}],
            "rule_ref": f"{T}:8-8@{C}"}
    cs = _gate(repo, [
        _case("C1", assertions=[{"kind": "text_contains", "target": "T3", "expected": "Free shipping!", "derived": rule,
                                 "source": "kb", "ref": f"{T}:14-14@{C}"}]),
        _case("C2", steps=[{"action": "goto", "url": "/brands"}, {"action": "wait_for", "data": "3000"},
                           {"action": "wait_for", "data": "5s"}, {"action": "wait_for"},
                           {"action": "press", "target": "page.locator('#made-up')", "data": "Enter"},
                           {"action": "wait_for", "locator": "page.locator('#made-up')"}]),
        _case("C3", reqs=("R1",), steps=[{"action": "goto", "url": "https://shop.test.evil.com/brands"},
                                         {"action": "goto", "url": "https://shop.test@evil.com/brands"},
                                         {"action": "goto", "url": "https://shop.test/brands/"}],
              assertions=[{"kind": "url_contains", "expected": "keyword=", "source": "kb", "ref": f"{T}:2-2@{C}"}]),
        _case("C4", reqs=("R1",), preconditions=["A guest session is open"], steps=[{"action": "goto", "url": "/brand/result"}],
              assertions=[{"kind": "url_contains", "expected": "keyword=", "source": "kb", "ref": f"{T}:2-2@{C}"}]),
        _case("C5", writes_data=True, steps=[{"action": "goto", "url": "/brands"},
                                             {"action": "fill", "target": "T1", "data": "{{data.unique_email}}"},
                                             {"action": "click", "target": "T2"}]),
    ], test_data={"data": {"unique_email": "a@b.c"}, "secrets": []})
    codes = _codes(cs)
    assert cs.cases[0].assertions[0].expected is None  # the formula is the value: the made-up text is dropped
    assert ("C2", "step 2", "fixed_wait") in codes and ("C2", "step 3", "fixed_wait") in codes
    assert ("C2", "step 4", "step_without_target") in codes
    assert ("C2", "step 5", "target_not_found") in codes and ("C2", "step 6", "target_not_found") in codes
    assert ("C3", "step 1", "page_not_in_map") in codes and ("C3", "step 2", "page_not_in_map") in codes
    assert ("C3", "step 3", "page_not_in_map") not in codes  # a trailing slash is the same page
    assert ("C4", "step 1", "setting_precondition_missing") in codes  # "session" does not name brand/result/on
    assert ("C5", "case", "writes_without_cleanup") in codes  # {{data.unique_email}} is a fixed value


def test_literals_match_like_the_page_shows_them(repo):
    from src.qa_gen.agentic.design_checks import has_value, task_span
    from src.qa_gen.agentic.context_checks import quote_in_task

    assert has_value("__('You don\\'t have any brands &amp; logos.')", "You don't have any brands & logos")
    assert not has_value("Free shipping over $50", "$5") and has_value("Free shipping over $50.", "$50")
    assert not has_value("1500 items", "50") and has_value("min 3 chars", "3")
    assert quote_in_task("Нет брендов", "Показать сообщение Нет брендов")
    assert task_span("over 50", "Orders over €50! get free") == "over €50!"  # the punctuation after the last word is kept
    assert task_span('message "You have no items in your cart."', 'shows the message "You have no items in your cart." then') \
        == 'message "You have no items in your cart."'  # so an expected value ending in a full stop is found
    cs = _gate(repo, [_case("C1", reqs=("R1",), assertions=[
        {"kind": "text_contains", "target": "T3", "expected": "filters brands by name!", "source": "task",
         "ref": "the brand search box filters brands by name!"}])])
    assert ("C1", "A1", "literal_not_in_source") in _codes(cs)  # checked against the task text, not the model's copy


def test_model_scalars_become_text_instead_of_failing_the_reply():
    out = dz.parse_output(json.dumps({"cases": [{"id": 1, "title": "t", "requirement_ids": ["R1"], "needs_clarification": False,
                                                 "steps": [{"action": "fill", "target": "T1", "data": 10}],
                                                 "assertions": [{"id": 1, "kind": "visible", "target": "T3", "ref": None,
                                                                 "source": None}]}]}))
    c = out.cases[0]
    assert c.id == "1" and c.steps[0].data == "10" and c.needs_clarification is None and c.assertions[0].ref == ""


def test_judge_verdict_rules_payload_and_not_covered(repo):
    cs = _gate(repo, [_case("C1"), _case("C2", reqs=("R1",), assertions=[
        {"kind": "count", "target": "T6", "expected": 1, "count_op": "gte", "source": "kb", "ref": f"`{T}:1-14@{C}`"}],
        preconditions=["Admin setting brand/result/on = 1"])], not_covered=[{"requirement_id": "R1", "reason": "too hard"}])
    payload = jz.judge_payload(cs, _brief(), _map(), repo)
    assert any(k.startswith("`") for k in payload["cited_code"])  # backticked refs still get their lines
    long = jz.excerpt(f"{T}:1-14@{C}", repo, ["Have no brands."])
    assert "14: " in long
    reply = JudgeOutput.model_validate({"cases": [
        {"case_id": "C1", "relevance": 5, "assertions_follow_source": 5, "clarity": 5, "testability": 5, "verdict": "approve",
         "bad_assertions": [{"id": "A1", "reason": "x"}]},
        {"case_id": "C2", "relevance": 5, "assertions_follow_source": 5, "clarity": 5, "testability": 5, "verdict": "approve",
         "priority_ok": False}],
        "not_covered": [{"requirement_id": "R1", "accept": False, "reason": "a search box is testable"}]})
    checked = jz.check_judge(reply, cs)
    assert [c["verdict"] for c in checked["cases"]] == ["revise", "revise"]
    assert checked["not_covered_rejected"] == ["R1"]
    assert any("not accepted" in i for i in issues_for_revision(cs, checked))


def test_judge_model_differs_from_the_designers_when_one_is_listed():
    class Llm:
        models = ["big", "mid", "tiny"]
        fast_model = "tiny"

    class Reg:
        def _get_spec(self, p):
            return type("S", (), {"llm": Llm})

        def resolve_llm_model(self, provider_name=None, model_name=None, fast=False):
            return provider_name, model_name or "big"

    assert jz.resolve_judge_model(None, None, ("nv", "big"), Reg()) == ("nv", "mid")
    assert jz.resolve_judge_model(None, None, ("nv", "mid"), Reg()) == ("nv", "big")
    assert jz.resolve_judge_model("nv", "x", ("nv", "big"), Reg()) == ("nv", "x")


def test_a_failed_judge_keeps_earlier_verdicts_and_the_best_round(repo, tmp_path, monkeypatch):
    from src.qa_gen.agentic import design_stage as st

    run = tmp_path / "run"
    run.mkdir()
    (run / "requirements.json").write_text(json.dumps(_brief().model_dump(mode="json")), encoding="utf-8")
    (run / "ui_map.json").write_text(json.dumps(_map().model_dump(mode="json")), encoding="utf-8")
    calls = []

    async def fake_judge(cs, *a, **k):
        calls.append(len(calls))
        if len(calls) == 1:
            return {"cases": [{"case_id": "C1", "verdict": "approve"}, {"case_id": "C2", "verdict": "revise"}],
                    "coverage_gaps": [], "not_judged": [], "not_covered": [], "not_covered_rejected": []}
        return {"error": "rate limited", "errors": []}

    def fake_design(project, brief, m, test_data, evaluate, *a, **k):
        c2 = _case("C2", reqs=("R1",), assertions=[{"kind": "url_contains", "expected": "keyword=", "source": "kb",
                                                    "ref": f"{T}:2-2@{C}"}])
        out = DesignerOutput.model_validate({"cases": [_case("C1"), c2]})
        asyncio.run(evaluate(out, 1))
        c2["title"] = "changed"
        res = asyncio.run(evaluate(DesignerOutput.model_validate({"cases": [_case("C1"), c2]}), 2))
        return res[0], {"rounds": [], "kb_calls": [], "seconds": 1.0}

    monkeypatch.setattr(dz, "design", fake_design)
    monkeypatch.setattr(jz, "judge_async", fake_judge)
    monkeypatch.setattr("src.qa_gen.agentic.design_stage.RepoAtCommit", lambda d, c: repo)
    res = st.run_design(run, repo_dir=repo.repo_dir)
    status = {c.id: c.review["status"] for c in res["cases"].cases}
    assert len(calls) == 3  # round 1, round 2 and its retry
    assert status["C1"] == "approved"  # unchanged since round 1: its verdict is carried forward


def test_values_the_case_entered_need_no_source_but_the_text_around_them_does(repo):
    from src.qa_gen.agentic.design_checks import _rest_after_own, case_values
    from src.qa_gen.agentic.models import TestCase

    tc = TestCase.model_validate({"id": "C9", "title": "t", "setup": ["{'action': 'goto', 'url': '/brands?keyword=test'}"],
                                  "steps": [{"action": "goto", "url": "/brands?char=0-9&keyword=a%20b"},
                                            {"action": "fill", "target": "T1", "data": "{{data.term}}"},
                                            {"action": "fill", "target": "T1", "data": "{{secret.pw}}", "data_source": "secret"},
                                            {"action": "click", "locator": "page.locator('ul').getByRole('link', { name: 'A', exact: true })"},
                                            {"action": "click", "locator": "page.getByText('Reset')"}]})
    assert case_values(tc, {"term": "Ford"}) == ["0-9", "a b", "Ford", "A", "Reset", "test"]
    assert _rest_after_own("char=A", ["A"], "url_contains") == ["char"]
    assert _rest_after_own("Have a look", ["A"], "text_contains") is None  # one letter: only in its own case
    assert _rest_after_own("Results for 'zzqxwv'", ["zzqxwv"], "text_contains") == ["Results for"]
    assert _rest_after_own("zzqxwvx", ["zzqxwv"], "text_contains") is None  # whole tokens only

    led = _ledger(_brief(), _map())
    led.add_citation_string(f"{T}:1-14@{C}", origin="test")  # the designer read the whole template
    cs = _gate(repo, [
        # typed term + `keyword` four lines below the cited line (S5 live: form line cited for name="keyword")
        _case("C1", reqs=("R1",), assertions=[{"kind": "url_contains", "expected": "keyword=zzqxwv", "source": "kb",
                                               "ref": f"{T}:6-6@{C}"}]),
        # the typed term does not excuse code text that is not there
        _case("C2", reqs=("R1",), type="functional", assertions=[
            {"kind": "text_contains", "target": "T3", "expected": "Results for 'zzqxwv'", "source": "kb", "ref": f"{T}:2-2@{C}"}]),
        # a value the case did not enter is still a literal that needs a source
        _case("C3", reqs=("R1",), type="boundary", steps=[{"action": "goto", "url": "/brands"},
                                                         {"action": "fill", "target": "T1", "data": "abc"}, {"action": "click", "target": "T2"}],
              assertions=[{"kind": "url_contains", "expected": "keyword=zzqxwv", "source": "kb", "ref": f"{T}:2-2@{C}"}]),
        # more than DESIGN_WIDEN_LINES away: not moved
        _case("C4", reqs=("R2",), type="boundary", steps=[{"action": "goto", "url": "/brands"}],
              assertions=[{"kind": "text_contains", "target": "T3", "expected": "Have no brands.", "source": "kb", "ref": f"{T}:1-1@{C}"}]),
    ], ledger=led)
    assert _codes(cs) == [("C2", "A1", "literal_not_in_source"), ("C3", "A1", "literal_not_in_source"),
                          ("C4", "A1", "literal_not_in_source")]
    assert cs.cases[0].assertions[0].ref == f"{T}:2-6@{C}"  # moved 4 lines (more than stage 1's 3) to `name="keyword"`
    warned = {(w["case"], w["code"]) for w in cs.validation["warnings"]}
    assert {("C1", "value_from_case_data"), ("C1", "citation_widened"), ("C2", "value_from_case_data")} <= warned
    payload = jz.judge_payload(cs, _brief(), _map(), repo)
    told = {c["id"]: c["values_the_case_entered_itself"] for c in payload["cases"]}
    assert told["C1"] and "zzqxwv" in told["C1"][0] and not told["C3"]


# ----------------------------------------------------------------------------------------------------------------------
# live probe: a target the live page hides on load needs an opening step first
# ----------------------------------------------------------------------------------------------------------------------
def _hidden_map(monkeypatch):
    orig = _map

    def hidden():
        m = orig()
        for t in m.targets:
            if t.id == "T1":
                t.live = {"count": 1, "visible": False, "hidden_by": "visibility:hidden", "reveal": {"label": "search icon"}}
        return m
    monkeypatch.setattr(__import__(__name__, fromlist=["x"]), "_map", hidden)


def test_hidden_on_load_target_needs_an_opening_click_first(repo, monkeypatch):
    _hidden_map(monkeypatch)
    cs = _gate(repo, [
        _case("C1", steps=[{"action": "goto", "url": "/brands"}, {"action": "wait_for", "target": "T1"}]),
        _case("C2", steps=[{"action": "goto", "url": "/brands"}, {"action": "click", "target": "T2"},
                           {"action": "wait_for", "target": "T1"}]),
        _case("C3", steps=[{"action": "goto", "url": "/brands"}], assertions=[
            {"kind": "visible", "target": "T1", "source": "task", "ref": "filters brands by name"}]),
    ])
    # the probe's view of a page is a hint only (the executor drives a real browser): a warning, not a rejection
    assert not [p for p in cs.validation["problems"] if p["code"] == "hidden_on_load"]
    hits = [(p["case"], p["item"]) for p in cs.validation["warnings"] if p["code"] == "hidden_on_load"]
    assert ("C1", "step 2") in hits  # waits for the hidden target straight after loading the page
    assert not [h for h in hits if h[0] == "C2"]  # a click came first
    assert ("C3", "A1") in hits  # a visibility assertion with no opening step


def test_hidden_on_load_target_with_a_verified_opener_is_a_rejection_not_a_hint(repo, monkeypatch):
    orig = _map

    def hidden():
        m = orig()
        for t in m.targets:
            if t.id == "T1":
                t.live = {"count": 1, "visible": False, "hidden_by": "visibility:hidden",
                          "reveal": {"label": "search icon", "click": "button.s", "verified": True}}
        return m
    monkeypatch.setattr(__import__(__name__, fromlist=["x"]), "_map", hidden)
    cs = _gate(repo, [
        _case("C1", steps=[{"action": "goto", "url": "/brands"}, {"action": "wait_for", "target": "T1"}]),
        _case("C2", steps=[{"action": "goto", "url": "/brands"}, {"action": "click", "target": "T2"}, {"action": "wait_for", "target": "T1"}]),
    ])
    hits = [(p["case"], p["item"]) for p in cs.validation["problems"] if p["code"] == "hidden_on_load"]
    assert hits == [("C1", "step 2")] and "search icon" in [p for p in cs.validation["problems"] if p["code"] == "hidden_on_load"][0]["detail"]


def test_a_native_hidden_input_needs_no_opening_click(repo, monkeypatch):
    """Seen on a real site, any task: a `type="hidden"` field (CSRF token, product id, ...) is invisible by design on
    every load. No click ever reveals it, so asserting it exists must not be rejected as hidden_on_load."""
    orig = _map

    def hidden():
        m = orig()
        for t in m.targets:
            if t.id == "T1":
                t.kind, t.constraints = "field", {"type": "hidden"}
                t.live = {"count": 1, "visible": False, "hidden_by": "display:none on <input>"}
        return m
    monkeypatch.setattr(__import__(__name__, fromlist=["x"]), "_map", hidden)
    cs = _gate(repo, [
        _case("C1", steps=[{"action": "goto", "url": "/brands"}], assertions=[
            {"kind": "count", "target": "T1", "count_op": "gte", "expected": 1, "source": "task", "ref": "hidden field"}]),
    ])
    assert not [p for p in cs.validation["warnings"] if p["code"] == "hidden_on_load"]


def test_empty_state_targets_are_flagged_on_any_site_and_locatorless_ones_hidden():
    from src.qa_gen.agentic.designer import map_for_prompt
    from src.qa_gen.agentic.models import UiMap, UiTarget

    def t(i, loc, name=""):
        return UiTarget(id=i, page="/x", kind="element", name=name, locator=loc, code=["a.py:1-2@abc"])

    m = UiMap.model_construct(targets=[t("T1", "page.locator('.no-results')"), t("T2", "page.locator('#list-empty')"),
                                       t("T3", "page.locator('.minicart-wrapper')"), t("T4", None)], pages=[])
    out = {x["id"]: x for x in map_for_prompt(m)["targets"]}
    assert "EMPTY-STATE" in out["T1"]["note"] and "EMPTY-STATE" in out["T2"]["note"]
    assert "note" not in out["T3"] or not out["T3"]["note"]
    assert "T4" not in out


def test_behaviour_and_structural_assertions_need_no_literal_task_quote_even_with_source_set(repo):
    # Seen on a real site, any task: the designer writes source:"task" itself (not left blank) on a hidden/count
    # assertion, with a ref that describes the check rather than quoting the task word-for-word. There is no text
    # to quote for these kinds, so this must not be rejected as task_quote_not_in_task.
    cs = _gate(repo, [
        _case("C1", assertions=[{"kind": "hidden", "target": "T3", "source": "task", "ref": "the field stays hidden"}]),
        _case("C2", assertions=[{"kind": "count", "target": "T3", "count_op": "gte", "expected": 1, "source": "task",
                                 "ref": "the brand list has at least one item"}]),
    ])
    assert _codes(cs) == []


# ----------------------------------------------------------------------------------------------------------------------
# what a requirement's cases leave unchecked (code, not the judge: live, the judge approved a case that skipped "marks it
# active" in 4 of 6 tries, with thinking on or off)
# ----------------------------------------------------------------------------------------------------------------------
def _gap_brief() -> ContextBrief:
    b = _brief()
    r1 = b.requirements[0]
    r1.text = "Searching adds ?keyword= to the URL and marks the search box active."
    r1.task_quote = "searching adds ?keyword= to the URL and marks the search box active"
    r1.page_should.contain = ["?keyword=", "active", "the search box", "Brand results"]
    return b


def _gap_gate(repo, cases, not_covered=(), facts=None, obligations=None):
    brief, m = _gap_brief(), _map()
    out = DesignerOutput.model_validate({"cases": cases, "not_covered": list(not_covered)})
    cs = set_from_output(out, brief, m, {}, None)
    return validate_cases(cs, brief, m, repo, _ledger(brief, m), None, facts=facts, obligations=obligations)


_SEARCH = [{"action": "goto", "url": "/brands"}, {"action": "fill", "target": "T1", "data": "Audi"}, {"action": "click", "target": "T2"}]
_URL_ONLY = {"kind": "url_contains", "expected": "keyword=Audi", "source": "task",
             "ref": "searching adds ?keyword= to the URL and marks the search box active"}


def test_a_value_the_requirement_names_and_no_assertion_checks_is_a_coverage_gap(repo):
    cs = _gap_gate(repo, [_case("C1", reqs=("R1",), type="functional", steps=_SEARCH, assertions=[_URL_ONLY])])
    gaps = cs.validation["requirement_gaps"]
    # '?keyword=' is checked (keyword=Audi); 'active' is not; a phrase and a value the requirement does not name are not asked
    assert [(g["requirement_id"], g["code"], g["value"]) for g in gaps] == [("R1", "page_should_unchecked", "active")]
    assert any("R1 (code, coverage gap)" in x and "'active'" in x for x in issues_for_revision(cs))
    assert cs.cases[0].review["gate_problems"] == []  # the case is right, only incomplete: it is not blocked


def test_an_assertion_holding_the_value_or_a_reason_naming_it_closes_the_gap(repo):
    active = {"kind": "attribute", "target": "T1", "attribute": "class", "expected": "active", "source": "task",
              "ref": "searching adds ?keyword= to the URL and marks the search box active"}
    cs = _gap_gate(repo, [_case("C1", reqs=("R1",), type="functional", steps=_SEARCH, assertions=[_URL_ONLY, active])])
    assert cs.validation["requirement_gaps"] == []
    cs = _gap_gate(repo, [_case("C1", reqs=("R1",), type="functional", steps=_SEARCH, assertions=[_URL_ONLY])],
                   not_covered=[{"requirement_id": "R1", "reason": "R1.x.1: the 'active' state is set by JS the test cannot read"}])
    assert cs.validation["requirement_gaps"] == []


def test_a_case_covering_a_list_filter_without_reading_the_items_is_a_coverage_gap(repo):
    from src.qa_gen.agentic.expected_facts import Fact
    from src.qa_gen.agentic.obligations import Obligation

    f = Fact(id="Ff1", requirement_ids=["R1"], kind="url_param", text="keyword=", subtype="filter", param="keyword",
             match="starts_with", cite=f"{T}:2-2@{C}")
    o = Obligation(id="R1.positive_flow.1", requirement_id="R1", type="functional", kind="positive_flow", fact_ids=["Ff1"])
    url_only = _case("C1", reqs=("R1",), type="functional", steps=_SEARCH, covers=["R1.positive_flow.1"], assertions=[_URL_ONLY])
    cs = _gap_gate(repo, [url_only], facts=[f], obligations=[o])
    codes = {g["code"]: g for g in cs.validation["requirement_gaps"]}
    assert "filter_results_unchecked" in codes and "starts with" in codes["filter_results_unchecked"]["detail"]
    items = {"kind": "each_text_matches", "target": "T6", "expected": "Audi", "match": "starts_with", "source": "task",
             "ref": "searching adds ?keyword= to the URL and marks the search box active"}
    cs = _gap_gate(repo, [{**url_only, "assertions": [_URL_ONLY, items]}], facts=[f], obligations=[o])
    assert "filter_results_unchecked" not in {g["code"] for g in cs.validation["requirement_gaps"]}


def test_the_judge_reply_copying_its_prompt_example_or_asking_for_an_answered_requirement_is_not_kept(repo):
    from src.qa_gen.agentic.models import CaseSet

    ex = sorted(jz.prompt_examples())
    assert ex and all(x.startswith(("the behaviour", "why it can")) for x in ex)  # placeholders, not copyable sentences
    cs = _gate(repo, [_case("C1"), _case("C2", reqs=("R1",), needs_clarification="Which field filters the brands?",
                                         steps=[{"action": "goto", "url": "/brands"}], assertions=[])],
               not_covered=[{"requirement_id": "R1", "obligation_id": "R1.positive_flow.1", "reason": "R1.positive_flow.1: unclear"}])
    copied = "<why it can or cannot be checked on the site, from the designer's reason, in your own words>"
    out = JudgeOutput.model_validate({"cases": [], "coverage_gaps": [
        {"requirement_id": "R1", "missing": "no case checks the brand filter"},
        {"requirement_id": "R2", "missing": "<the behaviour no case checks, in your own words>"}],
        "not_covered": [{"requirement_id": "R1", "obligation_id": "R1.positive_flow.1", "accept": True, "reason": copied}]})
    res = jz.check_judge(out, cs)
    assert res["coverage_gaps"] == []  # R1 is answered by a question; R2's gap was the placeholder
    assert {d["requirement_id"] for d in res["coverage_gaps_dropped"]} == {"R1", "R2"}
    assert res["not_covered"][0]["accept"] is True and "no reason of its own" in res["not_covered"][0]["reason"]


# ----------------------------------------------------------------------------------------------------------------------
# a case runs alone in a fresh browser (seen on a real site: a drawer case with no goto, no opening click and a check of the
# link's own label was approved, then could not run)
# ----------------------------------------------------------------------------------------------------------------------
def _issue(cs, case, code):
    return [p for p in cs.validation["problems"] if p["case"] == case and p["code"] == code]


def test_a_case_must_open_its_page_first_because_each_case_starts_in_a_fresh_browser(repo):
    cs = _gate(repo, [
        _case("C1", steps=[{"action": "click", "target": "T2"}]),  # nothing opened the page
        _case("C2", steps=[], assertions=[{"kind": "visible", "target": "T3", "source": "task", "ref": "no match"}]),
        _case("C3", steps=[{"action": "goto", "url": "/brands"}, {"action": "click", "target": "T2"}]),
    ])
    assert _issue(cs, "C1", "no_entry_page") and _issue(cs, "C2", "no_entry_page")
    assert not _issue(cs, "C3", "no_entry_page")
    assert "fresh browser" in _issue(cs, "C1", "no_entry_page")[0]["detail"]


def test_a_case_that_needs_clarification_or_is_not_automatable_needs_no_goto(repo):
    cs = _gate(repo, [_case("C1", steps=[], needs_clarification="What should happen?"),
                      _case("C2", steps=[], automatable=False)])
    assert not _issue(cs, "C1", "no_entry_page") and not _issue(cs, "C2", "no_entry_page")


def test_a_precondition_that_asks_for_an_open_component_must_become_steps(repo):
    state = ["The brands page is open and the search panel is open"]
    cs = _gate(repo, [
        _case("C1", steps=[{"action": "goto", "url": "/brands"}], preconditions=state),
        _case("C2", steps=[{"action": "goto", "url": "/brands"}, {"action": "click", "target": "T2"}], preconditions=state),
        _case("C3", steps=[{"action": "goto", "url": "/brands"}], preconditions=["The brands page is open", "Customer is not logged in"]),
    ])
    assert _issue(cs, "C1", "ui_state_not_set_up")  # nothing opens the panel
    assert not _issue(cs, "C2", "ui_state_not_set_up")  # a click step does
    assert not _issue(cs, "C3", "ui_state_not_set_up")  # an open page and a login state are not component states


def test_ui_state_precondition_wording():
    from src.qa_gen.agentic.design_checks import ui_state_precondition as f
    assert f("The home page / is open and the account drawer is open showing the Login form")
    assert f("The Register tab is selected")
    assert f("Mini cart dropdown is expanded")
    assert not f("The home page / is open and the customer is not logged in")
    assert not f("The page is loaded")
    assert not f("At least one brand exists in the store")


def test_a_text_check_of_what_the_locator_already_requires_is_rejected(repo):
    cs = _gate(repo, [
        _case("C1", steps=[{"action": "goto", "url": "/brands"}, {"action": "click", "target": "T2"}], assertions=[
            {"kind": "text_contains", "target": "T2", "expected": "Search", "source": "kb", "ref": f"{T}:3-3@{C}"},
            {"kind": "text_contains", "target": "T3", "expected": "Have no brands.", "source": "kb", "ref": f"{T}:14-14@{C}"}]),
    ])
    assert [p["item"] for p in _issue(cs, "C1", "tautological_assertion")] == ["A1"]  # T2 is the button named Search


def test_a_target_that_is_a_code_file_or_a_css_class_check_is_rejected(repo):
    cs = _gate(repo, [_case("C1", steps=[{"action": "goto", "url": "/brands"},
                                         {"action": "click", "target": "the Search button in the brand form"},
                                         {"action": "wait_for", "target": f"{T}:71"}],
                            assertions=[{"kind": "attribute", "target": "T2", "attribute": "class", "expected": "open",
                                         "source": "task", "ref": "filters brands by name"}])])
    codes = [(p["item"], p["code"]) for p in cs.validation["problems"]]
    assert ("step 3", "target_not_found") in codes  # a template path is not an element
    assert ("A1", "assertion_incomplete") in codes  # a class is not observable
    assert not [c for c in codes if c[0] == "step 2"]  # words are accepted


def test_a_class_name_or_id_in_a_target_is_rejected_words_are_not(repo):
    cs = _gate(repo, [_case("C1", steps=[{"action": "goto", "url": "/brands"},
                                         {"action": "click", "target": "the Menu toggle button, class nav-toggle, in the header"},
                                         {"action": "click", "target": "the close button .close-nav-button"},
                                         {"action": "click", "target": "the Pre-order button (pre-order) in the header"},
                                         {"action": "click", "target": "the Menu button in the header"}],
                            assertions=[{"kind": "visible", "target": "the sidebar panel", "source": "task",
                                         "ref": "filters brands by name"}])])
    codes = [(p["item"], p["code"]) for p in cs.validation["problems"]]
    assert ("step 2", "target_not_found") in codes and ("step 3", "target_not_found") in codes
    assert not [c for c in codes if c[0] == "step 4"]
    assert not [c for c in codes if c[0] == "step 5"]  # a hyphenated word in brackets is wording, unless the page's code uses it as a class


# ----------------------------------------------------------------------------------------------------------------------
# every clause of a requirement needs a check (seen on a real site: "marks it as active ... hiding the previous tab's
# content" was covered by a case that only showed and hid one panel)
# ----------------------------------------------------------------------------------------------------------------------
def _clause_req(text):
    from src.qa_gen.agentic.models import Requirement
    return Requirement(id="R9", text=text, status="cited")


def _tc(steps, assertions):
    from src.qa_gen.agentic.models import TestCase
    return TestCase.model_validate({"id": "C1", "title": "t", "type": "functional", "requirement_ids": ["R9"],
                                    "steps": steps, "assertions": assertions})


REQ = "Clicking a tab title marks it as active and displays its content while hiding the previous tab's content"


def test_clauses_of_a_requirement_each_need_a_check():
    from src.qa_gen.agentic.design_checks import clause_gaps
    one_tab = _tc([{"action": "goto", "url": "/p"}, {"action": "click", "target": "the Details tab"}],
                  [{"kind": "visible", "target": "the Details panel"}, {"kind": "hidden", "target": "the Details panel"}])
    gaps = clause_gaps(_clause_req(REQ), [one_tab], "")
    vals = {(g["value"]) for g in gaps}
    assert "active" in vals  # nothing checks the active state
    assert "hidden" in vals  # the previous content: only one element was clicked
    assert "shown" not in vals


def test_a_case_clicking_two_elements_and_checking_state_closes_the_clauses():
    from src.qa_gen.agentic.design_checks import clause_gaps
    two = _tc([{"action": "goto", "url": "/p"}, {"action": "click", "target": "the Details tab"},
               {"action": "click", "target": "the Reviews tab"}],
              [{"kind": "attribute", "target": "the Reviews tab", "attribute": "aria-selected", "expected": "true"},
               {"kind": "visible", "target": "the Reviews panel"}, {"kind": "hidden", "target": "the Details panel"}])
    assert clause_gaps(_clause_req(REQ), [two], "") == []


def test_a_not_covered_reason_naming_the_concept_or_the_single_element_explains_the_gap():
    from src.qa_gen.agentic.design_checks import clause_gaps
    one = _tc([{"action": "goto", "url": "/p"}, {"action": "click", "target": "the Details tab"}],
              [{"kind": "visible", "target": "panel"}, {"kind": "text_contains", "target": "icon", "says": "active marker", "expected": "-"}])
    assert [g["value"] for g in clause_gaps(_clause_req(REQ), [one], "")] == ["hidden"]
    assert clause_gaps(_clause_req(REQ), [one], "this page has only one tab") == []


def test_probe_says_when_a_target_matched_once_but_the_requirement_talks_about_several():
    from types import SimpleNamespace as N
    from src.qa_gen.agentic.live_probe import fewer_live_than_implied
    t = N(id="T1", name="tab title", requirement_ids=["R2"], runtime=False)
    res = {"targets": {"T1": {"count": 1}}}
    out = fewer_live_than_implied(N(targets=[t]), res, {"R2": "Clicking another tab title hides the previous tab's content"})
    assert out and out[0]["target"] == "T1" and "only 1 match" in out[0]["detail"]
    assert not fewer_live_than_implied(N(targets=[t]), {"targets": {"T1": {"count": 3}}}, {"R2": "switching between tab titles"})
    assert not fewer_live_than_implied(N(targets=[t]), res, {"R2": "Clicking the tab title opens its panel"})  # no plurality cue


def test_a_click_that_opens_something_cites_the_script_not_only_markup_and_styles():
    from src.qa_gen.agentic.context_checks import behaviour_handler_missing as f
    from src.qa_gen.agentic.models import Requirement
    req = Requirement(id="R2", text="Clicking the Menu toggle button opens the sidebar navigation panel", status="cited")
    assert f(req, '<button class="nav-toggle">Menu</button>', ["app/design/x/templates/html/header.phtml", "web/css/source/_themeHeader.less"])
    assert not f(req, '<button data-mage-init=\'{"toggle": 1}\'>', ["header.phtml"])
    assert not f(req, "anything", ["web/js/menu.js"])
    assert not f(Requirement(id="R1", text="The page shows the heading Brands", status="cited"), "<h1>Brands</h1>", ["a.phtml"])


def test_two_opposite_checks_of_one_element_at_one_moment_are_rejected_a_toggle_with_after_step_is_not(repo):
    toggle = [{"action": "goto", "url": "/brands"}, {"action": "click", "target": "the Search button in the brand form"},
              {"action": "click", "target": "the Search button in the brand form"}]
    both = [{"kind": "visible", "target": "the panel", "source": "task", "ref": "filters brands by name"},
            {"kind": "hidden", "target": "the panel", "source": "task", "ref": "filters brands by name"}]
    cs = _gate(repo, [_case("C1", steps=toggle, assertions=both)])
    assert [p["item"] for p in _issue(cs, "C1", "contradictory_assertions")] == ["A2"]
    fixed = [{**both[0], "after_step": 2}, {**both[1], "after_step": 3}]
    cs = _gate(repo, [_case("C1", steps=toggle, assertions=fixed)])
    assert not _issue(cs, "C1", "contradictory_assertions") and not _issue(cs, "C1", "after_step_out_of_range")
    cs = _gate(repo, [_case("C1", steps=toggle, assertions=[{**both[0], "after_step": 9}])])
    assert [p["item"] for p in _issue(cs, "C1", "after_step_out_of_range")] == ["A1"]


def test_the_judge_cannot_call_a_toggle_a_contradiction_code_overrules_that_claim():
    from src.qa_gen.agentic.design_checks import contradicting_pairs
    from src.qa_gen.agentic.judge_claims import check_claim
    toggle = _tc([{"action": "goto", "url": "/p"}, {"action": "click", "target": "the tab"}, {"action": "click", "target": "the tab"}],
                 [{"kind": "visible", "target": "panel", "after_step": 2}, {"kind": "hidden", "target": "panel", "after_step": 3}])
    claim = "A1 (visible) and A2 (hidden) contradict each other: the same panel cannot be visible and hidden."
    assert not contradicting_pairs(toggle)
    assert check_claim(claim, toggle, ["A1", "A2"], None, None, None)  # overruled, with the reason
    same = _tc([{"action": "goto", "url": "/p"}, {"action": "click", "target": "the tab"}],
               [{"kind": "visible", "target": "panel"}, {"kind": "hidden", "target": "panel"}])
    assert contradicting_pairs(same) and check_claim(claim, same, ["A1", "A2"], None, None, None) is None


def test_the_judge_cannot_hold_a_case_back_for_an_ambiguous_locator_the_executor_never_gets():
    from types import SimpleNamespace as NS
    from src.qa_gen.agentic.judge_claims import check_claim
    case = _tc([{"action": "goto", "url": "/"}, {"action": "click", "target": "T2"}], [{"kind": "visible", "target": "T1", "after_step": 2}])
    claim = "T2 locator matches multiple elements (ambiguous): the case clicks a button that may not be the intended opener."
    one_shown = NS(targets=[NS(id="T2", live={"count": 2, "shown_count": 1, "described": 'button named "Menu"'}),
                            NS(id="T1", live={"count": 2, "shown_count": 0, "described": 'container with "Contact Us"'})])
    assert check_claim(claim, case, ["A1"], None, one_shown, None)  # overruled: one copy is shown, and the executor is given words
    two_shown = NS(targets=[NS(id="T2", live={"count": 2, "shown_count": 2, "described": 'button named "Menu"'}), one_shown.targets[1]])
    assert check_claim(claim, case, ["A1"], None, two_shown, None) is None  # two copies on screen at once: the claim stands
    no_words = NS(targets=[NS(id="T2", live={"count": 2, "shown_count": 1}), one_shown.targets[1]])
    assert check_claim(claim, case, ["A1"], None, no_words, None) is None


def test_a_claim_that_asks_for_a_check_another_case_already_makes_is_overruled():
    from types import SimpleNamespace as NS
    from src.qa_gen.agentic.judge_claims import check_claim
    case = _tc([{"action": "goto", "url": "/"}], [{"kind": "visible", "target": "x"}])
    case.id = "C2"
    other = _tc([{"action": "goto", "url": "/"}], [{"kind": "hidden", "target": "x"}])
    other.id = "C5"
    cs = NS(cases=[case, other])
    text = "The case does not verify that the sidebar is hidden on page load. R1 is covered by C5, but C2 does not include that check."
    assert check_claim(text, case, ["A1"], cs, None, None)
    assert check_claim(text.replace("C5", "C9"), case, ["A1"], cs, None, None) is None


# ---- `{{chars:N}}`: a long boundary value is written by code, never typed out by the model ------------------------------
def test_chars_placeholder_is_a_generated_value_of_the_exact_length():
    from src.qa_gen.agentic import design_checks as dc
    from src.qa_gen.agentic.models import CHARS_PLACEHOLDER, filler_text

    assert len(filler_text(129)) == 129 and len(set(filler_text(129))) > 1, "not one repeated character"
    assert filler_text(0) == "" and CHARS_PLACEHOLDER.fullmatch("{{chars:128}}")
    m = dc.PLACEHOLDER.fullmatch("{{chars:129}}")
    assert m and m.group(3) == "chars:129"


def test_chars_placeholder_resolves_in_the_executor_prompt_and_counts_for_the_boundary_obligation():
    from src.qa_gen.agentic import mcp_exec
    from src.qa_gen.agentic.obligations import Obligation, _boundary_hit, _fills

    text, used = mcp_exec.resolve_template("{{chars:129}}", data={}, unique="u", run_id="r")
    assert len(text) == 129 and not used
    case = {"steps": [{"action": "fill", "data": "{{chars:129}}"}, {"action": "fill", "data": "{{unique}}"}]}
    assert [len(x) for x in _fills(case)] == [129], "{{unique}} stays out, {{chars:N}} counts as N characters"
    o = Obligation(requirement_id="R1", type="boundary", kind="limit_above", level="must", title="t", data={"length": 129})
    assert _boundary_hit(o, _fills(case)) is True


def test_a_per_row_check_needs_a_whole_number_and_a_target_and_takes_the_aliases(repo):
    ok = {"kind": "per_row", "target": "T6", "expected": 4, "source": "task", "ref": "4 items per row"}
    cs = _gate(repo, [
        _case("C1", reqs=("R1",), assertions=[ok]),
        _case("C2", reqs=("R1",), assertions=[{**ok, "expected": "four"}]),
    ])
    a1 = cs.cases[0].assertions[0]
    assert a1.kind == "per_row" and a1.count_op == "eq"
    from src.qa_gen.agentic.design_checks import KIND_ALIASES

    assert KIND_ALIASES["items_per_row"] == "per_row" and KIND_ALIASES["columns"] == "per_row"
    codes = [(c, a, k) for c, a, k in _codes(cs, skip=()) if c == "C2"]
    assert ("C2", "A1", "assertion_incomplete") in codes
    assert not any(c == "C1" and k == "assertion_incomplete" for c, _a, k in _codes(cs, skip=()))


def test_drag_steps_need_a_known_drop_target(repo):
    """`drag` picks up `target` and drops it on `to`; both resolve like any step target, and `swipe` is read as `drag`."""
    ok = _case("C1", steps=[{"action": "goto", "url": "/brands"}, {"action": "drag", "target": "T2", "to": "T1"}])
    no_end = _case("C2", steps=[{"action": "goto", "url": "/brands"}, {"action": "drag", "target": "T2"}])
    bad_end = _case("C3", steps=[{"action": "goto", "url": "/brands"}, {"action": "drag", "target": "T2", "to": "page.locator('#nope')"}])
    cs = _gate(repo, [ok, no_end, bad_end])
    codes = _codes(cs)
    assert ("C2", "step 2", "drag_without_end") in codes
    assert ("C3", "step 2", "target_not_found") in codes
    assert not [c for c in codes if c[0] == "C1" and c[1] == "step 2"]
    assert cs.cases[0].steps[1].to_locator == "page.locator('#brand_q')"

    # the designer's own words for it are repaired by autofix (the design stage runs with autofix on)
    alias = _case("C4", steps=[{"action": "goto", "url": "/brands"}, {"action": "swipe", "target": "T2", "drop_target": "T1"}])
    brief, m = _brief(), _map()
    cs = set_from_output(DesignerOutput.model_validate({"cases": [alias], "not_covered": []}), brief, m, {}, None)
    cs = validate_cases(cs, brief, m, repo, _ledger(brief, m), None, autofix=True)
    step = cs.cases[0].steps[1]
    assert (step.action, step.to) == ("drag", "T1")
    assert not [c for c in _codes(cs) if c[1] == "step 2"]
