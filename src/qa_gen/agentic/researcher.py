from __future__ import annotations

"""Stage 1 (Context), task mode: an ADK agent with the read-only KB tools turns a task into requirements with code citations.

Flow: research -> parse JSON (one repair turn) -> code checks (`context_checks.validate_brief`) -> if the checks found
problems, ONE revision turn in the same session with the list of problems -> code checks again. Whatever still fails after
that is kept visible in `validation` (citations removed, requirements left `unclear`), never silently passed.
"""

import asyncio
import contextlib
import functools
import hashlib
import inspect
import json
import os
import re
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from pydantic import ValidationError

from src.qa_gen.agentic.models import Requirement, ResearcherOutput
from src.retrieval.evidence import code_citation, normalize_path

AGENT_NAME = "testgen_researcher"
_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


def _env_int(name: str, default: int, low: int) -> int:
    try:
        return max(low, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def _env_float(name: str, default: float, low: float) -> float:
    try:
        return max(low, float(os.getenv(name, str(default))))
    except ValueError:
        return default


def researcher_budget() -> int:
    """Tool calls for the whole first answer (all turns until the first JSON)."""
    return _env_int("QA_RESEARCHER_TOOL_BUDGET", 40, 5)


def revision_allowance() -> int:
    """Extra tool calls for the one revision round (the budget is for the run, not per turn)."""
    return _env_int("QA_RESEARCHER_REVISION_CALLS", 10, 0)


def call_timeout() -> int:
    """Seconds one model request may take. LiteLLM waits 6000 s by default: a stuck request hung a live run for 20 min."""
    return _env_int("QA_RESEARCHER_CALL_TIMEOUT", 400, 30)


def run_seconds() -> int:
    """Wall-clock limit for the researcher. When it is reached the best answer so far is kept."""
    return _env_int("QA_RESEARCHER_SECONDS", 900, 60)


def llm_retries() -> int:
    """Retries of one model request after a rate limit (429) or an API error. Seen live: both stage 2 re-runs stopped at the
    first 429 of the provider (2026-12-09)."""
    return _env_int("QA_LLM_RETRIES", 8, 0)


def bound_model(model: Any, stage: Optional[str] = None) -> Any:
    """Per-request limits of a LiteLLM model of ADK: a timeout (LiteLLM waits 6000 s by default) and retries on 429.

    The project's FallbackLiteLlm retries transient errors itself (Retry-After, back-off time reported to the stage
    Deadline; src/providers/model_fallback.py), so LiteLLM's own retries are switched off for it (num_retries 0, which
    also sets the OpenAI client's max_retries to 0): two retry layers would multiply the requests and hide the waits.
    Any other LiteLLM model keeps LiteLLM's retries (QA_LLM_RETRIES)."""
    extra = getattr(model, "_additional_args", None)
    if isinstance(extra, dict):
        if extra.get("timeout") is None or getattr(model, "_qa_default_timeout", False):  # the wrapper's generic default
            extra["timeout"] = call_timeout()
            if getattr(model, "_qa_default_timeout", False):
                model._qa_default_timeout = False
        if getattr(model, "_qa_owns_retries", False):
            extra["num_retries"] = 0
        elif llm_retries():
            extra.setdefault("num_retries", llm_retries())
        from src.providers.model_fallback import stage_max_output_tokens

        cap = stage_max_output_tokens(stage)
        if cap and extra.get("max_tokens") is None:  # a looping answer ends at the cap, not at the provider's ceiling
            extra["max_tokens"] = cap
        if stage:
            from src.providers.model_fallback import stage_thinking

            thinking = stage_thinking(stage)
            if thinking is False:  # providers.yaml testgen_stages.<stage>.thinking: false
                body = dict(extra.get("extra_body") or {})
                body["chat_template_kwargs"] = {**(body.get("chat_template_kwargs") or {}), "enable_thinking": False}
                extra["extra_body"] = body
            elif thinking is True and hasattr(model, "_qa_thinking_switch"):
                # thinking: true says this model's thinking can be switched off: a request dropped after a long wait
                # is sent again without it (model_fallback.call_with_retries) instead of identically.
                model._qa_thinking_switch = True
    return model


def run_budget(max_calls: int) -> Any:
    """A ToolBudget counted over the whole run, not per invocation. Each turn (answer, JSON repair, revision) is a new ADK
    invocation, and the per-invocation counter let one live run make 84 calls on a 40-call budget.
    Raise `max_calls` to give a later turn more calls."""
    from qa_agent.team.budget import ToolBudget

    class RunBudget(ToolBudget):
        def _key(self, ctx: Any) -> str:  # noqa: ARG002 - one counter for the run
            return "run"

        def used(self) -> int:
            with self._lock:
                return self._counts.get("run", 0)

    return RunBudget(max_calls)


def _loads(text: str) -> Any:
    """json.loads that accepts a raw newline or tab inside a string. A model often writes one in a long text value
    (seen live: "Invalid control character at: line 17"), which strict JSON refuses; the value keeps the character."""
    return json.loads(text, strict=False)


_TOOL_MARKUP = re.compile(r"</?(?:function|tool_call|tool_response|parameter)\b[^>]*>", re.I)


def _drop_cut_tail(t: str) -> str:
    """A reply cut off in the middle of a value: the text up to the last element that was completed, with the open brackets
    closed. Nothing is invented: the half-written element is dropped. Returns `t` when no element was completed."""
    stack, last, in_str, esc = [], None, False, False
    for i, ch in enumerate(t):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]" and stack:
            stack.pop()
            last = (i, list(stack))
    if last is None or (not stack and not in_str):
        return t
    i, open_ = last
    return t[:i + 1].rstrip().rstrip(",") + "".join(reversed(open_))


def extract_json(text: str) -> Dict[str, Any]:
    """The JSON object in a model reply: a ```json fence, else the outermost {...}. Raises ValueError."""
    t = (text or "").strip()
    m = _FENCE.search(t)
    if m:
        t = m.group(1)
    else:
        start = t.find("{")
        if start < 0:
            raise ValueError("no JSON object in the reply")
        # a model sometimes writes tool-call markup in the middle of its answer (`</function></tool_call>`) and stops: what
        # follows is not JSON, and what came before is a reply cut off, which repair_json closes (no value is invented)
        cut = _TOOL_MARKUP.search(t, start)
        if cut:
            t = t[:cut.start()]
        end = t.rfind("}")
        t = t[start:end + 1] if end > start and not cut else t[start:]
    try:
        data = _loads(t)
    except json.JSONDecodeError as first:
        fixed = repair_json(t)
        if fixed is None:
            fixed = repair_json(_drop_cut_tail(t))  # a reply cut off inside a value: keep the elements that were completed
        if fixed is None:
            # say where and show the text there: the error alone ("Expecting ',' delimiter: line 83 column 17") tells
            # neither the model (in the repair turn) nor a person (in parse_errors) what to change
            raise json.JSONDecodeError(f"{first.msg} near {error_excerpt(t, first.pos)}", t, first.pos) from None
        data = fixed
    if not isinstance(data, dict):
        raise ValueError("the reply is not a JSON object")
    return data


def error_excerpt(text: str, pos: int, before: int = 70, after: int = 30) -> str:
    """The text around a parse error, the error position marked with ⟪HERE⟫, on one line."""
    head, tail = text[max(0, pos - before):pos], text[pos:pos + after]
    return repr(head)[1:-1] + "⟪HERE⟫" + repr(tail)[1:-1]


CUT_OFF_CHARS = 120_000  # about 30k tokens of JSON: longer than any good answer of a stage seen so far


def json_repair_prompt(error: str, tools: bool = False, reply_chars: Optional[int] = None) -> str:
    """The repair turn after an unparseable reply: the parser's message (with the text at the error) and, for the usual cause
    of a delimiter error, how to write it. A bare "reply with the JSON only" got the identical broken reply back (seen live:
    the same error at the same character twice), because the model does not know what was wrong."""
    hint = ""
    if any(k in error for k in ("delimiter", "Unterminated string", "Invalid control character", "Expecting property name")):
        hint = ("\nThe usual cause: a double quote inside a text value. Inside a JSON string write it as \\\" "
                "(for example \"shows \\\"No results\\\"\") or use single quotes ('No results'); write a line break "
                "as \\n. Put a comma between items.")
    if reply_chars and reply_chars >= CUT_OFF_CHARS:
        # a reply this long most likely hit the output cap: a repair of the same size would be cut off again
        hint += ("\nYour reply was very long (" + f"{reply_chars:,}" + " characters) and was probably cut off at the "
                 "output limit. Write it shorter: no repeated text, short titles and reasons, each item once.")
    return ("Your reply was not the JSON object described. The parser said:\n" + error[:600] + hint +
            "\n\nReply with ONLY the complete corrected JSON object now" + ("" if tools else ", no tool calls") + ".")


_REPEAT = re.compile(r'''((?:"(?:[^"\\\n]|\\.)*"\s*\+\s*)*)"((?:[^"\\\n]|\\.)*)"\.repeat\(\s*(\d{1,4})\s*\)((?:\s*\+\s*"(?:[^"\\\n]|\\.)*")*)''')
_LITERAL = re.compile(r'"((?:[^"\\\n]|\\.)*)"')


