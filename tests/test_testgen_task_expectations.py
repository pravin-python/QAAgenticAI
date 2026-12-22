"""Task-based regression checks without a browser, provider or database."""

from src.qa_gen.agentic.design_stage import _round_score, render_md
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


def test_entry_page_follows_the_page_the_prescan_really_loaded():
    """A trailing slash or a redirect (a login URL gaining a /referer/... segment) must not leave the map with no page."""
    b = scenario('Show "A".')
    b.url = "https://shop.test/customer/account/login/"
    b.kb["live_clues"]["url"] = "https://shop.test/customer/account/login/referer/abc,,"
    m = map_from_output(ExplorerOutput(targets=[]), b, {})
    assert recover_entry_page(b, m)
    assert [p.path for p in m.pages] == ["/customer/account/login/referer/abc,,"]
