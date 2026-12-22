"""Offline tests of the live probe (stage 2b): merging its answer into ui_map.json, and the executor's wording for an element
that is on the page but never became visible. No browser, no network."""

from __future__ import annotations

import json
from pathlib import Path

from src.qa_gen.agentic import live_probe
from src.qa_gen.agentic.explore_stage import write_map
from src.qa_gen.agentic.models import UiMap, UiTarget


def _run(tmp_path: Path) -> Path:
    m = UiMap(run_id="r", project="p", kb={}, stage={}, targets=[
        UiTarget(id="T1", requirement_ids=["R1"], page="/", name="search box", locator="page.locator('#search')", code=["a.phtml:1-2@abc"]),
        UiTarget(id="T2", page="/x/{term}", locator="page.locator('#y')", code=["a.phtml:1-2@abc"])])
    write_map(m, tmp_path)
    return tmp_path


def test_probe_marks_hidden_target_and_adds_its_opener_as_a_target(tmp_path):
    run = _run(tmp_path)

    def fake(cfg, out):
        c = json.loads(Path(cfg).read_text())
        assert [p["path"] for p in c["pages"]] == ["/"]  # the templated page /x/{term} is not visited
        Path(out).write_text(json.dumps({"pages": {"/": {"status": 200}}, "targets": {"T1": {
            "count": 1, "visible": False, "hidden_by": "visibility:hidden",
            "reveal": {"click": "button.open", "label": "Search", "verified": True}}}}))

    res = live_probe.run_probe(run, "https://shop.test", ["shop.test"], runner=fake)
    assert res["hidden_on_load"] == ["T1"] and res["revealed_by_click"] == ["T1"]
    m = UiMap.model_validate(json.loads((run / "ui_map.json").read_text()))
    t1, opener = m.targets[0], next(t for t in m.targets if t.id == "T3")
    assert t1.live["visible"] is False and t1.navigation == ["click T3 (Search) to show it"]
    assert opener.locator == 'page.locator("button.open")' and opener.code == t1.code and opener.requirement_ids == ["R1"]
    live_probe.run_probe(run, "https://shop.test", ["shop.test"], runner=fake)  # a second probe changes nothing more
    m2 = UiMap.model_validate(json.loads((run / "ui_map.json").read_text()))
    assert len(m2.targets) == 3 and len(m2.targets[0].navigation) == 1


def test_probe_refuses_a_production_host_that_is_not_listed(tmp_path):
    import pytest
    run = _run(tmp_path)
    with pytest.raises(ValueError):
        live_probe.run_probe(run, "https://www.some-real-shop.com", [], runner=lambda c, o: None)


def test_probe_works_with_a_relative_run_folder(tmp_path, monkeypatch):
    (tmp_path / "out").mkdir()
    run = _run(tmp_path / "out")
    monkeypatch.chdir(tmp_path)
    seen = {}

    def fake(cfg, out):
        seen["abs"] = Path(cfg).is_absolute() and Path(out).is_absolute()
        Path(out).write_text(json.dumps({"pages": {}, "targets": {}}))

    live_probe.run_probe(Path("out"), "https://shop.test", ["shop.test"], runner=fake)
    assert seen["abs"]


def test_extract_json_repairs_the_usual_slips_of_a_long_reply():
    from src.qa_gen.agentic.researcher import extract_json
    assert extract_json('{"a": [{"x": 1}\n {"y": 2}], "b": "q" "c": 3}') == {"a": [{"x": 1}, {"y": 2}], "b": "q", "c": 3}
    assert extract_json('{"t": "Click "Search" now", "n": 2}') == {"t": 'Click "Search" now', "n": 2}
    assert extract_json('{"a": [1,2,], "b": {"c": 1,},}') == {"a": [1, 2], "b": {"c": 1}}
    cut = extract_json('{"cases": [{"id": "C1"}, {"id": "C2", "steps": [{"a": 1},')
    assert [c["id"] for c in cut["cases"]] == ["C1", "C2"]
    import pytest
    with pytest.raises(ValueError):
        extract_json('{"a": "x" 5}')


