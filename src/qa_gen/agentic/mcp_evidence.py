from __future__ import annotations

"""Stage 5/6 (MCP executor): turn what an AI executor CLAIMED into a verdict that the saved evidence backs. Pure code, no model.

The executor drives a browser through Playwright MCP and reports through local tools (`record_step`, `record_check`,
`record_observation`). Every MCP call it made is saved by the harness as a call record, in order, with the page URL, the page
snapshot after the call and the tool output (`CallRecord`). A claim names the call that shows what it says (`call`). This module
re-checks each claim against that call and decides:

    verified     the evidence backs a held check (text checks are decided by code from the snapshot, never by the model)
    mismatch     the evidence backs a failed check (the expected text is absent, the URL lacks the part ...)
    unverified   the claim is not backed by its own evidence: no call cited, the quote is not in the snapshot, or the evidence
                 says the opposite. A person checks it; it is never counted as pass or as a bug
    not_observable / blocked   the executor says it could not see the thing, or could not get there

The model never decides "bug": `fail_app_bug` needs a mismatch that code confirmed from the page text, or a page that answered
4xx/5xx. Everything else that failed goes to `fail_needs_review`. Expected results come from the case (task or code), never from
what the executor saw.
"""

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import unquote

CHECK_STATUSES = ("verified", "mismatch", "not_observable", "blocked")
STEP_STATUSES = ("done", "not_found", "blocked", "failed")
OBSERVATION_KINDS = ("discrepancy", "console", "network", "content", "other")
# kinds the code decides from the page text alone; every other kind needs a verbatim quote of the page in the claim
TEXT_KINDS = ("text_contains", "text_equals", "url_contains")
# a quote shorter than this is too easy to find by chance
MIN_QUOTE = 3
_WS = re.compile(r"\s+")
_URL = re.compile(r"^- Page URL:\s*(?P<v>\S.*)$", re.M)
_TITLE = re.compile(r"^- Page Title:\s*(?P<v>.*)$", re.M)
_LINK = re.compile(r"\[Snapshot\]\((?P<p>[^)]+)\)")
_FENCE = re.compile(r"```yaml\n(?P<y>.*?)\n```", re.S)
_ERROR_BLOCK = re.compile(r"^### Error\s*\n(?P<e>.*?)(?:\n###|\Z)", re.S | re.M)
_STATUS = re.compile(r"\[(?P<m>[A-Z]+)\]\s+(?P<u>\S+)\s+=>\s+\[(?P<s>\d{3})\]")
_PLACEHOLDER_PCT = re.compile(r"%\d\b")
# a required-field marker around an accessible name: `Name*`, `* Name`, `Name (required)`. Forms add it to the label, so the
# accessibility tree reads "Name*" where the task / code says "Name" (seen live on a contact form: a false app bug).
_REQUIRED_MARK = re.compile(r"^\s*\*\s*|\s*(?:\*|\(\s*required\s*\)|\brequired\b)\s*$", re.I)
_QUOTED_NAME = re.compile(r'"((?:[^"\\]|\\.)*)"')
# requests a page sends on its own (CDN bot checks, analytics, error/RUM reporting): a blocked one is not a write of the case.
# Seen live: Cloudflare's challenge script POSTs to /cdn-cgi/challenge-platform/... on every page load, and a read-only case
# was reported "blocked: writes".
_INFRA_PATH = re.compile(r"/cdn-cgi/|/(?:[gjr]/)?collect(?:[/?]|$)|/beacon\b|/rum(?:[/?]|$)|/__rum|/api/\d+/(?:envelope|store)/|"
                         r"/v1/(?:traces|logs|metrics)\b", re.I)


def norm(text: Any) -> str:
    """Whitespace collapsed, snapshot escapes (`\\"`) undone: the form texts are compared in."""
    return _WS.sub(" ", str(text if text is not None else "").replace('\\"', '"')).strip()


def _same_url(a: Optional[str], b: Optional[str]) -> bool:
    """`a` and `b` are the same page, ignoring percent-encoding, case and a trailing slash."""
    if not a or not b:
        return False
    norm_u = lambda u: unquote(u).strip().lower().rstrip("/")
    return norm_u(a) == norm_u(b)


