from src.qa_gen.agentic.category_navigation import navigation_design
from src.qa_gen.agentic.design_stage import refresh_summary
from src.qa_gen.agentic.live_probe import _parse_live_html
from src.qa_gen.agentic.models import CaseSet, ContextBrief, Requirement, TestCase
from src.qa_gen.agentic.obligations import Obligation


def menu_fixture():
    url = "https://shop.test/"
    html = """
    <nav><a href="/gear.html">See all Gear</a></nav>
    <nav><a class="level-0" href="/gear.html">Gear</a>
    <a href="/gear/bags.html"><span>Bags</span></a>
    <a href="/gear/bags.html">Bags</a>
    <a href="https://other.test/gear/test.html">Other</a>
    <a href="/gear/a.html?token=secret">Private</a></nav>
    <a class="level-0" href="/footer.html">Footer</a>"""
    brief = ContextBrief(run_id="t", project="demo", mode="task", url=url, stage={},
                         kb={"live_clues": _parse_live_html(html, url)},
                         task="All category and subcategory pages should open without broken links",
                         requirements=[Requirement(id="R1", text="Category pages open", status="unclear"),
                                       Requirement(id="R2", text="Sub-category pages open", status="unclear")])
    plan = [Obligation(requirement_id=r.id, kind="needs_clarification", type="functional")
            for r in brief.requirements]
    return brief, plan


def test_menu_cases_follow_parent_and_check_destination():
    brief, plan = menu_fixture()
    draft, obligations = navigation_design(brief, plan)
    assert len(draft.cases) == len(obligations) == 2
    assert [c.requirement_ids for c in draft.cases] == [["R1"], ["R2"]]
    sub = draft.cases[1]
    assert [s.action for s in sub.steps] == ["goto", "hover", "click"]
    assert "Gear" in sub.steps[1].target and "Bags" in sub.steps[2].target
    assert {a.kind: a.expected for a in sub.assertions} == {
        "response_status": 200, "url_contains": "/gear/bags.html", "text_equals": "Bags"}


def test_unrelated_or_mixed_tasks_keep_normal_designer():
    brief, plan = menu_fixture()
    brief.task += " and filter products by price"
    assert navigation_design(brief, plan) is None
    brief, plan = menu_fixture()
    plan[0].kind = "positive_flow"
    assert navigation_design(brief, plan) is None
    brief.kb = {}
    assert navigation_design(brief, plan) is None


def test_question_and_rejection_do_not_finish_coverage():
    brief, plan = menu_fixture()
    draft, _ = navigation_design(brief, plan)
    case = draft.cases[0]
    question = TestCase(id="Q", title="Question", needs_clarification="Which page?", requirement_ids=["R2"])
    cs = CaseSet(run_id="t", project="demo", kb={}, stage={}, cases=[case, question],
                 coverage={"R1": ["C1"], "R2": ["Q"]})
    case.review["status"] = "rejected_by_user"
    refresh_summary(cs)
    assert cs.validation["summary"]["requirements_with_question_only"] == ["R2"]
    assert cs.validation["summary"]["requirements_without_a_case"] == ["R1"]
    assert not cs.done_when["every_requirement_has_a_case_or_a_reason"]


def test_guest_checklist_preserves_actions_and_expected_results(tmp_path):
    from sitecheck.checklists import load_checklist
    from src.qa_gen.agentic.execute_stage import render_executor_checklist

    brief, plan = menu_fixture()
    draft, _ = navigation_design(brief, plan)
    case = draft.cases[1]
    case.review["status"] = "approved"
    case.steps[1].note = "Open menu\\n# unintended section"
    case.assertions[-1].after_step = 3
    cs = CaseSet(run_id="t", project="demo", kb={}, stage={}, cases=draft.cases)
    path = tmp_path / "executor.md"
    path.write_text(render_executor_checklist(cs, brief.url), encoding="utf8")
    _, sections = load_checklist(str(path))
    assert len(sections) == 1
    section = sections[0]
    assert section.index("2. hover") < section.index("3. click")
    assert "/gear/bags.html" in section and 'After step 3: The page heading reads "Bags"' in section