def _expand_repeats(text: str) -> str:
    """A model writing a boundary value often puts code in the JSON: `"a" + "a".repeat(127)`. Replace such an expression
    (string literals joined with +, with .repeat(n)) by the string it stands for."""
    def lit(s: str) -> str:
        return "".join(json.loads('"' + m.group(1) + '"') for m in _LITERAL.finditer(s))

    def one(m: "re.Match[str]") -> str:
        try:
            body = lit(m.group(1)) + json.loads('"' + m.group(2) + '"') * int(m.group(3)) + lit(m.group(4))
        except (ValueError, json.JSONDecodeError):
            return m.group(0)
        return json.dumps(body, ensure_ascii=False)
    return _REPEAT.sub(one, text) if ".repeat(" in text else text


def repair_json(text: str, max_fixes: int = 60) -> Any:
    """Parse `text` after fixing the usual slips of a model writing long JSON: a missing comma between values, an unescaped
    quote inside a string, a trailing comma, a reply cut off before its closing brackets. Returns the parsed value, or None when
    it cannot be repaired. Only these mechanical fixes: no value is invented.

    Inner quotes are escaped first by reading the JSON structure around each quote (`_escape_inner_quotes`): the error-driven
    loop alone cannot repair a quote that ends right where its string ends (`"shows "No results""`), a value wrapped in
    quotes (`""No results""`) or a quoted phrase followed by a comma (`"shows "X", then"`). The loop on the text as written
    is the fallback."""
    t = _expand_repeats(text)
    escaped = _escape_inner_quotes(t)
    if escaped != t:
        fixed = _repair_loop(escaped, max_fixes)
        if fixed is not None:
            return fixed
    return _repair_loop(t, max_fixes)


def _repair_loop(t: str, max_fixes: int) -> Any:
    for _ in range(max_fixes):
        try:
            return _loads(t)
        except json.JSONDecodeError as e:
            pos, msg = e.pos, e.msg
            if msg.startswith("Illegal trailing comma") and t[pos:pos+1] == ",":
                t = t[:pos] + t[pos+1:]
                continue
            if msg.startswith("Expecting ',' delimiter"):
                prev = t[:pos].rstrip()
                if pos < len(t) and t[pos] in '"{[' and prev[-1:] in '}]"0123456789el':
                    t = t[:pos] + "," + t[pos:]  # `"a": "x" "b": 1` / `} {`: the comma is missing
                    continue
                if prev.endswith('"') and pos < len(t):
                    q = len(prev) - 1
                    t = t[:q] + '\\"' + t[q + 1:]  # `"say "hi" now"`: the string ended early at an inner quote
                    continue
                if pos >= len(t):  # cut off: close what is open
                    break
                return None
            if msg.startswith(("Expecting property name", "Expecting value")):
                m = re.search(r",\s*$", t[:pos])
                if m:  # a trailing comma before } or ]
                    t = t[:m.start()] + t[m.end():]
                    continue
                if pos >= len(t):
                    break
                return None
            if msg.startswith("Unterminated string") or pos >= len(t) - 1:
                break
            return None
    # cut off: drop the unfinished tail and close the open brackets
    stack: List[str] = []
    in_str = esc = False
    end = 0
    for i, ch in enumerate(t):
        if in_str:  # an escaped quote (\\") does not end the string
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]" and stack:
            stack.pop()
            end = i + 1
    if not stack:
        return None
    head = re.sub(r",\s*$", "", t[:end] if in_str else t.rstrip())
    try:
        return _loads(head + "".join(reversed(stack)))
    except json.JSONDecodeError:
        return None


_LITERALS = ("true", "false", "null")


def _skip_ws(t: str, i: int) -> int:
    while i < len(t) and t[i] in " \t\r\n":
        i += 1
    return i


def _string_end(t: str, i: int) -> int:
    """Index of the quote that closes the string opening at t[i] (escapes honoured, a line break ends the search), or -1."""
    j = i + 1
    while j < len(t) and t[j] != "\n":
        if t[j] == "\\":
            j += 2
            continue
        if t[j] == '"':
            return j
        j += 1
    return -1


def _value_starts(t: str, i: int) -> bool:
    if i >= len(t):
        return False
    c = t[i]
    if c in '"{[-' or c.isdigit():
        return True
    return any(t.startswith(w, i) and not t[i + len(w):i + len(w) + 1].isalnum() for w in _LITERALS)


def _quote_closes(t: str, j: int, is_key: bool, container: Optional[str]) -> bool:
    """Whether the quote just before t[j], inside a string, ends that string: what follows it must be what JSON allows after
    a string there. Otherwise the quote is part of the text (`"shows "No results" now"`)."""
    k = _skip_ws(t, j)
    if k >= len(t):
        return True
    c = t[k]
    if is_key:
        return c == ":"
    if c in "}]":
        return True
    if c == ",":
        m = _skip_ws(t, k + 1)
        if m >= len(t) or t[m] in "}]":
            return True  # a trailing comma; the loop removes it
        if container == "{":  # the next member: a key string followed by a colon
            e = _string_end(t, m) if t[m] == '"' else -1
            return e > 0 and _skip_ws(t, e + 1) < len(t) and t[_skip_ws(t, e + 1)] == ":"
        return _value_starts(t, m)
    if c == '"':
        return k > j  # `"a" "b"`: a missing comma (the loop adds it); `"No results""`: adjacent, part of the text
    return False


def _escape_inner_quotes(t: str) -> str:
    """Escape the double quotes a model wrote inside a JSON string without a backslash, deciding for each quote from the
    structure around it (`_quote_closes`). Valid JSON comes back unchanged."""
    out: List[str] = []
    stack: List[str] = []
    in_str = is_key = False
    prev = ""  # the last structural character outside strings ('"' after a string)
    i, n = 0, len(t)
    while i < n:
        ch = t[i]
        if in_str:
            if ch == "\\":
                out.append(t[i:i + 2])
                i += 2
                continue
            if ch == '"':
                if _quote_closes(t, i + 1, is_key, stack[-1] if stack else None):
                    in_str, prev = False, '"'
                    out.append(ch)
                else:
                    out.append('\\"')
                i += 1
                continue
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_str = True
            # a key in an object, also after a value whose comma is missing (`"a": "x" "b": 1`)
            is_key = bool(stack) and stack[-1] == "{" and prev != ":"
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            if stack:
                stack.pop()
        if not ch.isspace() and ch != '"':
            prev = ch
        out.append(ch)
        i += 1
    return "".join(out)


_STATUSES = ("cited", "unclear")


def _normalise_statuses(data: Any) -> Any:
    """A requirement whose status is not `cited`/`unclear` must not throw away the whole answer (a 60-requirement reply was
    lost to three `"status": "not_ui_testable"`). Such a requirement moves to `not_ui_testable` (once per item); any other
    unknown status becomes `unclear` with the status as the reason."""
    if not isinstance(data, dict) or not isinstance(data.get("requirements"), list):
        return data
    nut = data.get("not_ui_testable") if isinstance(data.get("not_ui_testable"), list) else []
    listed = {str(n.get("item", "")).strip("[] ").upper() for n in nut if isinstance(n, dict)}
    kept = []
    for r in data["requirements"]:
        status = str(r.get("status", "cited")).strip().lower() if isinstance(r, dict) else "cited"
        if not isinstance(r, dict) or status in _STATUSES:
            kept.append(r)
            continue
        if "not" in status and "ui" in status:
            key = str(r.get("id", "")).strip("[] ").upper()
            if key not in listed:
                listed.add(key)
                nut.append({"item": r.get("id", ""), "reason": r.get("unclear_reason") or r.get("reason")
                            or "marked not UI-testable", "code": r.get("code") or []})
            continue
        kept.append({**r, "status": "unclear", "unclear_reason": r.get("unclear_reason") or f"status given: {status}"})
    return {**data, "requirements": kept, "not_ui_testable": nut}


def _salvage_requirement(r: Any, error: str) -> Dict[str, Any]:
    """One requirement with a field pydantic will never accept (a status, source, or anything the model invents next time)
    must not cost the whole 50+ item answer, as `not_ui_testable` status did on run 20261216-105602. Keep the parts that are
    always safe (id/text/quote/code/pages) and force the rest to the safest value, so the item survives as `unclear` instead
    of taking every other requirement down with it."""
    if not isinstance(r, dict):
        return {"id": "[unparsed]", "text": str(r)[:200], "status": "unclear", "unclear_reason": f"not an object: {error}"}
    safe = {k: r[k] for k in ("id", "text", "task_quote", "code", "pages") if k in r}
    safe.setdefault("id", r.get("id") or "[unparsed]")
    safe.setdefault("text", r.get("text") or "")
    safe["status"] = "unclear"
    safe["unclear_reason"] = r.get("unclear_reason") or f"a field in this item was rejected: {error}"
    return safe


