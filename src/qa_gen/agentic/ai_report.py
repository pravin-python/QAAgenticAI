from __future__ import annotations

"""The report of a CATALOGUE run, written by the AI.

A catalogue run has no expected behaviour from the user: the pass condition of a case comes from the catalogue rows and
live behaviours its task text was composed from. A table of verdicts alone does not tell the reader what that means
for the page, so after the approved cases ran, a model reads what the run recorded and writes the assessment.

What the model may and may not do (the same split as everywhere in this pipeline: code decides facts, the model explains):
  * the verdict of every case, the counts and the per-case table are made by CODE from `execution.json` and are never
    taken from the model; the model's text only explains them;
  * it sees only what the run recorded (`execution.json`, `cases.json`, `catalogue.json`; already redacted of secrets),
    and is told to say "not shown in the data" instead of guessing;
  * a case or catalogue-row id in its text that is not in this run is flagged under the report;
  * when the model fails, `report.md` stays the code report with one line saying why.

Files: `report.md` is the AI report; the code report that `report.render_report` makes is kept as `report_data.md`.
"""

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

STAGE = "report"
REPORT_SECONDS = 240   # one answer; the provider layer retries transient errors inside this
SHORT = 240            # characters of any one recorded text given to the model
_ID = re.compile(r"\b(?:C\d{1,3}|MAG-[A-Z]+-\d{3}|TC\d{3}|OBS-\d{1,3}|CHG-\d{1,3})\b")

INSTRUCTION = """You write the report of a browser test run of one page of a website. You are a careful QA reviewer.

You get JSON: the page, `catalogue_rows_tested` (the catalogue rows the cases were written from, each with its `pass`
condition) and `live_behaviours_seen`, and for every case its result. Nobody wrote an expected behaviour for this run; a
case passes or fails against one of those rows' `pass` text, or against a live behaviour.

Rules:
- Use ONLY the JSON. If something is not in it, write "not shown in the data". Never invent a URL, a text, a count or a cause.
- Do not change a verdict and do not re-judge a case. `verdict` was decided by code from the browser evidence. Explain it.
  fail_app_bug = the page behaved differently from what the case expected. fail_needs_review = the evidence is not
  conclusive, a person must look. fail_test_defect = the test itself was wrong, not the site. blocked / skipped = not run.
- Name every case by its id (C1).
- Be specific and short: what was done, what happened, what was expected, how sure you are.
- Do not repeat the table of counts or verdicts; it is printed above your text by the program.

Write Markdown with exactly these sections, in this order, and nothing before or after them:
## Summary
3 to 5 sentences: is the page in good shape, what is the main problem, how much was not tested.
## Problems found
One bullet per case with verdict fail_app_bug: id, what happened, what was expected, why it matters. "None." if there is none.
## Needs a person's look
One bullet per case with verdict fail_needs_review or fail_test_defect: id, what is unclear, what to check by hand. "None." if there is none.
## What worked
One short paragraph on what passed, grouped by feature (not one line per case).
## Not tested
Cases that were blocked or skipped with the reason, and catalogue rows that were not generated with the reason. "None." if there is none.
## Next steps
At most 5 concrete actions, most important first.
"""


def _short(v: Any, n: int = SHORT) -> str:
    t = re.sub(r"\s+", " ", str(v if v is not None else "")).strip()
    return t if len(t) <= n else t[: n - 1] + "…"


def _read(p: Path) -> Any:
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def digest(run_dir: Path) -> Dict[str, Any]:
    """What the model is given: compact, from the run's own files. Raw page text and screenshots are not included."""
    d = Path(run_dir)
    ex, cs, meta = _read(d / "execution.json") or {}, _read(d / "cases.json") or {}, _read(d / "catalogue.json") or {}
    cases_json = {c.get("id"): c for c in cs.get("cases") or []}
    behaviours = {b.get("id"): b for b in meta.get("behaviours") or []}
    cases: List[Dict[str, Any]] = []
    for r in ex.get("cases") or []:
        cid = r.get("id")
        cj = cases_json.get(cid) or {}
        cases.append({
            "id": cid, "title": _short(r.get("title")), "priority": r.get("priority"), "verdict": r.get("verdict"),
            "reason": _short(r.get("reason")), "confidence": r.get("confidence"), "blocked_kind": r.get("blocked_kind"),
            "checks_that_failed": [{"id": a.get("id"), "says": _short(a.get("says")), "expected": _short(a.get("expected"), 120),
                                    "actual": _short(a.get("actual"), 160)} for a in (r.get("failed_asserts") or [])[:5]],
            "failed_step": ({"i": (r.get("failed_step") or {}).get("i"), "action": (r.get("failed_step") or {}).get("action"),
                             "error": _short((r.get("failed_step") or {}).get("error"))} if r.get("failed_step") else None),
            "executor_summary": _short(r.get("executor_summary"), 400),
            "observations": [_short(o.get("text"), 160) for o in (r.get("observations") or [])[:5] if isinstance(o, dict)],
            "hints": [_short(h, 160) for h in (r.get("hints") or [])[:3]],
            "steps_in_case": len(cj.get("steps") or []),
        })
    return {
        "page": {"area": (meta.get("area") or {}).get("label"), "url": meta.get("url") or ex.get("base_url")},
        "counts": (ex.get("summary") or {}).get("counts") or {},
        "cases": cases,
        "catalogue_rows_tested": [{"id": i.get("id"), "name": i.get("name"), "pass": _short(i.get("pass"))}
                                  for i in (meta.get("items") or [])[:40]],
        "not_generated_catalogue_rows": [{"id": s.get("id"), "reason": _short(s.get("reason"), 160)} for s in (meta.get("skipped") or [])[:25]],
        "live_behaviours_seen": [{"id": b.get("id"), "text": _short(b.get("text"), 160)} for b in list(behaviours.values())[:30]],
    }


