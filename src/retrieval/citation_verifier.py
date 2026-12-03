from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from src.retrieval.evidence import EvidenceLedger, extract_citations


@dataclass
class CitationCheckReport:
    found_citations: List[str] = field(default_factory=list)
    valid_citations: List[str] = field(default_factory=list)
    invalid_citations: List[str] = field(default_factory=list)
    passed: bool = True


def _check_code_bounds(rel_path: str, start: int, end: int, repo_dir: Optional[Path]) -> Optional[str]:
    """Bounds check against the working tree. Used only when no evidence ledger is available."""
    if repo_dir is None or not repo_dir.exists():
        return None
    root = repo_dir.resolve()
    full = (root / rel_path).resolve()
    if not str(full).startswith(str(root)) or not full.is_file():
        return "file_not_found"
    line_count = len(full.read_text(encoding="utf-8", errors="replace").splitlines())
    if start < 1 or end > line_count or start > end:
        return f"line_out_of_range:1-{line_count}"
    return None


def verify_answer_citations(
    answer_text: str,
    repo_dir: Optional[Path] = None,
    max_brd_pages: Optional[int] = None,
    ledger: Optional[EvidenceLedger] = None,
    doc_page_counts: Optional[Dict[str, int]] = None,
) -> CitationCheckReport:
    """
    Deterministic post-generation gate over bracketed citations.

    With a ledger (the normal agent path), a citation is valid only when the tools actually
    returned that span during this question: same file and commit and every cited line covered,
    or same document and every cited page covered. A real file and a plausible line range that
    was never retrieved is rejected as `not_retrieved`.

    Without a ledger (offline checks), it falls back to bounds checks: the file must exist in
    `repo_dir` with the line range inside it, and pages must lie inside the known page count.

    Wiki pages are navigation aids and are never accepted as evidence.
    """
    report = CitationCheckReport()
    doc_page_counts = doc_page_counts or {}

    for cite in extract_citations(answer_text):
        report.found_citations.append(cite.raw)

        if cite.kind == "wiki":
            report.invalid_citations.append(f"{cite.raw} (wiki_not_evidence)")
            continue

        if cite.start < 1 or cite.end < cite.start:
            report.invalid_citations.append(f"{cite.raw} (bad_range)")
            continue

        if cite.kind == "code":
            if ledger is not None:
                if ledger.covers_code(cite.key or "", cite.start, cite.end, cite.commit):
                    report.valid_citations.append(cite.raw)
                else:
                    report.invalid_citations.append(f"{cite.raw} (not_retrieved)")
                continue
            problem = _check_code_bounds(cite.key or "", cite.start, cite.end, repo_dir)
            if problem:
                report.invalid_citations.append(f"{cite.raw} ({problem})")
            else:
                report.valid_citations.append(cite.raw)
            continue

        # Document citation
        source_id = cite.key
        if ledger is not None:
            if source_id is None:
                sources = ledger.doc_sources()
                if len(sources) != 1:
                    reason = "ambiguous_source" if sources else "not_retrieved"
                    report.invalid_citations.append(f"{cite.raw} ({reason})")
                    continue
                source_id = sources[0]
            if ledger.covers_doc(source_id, cite.start, cite.end):
                report.valid_citations.append(cite.raw)
            else:
                report.invalid_citations.append(f"{cite.raw} (not_retrieved)")
            continue

        limit = doc_page_counts.get(source_id) if source_id else None
        if limit is None:
            limit = max_brd_pages
        if limit is not None and cite.end > limit:
            report.invalid_citations.append(f"{cite.raw} (page_out_of_range:1-{limit})")
        else:
            report.valid_citations.append(cite.raw)

    report.passed = len(report.invalid_citations) == 0
    return report