def _validate_requirements_one_by_one(data: Dict[str, Any]) -> Dict[str, Any]:
    """Validate each requirement on its own, so one item with an unexpected field value degrades to `unclear` instead of
    making `ResearcherOutput.model_validate` reject the entire reply. Runs only after the whole-document validation already
    failed once (the common case, every item valid, stays on the fast path with no per-item work)."""
    fixed = []
    for r in data.get("requirements") or []:
        try:
            Requirement.model_validate(r)
        except ValidationError as exc:
            r = _salvage_requirement(r, str(exc).splitlines()[0] if str(exc) else type(exc).__name__)
        fixed.append(r)
    return {**data, "requirements": fixed}


def parse_output(text: str) -> ResearcherOutput:
    data = _normalise_statuses(extract_json(text))
    try:
        return ResearcherOutput.model_validate(data)
    except ValidationError:
        # Known shapes (e.g. a bad status) are already fixed above; this catches anything else pydantic rejects -
        # a bad `source`, a malformed `pages` entry, a future field the model invents - one requirement at a time.
        return ResearcherOutput.model_validate(_validate_requirements_one_by_one(data))


# ----------------------------------------------------------------------------------------------------------------------
# tool-call log (kb_calls in requirements.json)
# ----------------------------------------------------------------------------------------------------------------------
def summarize_call(name: str, args: Dict[str, Any], result: Any) -> Dict[str, Any]:
    entry: Dict[str, Any] = {"tool": name}
    args = {k: v for k, v in (args or {}).items() if k != "project_id"}
    entry["args"] = args
    if not isinstance(result, dict):
        return entry
    if result.get("error"):
        entry["error"] = str(result["error"])[:200]
    if result.get("already_read"):
        entry["skipped"] = "already_read"
    elif result.get("repeated_call"):
        entry["skipped"] = "repeated_call"
    elif result.get("error") and result.get("budget") is not None:
        entry["skipped"] = "budget"
    if name == "search":
        entry["top_hits"] = [h.get("citation") or h.get("symbol_or_path") for h in (result.get("results") or [])[:6]]
    elif name == "read_source":
        entry["citation"] = result.get("citation")
    elif name == "query_facts":
        entry["count"] = result.get("count")
    elif name == "graph":
        entry["keys"] = [k for k, v in result.items() if isinstance(v, list) and v][:6]
    elif name == "form_rules":
        entry["messages"] = [r.get("message_citation") for r in (result.get("rules") or []) if r.get("message_citation")]
    elif name == "ui_scan":
        entry["file"] = result.get("file")
        entry["elements"] = len(result.get("elements") or [])
    elif name == "customizations":
        entry["files"] = len(result.get("files") or result.get("items") or [])
    return entry


def _read_range(start: Any, end: Any) -> Tuple[int, int]:
    """read_source's own range rule (src/retrieval/tools.py), imported late: that module pulls in the database layer."""
    from src.retrieval.tools import resolve_read_range

    return resolve_read_range(start, end)


def _split_ref(ref: Any) -> Tuple[str, Optional[int], Optional[int]]:
    from src.retrieval.tools import split_ref_range

    return split_ref_range(str(ref or ""))


_NON_FILE_REF = ("u_", "brd_page:", "doc:", "wiki:")
_CITATION = re.compile(r"^(?P<path>.+?):(?P<a>\d+)(?:\s*-\s*(?P<b>\d+))?(?:@(?P<commit>[0-9a-fA-F]{6,40}))?$")


def read_key(ref: Any) -> Optional[str]:
    """The file a read_source `ref` names, in one spelling: '@commit', a ':a-b' / '#La-Lb' range, leading '/' and './' and
    backslashes removed. None for refs that are not files (unit ids, BRD pages, wiki: refs). Why: the cache keyed on the raw
    ref, so 'x.phtml:14-51' (27 calls in one live run) and '/x.phtml' never matched the 'x.phtml' that was read."""
    raw = str(ref or "").strip().strip("`")
    if not raw or raw.lower().startswith(_NON_FILE_REF):
        return None
    path, _a, _b = _split_ref(raw)
    return normalize_path(path) or None


def _parse_citation(citation: Any) -> Optional[Tuple[str, int, int, Optional[str]]]:
    m = _CITATION.match(str(citation or "").strip())
    if not m:
        return None
    a = int(m.group("a"))
    return normalize_path(m.group("path")), a, int(m.group("b") or a), m.group("commit")


