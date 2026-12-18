"""Catalogue mode: the catalogues, the row selection, the live page exploration (fake browser), the task text,
and the user's approve / reject decisions."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.qa_gen.agentic import catalogue as cat
from src.qa_gen.agentic import execute_stage as ex
from src.qa_gen.agentic import mcp_exec as mx
from src.qa_gen.agentic import page_explore as pe
from src.qa_gen.agentic import user_review as ur
from src.qa_gen.agentic.models import Assertion, CaseSet, Step, TestCase


# ----------------------------------------------------------------------------------------------------------------------
# the catalogues and the selection
# ----------------------------------------------------------------------------------------------------------------------
def test_shipped_catalogues_load_with_known_areas_and_unique_ids():
    areas = cat.load_areas()
    assert {"homepage", "cart", "search", "account", "category", "product"} <= set(areas)
    assert areas["cart"].path == "/checkout/cart/" and areas["category"].path is None
    seen = set()
    for name in ("magento", "universal"):
        items = cat.load_catalogue(name)
        assert items and all(it.pass_ for it in items)
        for it in items:
            assert it.id not in seen
            seen.add(it.id)
            assert all(a == "any" or a in areas for a in it.areas), (it.id, it.areas)
            assert all(c in cat.CAPABILITY_TEXT for c in it.checks_with), it.id
            assert all(n in cat.NEED_TEXT for n in it.needs), it.id
    assert len([i for i in seen if i.startswith("TC")]) == 106


def test_read_only_selection_drops_writes_sandbox_missing_state_and_what_the_executor_cannot_check():
    sel = cat.select_items("cart")
    chosen = {it.id for it in sel["chosen"]}
    skipped = {s["id"]: s["reason"] for s in sel["skipped"]}
    assert "MAG-CART-012" in chosen  # a cart row that needs nothing
    assert skipped["MAG-CART-003"].startswith("needs items in the cart")
    assert skipped["MAG-CART-004"].startswith("writes data")
    assert "other browsers" in skipped["TC102"] and "screen sizes" in skipped["TC024"]
    assert len(sel["chosen"]) == cat.DEFAULT_LIMIT
    # the rows made for the area come before the page-wide ones
    own = {it.id for it in sel["usable"] if "any" not in it.areas}
    assert own and own <= chosen
    checkout = {s["id"]: s["reason"] for s in cat.select_items("checkout")["skipped"]}
    assert checkout["MAG-CHK-012"].startswith("sandbox only") and checkout["MAG-CHK-014"].startswith("sandbox only")


def test_writes_and_login_open_the_rows_that_need_them_but_never_sandbox_rows():
    sel = cat.select_items("cart", allow_writes=True, have=cat.run_has(allow_writes=True, auth=True), limit=30)
    usable = {it.id for it in sel["usable"]}
    assert {"MAG-CART-003", "MAG-CART-004", "MAG-CART-006"} <= usable
    assert "MAG-CHK-012" not in usable and "MAG-DISC-001" not in usable  # a coupon code is test data the run does not have
    assert len(sel["chosen"]) == 30


def test_include_picks_exact_rows_and_refuses_unknown_or_impossible_ones():
    sel = cat.select_items("cart", include=["tc001", "MAG-CART-012"])
    assert [it.id for it in sel["chosen"]] == ["MAG-CART-012", "TC001"]  # catalogue order, not the order given
    with pytest.raises(ValueError, match="not catalogue rows"):
        cat.select_items("cart", include=["MAG-PDP-001"])
    with pytest.raises(ValueError, match="cannot be generated"):
        cat.select_items("cart", include=["MAG-CART-004"])


def test_page_url_uses_the_area_default_a_given_path_or_a_full_url():
    areas = cat.load_areas()
    assert cat.page_url("https://shop.test/", areas["cart"]) == "https://shop.test/checkout/cart/"
    assert cat.page_url("shop.test", areas["homepage"]) == "https://shop.test/"
    assert cat.page_url("https://shop.test", areas["category"], "/brakes.html") == "https://shop.test/brakes.html"
    assert cat.page_url("https://shop.test", areas["category"], "https://shop.test/x.html") == "https://shop.test/x.html"
    assert cat.page_url("https://shop.test/brakes.html", areas["category"]) == "https://shop.test/brakes.html"
    with pytest.raises(ValueError, match="no default page"):
        cat.page_url("https://shop.test/", areas["category"])


def test_compose_keeps_every_id_in_its_line():
    area = cat.load_areas()["cart"]
    items = cat.select_items("cart", include=["MAG-CART-012", "TC011"])["chosen"]
    task, expected = cat.compose(area, "https://shop.test/checkout/cart/", items,
                                 [{"id": "OBS-1", "text": '"Shopping Cart": heading "Shopping Cart".'}])
    assert "https://shop.test/checkout/cart/" in task and "keep its id" in task
    lines = expected.splitlines()
    assert lines[0].startswith("- [MAG-CART-012] Continue shopping.") and "Pass: Redirects cleanly" in lines[0]
    assert "(Only if the page has this feature.)" in lines[0]
    assert lines[-1] == '- [OBS-1] (seen on the live page) "Shopping Cart": heading "Shopping Cart".'
    assert cat.ids_in(expected) == ["MAG-CART-012", "TC011", "OBS-1"]


# ----------------------------------------------------------------------------------------------------------------------
# run_catalogue with a fake explorer and a fake pipeline
# ----------------------------------------------------------------------------------------------------------------------
def _fake_pipeline(calls):
    def run(project, url, task, expected, **kw):
        calls.append({"project": project, "url": url, "task": task, "expected": expected, **kw})
        d = kw["out_base"] / project / kw["run_id"]
        reqs = [{"id": "R1", "text": "[MAG-CART-012] Continue shopping link leads home", "task_quote": "x"},
                {"id": "R2", "text": "Empty cart message", "task_quote": "- [OBS-1] (seen on the live page) ..."},
                {"id": "R3", "text": "Logo is visible", "task_quote": "[TC011] Verify the website logo."}]
        (d / "requirements.json").write_text(json.dumps({"requirements": reqs}))
        cases = [{"id": "C1", "title": "Continue shopping", "requirement_ids": ["R1"]},
                 {"id": "C2", "title": "Empty cart", "requirement_ids": ["R2", "R1"]}]
        (d / "cases.json").write_text(json.dumps({"cases": cases}))
        return {"run_dir": str(d)}
    return run


def test_run_catalogue_explores_composes_and_runs_without_execution(tmp_path):
    calls = []

    def explorer(d, **kw):
        assert kw["url"] == "https://shop.test/checkout/cart/" and kw["allow_hosts"] == ("shop.test",)
        return {"ok": True, "behaviours": [{"id": "OBS-1", "text": '"Shopping Cart": heading "Shopping Cart".'}], "seconds": 1}

    res = cat.run_catalogue("unit", "https://shop.test", "cart", include=["MAG-CART-012", "TC011"], allow_hosts=("shop.test",),
                            out_base=tmp_path, run_id="r1", explorer=explorer, pipeline=_fake_pipeline(calls))
    assert len(calls) == 1 and calls[0]["execute"] is False and calls[0]["url"] == "https://shop.test/checkout/cart/"
    assert "use_judge" not in calls[0]  # there is no AI judge: code gates + the user's own decision
    assert "[OBS-1]" in calls[0]["expected"] and "[MAG-CART-012]" in calls[0]["expected"]
    meta = json.loads((tmp_path / "unit" / "r1" / "catalogue.json").read_text())
    assert [i["id"] for i in meta["items"]] == ["MAG-CART-012", "TC011"] and meta["behaviours"][0]["id"] == "OBS-1"
    assert "links" not in meta and "links" not in res["catalogue"]


def test_run_catalogue_goes_on_without_behaviours_when_the_exploration_fails(tmp_path):
    calls = []

    def broken(d, **kw):
        raise RuntimeError("no browser")

    cat.run_catalogue("unit", "https://shop.test", "cart", include=["TC011"], out_base=tmp_path, run_id="r2", explorer=broken,
                      pipeline=_fake_pipeline(calls))
    meta = json.loads((tmp_path / "unit" / "r2" / "catalogue.json").read_text())
    assert meta["exploration"]["error"].startswith("RuntimeError") and meta["behaviours"] == []
    assert calls and "[OBS-" not in calls[0]["expected"]
    # a real crash must be a loud, distinct warning, not read as "the page had nothing interesting"
    assert "did not complete" in meta["exploration_warning"] and "RuntimeError" in meta["exploration_warning"]


def test_exploration_warning_fires_when_the_model_never_engaged_but_not_on_a_clean_page(tmp_path):
    # Seen live (Context stage): the same flakiness class -- a valid reply with zero tool calls and nothing recorded.
    # The explorer returning normally with no behaviours must still be flagged when it never even tried.
    def never_engaged(d, **kw):
        return {"ok": False, "behaviours": [], "tool_calls": 0}

    cat.run_catalogue("unit", "https://shop.test", "cart", include=["TC011"], out_base=tmp_path, run_id="r3",
                      explorer=never_engaged, pipeline=_fake_pipeline([]))
    meta = json.loads((tmp_path / "unit" / "r3" / "catalogue.json").read_text())
    assert "no tool calls" in meta["exploration_warning"]

    def genuinely_clean(d, **kw):
        return {"ok": False, "behaviours": [], "tool_calls": 14}

    cat.run_catalogue("unit", "https://shop.test", "cart", include=["TC011"], out_base=tmp_path, run_id="r4",
                      explorer=genuinely_clean, pipeline=_fake_pipeline([]))
    meta2 = json.loads((tmp_path / "unit" / "r4" / "catalogue.json").read_text())
    assert "exploration_warning" not in meta2


# ----------------------------------------------------------------------------------------------------------------------
# the live exploration (fake browser tools)
# ----------------------------------------------------------------------------------------------------------------------
class FakeTool:
    def __init__(self, name, handler):
        self.name, self._h = name, handler

    async def run_async(self, *, args, tool_context=None):
        return self._h(args)


PAGE = ('- heading "Shopping Cart" [level=1] [ref=e2]\n- paragraph [ref=e3]: You have no items in your shopping cart.\n'
        '- link "here" [ref=e4]')


def _factory():
    async def factory(launch, recorder):
        def nav(args):
            return {"content": [{"type": "text", "text": f"### Page\n- Page URL: {args.get('url') or 'http://127.0.0.1:9/checkout/cart/'}\n"
                                                         f"### Snapshot r1\n```yaml\n{PAGE}\n```"}], "isError": False}

        raw = {"browser_navigate": nav, "browser_snapshot": nav, "browser_click": nav,
               "browser_network_requests": lambda a: {"content": [{"type": "text", "text": "### Result\n"}]},
               "browser_console_messages": lambda a: {"content": [{"type": "text", "text": "### Result\nTotal messages: 0"}]},
               "browser_take_screenshot": lambda a: {"content": [{"type": "text", "text": "### Result"}]}}
        tools = {n: mx.wrap_tool(FakeTool(n, h), recorder) for n, h in raw.items()}

        async def close():
            return None

        return tools, close
    return factory


def test_explore_page_keeps_behaviours_the_browser_showed_and_rejects_the_rest(tmp_path):
    run = tmp_path / "unit" / "r1"
    run.mkdir(parents=True)
    got = {}

    async def driver(h):
        r = h.recorder
        await h.call("browser_navigate", {"url": "http://127.0.0.1:9/checkout/cart/"})
        got["ok"] = r.record_behaviour("Shopping Cart", "none", 'heading "Shopping Cart" and "You have no items in your shopping cart."',
                                       "display", 1)
        got["class"] = r.record_behaviour(".cart-empty", "none", "the cart is empty", "display", 1)
        got["nocall"] = r.record_behaviour("here", "click", "opens the homepage", "navigation", 7)
        got["dup"] = r.record_behaviour("shopping cart", "None", "again", "display", 1)
        got["quote"] = r.record_behaviour("here", "click", 'opens the homepage with "Welcome to our shop"', "navigation", 1)
        r.finish_exploration("done")

    out = pe.explore_page(run, url="http://127.0.0.1:9/checkout/cart/", area=cat.load_areas()["cart"], driver=driver,
                          tool_factory=_factory(), progress=False)
    assert got["ok"]["ok"] and not got["class"]["ok"] and "not in what the browser returned" in got["class"]["error"]
    assert "cite the browser call" in got["nocall"]["error"] and "already recorded" in got["dup"]["error"]
    assert got["quote"]["ok"] and "Welcome to our shop" in got["quote"]["note"]
    assert [b["id"] for b in out["behaviours"]] == ["OBS-1", "OBS-2"]
    b1, b2 = out["behaviours"]
    assert b1["text"].startswith('"Shopping Cart": heading "Shopping Cart"') and b1["url"] == "http://127.0.0.1:9/checkout/cart/"
    assert b2["text"].startswith('Click "here": opens the homepage') and b2["unconfirmed_quotes"] == ["Welcome to our shop"]
    assert len(out["rejected"]) == 3 and out["finished"] and out["summary"] == "done"
    saved = json.loads((run / "live_explore.json").read_text())
    assert saved["behaviours"] == out["behaviours"] and (run / "artifacts" / "_explore" / "calls.json").is_file()
    assert not (run / "artifacts" / "_mcp" / "_explore").exists()


def test_record_behaviour_refuses_a_result_that_names_the_action_instead_of_its_outcome(tmp_path):
    """Run 20261216-112335, OBS-9: action "click" on "Shop Now", result "(pending - need to click)" - the click was never
    made. The stub became a requirement's own text and then a case quoted it back in a warning as if it were a real fact
    about the site. The agent must do the action and look before it records."""
    run = tmp_path / "unit" / "r1"
    run.mkdir(parents=True)
    got = {}

    async def driver(h):
        r = h.recorder
        await h.call("browser_navigate", {"url": "http://127.0.0.1:9/checkout/cart/"})
        got["pending"] = r.record_behaviour("here", "click", "(pending - need to click)", "navigation", 1)
        got["tbd"] = r.record_behaviour("here", "click", "to be confirmed", "navigation", 1)
        got["needs"] = r.record_behaviour("here", "click", "need to check what opens", "navigation", 1)
        got["real"] = r.record_behaviour("here", "click", "opens the homepage", "navigation", 1)
        r.finish_exploration("done")

    out = pe.explore_page(run, url="http://127.0.0.1:9/checkout/cart/", area=cat.load_areas()["cart"], driver=driver,
                          tool_factory=_factory(), progress=False)
    for key in ("pending", "tbd", "needs"):
        assert not got[key]["ok"] and "names the action" in got[key]["error"], (key, got[key])
    assert got["real"]["ok"]
    assert [b["element"] for b in out["behaviours"]] == ["here"]  # only the real one kept


def test_explore_page_refuses_a_host_that_is_not_allowed(tmp_path):
    from src.execution.browser_session import ExecutionSafetyError

    run = tmp_path / "unit" / "r1"
    run.mkdir(parents=True)
    with pytest.raises(ExecutionSafetyError):
        pe.explore_page(run, url="https://shop.example.com/", area=cat.load_areas()["cart"], tool_factory=_factory(), progress=False)


def test_explorer_denies_cart_and_form_clicks_and_never_allows_writes():
    assert mx.deny_hit(["Add to Cart"], [*pe.EXPLORE_DENY]) and mx.deny_hit(["Subscribe"], [*pe.EXPLORE_DENY])
    prompt = pe.explore_prompt("https://shop.test/checkout/cart/", cat.load_areas()["cart"],
                               cat.select_items("cart", include=["MAG-CART-012"])["chosen"])
    assert "[MAG-CART-012]" in prompt and "do not run them as tests" in prompt


def test_the_page_explorer_skill_exists():
    from src.skill_loader import load_skill

    text = load_skill(pe.SKILL)
    assert "record_behaviour" in text and "finish_exploration" in text and "Never add to cart" in text


# ----------------------------------------------------------------------------------------------------------------------
# the user's decisions
# ----------------------------------------------------------------------------------------------------------------------
def _case(cid, status, **kw):
    review = {"status": status, **({"gate_problems": [{"item": "A1", "code": "x", "detail": "bad"}]} if status == "rejected_by_checks" else {})}
    return TestCase(id=cid, title=f"case {cid}", steps=[Step(action="goto", url="/")],
                    assertions=[Assertion(id="A1", kind="text_contains", expected="x", source="kb", ref="r")], review=review, **kw)


def _run(tmp_path, cases):
    d = tmp_path / "run"
    d.mkdir()
    cs = CaseSet(run_id="r1", project="unit", kb={}, stage={}, task="t", base_url="http://127.0.0.1", cases=cases)
    (d / "cases.json").write_text(cs.model_dump_json(indent=1))
    return d


def test_user_decisions_approve_reject_reset_and_refuse_what_cannot_run(tmp_path):
    from src.qa_gen.agentic.design_stage import content_hash, load_cases

    d = _run(tmp_path, [_case("C1", "pending_review"), _case("C2", "approved"), _case("C3", "rejected_by_checks"),
                        _case("C4", "needs_clarification", needs_clarification="Is it shown?")])
    before = {c.id: content_hash(load_cases(d), c.id) for c in load_cases(d).cases}
    out = ur.apply_decisions(d, {"C1": "approve", "C2": "reject", "C3": "approve", "C4": "approve", "C9": "approve"})
    assert out["changed"] == ["C1", "C2"] and set(out["refused"]) == {"C3", "C4"} and out["unknown"] == ["C9"]
    cs = load_cases(d)
    by = {c.id: c for c in cs.cases}
    assert by["C1"].review["status"] == "approved" and by["C1"].review["auto_status"] == "pending_review"
    assert by["C1"].review["user_decision"]["decision"] == "approve"
    assert by["C2"].review["status"] == "rejected_by_user" and by["C2"].review["auto_status"] == "approved"
    assert {c.id: content_hash(cs, c.id) for c in cs.cases} == before  # a decision never makes an execution stale
    assert "rejected_by_user" in (d / "cases.md").read_text()

    # only the approved case runs
    decisions = ex.decide_cases(cs.cases, only=None, allow_writes=False, missing={})
    assert decisions["C1"] == {"state": "runnable"} and decisions["C2"]["verdict"] == "skipped"
    assert "rejected_by_user" in decisions["C2"]["reason"]

    out = ur.apply_decisions(d, {"C1": "reset", "C2": "reset"})
    by = {c.id: c for c in load_cases(d).cases}
    assert by["C1"].review["status"] == "pending_review" and by["C2"].review["status"] == "approved"
    assert "user_decision" not in by["C1"].review and "auto_status" not in by["C2"].review
    with pytest.raises(ValueError, match="unknown decision"):
        ur.apply_decisions(d, {"C1": "maybe"})


def test_statuses_rows_show_the_ai_status_and_why_a_case_cannot_be_approved(tmp_path):
    from src.qa_gen.agentic.design_stage import load_cases

    d = _run(tmp_path, [_case("C1", "approved"), _case("C3", "rejected_by_checks")])
    rows = {r["id"]: r for r in ur.statuses(load_cases(d))}
    assert rows["C1"]["approvable"] and rows["C1"]["auto_status"] == "approved"
    assert not rows["C3"]["approvable"] and "code checks" in rows["C3"]["not_approvable_reason"]
    assert rows["C3"]["gate_problems"] == "A1: bad"
    assert ur.parse_ids("C1, C2 C3,,") == ["C1", "C2", "C3"]
    assert rows["C1"]["stage"] is None and rows["C1"]["found_by"] is None  # no requirements.json: not a catalogue run


def test_statuses_tell_a_live_explorer_case_apart_from_a_context_one(tmp_path):
    """requirements.json carries, per requirement, whether the live explorer saw it (`live`) or it came from the task /
    catalogue text (context, no `live`). statuses() reads it and tags each case by what its own requirements cite."""
    from src.qa_gen.agentic.design_stage import load_cases

    d = _run(tmp_path, [_case("C1", "approved", requirement_ids=["[OBS-1]"]),
                        _case("C2", "approved", requirement_ids=["[MAG-CART-003]"]),
                        _case("C3", "approved", requirement_ids=["[OBS-1]", "[MAG-CART-003]"]),
                        _case("C4", "approved", requirement_ids=["[UNKNOWN-1]"])])
    (d / "requirements.json").write_text(json.dumps({"requirements": [
        {"id": "[OBS-1]", "live": {"by": "browse", "behaviour": "OBS-1"}},
        {"id": "[MAG-CART-003]", "live": None},
    ]}))
    rows = {r["id"]: r for r in ur.statuses(load_cases(d), run_dir=d)}
    assert rows["C1"]["stage"] == "live" and rows["C1"]["found_by"] == "live (browse)"
    assert rows["C2"]["stage"] == "context" and rows["C2"]["found_by"].startswith("context")
    assert rows["C3"]["stage"] == "mixed" and rows["C3"]["found_by"] == "live + context"
    assert rows["C4"]["stage"] is None  # cites no requirement id this run's requirements.json knows

    assert ur.requirement_stages(d / "no_such_file_here") == {}
    assert ur.case_stage(["[OBS-1]"], {}) is None


def test_a_name_exists_check_on_an_element_found_by_its_name_is_tautological():
    from src.qa_gen.agentic.design_checks import _tautological
    from src.qa_gen.agentic.models import Assertion

    loc = "page.getByRole('link', { name: \"All Products\" })"
    assert _tautological(Assertion(id="A1", kind="accessible_name", target="T1", source="kb", ref="x"), loc)
    assert not _tautological(Assertion(id="A1", kind="accessible_name", target="T1", source="kb", ref="x"), "#nav-toggle")
    assert not _tautological(Assertion(id="A1", kind="accessible_name", target="T1", expected="Menu", source="kb", ref="x"), loc)


# ----------------------------------------------------------------------------------------------------------------------
# the page outline, section coverage and feature answers of the live exploration
# ----------------------------------------------------------------------------------------------------------------------
HOME = ('- banner [ref=e1]:\n'
        '  - img "Shop logo" [ref=e2]\n'
        '  - navigation [ref=e3]:\n'
        '    - link "Home" [ref=e4]\n'
        '    - link "All Products" [ref=e5]\n'
        '- main [ref=e6]:\n'
        '  - heading "Big Sale >>>" [level=1] [ref=e7]\n'
        '  - button "Shop Now" [ref=e8]\n'
        '  - heading "Popular Products" [level=3] [ref=e9]\n'
        '  - link "Engine Oil 1L" [ref=e10]\n'
        '- contentinfo [ref=e11]:\n'
        '  - link "About Us" [ref=e12]\n')


def test_page_outline_cuts_the_page_into_header_menu_blocks_and_footer():
    out = pe.page_outline(HOME)
    assert [(s["id"], s["name"]) for s in out] == [("S1", "Header"), ("S2", "Menu"), ("S3", 'first block ("Big Sale >>>")'),
                                                  ("S4", '"Popular Products"'), ("S5", "Footer")]
    assert out[1]["names"] == ["Home", "All Products"] and out[3]["controls"] == 1
    assert pe.section_of(out, "All Products") == ["S2"] and pe.section_of(out, "Shop Now", "opens the sale") == ["S3"]


def _home_factory(seen_args):
    async def factory(launch, recorder):
        def nav(args):
            seen_args.append(dict(args))
            return {"content": [{"type": "text", "text": f"### Page\n- Page URL: https://shop.test/\n- Page Title: Shop\n"
                                                         f"### Snapshot r1\n```yaml\n{HOME}\n```"}], "isError": False}

        raw = {"browser_navigate": nav, "browser_snapshot": nav, "browser_click": nav,
               "browser_network_requests": lambda a: {"content": [{"type": "text", "text": "### Result\n"}]},
               "browser_console_messages": lambda a: {"content": [{"type": "text", "text": "### Result\nTotal messages: 0"}]},
               "browser_take_screenshot": lambda a: {"content": [{"type": "text", "text": "### Result"}]}}
        tools = {n: mx.wrap_tool(FakeTool(n, h), recorder) for n, h in raw.items()}

        async def close():
            return None

        return tools, close
    return factory


def test_explorer_is_held_once_while_sections_are_left_and_answers_features_with_evidence(tmp_path):
    run = tmp_path / "unit" / "r1"
    run.mkdir(parents=True)
    got, seen_args = {}, []
    items = cat.select_items("homepage", include=["MAG-HOME-004", "MAG-LOC-001"])["chosen"]

    async def driver(h):
        r = h.recorder
        await h.call("browser_navigate", {"url": "https://shop.test/"})
        await h.call("browser_click", {"element": "All Products", "target": "ref=e5"})
        got["b1"] = r.record_behaviour("All Products", "click", "opens a page titled \"404 Not Found\"", "navigation", 2)
        got["f_bad"] = r.record_feature("MAG-HOME-004", True, "Hero slider", 1)
        got["f_ok"] = r.record_feature("MAG-HOME-004", True, "Big Sale >>>", 1)
        got["f_absent_nonote"] = r.record_feature("MAG-LOC-001", False)
        got["f_absent"] = r.record_feature("MAG-LOC-001", False, note="no store or language switcher in the header or footer")
        got["fin1"] = r.finish_exploration("first")
        got["fin2"] = r.finish_exploration("second")

    out = pe.explore_page(run, url="https://shop.test/", area=cat.load_areas()["homepage"], items=items,
                          allow_hosts=("shop.test",), driver=driver, tool_factory=_home_factory(seen_args), progress=False)
    assert seen_args[1]["target"] == "e5"  # `ref=e5` reaches the browser as the ref
    assert got["b1"]["ok"] and any("S5 Footer" in x for x in got["b1"]["sections_not_looked_at"])
    assert not got["f_bad"]["ok"] and got["f_ok"]["ok"] and not got["f_absent_nonote"]["ok"] and got["f_absent"]["ok"]
    assert not got["fin1"]["ok"] and "sections_not_looked_at" in got["fin1"] and got["fin2"]["finished"]
    assert out["features"][0] == {"id": "MAG-HOME-004", "name": "Main banner", "present": True, "element": "Big Sale >>>",
                                  "call": 1, "url": "https://shop.test/"}
    assert out["features"][1]["present"] is False and out["features_not_answered"] == []
    assert out["page_title"] == "Shop" and "S5" in out["sections_not_looked_at"] and "S2" not in out["sections_not_looked_at"]
    assert "record_feature" in pe.explore_prompt("https://shop.test/", cat.load_areas()["homepage"], items)


# ----------------------------------------------------------------------------------------------------------------------
# live findings into the requirements (after the Context stage)
# ----------------------------------------------------------------------------------------------------------------------
def _brief(reqs, not_ui=()):
    from src.qa_gen.agentic.models import ContextBrief

    return ContextBrief(run_id="r", project="unit", mode="task", task="t", kb={}, stage={}, requirements=reqs,
                        not_ui_testable=list(not_ui))


def test_live_requirements_keep_every_live_finding_and_apply_the_feature_answers():
    from src.qa_gen.agentic.models import NotUiTestable, Requirement

    items = cat.select_items("homepage", include=["MAG-HOME-001", "MAG-HOME-004", "MAG-HOME-005", "MAG-LOC-001", "TC033"])["chosen"]
    behaviours = [{"id": "OBS-1", "text": 'Click "All Products": opens "404 Not Found".', "element": "All Products",
                   "action": "click", "result": 'opens "404 Not Found"', "kind": "navigation", "call": 2, "url": "https://shop.test/x"},
                  {"id": "OBS-2", "text": '"Shop logo": is not a link.', "element": "Shop logo", "action": "none",
                   "result": "is not a link", "kind": "display", "call": 1, "url": "https://shop.test/"}]
    exploration = {"features": [{"id": "MAG-HOME-004", "name": "Main banner", "present": True, "element": "Big Sale >>>", "call": 1,
                                 "url": "https://shop.test/"},
                                {"id": "MAG-LOC-001", "name": "Store view", "present": False, "note": "no switcher in header or footer"}],
                   "outline": [{"id": "S1", "name": "Header", "names": ["Shop logo"], "controls": 1}], "page_title": "Shop"}
    task, expected = cat.compose(cat.load_areas()["homepage"], "https://shop.test/", items, behaviours, (), exploration)
    assert '"Big Sale >>>"' in expected and "does not have it (no switcher in header or footer): list it under not_ui_testable" in expected
    assert 'Its title is "Shop"' in task and 'Header: "Shop logo"' in task
    meta = {"url": "https://shop.test/", "items": [it.to_json() for it in items], "behaviours": behaviours,
            "exploration": exploration, "expected": expected}
    brief = _brief([
        Requirement(id="[MAG-HOME-001]", text="[MAG-HOME-001] Homepage loading.", code=["a.phtml:1-2@abc"], pages=["/"]),
        Requirement(id="[MAG-HOME-004]", text="[MAG-HOME-004] Main banner.", status="unclear", unclear_reason="unclear if on the live page"),
        Requirement(id="[MAG-LOC-001]", text="[MAG-LOC-001] Store view / language switcher.", status="unclear"),
        Requirement(id="[OBS-2]", text="[OBS-2] logo is not a link", status="unclear", live={"by": "model"}),
    ], [NotUiTestable(item="[MAG-HOME-004] Main banner", reason="unclear if the banner is on the live page"),
        NotUiTestable(item="[MAG-HOME-005] Promotional sections", reason="no code")])
    done = cat.live_requirements(brief, meta)
    by = {r.id: r for r in brief.requirements}
    assert done == {"behaviour_set_live": ["OBS-2"], "behaviour_added": ["OBS-1"], "feature_seen": ["MAG-HOME-004"],
                    "feature_absent": ["MAG-LOC-001"], "row_added": ["TC033"]}
    assert by["[OBS-1]"].live["behaviour"] == "OBS-1" and by["[OBS-1]"].status == "cited" and by["[OBS-1]"].task_quote in expected
    assert by["[OBS-2]"].status == "cited" and by["[OBS-2]"].live["element"] == "Shop logo"
    assert by["[MAG-HOME-004]"].status == "cited" and by["[MAG-HOME-004]"].live["element"] == "Big Sale >>>"
    # TC033's own line ("Pass: The dropdown opens and closes") is the whole spec; a row added back this way needs no
    # code citation to stay `cited` either (its feature was never checked here, unlike MAG-HOME-004/MAG-LOC-001 above).
    assert "[MAG-LOC-001]" not in by and by["[TC033]"].status == "cited" and by["[MAG-HOME-001]"].live is None
    nut = {n.item.split("]")[0] + "]": n.reason for n in brief.not_ui_testable}
    assert nut == {"[MAG-HOME-005]": "no code", "[MAG-LOC-001]": "not on the live page: no switcher in header or footer"}


def test_run_catalogue_hands_the_pipeline_a_hook_that_adds_the_live_findings(tmp_path):
    calls = []

    def explorer(d, **kw):
        return {"ok": True, "behaviours": [{"id": "OBS-1", "text": '"Shopping Cart": heading "Shopping Cart".'}], "seconds": 1}

    cat.run_catalogue("unit", "https://shop.test", "cart", include=["MAG-CART-012"], out_base=tmp_path, run_id="r3",
                      explorer=explorer, pipeline=_fake_pipeline(calls))
    brief = _brief([])
    calls[0]["after_context"](tmp_path, brief)
    assert [r.id for r in brief.requirements] == ["[OBS-1]", "[MAG-CART-012]"]
    meta = json.loads((tmp_path / "unit" / "r3" / "catalogue.json").read_text())
    assert meta["live_requirements"]["behaviour_added"] == ["OBS-1"]


# ----------------------------------------------------------------------------------------------------------------------
# design checks: a case that asks for a defect, a URL check true before the action, a case the live page contradicts
# ----------------------------------------------------------------------------------------------------------------------
def test_a_case_that_asks_for_the_defect_is_blocked():
    from src.qa_gen.agentic.design_checks import BLOCKING, expects_defect

    bad = TestCase(id="C4", title="Close nav button has no accessible name (defect)", requirement_ids=["R1"],
                   steps=[Step(action="goto", url="/")],
                   assertions=[Assertion(id="A1", kind="accessible_name", target="T16", negate=True, source="kb", ref="x")])
    good = TestCase(id="C2", title="Menu button has an accessible name", requirement_ids=["R1"], steps=[Step(action="goto", url="/")],
                    assertions=[Assertion(id="A1", kind="accessible_name", target="T8", source="kb", ref="x")])
    assert [i for i, _ in expects_defect(bad)] == ["case", "A1"] and expects_defect(good) == []
    assert "expects_defect" in BLOCKING and "url_already_matches" in BLOCKING


def test_a_url_check_that_holds_before_the_click_is_blocked():
    from src.qa_gen.agentic.design_checks import url_already_matches

    def case(start, exp, extra=()):
        return TestCase(id="C3", title="Logo goes home", requirement_ids=["R1"],
                        steps=[Step(action="goto", url=start), Step(action="click", target="the header logo")],
                        assertions=[Assertion(id="A1", kind="url_contains", expected=exp, source="task", ref="q"), *extra])

    assert url_already_matches(case("/", "/"))[0][1] == "url_contains '/' holds on every page"
    assert url_already_matches(case("/brands/", "/brands"))  # the page the case opened already has it
    assert url_already_matches(case("/brands/", "shop.test/")) == []  # from another page: the click must work
    vis = Assertion(id="A2", kind="visible", target="T1", source="task", ref="q")
    assert url_already_matches(case("/brands/", "/brands", [vis])) == []  # another check carries the case


def test_a_url_check_after_a_click_the_live_page_saw_go_nowhere_is_flagged_not_blocked():
    from types import SimpleNamespace

    from src.qa_gen.agentic.design_checks import live_differs
    from src.qa_gen.agentic.models import Requirement

    obs = Requirement(id="[OBS-2]", text="x", live={"by": "browse", "behaviour": "OBS-2", "element": "DRB Car Spares", "action": "click",
                                                   "result": "the header logo image is not a link and clicking it produces no navigation",
                                                   "url": "https://shop.test/"})
    cx = SimpleNamespace(req={"[OBS-2]": obs}, idx=SimpleNamespace(targets={}))
    c = TestCase(id="C3", title="Logo goes home", requirement_ids=["R1"],
                 steps=[Step(action="goto", url="/brands"), Step(action="click", target="the header brand logo image")],
                 assertions=[Assertion(id="A1", kind="url_contains", expected="shop.test/", source="task", ref="q")])
    assert live_differs(c, cx) and live_differs(c, cx)[0][0] == "A1"
    other = c.model_copy(update={"steps": [Step(action="goto", url="/brands"), Step(action="click", target="the Brands menu link")]})
    assert live_differs(other, cx) == []


def test_a_requirement_marked_not_ui_testable_moves_there_instead_of_losing_the_whole_answer():
    """Run 20261216-105602: a 50 KB answer was rejected because three requirements had status "not_ui_testable"."""
    import json
    from src.qa_gen.agentic.researcher import parse_output

    reply = json.dumps({"requirements": [
        {"id": "[TC001]", "text": "Open the page", "status": "cited", "code": ["a.phtml:1-2@abc"]},
        {"id": "[TC034]", "text": "Accordions", "status": "not_ui_testable", "unclear_reason": "no accordion"},
        {"id": "[MAG-LOC-001]", "text": "Store switcher", "status": "not_ui_testable"},
        {"id": "[TC009]", "text": "Favicon", "status": "maybe"}],
        "not_ui_testable": [{"item": "[TC034]", "reason": "No accordion component found on the page"}]})
    out = parse_output(reply)
    assert [r.id for r in out.requirements] == ["[TC001]", "[TC009]"]
    assert out.requirements[1].status == "unclear" and "maybe" in out.requirements[1].unclear_reason
    assert [n.item for n in out.not_ui_testable] == ["[TC034]", "[MAG-LOC-001]"]  # TC034 listed once


def test_a_status_never_seen_before_or_a_bad_source_degrades_that_item_not_the_whole_reply():
    """Belt and suspenders on top of the not_ui_testable fix: ANY future field value pydantic rejects (not just status)
    must cost one requirement, not the batch, so this class of failure cannot recur."""
    import json
    from src.qa_gen.agentic.researcher import parse_output

    reply = json.dumps({"requirements": [
        {"id": "[TC001]", "text": "Open the page", "status": "cited", "code": ["a.phtml:1-2@abc"]},
        {"id": "[TC099]", "text": "Something odd", "status": "needs_followup"},  # a status never seen in any test before
        {"id": "[TC098]", "text": "Bad source", "status": "cited", "source": "guessed"},  # invalid `source` literal
        42,  # not even an object
    ]})
    out = parse_output(reply)
    assert [r.id for r in out.requirements] == ["[TC001]", "[TC099]", "[TC098]", "[unparsed]"]
    assert out.requirements[0].status == "cited"
    for r in out.requirements[1:]:
        assert r.status == "unclear" and r.unclear_reason