def test_extract_json_escapes_quotes_a_model_copied_from_quoted_ui_text():
    """A task that quotes a message ("Your search returned no results") gets copied into task_quote / page_should with its
    quotes unescaped. Seen live: the researcher's reply failed twice at the same character and the whole stage stopped."""
    from src.qa_gen.agentic.researcher import extract_json
    reply = '''Here it is:
```json
{
  "requirements": [
    {"id": "R5",
     "task_quote": "submitting a non-matching keyword shows "Your search returned no results"",
     "page_should": {"contain": [""Your search returned no results""], "do": ["shows "X", then stops"]},
     "note": "Click "OK", then wait", "status": "cited"}
  ]
}
```'''
    r = extract_json(reply)["requirements"][0]
    assert r["task_quote"] == 'submitting a non-matching keyword shows "Your search returned no results"'
    assert r["page_should"] == {"contain": ['"Your search returned no results"'], "do": ['shows "X", then stops']}
    assert r["note"] == 'Click "OK", then wait' and r["status"] == "cited"
    # a quote the task left open, copied as written: the text keeps it, the next key is intact
    r = extract_json('{"q": "shows "No results", "status": "cited"}')
    assert r == {"q": 'shows "No results', "status": "cited"}
    # in arrays, and already-escaped quotes beside unescaped ones
    assert extract_json('{"a": ["Click "OK", then wait", "b"], "c": "x \\"y\\" and "z""}') == {
        "a": ['Click "OK", then wait', "b"], "c": 'x "y" and "z"'}


def test_valid_json_is_not_changed_by_the_quote_repair():
    import json
    from src.qa_gen.agentic.researcher import _escape_inner_quotes, repair_json
    v = json.dumps({"a": ['x"y', "\\", {"k": 'v,"w":'}], "b": None, "c": [True, -1.5, ""], "d": {"": "}"}})
    assert _escape_inner_quotes(v) == v
    # a cut-off reply with an escaped quote in it: the escape does not end the string
    assert repair_json('{"cases": [{"id": "C1", "t": "a \\"q\\" b"}, {"id": "C2", "steps": [{"a": 1},') == {
        "cases": [{"id": "C1", "t": 'a "q" b'}, {"id": "C2", "steps": [{"a": 1}]}]}


def test_an_unparseable_reply_says_where_and_the_repair_turn_says_how():
    import pytest
    from src.qa_gen.agentic.researcher import extract_json, json_repair_prompt
    with pytest.raises(ValueError) as e:
        extract_json('{"a": "x" 5}')
    assert '⟪HERE⟫5}' in str(e.value) and "line 1 column 11" in str(e.value)
    p = json_repair_prompt(str(e.value))
    assert "⟪HERE⟫" in p and '\\"' in p and "no tool calls" in p and "Reply with ONLY" in p
    assert "double quote" not in json_repair_prompt("1 validation error for X: kind: bad value")


def test_every_stage_repair_turn_passes_the_parser_error_on():
    """The researcher sent a bare "reply with the JSON only", and got the same broken reply back."""
    from pathlib import Path
    from src.qa_gen.agentic import designer, explorer, researcher
    src = Path(researcher.__file__).read_text()
    assert "Reply with ONLY that JSON object now" not in src and "json_repair_prompt(" in src
    err = "JSONDecodeError: Expecting ',' delimiter near a⟪HERE⟫b"
    assert "⟪HERE⟫" in designer.repair_prompt(err) and "double quote" in designer.repair_prompt(err)
    assert "⟪HERE⟫" in explorer._repair_prompt(err) and "double quote" in explorer._repair_prompt(err)


def test_standalone_stage_runners_use_the_models_of_providers_yaml(monkeypatch):
    """testgen-design / -explore alone must pick the same per-stage model as the pipeline. There is no AI judge."""
    from pathlib import Path
    import src.qa_gen.agentic.design_stage as ds, src.qa_gen.agentic.explore_stage as es, src.qa_gen.agentic.context_stage as cs
    for mod, stage in ((ds, "designer"), (es, "explorer"), (cs, "context")):
        assert f'stage_model("{stage}"' in Path(mod.__file__).read_text()


