from __future__ import annotations

"""
Durable chat memory (Phase 5B/5F, doc 10 §6.3). Independent of ADK internals.

* The `chat_turn_log` table is the only thing a resumed session is rebuilt from: question, answer, verdict per turn.
* **Evidence is never restored.** Restored answers and summaries have every citation, line range and code block removed,
  so the next turn must call the tools again and the citation verifier checks that turn's fresh ledger.
* Summarisation of older turns is the optional second compaction step (after tool-result clearing). The summary prompt
  must keep open questions, decisions and entity names, and must never contain evidence spans or citations; whatever a
  summariser returns is sanitised again here, so a misbehaving model cannot smuggle a citation back in.
"""

import re
from typing import Any, Callable, Dict, List, Optional, Protocol

from src.config import get_settings
from src.db.connection import get_connection
from src.retrieval.evidence import parse_citation

RESTORE_HEADER = (
    "[Restored conversation context. It comes from the turn log after a restart and holds NO evidence: "
    "earlier citations, line ranges and code were removed on purpose and must not be reused or guessed. "
    "Call the search / read tools again before citing anything in this turn.]"
)
SUMMARY_HEADER = (
    "[Conversation summary of earlier turns. It holds NO evidence: citations, line ranges and code were removed on purpose. "
    "Call the search / read tools again before citing anything in this turn.]"
)

SUMMARY_SYSTEM_PROMPT = """You compress the OLDER part of a Q&A conversation about a software project's knowledge base.
The text you write replaces those older turns in the model's context.

You MUST keep:
- every OPEN question: asked but not answered, abstained, or answered with low confidence;
- every DECISION or conclusion the user and assistant reached (state it in one short sentence);
- every ENTITY NAME that later questions may refer to: module, class, function, file path (path only), table, requirement id, feature, person or system names, spelled exactly as written.

You MUST NEVER write:
- citations or anything in square brackets that points at a source (for example [app/x.php:10-20@abc123] or [doc:src_x p.3]);
- line numbers, line ranges, commit ids, page numbers;
- code, quoted source text, or fenced blocks;
- any claim that a source "shows" something. Facts must be re-retrieved, so write "re-check in the knowledge base" instead.

Use at most 12 short bullet lines under three headings: Open questions, Decisions, Entities. Plain text only."""


class SessionSummarizer(Protocol):
    def summarize(self, turns: List[Dict[str, Any]], prior_summary: str = "") -> str: ...


# ----------------------------------------------------------------------------------------------------------------------
# Evidence removal
# ----------------------------------------------------------------------------------------------------------------------
_BRACKET_RE = re.compile(r"\[([^\[\]\n]{3,200})\]")
_FENCE_RE = re.compile(r"```.*?(?:```|\Z)", re.DOTALL)
_QUOTE_LINE_RE = re.compile(r"^[ \t]*>.*$", re.MULTILINE)
_BARE_CODE_SPAN_RE = re.compile(r"([A-Za-z0-9_./\\\-]+\.[A-Za-z0-9]{1,8}):\d+(?:\s*[-–]\s*\d+)?(?:@[0-9a-fA-F]{6,40})?")
_BARE_DOC_SPAN_RE = re.compile(r"(doc:[A-Za-z0-9_.\-]+)\s+pp?\.?\s*\d+(?:\s*[-–]\s*\d+)?", re.IGNORECASE)
_PAGE_RE = re.compile(r"\b(?:pp?\.|pages?)\s*\d+(?:\s*[-–]\s*\d+)?", re.IGNORECASE)
_COMMIT_RE = re.compile(r"@[0-9a-fA-F]{7,40}\b")


def _bracket_is_citation(inner: str) -> bool:
    if inner.strip().lower().startswith("wiki:") or parse_citation(inner):
        return True
    parts = [p for p in re.split(r"\s*[;,]\s*", inner) if p]
    return any(parse_citation(p) for p in parts)