@dataclass
class CallRecord:
    n: int  # 1-based order of the call in the case
    tool: str
    args: Dict[str, Any] = field(default_factory=dict)
    ok: bool = True
    text: str = ""  # the tool's output text (redacted)
    url: Optional[str] = None  # the page URL the output reports
    title: Optional[str] = None
    snapshot: Optional[str] = None  # the page snapshot after the call (inline or from the linked file)
    error: Optional[str] = None
    elapsed_ms: int = 0
    file: Optional[str] = None  # relative path of the saved call record
    network: Optional[str] = None  # the page's requests right after an action (`browser_network_requests` output), taken by code
    states: Optional[Dict[str, Any]] = None  # `{assertion id: {shown, why}}` read by code right after an action (visible / hidden checks)
    layouts: Optional[Dict[str, Any]] = None  # `{assertion id: {total, shown, rows, width}}` measured by code right after an action (count / per_row)

    def to_json(self, snapshot_chars: int = 200_000) -> Dict[str, Any]:
        return {"n": self.n, "tool": self.tool, "args": self.args, "ok": self.ok, "url": self.url, "title": self.title,
                "error": self.error, "elapsed_ms": self.elapsed_ms, "text": self.text[:20_000],
                "snapshot": (self.snapshot or "")[:snapshot_chars] or None, "network": (self.network or "")[:20_000] or None,
                **({"states": self.states} if self.states else {}), **({"layouts": self.layouts} if self.layouts else {})}


# ----------------------------------------------------------------------------------------------------------------------
# reading a Playwright MCP result
# ----------------------------------------------------------------------------------------------------------------------
def result_text(result: Any) -> str:
    """The text parts of an MCP tool result (ADK gives a dict `{content: [{type, text}], isError}`)."""
    if isinstance(result, str):
        return result
    content = result.get("content") if isinstance(result, dict) else getattr(result, "content", None)
    parts: List[str] = []
    for c in content or []:
        t = c.get("text") if isinstance(c, dict) else getattr(c, "text", None)
        if t:
            parts.append(str(t))
    if not parts and isinstance(result, dict) and result.get("error"):
        parts.append(str(result["error"]))
    return "\n".join(parts)


def result_is_error(result: Any) -> bool:
    if isinstance(result, dict):
        return bool(result.get("isError") or result.get("is_error") or (result.get("error") and "content" not in result))
    return bool(getattr(result, "is_error", False) or getattr(result, "isError", False))


def parse_page(text: str) -> Dict[str, Optional[str]]:
    """`{url, title, error, inline, link}` from the text of a Playwright MCP result."""
    url = _URL.search(text or "")
    title = _TITLE.search(text or "")
    err = _ERROR_BLOCK.search(text or "")
    fence = _FENCE.search(text or "")
    link = _LINK.search(text or "")
    return {"url": url.group("v").strip() if url else None, "title": title.group("v").strip() if title else None,
            "error": err.group("e").strip() if err else None, "inline": fence.group("y") if fence else None,
            "link": link.group("p").strip() if link else None}


def snapshot_texts(snapshot: Optional[str]) -> List[str]:
    """Every text a page snapshot shows: names in quotes (`link "Brands"`) and text after a colon (`paragraph: Have no brands.`),
    plus attribute-like values (`/url:`) left out. Used for `text_equals` and for the quote check."""
    out: List[str] = []
    for line in (snapshot or "").splitlines():
        s = line.strip()
        if not s.startswith("- "):
            continue
        s = s[2:]
        m = re.match(r'^[\w-]+(?:\s+"((?:[^"\\]|\\.)*)")?(?:\s+\[[^\]]*\])*\s*(?::\s*(.*))?$', s)
        if not m:
            continue
        if m.group(1):
            out.append(norm(m.group(1)))
        if m.group(2) and not s.startswith("/"):
            out.append(norm(m.group(2).strip('"')))
    return [t for t in out if t]


def page_text(snapshot: Optional[str]) -> str:
    """The snapshot as one normalised string to search in."""
    return norm(snapshot or "")


