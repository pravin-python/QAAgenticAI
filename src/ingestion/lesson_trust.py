from __future__ import annotations

"""
Phase 5A item 5: 2-confirmation lesson promotion, contradiction handling and trust metadata.

A verified fail-then-pass run is now only ONE confirmation. A lesson stays `candidate` (hidden from agents and from
`lessons/<module>.md`) until at least REQUIRED_CONFIRMATIONS *independent* runs confirmed it. Two runs are independent
when their run ids differ AND their commits differ OR they happened on different days (re-running the same test twice
on the same commit on the same day proves nothing new). A contradiction quarantines the lesson at once and a second
one retires it. The old "one run is enough" behaviour exists only behind an explicit setting (`LESSON_PROMOTION_MODE`).

The ledger below is the source of truth for these decisions. It is a hidden JSON-lines file beside the candidate file
(`<wiki>/.candidates/lesson_ledger.jsonl`), so the rule works without a database; PostgreSQL only mirrors the result
(`lessons.status`, `confirmations`, `contradictions`, `confidence_score`, `trust_tier`, `confirmation_runs`).
"""

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, List, Optional, Sequence, Tuple

from src.ingestion.lesson_gate import ADMITTED, CANDIDATE, DEFAULT_DEDUP_COSINE, find_semantic_duplicate

QUARANTINED = "quarantined"
RETIRED = "retired"
SINGLE_RUN = "single_run"
TWO_CONFIRMATIONS = "two_confirmations"
DEFAULT_REQUIRED_CONFIRMATIONS = 2
RETIRE_AFTER_CONTRADICTIONS = 2
CONTRADICTION_KINDS = ("passed_without_fix", "failed_after_fix")
LEDGER_FILE = "lesson_ledger.jsonl"


def promotion_mode(settings: Any = None) -> str:
    """`two_confirmations` (default) or the legacy `single_run`. Set `LESSON_PROMOTION_MODE=single_run` (or a
    `lesson_promotion_mode` settings attribute) to keep the old behaviour for an older workflow."""
    # a real environment variable wins, then the settings object (`.env` or its default), then the built-in default
    raw = os.environ.get("LESSON_PROMOTION_MODE") or getattr(settings, "lesson_promotion_mode", None) or TWO_CONFIRMATIONS
    raw = str(raw).strip().lower().replace("-", "_")
    return SINGLE_RUN if raw in {"single_run", "single", "legacy", "1"} else TWO_CONFIRMATIONS


def required_confirmations(settings: Any = None) -> int:
    raw = os.environ.get("LESSON_REQUIRED_CONFIRMATIONS") or getattr(settings, "lesson_required_confirmations", None)
    try:
        return max(1, int(raw)) if raw else DEFAULT_REQUIRED_CONFIRMATIONS
    except (TypeError, ValueError):
        return DEFAULT_REQUIRED_CONFIRMATIONS


def lesson_key(module: str, root_cause: str) -> str:
    """Same identity as `lifecycle.upsert_lesson` (module + lowercased root cause)."""
    return "les_" + hashlib.sha256(f"{module}|{(root_cause or '').strip().lower()}".encode("utf-8")).hexdigest()[:16]


def parse_evidence_commit(evidence_span: str) -> str:
    """`path:lines@commit` -> `commit` (empty when the span has no commit)."""
    m = re.search(r"@([0-9A-Za-z]{6,40})\b", evidence_span or "")
    return m.group(1) if m else ""


def _day(value: str) -> str:
    return (value or "")[:10]


def are_independent(a: dict, b: dict) -> bool:
    """Different run ids AND (different commits OR different days). A missing run id never counts as independent."""
    ra, rb = (a.get("run_id") or "").strip(), (b.get("run_id") or "").strip()
    if not ra or not rb or ra == rb:
        return False
    same_commit = (a.get("commit_sha") or "").strip() == (b.get("commit_sha") or "").strip()
    same_day = _day(a.get("day") or a.get("observed_at") or "") == _day(b.get("day") or b.get("observed_at") or "")
    return not (same_commit and same_day)


