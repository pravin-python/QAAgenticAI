"""Full-homepage coverage without a model, live network or database."""
import json


import pytest
from pydantic import ValidationError

from src.qa_gen.agentic.context_checks import RepoAtCommit
from src.qa_gen.agentic.design_stage import refresh_summary
from src.qa_gen.agentic.explorer import parse_output
from src.qa_gen.agentic.homepage import design_homepage
from src.qa_gen.agentic.homepage_probe import AREAS, entry_map, homepage_brief, save_inventory
from src.qa_gen.agentic.pipeline import compose_task
from src.qa_gen.agentic.user_review import why_not_approvable


def fixture(tmp_path):
    task = "Check the guest homepage\n" + "\n".join(f"{i}. {name} checks" for i, name in enumerate(AREAS, 1))
    expected = ('Verify the following navigation individually:\n- Women\n- Women > Tops\n- Men\n- Men > Tops\n\n'
                'Searching for "Blue hat" should display the matching product and heading.\n'
                'Searching for "missing123" should display "Nothing found." with zero product results.')
    b = homepage_brief(compose_task(task, expected), "https://shop.test/", "demo", "run",
                       {"live_clues": {"themes_seen": ["Hyva/default"]}, "commit": "deadbeef"})
    m = entry_map(b)

    def link(label, path, parent=""):
        return dict(label=label, path=path, parent=parent, external=False, shown=not parent)

    inv = dict(controls={"newsletter": dict(selector="footer input[type=email]", visible=True, count=1)},
               menu=[link("Women", "/women.html"), link("Tops", "/women/tops.html", "Women"),
                     link("Men", "/men.html"), link("Tops", "/men/tops.html", "Men")],
               cards=[dict(**link("Blue hat", "/hat.html"), image="/hat.html", group="Featured", price="$1",
                           options=False, actions=["Add to Cart", "Add to Compare", "Add to Wish List"]),
                      dict(**link("Jacket", "/jacket.html"), image="/jacket.html", group="Featured", price="$2",
                           options=True, actions=[])],
               maxLength=64, promos=[], sliders=["Featured"], footer=[link("Privacy", "")])
    for key in ("logo", "searchIcon", "search", "submit", "account", "login", "register", "cart", "close"):
        inv["controls"][key] = dict(selector="#" + key, visible=True, count=1)
    save_inventory(tmp_path, m, inv)
    return b, m


def test_all_areas_have_cases_and_manual_is_not_browser_approved(tmp_path):
    b, m = fixture(tmp_path)
    cs = design_homepage(tmp_path, b, m, RepoAtCommit(None, ""))["cases"]
    assert not cs.validation["problems"]
    assert len(cs.validation["area_coverage"]) == 14
    assert cs.done_when["all_requested_areas_designed"]
    assert not any(c.needs_clarification for c in cs.cases)
    assert all(c.steps and c.assertions and c.preconditions for c in cs.cases)
    assert all(why_not_approvable(c) for c in cs.cases if not c.automatable)
    assert all(not c.automatable for c in cs.cases if c.writes_data)
    assert any("Privacy" in x for x in cs.stage["observations"])
    assert "Privacy" in (tmp_path / "cases.md").read_text(encoding="utf8")
    tops = [c for c in cs.cases if c.title.endswith("> Tops")]
    assert len(tops) == 2
    assert {c.assertions[1].expected for c in tops} == {"/women/tops.html", "/men/tops.html"}
    for c in tops:
        assert [s.action for s in c.steps] == ["goto", "hover", "click"]
        assert [a.kind for a in c.assertions][:3] == ["response_status", "url_contains", "text_equals"]
    tops[0].review["status"] = "rejected_by_user"
    refresh_summary(cs)
    assert not cs.done_when["all_requested_areas_designed"]
    assert cs.validation["area_coverage"][1]["Gaps"] == 1


def test_missing_named_destination_and_failed_probe_are_not_success(tmp_path):
    b, m = fixture(tmp_path)
    m.validation["inventory"]["menu"].pop()
    del m.validation["inventory"]["controls"]["cart"]
    cs = design_homepage(tmp_path, b, m, RepoAtCommit(None, ""))["cases"]
    assert not cs.done_when["all_requested_areas_designed"]
    assert any("control was not found: cart" in n.reason for n in cs.not_covered)
    assert any("Men > Tops" in n.reason for n in cs.not_covered)
    m.validation["live"]["ok"] = False
    with pytest.raises(ValueError, match="inventory unavailable"):
        design_homepage(tmp_path, b, m, RepoAtCommit(None, ""))


def test_misrouted_subcategory_is_flagged(tmp_path):
    b, m = fixture(tmp_path)
    m.validation["inventory"]["menu"][-1]["path"] = "/women/tops.html"
    cs = design_homepage(tmp_path, b, m, RepoAtCommit(None, ""))["cases"]
    assert not cs.done_when["all_requested_areas_designed"]
    assert any("share a destination" in n.reason for n in cs.not_covered)


def test_search_and_product_outcomes_are_measurable(tmp_path):
    b, m = fixture(tmp_path)
    cs = design_homepage(tmp_path, b, m, RepoAtCommit(None, ""))["cases"]
    searches = [c for c in cs.cases if c.title.startswith("Search for")]
    assert len(searches) == 4
    assert {c.steps[-1].action for c in searches} == {"press", "click"}
    for c in searches:
        if c.type == "negative":
            assert any(a.kind == "count" and a.expected == 0 for a in c.assertions)
            assert any(a.expected == "Nothing found." and "notice" in a.target for a in c.assertions)
        else:
            assert any(a.kind == "url_contains" and a.expected == "q=Blue+hat" for a in c.assertions)
            assert sum(a.expected == "Blue hat" and a.kind.startswith("text_") for a in c.assertions) == 2
        assert any(a.kind == "value" and a.after_step == 3 for a in c.assertions)
    assert {len(c.steps[2].data) for c in cs.cases if c.title.startswith("Search input at")} == {63, 64, 65}
    assert len([c for c in cs.cases if c.title.startswith("Open by")]) == 4
    assert all(c.automatable is False for c in cs.cases if "Newsletter input" in c.title)


