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
    """The researcher and the judge sent a bare "reply with the JSON only", and got the same broken reply back."""
    from pathlib import Path
    from src.qa_gen.agentic import designer, explorer, judge, researcher
    for mod in (researcher, judge):
        src = Path(mod.__file__).read_text()
        assert "Reply with ONLY that JSON object now" not in src and "json_repair_prompt(" in src
    err = "JSONDecodeError: Expecting ',' delimiter near a⟪HERE⟫b"
    assert "⟪HERE⟫" in designer.repair_prompt(err) and "double quote" in designer.repair_prompt(err)
    assert "⟪HERE⟫" in explorer._repair_prompt(err) and "double quote" in explorer._repair_prompt(err)


def test_standalone_stage_runners_use_the_models_of_providers_yaml(monkeypatch):
    """testgen-design / -explore / -judge alone must pick the same per-stage model as the pipeline."""
    from pathlib import Path
    import src.qa_gen.agentic.design_stage as ds, src.qa_gen.agentic.explore_stage as es, src.qa_gen.agentic.context_stage as cs
    for mod, stage in ((ds, "designer"), (ds, "judge"), (es, "explorer"), (cs, "context")):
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
