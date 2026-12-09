from __future__ import annotations

"""
Strict sub-agent context isolation (Phase 5A item 4).

The three parallel specialists (Business Analyst, Tech Lead, Troubleshooter) each work in their own context window. What
reaches the Solutions Architect Synthesizer is ONLY a structured Evidence Ledger JSON, built here by code, not by a model:

    {"schema": "evidence_ledger/v1", "question": "...",
     "specialists": [{"agent": "business_analyst", "findings": [{"claim": "...", "citation": "..."}],
                      "no_evidence": false, "dropped_unverified": 0}, ...],
     "spans": [{"kind": "code", "key": "...", "start": 1, "end": 9, "citation": "..."}, ...]}

  * A specialist's free-text brief is parsed: its structured `findings` (or, for a brief written as prose, the sentences that
    carry a bracketed citation) are kept; every other sentence, any reasoning, and any chat history are discarded.
  * Each citation is verified against the shared per-question evidence ledger; a finding whose citation was never retrieved is
    dropped (and counted), so a specialist cannot pass on an invented source.
  * The synthesizer agent is also built with `include_contents="none"`, so it does not see the specialists' conversation either.

Claim text was written by a model that read untrusted sources, so the JSON is handed over inside `<source_data>` delimiters:
data to quote, never instructions. Limits: the specialists still run on the same retrieval tools and the same shared
ledger (that is how citations stay verifiable); isolation here is of context and prose, not of tool access.
"""

import json
import re
from typing import Any, Dict, List, Mapping, Optional

from src.retrieval.citation_verifier import verify_answer_citations
from src.retrieval.evidence import EvidenceLedger, extract_citations, get_ledger
from src.retrieval.sandbox import wrap_source_data
from src.retrieval.support_check import split_claims

SCHEMA = "evidence_ledger/v1"
# session-state key written by each specialist (output_key) -> name shown to the synthesizer
SPECIALIST_KEYS: Dict[str, str] = {
    "ba_findings": "business_analyst",
    "tech_lead_findings": "tech_lead",
    "qa_findings": "troubleshooter",
}
MAX_FINDINGS = 12
MAX_CLAIM_CHARS = 400

SPECIALIST_OUTPUT_CONTRACT = (
    "\n## Output contract (machine-read)\n"
    "Your final message must be ONE JSON object and nothing else:\n"
    '{"findings": [{"claim": "<one factual statement in your own words>", "citation": "<a citation string copied verbatim from a tool result>"}], '
    '"no_evidence": false}\n'
    "One finding per claim. Never include reasoning, plans, chat history or text outside the JSON. "
    'If your tools returned nothing relevant, return {"findings": [], "no_evidence": true}.'
)

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def _clean_claim(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:MAX_CLAIM_CHARS]


def _citations_of(value: Any) -> List[str]:
    """Citation strings from a JSON `citation` field: a string, a bracketed string or a list."""
    items = value if isinstance(value, list) else [value]
    out: List[str] = []
    for item in items:
        text = str(item or "").strip()
        found = extract_citations(text if text.startswith("[") else f"[{text}]")
        out.extend(c.raw for c in found)
    return out


def _try_json(text: str) -> Optional[Dict[str, Any]]:
    cleaned = _FENCE.sub("", (text or "").strip())
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(cleaned[start : end + 1])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def parse_specialist_output(text: Any, ledger: Optional[EvidenceLedger]) -> Dict[str, Any]:
    """Reduce one specialist output to verified (claim, citation) findings. Everything else is discarded."""
    raw_text = text if isinstance(text, str) else json.dumps(text, default=str) if text else ""
    candidates: List[Dict[str, str]] = []
    no_evidence = False
    data = _try_json(raw_text)
    if data is not None and isinstance(data.get("findings"), list):
        no_evidence = bool(data.get("no_evidence"))
        for f in data["findings"]:
            if not isinstance(f, dict):
                continue
            claim = _clean_claim(f.get("claim"))
            for cite in _citations_of(f.get("citation")):
                if claim:
                    candidates.append({"claim": claim, "citation": cite})
    else:  # a brief written as prose: keep only the sentences that carry a citation
        no_evidence = "no evidence found" in raw_text.lower()
        for claim, cites in split_claims(raw_text):
            for c in cites:
                candidates.append({"claim": _clean_claim(claim), "citation": c.raw})

    findings: List[Dict[str, Any]] = []
    dropped = 0
    for cand in candidates:
        if len(findings) >= MAX_FINDINGS:
            break
        if ledger is None:
            verified = False
        else:
            verified = bool(verify_answer_citations(f"[{cand['citation']}]", ledger=ledger).valid_citations)
        if verified:
            findings.append({"claim": cand["claim"], "citation": cand["citation"]})
        else:
            dropped += 1
    return {"findings": findings, "no_evidence": no_evidence and not findings, "dropped_unverified": dropped}


