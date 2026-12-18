"""Offline tests of the tool/agent-run layer shared by the test-generation stages (src/qa_gen/agentic/researcher.py,
src/retrieval/tools.py read_source, src/providers/model_fallback.py, src/providers/temperature.py).

No model, network or database: tools are fakes or the real functions called on a tiny file tree in tmp_path."""

from __future__ import annotations

import asyncio
import random
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from src.providers import model_fallback as mf
from src.qa_gen.agentic import researcher as rs
from src.retrieval import tools as rt

C = "abc1234567"


# ----------------------------------------------------------------------------------------------------------------------
# fakes
# ----------------------------------------------------------------------------------------------------------------------
def fake_read_source(project_id: str, ref: str, start_line: int = 1, end_line: Optional[int] = None) -> Dict[str, Any]:
    """Same parameters as the real read_source."""
    raise AssertionError("the fake pipeline runs its own implementation")


def fake_ui_scan(project_id: str, path: str, around_line: int = 0) -> Dict[str, Any]:
    raise AssertionError("not run")


def fake_search(project_id: str, query: str, scope: str = "all", top_k: int = 8) -> Dict[str, Any]:
    raise AssertionError("not run")


READ = SimpleNamespace(name="read_source", func=rt.read_source)  # the real signature (through @sandboxed's __wrapped__)
SCAN = SimpleNamespace(name="ui_scan", func=fake_ui_scan)
SEARCH = SimpleNamespace(name="search", func=fake_search)


class FakeFiles:
    """read_source / ui_scan over an in-memory file table, with the real range rule; counts executions."""

    def __init__(self, files: Dict[str, int]) -> None:
        self.files = files
        self.executed: List[Dict[str, Any]] = []

    def run(self, tool: Any, args: Dict[str, Any]) -> Dict[str, Any]:
        self.executed.append(dict(args))
        if tool.name == "ui_scan":
            n = self.files[args["path"]]
            return {"file": args["path"], "lines": n, "elements": [{"line": 3, "citation": f"{args['path']}:3-3@{C}"}]}
        path = args["ref"]
        n = self.files[path]
        a, b = rt.resolve_read_range(args.get("start_line"), args.get("end_line"))
        if a > n:
            return {"error": f"{path} has {n} lines; start_line {a} is past the end", "file_lines": n}
        return {"citation": f"{path}:{a}-{min(b, n)}@{C}", "file_lines": n, "content": "..."}


def run_call(kw: Dict[str, Any], tool: Any, args: Dict[str, Any], files: FakeFiles, ctx: Any = None) -> Dict[str, Any]:
    """What ADK does with one function call: before_tool chain (first non-None wins), the tool, after_tool chain."""
    ctx = ctx or SimpleNamespace(invocation_id="inv", function_call_id=f"fc-{id(args)}")
    result = None
    for cb in kw["before_tool_callback"]:
        result = cb(tool=tool, args=args, tool_context=ctx)
        if result is not None:
            break
    if result is None:
        result = files.run(tool, args)
    for cb in kw["after_tool_callback"]:
        if cb(tool=tool, args=args, tool_context=ctx, tool_response=result) is not None:
            break
    return result


def model_request() -> Any:
    from google.genai import types

    cfg = types.GenerateContentConfig(temperature=0.0, tools=[types.Tool(function_declarations=[
        types.FunctionDeclaration(name="read_source", description="d")])])
    return SimpleNamespace(config=cfg, contents=[])


def guarded(budget_calls: int = 30):
    log = rs.CallLog(progress=False, label="t")
    budget = rs.run_budget(budget_calls)
    return log, budget, rs.guarded_callbacks(log, budget)


# ----------------------------------------------------------------------------------------------------------------------
# 1. argument normalisation
# ----------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("alias", ["end", "endLine", "stop", "to", "last_line", "line_end", "line_to", "end_line_number"])
def test_end_aliases_become_end_line(alias):
    args = {"project_id": "p", "ref": "a.php", "start_line": 298, alias: "300"}
    note = rs.ArgNormalizer().normalize(READ, args)
    assert args == {"project_id": "p", "ref": "a.php", "start_line": 298, "end_line": 300}
    assert note["renamed"] == {alias: "end_line"}


@pytest.mark.parametrize("alias", ["start", "from", "line", "first_line", "line_start"])
def test_start_aliases_become_start_line(alias):
    args = {"ref": "a.php", alias: "L12"}
    rs.ArgNormalizer().normalize(READ, args)
    assert args == {"ref": "a.php", "start_line": 12}


def test_ranges_inside_ref_or_lines_and_bad_values():
    n = rs.ArgNormalizer()
    args = {"ref": "/app/x.phtml:14-51@" + C}
    n.normalize(READ, args)
    assert args == {"ref": "app/x.phtml", "start_line": 14, "end_line": 51}
    args = {"ref": "app/x.phtml#L3-L9", "start_line": 20}  # an explicit start wins; the ref is still cleaned
    n.normalize(READ, args)
    assert args == {"ref": "app/x.phtml", "start_line": 20}
    args = {"ref": "x.php", "lines": "12-40"}
    n.normalize(READ, args)
    assert args == {"ref": "x.php", "start_line": 12, "end_line": 40}
    args = {"ref": "x.php", "start_line": "", "end_line": "abc", "colour": "red", "end_line_hint": 4}
    note = n.normalize(READ, args)
    assert args == {"ref": "x.php"} and note["unparsed"] == {"end_line": "abc"}
    assert note["ignored_args"] == {"colour": "red", "end_line_hint": 4}
    args = {"ref": "x.php", "start_line": 40, "end_line": 12}  # reversed
    n.normalize(READ, args)
    assert (args["start_line"], args["end_line"]) == (12, 40)
    args = {"ref": "u_abc123", "start_line": 3}  # unit ids, BRD pages: left alone
    n.normalize(READ, args)
    assert args["ref"] == "u_abc123"


