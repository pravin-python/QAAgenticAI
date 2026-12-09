from __future__ import annotations

"""
Completeness and number checks that run after the citation gate.

The citation verifier proves that a cited span exists. It cannot see that an answer to "how many plugins?" counted passages by
hand, or that "47 modules" appears in no tool result. Those were the wrong answers behind the 40-60% scores on count and list
questions. Two cheap, deterministic checks:

  1. exact-tool check: a count / list question must have used an exact tool (query_facts, ask_data, graph, customizations);
  2. number check: every "N <things>" claim in such an answer must be a number some exact tool returned in this run.

A failure triggers ONE corrective retry (agent.py). If the answer still carries an unverified number, a visible note is appended:
the answer is kept, never silently trusted. Set QA_ANSWER_CHECKS=0 to switch both checks off.
"""

import os
import re
from typing import Any, Iterable, List, Optional, Set, Tuple

STRUCTURED_TOOLS = {"query_facts", "ask_data", "graph", "customizations"}

# Questions whose answer is a count or an inventory. Also used by the router (qa_agent/team/orchestrator.py).
ENUMERATION_PATTERNS = [
    r"\bhow\s+many\b",
    r"\b(count|total|number)\s+of\b",
    r"\blist\s+(all|every|the)\b",
    r"\b(show|give|name)\s+(me\s+)?(all|every)\b",
    r"\bwhich\s+(\w+\s+){0,2}(modules?|plugins?|observers?|events?|cron\s*jobs?|routes?|themes?|extensions?|packages?|vendors?|files?)\b",
    r"\ball\s+(the\s+)?(\w+\s+){0,2}(modules?|plugins?|observers?|events?|cron\s*jobs?|routes?|themes?|extensions?|packages?|customi[sz]ations?)\b",
    r"\b(per|by|for each)\s+(vendor|module|theme|area)\b",
    r"\b(enabled|disabled|active|inactive)\s+(modules?|plugins?|observers?)\b",
]

_NOUNS = r"(?:modules?|plugins?|observers?|events?|cron\s*jobs?|jobs?|routes?|themes?|packages?|extensions?|preferences?|vendors?|customi[sz]ations?|declarations?|entries|templates?|files?)"
_COUNT_PATTERNS = [
    re.compile(r"(?<![\w./:@#-])(\d{1,6})(?![\w./:@-])\s+(?:[A-Za-z_/\-]+\s+){0,3}?" + _NOUNS + r"\b", re.IGNORECASE),
    re.compile(r"\b(?:total|count|number)(?:\s+[A-Za-z_]+){0,3}?\s*(?:is|are|of|=|:)\s*\*{0,2}(\d{1,6})\b", re.IGNORECASE),
]
_CITATION = re.compile(r"\[[^\]\n]{0,300}\]")
_CODE_SPAN = re.compile(r"`[^`\n]*`")


def checks_enabled() -> bool:
    return os.getenv("QA_ANSWER_CHECKS", "1").strip().lower() not in {"0", "false", "no", "off"}


def is_enumeration_question(question: str) -> bool:
    """True for "how many / list all / which modules are ..." questions: the answer is a count or an inventory."""
    text = (question or "").lower()
    return any(re.search(p, text) for p in ENUMERATION_PATTERNS)


def numbers_in(value: Any, out: Optional[Set[int]] = None, _depth: int = 0) -> Set[int]:
    """Every integer VALUE in a tool result (counts, totals, per-vendor numbers, line numbers). Strings are not parsed."""
    out = set() if out is None else out
    if _depth > 8:
        return out
    if isinstance(value, bool):
        return out
    if isinstance(value, int):
        if -1 < value < 10_000_000:
            out.add(int(value))
    elif isinstance(value, dict):
        for v in value.values():
            numbers_in(v, out, _depth + 1)
    elif isinstance(value, (list, tuple)):
        for v in value:
            numbers_in(v, out, _depth + 1)
    return out


def used_exact_tool(tool_calls: Iterable[str]) -> bool:
    return bool(STRUCTURED_TOOLS & set(tool_calls))


