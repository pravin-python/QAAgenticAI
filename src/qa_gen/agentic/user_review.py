from __future__ import annotations

"""The user's own decision on each generated case: approve or reject. Only approved cases are ever executed
(`execute_stage.decide_cases`), so this is how a person picks what runs.

The decision is kept in the case's `review` (never part of the case's content hash, so an approval does not make an earlier
execution stale): `review.status` becomes `approved` or `rejected_by_user`, `review.auto_status` keeps what the code gates
decided (there is no AI judge: `pending_review`, `rejected_by_checks` or `needs_clarification`), `review.user_decision` holds
`{decision, at, note}`. `reset` puts the automatic status back.

A case the code gates rejected cannot be approved (its steps or checks cannot be run as written), nor can a case with an open
question (the executor reports it as needing clarification whatever its status): change the case or answer the question first.
"""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

DECISIONS = ("approve", "reject", "reset")
USER_REJECTED = "rejected_by_user"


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
        data = cs.model_dump(mode="json")
        (d / "cases.json").write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
        (d / "cases.md").write_text(render_md(cs), encoding="utf-8")
    suite = None
    if (d / "catalogue.json").is_file():  # catalogue mode: the page's saved suite follows the decisions (see retest)
        from src.qa_gen.agentic.retest import sync_suite

        suite = sync_suite(d)
    return {"changed": changed, "refused": refused, "unknown": unknown, "statuses": statuses(cs),
            "suite": {"approved": sum(1 for r in (suite or {}).get("runs", {}).values() for c in r["cases"] if c["decision"] == "approved"),
                      "rejected": sum(1 for r in (suite or {}).get("runs", {}).values() for c in r["cases"] if c["decision"] == "rejected")}
            if suite else None}


def statuses(cs: Any) -> List[Dict[str, Any]]:
    """One row per case: id, title, status, automatic status, the user's decision, whether it may be approved."""
    rows = []
    for c in cs.cases:
        review = c.review or {}
        judge = review.get("judge") or {}
        rows.append({"id": c.id, "title": c.title, "type": c.type, "priority": c.priority, "status": review.get("status"),
                     "auto_status": _auto(review), "user_decision": (review.get("user_decision") or {}).get("decision"),
                     "approvable": why_not_approvable(c) is None, "not_approvable_reason": why_not_approvable(c),
                     "judge_verdict": judge.get("verdict"),
                     "judge_problems": "; ".join(str(p) for p in judge.get("problems") or []) or None,
                     "gate_problems": "; ".join(f"{p.get('item')}: {p.get('detail')}" if isinstance(p, dict) else str(p)
                                                for p in review.get("gate_problems") or []) or None,
                     "writes_data": c.writes_data, "question": c.needs_clarification})
    return rows


def parse_ids(text: str) -> List[str]:
    return [x.strip() for x in str(text or "").replace(" ", ",").split(",") if x.strip()]