def _verdict_label(v: str) -> str:
    return {"pass": "PASS", "fail_app_bug": "FAIL · app bug", "fail_test_defect": "FAIL · test defect",
            "fail_needs_review": "FAIL · needs review", "blocked": "BLOCKED", "skipped": "SKIPPED"}.get(v, v)


def header(run_dir: Path, dg: Dict[str, Any], model: str) -> str:
    """The part code writes: title, counts, and the per-case table. Never from the model."""
    c = dg["counts"]
    cell = lambda t: str(t or "").replace("|", "\\|").replace("\n", " ")  # noqa: E731
    lines = [f"# Report · {dg['page'].get('area') or 'catalogue run'}", "",
             f"Run `{Path(run_dir).name}` · {dg['page'].get('url') or ''}", "",
             "> The assessment below was written by an AI from what this run recorded. The verdicts, counts and table are "
             "decided by code from the browser evidence; the AI only explains them" + (f" (model: {model})." if model else "."), "",
             "**Result:** " + (", ".join(f"{_verdict_label(k)} {v}" for k, v in c.items() if v) or "no case ran"), "",
             "| Case | Result | Why |", "|---|---|---|"]
    for r in dg["cases"]:
        lines.append(f"| {cell(r['id'])} | {_verdict_label(r['verdict'])} | {cell(_short(r['reason'], 120))} |")
    return "\n".join(lines) + "\n"


def unknown_ids(text: str, dg: Dict[str, Any]) -> List[str]:
    """Ids the AI wrote that this run does not have (a case or catalogue row it made up)."""
    known = {r["id"] for r in dg["cases"]} | {i["id"] for i in dg["catalogue_rows_tested"]}
    known |= {s["id"] for s in dg["not_generated_catalogue_rows"]} | {b["id"] for b in dg["live_behaviours_seen"]}
    return sorted({m for m in _ID.findall(text) if m not in known})


def model_label() -> str:
    try:
        from src.providers.model_fallback import stage_model, stage_provider

        return f"{stage_provider(STAGE) or 'default'}:{stage_model(STAGE) or 'default'}"
    except Exception:  # noqa: BLE001 - only a label
        return ""


def _ask_model(prompt: str, provider_name: Optional[str], model_name: Optional[str], seconds: int = REPORT_SECONDS) -> str:  # pragma: no cover - ADK glue
    from google.adk.agents import LlmAgent

    from src.providers.model_fallback import stage_model, stage_provider
    from src.providers.registry import get_provider_registry
    from src.providers.temperature import factual_generate_config
    from src.qa_gen.agentic.researcher import _run, bound_model

    model = bound_model(get_provider_registry().get_adk_model(provider_name=stage_provider(STAGE, provider_name),
                                                              model_name=stage_model(STAGE, model_name)), stage=STAGE)
    agent = LlmAgent(name="catalogue_report", model=model, description="Writes the report of a catalogue run.",
                     instruction=lambda _ctx: INSTRUCTION, tools=[], generate_content_config=factual_generate_config())

    async def go(turn: Callable[[str], Any]) -> str:
        return await turn(prompt)

    return asyncio.run(asyncio.wait_for(_run(agent, go), timeout=seconds))


def write_ai_report(run_dir: Path, *, redact: Optional[Callable[[str], str]] = None, ask: Optional[Callable[[str], str]] = None,
                    provider_name: Optional[str] = None, model_name: Optional[str] = None, model_label: str = "") -> Dict[str, Any]:
    """Write `report.md` (the AI report) for a catalogue run that has `execution.json`, and keep the code report as
    `report_data.md`. `redact(text)` removes secrets from the text before it is written; `ask(prompt) -> text` replaces the
    model (tests). On any failure `report.md` is left as the code report with one line on top saying so."""
    d = Path(run_dir)
    out: Dict[str, Any] = {"ok": False}
    report, data = d / "report.md", d / "report_data.md"
    red = redact or (lambda t: t)
    if report.is_file() and "written by an AI" not in report.read_text(encoding="utf-8")[:600]:
        data.write_text(report.read_text(encoding="utf-8"), encoding="utf-8")  # the code report the executor just wrote
    try:
        dg = digest(d)
        if not dg["cases"]:
            out["error"] = "no case result to report on"
            return out
        t0 = time.monotonic()
        prompt = "Write the report for this run.\n\n```json\n" + json.dumps(dg, ensure_ascii=False, indent=1) + "\n```"
        text = (ask or (lambda p: _ask_model(p, provider_name, model_name)))(prompt)
        text = (text or "").strip()
        text = re.sub(r"^```(?:markdown|md)?\s*\n|\n```\s*$", "", text).strip()
        if "## Summary" not in text:
            raise ValueError("the model's answer has no Summary section")
        bad = unknown_ids(text, dg)
        body = header(d, dg, model_label) + "\n" + text + "\n"
        if bad:
            body += ("\n> Check: the text above names " + ", ".join(bad) + ", which this run does not have. Treat those mentions as wrong.\n")
        report.write_text(red(body), encoding="utf-8")
        out.update(ok=True, seconds=round(time.monotonic() - t0, 1), unknown_ids=bad)
    except Exception as exc:  # noqa: BLE001 - the code report stays; never lose the run's report to a model failure
        out["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        if report.is_file():
            note = f"> The AI report could not be written ({out['error']}). This is the report made by code.\n\n"
            report.write_text(note + report.read_text(encoding="utf-8"), encoding="utf-8")
    return out