# ----------------------------------------------------------------------------------------------------------------------
# checking one claim against its evidence call
# ----------------------------------------------------------------------------------------------------------------------
def resolve_call(calls: Sequence[CallRecord], n: Any, *, need_snapshot: bool = True) -> Optional[CallRecord]:
    """The call a claim cites. A call that left no snapshot (an error, a screenshot) borrows the last earlier one that did:
    the page state it would show is the one before it."""
    try:
        k = int(n)
    except (TypeError, ValueError):
        return None
    hit = next((c for c in calls if c.n == k), None)
    if hit is None:
        return None
    if not need_snapshot or hit.snapshot:
        return hit
    for c in reversed([c for c in calls if c.n < k]):
        if c.snapshot:
            return c
    return hit


def expected_text(a: Any) -> Optional[str]:
    """The literal an assertion expects as text, or None (a computed value, a kind without a text)."""
    v = a.get("expected") if isinstance(a, dict) else getattr(a, "expected", None)
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (list, dict)):
        return None
    return norm(v) or None


_LIST_DASH = re.compile(r"(?:^|(?<=\s))-\s+")


def flat(text: Any) -> str:
    """`norm` without the snapshot's list dashes: an agent that copies a nested snapshot excerpt onto one line leaves them out
    (`button [ref=e60]: img "Menu"` for the lines `- button [ref=e60]:` / `  - img "Menu"`). Same words, same order."""
    return _LIST_DASH.sub("", norm(text)).strip()


def quote_in(snapshot: Optional[str], quote: Any) -> bool:
    q = norm(quote)
    if len(q) < MIN_QUOTE:
        return False
    if q.lower() in page_text(snapshot).lower():
        return True
    return flat(q).lower() in flat(snapshot or "").lower()


_NAMED_NODE = re.compile(r'^[\w-]+ "[^"]+"')
_INLINE_TEXT = re.compile(r'\]:\s*\S|^[\w-]+:\s*\S')


def named_in_snapshot(snapshot: Optional[str], ref: Any) -> Optional[bool]:
    """Does the element `[ref=eNN]` have an accessible name in this snapshot? Its own line carries one (`button "Menu"`), or a part
    of it that is not hidden from assistive technology does (an `img "Menu"` or a text inside the button). None when the ref is not in
    the snapshot, so nothing is decided."""
    r = str(ref or "").strip()
    if not r or not snapshot:
        return None
    lines = str(snapshot).splitlines()
    tag = f"[ref={r}]"
    start = next((i for i, ln in enumerate(lines) if tag in ln), None)
    if start is None:
        return None

    def indent(ln: str) -> int:
        return len(ln) - len(ln.lstrip(" "))

    def body(ln: str) -> str:
        return re.sub(r"^\s*-\s*", "", ln).strip()

    if _NAMED_NODE.search(body(lines[start])):
        return True
    base = indent(lines[start])
    hidden_at: Optional[int] = None
    for ln in lines[start:]:
        if ln is not lines[start] and indent(ln) <= base:
            break
        ind = indent(ln)
        if hidden_at is not None and ind > hidden_at:
            continue
        hidden_at = None
        if "[aria-hidden" in ln:
            hidden_at = ind
            continue
        b = body(ln)
        if ln is lines[start]:
            if _INLINE_TEXT.search(ln.split(tag, 1)[1] if tag in ln else ""):
                return True
            continue
        if b.startswith("/url") or b.startswith("/"):
            continue
        if _NAMED_NODE.search(b) or b.startswith("text:") or _INLINE_TEXT.search(b):
            return True
    return False


def bare_name(name: Any) -> str:
    """An accessible name without a required-field marker, whitespace collapsed, lower case: the form names are compared in."""
    return _REQUIRED_MARK.sub("", norm(name)).strip().lower()


def quoted_name(quote: Any) -> Optional[str]:
    """The accessible name in a quoted snapshot line (`textbox "Name*" [ref=e12]` -> `Name*`), or None."""
    m = _QUOTED_NAME.search(str(quote or ""))
    return norm(m.group(1)) if m else None


def infra_request(url: Any) -> bool:
    """A request the page sends on its own (CDN bot check, analytics, error reporting), not one a test step makes."""
    return bool(_INFRA_PATH.search(str(url or "")))


def _g(o: Any, k: str, default: Any = None) -> Any:
    return o.get(k, default) if isinstance(o, dict) else getattr(o, k, default)