def trust_metadata(confirmations: int, contradictions: int, status: str) -> dict:
    """Deterministic `confidence_score` (0..1), `trust_tier` and `contradiction_count` for a lesson.
    score = 0.2 + 0.3 * confirmations - 0.4 * contradictions, clamped. It is a ranking aid, not a measured probability."""
    score = max(0.0, min(1.0, 0.2 + 0.3 * int(confirmations) - 0.4 * int(contradictions)))
    tier = {RETIRED: "retired", QUARANTINED: "quarantined", ADMITTED: "confirmed"}.get(status, "candidate")
    return {"confidence_score": round(score, 3), "trust_tier": tier, "contradiction_count": int(contradictions)}


# ----------------------------------------------------------------------
# ledger (append-only JSON lines)
# ----------------------------------------------------------------------
def ledger_path(wiki_dir: Path) -> Path:
    return Path(wiki_dir) / ".candidates" / LEDGER_FILE


def append_ledger(wiki_dir: Path, record: dict) -> dict:
    folder = Path(wiki_dir) / ".candidates"
    folder.mkdir(parents=True, exist_ok=True)
    rec = {"recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **record}
    with ledger_path(wiki_dir).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def read_ledger(wiki_dir: Path) -> List[dict]:
    f = ledger_path(wiki_dir)
    if not f.exists():
        return []
    out: List[dict] = []
    for line in f.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def find_lesson_key(records: Sequence[dict], module: str, root_cause: str, *, threshold: float = DEFAULT_DEDUP_COSINE,
                    embed_fn: Optional[Callable[[str], Sequence[float]]] = None) -> str:
    """The ledger key for this lesson: exact identity, else a semantically duplicate root cause of the same module."""
    exact = lesson_key(module, root_cause)
    known = {r["lesson_key"]: r.get("root_cause", "") for r in records if r.get("module") == module and r.get("lesson_key")}
    if exact in known:
        return exact
    hit = find_semantic_duplicate(root_cause, list(known.values()), threshold=threshold, embed_fn=embed_fn)
    if hit:
        for k, rc in known.items():
            if rc == hit[0]:
                return k
    return exact


def lesson_state(records: Sequence[dict], key: str, required: int = DEFAULT_REQUIRED_CONFIRMATIONS) -> dict:
    """Replay the ledger for one lesson: status, counted independent confirmations, contradictions, and whether it is
    ready to be promoted. Deterministic: the same ledger always gives the same answer."""
    counted: List[dict] = []
    seen_runs: set = set()
    seen_contra: set = set()
    contradictions = 0
    status = CANDIDATE
    for r in records:
        if r.get("lesson_key") != key:
            continue
        kind = r.get("kind")
        if kind == "confirmation":
            rid = (r.get("run_id") or "").strip()
            if status in (QUARANTINED, RETIRED) or (rid and rid in seen_runs):
                continue
            if rid:
                seen_runs.add(rid)
            if all(are_independent(r, c) for c in counted):
                counted.append(r)
        elif kind == "promoted" and status == CANDIDATE:
            status = ADMITTED
        elif kind == "contradiction":
            ck = (r.get("contradiction_kind"), r.get("run_id"))
            if ck in seen_contra:
                continue
            seen_contra.add(ck)
            contradictions += 1
            status = RETIRED if contradictions >= RETIRE_AFTER_CONTRADICTIONS else QUARANTINED
        elif kind == "reinstated" and status in (QUARANTINED, RETIRED):
            status = CANDIDATE
            counted, seen_runs = [], set()
    return {"status": status, "confirmations": len(counted), "contradictions": contradictions,
            "ready_to_promote": status == CANDIDATE and len(counted) >= required, "required": required,
            "runs": [{k: c.get(k) for k in ("run_id", "commit_sha", "day", "test_ref")} for c in counted],
            **trust_metadata(len(counted), contradictions, status)}


def remove_lesson_block(markdown: str, root_cause: str) -> Tuple[str, bool]:
    """Drop the `## Lesson (...)` block whose `Root Cause` line equals `root_cause` (used on quarantine/retire)."""
    parts = re.split(r"(?m)^(?=## Lesson \()", markdown or "")
    keep, removed = [], False
    want = (root_cause or "").strip().lower()
    for p in parts:
        m = re.search(r"(?im)^\s*-\s*\*\*Root Cause:\*\*\s*(.+)$", p)
        if p.startswith("## Lesson (") and m and m.group(1).strip().lower() == want:
            removed = True
            continue
        keep.append(p)
    return "".join(keep), removed