def test_separate_misplaced_pages_and_preserve_invalid_target_error():
    data = {"targets": [{"id": "T1", "kind": "button", "page": "/"},
                        {"path": "/sale.html", "requirement_ids": ["R3"], "code": []}]}
    out = parse_output(json.dumps(data))
    assert [t.id for t in out.targets] == ["T1"]
    assert out.pages[0].path == "/sale.html"
    data["targets"][1]["kind"] = "field"
    with pytest.raises(ValidationError):
        parse_output(json.dumps(data))


@pytest.mark.parametrize("text", [
    "Verify the following navigation individually:\n- Women\n- Women > Tops\n\nEach category should redirect.",
    "Verify the following navigation individually:\n\nWomen\nWomen > Tops\nEach category should redirect to its intended URL.",
    "Verify the following navigation individually:\n1. Women\n2. Women > Tops\nEach category should redirect.",
])
def test_requested_menu_list_is_read_with_or_without_bullets(text):
    from src.qa_gen.agentic.homepage import requested_menu_names

    assert requested_menu_names(text) == ["Women", "Women > Tops"]
    assert requested_menu_names("No list here.") == []


@pytest.mark.parametrize("marker", ["", "- ", "* ", "\u2022 "])
def test_checklist_without_numbers_still_selects_the_playbook(tmp_path, marker):
    """A pasted task often loses its `1.` .. `14.` numbering; the same areas as plain or bulleted lines must still count."""
    b, _ = fixture(tmp_path)
    task = ("Check the guest homepage\n\nCover the following areas:\n\n"
            + "\n".join(f"{marker}{name.capitalize()} checks" for name in AREAS)
            + "\nGenerate positive and negative cases.")
    got = homepage_brief(compose_task(task, "Logo goes home."), b.url, b.project, b.run_id, b.kb)
    assert got is not None and got.stage["profile"] == "guest_homepage"
    assert [r.id for r in got.requirements] == [f"R{i}" for i in range(1, len(AREAS) + 1)]


def test_checklist_pasted_as_one_paragraph_still_selects_the_playbook(tmp_path):
    """All line breaks lost: the areas arrive as consecutive sentences of one paragraph."""
    b, _ = fixture(tmp_path)
    task = ("Check the guest homepage.\n\nCover the following areas:\n\n"
            + " ".join(f"{name.capitalize()}, its links and states." for name in AREAS)
            + " Generate positive and negative cases.")
    got = homepage_brief(compose_task(task, "Logo goes home."), b.url, b.project, b.run_id, b.kb)
    assert got is not None and len(got.requirements) == len(AREAS)


def test_two_search_examples_in_one_paragraph_stay_separate():
    """The positive example must not swallow the negative one (it then asserted zero results for a product that exists)."""
    from src.qa_gen.agentic.homepage import search_examples

    text = ('Searching for "Joust Duffle Bag" should display the matching product and a relevant heading. '
            'Searching for "zzq8732" should display "Your search returned no results." with zero product results. '
            'Empty searches should be handled.')
    assert search_examples(text) == [
        ("Joust Duffle Bag", "the matching product and a relevant heading"),
        ("zzq8732", '"Your search returned no results." with zero product results'),
    ]


def test_menu_list_pasted_on_one_line_is_split_by_the_live_menu():
    from src.qa_gen.agentic.homepage import requested_menu_names

    known = ["What's New", "Women", "Women > Tops", "Gear", "Gear > Fitness Equipment", "Sale"]
    text = ("Verify the following navigation individually:\n\nWhat's New Women Women > Tops Gear > Fitness Equipment "
            "Gear > Gloves Sale Each category should redirect to its intended URL, return HTTP 200, and so on.")
    # "Gear > Gloves" is requested but not on the page: it stays one item, so it is reported as missing
    assert requested_menu_names(text, known) == ["What's New", "Women", "Women > Tops", "Gear > Fitness Equipment",
                                                 "Gear > Gloves", "Sale"]


def test_scattered_area_words_do_not_select_the_playbook(tmp_path):
    b, _ = fixture(tmp_path)
    prose = "Check the guest homepage. " + " and ".join(AREAS) + "."  # all the words, but not as a list
    assert homepage_brief(compose_task(prose, "Works."), b.url, b.project, b.run_id, b.kb) is None
    lines = [f"{a} checks" for a in AREAS]
    lines.insert(5, "An unrelated line in the middle")  # a broken block is not the checklist
    assert homepage_brief(compose_task("Check the guest homepage\n" + "\n".join(lines), "Works."),
                          b.url, b.project, b.run_id, b.kb) is None


def test_no_guest_playbook_on_unrelated_or_signed_in_requests(tmp_path):
    b, _ = fixture(tmp_path)
    for task in ["Check the homepage", b.task.replace("guest", "signed-in customer")]:
        assert homepage_brief(task, b.url, b.project, b.run_id, b.kb) is None
    assert homepage_brief(b.task, "https://shop.test/bags", b.project, b.run_id, b.kb) is None

