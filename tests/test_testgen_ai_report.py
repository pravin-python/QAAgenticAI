"""The AI report of a catalogue run (`ai_report`): code makes the facts, the model explains them, and a failure never loses the report."""
from __future__ import annotations

import json
from pathlib import Path

from src.qa_gen.agentic import ai_report as ar
from src.qa_gen.agentic import execute_stage as ex
from tests.test_testgen_mcp_exec import _write_run, fake_factory, mk_case

GOOD = """## Summary
The page mostly works. C2 shows a problem.
## Problems found
- C2 ([MAG-HOME-002]): the logo did not lead home.
## Needs a person's look
None.
## What worked
C1 passed.
## Not tested
None.
## Next steps
1. Fix the logo link.
"""


def make_run(tmp_path: Path) -> Path:
    d = tmp_path / "run"
    d.mkdir()
    (d / "catalogue.json").write_text(json.dumps({
        "area": {"label": "Homepage"}, "url": "https://shop.test/",
        "items": [{"id": "MAG-HOME-002", "name": "Logo navigation", "pass": "Redirects to the homepage."}],
        "skipped": [{"id": "MAG-HOME-009", "reason": "needs a login"}],
        "behaviours": [{"id": "OBS-1", "text": "Home link in the header"}]}))
    (d / "cases.json").write_text(json.dumps({"cases": [{"id": "C1", "steps": [{}]}, {"id": "C2", "steps": [{}, {}]}]}))
    (d / "execution.json").write_text(json.dumps({
        "base_url": "https://shop.test", "summary": {"counts": {"pass": 1, "fail_app_bug": 1}},
        "cases": [{"id": "C1", "title": "Home link", "verdict": "pass", "reason": "all checks passed"},
                  {"id": "C2", "title": "Logo navigation", "verdict": "fail_app_bug", "reason": "A1: url is /cart",
                   "failed_asserts": [{"id": "A1", "says": "goes home", "expected": "/", "actual": "/cart"}]}]}))
    (d / "report.md").write_text("# code report\n")
    return d


def test_digest_holds_the_failed_check_and_catalogue_context(tmp_path):
    dg = ar.digest(make_run(tmp_path))
    c2 = next(c for c in dg["cases"] if c["id"] == "C2")
    assert c2["checks_that_failed"][0]["actual"] == "/cart"
    assert dg["not_generated_catalogue_rows"][0]["id"] == "MAG-HOME-009" and dg["counts"] == {"pass": 1, "fail_app_bug": 1}
    assert dg["live_behaviours_seen"][0]["id"] == "OBS-1"


def test_the_report_is_code_header_plus_ai_text_and_the_code_report_is_kept(tmp_path):
    d = make_run(tmp_path)
    prompts = []
    out = ar.write_ai_report(d, ask=lambda p: prompts.append(p) or GOOD, model_label="m:x")
    text = (d / "report.md").read_text()
    assert out["ok"] and "# Report · Homepage" in text and "| C2 | FAIL · app bug |" in text
    assert "PASS 1" in text and "## Problems found" in text and "written by an AI" in text and "model: m:x" in text
    assert (d / "report_data.md").read_text() == "# code report\n"
    assert "Redirects to the homepage." in prompts[0] and out["unknown_ids"] == []


def test_the_counts_come_from_code_not_from_the_model(tmp_path):
    d = make_run(tmp_path)
    ar.write_ai_report(d, ask=lambda p: GOOD.replace("The page mostly works.", "All 40 cases passed."))
    text = (d / "report.md").read_text()
    assert "**Result:** PASS 1, FAIL · app bug 1" in text  # the header is not the model's


def test_an_id_the_run_does_not_have_is_flagged(tmp_path):
    d = make_run(tmp_path)
    out = ar.write_ai_report(d, ask=lambda p: GOOD + "\nAlso C9 and [MAG-HOME-777] failed.")
    assert out["unknown_ids"] == ["C9", "MAG-HOME-777"] and "which this run does not have" in (d / "report.md").read_text()


def test_a_model_failure_keeps_the_code_report_with_one_line_saying_why(tmp_path):
    d = make_run(tmp_path)

    def boom(_p):
        raise TimeoutError("provider down")

    out = ar.write_ai_report(d, ask=boom)
    text = (d / "report.md").read_text()
    assert not out["ok"] and "provider down" in out["error"]
    assert text.startswith("> The AI report could not be written") and text.endswith("# code report\n")


def test_an_answer_without_a_summary_is_not_used(tmp_path):
    d = make_run(tmp_path)
    out = ar.write_ai_report(d, ask=lambda p: "Sorry, I cannot help.")
    assert not out["ok"] and "Summary" in out["error"] and "AI report could not be written" in (d / "report.md").read_text()


def test_secrets_are_redacted_from_the_written_report(tmp_path):
    d = make_run(tmp_path)
    ar.write_ai_report(d, ask=lambda p: GOOD + "\nThe password hunter2 was typed.", redact=lambda t: t.replace("hunter2", "***"))
    assert "hunter2" not in (d / "report.md").read_text()


def _catalogue(run: Path) -> None:
    (run / "catalogue.json").write_text(json.dumps({"area": {"label": "Homepage"}, "url": "http://127.0.0.1:9/"}))


def test_run_execute_writes_the_ai_report_for_a_catalogue_run_only(tmp_path):
    async def driver(h):
        await h.call("browser_navigate", {"url": "http://127.0.0.1:9/brands"})
        h.recorder.record_step(1, "done")
        for a in h.case.assertions:
            h.recorder.record_check(a.id, "verified", observed="Have no brands.")
        h.recorder.finish_case("done")

    opts = {"driver": driver, "tool_factory": fake_factory(), "progress": False}
    plain = _write_run(tmp_path / "plain", [mk_case("C1")])
    res = ex.run_execute(plain, base_url="http://127.0.0.1:9", mcp_options={**opts, "report_ask": lambda p: 1 / 0})
    assert "ai_report" not in res and not (plain / "report_data.md").exists()  # a regular task keeps the code report

    cat = _write_run(tmp_path / "cat", [mk_case("C1")])
    _catalogue(cat)
    res = ex.run_execute(cat, base_url="http://127.0.0.1:9", mcp_options={**opts, "report_ask": lambda p: GOOD})
    assert res["ai_report"]["ok"] and (cat / "report_data.md").is_file()
    assert "## Summary" in (cat / "report.md").read_text() and res["mode"] == "executed"
