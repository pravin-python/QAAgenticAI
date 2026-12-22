from __future__ import annotations

"""Task mode end to end: URL + task + the behaviour the user expects -> stage 1 (Context) -> stage 2 (Explorer) ->
stage 3 (Designer, no AI judge), in one run folder; with `execute=True` also stage 5 (the executor: the browser run,
verdicts, `execution.json` and `report.md`, see `execute_stage`). Each stage is the same runner its own command uses;
this only chains them.

There is no AI judge: a case leaving design waits as `pending_review` (or `rejected_by_checks` / `needs_clarification`)
for the user's own decision (`user_review.apply_decisions` / `qa_kb.py testgen-review`). `execute=True` on the SAME call
that just designed the cases therefore always stops right after design with no approved case yet (see
`stage_stop_reason`) -- execute is a deliberate later call, once the user has approved something.

The expected behaviour is part of the task the stages see (`compose_task`), so it can be quoted like the task: a
requirement may come from it, and a test case may use its exact words as an expected result (`source: task`). The code
checks still compare every value with the code; where the user and the code disagree, stage 1 reports it.

The design stage leaves two files in the run folder: `cases.md` (for people: summary, coverage, obligations, every case)
and `cases.json` (for the next agent: the cases plus their code-gate history under `judge`). A CSV is made on request
with `qa_kb.py testgen-export`.

Terminal logging and token counting come from `run_log.stage_logger` / `TokenTally`.  `run_task_pipeline` installs a
tally, wraps each stage in `stage_logger`, and stores the per-stage token counts in the returned dict under
`stage_tokens` plus the grand total under `total_tokens`.
"""

from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence
from urllib.parse import urlsplit

from src.providers.model_fallback import stage_model, stage_provider

EXPECTED_HEADER = "Expected behaviour (written by the user):"

# Default base directory for all run output folders: <project_root>/testgen_output/
DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parent.parent.parent.parent / "testgen_output"


def compose_task(task: str, expected: str = "") -> str:
    """The task text all stages see: the task, then the expected behaviour under its own header."""
    task, expected = (task or "").strip(), (expected or "").strip()
    if not task:
        raise ValueError("the task is empty")
    return f"{task}\n\n{EXPECTED_HEADER}\n{expected}" if expected else task


def check_url(url: str) -> str:
    """The URL with a scheme, or ValueError when it has no http(s) scheme or no host."""
    u = (url or "").strip()
    if u and "://" not in u:
        u = "https://" + u
    try:
        parts = urlsplit(u)
        parts.port  # a port that is not a number raises ValueError ("javascript:alert(1)" read as host:port)
    except ValueError:
        raise ValueError(f"not a web address: {url!r}") from None
    if parts.scheme not in {"http", "https"} or not parts.hostname or any(ch.isspace() for ch in u):
        raise ValueError(f"not a web address: {url!r}")
    return u


