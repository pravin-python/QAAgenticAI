"""`qa_kb.py testgen`: asks for URL, task and expected behaviour, then chains stages 1-4 (stages stubbed: no LLM, no KB)."""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from src.qa_gen.agentic import pipeline as pl
from src.qa_gen.agentic.themes import config_issues, project_for_url


def test_task_and_expected_behaviour_become_one_task_text():
    assert pl.compose_task("  Check search  ", "") == "Check search"
    text = pl.compose_task("Check search", "Too short shows 'Minimum Search query length is 3'")
    assert text.startswith("Check search\n\n" + pl.EXPECTED_HEADER + "\n")
    assert text.endswith("Too short shows 'Minimum Search query length is 3'")
    with pytest.raises(ValueError):
        pl.compose_task("   ", "x")


def test_urls_get_a_scheme_and_non_web_addresses_are_refused():
    assert pl.check_url("mycarspares.co.uk/brands") == "https://mycarspares.co.uk/brands"
    assert pl.check_url("http://localhost:8080/") == "http://localhost:8080/"
    for bad in ["", "ftp://host/x", "https://", "javascript:alert(1)"]:
        with pytest.raises(ValueError):
            pl.check_url(bad)


def test_project_is_picked_from_the_site_host(tmp_path, monkeypatch):
    cfg = tmp_path / "testgen.yaml"
    cfg.write_text("projects:\n  car:\n    sites: [https://mycarspares.co.uk]\n"
                   "  wpro:\n    sites: [wpro.example.com, https://shared.example.com]\n"
                   "  other:\n    sites: [https://shared.example.com]\n", encoding="utf-8")
    monkeypatch.setenv("QA_TESTGEN_CONFIG", str(cfg))
    assert project_for_url("https://www.mycarspares.co.uk/brands?x=1") == "car"
    assert project_for_url("wpro.example.com") == "wpro"
    assert project_for_url("https://shared.example.com/") is None  # two projects list it: ask
    assert project_for_url("https://unknown.example.com/") is None
    assert project_for_url("") is None
    # Seen live: a duplicate site host broke project_for_url with no sign of why. Flagged loudly instead of silently.
    issues = config_issues(cfg)
    assert len(issues) == 1 and "shared.example.com" in issues[0] and "wpro" in issues[0] and "other" in issues[0]


def test_config_issues_is_empty_for_a_clean_config(tmp_path):
    cfg = tmp_path / "testgen.yaml"
    cfg.write_text("projects:\n  car:\n    sites: [https://mycarspares.co.uk]\n  wpro:\n    sites: [wpro.example.com]\n",
                   encoding="utf-8")
    assert config_issues(cfg) == []
    assert config_issues(tmp_path / "missing.yaml") == []


def test_pipeline_runs_the_stages_in_order_in_one_run_folder(tmp_path, monkeypatch):
    import src.qa_gen.agentic.context_stage as cs
    import src.qa_gen.agentic.design_stage as ds
    import src.qa_gen.agentic.explore_stage as es
    import src.qa_gen.agentic.live_probe as lp

    calls = []
    monkeypatch.setattr(lp, "run_probe", lambda d, url, hosts: calls.append(("probe", str(d), url)) or {"ok": True})

    def ctx(project, task, url, run_id, out, prov, model, theme):
        calls.append(("context", project, task, url))
        return {"run_dir": str(tmp_path), "path": str(tmp_path / "requirements.json")}

    monkeypatch.setattr(cs, "run_task_context", ctx)
    monkeypatch.setattr(es, "run_explore", lambda d, p, m: calls.append(("explore", str(d))) or {"run_dir": str(d)})
    monkeypatch.setattr(ds, "run_design", lambda d, td, p, m: calls.append(("design", str(d))) or {"run_dir": str(d)})
    seen = []
    res = pl.run_task_pipeline("car", "mycarspares.co.uk", "Check search", "Shows results",
                               report=lambda stage, r: seen.append(stage))
    assert [c[0] for c in calls] == ["context", "explore", "probe", "design"] and seen == ["context", "explore", "probe", "design"]
    assert calls[0][3] == "https://mycarspares.co.uk" and pl.EXPECTED_HEADER in calls[0][2]
    assert calls[1][1] == calls[2][1] == calls[3][1] == str(tmp_path)
    assert res["run_dir"] == str(tmp_path)