def evaluate_check(assertion: Any, claim: Dict[str, Any], calls: Sequence[CallRecord]) -> Dict[str, Any]:
    """One assertion + the executor's claim -> the row of `asserts.json`:
    `{id, kind, ok, status, basis, expected, actual, call, found, error, url}`.

    `status`: verified | mismatch | unverified | not_observable | blocked | missing (no claim at all).
    `basis`: code (decided from the page text) | quote (the claim's quote is in the page) | claim (nothing to check but the call) |
    none. `ok` is True / False / None (None: nothing is established)."""
    kind = str(_g(assertion, "kind") or "")
    negate = bool(_g(assertion, "negate"))
    aid = str(_g(assertion, "id") or claim.get("assertion") or "")
    expected = expected_text(assertion)
    row: Dict[str, Any] = {"id": aid, "kind": kind, "ok": None, "status": "missing", "basis": "none", "expected": expected,
                           "actual": (norm(claim.get("observed")) or None) if claim else None, "call": None, "found": None,
                           "error": None, "url": None, "says": _g(assertion, "says") or None}
    if not claim:
        row["error"] = "the executor recorded no result for this check"
        return row
    said = str(claim.get("status") or "").strip().lower()
    row["call"] = claim.get("call")
    if said in ("not_observable", "blocked"):
        row.update(status=said, error=norm(claim.get("observed")) or "the executor could not observe it")
        return row
    if said not in ("verified", "mismatch"):
        row.update(status="unverified", error=f"unknown status {said!r}")
        return row
    call = resolve_call(calls, claim.get("call"))
    if call is None:
        row.update(status="unverified", basis="none", error="no call is cited as the evidence, or the cited call does not exist")
        return row
    row["url"] = call.url
    snap = call.snapshot
    if kind in ("url_contains",) and expected is not None:
        held = expected.lower() in unquote((call.url or "")).lower() or expected.lower() in (call.url or "").lower()
        if negate:
            held = not held
        return _decide(row, said, held, "code", call, f"URL {call.url}")
    if kind in ("text_contains", "text_equals") and expected is not None and snap:
        text = page_text(snap)
        if kind == "text_contains":
            has = expected.lower() in text.lower() or expected in text
            held = (not has) if negate else has
        else:
            has = any(t.lower() == expected.lower() for t in snapshot_texts(snap))
            held = (not has) if negate else has
        row["found"] = 1 if has else 0
        return _decide(row, said, held, "code", call, "the page text")
    if kind == "response_status" and expected is not None:
        call = resolve_call(calls, claim.get("call"), need_snapshot=False) or call
        blob = "\n".join(x for x in (call.text if call.tool == "browser_network_requests" else "", call.network or "") if x)
        row["url"] = call.url
        quote = claim.get("quote")
        if quote and norm(quote) and norm(quote) in norm(blob):
            held = any(s == expected for s in re.findall(r"\b\d{3}\b", norm(quote)))
            if negate:
                held = not held
            return _decide(row, said, held, "quote", call, "the network output")
        matches = list(_STATUS.finditer(blob))
        # the page itself (the document call.url navigated to), not any of its assets: a 404 document that loads static
        # files fine (every one 200) must not read as "200 somewhere in the log, so held"
        doc = [m.group("s") for m in matches if _same_url(m.group("u"), call.url)]
        statuses = doc or [m.group("s") for m in matches]  # no entry names the document itself: fall back to every status
        if statuses:
            held = (expected in statuses) != negate
            return _decide(row, said, held, "code", call, "the network output")
        row.update(status="unverified", basis="none", error="the cited call shows no response status")
        return row
    state = claim.get("state")
    if kind in ("visible", "hidden") and isinstance(state, dict) and isinstance(state.get("shown"), bool):
        # code read the element on the live page (display, opacity, position in the window): the snapshot cannot show that
        want_shown = (kind == "visible") != negate
        held = state["shown"] == want_shown
        seen = ("shown" if state["shown"] else "not shown") + (f" ({state['why']})" if state.get("why") else "")
        row["actual"] = seen
        if (said == "verified") != held:
            row.update(status="unverified", ok=None, basis="none", code_says="verified" if held else "mismatch",
                       error=f"the executor said {said}, but code read the element on the page and it is {seen}")
            return row
        row.update(status=said, ok=held, basis="dom")
        if not held:
            row["error"] = f"the element is {seen}, the check expects it {'shown' if want_shown else 'not shown'}"
        return row
    layout = claim.get("layout")
    if kind in LAYOUT_KINDS and isinstance(layout, dict) and layout_value(kind, layout) is not None:
        # code measured the page itself (items shown, items standing side by side in a row): the snapshot has no positions at all
        got, op = layout_value(kind, layout), str(_g(assertion, "count_op") or "eq").lower()
        want = _int(expected)
        rows_ = [int(x) for x in layout.get("rows") or []]
        if kind == "per_row" and len(rows_) == 1 and got <= (want or 0) and op in ("eq", "gte", "gt"):
            # every item fits in one row: fewer items than the expected columns cannot show how many columns there are
            row.update(status="unverified", basis="none", actual=describe_layout(kind, layout),
                       error=f"only {got} item(s), all in one row: too few to tell how many fit side by side ({row['actual'] if row.get('actual') else describe_layout(kind, layout)})")
            return row
        if want is not None and op in _OPS:
            held = _OPS[op](got, want) != negate
            row["actual"] = describe_layout(kind, layout)
            if (said == "verified") != held:
                row.update(status="unverified", ok=None, basis="none", code_says="verified" if held else "mismatch",
                           error=f"the executor said {said}, but code measured the page: {row['actual']}")
                return row
            row.update(status=said, ok=held, basis="dom")
            if not held:
                row["error"] = f"measured {row['actual']}; the check expects {_OP_WORDS[op]} {want}" + (" (negated)" if negate else "")
            return row
    if kind == "per_row":
        # nothing in the snapshot says where items stand: only code's measurement can decide it
        row.update(status="unverified", basis="none",
                   error="code could not measure the items on the page (no plain CSS locator and no `ref` of one item), and a snapshot "
                         "has no positions to read a row count from")
        return row
    if kind == "accessible_name" and expected is None and snap:
        # "has a name" / "has none": code reads the element's block in the snapshot (the executor points at it with `ref`)
        named = named_in_snapshot(snap, claim.get("ref"))
        if named is not None:
            held = (not named) if negate else named
            row["actual"] = "has an accessible name" if named else "has no accessible name"
            return _decide(row, said, held, "code", call, "the page snapshot")
    # everything else: the claim must quote the page, verbatim, from the call it cites
    quote = claim.get("quote")
    if not snap:
        row.update(status="unverified", basis="none", error="the cited call has no page snapshot to check the claim against")
        return row
    if kind == "hidden" or (negate and kind in ("visible", "text_contains", "text_equals")):
        # an absence claim: nothing to quote. The page must have been read (a snapshot exists); a mismatch must quote what is there.
        if said == "mismatch" and not quote_in(snap, quote):
            row.update(status="unverified", basis="none", error="a mismatch for an absence check must quote what the page shows")
            return row
        row.update(status=said, ok=(said == "verified"), basis="claim" if said == "verified" else "quote")
        return row
    if not quote_in(snap, quote):
        row.update(status="unverified", basis="none",
                   error="the quote is not in the page snapshot of the cited call" if quote else "no quote of the page is given")
        return row
    name = quoted_name(quote) if kind == "accessible_name" and expected is not None and not negate else None
    if name is not None:
        # the quote is in the page and names the element: code compares the name, a required-field marker aside
        held = bare_name(name) == bare_name(expected)
        if held:
            row.update(status="verified", ok=True, basis="code", actual=name)
            if said == "mismatch":
                row["note"] = f"the name {name!r} is {expected!r} with a required-field marker"
            return row
        if said == "verified":
            row.update(status="unverified", ok=None, basis="none",
                       error=f"the executor said verified, but the element it quotes is named {name!r}, not {expected!r}")
            return row
    row.update(status=said, ok=(said == "verified"), basis="quote")
    return row


