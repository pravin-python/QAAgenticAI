"""Task-based regression checks without a browser, provider or database."""

from src.qa_gen.agentic.design_stage import _round_score, render_md
from src.qa_gen.agentic.explicit_design import explicit_design, _checks
from src.qa_gen.agentic.explore_stage import map_from_output, recover_entry_page
from src.qa_gen.agentic.live_probe import add_search_field
from src.qa_gen.agentic.models import Assertion, CaseSet, ContextBrief, ExplorerOutput, Requirement, Step, TestCase
from src.qa_gen.agentic.obligations import plan
from src.qa_gen.agentic.pipeline import compose_task
from src.qa_gen.agentic.task_expectations import expectation_gaps, specified_by_user


def scenario(expected):
    action = "Search for blue hat from the homepage using the search field and Enter."
    url = "https://shop.test/"
    clues = {"url": url, "forms": [{"method": "get", "controls": [
        {"type": "search", "id": "find", "placeholder": "Query&#32;here"}]}]}
    return ContextBrief(run_id="t", project="demo", mode="task", url=url, stage={},
                        kb={"live_clues": clues}, task=compose_task(action, expected),
                        requirements=[Requirement(id="R1", text="Search results", task_quote=action,
                                                  status="unclear", pages=["/"])])


def case_set(brief, cases):
    return CaseSet(run_id="t", project="demo", kb={}, stage={}, task=brief.task, cases=cases)


def test_recover_only_prescanned_start_page():
    b = scenario('Show "A".')
    m = map_from_output(ExplorerOutput(targets=[]), b, {})
    b.url = "https://other.test/"
    assert not recover_entry_page(b, m)
    b.url = "https://shop.test/"
    assert recover_entry_page(b, m)
    assert not recover_entry_page(b, m)
    assert [p.path for p in m.pages] == ["/"]


def test_search_requires_verified_opener_and_uses_query(tmp_path):
    b = scenario('Show "No matches." and zero product links in the results.')
    m = map_from_output(ExplorerOutput(targets=[]), b, {})
    assert recover_entry_page(b, m)
    (tmp_path / "requirements.json").write_text(b.model_dump_json(), encoding="utf8")
    add_search_field(m, tmp_path)
    add_search_field(m, tmp_path)
    assert len(m.targets) == 1 and "Query here" in m.targets[0].name
    m.validation["live"] = {"ok": True}
    field = m.targets[0]
    field.live = {"visible": False, "count": 1}
    obs = list(plan(b, m, []))
    assert obs[0].kind == "positive_flow"
    assert explicit_design(b, m, obs) is None
    field.live["reveal"] = {"verified": True, "target": "T2"}
    out = explicit_design(b, m, obs)
    c = out.cases[0]
    assert [s.action for s in c.steps] == ["goto", "click", "fill", "press"]
    assert c.steps[2].data == "blue hat" and c.steps[3].data == "Enter"
    cs = case_set(b, [c])
    assert not expectation_gaps(cs)
    assert "Product links in the results count eq 0" in render_md(cs)
    c.assertions.pop()
    assert any("count" in gap for gap in expectation_gaps(cs))
    c.steps = [Step(action="goto", url="/results")]
    assert any("press Enter" in gap for gap in expectation_gaps(cs))


def test_same_text_in_link_and_heading_needs_two_checks():
    b = scenario('Results show a product link named "Hat" and the heading includes "Hat".')
    c = TestCase(id="C1", title="Hat", assertions=[
        Assertion(kind="text_contains", target="Results heading", expected="Hat", says="The link shows Hat")])
    cs = case_set(b, [c])
    assert any("link" in gap for gap in expectation_gaps(cs))
    c.assertions.append(Assertion(kind="text_equals", target="Product link", expected="Hat"))
    assert not any("link" in gap for gap in expectation_gaps(cs))
    c.review["status"] = "rejected_by_user"
    assert any("heading" in gap for gap in expectation_gaps(cs))


def test_complex_or_unrelated_expectations_keep_normal_designer():
    assert not _checks('Show "Available" and compare the subtotal with yesterday.')
    b = scenario('Show "A" or "B".')
    assert not specified_by_user(b.task, b.requirements[0])
    b.requirements[0].task_quote = "Invented words"
    assert not specified_by_user(b.task, b.requirements[0])


def test_clause_parser_preserves_quoted_punctuation_and_distinct_targets():
    assert [a.expected for a in _checks('Show "A, B and C." and zero product links.')] == ["A, B and C.", 0]
    checks = _checks('The product shows SKU "B-1", price "$15.50" and "In stock". Add to Cart is enabled.')
    assert [(a.target, a.expected) for a in checks] == [
        ("Product SKU", "B-1"), ("Product price", "$15.50"), ("Stock status", "In stock"), ("Add to Cart button", None)]
    assert checks[-1].kind == "enabled"


def test_missing_heading_loses_to_complete_case():
    b = scenario('The destination URL contains "/bag.html" and the main heading reads "Bag".')
    b.task = compose_task("Open Bag from the Bags listing.", b.task.splitlines()[-1])
    cs = case_set(b, [TestCase(id="C1", title="Open Bag", steps=[Step(action="click", target="Bag")],
                               assertions=[Assertion(kind="url_contains", expected="/bag.html")])])
    cs.validation["expectation_gaps"] = expectation_gaps(cs)
    assert len(cs.validation["expectation_gaps"]) == 1
    complete = cs.model_copy(deep=True)
    complete.cases[0].assertions.append(Assertion(kind="text_equals", target="Main heading", expected="Bag"))
    complete.validation["expectation_gaps"] = expectation_gaps(complete)
    assert _round_score(complete) > _round_score(cs)