def test_stage_numbering_in_the_log_counts_every_stage_that_actually_runs(tmp_path, monkeypatch):
    """The log's "Stage N/M" lines must match the UI's progress strip, which shows 5 steps for a catalogue run (browse,
    context, explore, probe, design): run 20261216-105602 showed "Stage 1/4" in the log while the UI listed 5 stages,
    because the probe ran silently, with no "Stage N/M" line and not counted in the total."""
    import src.qa_gen.agentic.context_stage as cs
    import src.qa_gen.agentic.design_stage as ds
    import src.qa_gen.agentic.explore_stage as es
    import src.qa_gen.agentic.live_probe as lp
    import src.qa_gen.agentic.run_log as rl

    seen = []
    orig = rl.stage_logger

    def spy(name, num, total, **kw):
        seen.append((name, num, total))
        return orig(name, num, total, **kw)

    monkeypatch.setattr(rl, "stage_logger", spy)
    monkeypatch.setattr(lp, "run_probe", lambda d, url, hosts: {"ok": True})
    monkeypatch.setattr(cs, "run_task_context", lambda *a, **k: {"run_dir": str(tmp_path),
                                                                  "path": str(tmp_path / "requirements.json")})
    monkeypatch.setattr(es, "run_explore", lambda d, p, m: {"run_dir": str(d)})
    monkeypatch.setattr(ds, "run_design", lambda d, td, p, m: {"run_dir": str(d)})

    # probe on, no execute: 4 stages total (context, explore, probe, design) - matches the UI's catalogue strip
    pl.run_task_pipeline("car", "mycarspares.co.uk", "Check search", "Shows results")
    assert seen == [("context", 1, 4), ("explore", 2, 4), ("probe", 3, 4), ("design", 4, 4)]

    # probe off: 3 stages, design keeps the last slot (no gap left where probe would have been)
    seen.clear()
    pl.run_task_pipeline("car", "mycarspares.co.uk", "Check search", "Shows results", probe=False)
    assert seen == [("context", 1, 3), ("explore", 2, 3), ("design", 3, 3)]


def test_cli_asks_for_url_task_and_expected_behaviour(monkeypatch):
    import src.cli_qa as cli
    from src.cli import app

    got = {}

    def fake_pipeline(project, url, task, expected, **kw):
        got.update(project=project, url=url, task=task, expected=expected)
        return {"run_dir": "/tmp/run"}

    monkeypatch.setattr(pl, "run_task_pipeline", fake_pipeline)
    monkeypatch.setattr(cli, "tool_list_projects", lambda: {"projects": [{"project_id": "car"}, {"project_id": "wpro"}]})
    monkeypatch.setattr("src.qa_gen.agentic.themes.project_for_url", lambda url: None)
    typed = "\n".join(["not a url://", "mycarspares.co.uk", "nope", "car",
                       "Check the header search:", "too short term shows a message", "",
                       "A 2-letter term shows 'Minimum Search query length is 3'", "", ""])
    res = CliRunner().invoke(app, ["testgen"], input=typed)
    assert res.exit_code == 0, res.output
    assert "not a web address" in res.output and "Unknown project 'nope'" in res.output
    assert "cases.md" in res.output and "cases.json" in res.output and "cases.csv" not in res.output  # the two files of a run
    assert got == {"project": "car", "url": "https://mycarspares.co.uk",
                   "task": "Check the header search:\ntoo short term shows a message",
                   "expected": "A 2-letter term shows 'Minimum Search query length is 3'"}

    # expected behaviour skipped with an empty line; project from the site
    monkeypatch.setattr("src.qa_gen.agentic.themes.project_for_url", lambda url: "car")
    res = CliRunner().invoke(app, ["testgen", "--url", "https://mycarspares.co.uk"], input="Check brands\n\n\n")
    assert res.exit_code == 0, res.output
    assert got["project"] == "car" and got["task"] == "Check brands" and got["expected"] == ""


