from __future__ import annotations

"""Who is at fault when a case that ran did not pass: the site (`app`), the test itself (`test`), or nothing the evidence
can decide (`unknown`). Pure functions, no model and no browser.

A failed check is only evidence of an app bug when the test looked at the right element, on the right page, at the right
time, and compared it with an expected value taken from the task or the code. Each rule below names one way a check can fail
for a reason that has nothing to do with the site, from evidence the run already holds:

    unfilled_placeholder         the expected text still holds a `%1` / `{0}` / `{{x}}` the site fills in at run time
    reads_typed_input            a `value` check read back what the test typed into the field, not a reply of the site
    checked_after_leaving_page   the element belongs to a page the test had already left (it navigated away)
    text_elsewhere               the expected text is shown on the page, but not in the element the locator points at
    expected_missing_name_exists the case expected an element to have no accessible name, and it has one
    and for the site (`message_not_shown` stays medium: the steps may not have triggered the message):
    message_not_shown            after the steps no element of the page shows the expected message
    element_gone                 the live probe saw the element when the page loads, after the steps it is gone
    differs_from_source          the element was read and differs from the value of the task / the cited code
    navigation_not_reached       the action that should navigate was done on an element the probe saw, the URL never came
    value_truncated (test)       the URL came with a shorter copy of a typed value: the field's maxlength cut it
    acted_on_shared_locator (test) the navigating click used a locator several UI targets share (maybe the wrong element)
    and undecidable:
    locator_never_seen           the element matched nothing, and nobody ever saw its locator match on the live site
    runtime_element_absent       a message that only appears after an action matched nothing; it is not known whether the
                                 site did not show it or the locator is wrong
    shared_message_elsewhere     a field's message matched nothing while the same (shared validator) text is shown for
                                 other fields

The case verdict follows its checks: an app bug when one check is the site's fault, a test defect when every failed check is
the test's, otherwise `fail_needs_review`.
"""

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import unquote, urlsplit

APP, TEST, UNKNOWN = "app", "test", "unknown"
_RANK = {"high": 3, "medium": 2, "low": 1}
_PLACEHOLDER = re.compile(r"%\d|%s\b|\{\d+\}|\{\{|\$\{")
TEXT_KINDS = ("text_contains", "text_equals")
GROUNDED_SOURCES = ("kb", "task")


def norm(v: Any) -> str:
    return " ".join(str(v if v is not None else "").split()).strip()


def locator_key(code: Any) -> str:
    """`page.locator('#x').first()` and the evidence label `locator('#x')` are the same element."""
    s = re.sub(r"\s+", "", str(code or ""))
    s = s[5:] if s.startswith("page.") else s
    return re.sub(r"\.first\(\)$", "", s)


def url_path(url: Any) -> str:
    """The path of a URL or a path pattern, without query, fragment and trailing slash: `/customer/account/create`."""
    s = str(url or "").strip()
    if not s:
        return ""
    try:
        p = urlsplit(s).path if "://" in s else s.split("?", 1)[0].split("#", 1)[0]
    except ValueError:
        return ""
    p = unquote(p).rstrip("/") or "/"
    return p.lower()


def page_matches(pattern: str, path: str) -> bool:
    """Does `path` lie on the page of a UI target (`page` may hold `{term}` placeholders)?"""
    pat = url_path(pattern)
    if not pat or not path:
        return True  # unknown: never used as evidence
    rx = "^" + re.sub(r"\\\{[^}]*\\\}", "[^/]+", re.escape(pat)) + "$"
    return re.match(rx, path) is not None