def test_ui_scan_and_search_aliases():
    n = rs.ArgNormalizer()
    args = {"project_id": "p", "template": "app/t/a.phtml:3-9@" + C, "line": "12"}
    n.normalize(SCAN, args)
    assert args == {"project_id": "p", "path": "app/t/a.phtml", "around_line": 12}
    args = {"project_id": "p", "q": "add to cart", "top_k": "5"}
    n.normalize(SEARCH, args)
    assert args == {"project_id": "p", "query": "add to cart", "top_k": 5}
    args = {"project_id": "p", "file": "b.html"}
    n.normalize(SCAN, args)
    assert args["path"] == "b.html"


def test_unknown_tool_params_leave_args_alone():
    args = {"anything": "x", "end": "3"}
    assert rs.ArgNormalizer().normalize(SimpleNamespace(name="mcp_x"), args) == {}
    assert args == {"anything": "x", "end": "3"}


def test_ignored_args_are_logged_and_told_to_the_model():
    log, budget, kw = guarded()
    files = FakeFiles({"a.php": 50})
    res = run_call(kw, READ, {"project_id": "p", "ref": "a.php", "start_line": 1, "end": 9, "why": "x"}, files)
    assert files.executed[0]["end_line"] == 9 and "why" not in files.executed[0]
    assert log.calls[0]["ignored_args"] == {"why": "x"} and log.calls[0]["renamed_args"] == {"end": "end_line"}
    assert "end_line" in res["args_note"] and "'why' is not a parameter" in res["args_note"]


# ----------------------------------------------------------------------------------------------------------------------
# 2. read_source range rule and past-EOF error
# ----------------------------------------------------------------------------------------------------------------------
def test_resolve_read_range():
    assert rt.resolve_read_range(298, None) == (298, 298 + rt.READ_DEFAULT_LINES - 1)
    assert rt.resolve_read_range(298, "300") == (298, 300)
    assert rt.resolve_read_range(300, 298) == (298, 300)
    assert rt.resolve_read_range(None, None) == (1, rt.READ_DEFAULT_LINES)
    assert rt.resolve_read_range(1, 10 ** 6) == (1, rt.READ_MAX_LINES)
    assert rt.split_ref_range("a/b.php:12-40@" + C) == ("a/b.php", 12, 40)
    assert rt.split_ref_range("a/b.php#L7") == ("a/b.php", 7, 7)
    assert rt.split_ref_range("brd_page:12") == ("brd_page:12", None, None)


def _tree(tmp_path: Path, lines: int) -> Path:
    f = tmp_path / "app" / "x.php"
    f.parent.mkdir(parents=True)
    f.write_text("\n".join(f"line {i}" for i in range(1, lines + 1)) + "\n")
    return tmp_path


def test_read_code_lines_reports_file_length_and_past_eof(tmp_path):
    root = _tree(tmp_path, 10)
    out = rt._read_code_lines(root, "app/x.php", C + "000", 20, None)
    assert out == {"error": "app/x.php has 10 lines; start_line 20 is past the end", "file_lines": 10}
    out = rt._read_code_lines(root, "app/x.php", C + "000", 4, None)  # no end: the default window, clipped to the file
    assert out["citation"] == f"app/x.php:4-10@{C}" and out["file_lines"] == 10
    assert out["content"].splitlines()[0] == "4: line 4" and "truncated" not in out
    out = rt._read_code_lines(root, "app/x.php", C + "000", "3", "5")
    assert out["citation"] == f"app/x.php:3-5@{C}" and out["content"].count("\n") == 2
    assert "error" in rt._read_code_lines(root, "app/missing.php", C + "000", 1, None)


# ----------------------------------------------------------------------------------------------------------------------
# 3. ReadOnce
# ----------------------------------------------------------------------------------------------------------------------
def test_read_once_keys_paths_in_one_spelling_and_unions_ranges():
    once = rs.ReadOnce(free_repeats=10)
    once.after_tool(READ, {"ref": "a.php", "start_line": 1, "end_line": 50}, None, {"citation": f"a.php:1-50@{C}"})
    once.after_tool(READ, {"ref": "a.php", "start_line": 51, "end_line": 100}, None, {"citation": f"a.php:51-100@{C}"})
    for ref in ("a.php", "/a.php", f"a.php@{C}", "./a.php", "a.php:40-60"):
        hit = once.before_tool(READ, {"ref": ref, "start_line": 40, "end_line": 60}, None)
        assert hit and hit["already_read"] and hit["citation"] == f"a.php:40-60@{C}", ref
    assert once.before_tool(READ, {"ref": "a.php", "start_line": 90, "end_line": 120}, None) is None
    hit = once.before_tool(READ, {"ref": "a.php:45-47"}, None)  # range only inside the ref (not normalised yet)
    assert hit["citation"] == f"a.php:45-47@{C}"


def test_read_once_clips_to_the_file_length():
    # Seen live: a 63-line file re-read as 1-300 was never matched (stored 1-63).
    once = rs.ReadOnce(free_repeats=10)
    once.after_tool(READ, {"ref": "t.phtml", "start_line": 1}, None, {"citation": f"t.phtml:1-63@{C}", "file_lines": 63})
    assert once.before_tool(READ, {"ref": "t.phtml", "start_line": 1}, None)["citation"] == f"t.phtml:1-63@{C}"
    assert once.before_tool(READ, {"ref": "t.phtml", "start_line": 14, "end_line": 900}, None)["citation"] == f"t.phtml:14-63@{C}"
    assert once.before_tool(READ, {"ref": "t.phtml", "start_line": 64}, None) is None  # past the end: the tool explains


