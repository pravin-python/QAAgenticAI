from __future__ import annotations

"""
The last steps of every answer, shared by `ask` (qa_agent/agent.py) and `chat` (qa_agent/chat_session.py).

  run_answer_checks  completeness / number check with one corrective retry (src/retrieval/answer_checks.py). It used to run
                     only in `ask`: a chat answer with a hand-counted total was never checked.
  finish_answer      display fixes and labels that never change what was verified:
                       * adjacent identical citations are merged ("[a.php:1-5@x] [a.php:1-5@x]" -> one);
                       * "partial" labels when the tool budget cut an agent off, or a list came from search alone;
                       * a footer with provider, model (the one that answered, after a retired-model fallback), mode, snapshot
                         and scope, so two machines can see why their answers differ.

ANSWER_FOOTER=0 switches the footer off (labels stay).
"""

import os
import re
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Set, Tuple

from src.retrieval.answer_checks import (
    check_reason,
    count_mismatch_footer,
    retry_prompt as answer_check_retry_prompt,
    search_only_list_footer,
    unverified_footer,
)
from src.retrieval.grounding import GROUNDED

_ADJACENT_DUP = re.compile(r"(\[[^\[\]\n]{3,300}\])(?:[\s,;]*\1)+")
DEFAULT_SCOPE = (
    "scope: indexed project code at this snapshot; leftover copies (dot / old / backup folders) excluded; "
    "code of modules disabled in config.php labelled as disabled"
)


def footer_enabled() -> bool:
    return os.getenv("ANSWER_FOOTER", "1").strip().lower() not in {"0", "false", "no", "off"}


def dedupe_citations(text: str) -> str:
    """Merge a citation repeated back to back ("[x] [x]", "[x], [x]") into one. Different citations are never touched."""
    return _ADJACENT_DUP.sub(r"\1", text or "")


async def run_answer_checks(
    question: str,
    final_answer: str,
    state: Tuple[Any, str, str, str],
    tool_calls_used: List[str],
    ledger: Any,
    run_turn: Callable[[str], Awaitable[str]],
    verify: Callable[[str], Tuple[Any, str]],
    decide: Callable[[str, Any, List[str]], Tuple[str, str]],
) -> Dict[str, Any]:
    """Completeness / number / count-vs-list check with one corrective retry. `state` = (citation_check, verification_mode,
    verdict, reason) of `final_answer`. Returns the (possibly corrected) answer and state plus the check record."""
    citation_check, verification_mode, verdict, reason = state
    record: Dict[str, Any] = {"ran": False}
    extra_attempts = 0
    if verdict != GROUNDED:
        return {"answer": final_answer, "state": state, "answer_check": record, "attempts": 0}
    known: Set[int] = set(ledger.tool_numbers)
    first = check_reason(question, final_answer, tool_calls_used, known)
    record = {"ran": True, "first_reason": first, "retried": False}
    if first:
        prev = (final_answer, citation_check, verification_mode, verdict, reason)
        extra_attempts += 1
        record["retried"] = True
        final_answer = await run_turn(answer_check_retry_prompt(first, final_answer, known))
        citation_check, verification_mode = verify(final_answer)
        verdict, reason = decide(final_answer, citation_check, tool_calls_used)
        if verdict != GROUNDED:  # the corrective turn broke grounding: keep the answer that passed the gate
            final_answer, citation_check, verification_mode, verdict, reason = prev
        known = set(ledger.tool_numbers)
        record["final_reason"] = check_reason(question, final_answer, tool_calls_used, known)
    final = check_reason(question, final_answer, tool_calls_used, known)
    note = None
    if final == "unverified_numbers":
        note = unverified_footer(final_answer, known)
    elif final == "count_mismatch":
        note = count_mismatch_footer(final_answer)
    elif final == "no_exact_tool":
        note = search_only_list_footer(question, tool_calls_used, _passages_read(ledger))
    if note:
        final_answer = final_answer + note
        record["footer"] = final
    return {"answer": final_answer, "state": (citation_check, verification_mode, verdict, reason), "answer_check": record,
            "attempts": extra_attempts}


def _passages_read(ledger: Any) -> int:
    try:
        return len({(s.key, s.start, s.end) for s in ledger.spans})
    except Exception:
        return len(getattr(ledger, "spans", []) or [])


def snapshot_info(project_id: Optional[str], settings: Any) -> Dict[str, Any]:
    if not project_id:
        return {}
    try:
        from src.db.connection import get_connection

        with get_connection(settings.database_url) as conn, conn.cursor() as cur:
            cur.execute("SELECT active_snapshot_id FROM projects WHERE project_id = %s", (project_id,))
            row = cur.fetchone()
            if not row or not row["active_snapshot_id"]:
                return {}
            snap = int(row["active_snapshot_id"])
            cur.execute(
                "SELECT commit_sha FROM knowledge_units WHERE project_id = %s AND snapshot_id = %s AND commit_sha IS NOT NULL LIMIT 1",
                (project_id, snap),
            )
            c = cur.fetchone()
            return {"snapshot_id": snap, "commit": (c["commit_sha"] or "")[:10] if c else None}
    except Exception:
        return {}


def run_footer(provider: str, model: str, mode: str, project_id: Optional[str], snap: Dict[str, Any]) -> str:
    from src.providers.model_fallback import model_used

    used = model_used(model)
    model_txt = used if used == model else f"{used} (fallback: {model} is retired)"
    snap_txt = ""
    if project_id and snap.get("snapshot_id"):
        snap_txt = f" · snapshot: {project_id} #{snap['snapshot_id']}" + (f" @ {snap['commit']}" if snap.get("commit") else "")
    return f"\n\n---\n_provider: {provider} · model: {model_txt} · mode: {mode}{snap_txt}_  \n_{DEFAULT_SCOPE}_"


def finish_answer(
    answer: str,
    *,
    ledger: Any,
    provider: str,
    model: str,
    mode: str,
    project_id: Optional[str],
    settings: Any,
) -> Tuple[str, Dict[str, Any]]:
    """Display fixes, partial labels and the run footer. Returns (answer, run_info)."""
    text = dedupe_citations(answer)
    info: Dict[str, Any] = {"provider": provider, "model": model, "mode": mode}
    cut = list(getattr(ledger, "budget_exhausted", []) or [])
    if cut:
        info["budget_exhausted"] = cut
        text += (
            f"\n\n> **partial:** the tool budget stopped {', '.join(cut)} before it finished; parts of the question may be "
            "unanswered or incomplete. Ask about the missing part on its own, or raise QA_SPECIALIST_TOOL_BUDGET / QA_SINGLE_TOOL_BUDGET."
        )
    snap = snapshot_info(project_id, settings)
    info.update(snap)
    try:
        from src.providers.model_fallback import model_used

        info["model_used"] = model_used(model)
    except Exception:
        info["model_used"] = model
    if footer_enabled():
        text += run_footer(provider, model, mode, project_id, snap)
    return text, info
