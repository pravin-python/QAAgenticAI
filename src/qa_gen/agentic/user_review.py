from __future__ import annotations

"""The user's own decision on each generated case: approve or reject. Only approved cases are ever executed
(`execute_stage.decide_cases`), so this is how a person picks what runs.

The decision is kept in the case's `review` (never part of the case's content hash, so an approval does not make an earlier
execution stale): `review.status` becomes `approved` or `rejected_by_user`, `review.auto_status` keeps what the code gates
decided (there is no AI judge: `pending_review`, `rejected_by_checks` or `needs_clarification`), `review.user_decision` holds
`{decision, at, note}`. `reset` puts the automatic status back.

A case the code gates rejected cannot be approved (its steps or checks cannot be run as written), nor can a case with an open
question (the executor reports it as needing clarification whatever its status): change the case or answer the question first.

Catalogue mode designs cases from two kinds of requirement, kept separate from the start (`catalogue.compose`): a catalogue
row (the general QA checklist, read from `catalogues/*.yaml` against the knowledge base: "context") and a behaviour the live
explorer actually saw in the browser (`page_explore`: "live"). Each requirement in `requirements.json` carries which one it
is (`live` set by code only for a browse finding); `statuses` reads that file (when the run has one) and adds `stage` /
`found_by` to every case, from the requirements its `requirement_ids` cite, so the user can tell them apart and filter by
either when deciding what to approve.
"""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

DECISIONS = ("approve", "reject", "reset")
USER_REJECTED = "rejected_by_user"
STAGE_LABELS = {"live": "live (browse)", "context": "context (catalogue / KB)", "mixed": "live + context", "unknown": "unknown"}


def requirement_stages(run_dir: Path) -> Dict[str, str]:
    """`{requirement id: "live" | "context"}` from `requirements.json` of a run folder, or `{}` when there is none (a run
    not yet past Context, or an old run without the file). A requirement's `live` is set by code, never by the model, only
    for one the live explorer (`page_explore`) actually saw; every other requirement comes from the task text (a catalogue
    row, the user's own task, a code change)."""
    p = Path(run_dir) / "requirements.json"
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    return {str(r.get("id") or ""): ("live" if r.get("live") else "context") for r in data.get("requirements") or [] if r.get("id")}


def case_stage(requirement_ids: Iterable[str], stages: Mapping[str, str]) -> Optional[str]:
    """The stage a case's requirements come from: `live` (every one a browse finding), `context` (every one the catalogue /
    KB), `mixed` (both), or `None` when `stages` is empty (not a catalogue run, or none of its ids are known)."""
    if not stages:
        return None
    found = {stages[r] for r in requirement_ids if r in stages}
    if not found:
        return None
    if len(found) > 1:
        return "mixed"
    return next(iter(found))


def _auto(review: Dict[str, Any]) -> Optional[str]:
    return review.get("auto_status") if "auto_status" in review else review.get("status")


def why_not_approvable(case: Any) -> Optional[str]:
    review = case.review or {}
    if _auto(review) == "rejected_by_checks" or review.get("gate_problems"):
        return "the code checks rejected it (fix the case first)"
    if case.needs_clarification:
        return f"it has an open question: {case.needs_clarification}"
    if not case.automatable:
        return "it is not automatable"
    return None


def apply_decisions(run_dir: Path, decisions: Mapping[str, str], *, note: str = "") -> Dict[str, Any]:
    """Apply `{case id: approve | reject | reset}` to `cases.json` (and rewrite `cases.md`). Returns
    `{changed, refused, unknown, statuses}`; nothing is written when no case changed. ValueError for an unknown decision
    word."""
    from src.qa_gen.agentic.design_stage import load_cases, render_md

    d = Path(run_dir)
    cs = load_cases(d)
    by_id = {c.id: c for c in cs.cases}
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    changed: List[str] = []
    refused: Dict[str, str] = {}
    unknown = sorted(k for k in decisions if k not in by_id)
    for cid, dec in decisions.items():
        dec = str(dec or "").strip().lower()
        if dec not in DECISIONS:
            raise ValueError(f"unknown decision {dec!r} for {cid} (use {', '.join(DECISIONS)})")
        c = by_id.get(cid)
        if c is None:
            continue
        review = c.review if isinstance(c.review, dict) else {}
        auto = _auto(review)
        if dec == "approve":
            why = why_not_approvable(c)
            if why:
                refused[cid] = why
                continue
            new = "approved"
        elif dec == "reject":
            new = USER_REJECTED
        else:
            new = auto
        before = (review.get("status"), (review.get("user_decision") or {}).get("decision"))
        review["auto_status"] = auto
        review["status"] = new
        if dec == "reset":
            review.pop("user_decision", None)
            review.pop("auto_status", None)
        else:
            review["user_decision"] = {"decision": dec, "at": now, **({"note": note} if note else {})}
        c.review = review
        if before != (review.get("status"), (review.get("user_decision") or {}).get("decision")):
            changed.append(cid)
    if changed:
        from .design_stage import refresh_summary

        refresh_summary(cs)
        data = cs.model_dump(mode="json")
        (d / "cases.json").write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
        (d / "cases.md").write_text(render_md(cs), encoding="utf-8")
    suite = None
    if (d / "catalogue.json").is_file():  # catalogue mode: the page's saved suite follows the decisions (see retest)
        from src.qa_gen.agentic.retest import sync_suite

        suite = sync_suite(d)
    return {"changed": changed, "refused": refused, "unknown": unknown, "statuses": statuses(cs, run_dir=d),
            "suite": {"approved": sum(1 for r in (suite or {}).get("runs", {}).values() for c in r["cases"] if c["decision"] == "approved"),
                      "rejected": sum(1 for r in (suite or {}).get("runs", {}).values() for c in r["cases"] if c["decision"] == "rejected")}
            if suite else None}


def statuses(cs: Any, *, run_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """One row per case: id, title, status, automatic status, the user's decision, whether it may be approved. With
    `run_dir` (the case's own run folder), also `stage` (`live` / `context` / `mixed`, from `requirement_stages`) and
    `found_by`, its label for people: "live (browse)" found a behaviour on the page itself, "context (catalogue / KB)"
    comes from the QA catalogue checked against the code, "live + context" cites both. `None` when the run has no
    `requirements.json` yet or is not catalogue mode."""
    stages = requirement_stages(run_dir) if run_dir else {}
    rows = []
    for c in cs.cases:
        review = c.review or {}
        judge = review.get("judge") or {}
        stage = case_stage(c.requirement_ids, stages)
        rows.append({"id": c.id, "title": c.title, "type": c.type, "priority": c.priority, "status": review.get("status"),
                     "auto_status": _auto(review), "user_decision": (review.get("user_decision") or {}).get("decision"),
                     "approvable": why_not_approvable(c) is None, "not_approvable_reason": why_not_approvable(c),
                     "judge_verdict": judge.get("verdict"),
                     "judge_problems": "; ".join(str(p) for p in judge.get("problems") or []) or None,
                     "gate_problems": "; ".join(f"{p.get('item')}: {p.get('detail')}" if isinstance(p, dict) else str(p)
                                                for p in review.get("gate_problems") or []) or None,
                     "writes_data": c.writes_data, "question": c.needs_clarification,
                     "stage": stage, "found_by": STAGE_LABELS.get(stage) if stage else None})
    return rows


def parse_ids(text: str) -> List[str]:
    return [x.strip() for x in str(text or "").replace(" ", ",").split(",") if x.strip()]