def _merge(intervals: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    out: List[Tuple[int, int]] = []
    for a, b in sorted(intervals):
        if out and a <= out[-1][1] + 1:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _covers(intervals: List[Tuple[int, int]], a: int, b: int) -> bool:
    """True when every line a..b is inside the union of the intervals (two adjacent reads together cover a range)."""
    return any(x <= a and b <= y for x, y in _merge(intervals))


# ----------------------------------------------------------------------------------------------------------------------
# argument normalisation (first before_tool callback)
# ----------------------------------------------------------------------------------------------------------------------
# Other names models use for a parameter. An alias is applied only when the tool HAS the canonical parameter and does NOT
# have a parameter with the alias name, so the same table is safe for every tool. ADK drops unknown arguments without
# telling the model: the designer sent `end` 15 times and always got the default range.
ARG_ALIASES: Dict[str, Tuple[str, ...]] = {
    "end_line": ("end", "endLine", "endline", "stop", "to", "last_line", "line_end", "line_to", "end_line_number",
                 "lineEnd", "last", "until", "end_lineno"),
    "start_line": ("start", "from", "line", "first_line", "line_start", "startLine", "startline", "start_line_number",
                   "lineStart", "first", "begin", "start_lineno"),
    "ref": ("path", "file", "file_path", "filepath", "filename", "citation", "source", "file_name"),
    "path": ("file", "template", "ref", "file_path", "filepath", "template_path", "filename", "citation", "file_name"),
    "around_line": ("line", "line_number", "lineno", "near_line", "near", "around", "start_line", "focus_line"),
    "query": ("q", "search_query", "query_text", "text", "keywords", "search"),
    "top_k": ("k", "limit", "max_results", "num_results", "n"),
    "project_id": ("project", "projectId", "project_name"),
}
_RANGE_VALUE = re.compile(r"^\s*L?(\d+)\s*(?:[-–:,]|\.\.)?\s*L?(\d+)?\s*$")
_INT = re.compile(r"-?\d+")


def tool_params(tool: Any) -> Optional[Dict[str, str]]:
    """Parameter name -> annotation text of a tool (a FunctionTool's function, or its declaration); None when unknown."""
    params: Optional[Dict[str, str]] = None
    func = getattr(tool, "func", None)
    if callable(func):
        try:
            sig = inspect.signature(func)  # follows __wrapped__ of @sandboxed tools to the real parameters
            params = {k: str(v.annotation) for k, v in sig.parameters.items()
                      if k not in {"tool_context", "self"} and v.kind not in (v.VAR_POSITIONAL, v.VAR_KEYWORD)}
        except (TypeError, ValueError):
            params = None
    if params is None:
        try:
            decl = tool._get_declaration()  # MCP and other declared tools
            props = getattr(getattr(decl, "parameters", None), "properties", None) or {}
            if not props:
                props = (getattr(decl, "parameters_json_schema", None) or {}).get("properties") or {}
            params = {k: str(getattr(v, "type", None) or (v.get("type") if isinstance(v, dict) else "")) for k, v in props.items()} or None
        except Exception:  # noqa: BLE001 - a tool without a readable declaration is left alone
            params = None
    return params


def _is_int_param(annotation: str) -> bool:
    a = annotation.lower()
    return bool(re.search(r"\bint\b|integer", a)) and "list" not in a and "dict" not in a


def _is_bool_param(annotation: str) -> bool:
    return "bool" in annotation.lower()


def _to_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    m = _INT.search(str(value))
    return int(m.group(0)) if m else None


def _call_key(tool_context: Any, args: Dict[str, Any]) -> Any:
    return getattr(tool_context, "function_call_id", None) or id(args)


class ArgNormalizer:
    """before_tool callback (first in the chain): rewrites the model's arguments IN PLACE into the tool's real parameters.
    ADK hands the same dict to the later callbacks and to the tool, so the repeat cache, the loop guard and the tool all see
    one canonical form. Renamed and dropped arguments are reported back to the model (`args_note` on the result) and in the
    call log (`ignored_args`), so a wrong name is corrected once instead of being retried."""

    def __init__(self, log: Optional["CallLog"] = None) -> None:
        self.log = log
        self._notes: Dict[Any, Dict[str, Any]] = {}
        self._lock = threading.Lock()

    def normalize(self, tool: Any, args: Dict[str, Any]) -> Dict[str, Any]:
        """Normalise `args` in place; returns the note ({renamed, ignored_args, unparsed}) - empty when nothing changed."""
        params = tool_params(tool)
        note: Dict[str, Any] = {}
        if params is None or not isinstance(args, dict):
            return note
        renamed: Dict[str, str] = {}
        ignored: Dict[str, Any] = {}
        for key in [k for k, v in args.items() if v is None or (isinstance(v, str) and not v.strip())]:
            args.pop(key)  # '' / None mean "not given": the tool default applies
        for canonical, aliases in ARG_ALIASES.items():
            if canonical not in params:
                continue
            for alias in aliases:
                if alias in params or alias not in args:
                    continue
                value = args.pop(alias)
                if canonical in args:
                    ignored[alias] = value
                else:
                    args[canonical] = value
                    renamed[alias] = canonical
        has_range = "start_line" in params and "end_line" in params
        if has_range and "lines" in args and "lines" not in params:  # lines: '12-40' / [12, 40] / 12
            value = args.pop("lines")
            a, b = self._range_value(value)
            if a is not None and "start_line" not in args:
                args["start_line"] = a
                if b is not None and "end_line" not in args:
                    args["end_line"] = b
                renamed["lines"] = "start_line/end_line"
            else:
                ignored["lines"] = value
        if has_range or "around_line" in params:  # a line-addressed file tool: its ref / path names a file
            for ref_key in ("ref", "path"):
                if ref_key in params and isinstance(args.get(ref_key), str):
                    if self._clean_ref(args, ref_key, has_range):
                        renamed[f"{ref_key} range"] = "start_line/end_line"
        unparsed: Dict[str, Any] = {}
        for key, annotation in params.items():
            if key not in args:
                continue
            value = args[key]
            if _is_int_param(annotation):
                if isinstance(value, int) and not isinstance(value, bool):
                    continue
                number = _to_int(value)
                if number is None:
                    unparsed[key] = args.pop(key)
                else:
                    args[key] = number
            elif _is_bool_param(annotation) and isinstance(value, str):
                args[key] = value.strip().lower() in {"true", "1", "yes", "on"}
        if has_range and isinstance(args.get("start_line"), int) and isinstance(args.get("end_line"), int) \
                and args["end_line"] < args["start_line"]:
            args["start_line"], args["end_line"] = args["end_line"], args["start_line"]
        for key in [k for k in args if k not in params]:
            ignored[key] = args.pop(key)
        if renamed:
            note["renamed"] = renamed
        if ignored:
            note["ignored_args"] = ignored
        if unparsed:
            note["unparsed"] = unparsed
        return note

    @staticmethod
    def _range_value(value: Any) -> Tuple[Optional[int], Optional[int]]:
        if isinstance(value, (list, tuple)) and value:
            a = _to_int(value[0])
            return a, (_to_int(value[1]) if len(value) > 1 else None)
        if isinstance(value, int) and not isinstance(value, bool):
            return value, None
        m = _RANGE_VALUE.match(str(value or ""))
        if not m:
            return None, None
        return int(m.group(1)), (int(m.group(2)) if m.group(2) else None)

    @staticmethod
    def _clean_ref(args: Dict[str, Any], key: str, has_range: bool) -> bool:
        """Strip a ':a-b' range off the file ref. The range becomes start_line/end_line with read_source's own rule: when
        no end_line is given and start_line is missing or its default 1 (models often send the defaults). Returns True when
        it overrode an explicit start_line=1 (the note tells the model)."""
        raw = args[key].strip().strip("`")
        if raw.lower().startswith(_NON_FILE_REF):
            args[key] = raw
            return False
        path, a, b = _split_ref(raw)
        args[key] = normalize_path(path) or raw
        if not has_range or a is None or "end_line" in args:
            return False
        given = "start_line" in args
        start = _to_int(args.get("start_line"))
        if given and start is not None and start > 1:  # read_source treats 0, a negative or no number as missing
            return False
        args["start_line"], args["end_line"] = a, b
        if b is None:
            args.pop("end_line")
        return given

    def before_tool(self, tool: Any, args: Dict[str, Any], tool_context: Any) -> None:
        note = self.normalize(tool, args)
        if note:
            with self._lock:
                if len(self._notes) > 256:  # notes whose after_tool never came (a crashed call)
                    self._notes.clear()
                self._notes[_call_key(tool_context, args)] = note
        return None

    def take(self, tool_context: Any, args: Dict[str, Any]) -> Dict[str, Any]:
        """The note of this call (once): the call log copies it into the kb_calls entry."""
        with self._lock:
            return self._notes.pop(_call_key(tool_context, args), {})

    def peek(self, tool_context: Any, args: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            return dict(self._notes.get(_call_key(tool_context, args), {}))

    def after_tool(self, tool: Any, args: Dict[str, Any], tool_context: Any, tool_response: Any) -> None:
        """Tell the model which of its argument names were wrong (in place: a non-None return would end the chain)."""
        note = self.peek(tool_context, args)
        if not note or not isinstance(tool_response, dict):
            return None
        params = ", ".join((tool_params(tool) or {}).keys())
        parts = [f"'{k}' was read as {v}" for k, v in (note.get("renamed") or {}).items()]
        parts += [f"'{k}' is not a parameter and was ignored" for k in (note.get("ignored_args") or {})]
        parts += [f"'{k}'={v!r} is not a number and was ignored" for k, v in (note.get("unparsed") or {}).items()]
        tool_response["args_note"] = (f"{getattr(tool, 'name', 'tool')} parameters are: {params}. " + "; ".join(parts) + ".")
        return None


# ----------------------------------------------------------------------------------------------------------------------
# repeat reads
# ----------------------------------------------------------------------------------------------------------------------
class ReadOnce:
    """before_tool callback: a read_source of lines this run already has gets a short reminder instead of the text again.

    What counts as read: the union of every range read_source returned for the file (and ranges a stage marks with
    `mark_read` because it put that code in the prompt). A ui_scan does not count: it returns element rows, not the file's
    text. Paths are compared in one spelling (`read_key`), the request's range is worked
    out with read_source's own rule (`resolve_read_range`) and clipped to the file length once it is known. The reminder
    carries the citation of exactly the requested lines, so the model can cite them without asking again.

    It runs before the budget counter, so the first `free_repeats` repeats cost no budget (models re-read the same lines
    many times otherwise). Later repeats still get the reminder but are charged to the budget: seen live, a model called
    the same read 171 times in a row, and a free reminder never ended that loop."""

    def __init__(self, free_repeats: Optional[int] = None, charge: Any = None) -> None:
        self.read: Dict[str, List[Tuple[int, int]]] = {}
        self.lengths: Dict[str, int] = {}
        self.commits: Dict[str, str] = {}
        self.repeats = 0
        self.free_repeats = _env_int("QA_RESEARCHER_FREE_REPEATS", 6, 0) if free_repeats is None else free_repeats
        self.charge = charge  # the budget's before_tool: counts the call, returns its error once the budget is spent
        self._same: Dict[Tuple[str, int, int], int] = {}
        self._lock = threading.RLock()

    # -- state -----------------------------------------------------------------------------------------------------------
    def mark_read(self, path: str, start: int, end: int, commit: Optional[str] = None, file_lines: Optional[int] = None) -> None:
        """Record lines start..end of `path` as already in the conversation (a stage may call this for code it put in the
        prompt, so the model is not charged for reading it again)."""
        key = read_key(path)
        if not key:
            return
        with self._lock:
            if file_lines:
                self.lengths[key] = int(file_lines)
            a, b = max(1, int(start)), int(end)
            if key in self.lengths:
                b = min(b, self.lengths[key])
            if b >= a:
                self.read[key] = _merge(self.read.get(key, []) + [(a, b)])
            if commit:
                self.commits[key] = str(commit)

    def covers(self, path: str, start: Any = None, end: Any = None) -> bool:
        """True when the read_source call (path, start, end) would return only lines this run already read."""
        return self._requested(path, start, end)[1] is not None

    def _requested(self, ref: Any, start: Any, end: Any) -> Tuple[Optional[str], Optional[Tuple[int, int]]]:
        key = read_key(ref)
        if not key:
            return None, None
        a, b = _read_range(start, end)
        with self._lock:
            n = self.lengths.get(key)
            if n is not None:
                if a > n:  # past the end: let read_source say how long the file is
                    return key, None
                b = min(b, n)
            return key, ((a, b) if _covers(self.read.get(key, []), a, b) else None)

    # -- callbacks -------------------------------------------------------------------------------------------------------
    def before_tool(self, tool: Any, args: Dict[str, Any], tool_context: Any) -> Optional[Dict[str, Any]]:
        if getattr(tool, "name", "") != "read_source":
            return None
        start, end = args.get("start_line"), args.get("end_line")
        ref = args.get("ref")
        _path, ref_a, ref_b = _split_ref(ref)
        if ref_a is not None and start is None and end is None:  # a range inside the ref, not yet normalised
            start, end = ref_a, ref_b
        key, rng = self._requested(ref, start, end)
        if key is None or rng is None:
            return None
        a, b = rng
        with self._lock:
            self.repeats += 1
            repeats = self.repeats
            times = self._same[(key, a, b)] = self._same.get((key, a, b), 0) + 1
            commit = self.commits.get(key)
        if repeats > self.free_repeats and self.charge is not None:
            spent = self.charge(tool, args, tool_context)
            if spent is not None:
                return spent
        citation = code_citation(key, a, b, commit)
        note = (f"You already read {key} lines {a}-{b} in this run; the text is earlier in this conversation. "
                f"Cite {citation} (or any range inside it), or read a different range.")
        if times >= 3:
            note = (f"STOP: this is call {times + 1} of the same read. You have this text already. "
                    "Do not call read_source for it again; write the final JSON object now.")
        return {"already_read": True, "citation": citation, "note": note}

    def after_tool(self, tool: Any, args: Dict[str, Any], tool_context: Any, tool_response: Any) -> None:
        name = getattr(tool, "name", "")
        if not isinstance(tool_response, dict) or tool_response.get("already_read") or tool_response.get("repeated_call"):
            return None
        if name == "read_source":
            if tool_response.get("error"):
                if tool_response.get("file_lines") is not None and read_key(args.get("ref")):
                    with self._lock:
                        self.lengths[read_key(args.get("ref"))] = int(tool_response["file_lines"])
                return None
            parsed = _parse_citation(tool_response.get("citation"))
            if parsed:
                path, a, b, commit = parsed
                n = tool_response.get("file_lines")
                if n is None and not tool_response.get("truncated"):
                    _req_a, req_b = _read_range(args.get("start_line"), args.get("end_line"))
                    if b < req_b and "end_line" in args:  # fewer lines than asked: the file ends at b
                        n = b
                self.mark_read(path, a, b, commit, n)
        # ui_scan is NOT a read: it returns element rows (tag, id, label, locators), not the template text (PHP branches,
        # messages outside elements, scripts). Marking its file as read refused the later read_source of those lines with
        # "the text is earlier in this conversation", which was false.
        return None


# ----------------------------------------------------------------------------------------------------------------------
# forcing the final answer (loops, time)
# ----------------------------------------------------------------------------------------------------------------------
FINAL_NOW = ("STOP USING TOOLS ({reason}). Tools are no longer available. Reply now with your final output - the JSON "
             "object described in your instructions, complete - built only from what earlier tool results returned. "
             "Where that evidence is missing, say so in the output the way your instructions describe.")


def _budget_of(log_or_budget: Any) -> Any:
    return log_or_budget.budget if isinstance(log_or_budget, CallLog) else log_or_budget


def _used(budget: Any) -> int:
    used = getattr(budget, "used", None)
    if callable(used):
        return int(used())
    counts = getattr(budget, "_counts", None) or {}
    return max(counts.values(), default=0)


def force_final(log_or_budget: Any, reason: str = "final answer forced") -> None:
    """Make the next model request of this run a tool-less 'answer now' request: the budget's cap drops to the calls used
    so far (ToolBudget then refuses further calls), and the guarded before_model strips the tools and tells the model why.
    Raising `max_calls` again (`grant_calls`) lifts it, e.g. for a revision round."""
    budget = _budget_of(log_or_budget)
    log = log_or_budget if isinstance(log_or_budget, CallLog) else getattr(budget, "_qa_log", None)
    if budget is not None:
        used = _used(budget)
        budget.max_calls = min(budget.max_calls, used) if budget.max_calls > 0 else used
        budget._qa_forced_at = budget.max_calls
        budget._qa_forced_reason = reason
    if log is not None:
        log.final_forced = log.final_forced or reason
        log.events.append({"event": "final_forced", "reason": reason, "after_calls": len(log.calls)})
        if log.progress:
            print(f"[{log.label}] final answer forced: {reason}", file=sys.stderr, flush=True)


def is_forced(log_or_budget: Any) -> bool:
    """True while the final answer is forced (until `grant_calls` raises the cap again)."""
    budget = _budget_of(log_or_budget)
    if budget is None:
        return bool(isinstance(log_or_budget, CallLog) and log_or_budget.final_forced)
    at = getattr(budget, "_qa_forced_at", None)
    return at is not None and budget.max_calls <= at


def forced_reason(log_or_budget: Any) -> str:
    return str(getattr(_budget_of(log_or_budget), "_qa_forced_reason", "") or "final answer forced")


def grant_calls(log_or_budget: Any, extra: int) -> None:
    """Give a later turn `extra` more tool calls on top of what was used (lifts a forced final answer; the deadline check in
    before_model forces it again if time is up)."""
    budget = _budget_of(log_or_budget)
    if budget is not None:
        budget.max_calls = max(budget.max_calls, _used(budget)) + int(extra)


def strip_tools(llm_request: Any, message: str) -> None:
    """The model request goes out with no tools and one more user message (the same mechanism as ToolBudget.before_model)."""
    from google.genai import types

    cfg = getattr(llm_request, "config", None)
    if cfg is not None:
        cfg.tools = None
        if hasattr(cfg, "tool_config"):
            cfg.tool_config = None
    llm_request.contents.append(types.Content(role="user", parts=[types.Part(text=message)]))


# Arguments that only choose which part of the same answer is shown first, or how much of it (ui_scan's around_line, a
# search's top_k): two calls that differ only in these may well return the same thing without the model looping.
VIEW_ARGS = frozenset({"around_line", "top_k", "limit", "max_results"})
# List values of a result that are metadata, not hits (a result whose hit lists are all empty is an empty result).
_META_LISTS = frozenset({"degraded", "packs", "expected_args", "disabled_modules", "warnings", "notes", "hints"})
_COUNT_KEYS = ("count", "returned", "total")


def is_empty_result(result: Any) -> bool:
    """True for a lookup that found nothing: a count of 0, or every hit list empty (and no citation or content). Two
    different lookups that both find nothing are a model narrowing its search, not a loop."""
    if not isinstance(result, dict) or result.get("citation") or result.get("content"):
        return False
    if any(isinstance(result.get(k), int) and not isinstance(result.get(k), bool) and result.get(k) == 0
           for k in _COUNT_KEYS):
        return True
    hits = [v for k, v in result.items() if isinstance(v, (list, tuple)) and k not in _META_LISTS]
    return bool(hits) and all(len(v) == 0 for v in hits)


def _is_budget_refusal(result: Any) -> bool:
    return isinstance(result, dict) and "budget" in result and bool(result.get("error"))


class LoopGuard:
    """Stops identical tool calls. Call signature = tool + canonical args (after ArgNormalizer); result signature = tool +
    citation, or a hash of the result. The 2nd identical call is answered from memory (not run, not charged) and the 2nd
    identical result for different args ends the exploration: both force the final answer, because a model that repeats
    itself has stopped learning anything new (live runs: 15, 27 and 48 identical reads in a row).

    Not loops: a retry of a call whose result was an error (one identical retry is allowed; a second error then counts);
    two different lookups that both found nothing (`is_empty_result`); and a call that differs from an earlier one only in
    a view argument (`VIEW_ARGS`, e.g. ui_scan around_line on a small template) - the first such repeat gets a note, a
    second one with the same result forces the answer."""

    def __init__(self, budget: Any, log: Optional["CallLog"] = None, limit: Optional[int] = None) -> None:
        self.budget = budget
        self.log = log
        self.limit = _env_int("QA_LOOP_LIMIT", 2, 2) if limit is None else max(2, int(limit))
        self.trips = 0
        self._calls: Dict[str, int] = {}
        self._errors: Dict[str, int] = {}
        self._first: Dict[str, Dict[str, Any]] = {}
        self._results: Dict[str, str] = {}
        self._view_repeats: Dict[str, int] = {}
        self._n = 0
        self._lock = threading.Lock()

    @staticmethod
    def signature(tool: Any, args: Dict[str, Any], drop: Any = ()) -> str:
        clean = {k: v for k, v in (args or {}).items() if k != "project_id" and k not in drop}
        return f"{getattr(tool, 'name', tool)}|" + json.dumps(clean, sort_keys=True, default=str, ensure_ascii=False)

    @staticmethod
    def result_signature(tool: Any, result: Any) -> Optional[str]:
        if isinstance(result, dict):
            if result.get("error") or result.get("repeated_call"):
                return None  # errors are answered by the call rule; the same error for two inputs is not a loop
            if result.get("citation"):
                return f"{getattr(tool, 'name', tool)}|{result['citation']}"
        if is_empty_result(result):
            return None  # nothing found twice for two different filters: the model is narrowing, not looping
        try:
            blob = json.dumps(result, sort_keys=True, default=str, ensure_ascii=False)
        except (TypeError, ValueError):
            blob = repr(result)
        return f"{getattr(tool, 'name', tool)}#" + hashlib.sha1(blob.encode("utf-8", "replace")).hexdigest()

    def _trip(self, reason: str) -> None:
        self.trips += 1
        force_final(self.log if self.log is not None and self.log.budget is self.budget else self.budget, reason)

    def new_round(self) -> None:
        """Forget the calls seen so far (a new round, e.g. a revision with a list of problems, may need a read again)."""
        with self._lock:
            self._calls.clear()
            self._errors.clear()
            self._results.clear()
            self._view_repeats.clear()

    def before_tool(self, tool: Any, args: Dict[str, Any], tool_context: Any) -> Optional[Dict[str, Any]]:
        sig = self.signature(tool, args)
        with self._lock:
            self._n += 1
            seen = self._calls[sig] = self._calls.get(sig, 0) + 1
            first = dict(self._first.get(sig) or {})
        if seen < self.limit:
            return None
        self._trip(f"identical {getattr(tool, 'name', 'tool')} call repeated {seen} times")
        out: Dict[str, Any] = {"repeated_call": True,
                               "note": "You already made this exact call; its result is earlier in this conversation. "
                                       "Tools are now closed: write the final JSON object from what you have."}
        if first.get("citation"):
            out["citation"] = first["citation"]
        if first.get("call"):
            out["same_as_call"] = first["call"]
        return out

    def after_tool(self, tool: Any, args: Dict[str, Any], tool_context: Any, tool_response: Any) -> None:
        if isinstance(tool_response, dict) and (tool_response.get("repeated_call") or tool_response.get("already_read")):
            return None  # our own reminders are not new results
        sig = self.signature(tool, args)
        if isinstance(tool_response, dict) and tool_response.get("error") and not _is_budget_refusal(tool_response):
            with self._lock:  # an error is not a result: one identical retry is allowed (a transient DB / MCP failure)
                errors = self._errors[sig] = self._errors.get(sig, 0) + 1
                if errors == 1 and self._calls.get(sig, 0) > 0:
                    self._calls[sig] -= 1
            return None
        rsig = self.result_signature(tool, tool_response)
        view = self.signature(tool, args, VIEW_ARGS)
        with self._lock:
            if sig not in self._first:
                citation = tool_response.get("citation") if isinstance(tool_response, dict) else None
                self._first[sig] = {"call": self._n, "citation": citation}
            prev = self._results.get(rsig) if rsig else None
            if rsig and prev is None:
                self._results[rsig] = sig
            view_only, changed = False, ""
            if prev is not None and prev != sig:
                prev_view, prev_args = self._view_of(prev)
                if prev_view == view:
                    repeats = self._view_repeats[rsig] = self._view_repeats.get(rsig, 0) + 1
                    view_only = repeats == 1
                    changed = "/".join(sorted(k for k in VIEW_ARGS if (args or {}).get(k) != prev_args.get(k)))
        if prev is None or prev == sig:
            return None
        if view_only:
            if isinstance(tool_response, dict):
                tool_response["loop_note"] = (f"Same result as your earlier call that differed only in {changed}: that "
                                              "argument changes nothing here. Do not repeat the call; use another tool or "
                                              "file, or write the final JSON object.")
            return None
        self._trip(f"{getattr(tool, 'name', 'tool')} returned the same result for different arguments")
        if isinstance(tool_response, dict):
            tool_response["loop_note"] = ("This is the same result an earlier call returned. Tools are now closed: "
                                          "write the final JSON object from what you have.")
        return None

    @staticmethod
    def _view_of(sig: str) -> Tuple[Optional[str], Dict[str, Any]]:
        """(view-free signature, args) of a stored call signature: `signature(tool, args, VIEW_ARGS)` of the same call."""
        name, _, blob = sig.partition("|")
        try:
            args = json.loads(blob)
        except ValueError:
            return None, {}
        if not isinstance(args, dict):
            return None, {}
        return LoopGuard.signature(SimpleNamespace(name=name), args, VIEW_ARGS), args


# ----------------------------------------------------------------------------------------------------------------------
# tool errors
# ----------------------------------------------------------------------------------------------------------------------
def tool_error_callback(tool: Any, args: Dict[str, Any], tool_context: Any, error: Exception) -> Dict[str, Any]:
    """on_tool_error_callback: a tool that raises answers with the error and its parameter names instead of ending the
    stage (without this callback ADK re-raises, and one int('abc') lost a whole run)."""
    try:
        params = list((tool_params(tool) or {}).keys())
        return {"error": f"{type(error).__name__}: {str(error)[:300]}", "expected_args": params,
                "note": "Fix the arguments and call again, or answer from what you have."}
    except Exception:  # noqa: BLE001 - this callback must always answer
        return {"error": f"{type(error).__name__}", "expected_args": []}


def supports_on_tool_error() -> bool:
    """True when the installed google-adk LlmAgent has `on_tool_error_callback` (2.x does)."""
    try:
        from google.adk.agents import LlmAgent

        return "on_tool_error_callback" in (getattr(LlmAgent, "model_fields", None) or {})
    except Exception:  # noqa: BLE001
        return False


def _safe(fn: Callable[..., Any], fallback: Any = None, label: str = "") -> Callable[..., Any]:
    """A callback that never raises: a bug in our own bookkeeping must not end a model run. Keeps `fn`'s signature (ADK
    binds callback arguments by name)."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            print(f"[callback {label or getattr(fn, '__qualname__', fn)}] ignored {type(exc).__name__}: {str(exc)[:160]}",
                  file=sys.stderr, flush=True)
            return fallback

    return wrapper


def guarded_callbacks(log: "CallLog", budget: Any) -> Dict[str, Any]:
    """The callback kwargs every stage agent passes to LlmAgent(...):

    before_tool: ArgNormalizer -> LoopGuard -> ReadOnce -> budget (first non-None answer wins: repeats skip the budget);
    after_tool: argument note -> ReadOnce -> LoopGuard -> call log (all return None, they annotate results in place);
    before_model: deadline check (log.deadline, set by run_bounded) -> forced final answer -> budget;
    on_tool_error: tool exceptions become error results (only when the installed ADK supports it).
    Sets log.read_once, log.budget, log.loop_guard and log.normalizer."""
    normalizer = ArgNormalizer(log)
    guard = LoopGuard(budget, log=log)
    once = ReadOnce(charge=budget.before_tool if budget is not None else None)
    log.read_once, log.budget, log.loop_guard, log.normalizer = once, budget, guard, normalizer
    if budget is not None:
        budget._qa_log = log

    def before_model(callback_context: Any, llm_request: Any) -> None:
        deadline = log.deadline
        if deadline is not None and not is_forced(log):
            if deadline.soft_reached():
                force_final(log, f"time limit of {deadline.seconds:.0f} s reached")
            elif deadline.hard_remaining() <= deadline.hard_reserve():  # only when hard_factor is ~1
                force_final(log, f"hard time limit of {deadline.hard_seconds:.0f} s is near")
        if is_forced(log):
            strip_tools(llm_request, FINAL_NOW.format(reason=forced_reason(log)))
            return None
        return budget.before_model(callback_context, llm_request) if budget is not None else None

    before_tool = [_safe(normalizer.before_tool), _safe(guard.before_tool), _safe(once.before_tool)]
    if budget is not None:
        before_tool.append(_safe(budget.before_tool))
    kwargs: Dict[str, Any] = {
        "before_tool_callback": before_tool,
        "after_tool_callback": [_safe(normalizer.after_tool), _safe(once.after_tool), _safe(guard.after_tool),
                                _safe(log.after_tool)],
        "before_model_callback": _safe(before_model, label="before_model"),
    }
    if supports_on_tool_error():
        kwargs["on_tool_error_callback"] = tool_error_callback
    return kwargs


# ----------------------------------------------------------------------------------------------------------------------
# time: active-time deadline
# ----------------------------------------------------------------------------------------------------------------------
WALL_CEILING_FACTOR = 6.0


def wall_ceiling_seconds(seconds: float) -> float:
    """Wall-clock ceiling of a stage: QA_STAGE_WALL_CEILING seconds when set (0 disables it), else 6 x the soft limit - far
    above the 1.25 x to 5 x of live runs with heavy rate limiting, but finite."""
    raw = os.getenv("QA_STAGE_WALL_CEILING")
    if raw is not None and raw.strip() != "":
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return WALL_CEILING_FACTOR * max(0.0, float(seconds))


class Deadline:
    """A stage time limit counted in ACTIVE time: wall time minus provider rate-limit waits (reported by the model wrapper
    through `add_wait`) and minus time inside `with deadline.paused():` (e.g. the judge). Why: in live runs 75-85 % of a
    stage's 1800 s went to 429 back-off, so the stage was cut off before it did its work.

    At the soft limit (`seconds` of active time) the guarded before_model forces the final answer: tools are removed and the
    current turn ends with an answer instead of being cancelled. The hard cap (`hard_factor` * seconds, also of ACTIVE time)
    cancels the run (asyncio.TimeoutError in `wait_bounded`) so a model request that hangs cannot hold the run forever: a
    hanging request is active time until it fails. Both limits count the same clock, so the soft limit always comes first
    (with hard_factor 1 the answer is forced `hard_reserve()` seconds before the cap). A wall-time cap would fire first
    whenever provider waits or paused time (the judge) were more than 1 - 1/hard_factor of the run - live runs had 75-85 %
    waits - and cancel the turn instead of forcing its answer. Waits are bounded elsewhere: each request by its timeout and
    the retries by QA_LLM_RETRIES / QA_LLM_RETRY_TOTAL_WAIT, the judge by its own limit. Active-time caps alone would let a
    stage that is endlessly paused or rate limited run forever, so `wall_ceiling` (QA_STAGE_WALL_CEILING seconds, default
    `WALL_CEILING_FACTOR` x the soft limit, 0 = off) is an absolute wall-clock backstop that `wait_bounded` enforces."""

    def __init__(self, seconds: float, hard_factor: float = 2.5, clock: Callable[[], float] = time.monotonic,
                 wall_ceiling: Optional[float] = None) -> None:
        self.seconds = float(seconds)
        self.hard_factor = max(1.0, float(hard_factor))
        self.clock = clock
        # absolute wall-clock backstop (seconds, 0 = none): the active-time caps above never fire while a stage keeps
        # being paused or waiting, so something must still bound the run's real duration
        self.wall_ceiling = wall_ceiling_seconds(self.seconds) if wall_ceiling is None else max(0.0, float(wall_ceiling))
        self.stop_reason = ""
        self.t0 = clock()
        self.waited = 0.0
        self.paused_total = 0.0
        self.waited_by_kind: Dict[str, float] = {}
        self._pause_depth = 0
        self._pause_t0 = 0.0
        self._lock = threading.Lock()

    def add_wait(self, seconds: float, kind: str = "") -> None:
        """Provider back-off / throttle wait. Ignored while paused (that time is already excluded)."""
        with self._lock:
            if self._pause_depth == 0:
                self.waited += max(0.0, float(seconds))
                if kind:
                    self.waited_by_kind[kind] = self.waited_by_kind.get(kind, 0.0) + max(0.0, float(seconds))

    @contextlib.contextmanager
    def paused(self) -> Iterator[None]:
        with self._lock:
            self._pause_depth += 1
            if self._pause_depth == 1:
                self._pause_t0 = self.clock()
        try:
            yield
        finally:
            with self._lock:
                self._pause_depth -= 1
                if self._pause_depth == 0:
                    self.paused_total += self.clock() - self._pause_t0

    def wall(self) -> float:
        return self.clock() - self.t0

    def active(self) -> float:
        with self._lock:
            paused = self.paused_total + ((self.clock() - self._pause_t0) if self._pause_depth else 0.0)
            return max(0.0, self.wall() - paused - self.waited)

    def soft_reached(self) -> bool:
        return self.active() >= self.seconds

    @property
    def hard_seconds(self) -> float:
        return self.seconds * self.hard_factor

    def hard_remaining(self) -> float:
        """Active seconds left before the hard cap (provider waits and paused time do not use it up)."""
        return max(0.0, self.hard_seconds - self.active())

    def wall_remaining(self) -> float:
        """Real seconds left before the wall-clock ceiling (infinity when there is none)."""
        if self.wall_ceiling <= 0:
            return float("inf")
        return max(0.0, self.wall_ceiling - self.wall())

    def hard_reserve(self) -> float:
        """Active seconds before the hard cap at which the answer is forced even if the soft limit was not reached."""
        return 0.1 * self.hard_seconds

    def summary(self) -> Dict[str, float]:
        return {"limit_s": round(self.seconds, 1), "hard_cap_s": round(self.hard_seconds, 1), "wall_s": round(self.wall(), 1),
                "active_s": round(self.active(), 1), "rate_limit_wait_s": round(self.waited, 1),
                "paused_s": round(self.paused_total, 1),
                "waits_by_kind_s": {k: round(v, 1) for k, v in sorted(self.waited_by_kind.items())},
                "wall_ceiling_s": round(self.wall_ceiling, 1), "stopped_by": self.stop_reason}


async def run_bounded(agent: Any, flow: Any, deadline: Deadline, log: Optional["CallLog"]) -> Any:
    """`_run(agent, flow)` under `deadline`: replaces asyncio.wait_for(_run(...), timeout=...). Provider waits of this run are
    reported to the deadline; the soft limit is enforced by the guarded before_model (log.deadline); the hard cap of active time (or the
    wall-clock ceiling) raises asyncio.TimeoutError here."""
    from src.providers.model_fallback import release_wait_meter, use_wait_meter

    if log is not None:
        log.deadline = deadline
    token = use_wait_meter(deadline)
    try:
        return await wait_bounded(_run(agent, flow), deadline)
    finally:
        release_wait_meter(token)


async def wait_bounded(coro: Any, deadline: Deadline) -> Any:
    """Await `coro` until the deadline's hard cap of ACTIVE time or its wall-clock ceiling; then cancel it and raise
    asyncio.TimeoutError (message names which limit; `deadline.stop_reason` is 'hard' or 'wall').

    Use this instead of asyncio.wait_for(coro, timeout=deadline.hard_remaining()): that timeout is fixed when the wait
    starts, so it is a wall-time cap that provider waits and paused time (the judge) use up. Here the wait is re-armed with
    the active time still left after each slice. The wall-clock ceiling is a separate, generous backstop in real time. The
    wait meter (use_wait_meter) must be set by the caller, before the task is created, so the task inherits it."""
    task = asyncio.ensure_future(coro)
    reason = ""
    try:
        while True:
            # at least 0.25 s per slice: during a long pause near the cap the loop must not spin
            wait = max(0.25, min(deadline.hard_remaining(), deadline.wall_remaining()))
            done, _pending = await asyncio.wait({task}, timeout=wait)
            if done:
                return task.result()
            if deadline.hard_remaining() <= 0:
                reason = "hard"
                break
            if deadline.wall_remaining() <= 0:
                reason = "wall"
                break
        deadline.stop_reason = reason
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 - the run is being cut off; its error is moot
            pass
        if reason == "wall":
            raise asyncio.TimeoutError(f"wall-clock ceiling of {deadline.wall_ceiling:.0f} s reached")
        raise asyncio.TimeoutError(f"hard time limit of {deadline.hard_seconds:.0f} s of active time reached")
    finally:
        if not task.done():  # the caller was cancelled: do not leave the run behind
            task.cancel()


def timeout_limit(deadline: Deadline) -> str:
    """Which limit ended a run, for the stage's error message."""
    if deadline.stop_reason == "wall":
        return f"{deadline.wall_ceiling:.0f} s wall-clock ceiling (QA_STAGE_WALL_CEILING)"
    return f"{deadline.hard_seconds:.0f} s hard time limit of active time"


class CallLog:
    def __init__(self, progress: Optional[bool] = None, label: str = "researcher") -> None:
        self.label = label
        self.calls: List[Dict[str, Any]] = []
        self.read_once: Optional[ReadOnce] = None
        self.budget: Any = None
        self.loop_guard: Optional[LoopGuard] = None
        self.normalizer: Optional[ArgNormalizer] = None
        self.deadline: Optional[Deadline] = None
        self.final_forced: Optional[str] = None  # first reason the final answer was forced (loop, time)
        self.events: List[Dict[str, Any]] = []
        self.progress = (os.getenv("QA_RESEARCHER_PROGRESS", "1") != "0") if progress is None else progress
        self._t0 = time.perf_counter()

    def after_tool(self, tool: Any, args: Dict[str, Any], tool_context: Any, tool_response: Any) -> None:
        try:
            entry = summarize_call(getattr(tool, "name", str(tool)), args, tool_response)
            if self.normalizer is not None:
                note = self.normalizer.take(tool_context, args)
                if note.get("ignored_args"):
                    entry["ignored_args"] = note["ignored_args"]
                if note.get("renamed"):
                    entry["renamed_args"] = note["renamed"]
                if note.get("unparsed"):
                    entry["unparsed_args"] = note["unparsed"]
            self.calls.append(entry)
            if self.progress:  # one line per call on stderr: a stalled run shows where it stopped
                print(f"[{self.label} {time.perf_counter() - self._t0:6.0f}s] #{len(self.calls)} "
                      f"{json.dumps(entry, ensure_ascii=False, default=str)[:160]}", file=sys.stderr, flush=True)
        except Exception:  # the log must never break the run
            pass
        return None

    def stats(self) -> Dict[str, Any]:
        """Counters for the stage block of an output file."""
        out: Dict[str, Any] = {"tool_calls": len(self.calls),
                               "repeat_reads_skipped": self.read_once.repeats if self.read_once else 0,
                               "repeated_calls_blocked": sum(1 for c in self.calls if c.get("skipped") == "repeated_call"),
                               "calls_with_ignored_args": sum(1 for c in self.calls if c.get("ignored_args"))}
        if self.final_forced:
            out["final_forced"] = self.final_forced
        if self.deadline is not None:
            out["time"] = self.deadline.summary()
        return out


# ----------------------------------------------------------------------------------------------------------------------
# agent
# ----------------------------------------------------------------------------------------------------------------------
def build_researcher(project_id: str, log: CallLog, provider_name: Optional[str] = None, model_name: Optional[str] = None) -> Any:
    from google.adk.agents import LlmAgent

    from src.mcp_config import with_mcp
    from src.providers.registry import get_provider_registry
    from src.providers.temperature import factual_generate_config
    from src.retrieval.customizations import customizations
    from src.retrieval.sandbox import SOURCE_DATA_RULE
    from src.qa_gen.agentic.form_rules import form_rules
    from src.retrieval.tools import graph, query_facts, read_source, search
    from src.skill_loader import load_skill

    # LiteLLM: bound each request (default 6000 s; a timeout raises, the run keeps its best answer) and retry a 429
    model = bound_model(get_provider_registry().get_adk_model(provider_name=provider_name, model_name=model_name),
                        stage="context")
    instruction = load_skill("testgen-researcher", fallback="Turn the task into requirements with code citations; reply with JSON only.")
    instruction += f"\n\nActive project_id: `{project_id}`. Pass it to every tool.\n\n{SOURCE_DATA_RULE}"
    tools, instruction = with_mcp(AGENT_NAME, [search, read_source, graph, query_facts, customizations, form_rules], instruction)
    budget = run_budget(researcher_budget())
    return LlmAgent(
        name=AGENT_NAME,
        model=model,
        description="Stage 1 of test generation: requirements and the code behind them, from the KB only.",
        # A callable instruction is not templated by ADK: `{product_url}` and JSON braces in the skill stay literal.
        instruction=lambda _ctx, _text=instruction: _text,
        tools=tools,
        generate_content_config=factual_generate_config(),
        # argument normalisation, loop guard, repeat reads, budget, deadline, tool errors (see guarded_callbacks)
        **guarded_callbacks(log, budget),
    )


def task_prompt(task: str, url: Optional[str], kb: Dict[str, Any], site_context: str = "") -> str:
    live = kb.get("live_clues") or {}
    context_note = (
        "SITE CONTEXT (written by a person, about the site under test; use it to understand the site and its flows, "
        "but cite code only from tool results):\n<<<\n" + site_context.strip() + "\n>>>\n\n"
        if site_context.strip() else ""
    )
    live_note = ""
    if live:
        live_note = (
            "LIVE SITE PRE-SCAN (observed directly from the target URL HTML — use this to pick the files the live site "
            "actually renders and avoid inactive/other-theme/unused-module code):\n"
            + json.dumps({k: v for k, v in live.items() if v not in (None, [], {})}, indent=1, ensure_ascii=False)
            + "\n\n"
        )
    list_note = (
        "LISTS IN THE TASK: when the task lists areas to cover (a numbered or bulleted checklist) and/or gives expected behaviour, "
        "every listed area and every distinct expected behaviour is a requirement of its own (quote it in `task_quote`); do not merge "
        "two areas into one requirement and do not drop an area because no code was found for it.\n\n"
    )
    scope_note = list_note + (
        "SCOPE: MAIN FLOWS ONLY. Group small UI details (placeholders, button labels, JS init attributes, internal config "
        "settings) into the main user-facing flow requirements (keep them inside `page_should`), rather than splitting them "
        "into separate micro-requirements. Produce as many requirements as the feature's main user behaviours require.\n\n"
        if not kb.get("thorough")
        else "SCOPE: THOROUGH MODE. Cover all main flows as well as granular UI/config/validation details.\n\n"
    )
    return (
        f"TASK (written by a person):\n<<<\n{task}\n>>>\n\n"
        + context_note +
        f"Site under test: {url or '(not given)'}\n"
        + (f"Live storefront theme: {kb['theme']}. A template in this theme (or its parent themes) wins over the same "
           "template in a parent theme or a module: cite the file this theme renders.\n" if kb.get("theme") else "")
        + live_note
        + scope_note
        + f"KB snapshot {kb.get('snapshot')} at commit {str(kb.get('commit') or '')[:10]}: copy citations from tool results only.\n\n"
        "Find every requirement in the task and the code behind each one, then reply with the JSON object only."
    )


def revision_prompt(issues: List[str]) -> str:
    return (
        "The code checker found these problems in your JSON:\n- " + "\n- ".join(issues) +
        "\n\nFix them: read the code you need with the tools, then reply with the COMPLETE corrected JSON object only "
        "(all requirements, not just the changed ones). If a problem cannot be fixed from the code, set that requirement to "
        "\"unclear\" with unclear_reason."
    )


async def _run(agent: Any, prompts_then: Any) -> Any:  # pragma: no cover - thin ADK glue, exercised by live runs
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.genai import types

    service = InMemorySessionService()
    await service.create_session(app_name="qa_testgen", user_id="testgen", session_id="ctx")
    runner = Runner(agent=agent, app_name="qa_testgen", session_service=service)

    async def turn(text: str) -> str:
        answer = ""
        async for event in runner.run_async(user_id="testgen", session_id="ctx",
                                            new_message=types.Content(role="user", parts=[types.Part(text=text)])):
            if event.content and event.content.parts and event.is_final_response():
                texts = [p.text for p in event.content.parts if getattr(p, "text", None) and not getattr(p, "thought", False)]
                if texts:
                    answer = "\n".join(texts).strip()
        return answer

    return await prompts_then(turn)


def research_task(project_id: str, task: str, url: Optional[str], kb: Dict[str, Any], validate: Any,
                  provider_name: Optional[str] = None, model_name: Optional[str] = None) -> Tuple[Optional[ResearcherOutput], Dict[str, Any]]:
    """Run the researcher. `validate(output) -> list of issues` is the code check; it decides whether to ask for one revision.
    Returns (final output or None, run info: kb_calls, rounds, timings, raw replies, errors)."""
    log = CallLog()
    agent = build_researcher(project_id, log, provider_name, model_name)
    info: Dict[str, Any] = {"rounds": [], "errors": []}
    t0 = time.perf_counter()

    best: Dict[str, Optional[ResearcherOutput]] = {"out": None}  # survives a timeout or a failed turn
    from src.qa_gen.agentic.site_context import load_site_context
    site_context = load_site_context(project_id)

    async def flow(turn: Any) -> Optional[ResearcherOutput]:
        reply = await turn(task_prompt(task, url, kb, site_context))
        out = _parse_or_none(reply, info)
        if out is None:  # one repair turn for unparseable output, with the tools really removed (not only asked)
            force_final(log, "the reply must be the JSON object")
            from src.providers.model_fallback import no_thinking

            last_err = info["errors"][-1] if info["errors"] else {}
            with no_thinking():  # a repair only rewrites; thinking there adds time and the risk of a loop
                reply = await turn(json_repair_prompt(last_err.get("error", ""), reply_chars=last_err.get("reply_chars")))
            out = _parse_or_none(reply, info)
        if out is None:
            return None
        best["out"] = out
        issues = validate(out)
        if not issues and not out.requirements and not log.calls:
            # a valid but empty answer with no investigation at all: nothing in `validate` catches this shape (zero
            # requirements is not by itself wrong), so without this it silently ends the run instead of using the
            # one-revision retry every other validation issue already gets
            issues = ["you answered with zero requirements and made no tool calls. Call search / read_source to "
                      "investigate the task first, or if genuinely nothing applies here, say so in a requirement "
                      "with status 'unclear' and why."]
        info["rounds"].append({"round": 1, "requirements": len(out.requirements), "issues": issues})
        if issues and deadline.soft_reached():
            info["errors"].append({"error": f"researcher reached the {run_seconds()} s time limit (QA_RESEARCHER_SECONDS) "
                                            "after round 1; the revision round was skipped"})
        elif issues:
            if log.budget is not None:  # the revision may read a little more code, on top of what round 1 used
                grant_calls(log, revision_allowance())
            if log.loop_guard is not None:  # a revision may need a range again; a repeat inside it is still caught
                log.loop_guard.new_round()
            reply = await turn(revision_prompt(issues))
            revised = _parse_or_none(reply, info)
            if revised is not None:
                out = revised
                best["out"] = out
                info["rounds"].append({"round": 2, "requirements": len(out.requirements), "issues": validate(out)})
            else:
                # round 1's output is kept as-is, unrevised, even though `issues` says it needs a fix: that must be
                # visible to whoever reads requirements.json, not silently lost in the parse-error list
                info["revision_dropped"] = {"issues": issues,
                                            "note": "the revision turn's reply could not be parsed; round 1's output was kept unrevised"}
        return out

    # Soft limit: run_seconds() of active time (provider rate-limit waits do not count), then the answer is forced.
    # Hard limit: QA_RESEARCHER_HARD_FACTOR (default 2.5) x run_seconds() of active time, then the run is cancelled.
    deadline = Deadline(run_seconds(), hard_factor=_env_float("QA_RESEARCHER_HARD_FACTOR", 2.5, 1.0))

    async def bounded() -> Optional[ResearcherOutput]:
        return await run_bounded(agent, flow, deadline, log)

    try:
        out = asyncio.run(bounded())
    except asyncio.TimeoutError:
        out = best["out"]
        info["errors"].append({"error": f"researcher stopped at the {timeout_limit(deadline)} "
                                        f"({deadline.hard_factor:g} x QA_RESEARCHER_SECONDS {run_seconds()} s); "
                                        f"kept {'the last answer' if out else 'no answer'}"})
    except Exception as exc:  # noqa: BLE001 - a model/API failure ends the run but keeps what was found
        out = best["out"]
        info["errors"].append({"error": f"researcher failed: {type(exc).__name__}: {str(exc)[:300]}"})
    info["kb_calls"] = log.calls
    info["repeat_reads_skipped"] = log.read_once.repeats if log.read_once else 0
    if log.final_forced:
        info["final_forced"] = log.final_forced
    info["time"] = deadline.summary()
    info["seconds"] = round(time.perf_counter() - t0, 1)
    return out, info


def _parse_or_none(reply: str, info: Dict[str, Any]) -> Optional[ResearcherOutput]:
    try:
        return parse_output(reply)
    except (ValueError, ValidationError, json.JSONDecodeError) as exc:
        info["errors"].append({"error": f"{type(exc).__name__}: {str(exc)[:300]}", "reply_chars": len(reply or ""),
                               "reply_head": (reply or "")[:400], "reply_tail": (reply or "")[-300:]})
        return None