def test_pipeline_stops_after_a_stage_that_failed_or_found_nothing(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import src.qa_gen.agentic.context_stage as cs
    import src.qa_gen.agentic.design_stage as ds
    import src.qa_gen.agentic.explore_stage as es

    calls = []
    brief = SimpleNamespace(stage={"failed": "the researcher never returned valid JSON"}, requirements=[])
    monkeypatch.setattr(cs, "run_task_context", lambda *a: calls.append("context") or {"run_dir": str(tmp_path), "brief": brief})
    monkeypatch.setattr(es, "run_explore", lambda d, p, m: calls.append("explore") or {
        "run_dir": str(d), "ui_map": SimpleNamespace(stage={}, targets=[], pages=[])})
    monkeypatch.setattr(ds, "run_design", lambda *a, **k: calls.append("design") or {"run_dir": str(tmp_path)})
    res = pl.run_task_pipeline("car", "https://shop.example", "Check search")
    assert calls == ["context"] and res["stopped_after"] == "context" and "never returned" in res["stop_reason"]

    calls.clear()
    brief.stage, brief.requirements = {}, []  # no failure, but nothing to explore
    assert pl.run_task_pipeline("car", "https://shop.example", "Check search")["stopped_after"] == "context"
    calls.clear()
    brief.requirements = [object()]  # requirements, but the explorer mapped nothing
    res = pl.run_task_pipeline("car", "https://shop.example", "Check search")
    assert calls == ["context", "explore"] and res["stopped_after"] == "explore"


def test_cli_reports_a_stopped_pipeline_and_refuses_an_empty_kb(monkeypatch):
    import src.cli_qa as cli
    from src.cli import app

    monkeypatch.setattr(pl, "run_task_pipeline", lambda *a, **k: {"run_dir": "/tmp/run", "stopped_after": "context",
                                                                     "stop_reason": "stage context found no requirements"})
    monkeypatch.setattr(cli, "tool_list_projects", lambda: {"projects": [{"project_id": "car"}]})
    res = CliRunner().invoke(app, ["testgen", "--url", "https://shop.example", "--project", "car", "--task", "x",
                                   "--expected", ""])
    assert res.exit_code == 1 and "Stopped after the context stage" in res.output and "Done." not in res.output

    monkeypatch.setattr(cli, "tool_list_projects", lambda: {"projects": []})
    res = CliRunner().invoke(app, ["testgen", "--url", "https://shop.example"], input="car\ncar\n")
    assert res.exit_code == 2 and "No ingested projects" in res.output


def test_after_context_changes_the_brief_before_the_next_stage_and_it_is_saved(tmp_path, monkeypatch):
    import json

    import src.qa_gen.agentic.context_stage as cs
    import src.qa_gen.agentic.design_stage as ds
    import src.qa_gen.agentic.explore_stage as es
    from src.qa_gen.agentic.models import ContextBrief, Requirement

    brief = ContextBrief(run_id="r", project="car", mode="task", task="t", kb={}, stage={}, requirements=[])
    monkeypatch.setattr(cs, "run_task_context", lambda *a: {"run_dir": str(tmp_path), "brief": brief})
    seen = []
    monkeypatch.setattr(es, "run_explore", lambda d, p, m: seen.append(json.loads((d / "requirements.json").read_text())) or {"run_dir": str(d)})
    monkeypatch.setattr(ds, "run_design", lambda *a, **k: {"run_dir": str(tmp_path)})

    def hook(d, b):
        b.requirements.append(Requirement(id="[OBS-1]", text="seen", live={"by": "browse"}))

    res = pl.run_task_pipeline("car", "https://shop.example", "Check", probe=False, after_context=hook)
    assert "stopped_after" not in res  # the hook's requirement keeps the chain going
    assert [r["id"] for r in seen[0]["requirements"]] == ["[OBS-1]"] and seen[0]["requirements"][0]["live"] == {"by": "browse"}


def test_cli_thorough_flag_defaults_false_and_forwards_true(monkeypatch):
    import src.cli_qa as cli
    from src.cli import app

    seen = []
    monkeypatch.setattr(pl, "run_task_pipeline", lambda *a, **k: seen.append(k.get("thorough")) or {"run_dir": "/tmp/run"})
    monkeypatch.setattr(cli, "tool_list_projects", lambda: {"projects": [{"project_id": "car"}]})
    r1 = CliRunner().invoke(app, ["testgen", "--url", "https://shop.example", "--project", "car", "--task", "x", "--expected", ""])
    r2 = CliRunner().invoke(app, ["testgen", "--url", "https://shop.example", "--project", "car", "--task", "x", "--expected", "", "--thorough"])
    assert r1.exit_code == 0 and r2.exit_code == 0 and seen == [False, True]