@dataclass
class RunContext:
    """What the executor knows besides the case: the UI map targets with what the live probe saw."""

    targets: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    by_locator: Dict[str, str] = field(default_factory=dict)
    shared: Dict[str, List[str]] = field(default_factory=dict)  # locator key -> ids of targets that share it (> 1)

    @classmethod
    def from_ui_map(cls, ui_map: Any) -> "RunContext":
        raw = ui_map.get("targets") if isinstance(ui_map, dict) else getattr(ui_map, "targets", None)
        out = cls()
        for t in raw or []:
            d = t if isinstance(t, dict) else t.model_dump()
            if not d.get("id"):
                continue
            out.targets[d["id"]] = d
            if d.get("locator"):
                k = locator_key(d["locator"])
                out.by_locator.setdefault(k, d["id"])
                out.shared.setdefault(k, []).append(d["id"])
        out.shared = {k: v for k, v in out.shared.items() if len(v) > 1}
        return out

    def target_of(self, ref: Any, locator: Any = None) -> Optional[Dict[str, Any]]:
        """The UI target a case step / assertion acts on. Target ids are renumbered on every explore, so an id only counts
        when that target still has the locator the case was designed with; the locator decides otherwise."""
        if locator:
            tid = self.by_locator.get(locator_key(locator))
            if tid:
                return self.targets[tid]
            t = self.targets.get(str(ref)) if ref else None
            if t is not None and locator_key(locator) in {locator_key(x) for x in [t.get("locator"), *(t.get("alternatives") or [])] if x}:
                return t
            return None  # the map changed since the case was designed: no evidence from it
        if ref and str(ref) in self.targets:
            return self.targets[str(ref)]
        tid = self.by_locator.get(locator_key(ref)) if ref else None
        return self.targets[tid] if tid else None


def seen_live(t: Optional[Dict[str, Any]]) -> bool:
    live = (t or {}).get("live") or {}
    try:
        return int(live.get("count") or 0) >= 1
    except (TypeError, ValueError):
        return False


def appears_on_action(t: Optional[Dict[str, Any]]) -> bool:
    """A message or other element that a script creates after a user action: absent on page load by design."""
    return bool(t and (t.get("runtime") or t.get("kind") == "message" or t.get("for_target")))


def grounded(a: Any) -> bool:
    """The expected value was taken from the task or a cited line of code (or a harvested fact)."""
    return bool(getattr(a, "fact", None)) or (getattr(a, "source", "") in GROUNDED_SOURCES and bool(getattr(a, "ref", "")))


def _g(o: Any, k: str) -> Any:
    return o.get(k) if isinstance(o, dict) else getattr(o, k, None)


def typed_into(case: Any) -> Dict[str, str]:
    """locator key / target id -> the literal the steps typed or selected there (placeholders are not literals)."""
    out: Dict[str, str] = {}
    for s in _g(case, "steps") or []:
        if (_g(s, "action") or "").lower() in ("fill", "type", "select") and _g(s, "data") not in (None, ""):
            data = str(_g(s, "data"))
            if "{{" in data:
                continue
            for k in (_g(s, "target"), _g(s, "locator")):
                if k:
                    out[locator_key(k)] = data
                    out[str(k)] = data
    return out


def first_goto_path(steps_ev: Sequence[Any]) -> str:
    for s in steps_ev or []:
        if isinstance(s, dict) and s.get("action") == "goto":
            return url_path(s.get("target"))
    return ""


def last_trigger(steps: Sequence[Any], before: Optional[int] = None) -> Any:
    """The last step before index `before` (0-based; all steps when None) that can make the page navigate."""
    seq = list(steps)[: before if before is not None else None]
    return next((s for s in reversed(seq) if (_g(s, "action") or "").lower() in ("click", "press", "check", "select")), None)