def test_ui_scan_then_read_source_returns_the_text():
    # ui_scan returns element rows, not the template text (PHP branches, messages, scripts): a later read_source of the
    # same file must run, not be answered "the text is earlier in this conversation" (review finding 2/9; this test used
    # to lock in the opposite).
    log, budget, kw = guarded()
    files = FakeFiles({"app/t/form.phtml": 80})
    run_call(kw, SCAN, {"project_id": "p", "path": "app/t/form.phtml"}, files)
    res = run_call(kw, READ, {"project_id": "p", "ref": "/app/t/form.phtml", "start_line": 10, "end": "30"}, files)
    assert not res.get("already_read") and res["citation"] == f"app/t/form.phtml:10-30@{C}" and res["content"]
    assert len(files.executed) == 2 and budget.used() == 2 and log.read_once.repeats == 0
    assert not rs.is_forced(log)
    again = run_call(kw, READ, {"project_id": "p", "ref": "app/t/form.phtml", "start_line": 12, "end_line": 20}, files)
    assert again["already_read"]  # what read_source returned is a repeat


def test_ref_range_survives_a_default_start_line():
    n = rs.ArgNormalizer()
    args = {"ref": "app/x.phtml:420-470", "start_line": 1, "end_line": None}  # the declared defaults, sent by the model
    note = n.normalize(READ, args)
    assert args == {"ref": "app/x.phtml", "start_line": 420, "end_line": 470}
    assert note["renamed"] == {"ref range": "start_line/end_line"}
    args = {"ref": "app/x.phtml:420-470", "start_line": "1"}
    n.normalize(READ, args)
    assert (args["start_line"], args["end_line"]) == (420, 470)
    args = {"ref": "app/x.phtml:420-470", "start_line": 1, "end_line": 30}  # an explicit range wins
    n.normalize(READ, args)
    assert args == {"ref": "app/x.phtml", "start_line": 1, "end_line": 30}
    args = {"ref": "app/x.phtml:420-470"}
    assert n.normalize(READ, args) == {} and (args["start_line"], args["end_line"]) == (420, 470)
    # read_source treats start_line 0 (or a negative / non-numeric one) as missing, so the ref range applies
    for zero in (0, "0", -3, None, "n/a"):
        args = {"ref": "app/x.phtml:420-470", "start_line": zero, "end_line": None}
        n.normalize(READ, args)
        assert (args["start_line"], args["end_line"]) == (420, 470), zero
    args = {"ref": "app/x.phtml:420-470", "start_line": 5}  # a real start_line is the model's own choice
    n.normalize(READ, args)
    assert args["start_line"] == 5


# ----------------------------------------------------------------------------------------------------------------------
# 4. LoopGuard and force_final: the exact S4 designer loop
# ----------------------------------------------------------------------------------------------------------------------
def test_s4_designer_loop_is_normalised_detected_and_forces_the_final_answer():
    # D3-S4-car-search.log #17-#30: read_source {start_line: 298, end: "300"} 15 times; 'end' was dropped by ADK, the tool
    # used its old fixed default 300 and the repeat cache another default, so nothing matched and every call was charged.
    log, budget, kw = guarded(30)
    path = "app/code/V/M/Block/Result.php"
    files = FakeFiles({path: 338})
    results = [run_call(kw, READ, {"project_id": "p", "ref": path, "start_line": 298, "end": "300"}, files)
               for _ in range(15)]
    assert files.executed == [{"project_id": "p", "ref": path, "start_line": 298, "end_line": 300}]  # run once
    assert results[0]["citation"] == f"{path}:298-300@{C}"
    assert all(r.get("repeated_call") for r in results[1:]) and results[1]["citation"] == f"{path}:298-300@{C}"
    assert budget.used() == 1 and rs.is_forced(log) and "identical read_source" in log.final_forced
    assert log.loop_guard.trips == 14 and sum(c.get("skipped") == "repeated_call" for c in log.calls) == 14
    req = model_request()
    kw["before_model_callback"](callback_context=SimpleNamespace(invocation_id="inv"), llm_request=req)
    assert req.config.tools is None and "STOP USING TOOLS" in req.contents[-1].parts[0].text
    assert "JSON" in req.contents[-1].parts[0].text


def test_same_result_for_different_args_forces_final():
    log, budget, kw = guarded()
    files = FakeFiles({"a.php": 20})
    run_call(kw, READ, {"project_id": "p", "ref": "a.php", "start_line": 5, "end_line": 900}, files)
    assert not rs.is_forced(log)
    # a different request whose clipped result is the same lines: the file length is known, so ReadOnce answers it
    res = run_call(kw, READ, {"project_id": "p", "ref": "a.php", "start_line": 5, "end_line": 400}, files)
    assert res["already_read"] and not rs.is_forced(log)
    # two different searches returning the same thing
    res1 = {"results": [{"citation": "x.php:1-2"}]}
    guard = log.loop_guard
    guard.after_tool(SEARCH, {"query": "a"}, None, dict(res1))
    second = dict(res1)
    guard.after_tool(SEARCH, {"query": "b"}, None, second)
    assert rs.is_forced(log) and "same result" in log.final_forced and "loop_note" in second


QUERY = SimpleNamespace(name="query_facts")


def test_two_different_lookups_that_find_nothing_are_not_a_loop():
    log, budget, kw = guarded()
    guard = log.loop_guard
    empty_files = {"count": 0, "returned": 0, "truncated": False, "files": [], "definition": "Indexed files."}
    empty_list = {"kind": "routes", "count": 0, "items": [], "by_tier": {}, "disabled_modules": [], "scope": "all"}
    for flt in ("brand", "carbrand", "manufacturer"):
        guard.after_tool(QUERY, {"query_type": "files", "filter": flt}, None, dict(empty_files))
        guard.after_tool(QUERY, {"query_type": "routes", "filter": flt}, None, dict(empty_list))
    guard.after_tool(SEARCH, {"query": "a"}, None, {"results": [], "degraded": ["x"]})
    guard.after_tool(SEARCH, {"query": "b"}, None, {"results": [], "degraded": ["x"]})
    assert not rs.is_forced(log) and guard.trips == 0
    assert rs.is_empty_result(empty_files) and not rs.is_empty_result({"count": 2, "modules": [{"m": 1}]})
    hits = {"count": 3, "modules": [{"m": 1}]}  # the same NON-empty answer for two filters is still a loop
    guard.after_tool(QUERY, {"query_type": "modules", "filter": "a"}, None, dict(hits))
    guard.after_tool(QUERY, {"query_type": "modules", "filter": "b"}, None, dict(hits))
    assert rs.is_forced(log)


