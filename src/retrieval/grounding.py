from __future__ import annotations

from typing import Any, List, Optional, Tuple

from src.retrieval.citation_verifier import CitationCheckReport
from src.retrieval.evidence import EvidenceLedger, get_ledger

ABSTAIN_TEXT = "No evidence found in the knowledge base."

# Tools whose results are raw spans and therefore must be cited when used.
EVIDENCE_TOOLS = {"search", "read_source"}

GROUNDED = "grounded"
ABSTAINED = "abstained"
NEEDS_RETRY = "needs_retry"
REJECTED = "rejected"
CLARIFICATION = "clarification"  # CRAG_ON_LOW=clarify: the agent asked the user instead of answering

CLARIFY_PREFIX = "Clarification needed:"


def grounding_locked(settings: Any) -> bool:
    """Hard abstention lock: an answer the gate rejects is ALWAYS replaced by the abstention text. STRICT_GROUNDING can be
    switched off for debugging, but never under ANSWER_PROFILE=production."""
    production = str(getattr(settings, "answer_profile", "default") or "default").strip().lower() == "production"
    return production or bool(getattr(settings, "strict_grounding", True))


def is_clarification(answer: str) -> bool:
    return (answer or "").strip().lower().startswith(CLARIFY_PREFIX.lower())


def is_abstention(answer: str) -> bool:
    text = (answer or "").lower()
    return "no evidence found" in text or "no verified evidence found" in text


def decide_grounding(
    answer: str,
    report: CitationCheckReport,
    tool_calls: List[str],
) -> Tuple[str, str]:
    """
    Decide whether an answer may be shown. Returns (verdict, reason).

    - An explicit abstention always passes.
    - Any citation the tools did not return fails.
    - An answer produced without calling any tool fails (it came from model memory).
    - An answer that used search/read_source must carry at least one verified citation.
      Answers built only from list_projects / query_facts / graph need none, because those
      return exact structured rows rather than spans.
    """
    if not (answer or "").strip():
        return NEEDS_RETRY, "empty_answer"
    if is_abstention(answer):
        return ABSTAINED, "model_abstained"
    ledger = get_ledger()
    if is_clarification(answer) and ledger is not None and ledger.clarification_requested() and not report.valid_citations:
        return CLARIFICATION, "crag_clarification"  # allowed only when retrieval itself came back too weak to answer
    if report.invalid_citations:
        return NEEDS_RETRY, "invalid_citations"
    if not tool_calls:
        return NEEDS_RETRY, "no_tools_used"
    if EVIDENCE_TOOLS & set(tool_calls) and not report.valid_citations:
        return NEEDS_RETRY, "no_citations"
    return GROUNDED, "citations_verified" if report.valid_citations else "structured_tools_only"


def build_retry_prompt(reason: str, report: CitationCheckReport) -> str:
    lines = ["Your previous answer was rejected by the citation verifier."]
    if reason == "invalid_citations":
        lines.append("These citations do not match any span your tools returned:")
        lines.extend(f"- {c}" for c in report.invalid_citations[:12])
    elif reason == "no_tools_used":
        lines.append("You answered without calling any tool. Answers from memory are not allowed.")
    elif reason == "no_citations":
        lines.append("You used search/read_source but cited nothing.")
    else:
        lines.append("The answer was empty.")
    lines.append(
        "Answer again. Call the tools if you need more evidence. Cite only by copying a tool "
        "result's `citation` string verbatim inside square brackets, for example "
        "[src/app.py:10-45@abc1234567] or [doc:src_brd_ab12cd34ef56 p.12-14]. "
        "Never cite a wiki page. If the tools did not return evidence for the question, reply "
        f"exactly: {ABSTAIN_TEXT}"
    )
    return "\n".join(lines)


def abstention_answer(
    reason: str,
    report: CitationCheckReport,
    ledger: Optional[EvidenceLedger],
) -> str:
    """The text shown when the gate rejects an answer after the retry."""
    parts = [ABSTAIN_TEXT]
    if ledger is not None and ledger.searches:
        shown = "; ".join(f'"{q}"' for q in ledger.searches[:6])
        parts.append(f"Searched: {shown}.")
    if reason == "invalid_citations":
        parts.append(
            "A draft answer was withheld because it cited spans the tools never returned: "
            + ", ".join(report.invalid_citations[:6])
            + "."
        )
    elif reason == "no_citations":
        parts.append("A draft answer was withheld because it cited no retrieved source.")
    elif reason == "no_tools_used":
        parts.append("A draft answer was withheld because it was not based on any tool result.")
    return " ".join(parts)
