from __future__ import annotations

"""Task mode end to end: URL + task + the behaviour the user expects -> stage 1 (Context) -> stage 2 (Explorer) ->
stages 3-4 (Designer + Judge), in one run folder. Each stage is the same runner its own command uses; this only chains them.

The expected behaviour is part of the task the stages see (`compose_task`), so it can be quoted like the task: a
requirement may come from it, and a test case may use its exact words as an expected result (`source: task`). The code
checks still compare every value with the code; where the user and the code disagree, stage 1 reports it.

The design stage leaves two files in the run folder: `cases.md` (for people: summary, coverage, obligations, every case, the
judge's verdicts) and `cases.json` (for the next agent: the cases plus the judge's report under `judge`). A CSV is made on
request with `qa_kb.py testgen-export`.
"""

from pathlib import Path
from typing import Any, Callable, Dict, Optional
from urllib.parse import urlsplit

EXPECTED_HEADER = "Expected behaviour (written by the user):"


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
                      judge_provider: Optional[str] = None, judge_model: Optional[str] = None, use_judge: bool = True,
                      theme: Optional[str] = None,
                      report: Optional[Callable[[str, Dict[str, Any]], None]] = None) -> Dict[str, Any]:
    """Run stages 1-4 one after another. `report(stage, result)` is called after each stage (stage = context, explore,
    design). Returns the results and the run folder. A stage that failed (no answer) or left nothing to build on (no
    requirements, no UI targets) stops the chain: the result then holds `stopped_after` (the stage) and `stop_reason`,
    and the later stages are not run (they would spend model time on an empty input)."""
    from src.qa_gen.agentic.context_stage import run_task_context
    from src.qa_gen.agentic.design_stage import run_design
    from src.qa_gen.agentic.explore_stage import run_explore

    url = check_url(url)
    text = compose_task(task, expected)
    done: Dict[str, Any] = {}

    def step(name: str, res: Dict[str, Any]) -> None:
        done[name] = res
        if report:
            report(name, res)

    step("context", run_task_context(project_id, text, url, run_id, out_base, provider_name, model_name, theme))
    d = Path(done["context"]["run_dir"])
    why = stage_stop_reason("context", done["context"])
    if why:
        return {**done, "run_dir": str(d), "stopped_after": "context", "stop_reason": why}
    step("explore", run_explore(d, provider_name, model_name))
    why = stage_stop_reason("explore", done["explore"])
    if why:
        return {**done, "run_dir": str(d), "stopped_after": "explore", "stop_reason": why}
    step("design", run_design(d, test_data, provider_name, model_name, judge_provider, judge_model, use_judge=use_judge))
    return {**done, "run_dir": str(d)}


def stage_stop_reason(name: str, res: Dict[str, Any]) -> Optional[str]:
    """Why the chain must stop after stage `name` (its runner's result), or None. Only what the result says is used: a
    result without its document (e.g. a stub) never stops the chain."""
    doc = res.get("brief") if name == "context" else res.get("ui_map") if name == "explore" else None
    if doc is None:
        return None
    stage = getattr(doc, "stage", None) or {}
    if stage.get("failed"):
        return f"stage {name} failed: {stage['failed']}"
    if name == "context" and not list(getattr(doc, "requirements", None) or []):
        return "stage context found no requirements"
    if name == "explore" and not list(getattr(doc, "targets", None) or []) and not list(getattr(doc, "pages", None) or []):
        return "stage explore mapped no UI target or page"
    return None