def test_extract_json_expands_repeat_expressions_a_model_wrote_into_the_json():
    from src.qa_gen.agentic.researcher import extract_json
    r = extract_json('{"s": [{"data": "a" + "a".repeat(127)}, {"d": "ab".repeat(3), "e": "x"}]}')
    assert r["s"][0]["data"] == "a" * 128 and r["s"][1] == {"d": "ababab", "e": "x"}


def test_dead_code_route_page_moves_to_the_task_page(tmp_path):
    import json
    from src.qa_gen.agentic import live_probe as lp
    from src.qa_gen.agentic.design_stage import load_map

    (tmp_path / "requirements.json").write_text(json.dumps({"task": "t", "url": "https://x.test/prod.html", "project": "p", "stage": {}, "kb": {}, "mode": "task", "run_id": "r",
                                                            "requirements": []}), encoding="utf-8")
    (tmp_path / "ui_map.json").write_text(json.dumps({"project": "p", "stage": {}, "kb": {}, "mode": "task", "run_id": "r", "pages": [
        {"path": "/catalog/category/view/", "requirement_ids": ["R1"]}, {"path": "/", "requirement_ids": ["R2"]}],
        "targets": [{"id": "T1", "page": "/catalog/category/view/", "locator": "page.locator('a')", "requirement_ids": ["R1"]}]}),
        encoding="utf-8")
    assert lp.remap_dead_pages(tmp_path, ["/catalog/category/view/"]) == "/prod.html"
    m = load_map(tmp_path)
    assert [p.path for p in m.pages] == ["/prod.html", "/"] and m.targets[0].page == "/prod.html"


def test_dead_page_without_a_live_target_page_is_flagged_not_opened(tmp_path):
    import json
    from src.qa_gen.agentic import live_probe as lp
    from src.qa_gen.agentic.design_stage import load_map

    (tmp_path / "requirements.json").write_text(json.dumps({"task": "t", "url": "https://x.test/a/b/", "project": "p", "stage": {}, "kb": {}, "mode": "task", "run_id": "r",
                                                            "requirements": []}), encoding="utf-8")
    (tmp_path / "ui_map.json").write_text(json.dumps({"project": "p", "stage": {}, "kb": {}, "mode": "task", "run_id": "r", "pages": [
        {"path": "/a/b/", "requirement_ids": ["R1"]}], "targets": [{"id": "T1", "page": "/a/b/", "locator": "page.locator('a')", "requirement_ids": ["R1"]}]}),
        encoding="utf-8")
    assert lp.remap_dead_pages(tmp_path, ["/a/b/"]) is None
    m = load_map(tmp_path)
    assert "404" in m.pages[0].note and "404" in m.targets[0].note


def test_a_failed_probe_is_recorded_and_a_target_it_could_not_check_loses_its_old_live_evidence(tmp_path):
    run = _run(tmp_path)
    ok = lambda cfg, out: Path(out).write_text(json.dumps({"pages": {"/": {"status": 200}}, "targets": {"T1": {"count": 1, "visible": True}}}))
    live_probe.run_probe(run, "https://shop.test", ["shop.test"], runner=ok)
    m = UiMap.model_validate(json.loads((run / "ui_map.json").read_text()))
    assert m.targets[0].live["count"] == 1 and m.validation["live"]["ok"] is True
    # the next probe cannot check T1 (its locator errors): the old count must not pass for evidence any more
    bad = lambda cfg, out: Path(out).write_text(json.dumps({"pages": {"/": {"status": 200}}, "targets": {"T1": {"error": "boom"}}}))
    live_probe.run_probe(run, "https://shop.test", ["shop.test"], runner=bad)
    m = UiMap.model_validate(json.loads((run / "ui_map.json").read_text()))
    assert m.targets[0].live == {"probe_error": "boom"}
    res = live_probe.record_probe_failure(run, "node missing")
    m = UiMap.model_validate(json.loads((run / "ui_map.json").read_text()))
    assert res == {"ok": False, "error": "node missing"} and m.validation["live"] == {"ok": False, "error": "node missing"}