def test_one_identical_retry_after_an_error_is_allowed():
    log, budget, kw = guarded()
    guard = log.loop_guard
    args = {"project_id": "p", "ref": "a.php", "start_line": 1, "end_line": 40}
    failing = {"error": "OperationalError: server closed the connection"}
    assert guard.before_tool(READ, dict(args), None) is None
    guard.after_tool(READ, dict(args), None, dict(failing))
    assert guard.before_tool(READ, dict(args), None) is None and not rs.is_forced(log)  # the retry runs
    guard.after_tool(READ, dict(args), None, dict(failing))  # fails again: a persistent error
    out = guard.before_tool(READ, dict(args), None)
    assert out["repeated_call"] and rs.is_forced(log)
    # after a successful retry the next identical call is a repeat as before
    log2, _b, _kw = guarded()
    g2 = log2.loop_guard
    assert g2.before_tool(READ, dict(args), None) is None
    g2.after_tool(READ, dict(args), None, dict(failing))
    assert g2.before_tool(READ, dict(args), None) is None
    g2.after_tool(READ, dict(args), None, {"citation": f"a.php:1-40@{C}", "content": "x"})
    assert g2.before_tool(READ, dict(args), None)["repeated_call"]


def test_ui_scan_with_another_around_line_and_the_same_elements_is_not_a_loop():
    log, budget, kw = guarded()
    files = FakeFiles({"app/t/list.phtml": 107})
    first = run_call(kw, SCAN, {"project_id": "p", "path": "app/t/list.phtml"}, files)
    second = run_call(kw, SCAN, {"project_id": "p", "path": "app/t/list.phtml", "around_line": 40}, files)
    assert first["elements"] == second["elements"] and len(files.executed) == 2
    assert not rs.is_forced(log) and "around_line" in second["loop_note"] and "Tools are now closed" not in second["loop_note"]
    third = run_call(kw, SCAN, {"project_id": "p", "path": "app/t/list.phtml", "around_line": 90}, files)
    assert rs.is_forced(log) and "Tools are now closed" in third["loop_note"]  # a second view-only repeat is a loop
    # a different file with the same rows is not a view-only repeat: the old rule applies
    log2, _b, kw2 = guarded()
    files2 = FakeFiles({"a.phtml": 10, "b.phtml": 10})
    files2.run = lambda tool, args: {"file": "x", "lines": 10, "elements": [{"line": 3}]}  # type: ignore[assignment]
    run_call(kw2, SCAN, {"project_id": "p", "path": "a.phtml"}, files2)
    run_call(kw2, SCAN, {"project_id": "p", "path": "b.phtml"}, files2)
    assert rs.is_forced(log2)


def test_grant_calls_lifts_a_forced_answer_and_new_round_forgets_calls():
    log, budget, kw = guarded(10)
    rs.force_final(log, "test")
    assert rs.is_forced(log) and budget.max_calls == 0
    rs.grant_calls(log, 5)
    assert not rs.is_forced(log) and budget.max_calls == 5
    files = FakeFiles({"a.php": 20})
    run_call(kw, READ, {"project_id": "p", "ref": "a.php", "start_line": 1, "end_line": 5}, files)
    log.loop_guard.new_round()
    res = run_call(kw, READ, {"project_id": "p", "ref": "a.php", "start_line": 1, "end_line": 5}, files)
    assert res.get("already_read") and not rs.is_forced(log)  # ReadOnce answers; no loop in the new round yet


def test_budget_exhaustion_still_uses_the_budget_message():
    log, budget, kw = guarded(1)
    files = FakeFiles({"a.php": 900})
    run_call(kw, READ, {"project_id": "p", "ref": "a.php", "start_line": 1, "end_line": 5}, files)
    run_call(kw, READ, {"project_id": "p", "ref": "a.php", "start_line": 600, "end_line": 605}, files)
    req = model_request()
    kw["before_model_callback"](callback_context=SimpleNamespace(invocation_id="inv"), llm_request=req)
    assert req.config.tools is None and "TOOL BUDGET EXHAUSTED" in req.contents[-1].parts[0].text


# ----------------------------------------------------------------------------------------------------------------------
# 5./6. tool errors, callback safety, LlmAgent wiring
# ----------------------------------------------------------------------------------------------------------------------
def test_tool_error_callback_names_the_expected_args():
    out = rs.tool_error_callback(READ, {"start_line": "x"}, None, ValueError("invalid literal for int()"))
    assert out["error"] == "ValueError: invalid literal for int()"
    assert out["expected_args"] == ["project_id", "ref", "start_line", "end_line"]


def test_guarded_callbacks_never_raise_and_fit_llm_agent():
    from google.adk.agents import LlmAgent

    log, budget, kw = guarded()
    assert log.read_once and log.loop_guard and log.normalizer and log.budget is budget
    assert rs.supports_on_tool_error() and kw["on_tool_error_callback"] is rs.tool_error_callback
    boom = SimpleNamespace(name="read_source", func=rt.read_source)
    for cb in kw["before_tool_callback"]:  # args that are not a dict: every callback falls back to None
        assert cb(tool=boom, args=None, tool_context=None) is None
    agent = LlmAgent(name="t", model="gemini-2.0-flash", instruction="x", tools=[fake_read_source], **kw)
    assert len(agent.canonical_before_tool_callbacks) == 4 and len(agent.canonical_on_tool_error_callbacks) == 1