def claimed_counts(answer: str) -> List[Tuple[int, str]]:
    """(number, phrase) for each "N <things>" / "total: N" claim, ignoring citations and code spans."""
    text = _CODE_SPAN.sub(" ", _CITATION.sub(" ", answer or ""))
    found: List[Tuple[int, str]] = []
    seen: Set[int] = set()
    for pat in _COUNT_PATTERNS:
        for m in pat.finditer(text):
            n = int(m.group(1))
            if n in seen:
                continue
            seen.add(n)
            found.append((n, " ".join(m.group(0).split())[:60]))
    return found


def unverified_counts(answer: str, known: Set[int]) -> List[Tuple[int, str]]:
    """Count claims whose number no exact tool returned. Numbers 0-3 are ignored (too common in prose: "one module", "2 vendors")."""
    return [(n, phrase) for n, phrase in claimed_counts(answer) if n > 3 and n not in known]


_LIST_ITEM = re.compile(r"^\s*(?:[-*+]\s+|\d{1,4}[.)]\s+|\|(?!\s*:?-{2,}))")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}")
_PARTIAL_WORDS = re.compile(
    r"\b(showing|shown|first|top|e\.g\.|eg|including|includes|such as|some|examples?|sample|partial|notable|key|main|highlights?|"
    r"for example|among them|of (?:the|them|these)|selected|truncated|remaining|other)\b|\b\d+\s+of\s+\d+\b",
    re.IGNORECASE,
)


def listed_count_mismatches(answer: str) -> List[Tuple[int, int, str]]:
    """(stated, listed, phrase) where a line states "N <things>:" and the list or table right under it has a different number of
    rows. Only a line that introduces a list (ends with ':') is checked, and not when it says the list is a sample
    ("top 10", "for example", "12 of 27")."""
    lines = (answer or "").splitlines()
    out: List[Tuple[int, int, str]] = []
    for i, raw in enumerate(lines):
        line = _CODE_SPAN.sub(" ", _CITATION.sub(" ", raw)).strip().rstrip("*_ ").strip()
        if not line.endswith(":") or _PARTIAL_WORDS.search(line):
            continue
        claims = [(n, p) for n, p in claimed_counts(line) if n > 1]
        if len(claims) != 1:
            continue
        stated, phrase = claims[0]
        items = 0
        j = i + 1
        while j < len(lines) and not lines[j].strip():
            j += 1
        header_skipped = False
        while j < len(lines):
            cur = lines[j]
            if not cur.strip():
                if j + 1 < len(lines) and _LIST_ITEM.match(lines[j + 1]) and not lines[j + 1].lstrip().startswith("|"):
                    j += 1
                    continue
                break
            if _TABLE_SEP.match(cur):
                header_skipped = True
                j += 1
                continue
            if _LIST_ITEM.match(cur) and (len(cur) - len(cur.lstrip())) < 2:  # top-level rows only, not nested bullets
                items += 1
            elif not cur.startswith((" ", "\t")):
                break
            j += 1
        if header_skipped and items:
            items -= 1  # the table's header row
        if items >= 2 and items != stated:
            out.append((stated, items, phrase))
    out.extend(_inline_group_mismatches(lines))
    return out


# "**MageWorx** (33): A, B, C" -- a label with a count in brackets, then the members on the same line, comma separated.
_INLINE_GROUP = re.compile(r"^\s*(?:[-*+]\s+)?\**\s*([^():|]{1,60}?)\s*\**\s*\((\d{1,4})\)\s*\**\s*:\s*(.+)$")


def _inline_group_mismatches(lines: List[str]) -> List[Tuple[int, int, str]]:
    """(stated, listed, label) for "Label (N): a, b, c" lines whose comma-separated members are not N. Only short members
    (names, not sentences), at least 3 of them, and not when the line says the list is a sample."""
    out: List[Tuple[int, int, str]] = []
    for raw in lines:
        m = _INLINE_GROUP.match(_CITATION.sub(" ", raw))
        if not m or _PARTIAL_WORDS.search(m.group(3)) or re.search(r"\.\.\.|…|\betc\b|\b(?:more|others|including|such as|e\.g)\b", m.group(3), re.I):
            continue
        members = [x.strip(" .*_`") for x in re.split(r",|\band\b", m.group(3)) if x.strip(" .*_`")]
        if len(members) < 3 or any(len(x) > 60 or len(x.split()) > 4 for x in members):
            continue
        stated = int(m.group(2))
        if stated != len(members):
            out.append((stated, len(members), m.group(1).strip("* ")))
    return out


