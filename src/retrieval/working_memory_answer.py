from __future__ import annotations

"""
A separate, clearly labelled answer path for "what is going on right now?" questions.

The grounding gate (`grounding.decide_grounding`) rejects an answer built only from the working memory, because notes are context
and not evidence. That is right for evidence questions and stays exactly as it is. But a question like "abhi kya chal raha hai?"
or "what is in progress?" has no source span to cite: its answer IS the team's notes.

So when, and only when, all of this holds:

  * the question is a status question (`is_status_question`: a fixed phrase list, English and Hinglish, no LLM),
  * the gate rejected the draft because it used only memory tools (`memory_only`) or no tool at all (`no_tools_used`),
  * `ALLOW_WORKING_MEMORY_ANSWERS` is on and the project has active notes,

the draft is thrown away and the answer is built from the notes themselves, quoted as written and headed by the label
`Working memory se (unverified)`. The model's own wording is never shown on this path, so it cannot add claims the notes do not
make. The verdict is `working_memory`: `grounded` stays False, nothing is cached as a grounded answer, nothing is citable, and an
answer that cites or searched evidence never takes this path.
"""

import re
from typing import Any, Dict, List, Optional

from src.config import AppSettings, get_settings

LABEL = "Working memory se (unverified)"
WORKING_MEMORY_REASONS = {"memory_only", "no_tools_used"}
MAX_NOTES = 12
MAX_BODY_CHARS = 400

_STATUS_PATTERNS = [
    r"\bwhat(?:'s| is| are)? (?:going on|happening|in progress|pending|still open|left to do)\b",
    r"\bwhat (?:are|were) we (?:working on|doing)\b",
    r"\b(?:project|work|qa|ingest|ingestion|task|tasks) status\b",
    r"\bwhere are we\b",
    r"\bopen questions?\b",
    r"\bin[- ]progress\b",
    r"\bwhat (?:has|have|did) (?:changed|happened)\b",
    r"\blast ingest\b",
    r"\b(?:abhi|ab) kya (?:chal|ho|kaam)",
    r"\bkya chal raha\b",
    r"\bchal raha hai\b",
    r"\bkya ho raha\b",
    r"\bkaha tak\b",
    r"\b(?:baki|baaki) kya\b",
    r"\bkya kya (?:baki|baaki)\b",
    r"\bkal kya\b",
]
_STATUS_RE = re.compile("|".join(_STATUS_PATTERNS), re.I)


def is_status_question(question: str) -> bool:
    """A question about the team's current work, not about the code or the BRD."""
    return bool(_STATUS_RE.search(question or ""))


def enabled(settings: Optional[AppSettings] = None) -> bool:
    return bool(getattr(settings or get_settings(), "allow_working_memory_answers", True))


def render(notes: List[Dict[str, Any]]) -> str:
    """The labelled answer: notes quoted as written, newest first inside each kind, with who wrote them and when."""
    lines = [
        f"**{LABEL}**",
        "",
        "Ye jawab knowledge-base ke source se verify nahi hua: neeche project ke working-memory notes hain jaise likhe gaye. "
        "Ye context hain, evidence nahi, aur inka koi citation nahi hai. Koi bhi fact use karne se pehle source se confirm karein "
        "(kisi specific cheez par sawal poochiye to jawab evidence ke saath aayega).",
        "",
    ]
    for n in notes[:MAX_NOTES]:
        body = " ".join((n.get("body") or "").split())
        if len(body) > MAX_BODY_CHARS:
            body = body[:MAX_BODY_CHARS].rstrip() + "..."
        updated = n.get("updated_at")
        when = f"{updated:%Y-%m-%d %H:%M}" if hasattr(updated, "strftime") else str(updated or "")
        lines.append(f"- **[{n.get('mem_type')}] {n.get('title')}** ({n.get('source')}, {when}): {body}")
    if len(notes) > MAX_NOTES:
        lines.append(f"- ... {len(notes) - MAX_NOTES} more note(s) in the memory index.")
    return "\n".join(lines)


def working_memory_fallback(project_id: Optional[str], question: str, reason: str, settings: Optional[AppSettings] = None) -> Optional[str]:
    """The labelled answer text, or None when the strict path must stand (not a status question, wrong rejection reason,
    switched off, no notes, or any error)."""
    if not project_id or reason not in WORKING_MEMORY_REASONS or not is_status_question(question):
        return None
    try:
        settings = settings or get_settings()
        if not enabled(settings):
            return None
        from src.ingestion.agent_memory import recall_memory

        notes = recall_memory(project_id, question, limit=MAX_NOTES + 1, settings=settings)
        return render(notes) if notes else None
    except Exception:
        return None