def test_a_target_with_a_hidden_copy_is_told_how_many_matches_are_shown_and_an_off_screen_panel_stays_hidden(tmp_path):
    m = UiMap(run_id="r", project="p", kb={}, stage={}, targets=[
        UiTarget(id="T1", page="/", kind="button", name="Menu toggle", locator="page.locator('button.nav-toggle')", code=["a.phtml:1-2@abc"]),
        UiTarget(id="T2", page="/", kind="element", name="sidebar", locator="page.locator('.sidebar')", code=["a.phtml:1-2@abc"])])
    write_map(m, tmp_path)

    def fake(cfg, out):
        Path(out).write_text(json.dumps({"pages": {"/": {"status": 200}}, "targets": {
            "T1": {"count": 2, "visible": True, "shown_count": 1, "checked_matches": 2},
            "T2": {"count": 1, "visible": False, "hidden_by": "off-screen (box at x 1280..1755 in a 1280px window)"}}}))

    res = live_probe.run_probe(tmp_path, "https://shop.test", ["shop.test"], runner=fake)
    got = UiMap.model_validate(json.loads((tmp_path / "ui_map.json").read_text()))
    t1, t2 = got.targets[0], got.targets[1]
    assert "matched 2 elements, only 1 shown in a 1280 px wide window" in (t1.note or "")
    assert t1.live["shown_count"] == 1 and t1.live["visible"] is True
    assert res["hidden_on_load"] == ["T2"] and "off-screen" in t2.live["hidden_by"]


def test_the_probe_describes_an_element_the_way_a_person_names_it():
    from src.qa_gen.agentic.live_probe import describe_in_words as w
    assert w({"role": "button", "name": "Menu", "text": "", "within": ""}) == 'button named "Menu"'
    assert w({"role": "", "name": "", "text": "Contact Us 184 Main Rd", "within": ""}).startswith('container that contains the text "Contact Us')
    assert "no visible name" in w({"role": "button", "name": "", "text": "", "within": "Contact Us"}) and '"Contact Us"' in w({"role": "button", "within": "Contact Us"})
    pinned = w({"role": "link", "name": "", "text": "", "within": "", "pinned": "bottom right"})
    assert "fixed to the bottom right of the window" in pinned and "headed" not in pinned
    assert "headed" not in w({"role": "link", "within": "TurtleWax >>>", "pinned": "bottom right"})
    assert w(None) == ""


def test_a_header_control_is_described_by_the_header_and_its_place_not_by_a_heading_inside_the_header():
    d = {"role": "button", "name": "", "text": "", "within": "", "pinned": "", "landmark": "page header", "where": "top right"}
    out = live_probe.describe_in_words(d)
    assert "in the page header" in out and "top right of the window" in out and "headed" not in out


# ----------------------------------------------------------------------------------------------------------------------
# quoted labels: the probe looks for the texts the task quotes, even when the map has no target to probe
# ----------------------------------------------------------------------------------------------------------------------
def _label_run(tmp_path: Path, targets=()) -> Path:
    write_map(UiMap(run_id="r", project="p", kb={}, stage={}, targets=list(targets)), tmp_path)
    reqs = [
        {"id": "R1", "text": 'Each hero slide has a "Shop Now" button', "task_quote": 'Each hero slide has a "Shop Now" button.',
         "pages": ["/"], "code": ["app/x/home_slider.xml:31-44@abc"]},
        {"id": "R3", "text": 'A "Load More" button is below the products', "pages": ["/"], "code": ["app/x/home_classic.xml:254-272@abc"]},
        {"id": "R2", "text": 'Opening the mini-cart shows "You have no items in your shopping cart."', "pages": ["/"], "code": []},
        {"id": "R4", "text": 'the form at "/checkout/{id}" says "Hello"', "pages": ["/checkout/{id}"], "code": []},
    ]
    (tmp_path / "requirements.json").write_text(json.dumps({"requirements": reqs, "candidate_urls": ["/"], "task": "t"}))
    return tmp_path