LAYOUT_KINDS = ("count", "per_row")
_OPS = {"eq": lambda a, b: a == b, "gte": lambda a, b: a >= b, "lte": lambda a, b: a <= b, "gt": lambda a, b: a > b,
        "lt": lambda a, b: a < b}
_OP_WORDS = {"eq": "exactly", "gte": "at least", "lte": "at most", "gt": "more than", "lt": "fewer than"}


def _int(v: Any) -> Optional[int]:
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def layout_value(kind: str, layout: Dict[str, Any]) -> Optional[int]:
    """The number a measured layout gives for a check kind: `count` = items a visitor sees; `per_row` = the most items in one
    row (a last, partly filled row is no sign of fewer columns). None when nothing was measured (no item shown for a per-row
    reading: a row count of an empty list says nothing)."""
    rows = [int(x) for x in layout.get("rows") or [] if isinstance(x, (int, float))]
    if kind == "count":
        n = layout.get("shown")
        return int(n) if isinstance(n, (int, float)) else None
    # one item is not a layout (the locator reached a wrapper, or a list with one entry): nothing to read a row from
    return max(rows) if rows and sum(rows) >= 2 else None


def describe_layout(kind: str, layout: Dict[str, Any]) -> str:
    rows = [int(x) for x in layout.get("rows") or []]
    shown, total, width = layout.get("shown"), layout.get("total"), layout.get("width")
    base = f"{shown} item(s) shown" + (f" of {total} in the page" if total not in (None, shown) else "")
    if kind == "per_row" or rows:
        shape = ", ".join(str(r) for r in rows[:12]) + (" ..." if len(rows) > 12 else "")
        base += f", in {len(rows)} row(s) of {shape}" if rows else ""
        if kind == "per_row" and rows:
            base = f"{max(rows)} per row ({base})"
    return base + (f" in a {width}px window" if width else "")


