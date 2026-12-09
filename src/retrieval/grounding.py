from __future__ import annotations

import re
from typing import Any, List, Optional, Tuple

from src.retrieval.citation_verifier import CitationCheckReport
from src.retrieval.evidence import EvidenceLedger, get_ledger

ABSTAIN_TEXT = "No evidence found in the knowledge base."
# Shown instead of ABSTAIN_TEXT when the tools DID return evidence but the draft failed the gate: "no evidence found" would be
# false there (the real cause is a wrong tool, dropped passages or an uncited draft) and sent people looking for missing data.
WITHHELD_TEXT = "Answer withheld:"

# Tools whose results are raw spans and therefore must be cited when used.
EVIDENCE_TOOLS = {"search", "read_source"}

# Working-memory tools. Their notes are context, never evidence: an answer built only from them is not grounded.
MEMORY_TOOLS = {"recall_memory", "remember"}

GROUNDED = "grounded"
ABSTAINED = "abstained"
NEEDS_RETRY = "needs_retry"
REJECTED = "rejected"
CLARIFICATION = "clarification"  # CRAG_ON_LOW=clarify: the agent asked the user instead of answering
WORKING_MEMORY = "working_memory"  # a status question answered from the notes only, labelled unverified, never grounded (working_memory_answer.py)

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
    return "no evidence found" in text or "no verified evidence found" in text or text.lstrip().startswith(WITHHELD_TEXT.lower())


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
    - An answer built only from the working-memory tools fails: notes are context, never evidence.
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
    if set(tool_calls) <= MEMORY_TOOLS:
        return NEEDS_RETRY, "memory_only"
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
    elif reason == "memory_only":
        lines.append(
            "You used only the working memory. Memory notes are context, not evidence. Confirm the facts from source "
            "with search / read_source and cite those spans."
        )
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


PARTIAL = "partial"  # some lines were removed because their citation could not be verified; the rest is verified

_REASON_SUFFIX = re.compile(r"\s*\([a-z_]+\)\s*$")


def salvage_enabled(settings: Any) -> bool:
    """Keep the verified part of a draft instead of discarding all of it. Off under ANSWER_PROFILE=production (hard lock) and
    when SALVAGE_PARTIAL_ANSWERS=false."""
    production = str(getattr(settings, "answer_profile", "default") or "default").strip().lower() == "production"
    return bool(getattr(settings, "salvage_partial_answers", True)) and not production


def salvage_answer(answer: str, report: CitationCheckReport) -> Optional[str]:
    """
    A long answer that gets ONE citation wrong (for example the right line range under a different vendor's path) should not
    be thrown away together with its eight correct ones. Drop only the lines that carry an unverifiable citation, keep the rest,
    and say so at the top. Returns None when nothing worth keeping is left: no valid citation survives, or fewer than half of
    the lines do. The caller re-verifies the result with the same verifier before it is shown.
    """
    bad = [_REASON_SUFFIX.sub("", c).strip() for c in report.invalid_citations]
    bad = [b for b in bad if b]
    if not bad or not report.valid_citations:
        return None
    lines = (answer or "").splitlines()
    kept: List[str] = []
    dropped = 0
    for line in lines:
        if any(b in line for b in bad):
            dropped += 1
            continue
        kept.append(line)
    content = [ln for ln in kept if ln.strip()]
    if not dropped or not content or len(content) * 2 < len([ln for ln in lines if ln.strip()]):
        return None
    body = "\n".join(kept).strip()
    if not any(v in body for v in report.valid_citations):
        return None
    note = (
        f"> **Partial answer.** {dropped} line(s) were removed because they cited a span the tools never returned "
        f"({', '.join(bad[:4])}). Every citation below was checked against what the tools returned. "
        "The removed point may still be true: ask again about it specifically."
    )
    return note + "\n\n" + body


def abstention_answer(
    reason: str,
    report: CitationCheckReport,
    ledger: Optional[EvidenceLedger],
    question: str = "",
) -> str:
    """The text shown when the gate rejects an answer after the retry. It says what actually happened:

    * nothing was retrieved -> ABSTAIN_TEXT ("No evidence found in the knowledge base.") is true and is kept;
    * evidence WAS retrieved but the draft failed -> "Answer withheld: <cause>", what was searched, and the retry to try
      (a structured query through query_facts / ask_data / graph list_* for counts and lists)."""
    retrieved = bool(ledger is not None and ledger.spans)
    causes = {
        "invalid_citations": "the draft cited spans the tools never returned"
        + (f" ({', '.join(report.invalid_citations[:6])})" if report.invalid_citations else "")
        + ", so the cited lines were not retrieved in this run",
        "no_citations": "the draft used retrieved passages but cited none of them",
        "no_tools_used": "the draft was written without calling any tool (from model memory)",
        "memory_only": "the draft relied only on working-memory notes, which are context, not evidence",
        "unsupported_claims": "the cited spans do not support the sentences that cite them",
        "empty_answer": "the model returned an empty answer",
    }
    cause = causes.get(reason, f"the draft failed the citation check ({reason})")
    if retrieved:
        parts = [f"{WITHHELD_TEXT} {cause}."]
    else:
        parts = [ABSTAIN_TEXT]
        if reason in causes and reason != "empty_answer":
            parts.append(f"A draft answer was withheld because {cause}.")
    if ledger is not None and ledger.searches:
        shown = "; ".join(f'"{q}"' for q in ledger.searches[:6])
        parts.append(f"Searched: {shown}.")
    if retrieved or reason in {"invalid_citations", "no_citations"}:
        from src.retrieval.answer_checks import is_enumeration_question

        if is_enumeration_question(question):
            parts.append(
                "This is a count / list question: search returns only the best few passages, so a structured query is needed. "
                "Retry with query_facts (observers, di_plugins, cron_jobs, module_state, files, ...), graph list_* or ask_data."
            )
        else:
            parts.append("The evidence may exist: retry with a narrower question, or with ask_data / query_facts for exact rows.")
    return " ".join(parts)
