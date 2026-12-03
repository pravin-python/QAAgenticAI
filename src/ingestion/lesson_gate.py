from __future__ import annotations

"""
Admission gate for lessons.

A lesson is shown to agents only when its fix was confirmed by a test that failed before the fix and passed
after it, and it points at code evidence. Everything else stays a candidate (kept out of `lessons/` so it cannot
mislead an agent) or is rejected as "no lesson". Agents may propose a lesson; this gate decides.
"""

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import List

ADMITTED = "admitted"
CANDIDATE = "candidate"
REJECTED = "rejected"

_GENERIC = {"unknown", "n/a", "na", "none", "tbd", "todo", "bug", "error", "failed", "not sure", "?", "see above", "fixed"}
MIN_ROOT_CAUSE_CHARS = 12


@dataclass
class GateDecision:
    status: str
    origin: str  # fix_confirmed | failure_only | none
    reasons: List[str] = field(default_factory=list)


def evaluate_lesson(symptom: str, root_cause: str, fix: str, evidence_span: str, test_ref: str, verified_by_test: bool) -> GateDecision:
    rc = (root_cause or "").strip()
    if len(rc) < MIN_ROOT_CAUSE_CHARS or rc.lower().strip(" .!") in _GENERIC:
        return GateDecision(REJECTED, "none", ["no lesson: the root cause is missing or too generic to help a later reader"])
    if not (symptom or "").strip():
        return GateDecision(REJECTED, "none", ["no lesson: the symptom is missing"])

    reasons: List[str] = []
    if not (fix or "").strip():
        reasons.append("no fix recorded (a failure without a confirmed fix is only a candidate)")
    if not (test_ref or "").strip() or not verified_by_test:
        reasons.append("the fix is not confirmed by a test that failed before and passed after (give --test and --verified)")
    if not (evidence_span or "").strip():
        reasons.append("no code evidence span (path:lines@commit)")
    if reasons:
        return GateDecision(CANDIDATE, "failure_only", reasons)
    return GateDecision(ADMITTED, "fix_confirmed", [])


def store_candidate(wiki_dir: Path, module: str, entry: dict) -> str:
    """Keep a candidate outside the indexed wiki (hidden folder, JSON lines)."""
    folder = Path(wiki_dir) / ".candidates"
    folder.mkdir(parents=True, exist_ok=True)
    f = folder / "lessons.jsonl"
    record = {"module": module, "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **entry}
    with f.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    return str(f.relative_to(wiki_dir)).replace("\\", "/")


def candidates(wiki_dir: Path) -> List[dict]:
    f = Path(wiki_dir) / ".candidates" / "lessons.jsonl"
    if not f.exists():
        return []
    return [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines() if line.strip()]