def strip_evidence(text: str) -> str:
    """Remove citations, line ranges, commit ids, page numbers, quoted lines and code blocks; keep names and prose."""
    out = text or ""
    out = _FENCE_RE.sub(" (code omitted) ", out)
    out = _QUOTE_LINE_RE.sub("", out)
    out = _BRACKET_RE.sub(lambda m: "" if _bracket_is_citation(m.group(1)) else m.group(0), out)
    out = _BARE_CODE_SPAN_RE.sub(lambda m: m.group(1), out)
    out = _BARE_DOC_SPAN_RE.sub(lambda m: m.group(1), out)
    out = _PAGE_RE.sub("", out)
    out = _COMMIT_RE.sub("", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\s+([.,;:])", r"\1", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def contains_evidence(text: str) -> bool:
    """True if the text still carries a citation, a code fence or a `path:line` span (used by tests and as a guard)."""
    t = text or ""
    if "```" in t or _BARE_CODE_SPAN_RE.search(t) or _BARE_DOC_SPAN_RE.search(t):
        return True
    return any(_bracket_is_citation(m.group(1)) for m in _BRACKET_RE.finditer(t))


def sanitize_summary(text: str, max_chars: int = 2400) -> str:
    cleaned = strip_evidence(text)
    return cleaned[:max_chars].rstrip()


# ----------------------------------------------------------------------------------------------------------------------
# Turn log access
# ----------------------------------------------------------------------------------------------------------------------
def list_chat_sessions(project_id: Optional[str] = None, limit: int = 20, settings: Any = None) -> List[Dict[str, Any]]:
    settings = settings or get_settings()
    where, params = ("WHERE project_id = %s", [project_id]) if project_id else ("", [])
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT session_id, project_id, COUNT(*) AS turns, MIN(created_at) AS started_at, MAX(created_at) AS last_at,
                       (array_agg(question ORDER BY turn_no))[1] AS first_question,
                       MAX(prompt_tokens_est) AS max_prompt_tokens_est
                FROM chat_turn_log {where}
                GROUP BY session_id, project_id ORDER BY MAX(created_at) DESC LIMIT %s
                """,
                (*params, int(limit)),
            )
            rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        q = (r.get("first_question") or "").strip().replace("\n", " ")
        r["first_question"] = q[:90] + ("..." if len(q) > 90 else "")
    return rows


def load_session_turns(session_id: str, project_id: Optional[str] = None, settings: Any = None) -> List[Dict[str, Any]]:
    settings = settings or get_settings()
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT turn_no, project_id, question, answer, verdict, citations, prompt_tokens_est, created_at
                FROM chat_turn_log
                WHERE session_id = %s AND (%s::text IS NULL OR project_id = %s)
                ORDER BY turn_no, turn_id
                """,
                (session_id, project_id, project_id),
            )
            return [dict(r) for r in cur.fetchall()]