# ----------------------------------------------------------------------------------------------------------------------
# 7. time: Deadline, back-off accounting, run_bounded, throttle
# ----------------------------------------------------------------------------------------------------------------------
class Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


def test_deadline_excludes_paused_and_backoff_time():
    clock = Clock()
    d = rs.Deadline(60, hard_factor=2.5, clock=clock)
    clock.t += 20
    d.add_wait(15)  # a 429 back-off
    assert d.active() == pytest.approx(5)
    with d.paused():  # e.g. the judge
        clock.t += 100
        d.add_wait(30)  # waits inside a pause are not subtracted twice
        assert d.active() == pytest.approx(5)
    assert d.active() == pytest.approx(5) and not d.soft_reached()
    clock.t += 55
    assert d.soft_reached() and d.active() == pytest.approx(60)
    # the hard cap counts ACTIVE time too (175 s wall, 60 s active): waits and pauses do not use it up (finding 4; this
    # assertion was hard_remaining() == 0 when the cap was wall time)
    assert d.hard_seconds == 150 and d.hard_remaining() == pytest.approx(90)
    s = d.summary()
    assert s["rate_limit_wait_s"] == 15 and s["paused_s"] == 100 and s["wall_s"] == 175
    clock.t += 90
    assert d.hard_remaining() == 0


def test_backoff_sleeps_are_reported_to_the_run_deadline(monkeypatch):
    monkeypatch.setenv("QA_LLM_RPM", "0")
    mf.reset()

    class RateLimitError(Exception):
        status_code = 429

        def __init__(self, msg: str, retry_after: Optional[str] = None) -> None:
            super().__init__(msg)
            self.headers = {"Retry-After": retry_after} if retry_after else {}

    attempts = {"n": 0}

    async def factory():
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise RateLimitError("429 Too Many Requests", retry_after="3")
        yield "answer"

    slept: List[float] = []

    async def fake_sleep(s: float) -> None:
        slept.append(s)

    clock = Clock()
    d = rs.Deadline(10, clock=clock)
    req = SimpleNamespace(config=SimpleNamespace(seed=None))

    async def go():
        token = mf.use_wait_meter(d)
        try:
            return [r async for r in mf.call_with_retries(factory, req, "m", sleep=fake_sleep, rng=random.Random(1))]
        finally:
            mf.release_wait_meter(token)

    assert asyncio.run(go()) == ["answer"]
    assert len(slept) == 2 and all(3 <= s < 4 for s in slept)  # Retry-After honoured, plus < 1 s jitter
    assert d.waited == pytest.approx(sum(slept), abs=0.05)  # + the (instant) failed attempts
    clock.t += 10
    assert d.active() == pytest.approx(10 - sum(slept), abs=0.05)


def test_a_failed_attempt_s_own_time_is_a_wait_too():
    """A request that hangs until the provider timeout is provider time: the Deadline must not charge it to the run."""
    class APITimeoutError(Exception):
        pass

    attempts = {"n": 0}

    async def factory():
        attempts["n"] += 1
        if attempts["n"] == 1:
            await asyncio.sleep(0.2)  # the request hangs, then times out
            raise APITimeoutError("Request timed out")
        yield "answer"

    async def fake_sleep(s: float) -> None:
        pass

    d = rs.Deadline(10)
    req = SimpleNamespace(config=SimpleNamespace(seed=None))

    async def go():
        token = mf.use_wait_meter(d)
        try:
            return [r async for r in mf.call_with_retries(factory, req, "m", sleep=fake_sleep, rng=random.Random(1))]
        finally:
            mf.release_wait_meter(token)

    assert asyncio.run(go()) == ["answer"]
    assert d.waited >= 0.2


def test_transient_classification_and_retry_after():
    class E(Exception):
        def __init__(self, msg, status=None, headers=None):
            super().__init__(msg)
            self.status_code = status
            self.headers = headers or {}

    assert mf.is_transient_error(E("x", 429)) and mf.is_transient_error(E("x", 503))
    assert mf.is_transient_error(asyncio.TimeoutError())
    assert not mf.is_transient_error(E("context length exceeded", 400))
    assert not mf.is_transient_error(E("bad", 400)) and not mf.is_transient_error(E("unauthorized", 401))
    assert mf.retry_after_seconds(E("x", 429, {"retry-after": "12"})) == 12
    assert mf.retry_after_seconds(E("x", 429, {"retry-after-ms": "1500"})) == 1.5
    assert mf.retry_after_seconds(E("Rate limited, retry after 7 seconds", 429)) == 7
    assert mf.retry_after_seconds(E("x", 429)) is None
    assert mf.backoff_delay(0, None, random.Random(0)) < mf.backoff_delay(4, None, random.Random(0))


def test_non_transient_errors_are_not_retried_and_retries_stop(monkeypatch):
    monkeypatch.setenv("QA_LLM_RPM", "0")
    mf.reset()

    class Bad(Exception):
        status_code = 400

    class Busy(Exception):
        status_code = 503

    calls = {"n": 0}

    def factory_of(exc):
        async def factory():
            calls["n"] += 1
            raise exc
            yield  # pragma: no cover

        return factory

    async def no_sleep(_s):
        return None

    async def drain(f, retries):
        return [r async for r in mf.call_with_retries(f, SimpleNamespace(config=None), "m", retries=retries, sleep=no_sleep)]

    with pytest.raises(Bad):
        asyncio.run(drain(factory_of(Bad("x")), 5))
    assert calls["n"] == 1
    calls["n"] = 0
    with pytest.raises(Busy):
        asyncio.run(drain(factory_of(Busy("overloaded")), 2))
    assert calls["n"] == 3


