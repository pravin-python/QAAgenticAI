from __future__ import annotations

import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class EvidenceSpan:
    kind: str  # "code" | "doc"
    key: str  # normalized repo path (code) or source_id (doc)
    start: int
    end: int
    commit: Optional[str] = None
    origin: str = "search"


@dataclass(frozen=True)
class ParsedCitation:
    kind: str  # "code" | "doc" | "wiki"
    raw: str
    key: Optional[str] = None  # path or source_id; None for a legacy doc citation with no source
    start: int = 0
    end: int = 0
    commit: Optional[str] = None


def normalize_path(path: str) -> str:
    p = (path or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _commits_match(a: Optional[str], b: Optional[str]) -> bool:
    if not a or not b:
        return True
    a, b = a.lower(), b.lower()
    return a.startswith(b) or b.startswith(a)


def _covered(intervals: List[Tuple[int, int]], start: int, end: int) -> bool:
    """True when every integer in [start, end] lies inside the union of the intervals."""
    cursor = start
    for s, e in sorted(intervals):
        if s > cursor:
            break
        if e >= cursor:
            cursor = e + 1
            if cursor > end:
                return True
    return cursor > end


@dataclass
class EvidenceLedger:
    """
    Records every raw span the tools returned during one question.
    A citation in the final answer is accepted only if the ledger covers it.
    """

    spans: List[EvidenceSpan] = field(default_factory=list)
    searches: List[str] = field(default_factory=list)
    # One entry per retrieval pass: query, reranker top-3 relevance, CRAG status (see hybrid_search.crag_search)
    retrieval_events: List[Dict[str, Any]] = field(default_factory=list)
    # Every integer an exact tool (query_facts, ask_data, graph, customizations) returned: the number check in
    # src/retrieval/answer_checks.py accepts a count in an answer only if it is in here.
    tool_numbers: set = field(default_factory=set)
    # Agents whose tool budget ran out during this question (qa_agent/team/budget.py): their part of the answer may be partial.
    budget_exhausted: List[str] = field(default_factory=list)

    def note_budget_exhausted(self, agent: str) -> None:
        if agent and agent not in self.budget_exhausted:
            self.budget_exhausted.append(agent)

    def add_code(
        self,
        path: Optional[str],
        start: Optional[int],
        end: Optional[int],
        commit: Optional[str] = None,
        origin: str = "search",
    ) -> None:
        if not path or not start:
            return
        s = int(start)
        e = int(end or start)
        if s < 1 or e < s:
            return
        self.spans.append(EvidenceSpan("code", normalize_path(path), s, e, commit, origin))

    def add_doc(
        self,
        source_id: Optional[str],
        page_start: Optional[int],
        page_end: Optional[int],
        origin: str = "search",
    ) -> None:
        if not source_id or not page_start:
            return
        s = int(page_start)
        e = int(page_end or page_start)
        if s < 1 or e < s:
            return
        self.spans.append(EvidenceSpan("doc", source_id, s, e, None, origin))

    def add_citation_string(self, citation: Optional[str], origin: str = "facts") -> None:
        parsed = parse_citation(citation or "")
        if not parsed:
            return
        if parsed.kind == "code":
            self.add_code(parsed.key, parsed.start, parsed.end, parsed.commit, origin)
        elif parsed.kind == "doc" and parsed.key:
            self.add_doc(parsed.key, parsed.start, parsed.end, origin)

    def note_search(self, query: str) -> None:
        q = (query or "").strip()
        if q and q not in self.searches:
            self.searches.append(q)

    def note_tool_numbers(self, result: Any) -> None:
        from src.retrieval.answer_checks import numbers_in

        self.tool_numbers |= numbers_in(result)

    def note_retrieval(self, event: Dict[str, Any]) -> None:
        self.retrieval_events.append(dict(event))

    def clarification_requested(self) -> bool:
        """True when the last evidence search ended below the CRAG threshold with the `clarify` action."""
        for e in reversed(self.retrieval_events):
            if e.get("status") in {"low_confidence", "recovered", "ok"}:
                return e.get("status") == "low_confidence" and e.get("action") == "clarify"
        return False

    def mark(self) -> int:
        return len(self.spans)

    def rollback(self, start: int, end: Optional[int] = None) -> None:
        """Forget the spans added between two marks (a retrieval pass whose results were withheld from the agent)."""
        del self.spans[start:end]

    def handoff(self) -> List[Dict[str, Any]]:
        """The spans as plain JSON rows, each with its exact `citation` string (Evidence Ledger hand-off, Phase 5A item 4)."""
        rows: List[Dict[str, Any]] = []
        seen: set = set()
        for s in self.spans:
            citation = code_citation(s.key, s.start, s.end, s.commit) if s.kind == "code" else doc_citation(s.key, s.start, s.end)
            if citation in seen:
                continue
            seen.add(citation)
            rows.append({"kind": s.kind, "key": s.key, "start": s.start, "end": s.end, "commit": s.commit, "origin": s.origin, "citation": citation})
        return rows

    def doc_sources(self) -> List[str]:
        return sorted({s.key for s in self.spans if s.kind == "doc"})

    def covers_code(self, path: str, start: int, end: int, commit: Optional[str] = None) -> bool:
        key = normalize_path(path)
        intervals = [
            (s.start, s.end)
            for s in self.spans
            if s.kind == "code" and s.key == key and _commits_match(s.commit, commit)
        ]
        return bool(intervals) and _covered(intervals, start, end)

    def covers_doc(self, source_id: str, start: int, end: int) -> bool:
        intervals = [(s.start, s.end) for s in self.spans if s.kind == "doc" and s.key == source_id]
        return bool(intervals) and _covered(intervals, start, end)


_current_ledger: ContextVar[Optional[EvidenceLedger]] = ContextVar("qa_evidence_ledger", default=None)


def start_ledger() -> EvidenceLedger:
    ledger = EvidenceLedger()
    _current_ledger.set(ledger)
    return ledger


def get_ledger() -> Optional[EvidenceLedger]:
    return _current_ledger.get()


def clear_ledger() -> None:
    _current_ledger.set(None)


# ----------------------------------------------------------------------
# Citation formats (one canonical form per kind; tools emit these verbatim)
#   code: path/to/file.py:10-45@abc1234567
#   doc : doc:<source_id> p.12-14
# Legacy document forms without a source (BRD p.12, BRD:p12-13, pp.12-14) still parse,
# with key=None, and are accepted only when exactly one document was retrieved.
# ----------------------------------------------------------------------
_BRACKET_RE = re.compile(r"\[([^\[\]\n]{3,200})\]")
# The model sometimes writes a tool's citation string in backticks instead of brackets (`app/etc/config.php:63-63@b429e727de`), which
# threw away correct, fully sourced answers ("no_citations"). A backticked span counts only with the @commit suffix, so ordinary
# code spans like `config.php:63` are not read as citations; it is verified against the ledger exactly like a bracketed one.
_BACKTICK_RE = re.compile(r"`([^`\n]{3,200})`")
_CODE_RE = re.compile(
    r"^([A-Za-z0-9_./\\\-]+):(\d+)(?:\s*[-–]\s*(\d+))?(?:@([0-9a-fA-F]{6,40}))?$"
)
_EXTENSIONLESS_FILES = {"dockerfile", "makefile", "procfile", "jenkinsfile", "gemfile", "rakefile"}


def _looks_like_path(token: str) -> bool:
    name = token.replace("\\", "/").rsplit("/", 1)[-1]
    return "/" in token or "\\" in token or "." in name or name.lower() in _EXTENSIONLESS_FILES
_DOC_RE = re.compile(r"^doc:([A-Za-z0-9_.\-]+)\s+pp?\.?\s*(\d+)(?:\s*[-–]\s*(\d+))?$", re.IGNORECASE)
_LEGACY_DOC_RE = re.compile(
    r"^(?:(?:BRD|SRS|Book)\b[\s:,]*)?pp?\.?\s*(\d+)(?:\s*[-–]\s*(\d+))?$", re.IGNORECASE
)


def doc_citation(source_id: str, page_start: int, page_end: Optional[int] = None) -> str:
    return f"doc:{source_id} p.{int(page_start)}-{int(page_end or page_start)}"


def code_citation(path: str, start: int, end: int, commit: Optional[str]) -> str:
    base = f"{normalize_path(path)}:{int(start)}-{int(end)}"
    return f"{base}@{commit[:10]}" if commit else base


def parse_citation(text: str) -> Optional[ParsedCitation]:
    """Parse one citation string (without brackets). Returns None when the text is not a citation."""
    raw = (text or "").strip()
    if not raw:
        return None
    if raw.lower().startswith("wiki:"):
        return ParsedCitation(kind="wiki", raw=raw)
    m = _DOC_RE.match(raw)
    if m:
        start = int(m.group(2))
        return ParsedCitation("doc", raw, m.group(1), start, int(m.group(3) or start))
    m = _CODE_RE.match(raw)
    if m and _looks_like_path(m.group(1)):
        start = int(m.group(2))
        return ParsedCitation(
            "code", raw, normalize_path(m.group(1)), start, int(m.group(3) or start), m.group(4)
        )
    m = _LEGACY_DOC_RE.match(raw)
    if m:
        start = int(m.group(1))
        return ParsedCitation("doc", raw, None, start, int(m.group(2) or start))
    return None


def extract_citations(answer_text: str) -> List[ParsedCitation]:
    """Find every bracketed citation in an answer. `[a; b]` and `[a, b]` hold several citations."""
    found: List[ParsedCitation] = []
    seen: set = set()
    for m in _BRACKET_RE.finditer(answer_text or ""):
        inner = m.group(1)
        parts = [inner] if parse_citation(inner) else re.split(r"\s*[;,]\s*", inner)
        for part in parts:
            parsed = parse_citation(part)
            if parsed and parsed.raw not in seen:
                seen.add(parsed.raw)
                found.append(parsed)
    for m in _BACKTICK_RE.finditer(answer_text or ""):
        parsed = parse_citation(m.group(1))
        if parsed and parsed.kind == "code" and parsed.commit and parsed.raw not in seen:
            seen.add(parsed.raw)
            found.append(parsed)
    return found


def spans_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return a_start <= b_end and b_start <= a_end


def summarize_ledger(ledger: Optional[EvidenceLedger]) -> Dict[str, int]:
    if ledger is None:
        return {"code_spans": 0, "doc_spans": 0, "searches": 0}
    return {
        "code_spans": sum(1 for s in ledger.spans if s.kind == "code"),
        "doc_spans": sum(1 for s in ledger.spans if s.kind == "doc"),
        "searches": len(ledger.searches),
    }
