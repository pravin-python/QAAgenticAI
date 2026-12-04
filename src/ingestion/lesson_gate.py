from __future__ import annotations

"""
Admission gate for lessons.

A lesson is shown to agents only when its fix was confirmed by a test that failed before the fix and passed
after it, and it points at code evidence. Everything else stays a candidate (kept out of `lessons/` so it cannot
mislead an agent) or is rejected as "no lesson". Agents may propose a lesson; this gate decides.
"""

import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, List, Optional, Sequence, Tuple

ADMITTED = "admitted"
CANDIDATE = "candidate"
REJECTED = "rejected"
DEFAULT_DEDUP_COSINE = 0.85

_GENERIC = {"unknown", "n/a", "na", "none", "tbd", "todo", "bug", "error", "failed", "not sure", "?", "see above", "fixed"}
MIN_ROOT_CAUSE_CHARS = 12


_VISION_MARKERS = ("vision_triage", "vision-triage", "[vision", ".png", ".jpg", ".jpeg", ".webp")


def is_vision_evidence(*texts: str) -> bool:
    """True when an evidence or test reference points at a screenshot or a vision triage note."""
    return any(m in (t or "").lower() for t in texts for m in _VISION_MARKERS)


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
    if is_vision_evidence(evidence_span, test_ref):
        # A screenshot / vision triage note is a read-only hint, never code evidence: it can never admit a lesson.
        return GateDecision(CANDIDATE, "failure_only", ["a screenshot or vision triage note is not code evidence (give a path:lines@commit span)"])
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


# ----------------------------------------------------------------------
# Deterministic Semantic Deduplication Gate (cosine > 0.85)
# ----------------------------------------------------------------------
_DEDUP_STOP = {"the", "a", "an", "of", "to", "in", "on", "for", "with", "and", "or", "is", "was", "were", "are", "be", "by", "at", "it", "this", "that"}


def _char_word_features(text: str) -> Counter:
    norm = re.sub(r"[^a-z0-9_]+", " ", (text or "").lower()).strip()
    tokens = [t for t in norm.split() if len(t) >= 2 and t not in _DEDUP_STOP]
    feats: Counter = Counter()
    for t in tokens:
        feats[f"w:{t}"] += 2.0
        padded = f"^{t}$"
        for i in range(max(0, len(padded) - 2)):
            feats[f"g:{padded[i:i + 3]}"] += 0.5
    return feats


def _sparse_cosine(a: Counter, b: Counter) -> float:
    if not a or not b:
        return 0.0
    dot = sum(v * b[k] for k, v in a.items() if k in b)
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    return float(dot / (na * nb)) if na and nb else 0.0


def _dense_cosine(va: Sequence[float], vb: Sequence[float]) -> float:
    if not va or not vb or len(va) != len(vb):
        return 0.0
    dot = sum(float(x) * float(y) for x, y in zip(va, vb))
    na = math.sqrt(sum(float(x) * float(x) for x in va))
    nb = math.sqrt(sum(float(y) * float(y) for y in vb))
    return float(dot / (na * nb)) if na and nb else 0.0


def text_similarity(a: str, b: str, embed_fn: Optional[Callable[[str], Sequence[float]]] = None) -> float:
    """
    Deterministic cosine similarity between two lesson root-cause texts.
    Uses dense embeddings when `embed_fn` is provided, falling back cleanly to
    weighted word + character-trigram cosine so offline / zero-API runs stay deterministic.
    """
    if (a or "").strip().lower() == (b or "").strip().lower() and (a or "").strip():
        return 1.0
    if embed_fn is not None:
        try:
            va = embed_fn(a)
            vb = embed_fn(b)
            if va and vb:
                return _dense_cosine(va, vb)
        except Exception:
            pass
    return _sparse_cosine(_char_word_features(a), _char_word_features(b))


def extract_recorded_root_causes(lesson_markdown: str) -> List[str]:
    """Pull previously admitted `- **Root Cause:** ...` lines from a module's `lessons/<mod>.md`."""
    return [m.group(1).strip() for m in re.finditer(r"(?im)^\s*-\s*\*\*Root Cause:\*\*\s*(.+)$", lesson_markdown or "") if m.group(1).strip()]


def find_semantic_duplicate(
    root_cause: str,
    existing_root_causes: Sequence[str],
    *,
    threshold: float = DEFAULT_DEDUP_COSINE,
    embed_fn: Optional[Callable[[str], Sequence[float]]] = None,
) -> Optional[Tuple[str, float]]:
    """Return `(matched_root_cause, score)` when similarity >= `threshold`, else `None`."""
    best_match: Optional[str] = None
    best_score = 0.0
    for existing in existing_root_causes:
        score = text_similarity(root_cause, existing, embed_fn=embed_fn)
        if score >= threshold and score > best_score:
            best_match, best_score = existing, score
    return (best_match, round(best_score, 4)) if best_match is not None else None