def test_requirement_labels_keep_short_quoted_texts_of_fixed_pages_and_drop_sentences(tmp_path):
    run = _label_run(tmp_path)
    assert live_probe.requirement_labels(run) == {"/": {"Shop Now": ["R1"], "Load More": ["R3"]}}


def test_a_page_with_labels_and_no_target_is_still_probed_and_a_shown_label_becomes_a_target(tmp_path):
    run = _label_run(tmp_path)
    seen = {}

    def fake(cfg, out):
        c = json.loads(Path(cfg).read_text())
        seen["pages"] = c["pages"]
        Path(out).write_text(json.dumps({"pages": {"/": {"status": 200, "error": None}}, "targets": {}, "labels": {"/": {
            "Shop Now": {"count": 3, "shown": 3, "role": "link", "locator": "page.getByRole('link', { name: \"Shop Now\" })",
                         "samples": [{"role": "link", "name": "Shop Now", "text": ""}]},
            "Load More": {"count": 0, "shown": 0, "role": None, "locator": None, "samples": []}}}}))

    res = live_probe.run_probe(run, "https://shop.test", ["shop.test"], runner=fake)
    assert seen["pages"] == [{"path": "/", "targets": [], "labels": ["Shop Now", "Load More"]}]
    assert res["labels"] == {"/": {"Shop Now": 3, "Load More": 0}}
    m = UiMap.model_validate(json.loads((run / "ui_map.json").read_text()))
    (t,) = m.targets
    assert t.kind == "link" and t.requirement_ids == ["R1"] and t.code == ["app/x/home_slider.xml:31-44@abc"]
    assert t.locator == "page.getByRole('link', { name: \"Shop Now\" })" and t.live["shown_count"] == 3 and t.live["visible"] is True
    labels = m.validation["live"]["labels"]["/"]
    assert labels["Shop Now"]["says"] == "3 shown (link)" and labels["Shop Now"]["target"] == t.id
    assert "not on the page as loaded" in labels["Load More"]["says"] and "target" not in labels["Load More"]
    live_probe.run_probe(run, "https://shop.test", ["shop.test"], runner=fake)  # a second probe adds no second target
    assert len(UiMap.model_validate(json.loads((run / "ui_map.json").read_text())).targets) == 1


def test_a_label_the_page_does_not_show_adds_a_note_to_the_targets_of_its_requirement(tmp_path):
    run = _label_run(tmp_path, [UiTarget(id="T1", requirement_ids=["R3"], page="/", name="more link", locator="page.locator('a.more')",
                                         code=["a.phtml:1-2@abc"])])

    def fake(cfg, out):
        Path(out).write_text(json.dumps({"pages": {"/": {"status": 200}}, "targets": {"T1": {"count": 0, "visible": False, "matches_nothing": True}},
                                         "labels": {"/": {"Load More": {"count": 0, "shown": 0, "samples": []},
                                                          "Shop Now": {"count": 2, "shown": 0, "samples": []}}}}))

    live_probe.run_probe(run, "https://shop.test", ["shop.test"], runner=fake)
    m = UiMap.model_validate(json.loads((run / "ui_map.json").read_text()))
    assert 'the text "Load More" the task quotes is not on the page as loaded' in (m.targets[0].note or "")
    assert m.validation["live"]["labels"]["/"]["Shop Now"]["says"].startswith("2 on the page but none shown")


def test_the_designer_is_shown_the_live_labels(tmp_path):
    from src.qa_gen.agentic.designer import map_for_prompt

    m = UiMap(run_id="r", project="p", kb={}, stage={}, targets=[], validation={"live": {"labels": {"/": {
        "Shop Now": {"shown": 3, "count": 3, "role": "link", "says": "3 shown (link)", "requirements": ["R1"], "target": "T1"}}}}})
    assert map_for_prompt(m)["live_labels"] == [{"page": "/", "text": "Shop Now", "live": "3 shown (link)", "requirements": ["R1"], "target": "T1"}]