def _decide(row: Dict[str, Any], said: str, held: bool, basis: str, call: CallRecord, where: str) -> Dict[str, Any]:
    """The code knows whether the check held. The claim agrees (status as said) or contradicts it (unverified)."""
    if (said == "verified") == held:
        row.update(status=said, ok=held, basis=basis)
        if not held:
            row["error"] = f"expected {row.get('expected')!r} not found in {where}" if row["kind"] != "url_contains" else \
                f"{where} does not contain {row.get('expected')!r}"
        return row
    row.update(status="unverified", ok=None, basis="none",
               error=f"the executor said {said}, but {where} of call #{call.n} says the opposite")
    row["code_says"] = "verified" if held else "mismatch"
    return row


# ----------------------------------------------------------------------------------------------------------------------
# steps
# ----------------------------------------------------------------------------------------------------------------------
def evaluate_step(index: int, step: Any, claim: Optional[Dict[str, Any]], calls: Sequence[CallRecord]) -> Dict[str, Any]:
    """One case step + the executor's claim -> a row of `steps.json`: `{i, action, target, ok, status, call, error}`."""
    row: Dict[str, Any] = {"i": index, "action": _g(step, "action"), "target": _g(step, "locator") or _g(step, "target"),
                           "ok": None, "status": "missing", "call": None, "error": None}
    if not claim:
        row["error"] = "the executor recorded no result for this step"
        return row
    status = str(claim.get("status") or "").strip().lower()
    row["call"] = claim.get("call")
    row["error"] = norm(claim.get("note")) or None
    if status not in STEP_STATUSES:
        row.update(status="failed", ok=False, error=f"unknown status {status!r}")
        return row
    row["status"] = status
    if status == "done":
        call = next((c for c in calls if str(c.n) == str(claim.get("call"))), None)
        if call is not None and not call.ok:
            row.update(status="failed", ok=False, error=call.error or "the call the executor cites as done failed")
            return row
        row["ok"] = True
        return row
    row["ok"] = False
    return row


# ----------------------------------------------------------------------------------------------------------------------
# the verdict
# ----------------------------------------------------------------------------------------------------------------------
_ENV = re.compile(r"net::ERR_(NAME_NOT_RESOLVED|CONNECTION|INTERNET_DISCONNECTED|TIMED_OUT|ADDRESS_UNREACHABLE|SSL|CERT|PROXY|"
                  r"EMPTY_RESPONSE)|ECONNREFUSED|ENOTFOUND|ETIMEDOUT|getaddrinfo", re.I)
_BLOCKED_BY_GUARD = re.compile(r"ERR_BLOCKED_BY_CLIENT", re.I)


