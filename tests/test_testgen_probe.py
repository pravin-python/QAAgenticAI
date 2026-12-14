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


def test_executor_says_hidden_when_the_element_matched_but_never_showed():
    from src.qa_gen.agentic import execute_stage as ex
    src = Path(ex.__file__).read_text()
    assert "hidden_until_interaction" in src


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