def test_an_unclear_requirement_with_a_shown_live_target_reaches_the_designer_as_live_confirmed():
    from src.qa_gen.agentic.designer import _requirement_for_prompt
    from src.qa_gen.agentic.models import Requirement

    r = Requirement(id="R1", text='has a "Shop Now" button', task_quote="x", status="unclear", unclear_reason="the demo file has none",
                    pages=["/"], code=["a.xml:1-2@abc"])
    t = UiTarget(id="T1", requirement_ids=["R1"], page="/", kind="button", locator="page.getByRole('button')", code=["a.xml:1-2@abc"],
                 note='found by the live probe from the text "Shop Now" the task quotes: 5 shown (button)', live={"visible": True})
    d = _requirement_for_prompt(r, UiMap(run_id="r", project="p", kb={}, stage={}, targets=[t]))
    assert d["status"] == "live_confirmed" and d["unclear_reason"] is None and "T1" in d["live_note"]
    assert _requirement_for_prompt(r, UiMap(run_id="r", project="p", kb={}, stage={}, targets=[]))["status"] == "task_specified"  # never a question


def test_page_outline_reads_components_from_plain_html_semantics():
    from src.qa_gen.agentic.live_probe import page_outline

    html = ('<html><head><title>Tops</title><script>var x="<h1>no</h1>"</script></head><body><h1>Tops</h1><h2>Filters</h2>'
            '<nav aria-label="Breadcrumbs"><a href="/">Home</a><a href="/m">Men</a></nav>'
            '<label for="s">Sort By</label><select id="s" name="order"><option value="p">Position</option><option>Price</option></select>'
            '<button>Add to Cart</button><input type="submit" value="Search"></body></html>')
    o = page_outline(html)
    assert o["title"] == "Tops" and o["headings"] == ["h1: Tops", "h2: Filters"]
    assert o["selects"] == [{"id": "s", "name": "order", "label": "Sort By", "options": ["Position", "Price"]}]
    assert o["navs"] == [{"label": "Breadcrumbs", "links": ["Home", "Men"]}]
    assert "Add to Cart" in o["buttons"] and "Search" in o["buttons"]
    assert page_outline("<<<not html") is not None


def test_a_reply_cut_off_by_tool_call_markup_keeps_the_completed_elements():
    from src.qa_gen.agentic.researcher import extract_json

    cut = '{"targets": [{"id": "T1", "name": "a"}, {"id": "T2", "locator": "page.locator(\'//h1\',\n</function>\n</tool_call>'
    assert extract_json(cut) == {"targets": [{"id": "T1", "name": "a"}]}
    assert extract_json('Here: {"a": 1} thanks') == {"a": 1}


def test_live_controls_seed_a_map_that_has_no_targets_and_link_them_to_requirements(tmp_path):
    import json

    from src.qa_gen.agentic.live_probe import seed_live_controls
    from src.qa_gen.agentic.models import UiMap

    (tmp_path / "requirements.json").write_text(json.dumps({"requirements": [
        {"id": "R1", "text": "Sort control offers Position and Price", "task_quote": ""},
        {"id": "R2", "text": "Newsletter signup", "task_quote": ""}]}), encoding="utf8")
    m = UiMap(run_id="r", project="p", kb={}, stage={}, targets=[])
    rows = [{"role": "combobox", "name": "Sort By", "options": ["Position", "Price"], "count": 1, "in": "main"},
            {"role": "button", "name": "Add to Cart", "options": [], "count": 12, "in": "main"}]
    assert seed_live_controls(m, tmp_path, "https://s.test/tops.html", rows) == 2
    t = {x.name: x for x in m.targets}
    assert t["Sort By"].kind == "field" and t["Sort By"].requirement_ids == ["R1"] and "Position, Price" in t["Sort By"].note
    assert t["Sort By"].locator == 'page.getByRole("combobox", { name: "Sort By" })' and t["Add to Cart"].requirement_ids == []
    assert seed_live_controls(m, tmp_path, "https://s.test/tops.html", rows) == 0  # not twice