def check_reason(question: str, answer: str, tool_calls: Iterable[str], known: Set[int]) -> Optional[str]:
    """None when the answer passes, else 'no_exact_tool', 'unverified_numbers' or 'count_mismatch'.

    'count_mismatch' (a stated total that differs from the rows listed under it) is checked for every question; the other two
    only for count / list questions."""
    if not checks_enabled():
        return None
    if is_enumeration_question(question):
        calls = list(tool_calls)
        if not used_exact_tool(calls):
            return "no_exact_tool"
        if unverified_counts(answer, known):
            return "unverified_numbers"
    if listed_count_mismatches(answer):
        return "count_mismatch"
    return None


_REWRITE_RULE = (
    " Write the complete final answer for the user, as if it were your first answer: do not mention this check, a rewrite, "
    "a correction or 'verbatim from the tool'."
)


def retry_prompt(reason: str, answer: str, known: Set[int]) -> str:
    return _retry_prompt(reason, answer, known) + _REWRITE_RULE


def _retry_prompt(reason: str, answer: str, known: Set[int]) -> str:
    if reason == "no_exact_tool":
        return (
            "This is a count / list question and you answered without an exact tool, so any number in your answer is a guess from "
            "a few search passages. Call query_facts (for Magento wiring: 'observers', 'events', 'di_plugins', 'preferences', 'cron_jobs', "
            "'routes', 'module_state', 'disabled_modules'; also 'custom_modules', 'files', 'requirements', 'lint'), graph list_events / "
            "list_cron / list_plugins with a name prefix, or ask_data, then answer using "
            "the tool's `count` verbatim. State what is counted, copy the tool's `scope` line, and name "
            "any disabled modules that were excluded. Cite only `citation` strings the tools returned."
        )
    if reason == "count_mismatch":
        shown = "; ".join(f'"{p}" states {n} but {m} rows are listed under it' for n, m, p in listed_count_mismatches(answer)[:4])
        return (
            f"Your answer's totals do not match its own lists: {shown}. Either list every row the total counts, or keep the tool's "
            "total and say the list is partial (for example 'showing 10 of 27'). Never state a total that differs from the rows "
            "you list without saying so. Cite only `citation` strings the tools returned."
        )
    bad = unverified_counts(answer, known)
    shown = ", ".join(f"{n} (\"{p}\")" for n, p in bad[:6])
    sample = ", ".join(str(n) for n in sorted(known) if n > 3)[:240]
    return (
        f"Your answer states counts that no exact tool returned in this run: {shown}. Totals the tools did return include: {sample}. "
        "Re-check with query_facts / ask_data and rewrite the answer using ONLY counts the tools returned (copy them verbatim); if a "
        "total is not available, say it is not available instead of estimating. Do not add numbers together yourself unless you show the sum."
    )


def unverified_footer(answer: str, known: Set[int]) -> Optional[str]:
    bad = unverified_counts(answer, known)
    if not bad:
        return None
    shown = "; ".join(f"{n} (\"{p}\")" for n, p in bad[:5])
    return (
        "\n\n> **Unverified numbers:** " + shown + " did not come from any exact tool result in this run. "
        "Treat them as unconfirmed and re-check with `query_facts` / `ask_data`."
    )


def count_mismatch_footer(answer: str) -> Optional[str]:
    bad = listed_count_mismatches(answer)
    if not bad:
        return None
    shown = "; ".join(f'"{p}" says {n}, {m} rows are listed' for n, m, p in bad[:4])
    return "\n\n> **Count does not match the list:** " + shown + ". Treat the total or the list as incomplete."


def search_only_list_footer(question: str, tool_calls: Iterable[str], passages_read: int) -> Optional[str]:
    """A list / count answer built from search alone (the corrective retry did not make the agent use an exact tool)."""
    if not checks_enabled() or not is_enumeration_question(question) or used_exact_tool(tool_calls):
        return None
    return (
        f"\n\n> **partial: built from {passages_read} search passages, not from an exact list.** Search returns the best few "
        "matches, never all of them. For the complete list use query_facts (observers, di_plugins, cron_jobs, ...), "
        "graph list_* or ask_data."
    )