def test_run_bounded_sets_the_meter_and_enforces_the_hard_cap(monkeypatch):
    log = rs.CallLog(progress=False)

    async def fake_run(agent, flow):
        return await flow(None)

    monkeypatch.setattr(rs, "_run", fake_run)
    d = rs.Deadline(100)

    async def flow(_turn):
        mf.record_wait(4.0)  # what the model wrapper does after a back-off sleep
        return "ok"

    assert asyncio.run(rs.run_bounded(object(), flow, d, log)) == "ok"
    assert log.deadline is d and d.waited == pytest.approx(4.0)

    async def stuck(_turn):
        await asyncio.sleep(3600)

    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(rs.run_bounded(object(), stuck, rs.Deadline(0.04, hard_factor=2.5), log))


def test_provider_waits_and_pauses_do_not_trigger_the_hard_cap():
    # Live: 75-85 % of a run's time was 429 back-off; a wall-time cap of 2.5 x seconds fired before the soft limit and
    # cancelled the turn. Here the run spends 0.8 s waiting / paused against a 0.3 s hard cap and still finishes.
    log = rs.CallLog(progress=False)
    d = rs.Deadline(0.3, hard_factor=1.0)

    async def flow(_turn):
        for _ in range(4):
            t0 = asyncio.get_running_loop().time()
            await asyncio.sleep(0.1)
            mf.record_wait(asyncio.get_running_loop().time() - t0)  # a back-off sleep, reported by the model wrapper
        with d.paused():  # e.g. the judge
            await asyncio.sleep(0.4)
        return "ok"

    async def fake_run(agent, flow_):
        return await flow_(None)

    orig = rs._run
    rs._run = fake_run
    try:
        assert asyncio.run(rs.run_bounded(object(), flow, d, log)) == "ok"
    finally:
        rs._run = orig
    assert d.wall() > d.hard_seconds and d.active() < d.hard_seconds


def test_hard_cap_reserve_forces_the_answer_when_the_factor_is_one():
    log, budget, kw = guarded()
    clock = Clock()
    log.deadline = rs.Deadline(100, hard_factor=1.0, clock=clock)
    clock.t += 50
    req = model_request()
    kw["before_model_callback"](callback_context=SimpleNamespace(invocation_id="i"), llm_request=req)
    assert req.config.tools is not None
    clock.t += 41  # 9 s of active time left < the 10 % reserve
    req = model_request()
    kw["before_model_callback"](callback_context=SimpleNamespace(invocation_id="i"), llm_request=req)
    assert req.config.tools is None and "hard time limit" in log.final_forced


def test_soft_deadline_forces_the_final_answer_at_the_next_model_request():
    log, budget, kw = guarded()
    clock = Clock()
    log.deadline = rs.Deadline(30, clock=clock)
    req = model_request()
    kw["before_model_callback"](callback_context=SimpleNamespace(invocation_id="i"), llm_request=req)
    assert req.config.tools is not None and not rs.is_forced(log)
    clock.t += 31
    req = model_request()
    kw["before_model_callback"](callback_context=SimpleNamespace(invocation_id="i"), llm_request=req)
    assert req.config.tools is None and "time limit" in log.final_forced
    rs.grant_calls(log, 5)  # a later round asks for calls: the deadline forces the answer again
    req = model_request()
    kw["before_model_callback"](callback_context=SimpleNamespace(invocation_id="i"), llm_request=req)
    assert req.config.tools is None


def test_researcher_skips_the_revision_after_the_soft_limit(monkeypatch):
    monkeypatch.setattr(rs, "run_seconds", lambda: 0)
    replies = ['{"requirements": [{"id": "R1", "text": "a", "task_quote": "needs a name", "code": ["x.php:1@abc1234567"]}]}']
    prompts: List[str] = []

    async def turn(text):
        prompts.append(text)
        return replies[len(prompts) - 1]

    async def fake_run(agent, flow):
        return await flow(turn)

    monkeypatch.setattr(rs, "build_researcher", lambda *a, **k: object())
    monkeypatch.setattr(rs, "_run", fake_run)
    out, info = rs.research_task("p", "needs a name", None, {"commit": C}, lambda o: ["R1: fix it"])
    assert out is not None and len(prompts) == 1
    assert "revision round was skipped" in info["errors"][-1]["error"] and "active_s" in info["time"]


def test_throttle_spaces_requests():
    clock = Clock()
    th = mf.Throttle(rpm=60, burst=1, clock=clock)
    assert [th.reserve(), th.reserve(), th.reserve()] == [0.0, 1.0, 2.0]
    clock.t += 10
    assert th.reserve() == 0.0
    th2 = mf.Throttle(rpm=30, burst=2, clock=clock)
    assert [th2.reserve(), th2.reserve(), th2.reserve()] == [0.0, 0.0, 2.0]
    assert mf.Throttle(rpm=0).reserve() == 0.0


def test_throttle_from_env_waits_and_records(monkeypatch):
    mf.reset()
    monkeypatch.setenv("QA_LLM_RPM", "120")
    assert mf.throttle_for("base") is mf.throttle_for("base")
    monkeypatch.setenv("QA_LLM_RPM", "0")
    assert mf.throttle_for("base") is None
    monkeypatch.setenv("QA_LLM_RPM", "600")  # 0.1 s apart
    slept: List[float] = []

    async def fake_sleep(s):
        slept.append(s)

    d = rs.Deadline(100)

    async def go():
        token = mf.use_wait_meter(d)
        try:
            for _ in range(3):
                await mf.throttle_wait("other", fake_sleep)
        finally:
            mf.release_wait_meter(token)

    asyncio.run(go())
    assert len(slept) == 2 and d.waited == pytest.approx(sum(slept))
    mf.reset()