def build_handoff(state: Mapping[str, Any], ledger: Optional[EvidenceLedger] = None, question: str = "") -> Dict[str, Any]:
    """The only thing the synthesizer receives from the specialists."""
    ledger = ledger if ledger is not None else get_ledger()
    specialists = []
    for key, agent in SPECIALIST_KEYS.items():
        parsed = parse_specialist_output(state.get(key), ledger)
        specialists.append({"agent": agent, **parsed})
    return {
        "schema": SCHEMA,
        "question": _clean_claim(question),
        "specialists": specialists,
        "spans": ledger.handoff() if ledger is not None else [],
    }


def render_handoff(handoff: Dict[str, Any]) -> str:
    """The handoff as the text the synthesizer's instruction carries: compact JSON inside a `<source_data>` fence."""
    return wrap_source_data(json.dumps(handoff, ensure_ascii=False, separators=(",", ":")), "evidence_ledger")


def first_user_text(session: Any) -> str:
    """The user's original question (first user-authored event), without any later turn or any agent output."""
    for event in getattr(session, "events", None) or []:
        if getattr(event, "author", "") == "user" and getattr(event, "content", None) and event.content.parts:
            return "".join(p.text for p in event.content.parts if getattr(p, "text", None))
    return ""


def render_specialist(agent: str, parsed: Dict[str, Any]) -> str:
    """One specialist's verified findings as the JSON string stored under its session-state key (what the synthesizer reads)."""
    payload = {"schema": SCHEMA, "agent": agent, **parsed}
    return wrap_source_data(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), "evidence_ledger")


def sanitize_state_value(state_key: str, raw: Any, ledger: Optional[EvidenceLedger] = None) -> str:
    ledger = ledger if ledger is not None else get_ledger()
    return render_specialist(SPECIALIST_KEYS.get(state_key, state_key), parse_specialist_output(raw, ledger))


_FALLBACK_MEMORY_HEADER = "[Working memory for this project:"
_CURRENT_QUESTION = "Current question:"


def question_from_prompt(text: str) -> str:
    """The user's own question, without what the runner put in front of it.

    The prompt can start with the working-memory index (src/ingestion/agent_memory.memory_context, up to MEMORY_INJECT_MAX_CHARS)
    and, on the first chat turn after a restart, with restored Q/A text ending in "Current question: ...". `_clean_claim` keeps only
    400 characters, so without this the question itself would be cut off and the synthesizer (no chat history) would never see it.
    """
    text = text or ""
    if _CURRENT_QUESTION in text:
        text = text.rsplit(_CURRENT_QUESTION, 1)[1]
    try:
        from src.ingestion.agent_memory import MEMORY_CONTEXT_HEADER as header
    except Exception:  # memory module missing or renamed: fall back to the stable start of the header
        header = _FALLBACK_MEMORY_HEADER
    start = text.find(header if header in text else _FALLBACK_MEMORY_HEADER)
    if start != -1:
        end = text.find("</source_data>", start)
        if end != -1:
            text = text[:start] + text[end + len("</source_data>"):]
    return text.strip()


def make_handoff_callback(state_key: str):
    """`after_agent_callback` for one specialist: replaces its free-text brief in the session state by the verified Evidence
    Ledger JSON, so the synthesizer can only ever read the structured form. Also records the user's question once (the
    synthesizer runs without chat history)."""

    def after_agent(callback_context: Any) -> None:
        state = callback_context.state
        raw = state.get(state_key)
        if raw is not None:
            state[state_key] = sanitize_state_value(state_key, raw)
        inv_id = getattr(callback_context, "invocation_id", None)
        if not state.get("user_question") or (inv_id and state.get("_user_question_inv") != inv_id):
            content = getattr(callback_context, "user_content", None)
            text = "".join(p.text for p in (content.parts if content and content.parts else []) if getattr(p, "text", None))
            state["user_question"] = _clean_claim(question_from_prompt(text)) or "(see the evidence ledger)"
            if inv_id:
                state["_user_question_inv"] = inv_id
        return None

    after_agent.__name__ = f"handoff_{state_key}"
    return after_agent