def rebuild_history(turns: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The minimal in-memory history of `KnowledgeChatSession` rebuilt from the turn log (citation strings kept as data only)."""
    history: List[Dict[str, Any]] = []
    for t in turns:
        cites = t.get("citations") or []
        history.append(
            {
                "turn_no": int(t["turn_no"]),
                "question": t["question"],
                "answer": t["answer"],
                "verdict": t["verdict"],
                "valid_citations": list(cites) if isinstance(cites, list) else [],
                "agent_mode": "restored",
                "prompt_tokens_est": int(t.get("prompt_tokens_est") or 0),
                "restored": True,
            }
        )
    return history


def _est_tokens(text: str) -> int:
    return max(0, len(text) // 4)


def format_context(turns: List[Dict[str, Any]], header: str = RESTORE_HEADER, per_answer_chars: int = 500) -> str:
    """Plain Q/A lines for the given turns with all evidence stripped. Verdicts are kept so open questions stay visible."""
    lines = [header]
    for t in turns:
        ans = strip_evidence(t.get("answer") or "")
        if len(ans) > per_answer_chars:
            ans = ans[:per_answer_chars].rstrip() + " ..."
        q = strip_evidence(t.get("question") or "")
        lines.append(f"Turn {t.get('turn_no')}: user asked: {q}")
        lines.append(f"Turn {t.get('turn_no')}: assistant ({t.get('verdict')}): {ans}")
    return "\n".join(lines)


def build_restored_context(
    history: List[Dict[str, Any]],
    summarizer: Optional[SessionSummarizer] = None,
    summarize_over_tokens: Optional[int] = None,
    keep_recent_turns: int = 2,
) -> str:
    """Context text for the first turn after a restart. Long logs are summarised (when a summariser is given) except the last turns."""
    if not history:
        return ""
    full = format_context(history)
    trigger = summarize_over_tokens
    if summarizer is None or trigger is None or _est_tokens(full) <= trigger or len(history) <= keep_recent_turns:
        return full
    older, recent = history[:-keep_recent_turns], history[-keep_recent_turns:]
    try:
        summary = sanitize_summary(summarizer.summarize(older, ""))
    except Exception:
        return full
    if not summary:
        return full
    return "\n".join([SUMMARY_HEADER, summary, "", format_context(recent, header="Most recent turns (evidence removed):")])


# ----------------------------------------------------------------------------------------------------------------------
# Summarisers
# ----------------------------------------------------------------------------------------------------------------------
_ENTITY_RE = re.compile(
    r"\b(?:[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+"          # CamelCase
    r"|[a-z][a-z0-9]*(?:_[a-z0-9]+)+"                    # snake_case
    r"|(?:REQ|FR|NFR|BR|UC|SR)[-_][A-Z0-9]+(?:[-_][0-9]+)?"  # requirement ids
    r"|[A-Za-z0-9_./\\\-]+\.[A-Za-z]{1,5}(?=[\s,.;:)\]]|$))"  # file names / paths
)


def extract_entities(text: str, limit: int = 20) -> List[str]:
    seen: List[str] = []
    for m in _ENTITY_RE.finditer(text or ""):
        e = m.group(0).strip(".,;:")
        if len(e) >= 3 and e not in seen:
            seen.append(e)
        if len(seen) >= limit:
            break
    return seen


class FakeSummarizer:
    """
    Offline, deterministic stand-in for the LLM summariser (tests, dry runs). Keeps open questions, a one-line decision per
    grounded turn and entity names. `leak_evidence=True` makes it misbehave like a bad model, to prove the sanitiser works.
    """

    def __init__(self, leak_evidence: bool = False) -> None:
        self.leak_evidence = leak_evidence
        self.calls: List[Dict[str, Any]] = []

    def summarize(self, turns: List[Dict[str, Any]], prior_summary: str = "") -> str:
        self.calls.append({"turns": [t.get("turn_no") for t in turns], "prior": prior_summary})
        open_q: List[str] = []
        decisions: List[str] = []
        entities: List[str] = []
        for t in turns:
            q = (t.get("question") or "").strip()
            a = t.get("answer") or ""
            entities.extend(e for e in extract_entities(q + " " + strip_evidence(a)) if e not in entities)
            if t.get("verdict") != "grounded":
                open_q.append(q[:120])
            else:
                first = re.split(r"(?<=[.!?])\s", strip_evidence(a).strip(), maxsplit=1)[0]
                decisions.append(f"turn {t.get('turn_no')}: {first[:140]}")
        lines = [f"Summary of {len(turns)} earlier turn(s). Re-check facts in the knowledge base before relying on them."]
        if prior_summary:
            lines.append(prior_summary)
        lines.append("Open questions:")
        lines.extend(f"- {q}" for q in open_q) if open_q else lines.append("- none")
        lines.append("Decisions:")
        lines.extend(f"- {d}" for d in decisions) if decisions else lines.append("- none")
        lines.append("Entities: " + ", ".join(entities[:25]))
        if self.leak_evidence:
            lines.append("Evidence: see [app/Model/Wallet.php:10-40@abcdef1234] and ```php\n$x = 1;\n```")
        return "\n".join(lines)


class LLMSummarizer:
    """Summariser that calls the configured fast LLM with `SUMMARY_SYSTEM_PROMPT`. Output is sanitised by the caller."""

    def __init__(self, client: Any = None, provider_name: Optional[str] = None, model_name: Optional[str] = None) -> None:
        self._client = client
        self._provider_name = provider_name
        self._model_name = model_name

    def _llm(self) -> Any:
        if self._client is None:
            from src.providers.registry import get_provider_registry

            self._client = get_provider_registry().get_fast_llm_client(self._provider_name, self._model_name)
        return self._client

    def summarize(self, turns: List[Dict[str, Any]], prior_summary: str = "") -> str:
        body = format_context(turns, header="Older turns to compress (evidence already removed):", per_answer_chars=700)
        prompt = (f"Earlier summary to fold in:\n{prior_summary}\n\n" if prior_summary else "") + body
        # Use generous max_tokens (2048) so reasoning models (e.g. nemotron-3.5-super) do not exhaust budget before final content.
        result = ""
        first_err: Optional[Exception] = None
        try:
            result = (self._llm().complete(prompt, system_prompt=SUMMARY_SYSTEM_PROMPT, temperature=0.0, max_tokens=2048) or "").strip()
        except Exception as exc:
            first_err = exc
        if result:
            return result
        if self._client is not None:
            from src.providers.registry import get_provider_registry

            fallback = get_provider_registry().get_llm_client(self._provider_name, self._model_name)
            if getattr(fallback, "model_name", None) != getattr(self._client, "model_name", None):
                return (fallback.complete(prompt, system_prompt=SUMMARY_SYSTEM_PROMPT, temperature=0.0, max_tokens=2048) or "").strip()
        if first_err is not None:
            raise first_err
        return result