# ----------------------------------------------------------------------------------------------------------------------
# 8. seed
# ----------------------------------------------------------------------------------------------------------------------
def test_factual_config_seed(monkeypatch):
    from src.providers.temperature import factual_generate_config

    monkeypatch.delenv("QA_LLM_SEED", raising=False)
    cfg = factual_generate_config()
    assert cfg.temperature == 0.0 and cfg.seed == 7
    monkeypatch.setenv("QA_LLM_SEED", "off")
    assert factual_generate_config().seed is None
    monkeypatch.setenv("QA_LLM_SEED", "11")
    assert factual_generate_config().seed == 11
    assert factual_generate_config(seed=3).seed == 3


def test_seed_rejection_retries_once_without_seed_and_is_remembered(monkeypatch):
    monkeypatch.setenv("QA_LLM_RPM", "0")
    mf.reset()

    class BadRequestError(Exception):
        status_code = 400

    seen: List[Optional[int]] = []

    def make_factory(req):
        async def factory():
            seen.append(req.config.seed)
            if req.config.seed is not None:
                raise BadRequestError("Unsupported parameter: 'seed' is not supported with this model")
            yield "ok"

        return factory

    async def drain(req):
        return [r async for r in mf.call_with_retries(make_factory(req), req, "openai/m1", retries=0)]

    r1 = SimpleNamespace(config=SimpleNamespace(seed=7))
    assert asyncio.run(drain(r1)) == ["ok"] and seen == [7, None] and mf.seed_rejected("openai/m1")
    r2 = SimpleNamespace(config=SimpleNamespace(seed=7))
    assert asyncio.run(drain(r2)) == ["ok"] and seen[2:] == [None]  # dropped before sending for this model
    assert not mf.seed_rejected("openai/m2")

    class OtherBad(Exception):
        status_code = 400

    async def other():
        raise OtherBad("messages: field required")
        yield  # pragma: no cover

    with pytest.raises(OtherBad):
        asyncio.run(drain_other(other))
    mf.reset()


def test_a_400_about_another_parameter_keeps_the_seed(monkeypatch):
    monkeypatch.setenv("QA_LLM_RPM", "0")
    mf.reset()

    class BadRequestError(Exception):
        status_code = 400

    assert not mf.is_seed_error(BadRequestError("Unsupported parameter: parallel_tool_calls"))
    assert not mf.is_seed_error(BadRequestError('messages: field required; body={"seed": 7, "model": "m"}'))
    assert mf.is_seed_error(BadRequestError("[{'type': 'extra_forbidden', 'loc': ('body', 'seed'), "
                                            "'msg': 'Extra inputs are not permitted'}]"))
    seen: List[Optional[int]] = []

    def factory_of(req):
        async def factory():  # names the seed, but the seedless retry fails the same way: the seed was not the cause
            seen.append(req.config.seed)
            raise BadRequestError("Unsupported parameter: seed, parallel_tool_calls")
            yield  # pragma: no cover

        return factory

    req = SimpleNamespace(config=SimpleNamespace(seed=7))
    with pytest.raises(BadRequestError):
        asyncio.run(drain_req(factory_of(req), req))
    assert seen == [7, None] and not mf.seed_rejected("openai/m4")
    req2 = SimpleNamespace(config=SimpleNamespace(seed=7))
    with pytest.raises(BadRequestError):
        asyncio.run(drain_req(factory_of(req2), req2))
    assert seen[2] == 7  # the next request still sends the seed
    mf.reset()


async def drain_req(factory, req):
    return [r async for r in mf.call_with_retries(factory, req, "openai/m4", retries=0)]


def test_every_fallback_model_request_has_a_timeout(monkeypatch):
    """Timeouts are retried by the wrapper, so the non-testgen QA agent (registry.get_adk_model, no bound_model) must
    not keep LiteLLM's 6000 s default (review finding 28)."""
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    monkeypatch.delenv("QA_LLM_REQUEST_TIMEOUT", raising=False)
    plain = mf.fallback_lite_llm([], model="openai/m", api_key="x")
    assert plain._additional_args["timeout"] == mf.request_timeout() == 400 and plain._additional_args["num_retries"] == 0
    monkeypatch.setenv("QA_RESEARCHER_CALL_TIMEOUT", "240")
    staged = rs.bound_model(mf.fallback_lite_llm([], model="openai/m", api_key="x"))
    assert staged._additional_args["timeout"] == 240  # the stage's own timeout replaces the generic default
    explicit = rs.bound_model(mf.fallback_lite_llm([], model="openai/m", api_key="x", timeout=45))
    assert explicit._additional_args["timeout"] == 45


async def drain_other(factory):
    return [r async for r in mf.call_with_retries(factory, SimpleNamespace(config=SimpleNamespace(seed=7)), "openai/m3", retries=0)]


def test_bound_model_turns_litellm_retries_off_when_the_wrapper_retries(monkeypatch):
    monkeypatch.delenv("QA_LLM_RETRIES", raising=False)
    owned = rs.bound_model(SimpleNamespace(_additional_args={"num_retries": 5}, _qa_owns_retries=True))
    assert owned._additional_args["num_retries"] == 0 and owned._additional_args["timeout"] == rs.call_timeout()
    plain = rs.bound_model(SimpleNamespace(_additional_args={}))
    assert plain._additional_args["num_retries"] == 8