def _verdict(verdict: str, reason: str, confidence: str = "high", *, blocked_kind: Optional[str] = None,
             failed_step: Optional[Dict[str, Any]] = None, failed_asserts: Optional[List[Dict[str, Any]]] = None,
             hints: Optional[List[str]] = None) -> Dict[str, Any]:
    return {"verdict": verdict, "reason": reason, "confidence": confidence, "blocked_kind": blocked_kind, "flaky": False,
            "failed_step": failed_step, "failed_asserts": failed_asserts or [], "hints": hints or []}


def _same_page(a: Optional[str], b: Optional[str]) -> bool:
    return bool(a and b) and a.split("#", 1)[0].rstrip("/") == b.split("#", 1)[0].rstrip("/")


def answered_status(calls: Sequence[CallRecord]) -> Optional[Tuple[str, int]]:
    """(url, status) of the page itself when the site answered it with 4xx/5xx, from the request lists code took after the
    executor's actions (or the executor's own network reads). Static files and background requests are not the page."""
    for c in calls:
        for blob in (c.network, c.text if c.tool == "browser_network_requests" else None):
            for m in _STATUS.finditer(blob or ""):
                if m.group("m") == "GET" and m.group("s")[0] in "45" and _same_page(m.group("u"), c.url):
                    return m.group("u"), int(m.group("s"))
    return None