def truncated_value(want: Any, at: Any) -> bool:
    """The page reached the expected URL, but with a shorter copy of a value the test typed: the field cut it (maxlength)
    before it was sent. `want` is the expected URL part, `at` the URL the page is on."""
    w, a = norm(want), unquote(str(at or "")).replace("+", " ")
    if not w or w in a:
        return False
    n = len(w)
    while n > 0 and w[:n] not in a:
        n -= 1
    if n < max(8, len(w) // 3):
        return False
    rest = a[a.find(w[:n]) + n:]
    return rest == "" or rest[:1] in "&#/"


def _trigger_cause(case: Any, ctx: "RunContext", before: Optional[int], base: str) -> Optional[Dict[str, str]]:
    """A navigation that never came, judged by the element that should have made it."""
    trig = last_trigger(_g(case, "steps") or [], before)
    if trig is None:
        return None
    loc = _g(trig, "locator") or _g(trig, "target")
    if loc and locator_key(loc) in ctx.shared:
        ids = ", ".join(ctx.shared[locator_key(loc)])
        return _cause(TEST, "acted_on_shared_locator", f"{base}; the {_g(trig, 'action')} was done on a locator that several UI "
                      f"targets share ({ids}), so the test may have used the wrong element", "medium")
    t = ctx.target_of(_g(trig, "target"), _g(trig, "locator"))
    if t is not None and seen_live(t) and (t.get("kind") in ("link", "button") or (_g(trig, "action") or "") == "press"):
        return _cause(APP, "navigation_not_reached", f"{base} after the {_g(trig, 'action')} on {t.get('name') or t['id']}, "
                      "which the live probe found", "medium")
    return None


def _cause(by: str, code: str, why: str, confidence: str) -> Dict[str, str]:
    return {"by": by, "code": code, "why": why, "confidence": confidence}


def assert_cause(row: Dict[str, Any], a: Any, case: Any, ctx: Optional[RunContext], *, steps_ev: Sequence[Any] = (),
                 page: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """The cause of one failed assertion. `row` is the failed-assertion row (`expected` literal, `actual`, `found`, `url`,
    `elsewhere`), `a` the case's Assertion (None when unknown), `steps_ev` / `page` the run evidence."""
    ctx = ctx or RunContext()
    kind = row.get("kind") or _g(a, "kind") or ""
    found = row.get("found")
    expected = _g(a, "expected") if a is not None else row.get("expected")
    actual = row.get("actual")
    elsewhere = row.get("elsewhere")
    neg = bool(_g(a, "negate"))
    t = ctx.target_of(_g(a, "target"), _g(a, "locator") or row.get("target"))
    tname = (t or {}).get("name") or (t or {}).get("id") or row.get("target") or "the element"
    ground = grounded(a) if a is not None else False

    # 1. the expectation itself cannot hold: it still holds a placeholder the site fills in
    if isinstance(expected, str) and _PLACEHOLDER.search(expected):
        return _cause(TEST, "unfilled_placeholder", f"the expected text {expected!r} still holds a placeholder the site "
                      "replaces at run time, so no page can show it literally", "high")

    # 2. the check read back what the test itself typed
    if kind == "value" or (kind == "attribute" and (_g(a, "attribute") or "").lower() == "value"):
        typed = typed_into(case)
        mine = typed.get(str(_g(a, "target") or "")) or typed.get(locator_key(_g(a, "locator") or row.get("target")))
        if mine is not None and actual is not None and norm(actual) == norm(mine) and norm(expected) != norm(mine):
            return _cause(TEST, "reads_typed_input", f"the check reads the value of {tname}, which is what the test typed "
                          f"({mine!r}); a reply of the site (a message) is never in the field's value", "high")

    at = url_path(row.get("url") or (page or {}).get("final_url"))
    start = first_goto_path(steps_ev)
    moved = bool(at and start and at != start)

    if found == 0:
        # 3. the element belongs to a page the test had left
        tpage = (t or {}).get("page")
        acted = any(isinstance(s, dict) and s.get("ok") and locator_key(s.get("target")) == locator_key(row.get("target"))
                    for s in steps_ev or []) if row.get("target") else False
        if moved and ((tpage and not page_matches(tpage, at)) or (not tpage and acted)):
            return _cause(TEST, "checked_after_leaving_page", f"{tname} is on {url_path(tpage) if tpage else start}, but the "
                          f"test had navigated to {at} when it checked it; the check belongs before the navigation", "high")
        # 4. the expected text is on the page, the locator points elsewhere. Not for a message of one field: validators
        # write the same text next to every field that fails them, so the text elsewhere may be another field's message
        if elsewhere and not appears_on_action(t):
            return _cause(TEST, "text_elsewhere", f"the expected text is shown on the page ({elsewhere} visible element(s)), "
                          f"but the locator of {tname} matched nothing: the locator is wrong", "high")
        if appears_on_action(t):
            if elsewhere:
                return _cause(UNKNOWN, "shared_message_elsewhere", f"{tname} matched nothing, while {elsewhere} other visible "
                              "element(s) show the same text; the message is shared by several fields, so it is not known "
                              "whether the site skipped this field or the locator is wrong", "low")
            if elsewhere == 0:
                return _cause(APP, "message_not_shown", f"after the steps no element of the page shows the expected text "
                              f"{_clip(expected)}", "medium")
            return _cause(UNKNOWN, "runtime_element_absent", f"{tname} only appears after an action and matched nothing: "
                          "either the site did not show it or its locator is wrong (it was never seen on the live page)",
                          "low")
        if seen_live(t) and not moved:
            return _cause(APP, "element_gone", f"the live probe found {tname} when the page loads; after the steps it is gone",
                          "medium")
        return _cause(UNKNOWN, "locator_never_seen", f"{tname} matched no element and its locator was never seen on the live "
                      "page (run testgen-probe): a wrong locator and a missing element look the same here", "low")

    # the element was there and was read
    if kind == "accessible_name" and neg and not norm(expected):
        # "has no accessible name" can only fail when the element has one: an accessibility defect that is not there
        return _cause(TEST, "expected_missing_name_exists", f"the case expected {tname} to have no accessible name (the code "
                      "shows none), but the browser computes one" + (f" ({_clip(actual)})" if actual else "") + ": the name "
                      "is set at run time, so the expectation is wrong, not the site", "high")
    if kind in TEXT_KINDS and elsewhere and not neg and not appears_on_action(t) and not (
            actual and norm(expected) and norm(expected) in norm(actual)):
        return _cause(TEST, "text_elsewhere", f"{tname} does not hold the expected text, but {elsewhere} other visible "
                      "element(s) of the page do: the locator points at the wrong element", "medium")
    if kind == "url_contains":
        if not neg and truncated_value(expected, actual or row.get("url")):
            return _cause(TEST, "value_truncated", f"the page reached the URL, but with a shorter copy of {_clip(expected)}: the "
                          "field cut the typed value (maxlength) before it was sent; the expected URL must use the value the "
                          "field keeps", "medium")
        if not neg:
            c = _trigger_cause(case, ctx, None, f"the page is {actual or at or '(unknown)'}, not a URL with {_clip(expected)}")
            if c is not None:
                return c
        return _cause(APP, "differs_from_source", f"the page is {actual or at or '(unknown)'}, the case expected a URL with "
                      f"{_clip(expected)}" + (" (the page never changed)" if not moved else ""),
                      "medium")
    return _cause(APP, "differs_from_source", f"{tname} was read and differs from the expected value"
                  + ("" if ground else " (the expected value has no task quote or code citation)"),
                  "high" if ground else "medium")


def url_step_cause(case: Any, i: Optional[int], ctx: Optional[RunContext], *, steps_ev: Sequence[Any] = (),
                   page: Optional[Dict[str, Any]] = None, step_base: int = 1) -> Dict[str, str]:
    """A `wait_for` URL step that never saw its URL: it is an outcome check, not a locator problem. The test is at fault when
    the URL came with a truncated copy of the typed value or the navigating click used a locator several targets share; the
    site when the navigating element was seen by the live probe; otherwise it is not decidable."""
    ctx = ctx or RunContext()
    steps = list(_g(case, "steps") or [])
    k = (i or 0) - step_base
    want = _g(steps[k], "url") if 0 <= k < len(steps) else None
    at = (page or {}).get("final_url") or ""
    base = f"the page never reached a URL with {_clip(want)}; it stayed on {at or '(unknown)'}"
    if truncated_value(want, at):
        return _cause(TEST, "value_truncated", f"{base}: the URL holds a shorter copy of the value, so the field cut the typed "
                      "value (maxlength) before it was sent; the expected URL must use the value the field keeps", "medium")
    c = _trigger_cause(case, ctx, max(k, 0), base)
    if c is not None:
        return c
    return _cause(UNKNOWN, "navigation_not_reached", base + "; the element that should navigate was never verified on the live "
                  "page, so a wrong element and a broken navigation look the same", "low")


def case_cause(causes: Sequence[Dict[str, str]]) -> Dict[str, str]:
    """The verdict of a case from the causes of its failed checks: the site's fault wins, then all-test, else review."""
    if not causes:
        return {"verdict": "fail_needs_review", "confidence": "low", "code": "no_evidence"}
    app = [c for c in causes if c["by"] == APP]
    test = [c for c in causes if c["by"] == TEST]
    if app:
        best = max(app, key=lambda c: _RANK.get(c["confidence"], 0))
        return {"verdict": "fail_app_bug", "confidence": best["confidence"], "code": best["code"]}
    if len(test) == len(causes):
        best = max(test, key=lambda c: _RANK.get(c["confidence"], 0))
        return {"verdict": "fail_test_defect", "confidence": best["confidence"], "code": best["code"]}
    return {"verdict": "fail_needs_review", "confidence": "low", "code": next(c["code"] for c in causes if c["by"] == UNKNOWN)}


def _clip(v: Any, n: int = 90) -> str:
    s = norm(v)
    return repr(s if len(s) <= n else s[: n - 1] + "…")
