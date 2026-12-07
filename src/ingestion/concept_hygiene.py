from __future__ import annotations

"""
Quality and safety rules for saved concepts (review items 5 and 6). Pure, deterministic helpers, no model call.

Item 5: the stale check must not depend on line numbers.
  A concept cites `path:start-end@commit` and stores a hash of those lines. If two lines are added above them, the lines
  move but the cited code is the same, so the concept is NOT stale. `locate_moved_span` finds the cited text again by its
  content (whitespace-insensitive, blank lines ignored) in the current file and reports where it now is. Only when the text
  is really gone or changed is the concept stale.

Item 6: not every answer should become a concept.
  A count ("how many custom modules?") or a long structured listing is out of date as soon as the code changes, so
  `classify_volatility` refuses to save it as a concept unless a person explicitly allows it, and then it gets an expiry
  (`expires_at`). A `partial` answer is saved only with a visible label (`partial_banner`) on its page.
"""

import hashlib
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_VOLATILE_TTL_DAYS = 14
MAX_STORED_LINES = 60

# ---------------------------------------------------------------------------------------------- item 5: content anchors
_NUMBERED = re.compile(r"^(\d+): ?(.*)$")


def normalize_line(line: str) -> str:
    return " ".join((line or "").split())


def numbered_to_lines(numbered_text: str) -> List[Tuple[int, str]]:
    """Parse the `N: text` form returned by `read_repo_lines` into `(line_no, normalized_text)`, dropping blank lines."""
    out: List[Tuple[int, str]] = []
    for raw in (numbered_text or "").splitlines():
        m = _NUMBERED.match(raw)
        if not m:
            continue
        norm = normalize_line(m.group(2))
        if norm:
            out.append((int(m.group(1)), norm))
    return out


def span_anchor(numbered_text: str) -> Dict[str, Any]:
    """Content anchor of a cited span, stored next to the line-number hash: survives moves, comment-free whitespace edits."""
    lines = [t for _, t in numbered_to_lines(numbered_text)]
    out: Dict[str, Any] = {"norm_sha256": hashlib.sha256("\n".join(lines).encode("utf-8", errors="replace")).hexdigest(), "nlines": len(lines)}
    if len(lines) <= MAX_STORED_LINES and sum(len(l) for l in lines) <= 6000:
        out["norm_lines"] = lines  # kept so the span can be found again even when its pinned commit is no longer in the mirror
    return out


def find_span_by_content(file_numbered_text: str, expected: List[str], near_start: int = 1) -> Optional[Tuple[int, int]]:
    """Where the expected (normalized, non-blank) lines now sit in the file, as `(start_line, end_line)`. With several
    matches the one closest to the old position wins. None when the block is not there (changed or deleted)."""
    if not expected:
        return None
    file_lines = numbered_to_lines(file_numbered_text)
    n = len(expected)
    hits: List[Tuple[int, int]] = []
    texts = [t for _, t in file_lines]
    for i in range(0, len(texts) - n + 1):
        if texts[i] == expected[0] and texts[i:i + n] == expected:
            hits.append((file_lines[i][0], file_lines[i + n - 1][0]))
    if not hits:
        return None
    return min(hits, key=lambda h: abs(h[0] - near_start))


def locate_moved_span(pinned_numbered_text: str, current_file_numbered_text: str, near_start: int) -> Optional[Dict[str, int]]:
    """The cited text (read at its pinned commit) searched in the current file. Returns `{start, end}` or None."""
    expected = [t for _, t in numbered_to_lines(pinned_numbered_text)]
    found = find_span_by_content(current_file_numbered_text, expected, near_start)
    return {"start": found[0], "end": found[1]} if found else None


def relocate(entry: Dict[str, Any], pinned_numbered_text: str, current_file_numbered_text: str, near_start: int) -> Optional[Dict[str, int]]:
    """Find a cited span in the current file. The text read at the pinned commit is the reference; when that commit can no longer
    be read, the normalized lines stored with the citation are used."""
    expected = [t for _, t in numbered_to_lines(pinned_numbered_text)] or list(entry.get("norm_lines") or [])
    found = find_span_by_content(current_file_numbered_text, expected, near_start)
    return {"start": found[0], "end": found[1]} if found else None


# ---------------------------------------------------------------------------------------------- item 6: what may become a concept
_COUNT_QUESTION = re.compile(
    r"\b(how many|how much|number of|count of|total (?:number|count|of)|kitne|kitni|kitna|kitnay|gin(?:ti|o)|"
    r"list (?:all|every|of)|show (?:me )?(?:all|every)|which (?:all )?(?:modules|files|plugins|endpoints|classes|routes|tables|observers)|"
    r"enumerate|sabhi|saare|sare)\b", re.I)
_COUNT_ANSWER = re.compile(r"\b(?:there (?:are|is)|total of|a total of|currently|in total|count is|number is)\b[^.\n]{0,40}\b\d+\b", re.I)
_LIST_LINE = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+|\|)")
STRUCTURED_LIST_LINES = 6


def classify_volatility(question: str, answer: str) -> Dict[str, Any]:
    """Is this answer likely to be out of date as soon as the code changes? `kind` is `count`, `structured` or None."""
    reasons: List[str] = []
    kind: Optional[str] = None
    if _COUNT_QUESTION.search(question or ""):
        kind, reasons = "count", ["the question asks for a count or a full listing"]
    elif _COUNT_ANSWER.search(answer or ""):
        kind, reasons = "count", ["the answer states a number as a current fact"]
    list_lines = sum(1 for l in (answer or "").splitlines() if _LIST_LINE.match(l))
    if list_lines >= STRUCTURED_LIST_LINES:
        kind = kind or "structured"
        reasons.append(f"the answer is mostly a list or table ({list_lines} rows)")
    return {"volatile": kind is not None, "kind": kind, "reasons": reasons}


def volatile_ttl_days(settings: Any = None) -> int:
    raw = getattr(settings, "concept_volatile_ttl_days", None) or os.environ.get("CONCEPT_VOLATILE_TTL_DAYS")
    try:
        return max(1, int(raw)) if raw else DEFAULT_VOLATILE_TTL_DAYS
    except (TypeError, ValueError):
        return DEFAULT_VOLATILE_TTL_DAYS


def expiry_for(volatility: Dict[str, Any], settings: Any = None, now: Optional[datetime] = None) -> Optional[datetime]:
    if not volatility.get("volatile"):
        return None
    return (now or datetime.now(timezone.utc)) + timedelta(days=volatile_ttl_days(settings))


def partial_banner(verdict: Optional[str]) -> str:
    """Visible label for a page built from a `partial` answer (empty for any other verdict)."""
    if (verdict or "").lower() != "partial":
        return ""
    return ("> **PARTIAL ANSWER.** Only part of this answer was backed by the cited evidence when it was saved. "
            "Treat it as incomplete and confirm anything not listed under Evidence from source.\n")