def classify(case: Any, steps: Sequence[Dict[str, Any]], checks: Sequence[Dict[str, Any]], calls: Sequence[CallRecord], *,
             finished: bool, guard_blocks: Sequence[Dict[str, Any]] = (), stop_reason: Optional[str] = None,
             case_steps: Optional[Sequence[Any]] = None) -> Dict[str, Any]:
    """The verdict of a case that was run (pure). The verdict names are the ones `execution.json` and the report use:

    pass | fail_app_bug | fail_test_defect | fail_needs_review | blocked."""
    case_steps = list(case_steps if case_steps is not None else _g(case, "steps") or [])
    bad_steps = [s for s in steps if s.get("ok") is False]
    missing_steps = [s for s in steps if s.get("status") == "missing"]
    env_calls = [c for c in calls if not c.ok and c.error and _ENV.search(c.error)]
    first_nav = next((c for c in calls if c.tool == "browser_navigate"), None)
    if first_nav is not None and not first_nav.ok and first_nav.error and _ENV.search(first_nav.error):
        return _verdict("blocked", f"the site was not reachable: {first_nav.error[:200]}", "high", blocked_kind="environment",
                        failed_step=bad_steps[0] if bad_steps else None)
    unclean = bool(bad_steps) or any(c.get("ok") is False or c.get("status") in ("unverified", "missing") for c in checks)
    host_blocks = [b for b in guard_blocks if b.get("reason") in ("host_not_allowed", "provider_blocked") and b.get("navigation")]
    if host_blocks and unclean:
        b = host_blocks[0]
        return _verdict("blocked", f"the case opens a page the run does not allow ({b.get('url')}: {b.get('reason')}); "
                                   "list the host with --allow-host if it is part of the site under test", "high",
                        blocked_kind="host", failed_step=bad_steps[0] if bad_steps else None)
    write_blocks = [b for b in guard_blocks if b.get("reason") == "write_blocked" and not infra_request(b.get("url"))]
    if write_blocks and unclean:
        b = write_blocks[0]
        return _verdict("blocked", f"the case sends a write request ({b.get('method')} {b.get('url')}) and the run does not allow "
                                   "writes: run with --allow-writes on a test environment", "high", blocked_kind="writes")
    if not calls:
        return _verdict("blocked", stop_reason or "the executor made no browser call", "high", blocked_kind="executor")
    if not finished and (missing_steps or any(c.get("status") == "missing" for c in checks)):
        return _verdict("blocked", f"the executor stopped before it finished ({stop_reason or 'no final report'}): "
                                   "some steps or checks have no result", "medium", blocked_kind="executor",
                        failed_step=(missing_steps[0] if missing_steps else None))
    # a `wait_for` only lets the page settle. It can time out for a reason that is not the site's (an off-screen panel counts as
    # visible text, an image alt is not text), while every check was read from the page and held: the checks decide
    soft = [s for s in steps if s.get("action") == "wait_for" and s.get("status") in ("failed", "not_found")]
    soft_note: List[str] = []
    if soft and checks and all(c.get("status") == "verified" and c.get("ok") is not False for c in checks):
        soft_note = [f"step {s['i']} (wait_for) timed out; it only waits, and every check held on the page"
                     for s in soft]
        steps = [s for s in steps if s not in soft]
    blocked_steps = [s for s in steps if s.get("status") == "blocked"]
    if blocked_steps:
        s = blocked_steps[0]
        return _verdict("blocked", f"step {s['i']} could not be done: {s.get('error') or 'blocked'}", "medium",
                        blocked_kind="step", failed_step=s)
    not_found = [s for s in steps if s.get("status") == "not_found"]
    if not_found:
        s = not_found[0]
        return _verdict("fail_needs_review",
                        f"step {s['i']} ({s.get('action')}) found no element on the live page: {s.get('error') or 'not found'}. "
                        "The KB and the site disagree, or the test is wrong: a person decides", "medium", failed_step=s,
                        hints=["the element the KB describes was not seen on the live page"])
    failed_steps = [s for s in steps if s.get("status") == "failed"]
    if failed_steps:
        s = failed_steps[0]
        return _verdict("fail_needs_review", f"step {s['i']} ({s.get('action')}) failed: {s.get('error') or 'the action failed'}",
                        "medium", failed_step=s)
    mismatches = [c for c in checks if c.get("status") == "mismatch"]
    unverified = [c for c in checks if c.get("status") in ("unverified", "missing")]
    unseen = [c for c in checks if c.get("status") == "not_observable"]
    blocked_checks = [c for c in checks if c.get("status") == "blocked"]
    answered = answered_status(calls)
    if mismatches:
        sure = [c for c in mismatches if c.get("basis") == "code"]
        read = [c for c in mismatches if c.get("basis") == "dom"]  # code read the element's real state: a bug, not yet "sure"
        rows = [_failed_row(c) for c in mismatches]
        first = mismatches[0]
        if sure or answered or read:
            what = (f"expected {first.get('expected')!r}" if first.get("expected") is not None
                    else f"the {first.get('kind') or 'check'} check did not hold")
            why = f"{first['id']}: {first.get('error') or what + ', the evidence shows something else'}"
            if not first.get("error") and first.get("actual"):
                why += f" (the executor saw: {first['actual'][:120]})"
            if answered and not sure:
                why += f" (the site answered {answered[1]} for {answered[0]})"
            return _verdict("fail_app_bug", why, "high" if sure else "medium", failed_asserts=rows)
        return _verdict("fail_needs_review", f"{first['id']} failed on a quote the executor gave; code could not decide it from the "
                                              "page text, so a person checks it", "medium", failed_asserts=rows)
    if unverified:
        c = unverified[0]
        return _verdict("fail_needs_review",
                        f"{c['id']}: the executor's claim is not backed by its evidence ({c.get('error') or 'no evidence'})",
                        "medium", failed_asserts=[_failed_row(x) for x in unverified])
    if blocked_checks:
        c = blocked_checks[0]
        return _verdict("blocked", f"{c['id']} could not be checked: {c.get('error') or 'blocked'}", "medium", blocked_kind="check")
    if unseen:
        c = unseen[0]
        return _verdict("fail_needs_review", f"{c['id']} could not be observed on the live page: {c.get('error') or 'not observable'}",
                        "medium", failed_asserts=[_failed_row(x) for x in unseen])
    if not checks:
        return _verdict("fail_needs_review", "the case has no checks to decide on", "medium")
    notes = list(soft_note)
    if env_calls:
        notes.append(f"{len(env_calls)} call(s) hit a network error")
    return _verdict("pass", "every step was done and every check is backed by evidence", "high", hints=notes)


def _failed_row(c: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": c.get("id"), "kind": c.get("kind"), "expected": c.get("expected"), "actual": c.get("actual"), "found": c.get("found"),
            "says": c.get("says"), "target": None, "error": c.get("error"), "url": c.get("url"), "elsewhere": None,
            "basis": c.get("basis"), "call": c.get("call")}


def check_placeholders(text: str) -> List[str]:
    """`%1` style placeholders in an expected text: such a check can never hold on a rendered page."""
    return _PLACEHOLDER_PCT.findall(text or "")