def test_fallback_lite_llm_retries_429_itself_and_still_falls_back_on_a_retired_model(monkeypatch):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")  # no network at litellm import
    monkeypatch.setenv("QA_LLM_RPM", "0")
    monkeypatch.setenv("QA_LLM_RETRY_MAX_WAIT", "1")
    from google.adk.models.lite_llm import LiteLlm
    from google.adk.models.llm_request import LlmRequest
    from src.providers.temperature import factual_generate_config

    mf.reset()
    calls: List[Any] = []

    class TooMany(Exception):
        status_code = 429
        headers = {"retry-after": "0"}

    class Gone(Exception):
        status_code = 410

        def __str__(self) -> str:
            return "410 Gone: this model reached its end of life"

    async def fake_parent(self, llm_request, stream=False):
        calls.append(llm_request.model)
        if llm_request.model == "openai/old":
            raise Gone()
        if len(calls) < 3:
            raise TooMany("429 Too Many Requests")
        yield "resp"

    monkeypatch.setattr(LiteLlm, "generate_content_async", fake_parent)  # one real back-off sleep of < 1 s follows
    model = rs.bound_model(mf.fallback_lite_llm(["openai/new"], model="openai/old", api_key="x", api_base="http://x"))
    assert model._additional_args["num_retries"] == 0
    d = rs.Deadline(100)

    async def go():
        token = mf.use_wait_meter(d)
        try:
            return [r async for r in model.generate_content_async(LlmRequest(model="openai/old", config=factual_generate_config()))]
        finally:
            mf.release_wait_meter(token)

    assert asyncio.run(go()) == ["resp"]
    assert calls == ["openai/old", "openai/new", "openai/new"] and mf.model_used("openai/old") == "openai/new"
    assert d.waited > 0
    mf.reset()


def test_wall_clock_ceiling_cancels_a_stage_that_keeps_waiting(monkeypatch):
    # every active-time cap is idle while the stage waits or is paused, so a finite wall-clock ceiling must still end it
    monkeypatch.delenv("QA_STAGE_WALL_CEILING", raising=False)
    assert rs.Deadline(100).wall_ceiling == 600 and rs.Deadline(100, wall_ceiling=0).wall_remaining() == float("inf")
    monkeypatch.setenv("QA_STAGE_WALL_CEILING", "0")
    assert rs.Deadline(100).wall_ceiling == 0
    monkeypatch.setenv("QA_STAGE_WALL_CEILING", "42")
    assert rs.Deadline(100).wall_ceiling == 42
    monkeypatch.delenv("QA_STAGE_WALL_CEILING")
    d = rs.Deadline(100, hard_factor=2.5, wall_ceiling=0.3)
    cancelled = []

    async def stuck():
        try:
            with d.paused():  # paused time never uses up the active-time caps
                await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    with pytest.raises(asyncio.TimeoutError, match="wall-clock ceiling"):
        asyncio.run(rs.wait_bounded(stuck(), d))
    assert cancelled and d.stop_reason == "wall" and d.summary()["stopped_by"] == "wall"
    assert "wall-clock ceiling" in rs.timeout_limit(d)
    d = rs.Deadline(0.05, hard_factor=1.0, wall_ceiling=0)  # no ceiling: the active-time cap still works

    async def stuck2():
        await asyncio.sleep(3600)

    with pytest.raises(asyncio.TimeoutError, match="hard time limit"):
        asyncio.run(rs.wait_bounded(stuck2(), d))
    assert d.stop_reason == "hard"


# ---- a looping answer ("The model is repeating the same chunk = aaaaaaaa") is re-asked with changed sampling ----------
def _loop_error() -> Exception:
    return RuntimeError("litellm.MidStreamFallbackError: litellm.InternalServerError: The model is repeating the same "
                        "chunk = aaaaaaaa.")


def _run_loops(fail: int, vary_ok: bool = True):
    import asyncio
    from types import SimpleNamespace

    from src.providers import model_fallback as mf

    req = SimpleNamespace(config=SimpleNamespace(temperature=0.0, seed=7))
    seen = []

    def factory():
        async def gen():
            seen.append((req.config.temperature, req.config.seed))
            if len(seen) <= fail:
                raise _loop_error()
            yield "ok"
        return gen()

    def vary(n):
        if not vary_ok:
            return None
        req.config.temperature, req.config.seed = 0.3 * n, req.config.seed + 1000 * n
        return f"re-ask {n}"

    async def no_sleep(_d):
        return None

    async def go():
        try:
            return [r async for r in mf.call_with_retries(factory, req, "m", sleep=no_sleep, vary=vary)]
        except Exception as exc:  # noqa: BLE001
            return exc
    return asyncio.run(go()), seen


def test_repetition_error_is_recognised():
    from src.providers import model_fallback as mf

    assert mf.is_repetition_error(_loop_error())
    assert not mf.is_repetition_error(RuntimeError("Connection error"))


def test_looping_answer_is_asked_again_with_a_new_seed_and_temperature():
    out, seen = _run_loops(fail=2)
    assert out == ["ok"]
    assert seen == [(0.0, 7), (0.3, 1007), (0.6, 3007)], "never the identical request twice"


def test_looping_answer_gives_up_after_the_re_ask_limit_instead_of_repeating_the_request(monkeypatch):
    monkeypatch.setenv("QA_LLM_REPEAT_RETRIES", "2")
    out, seen = _run_loops(fail=9)
    assert isinstance(out, Exception) and "repeating the same chunk" in str(out)
    assert len(seen) == 3 and len(set(seen)) == 3


def test_looping_answer_with_nothing_to_change_is_not_resent():
    out, seen = _run_loops(fail=9, vary_ok=False)
    assert isinstance(out, Exception)
    assert len(seen) == 1, "the identical request loops identically: no resend"


def test_fallback_model_varies_a_real_generate_config():
    from google.genai import types
    from types import SimpleNamespace

    from src.providers import model_fallback as mf
    from src.providers.temperature import factual_generate_config

    llm = mf.fallback_lite_llm([], model="openai/x", api_base="http://localhost:1", api_key="k")
    req = SimpleNamespace(config=factual_generate_config())
    assert req.config.temperature == 0.0 and req.config.seed is not None
    first_seed = req.config.seed
    msg = llm._qa_vary(req, 1)
    assert req.config.temperature == 0.2 and req.config.seed != first_seed and "temperature" in msg
    assert llm._qa_vary(SimpleNamespace(config=None), 1) is None
