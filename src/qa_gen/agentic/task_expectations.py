"""Check user-specified results across cases, including results lost by the researcher."""
from __future__ import annotations

import re


def expected_text(task):
    from .pipeline import EXPECTED_HEADER

    return (task or "").partition("\n\n" + EXPECTED_HEADER + "\n")[2].strip()


def specified_by_user(task, requirement):
    """An exact quote from the user's expected behaviour is a test oracle even with no template."""
    expected = expected_text(task)
    if not expected or not re.search(r'["\u201c][^"\u201d\n]+["\u201d]|\b(?:enabled|disabled|HTTP 200)\b', expected, re.I):
        return False
    quote = (requirement.get("task_quote") if isinstance(requirement, dict) else requirement.task_quote) or ""
    quoted = quote.strip().casefold()
    if len(quoted) < 8:
        return False
    if quoted in expected.casefold():
        return True
    # Researchers frequently quote the entire action instead of the result.
    # Only pair it with a single, concrete user scenario, never a partial paraphrase.
    action = task.split("\n\n", 1)[0].strip().casefold()
    return (quoted == action and "\n" not in action and "\n" not in expected
            and bool(re.match(r"^(search for|open |verify |check )", action))
            and not re.search(r"\b(if|unless|or|maybe|might|unknown)\b", expected, re.I))


def expectation_gaps(cs):
    """A quoted outcome needs a check of its own. Titles, setup and assertion prose cannot prove it."""
    expected = expected_text(cs.task)
    if not expected:
        return []
    usable = [c for c in cs.cases if not c.needs_clarification and not c.review.get("gate_problems")
              and c.review.get("status") not in {"rejected_by_user", "rejected_by_checks"}]
    assertions = [a for c in usable for a in c.assertions if not a.negate]
    gaps = []

    def missing(message):
        if message not in gaps:
            gaps.append(message)

    for match in re.finditer(r'["\u201c]([^"\u201d\n]{1,200})["\u201d]', expected):
        value = match[1].strip()
        before = expected[:match.start()]
        context = re.split(r'[.;,\n"]|\band\b', before, flags=re.I)[-1].lower()
        if not value or re.search(r"<[^<>]+>|\{[^{}]+\}", value):  # a template ("You added <product name> ...") is not a literal to find
            continue
        if re.search(r"\b(?:not|without|unless|when|if|enter|type|click|select|never)\b", context):
            continue
        if re.search(r"\b(?:heading|title)\b", context):
            scope = "heading"
        elif re.search(r"\blink\b", context):
            scope = "link"
        elif re.search(r"\burl\b", context):
            scope = "URL"
        elif re.search(r"\b(?:show|shows|display|displays|contain|contains|message|sku|price|text|reads|include|includes)\b", context):
            scope = "text"
        elif re.search(r'\b(?:show|shows|displays?|contains?)\b', before, re.I) and re.search(r'"\s*,?\s*and\s*$', before):
            scope = "text"
        else:
            continue
        for a in assertions:
            target = f"{a.target or ''} {a.locator or ''}".lower()  # a target id (T7) says nothing: its locator names the element
            if scope == "URL":
                if a.kind == "url_contains" and a.expected == value:
                    break
                continue
            if scope == "heading" and not re.search(r"\b(?:heading|title|h1)\b", target):
                continue
            if scope == "link" and "link" not in target:
                continue
            if a.kind in {"text_equals", "text_contains", "accessible_name"} and value in str(a.expected or ""):
                break
            if a.kind == "visible" and value.casefold() in target:
                break
        else:
            missing(f"Check the requested {scope} {value!r} with an assertion on that element.")
    if re.search(r"\b(?:no|zero|0)\s+product links\b", expected, re.I):
        if not any(a.kind == "count" and str(a.expected) == "0" and (a.count_op or "eq") == "eq"
                   and "product" in (a.target or "").lower() for a in assertions):
            missing("Assert count equals 0 on the product links in the results.")
    for label, state in re.findall(r"(?:^|[.;]\s*)([\w -]+?) is (enabled|disabled)\b", expected, re.I):
        if not any(a.kind == state.lower() and label.strip().lower() in (a.target or "").lower() for a in assertions):
            missing(f"Assert that {label.strip()} is {state}.")
    action = cs.task.split("\n\n", 1)[0]
    search = re.search(r'^search for (.+?) from (?:the )?(?:home ?page|header)\b', action, re.I)
    if search and re.search(r"\bEnter\b", action, re.I):
        query = search[1].strip('" ')
        def submitted(case):
            filled = False
            for index, step in enumerate(case.steps, 1):
                if step.action == "goto":
                    filled = False
                if step.action == "fill":
                    filled = (step.data or "").strip() == query
                if filled and step.action == "press" and (step.data or "").lower() == "enter":
                    return any(a.after_step is None or a.after_step >= index for a in case.assertions)
            return False

        if not any(submitted(c) for c in usable):
            missing(f"Fill the search field with {query!r}, press Enter, then check the results in the same case.")
    if re.search(r"^open .+ from .+ listing", action, re.I):
        if not any(any(s.action == "click" for s in c.steps) for c in usable):
            missing("Open the item by clicking its link from the listing before checking the destination.")
    return gaps