def run_task_pipeline(project_id: str, url: str, task: str, expected: str = "", *, run_id: Optional[str] = None,
                      out_base: Optional[Path] = None, test_data: Optional[Path] = None,
                      provider_name: Optional[str] = None, model_name: Optional[str] = None,
                      theme: Optional[str] = None,
                      report: Optional[Callable[[str, Dict[str, Any]], None]] = None,
                      execute: bool = False, auth: Optional[str] = None, allow_hosts: Sequence[str] = (),
                      probe: bool = True,
                      thorough: bool = True,
                      fold_explore_stage: bool = False,
                      after_context: Optional[Callable[[Path, Any], None]] = None) -> Dict[str, Any]:
    """Run stages 1-4 one after another (and stage 5 when `execute`, against `url`, with the login profile `auth` and the
    extra hosts `allow_hosts`). Between explore and design the live probe (read-only: it loads the pages, never clicks a
    submit) checks the UI map on the site, also without `execute`: the designer needs what it finds (hidden elements, live
    validation rules, script-made messages); `probe=False` skips it and the map records that it is unchecked.
    `after_context(run_dir, brief)` may change the Context brief in place before the next stage (catalogue mode adds the live
    findings); the brief is then written again. `report(stage, result)` is called after each stage (stage = context, explore, probe, design, execute). Returns the results and the run folder. A stage that failed (no answer) or left nothing to build on (no
    requirements, no UI targets) stops the chain: the result then holds `stopped_after` (the stage) and `stop_reason`,
    and the later stages are not run (they would spend model time on an empty input).

    `fold_explore_stage` (catalogue mode): the explore stage still runs -- `run_design` needs its `ui_map.json`,
    nothing is skipped -- but it gets no "Stage N/M" banner of its own and is not counted in `n_stages`; its time and
    tokens are still recorded under "explore" for the final totals table. Catalogue mode already explores the live
    page itself (Playwright MCP, before this pipeline even starts) and has no progress-strip box for this separate,
    code-based mapping step either, so without this the log numbered one more stage than the UI showed.

    The returned dict always contains:
      run_dir        – path to the run folder (str)
      stage_tokens   – dict[stage_name -> {"in": int, "out": int, "total": int}]
      total_tokens   – {"in": int, "out": int, "total": int}
    """
    from src.qa_gen.agentic.context_stage import run_task_context
    from src.qa_gen.agentic.design_stage import run_design
    from src.qa_gen.agentic.explore_stage import run_explore
    from src.qa_gen.agentic.run_log import TokenTally, stage_logger

    # Use DEFAULT_OUTPUT_DIR when no explicit base is given (instead of data/testgen)
    if out_base is None:
        out_base = DEFAULT_OUTPUT_DIR

    url = check_url(url)
    text = compose_task(task, expected)
    done: Dict[str, Any] = {}
    # Count every stage that will actually run (context + explore + design always; probe and execute only when asked),
    # so the "Stage N/M" lines in the log match what the UI's own progress strip shows - `probe` used to run silently,
    # with no such line, which left the log one stage short of the UI (5 shown there, "Stage 1/4" in the log).
    n_stages = 3 + (1 if probe else 0) + (1 if execute else 0) - (1 if fold_explore_stage else 0)
    stage_no = {"context": 1}
    next_no = 2
    if not fold_explore_stage:
        stage_no["explore"] = next_no
        next_no += 1
    if probe:
        stage_no["probe"] = next_no
        next_no += 1
    stage_no["design"] = next_no
    next_no += 1
    if execute:
        stage_no["execute"] = next_no

    tally = TokenTally()
    tally.install()
    try:
        def step(name: str, res: Dict[str, Any]) -> None:
            done[name] = res
            if report:
                report(name, res)

        with stage_logger("context", stage_no["context"], n_stages, tally=tally):
            import inspect

            ctx_kwargs: Dict[str, Any] = {}
            sig = inspect.signature(run_task_context)
            if "probe" in sig.parameters:
                ctx_kwargs["probe"] = probe
            if "allow_hosts" in sig.parameters:
                ctx_kwargs["allow_hosts"] = tuple(allow_hosts or ())
            if "thorough" in sig.parameters:
                ctx_kwargs["thorough"] = thorough
            step("context", run_task_context(project_id, text, url, run_id, out_base,
                                             stage_provider("context", provider_name),
                                             stage_model("context", model_name), theme, **ctx_kwargs))
        d = Path(done["context"]["run_dir"])
        if after_context and done["context"].get("brief") is not None and not (done["context"]["brief"].stage or {}).get("failed"):
            from src.qa_gen.agentic.context_stage import write_brief

            after_context(d, done["context"]["brief"])
            write_brief(done["context"]["brief"], d)
        why = stage_stop_reason("context", done["context"])
        if why:
            return _result(done, d, tally, stopped_after="context", stop_reason=why)

        if fold_explore_stage:
            # still runs (run_design needs ui_map.json), just with no "Stage N/M" banner and not in n_stages; time and
            # tokens are still attributed to "explore" for the final totals table
            import time as _time

            if tally:
                tally._active_stage = "explore"
            t0 = _time.perf_counter()
            step("explore", run_explore(d, stage_provider("explorer", provider_name),
                                        stage_model("explorer", model_name)))
            if tally:
                tally._active_stage = None
                tally.record_stage_time("explore", _time.perf_counter() - t0)
        else:
            with stage_logger("explore", stage_no["explore"], n_stages, tally=tally):
                step("explore", run_explore(d, stage_provider("explorer", provider_name),
                                            stage_model("explorer", model_name)))
        why = stage_stop_reason("explore", done["explore"])
        if why:
            return _result(done, d, tally, stopped_after="explore", stop_reason=why)

        if probe:  # one read-only visit of the live pages: which targets are hidden on load, and what opens them
            from src.qa_gen.agentic.live_probe import record_probe_failure, run_probe

            with stage_logger("probe", stage_no["probe"], n_stages, tally=tally):
                try:
                    done["probe"] = run_probe(d, url, tuple(allow_hosts or ()))
                except Exception as exc:  # the probe only helps the designer; a failure never stops the run, but is recorded
                    done["probe"] = record_probe_failure(d, f"{type(exc).__name__}: {exc}"[:300])
            if report:
                report("probe", done["probe"])

        with stage_logger("design", stage_no["design"], n_stages, tally=tally):
            step("design", run_design(d, test_data,
                                      stage_provider("designer", provider_name),
                                      stage_model("designer", model_name)))

        if execute:
            why = stage_stop_reason("design", done["design"])
            if why:
                return _result(done, d, tally, stopped_after="design", stop_reason=why)
            from src.qa_gen.agentic.execute_stage import run_execute

            with stage_logger("execute", stage_no["execute"], n_stages, tally=tally):
                step("execute", run_execute(d, base_url=_origin(url), test_data=test_data, auth=auth,
                                            allow_hosts=tuple(allow_hosts or ()), project=project_id))

        tally.print_totals()
        return _result(done, d, tally)
    finally:
        tally.uninstall()


def _origin(url: str) -> str:
    """The site of the task URL: the cases' `goto` paths are relative to it (as with a standalone `testgen-execute`)."""
    from urllib.parse import urlsplit

    u = urlsplit(url)
    return f"{u.scheme}://{u.netloc}" if u.scheme and u.netloc else url


def _result(done: Dict[str, Any], d: Path, tally: "Any",
            stopped_after: Optional[str] = None, stop_reason: Optional[str] = None) -> Dict[str, Any]:
    """Build the return dict, adding token counts."""
    from src.qa_gen.agentic.run_log import TokenTally
    tok: "TokenTally" = tally
    total = {"in": tok.total_in, "out": tok.total_out, "total": tok.grand_total}
    base = {**done, "run_dir": str(d), "stage_tokens": dict(tok.stage_tokens), "total_tokens": total}
    if stopped_after:
        base["stopped_after"] = stopped_after
    if stop_reason:
        base["stop_reason"] = stop_reason
    return base


def stage_stop_reason(name: str, res: Dict[str, Any]) -> Optional[str]:
    """Why the chain must stop after stage `name` (its runner's result), or None. Only what the result says is used: a
    result without its document (e.g. a stub) never stops the chain."""
    if name == "design":  # nothing to execute without an approved case (a result without its case set never stops)
        cs = res.get("cases")
        if cs is not None and not any((c.review or {}).get("status") == "approved" for c in getattr(cs, "cases", None) or []):
            return "stage design produced no approved test case"
        return None
    doc = res.get("brief") if name == "context" else res.get("ui_map") if name == "explore" else None
    if doc is None:
        return None
    stage = getattr(doc, "stage", None) or {}
    if stage.get("failed"):
        if name == "explore" and list(getattr(doc, "pages", None) or []):
            # the explorer gave no usable map, but the entry page is known (confirmed by the live pre-scan): go on with the
            # probe and the designer on that page (a thinner map) instead of losing the whole run; the stage still says why
            return None
        return f"stage {name} failed: {stage['failed']}"
    if name == "context" and not list(getattr(doc, "requirements", None) or []):
        return "stage context found no requirements"
    if name == "explore" and not list(getattr(doc, "targets", None) or []) and not list(getattr(doc, "pages", None) or []):
        return "stage explore mapped no UI target or page"
    return None
