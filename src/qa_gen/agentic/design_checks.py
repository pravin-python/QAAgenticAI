from __future__ import annotations

"""Stage 4a (Judge, deterministic gates): code checks of the designer's test cases. Nothing the designer wrote is trusted.

Per case:
1. requirement ids exist; case ids are unique; type and priority are known values;
2. every step is a known action; `goto` goes to a page of the UI map or the brief; an element step names a UI target
   (its locator is filled from the map) or a locator that is in the map or matches an element of a cited template;
   a target whose locator basis is `semantic` / `unknown` is allowed but marked "resolve live";
3. typed data: `{{data.x}}` must be a name of the user's test data, `{{secret.x}}` a secret NAME (values never reach the
   model); other literal values are marked "generated"; no fixed waits;
4. every assertion: a known kind with what that kind needs; `source` is `task` or `kb` (an observation is never a
   source); a task quote is in the task; a KB citation is real, at the KB commit and read in this run (run ledger); a
   LITERAL expected value appears in the quote or the cited code (a value found up to DESIGN_WIDEN_LINES lines away moves
   the citation); a value the case itself entered (typed or selected data, the name of a link or button it clicked, a
   query value of a URL it opened) needs no source, only the text around it does, and the judge is told to check that the
   cited code shows such a value back; a DERIVED value has a formula that parses, cited or test-data inputs and a cited rule;
5. a check on an element or page that an admin setting decides (stage 2 `config_dependent` / `pages_behind_a_setting`)
   needs a precondition that names the setting (seen live: a count shown only under an admin flag was off on the live
   store, and a module's result page was used only when its setting was on);
6. a case checks something (an assertion) or asks a question (`needs_clarification`); a case that writes data has a
   cleanup or unique per-run data; no duplicate cases;
7. a case that expects results (a count of at least one, a visible list, a list holding a text) after entering a value
   it made up must say what store data that needs (`data_dependency_unstated`): a made-up term is not known to match.
For the set: every cited requirement has a case or a `not_covered` reason; an unclear one a question or a reason; every
`must` test obligation (obligations.plan) is covered by a case (`covers`) or explained (`obligation_not_covered`).

Before the gates, `autofix_cases` (validate_cases(..., autofix=True)) repairs what code can repair without the model and
records each repair as a warning `auto_fixed:<code>`: aliases of type / action / assertion kind, requirement-id spellings,
the source of a citation-shaped ref, a goto without URL, fixed waits, text checks on input fields, assertions that name a
harvested fact (`fact`: literal and citation filled by code), admin-setting preconditions the map names, and `covers`.
With autofix on, a literal that is not on the cited lines also moves to the nearest line of the same already-read range,
or to the harvested fact that holds it. Why: in live runs one LLM revision round per off-by-a-few-lines citation cost
more than the run's time limit allowed.
"""

import ast
import html
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from src.qa_gen.agentic.context_checks import (_CITE_PARTS, RepoAtCommit, _cite, check_citation, quote_in_task,
                                               value_in)
from src.qa_gen.agentic.explore_checks import _off, config_defaults, is_template
from src.qa_gen.agentic.models import (ASSERTION_KINDS, EACH_MATCH_MODES, STEP_ACTIONS, Assertion, CaseSet, ContextBrief,
                                       DesignerOutput, Step, TestCase, UiMap, UiTarget)
from src.qa_gen.agentic.ui_scan import match_locator, scan_file
from src.retrieval.evidence import EvidenceLedger

CASE_TYPES = ("functional", "negative", "boundary", "regression", "ui")
PRIORITIES = ("high", "medium", "low")
_PRIORITY_ALIASES = {"p1": "high", "p2": "medium", "p3": "low", "critical": "high", "normal": "medium", "minor": "low"}
ELEMENT_ACTIONS = {"click", "fill", "select", "check", "uncheck", "hover", "drag"}
DATA_ACTIONS = {"fill", "select", "press"}
NO_TARGET_KINDS = {"url_contains", "response_status"}
# kinds whose `expected` is a literal checked against the source (accessible_name: only when an expected name is given)
VALUE_KINDS = {"text_contains", "text_equals", "url_contains", "attribute", "value", "response_status",
               "each_text_matches", "accessible_name"}
EXPECTED_OPTIONAL = {"accessible_name"}  # without `expected`: "has a non-empty accessible name"
TEXT_ON_ELEMENT_KINDS = {"text_contains", "text_equals"}
# names the model uses for the vocabulary (seen in live runs and in other test tools); normalised by autofix_cases
TYPE_ALIASES = {"positive": "functional", "happy_path": "functional", "happy": "functional", "smoke": "functional",
                "validation": "negative", "error": "negative", "invalid": "negative", "edge": "boundary",
                "edge_case": "boundary", "limit": "boundary", "limits": "boundary", "accessibility": "ui",
                "visual": "ui", "layout": "ui", "display": "ui", "change": "regression"}
ACTION_ALIASES = {"navigate": "goto", "open": "goto", "visit": "goto", "go": "goto", "go_to": "goto", "load": "goto",
                  "open_url": "goto", "type": "fill", "enter": "fill", "input": "fill", "enter_text": "fill",
                  "type_text": "fill", "tap": "click", "click_on": "click", "choose": "select", "select_option": "select",
                  "press_key": "press", "keypress": "press", "key": "press", "mouse_over": "hover", "mouseover": "hover",
                  "wait_for_selector": "wait_for", "wait_for_element": "wait_for", "wait_for_url": "wait_for",
                  "waitfor": "wait_for", "back": "go_back", "refresh": "reload", "check_box": "check",
                  "drag_and_drop": "drag", "drag_to": "drag", "drag_drop": "drag", "swipe": "drag", "drag_and_release": "drag"}
DROPPED_ACTIONS = {"scroll", "scroll_to", "scroll_into_view"}  # Playwright scrolls to an element by itself
KIND_ALIASES = {"contains": "text_contains", "has_text": "text_contains", "contains_text": "text_contains",
                "text": "text_contains", "equals": "text_equals", "text_is": "text_equals", "url": "url_contains",
                "url_includes": "url_contains", "exists": "visible", "present": "visible", "displayed": "visible",
                "is_visible": "visible", "shown": "visible", "absent": "hidden", "not_visible": "hidden",
                "is_hidden": "hidden", "not_present": "hidden", "status": "response_status", "http_status": "response_status",
                "input_value": "value", "has_value": "value", "has_attribute": "attribute", "attr": "attribute",
                "has_count": "count", "count_of": "count", "items_per_row": "per_row", "per_line": "per_row",
                "items_per_line": "per_row", "columns": "per_row", "column_count": "per_row", "row_count": "per_row", "each_contains": "each_text_matches",
                "all_contain": "each_text_matches", "all_match": "each_text_matches", "every_item_matches": "each_text_matches",
                "focus": "focused", "is_focused": "focused", "has_focus": "focused", "name": "accessible_name",
                "has_accessible_name": "accessible_name", "aria_name": "accessible_name", "has_role": "role"}
# a condition of a target's `shown_when` that needs store data (a non-empty collection, a loop over items)
DATA_COND = re.compile(r"count\s*\(|->count\(\)|getSize\(|getResultCount\(|\bforeach\b|\bloop\b|getItems\(|getCollection\(",
                       re.I)
# ... unless the condition is negated (the element shows for an EMPTY collection: "not (...)", "!$c->count()", "== 0")
NEGATED_COND = re.compile(r"\bnot\b|!\s*[$\w(]|[=!]==?\s*0\b|<\s*1\b|<=\s*0\b|\belse\b|\bempty\s*\(|\bhas\s+no\b|"
                          r"\bno\s+(?:\w+\s+){0,2}(?:items?|results?|matches|products?|entries|records?)\b|\bwithout\b", re.I)
# What a precondition must say to count as a statement about the STORE'S DATA: a named record (product, item, entry,
# record, user, account, customer, order ...) that exists / is available / is held by the store, a count of results, a
# test-data or seed word. Words about the PAGE do not: "the results page exists", "the page with results is open",
# "the header has a box with a results dropdown" say nothing about matching data. So `results` / `matches`
# count only next to a number or a quantifier ("3 results", "matching results"), and a data noun followed by a UI noun
# ("product list", "item page") is not a record. A bare "exists" or "catalog" (also the first part of many admin setting
# paths) is not enough either.
_ENTITY = r"(?:products?|items?|entries|entry|records?|users?|accounts?|customers?|orders?|articles?|categories|category)"
_UI_AFTER = (r"(?!\s+(?:pages?|lists?|listings?|grids?|sections?|blocks?|templates?|forms?|views?|screens?|layouts?|links?|"
             r"buttons?|dropdowns?|menus?|widgets?|panels?|containers?|areas?|tabs?|popups?|modals?|details?|cards?|images?|"
             r"titles?|names?\s+(?:fields?|inputs?)|fields?|inputs?|boxe?s?)\b)")
_QUANT = r"(?:\d+|one|two|three|several|some|many|multiple|matching|enough|more\s+than\s+\w+)"
DATA_STATED = re.compile(
    r"\b(?:store\s+(?:has|holds|contains)|at\s+least\s+one|test\s+data|seed(?:ed|ing)?|fixture|data\s*set|"
    r"(?:has|have|with|contains?|holds?|includes?)\s+(?:\w+\s+){0,2}" + _ENTITY + r"\b" + _UI_AFTER + r"|"
    + _ENTITY + r"\b" + _UI_AFTER + r"[^.;\n]{0,80}?\b(?:exists?|(?:is|are)\s+(?:available|present|listed|in\s+stock)|in\s+stock)\b|"
    r"\b(?:exists?|available)\b[^.;\n]{0,40}?\b" + _ENTITY + r"\b" + _UI_AFTER + r"|"
    r"catalog(?:ue)?\s+(?:has|holds|contains|includes|with)\s+(?:\w+\s+){0,2}(?:" + _ENTITY + r"|results?|matches)\b|"
    + _QUANT + r"\s+(?:\w+\s+){0,2}(?:results?|matches|" + _ENTITY + r")\b" + _UI_AFTER + r")", re.I)
# the precondition code adds for data a case assumes (made-up values expected to match): an assumption, never data
# the user stated
ASSUMED_DATA_PREFIX = "Assumed store data (not verified):"
# the admin-setting preconditions code adds (_setting_text, note_target): they never state store data
_CODE_SETTING_PRECONDITION = re.compile(r"^Admin setting \S+ (?:= .*the live store may have changed it|is set so that .*"
                                        r"\(added by code\))$")
_SETTING_PATH = re.compile(r"\b[\w-]+(?:/[\w-]+){2,}\b")
# implicit ARIA roles of HTML elements (WAI-ARIA in HTML), for `role` assertions on a cited element line
IMPLICIT_ROLES = {"button": r"<button\b|type\s*=\s*[\"'](?:submit|button|reset|image)[\"']", "link": r"<a\b[^>]*href",
                  "textbox": r"<textarea\b|<input\b(?![^>]*type\s*=\s*[\"'](?:checkbox|radio|submit|button|hidden|reset|image|search|range|number)[\"'])",
                  "searchbox": r"type\s*=\s*[\"']search[\"']", "checkbox": r"type\s*=\s*[\"']checkbox[\"']",
                  "radio": r"type\s*=\s*[\"']radio[\"']", "spinbutton": r"type\s*=\s*[\"']number[\"']",
                  "slider": r"type\s*=\s*[\"']range[\"']", "combobox": r"<select\b", "listbox": r"<select\b[^>]*multiple",
                  "heading": r"<h[1-6]\b", "list": r"<(?:ul|ol)\b", "listitem": r"<li\b", "img": r"<img\b",
                  "form": r"<form\b", "navigation": r"<nav\b", "table": r"<table\b", "dialog": r"<dialog\b",
                  "main": r"<main\b", "banner": r"<header\b", "contentinfo": r"<footer\b"}
MAX_MOVE_LINES = 400  # how far the read range around a citation is followed when a literal moves inside it
COUNT_OPS = ("eq", "gte", "lte", "gt", "lt")
PLACEHOLDER = re.compile(r"\{\{\s*(?:(data|secret)\.([\w-]+)|(unique|run_id|chars:\d{1,4}))\s*\}\}")
_WORDS = re.compile(r"[^\W_]+")
# how far a KB citation may move to the nearest line holding an expected value (stage 1 uses WIDEN_LINES): a test case
# often cites the start of an element whose attribute holds the value a few lines below (seen live: a `<form ...>` line
# cited for the `name="<param>"` attribute four lines below it)
DESIGN_WIDEN_LINES = 10
# the accessible name or text in Playwright locator code: getByRole('link', { name: 'A' }), getByText('Reset'), hasText
_LOC_NAME = re.compile(r"""\b(?:name|hasText)\s*:\s*(['"])(.+?)\1|\bgetBy(?:Text|Label|Placeholder|Title|AltText)\(\s*(['"])(.+?)\3""")
_QUERY_VALUE = re.compile(r"[?&][^=&#\s'\"{}]+=([^&#\s'\"{}]+)")
DURATION = re.compile(r"^\s*\d+(\.\d+)?\s*(ms|milliseconds?|s|secs?|seconds?|m|mins?|minutes?)?\s*$", re.I)
FIXED_WAIT = re.compile(r"\b(waitForTimeout|wait_for_timeout)\s*\(|\bsetTimeout\s*\(|\btime\.sleep\s*\(|"
                        r"\b(wait|sleep|pause)\s+(for\s+)?\d+(\.\d+)?\s*(ms|milliseconds?|s|secs?|seconds?)\b", re.I)
_FORMULA_FUNCS = {"min", "max", "round", "abs"}
_FORMULA_NODES = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Constant, ast.Name, ast.Load, ast.Add, ast.Sub, ast.Mult,
                  ast.Div, ast.FloorDiv, ast.Mod, ast.Pow, ast.USub, ast.UAdd, ast.Call)
BLOCKING = ("unknown_requirement_ids", "no_requirement", "bad_type", "bad_action", "goto_without_url", "page_not_in_map",
            "step_without_target", "target_not_found", "data_missing", "unknown_data_name", "unknown_secret_name",
            "fixed_wait", "bad_assertion_kind", "assertion_incomplete", "source_not_task_or_kb", "task_quote_not_in_task",
            "citation_invalid", "literal_not_in_source", "derived_invalid", "setting_precondition_missing",
            "nothing_checked", "writes_without_cleanup", "duplicate_case", "data_dependency_unstated", "fact_invalid",
            "obligation_not_covered", "no_entry_page", "ui_state_not_set_up", "tautological_assertion",
            "contradictory_assertions", "after_step_out_of_range", "expects_defect", "url_already_matches")


# ----------------------------------------------------------------------------------------------------------------------
# test data (only names and non-secret values reach the model)
# ----------------------------------------------------------------------------------------------------------------------
def load_test_data(path: Optional[Path]) -> Dict[str, Any]:
    """`{data: {name: value}, secrets: [names], source}` from a YAML file with `data:` and `secrets:` maps. Secret VALUES
    are dropped here and never stored or shown: the executor resolves them later."""
    if not path:
        return {"data": {}, "secrets": [], "source": None}
    import yaml

    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    data = raw.get("data") or {}
    return {"data": {str(k): v for k, v in data.items()} if isinstance(data, dict) else {},
            "secrets": secret_names(raw.get("secrets")), "source": str(path)}


def secret_names(secrets: Any) -> List[str]:
    """Only the NAMES of `secrets:`: a map (`name: value`), a list of names, a list of one-key maps, or a list of
    `{name: x, value: v}` maps. Anything else is refused rather than guessed, so a value is never taken for a name."""
    if not secrets:
        return []
    if isinstance(secrets, dict):
        return sorted(str(k) for k in secrets)
    if isinstance(secrets, list):
        names = []
        for item in secrets:
            if isinstance(item, str):
                names.append(item)
            elif isinstance(item, dict) and isinstance(item.get("name"), str):  # {name: x, value: ...}
                names.append(item["name"])
            elif isinstance(item, dict):  # {x: value}
                names.extend(str(k) for k in item)
            else:
                raise ValueError("test data: each entry of `secrets:` must be a name or a `name: value` map")
        return sorted(set(names))
    raise ValueError("test data: `secrets:` must be a map of name: value (or a list of names)")


# ----------------------------------------------------------------------------------------------------------------------
# the UI map, indexed
# ----------------------------------------------------------------------------------------------------------------------
def _path_of(url: str) -> str:
    u = re.sub(r"^https?://[^/]+", "", (url or "").strip())
    path = (u.split("?")[0].split("#")[0] or "/").strip()
    return path.rstrip("/") or "/"


def _same_site(url: str, base: str) -> bool:
    """Same host and port (http and https count as the same site); a userinfo part (`host@other`) is never the site."""
    a, b = urlsplit(url), urlsplit(base)
    if "@" in a.netloc:
        return False
    return (a.hostname or "").lower() == (b.hostname or "").lower() and a.port == b.port


# stage 2 validation lists that cast doubt on a target, a page or a requirement's mapping (explore_checks), with what each
# means for a test built on it. Shown to the designer in its prompt (map_for_prompt), so it prefers a certain element over
# a doubtful one.
MAP_DOUBTS = {
    "pages_behind_a_setting": "the page is used only when an admin setting is on",
    "widget_templates_not_used": "the requirement's JS widget renders templates that no mapped target uses (the element "
                                 "tested may be the wrong one)",
    "templates_not_on_page": "the target's template is not rendered by the page's layout handle",
    "locators_ambiguous_in_file": "the locator matches several elements of its template",
    "locators_shared_with_other_templates": "the locator also matches elements of other templates on the site",
    "locators_not_in_code": "the locator was not found in the cited code",
    "no_template_cited": "no template is cited for the target",
    "not_in_live_theme": "the cited template is not the copy the live theme renders",
    "no_locator": "the target has no locator",
    "locators_unparsed": "the locator could not be parsed",
    "config_dependent": "the target is shown only under admin settings",
}
_DOUBT_SKIP_FIELDS = {"target", "page", "requirement", "requirement_id", "note"}


def map_warnings(m: UiMap) -> Dict[str, List[str]]:
    """The map's doubts keyed by `target:<id>`, `page:<path>` and `req:<id>` (from ui_map.validation and `unmapped`)."""
    out: Dict[str, List[str]] = {}
    v = m.validation or {}
    keys = [k for k in MAP_DOUBTS if isinstance(v.get(k), list)]
    keys += [k for k in ("problems", "warnings") if isinstance(v.get(k), list)]
    for key in keys:
        for x in v.get(key) or []:
            if not isinstance(x, dict) or x.get("default_takes_this_branch"):
                continue
            extra = {k: val for k, val in x.items() if k not in _DOUBT_SKIP_FIELDS and val not in (None, "", [], {})}
            text = f"{key}: {MAP_DOUBTS.get(key, x.get('code') or x.get('detail') or '')}"
            if extra:
                text += " " + json.dumps(extra, ensure_ascii=False, default=str)[:240]
            for slot, val in (("target", x.get("target")), ("page", _path_of(x["page"]) if x.get("page") else None),
                              ("req", x.get("requirement") or x.get("requirement_id"))):
                if val and text not in out.setdefault(f"{slot}:{val}", []):
                    out[f"{slot}:{val}"].append(text)
    for u in m.unmapped:
        out.setdefault(f"req:{u.requirement_id}", []).append(f"unmapped: {u.reason}"[:300])
    return out


class MapIndex:
    def __init__(self, m: UiMap, brief: ContextBrief, repo: Optional[RepoAtCommit] = None) -> None:
        self.targets: Dict[str, UiTarget] = {t.id: t for t in m.targets}
        self.by_locator: Dict[str, str] = {}
        for t in m.targets:
            for loc in [t.locator, *t.alternatives]:
                if loc:
                    self.by_locator.setdefault(_norm_loc(loc), t.id)
        pages = {p.path for p in m.pages} | {t.page for t in m.targets} | set(brief.candidate_urls)
        pages |= {p for r in brief.requirements for p in r.pages}
        pages |= {h for p in m.pages for h in re.findall(r"(?<![\w.])(/[\w./{}-]*)", " ".join(p.how_to_reach))}
        if brief.url:
            pages.add(_path_of(brief.url))
        pages.add("/")
        self.pages = {_path_of(p) for p in pages if p}
        v = m.validation or {}
        self.settings: Dict[str, List[Dict[str, Any]]] = {}
        for x in v.get("config_dependent") or []:  # maps checked before stage 2 stored the defaults: look them up
            defaults = x.get("defaults") or (config_defaults(x.get("conditions") or [], repo) if repo is not None else [])
            for d in defaults:
                if d not in self.settings.setdefault(x["target"], []):
                    self.settings[x["target"]].append(d)
        self.page_settings: Dict[str, List[Dict[str, Any]]] = {}
        for x in v.get("pages_behind_a_setting") or []:
            if not x.get("default_takes_this_branch"):
                self.page_settings.setdefault(_path_of(x["page"]), []).extend(x.get("defaults") or [])
        self.templates = sorted({c.split(":")[0] for t in m.targets for c in t.code if is_template(c.split(":")[0])})


def _norm_loc(loc: str) -> str:
    return re.sub(r"\s+", "", (loc or "").replace('"', "'")).removeprefix("await")


# ----------------------------------------------------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------------------------------------------------
def _expected_str(v: Any) -> str:
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def literal_fragments(expected: str, kind: str) -> List[str]:
    """The parts of an expected value that must be written in the source: placeholders ({{data.x}}) are cut out, quotes,
    spaces and URL punctuation around each part are dropped."""
    out = []
    for part in re.split(r"\{\{[^{}]*\}\}", expected):
        frag = part.strip().strip("'\"“”‘’").strip()
        if kind == "url_contains":
            frag = frag.strip("/?&=#")
        if re.sub(r"\W", "", frag):
            out.append(frag)
    return out


_HIDDEN_INPUT = re.compile(r'type\s*=\s*["\']hidden["\']|\bhidden\s+(?:field|input)\b', re.I)


def _is_native_hidden_input(t: Optional[UiTarget]) -> bool:
    """True for a `<input type="hidden">` target (a CSRF token, a product/form id, ...): invisible on every page
    load by design, on any site, not something a user action ever reveals."""
    if t is None or t.kind != "field":
        return False
    if (t.constraints or {}).get("type", "").lower() == "hidden":
        return True
    return bool(_HIDDEN_INPUT.search(" ".join([t.locator or "", t.name or "", *t.code])))


def _structural(a: Assertion) -> bool:
    """Values that need no source text: "at least one" / "more than zero" counts and a 200 page status."""
    v = _expected_str(a.expected) if a.expected is not None else ""
    if a.kind == "count":
        op = (a.count_op or "eq").lower()
        return (op in {"gte"} and v in {"0", "1"}) or (op == "gt" and v == "0") or (op == "eq" and v == "0" and a.negate)
    return a.kind == "response_status" and v == "200"


def _code_text(text: str) -> str:
    """Code text as the page shows it: `\\'` -> `'`, HTML entities decoded."""
    return html.unescape((text or "").replace("\\'", "'").replace('\\"', '"'))


def has_value(text: str, needle: str) -> bool:
    """`needle` is written in `text` (case ignored). A needle with digits must not be part of a longer number:
    `$5` is not in `$50`, `50` is not in `1500`, but `50` is in `over $50.` ."""
    hay, n = _code_text(text).lower(), _code_text(needle).lower().strip()
    if not n:
        return False
    if not re.search(r"\d", n):
        return n in hay
    pat = re.escape(n)
    if n[0].isdigit():
        pat = r"(?<!\d)(?<!\d[.,])" + pat
    if n[-1].isdigit():
        pat += r"(?!\d)(?![.,]\d)"
    return re.search(pat, hay) is not None


def task_span(quote: Optional[str], task: Optional[str]) -> Optional[str]:
    """The part of the task text that the quote matches (by words), so values are checked against what the task really
    says, not against the model's copy of it."""
    words = list(_WORDS.finditer((task or "").lower()))
    q = _WORDS.findall((quote or "").lower())
    n = len(q)
    if not n:
        return None
    for i in range(len(words) - n + 1):
        if [w.group(0) for w in words[i:i + n]] == q:
            return (task or "")[words[i].start():_span_end(task or "", words[i + n - 1].end())]
    # the same words with an article dropped or added ("navigates to login page" for "navigates to the login page"):
    # articles never change what the task says, and a designer that kept failing this check lost a correct case. The
    # span returned is the task's own text, so values are still checked against it.
    content = [w for w in q if w not in _ARTICLES]
    k = len(content)
    if not k or k < 3:
        return None
    kept = [w for w in words if w.group(0) not in _ARTICLES]
    for i in range(len(kept) - k + 1):
        if [w.group(0) for w in kept[i:i + k]] == content:
            return (task or "")[kept[i].start():_span_end(task or "", kept[i + k - 1].end())]
    return None


def _span_end(task: str, end: int) -> int:
    """The span's end with the punctuation right after its last word: the quote's words end at "cart", but the task's
    text is "cart." and an expected value "... shopping cart." is written there, full stop included."""
    while end < len(task) and task[end] in ".,;:!?…)]\"'”’»":
        end += 1
    return end


_ARTICLES = {"the", "a", "an"}


def case_values(case: TestCase, data: Optional[Dict[str, Any]] = None) -> List[str]:
    """Values the case itself enters: data it types or selects ({{data.x}} resolved; secrets never), the accessible name
    or text of the element it acts on, and query values of the URLs it opens (steps and setup). An expected result may
    hold them without a source: the case put them there."""
    from urllib.parse import unquote_plus

    vals: List[str] = []

    def add(v: Any) -> None:
        v = _expected_str(v) if v is not None else ""
        if v and v not in vals:
            vals.append(v)

    def urls(text: str) -> None:
        for m in _QUERY_VALUE.finditer(text or ""):
            add(unquote_plus(m.group(1)))

    for st in case.steps:
        d = (st.data or "").strip()
        if d and st.data_source != "secret" and (st.action or "") not in {"wait_for"}:
            m = PLACEHOLDER.fullmatch(d)
            if m is None and "{{" not in d:
                add(d)
            elif m is not None and m.group(1) == "data" and data and m.group(2) in data:
                add(data[m.group(2)])
        for loc in (st.locator, st.target):
            for m in _LOC_NAME.finditer(loc or ""):
                add(m.group(2) or m.group(4))
        urls(st.url or "")
        if (st.action or "") == "goto":
            urls(st.data or "")
    for x in case.setup:
        urls(str(x))
    return vals


def _rest_after_own(fragment: str, own: List[str], kind: str) -> Optional[List[str]]:
    """The parts of `fragment` left when the case's own values are cut out (each as a whole token), as literal parts that
    must still be in the source; None when no own value is in it."""
    rest, hit = fragment, False
    for v in sorted(own, key=len, reverse=True):
        flags = 0 if len(v) == 1 else re.I  # a one-letter value (the letter link `A`) counts only in its own case
        pat = re.compile(r"(?<![^\W_])" + re.escape(v) + r"(?![^\W_])", flags)
        rest, n = pat.subn("\x00", rest)
        hit = hit or n > 0
    if not hit:
        return None
    return [f for piece in rest.split("\x00") for f in literal_fragments(piece, kind)]


def _formula_problem(formula: str, names: List[str]) -> Optional[str]:
    try:
        tree = ast.parse(formula or "", mode="eval")
    except SyntaxError as exc:
        return f"the formula does not parse ({exc.msg})"
    for node in ast.walk(tree):
        if not isinstance(node, _FORMULA_NODES):
            return f"the formula may use only numbers, names, + - * / % ** and {sorted(_FORMULA_FUNCS)}"
        if isinstance(node, ast.Call) and not (isinstance(node.func, ast.Name) and node.func.id in _FORMULA_FUNCS):
            return f"the formula may call only {sorted(_FORMULA_FUNCS)}"
        if isinstance(node, ast.Constant) and not isinstance(node.value, (int, float)):
            return "the formula may hold only numbers"
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id not in _FORMULA_FUNCS}
    missing = sorted(used - set(names))
    return f"the formula uses {missing}, which are not in inputs" if missing else None


def _mentions_setting(case: TestCase, setting: str) -> bool:
    text = " ".join([*case.preconditions, *case.state_requirements, *case.setup, case.needs_clarification or ""]).lower()
    s = setting.lower()
    parts = [x for x in s.split("/") if x]
    if s in text or (len(parts) >= 2 and "/".join(parts[-2:]) in text):
        return True
    last = parts[-1] if parts else ""
    return "_" in last and len(last) >= 8 and re.search(rf"(?<![\w/]){re.escape(last)}(?![\w/])", text) is not None


# ----------------------------------------------------------------------------------------------------------------------
# the gate
# ----------------------------------------------------------------------------------------------------------------------
class _Ctx:
    def __init__(self, brief: ContextBrief, m: UiMap, repo: RepoAtCommit, ledger: Optional[EvidenceLedger],
                 test_data: Dict[str, Any], facts: Optional[Sequence[Any]] = None,
                 obligations: Optional[Sequence[Any]] = None, autofix: bool = False) -> None:
        from src.qa_gen.agentic.expected_facts import Fact
        from src.qa_gen.agentic.obligations import Obligation

        self.brief, self.m, self.repo, self.ledger = brief, m, repo, ledger
        self.idx = MapIndex(m, brief, repo)
        self.data = (test_data or {}).get("data") or {}
        self.secrets = set((test_data or {}).get("secrets") or [])
        self.req = {r.id: r for r in brief.requirements}
        self._scans: Dict[str, Optional[List[Dict[str, Any]]]] = {}
        self.facts = [f if isinstance(f, Fact) else Fact.model_validate(f) for f in (facts or [])]
        self.obligations = [o if isinstance(o, Obligation) else Obligation.model_validate(o) for o in (obligations or [])]
        self.autofix = autofix

    def scan(self, path: str) -> List[Dict[str, Any]]:
        if path not in self._scans:
            self._scans[path] = scan_file(self.repo, path)
        return self._scans[path] or []


def _problem(case: TestCase, code: str, item: str, detail: str) -> Dict[str, Any]:
    return {"case": case.id, "code": code, "item": item, "detail": detail}


# a class name or an id in a target: `(nav-toggle)`, `.close-nav-button`, `#search_brand`, "class sidebar-menu"
_CLASS_NAME = re.compile(
    r"\(\s*[#.]?[a-z][a-z0-9]*(?:[-_][a-z0-9]+)+\s*\)|(?:^|\s)[#.][a-z][\w-]*[-_][\w-]+|\bclass(?:es)?\s*[=:]?\s*[`'\"]?[a-z][\w]*[-_]\w+")


def _is_code_name(found: str, cx: _Ctx) -> bool:
    """A hyphenated word in brackets is a class name only when the page's own code uses it as one: "(pre-order)" or "(e-mail)" is
    ordinary wording. A `.class`, `#id` or "class foo-bar" is code whatever the map says."""
    if re.match(r"\s*[#.]", found) or re.search(r"\bclass", found, re.I):
        return True
    word = re.sub(r"[()\s#.]", "", found).lower()
    blob = " ".join(str(getattr(t, "locator", "") or "") + " " + " ".join(getattr(t, "alternatives", None) or [])
                    for t in getattr(cx.m, "targets", []) or []).lower()
    return bool(word) and word in blob


def _resolve(ref: Optional[str], case: TestCase, cx: _Ctx) -> Tuple[Optional[UiTarget], Optional[str], Optional[str]]:
    """(UI target or None, locator, problem). The executor is an agent on Playwright MCP that finds elements itself, from
    the page's accessibility tree, so a target is **words**: "the account icon in the header", "the Register tab in the
    account drawer". A map target id is accepted too (it gives its name and, when known, a locator as a hint). Selector or
    locator code is not: it is brittle and the agent does not need it."""
    r = (ref or "").strip()
    if not r:
        return None, None, "no target"
    if r in cx.idx.targets:
        t = cx.idx.targets[r]
        return t, t.locator, None
    if re.match(r"^(?:page|frame)\.|^(?:locator|getBy\w+)\(|^[#.]\w[\w.#\s>\-\[\]=\"']*$|^//", r):
        return None, None, (f"{r!r} is selector code: name the element in words instead (its role, its visible name and "
                            "where it is, e.g. \"the Register tab in the account drawer\")")
    if re.search(r"[\w./-]+\.(?:phtml|html?|php|js|ts|xml|twig|vue|jsx|tsx|py)\b(?::\d+)?", r, re.I):
        return None, None, (f"{r!r} is a file in the code, not an element on the page: name the element in words "
                            "(role, visible name, where it is)")
    hit = _CLASS_NAME.search(r)
    if hit and _is_code_name(hit.group(0), cx):
        return None, None, (f"{r!r} contains a class name or id (code). The page the executor sees has roles, visible names and "
                            "text, not classes: name the element by what a user reads or sees on it and where it is "
                            "(e.g. \"the Menu button in the header\")")
    return None, None, None


def _check_source(a: Assertion, case: TestCase, cx: _Ctx, out: Dict[str, List[Any]], check_literal: bool = True) -> None:
    item = a.id
    src = (a.source or "").strip().lower()
    # Structural / behavioural assertions (visible, hidden, enabled, disabled, focused, attribute without
    # an expected text value) describe UI behaviour, not a literal from the KB or task quote.  When the
    # designer leaves source blank for one of these, treat it as "task": the task defines what the UI must
    # do, so no KB citation is required.  We emit a warning so the prompt can still be improved, but we
    # do NOT reject the case.
    _BEHAVIOUR_KINDS = {"visible", "hidden", "enabled", "disabled", "focused"}
    _NO_TEXT_ATTRIBUTE = a.kind == "attribute" and not (a.expected and re.search(r"[a-zA-Z]", str(a.expected or "")))
    # A behaviour/structural assertion has no literal to cite (the kind itself, not any text value, is what is
    # checked), so neither a KB citation nor a literal task quote is required for it. This holds whether the
    # designer left source blank (we fill it in) or wrote source:"task" itself with a ref that merely describes
    # the check instead of quoting the task - either way there is nothing to quote.
    _no_citation_needed = a.kind in _BEHAVIOUR_KINDS or _NO_TEXT_ATTRIBUTE or _structural(a)
    _auto_promoted = False
    if src == "" and _no_citation_needed:
        a.source = "task"
        # Use the task text itself as the ref so the quote check below passes
        a.ref = a.ref or cx.brief.task[:120]
        src = "task"
        _auto_promoted = True
        out["warnings"].append(_problem(case, "auto_fixed:behaviour_source_set_to_task", item,
                                        f"source was blank for a {a.kind!r} assertion; set to 'task' automatically "
                                        f"(UI behaviour assertions do not need a KB citation)"))
    if src not in {"task", "kb"}:
        out["problems"].append(_problem(case, "source_not_task_or_kb", item,
                                        f"source {a.source!r}: an expected result comes only from the task (source task + "
                                        "the task quote) or the code (source kb + a citation), never from the live site"))
        return
    a.source = src
    expected = _expected_str(a.expected) if a.expected is not None else ""
    if src == "task":
        quotes = [cx.req[r].task_quote for r in case.requirement_ids if r in cx.req and cx.req[r].task_quote]
        text = task_span(a.ref, cx.brief.task) or next((t for t in (task_span(a.ref, q) for q in quotes) if t), None)
        if text is None:
            # For a behaviour/structural assertion the ref need not be a literal quote of the task (there is no
            # text to quote); skip the check for those, whether we auto-promoted source or the designer wrote
            # source:"task" itself. An explicit source:"task" on a value-bearing assertion with a bad ref still fails.
            if not (_auto_promoted or _no_citation_needed):
                out["problems"].append(_problem(case, "task_quote_not_in_task", item,
                                                f"ref {a.ref!r} is not a quote of the task"))
                return
            text = cx.brief.task  # use the whole task as the matching text; no literal check below
    else:
        problem, text = check_citation(a.ref or "", cx.repo, cx.ledger)
        if problem:
            out["problems"].append(_problem(case, "citation_invalid", item, f"citation {a.ref!r}: {problem}"))
            return
    if not check_literal or not expected or _structural(a):
        return
    if a.kind == "role":  # a role is written (role="x") or implied by the element's tag (<button> is a button)
        if not role_in(text, expected):
            out["problems"].append(_problem(case, "literal_not_in_source", item,
                                            f"role {expected!r} is neither written (role=\"{expected}\") nor implied by an "
                                            f"element on {a.ref!r}; cite the element's line"))
        return
    if a.kind not in VALUE_KINDS and a.kind not in ("count", "per_row"):
        return
    present: List[str] = []
    missing: List[str] = []
    own: Optional[List[str]] = None
    for f in literal_fragments(expected, a.kind):
        if has_value(text, f) or (a.kind == "count" and f.isdigit() and _number_written(text, int(f))):
            present.append(f)
            continue
        own = case_values(case, cx.data) if own is None else own  # values the case entered itself need no source
        rest = _rest_after_own(f, own, a.kind)
        if rest is None:
            missing.append(f)
            continue
        out["warnings"].append(_problem(case, "value_from_case_data", item,
                                        f"{f!r} holds a value the case enters itself ({[v for v in own if v.lower() in f.lower()]}); "
                                        f"check that {a.ref} shows it back"))
        for r in rest:
            (present if has_value(text, r) else missing).append(r)
    if not missing:
        return
    if src == "kb" and _move_citation(a, case, cx, out, present + missing, missing):
        return
    out["problems"].append(_problem(case, "literal_not_in_source", item,
                                    f"expected value(s) {missing} are not written in {a.ref!r}; cite the code line that "
                                    "holds the text, or use a derived value"))


def role_in(text: str, role: str) -> bool:
    """`role` is on the lines: written as role="x", or the implicit role of an HTML element there."""
    r = (role or "").strip().lower()
    if not r:
        return False
    if re.search(r"""\brole\s*=\s*["']""" + re.escape(r) + r"""["']""", text or "", re.I):
        return True
    pat = IMPLICIT_ROLES.get(r)
    return bool(pat and re.search(pat, text or "", re.I))


def _read_region(cx: _Ctx, path: str, s: int, e: int, commit: str, n_lines: int) -> Tuple[int, int]:
    """The contiguous range of lines read in this run (run ledger) that holds the cited lines s-e."""
    if cx.ledger is None:
        return s, e
    a, b = s, e
    while a > 1 and s - a < MAX_MOVE_LINES and cx.ledger.covers_code(path, a - 1, a - 1, commit):
        a -= 1
    while b < n_lines and b - e < MAX_MOVE_LINES and cx.ledger.covers_code(path, b + 1, b + 1, commit):
        b += 1
    return a, b


# comments of PHP / JS / CSS / HTML / Twig on one line: a value written only there is not shown on the page
_LINE_COMMENT = re.compile(r"/\*.*?\*/|<!--.*?-->|\{#.*?#\}|(?<![:\w\\/\"'])//.*?(?=\?>|$)|^\s*(?:\*|#\s).*$")


def holds_as_written(text: str, needle: str) -> bool:
    """Stricter than has_value, for a citation code MOVES by itself: the value is outside comments and, for words, written
    with the same case as a whole word (`Go` is not in `// Go ?>`, `$doGo` or `'top.go'`)."""
    code = "\n".join(_LINE_COMMENT.sub(" ", ln) for ln in (text or "").split("\n"))
    n = _code_text(needle).strip()
    if not n:
        return False
    if re.search(r"\d", n):
        return has_value(code, n)
    return re.search(r"(?<!\w)" + re.escape(n) + r"(?!\w)", _code_text(code)) is not None


def _nearest_line(lines: List[str], lo: int, hi: int, s: int, e: int, needed: List[str]) -> Optional[int]:
    """The line in lo-hi nearest to s-e that holds every value of `needed` as written (holds_as_written; the lower one on
    a tie)."""
    best: Optional[Tuple[int, int]] = None
    for n in range(max(1, lo), min(len(lines), hi) + 1):
        if all(holds_as_written(lines[n - 1], f) for f in needed):
            d = 0 if s <= n <= e else (s - n if n < s else n - e)
            if best is None or d < best[0]:
                best = (d, n)
    return best[1] if best else None


def _move_citation(a: Assertion, case: TestCase, cx: _Ctx, out: Dict[str, List[Any]], needed: List[str],
                   missing: List[str]) -> bool:
    """Repair a kb citation that does not hold its literal, without asking the model again:
    1. widen it up to DESIGN_WIDEN_LINES to the nearest lines holding the missing values (the range must have been read);
    2. (autofix) move it to the nearest single line of the same already-read range that holds every needed value;
    3. (autofix) move it to the citation of a harvested fact whose cited line holds every needed value.
    True when the citation was repaired (a warning says how)."""
    mm = _CITE_PARTS.match((a.ref or "").strip())
    lines = cx.repo.lines(mm.group("path")) if mm else None
    if not mm or not lines:
        return False
    path, commit = mm.group("path"), mm.group("commit")
    s, e = int(mm.group("a")), int(mm.group("b") or mm.group("a"))
    s2, e2 = s, e
    for f in missing:  # the nearest line holding each value, at most DESIGN_WIDEN_LINES away
        near = sorted((abs(n - (s if n < s else e)), n) for n in range(max(1, s - DESIGN_WIDEN_LINES),
                                                                        min(len(lines), e + DESIGN_WIDEN_LINES) + 1)
                      if has_value(lines[n - 1], f))
        if near:
            s2, e2 = min(s2, near[0][1]), max(e2, near[0][1])
    wide = "\n".join(lines[s2 - 1:e2])
    if (s2, e2) != (s, e) and all(has_value(wide, f) for f in missing) and (
            cx.ledger is None or cx.ledger.covers_code(path, s2, e2, commit)):
        new = _cite(path, s2, e2, commit)
        out["warnings"].append(_problem(case, "citation_widened", a.id, f"{a.ref} -> {new} (holds {missing})"))
        a.ref = new
        return True
    if not cx.autofix:
        return False
    lo, hi = _read_region(cx, path, s, e, commit, len(lines))
    n = _nearest_line(lines, lo, hi, s, e, needed)
    if n is not None and not (s <= n <= e):
        new = _cite(path, n, n, commit)
        out["warnings"].append(_problem(case, "auto_fixed:citation_moved", a.id,
                                        f"{a.ref} -> {new}: line {n} of the range read ({lo}-{hi}) holds {needed}"))
        a.ref = new
        return True
    new = _fact_citation(a, case, cx, path, s, needed)
    if new:
        out["warnings"].append(_problem(case, "auto_fixed:citation_moved_to_fact", a.id,
                                        f"{a.ref} -> {new}: the harvested fact's line holds {needed}"))
        a.ref = new
        return True
    return False


def _fact_citation(a: Assertion, case: TestCase, cx: _Ctx, path: str, line: int, needed: List[str]) -> Optional[str]:
    """The citation of a harvested text fact whose cited lines hold every needed value as written (holds_as_written): in
    the cited file (nearest line) first, else one of a fact linked to a target the case uses (a shared requirement alone
    is not enough: another element's text of the same requirement is not this element's). None when no fact fits."""
    from src.qa_gen.agentic.expected_facts import TEXT_KINDS, fact_citations

    if not cx.facts or not needed:
        return None
    targets = {x for x in [*(s.target for s in case.steps), *(y.target for y in case.assertions)] if x}
    same_file: List[Tuple[int, str]] = []
    linked: List[str] = []
    for f in cx.facts:
        if f.kind not in TEXT_KINDS:
            continue
        for c in fact_citations(f):
            problem, text = check_citation(c, cx.repo, cx.ledger)
            if problem or not all(holds_as_written(text, x) for x in needed):
                continue
            m2 = _CITE_PARTS.match(c)
            if m2 and m2.group("path") == path:
                same_file.append((abs(int(m2.group("a")) - line), c))
            elif set(f.target_ids) & targets:
                linked.append(c)
    if same_file:
        return sorted(same_file)[0][1]
    return linked[0] if linked else None


def _check_derived(a: Assertion, case: TestCase, cx: _Ctx, out: Dict[str, List[Any]]) -> None:
    d = a.derived
    names = [str(i.get("name") or "") for i in d.inputs]
    problem = _formula_problem(d.formula, names)
    rule_problem, _ = check_citation(d.rule_ref or "", cx.repo, cx.ledger)
    if rule_problem:
        problem = (problem + "; " if problem else "") + f"rule_ref {d.rule_ref!r}: {rule_problem}"
    for i in d.inputs:
        if i.get("data"):
            if str(i["data"]) not in cx.data:
                problem = (problem + "; " if problem else "") + f"input {i.get('name')}: no test data named {i['data']!r}"
            continue
        if str(i.get("source") or "").lower() == "task":
            span = task_span(str(i.get("ref") or ""), cx.brief.task)
            ok = span is not None and has_value(span, _expected_str(i.get("value")))
        else:
            p, text = check_citation(str(i.get("ref") or ""), cx.repo, cx.ledger)
            ok = not p and has_value(text, _expected_str(i.get("value")))
        if not ok:
            problem = (problem + "; " if problem else "") + (f"input {i.get('name')}={i.get('value')!r} is not written in "
                                                             f"its ref {i.get('ref')!r}")
    if problem:
        out["problems"].append(_problem(case, "derived_invalid", a.id, problem))


def _data_source(value: str, cx: _Ctx, case: TestCase, item: str, out: Dict[str, List[Any]],
                 step: Any = None) -> str:
    """Return the data-source kind for `value`.  When a step is given and it references an unknown
    {{data.X}} name, the placeholder is auto-replaced with {{unique}} (a warning, not a problem)."""
    kinds = []
    for m in PLACEHOLDER.finditer(value):
        if m.group(1) == "data":
            kinds.append("user")
            if m.group(2) not in cx.data:
                # Auto-fix: replace {{data.unknown}} → {{unique}} so the case can still run
                repl = "{{unique}}"
                if step is not None and step.data:
                    step.data = str(step.data).replace(m.group(0), repl)
                out["warnings"].append(_problem(case, "auto_fixed:unknown_data_replaced", item,
                                                f"{m.group(0)} → {repl}: the test data has no name {m.group(2)!r} "
                                                f"({', '.join(sorted(cx.data)) or 'none given'}); "
                                                f"replaced with {{{{unique}}}} so the case can run"))
                kinds[-1] = "unique"  # it's now a unique placeholder
        elif m.group(1) == "secret":
            kinds.append("secret")
            if m.group(2) not in cx.secrets:
                out["problems"].append(_problem(case, "unknown_secret_name", item,
                                                f"{{{{secret.{m.group(2)}}}}}: no secret of that name "
                                                f"({', '.join(sorted(cx.secrets)) or 'none given'})"))
        elif (m.group(3) or "").startswith("chars:"):
            kinds.append("generated")  # a text of N characters made by code (`{{chars:129}}`)
        else:
            kinds.append("unique")
    if kinds:
        return "secret" if "secret" in kinds else kinds[0]
    if any(_expected_str(v) == value for v in cx.data.values()):
        return "user"
    return "generated"


# A case runs alone in a fresh browser: nothing from an earlier case, and no page open until a step opens it.
INTERACTION_ACTIONS = {"click", "hover", "fill", "select", "check", "uncheck", "press", "drag"}
_UI_PARTS = (r"drawer|modal|dialog|pop-?up|popover|overlay|flyout|fly-out|mega-?menu|menu|dropdown|drop-down|panel|sidebar|"
             r"accordion|tab|tooltip|lightbox|slider|carousel|form")
_UI_STATE = r"open(?:ed)?|expanded|visible|displayed|showing|shown|active|selected|revealed"
# "the drawer is open", "the Login tab is selected", "drawer open showing the form"; not "the home page is open" (goto does that)
UI_STATE_PRECONDITION = re.compile(
    rf"\b(?:{_UI_PARTS})\b[^.;\n]{{0,60}}?\b(?:{_UI_STATE})\b|\b(?:{_UI_STATE})\b[^.;\n]{{0,25}}?\b(?:{_UI_PARTS})\b", re.I)
_PAGE_WORD = re.compile(r"\bpages?\b", re.I)


def ui_state_precondition(text: str) -> bool:
    """True when a precondition asks for a component to be in a state (a drawer open, a tab selected). A page that is open
    or loaded is not one: the case's own goto does that."""
    t = _PAGE_WORD.sub(" ", str(text or ""))
    return bool(UI_STATE_PRECONDITION.search(t))


def _locator_names(locator: Optional[str]) -> List[str]:
    names: List[str] = []
    for m in _LOC_NAME.finditer(locator or ""):
        v = m.group(2) or m.group(4)
        if v:
            names.append(_norm_word(v))
    return [n for n in names if n]


def _tautological(a: Assertion, locator: Optional[str]) -> bool:
    """A text check whose expected text the locator already requires (`getByRole('link', {name: 'Login'})` + contains
    'Login'): it passes whenever the element is found, so it checks that the element exists, not what the case is about."""
    if a.kind == "accessible_name" and not a.negate and a.expected in (None, ""):
        # "a name exists" on an element found by its name (getByRole('link', {name: 'All Products'})): always true
        return any(n.strip() for n in _locator_names(locator))
    if a.kind not in TEXT_ON_ELEMENT_KINDS or a.negate or a.derived is not None:
        return False
    exp = _norm_word(_expected_str(a.expected)) if a.expected not in (None, "") else ""
    return bool(exp) and any(exp in n for n in _locator_names(locator))


# a case written to confirm a defect ("Close nav button has no accessible name (defect)"): it passes while the defect is there
_DEFECT_WORDS = re.compile(r"\b(defects?|bugs?|wcag\s+[\d.]+\s+(?:failure|violation))\b", re.I)


def expects_defect(case: TestCase) -> List[Tuple[str, str]]:
    """(item, why) for each part of the case that asks for the defect instead of the right behaviour: an `accessible_name` check
    negated with no expected text ("has no name"), or a title / expected result that calls the outcome a defect or a bug. A
    test checks what the page should do, so it FAILS while the defect is there."""
    out: List[Tuple[str, str]] = []
    if _DEFECT_WORDS.search(case.title or ""):
        out.append(("case", f"the title {case.title!r} names a defect"))
    for a in case.assertions:
        if a.kind == "accessible_name" and a.negate and a.expected in (None, ""):
            out.append((a.id, "it asks that the element has NO accessible name"))
        elif _DEFECT_WORDS.search(a.says or ""):
            out.append((a.id, f"its expected result {a.says!r} names a defect"))
    return out


def _goto_before(case: TestCase, step_no: int) -> Tuple[Optional[str], bool]:
    """(the URL of the last `goto` at or before step `step_no`, whether an action follows that goto up to `step_no`)."""
    url, acted = None, False
    for s in case.steps[:step_no]:
        if s.action == "goto":
            url, acted = (s.url or "").strip(), False
        else:
            acted = True
    return url, acted


def url_already_matches(case: TestCase) -> List[Tuple[str, str]]:
    """(assertion id, why) for `url_contains` checks that hold before the case's action: "/" (every URL has it), or a part
    of the page the case opened itself when every check of the case is a URL check. Such a case passes when the click does
    nothing (seen live: "clicking the logo goes to the homepage" opened the homepage, clicked the logo that is not a link, and
    checked that the URL contains "/")."""
    out: List[Tuple[str, str]] = []
    url_only = all(a.kind == "url_contains" for a in case.assertions)
    for a in case.assertions:
        if a.kind != "url_contains" or a.negate or a.expected is None:
            continue
        exp = _expected_str(a.expected).strip()
        if exp in ("", "/"):
            out.append((a.id, f"url_contains {exp!r} holds on every page"))
            continue
        start, acted = _goto_before(case, a.after_step or len(case.steps))
        if url_only and acted and start and exp.rstrip("/") and exp.rstrip("/") in start:
            out.append((a.id, f"url_contains {exp!r} already holds on {start!r}, the page the case opens before its action"))
    return out


_STEP_STOP = {"the", "and", "click", "clicks", "button", "link", "on", "of", "in", "a", "an", "to", "its", "with", "page", "open",
              "opens", "item", "first", "for", "from", "that", "this"}


def _words(text: Any) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", str(text or "").lower()) if len(w) > 2 and w not in _STEP_STOP}


def live_differs(case: TestCase, cx: "_Ctx") -> List[Tuple[str, str]]:
    """(assertion id, what the live page did) for URL checks after a click whose element the live browse clicked and saw lead
    elsewhere (or nowhere). Not blocking: the requirement may be right and the site wrong; the reviewer is told the case is
    expected to fail."""
    seen = [(rid, r.live) for rid, r in cx.req.items() if r.live and str(r.live.get("action") or "").lower().startswith("click")]
    if not seen:
        return []
    out: List[Tuple[str, str]] = []
    for n, s in enumerate(case.steps, 1):
        if s.action != "click":
            continue
        t = cx.idx.targets.get(str(s.target or "").strip())
        step_text = f"{s.target or ''} {getattr(t, 'name', '') if t else ''}"
        for rid, live in seen:
            el = str(live.get("element") or "")
            hit = (el and el.lower() in step_text.lower()) or len(_words(step_text) & _words(f"{el} {live.get('result')}")) >= 2
            if not hit:
                continue
            went = str(live.get("url") or "")
            nowhere = bool(re.search(r"not a link|no navigation|remains on|stays on|does not navigate", str(live.get("result")), re.I))
            for a in case.assertions:
                if a.kind != "url_contains" or a.negate or (a.after_step and a.after_step < n):
                    continue
                exp = _expected_str(a.expected).strip()
                if nowhere or (exp and went and exp not in went):
                    out.append((a.id, f"{rid}: the live page, on a click of {el!r}: {str(live.get('result'))[:200]}"))
    return out


def contradicting_pairs(case: TestCase) -> List[Tuple[Assertion, Assertion]]:
    """Pairs of visible / hidden checks of the same element that are made at the same moment and ask for opposite states.
    A check is made after its `after_step`, or after the last step when it has none."""
    last = len(case.steps)
    seen: Dict[Tuple[str, int], Tuple[bool, Assertion]] = {}
    out: List[Tuple[Assertion, Assertion]] = []
    for a in case.assertions:
        if a.kind not in ("visible", "hidden"):
            continue
        key_t = str(a.target or a.locator or "").strip().lower()
        if not key_t:
            continue
        want_shown = (a.kind == "visible") != bool(a.negate)
        key = (key_t, a.after_step or last)
        if key in seen and seen[key][0] != want_shown:
            out.append((seen[key][1], a))
        seen.setdefault(key, (want_shown, a))
    return out


def _check_case(case: TestCase, cx: _Ctx, out: Dict[str, List[Any]]) -> None:
    bad = [r for r in case.requirement_ids if r not in cx.req]
    if bad:
        out["problems"].append(_problem(case, "unknown_requirement_ids", "case", f"requirement ids {bad} are not in the brief"))
        case.requirement_ids = [r for r in case.requirement_ids if r in cx.req]
    if not case.requirement_ids:
        out["problems"].append(_problem(case, "no_requirement", "case", "the case names no requirement of the brief"))
    case.type = (case.type or "").strip().lower()
    if case.type not in CASE_TYPES:
        out["problems"].append(_problem(case, "bad_type", "case", f"type {case.type!r}: use one of {list(CASE_TYPES)}"))
    p = (case.priority or "").strip().lower()
    case.priority = _PRIORITY_ALIASES.get(p, p if p in PRIORITIES else "medium")

    # citations of the trace: keep the valid ones
    kept = []
    for c in case.trace.kb_citations:
        problem, _ = check_citation(c, cx.repo, cx.ledger)
        if problem:
            out["warnings"].append(_problem(case, "kb_citation_dropped", "trace", f"{c}: {problem}"))
        else:
            kept.append(c)
    case.trace.kb_citations = kept
    used_targets: List[str] = []
    case.data_generated = []
    opened = {"done": False}  # a click/hover step ran before: it may have revealed what the live page hid on load

    def hidden_on_load(t: Optional[UiTarget], item: str) -> None:
        live = getattr(t, "live", None) or {}
        if t is None or opened["done"] or not (live.get("count") and live.get("visible") is False):
            return
        if _is_native_hidden_input(t):
            # A `type="hidden"` field (CSRF token, product id, ...) is invisible by design on every load: no click
            # ever reveals it, so this is not the "flyout/menu hidden until opened" case the gate exists for.
            return
        rv = live.get("reveal") or {}
        how = rv.get("label") or "its opener"
        # When the probe CLICKED an opener and the element then showed, the case is wrong without that click (seen live: 10 product-search
        # cases filled a search box the page hides until its icon is clicked; the warning was ignored and 9 of 10 cases could not run).
        # Without a verified opener it stays a hint: the probe's view of the page is not the executor's.
        out["problems" if rv.get("verified") else "warnings"].append(_problem(case, "hidden_on_load", item,
                                        f"{t.id} is on the page but hidden when it loads ({live.get('hidden_by') or 'not visible'}): "
                                        f"add a click step on {how} before this one, then wait for / use {t.id}"))

    def note_target(t: Optional[UiTarget], item: str) -> None:
        if t is None:
            return
        if t.id not in used_targets:
            used_targets.append(t.id)
        if t.locator_basis in {"semantic", "unknown"}:
            out["warnings"].append(_problem(case, "resolve_live", item, f"{t.id} has a {t.locator_basis} locator: the "
                                            "executor resolves it on the live page"))
        for d in cx.idx.settings.get(t.id, []):
            if _mentions_setting(case, d["setting"]):
                continue
            if _off(d):  # the default does not show it: the designer must choose (precondition, or the default branch)
                default = "no default: off unless set in the admin" if d.get("default") is None else f"default {d['default']!r}"
                out["problems"].append(_problem(case, "setting_precondition_missing", item,
                                                f"{t.id} is shown only when admin setting {d['setting']} allows it "
                                                f"({default}); add a precondition naming {d['setting']}"))
            else:  # on by default: code marks the expectation as depending on it (the live store may have changed it)
                case.preconditions.append(f"Admin setting {d['setting']} = {d['default']} (the default, "
                                          f"{d.get('code') or 'etc/config.xml'}); the live store may have changed it")
                out["warnings"].append(_problem(case, "setting_precondition_added", item,
                                                f"{t.id} depends on admin setting {d['setting']} (default {d['default']!r})"))

    # steps
    for n, s in enumerate(case.steps, 1):
        item = f"step {n}"
        s.action = (s.action or "").strip().lower().replace(" ", "_")
        text = " ".join(x for x in (s.action, s.data or "", s.note or "") if x)
        if FIXED_WAIT.search(text) or s.action in {"wait", "sleep", "pause"}:
            out["problems"].append(_problem(case, "fixed_wait", item, "fixed waits are not allowed: wait for an element "
                                            "state or a URL (wait_for on a target) instead"))
            continue
        if s.action not in STEP_ACTIONS:
            out["problems"].append(_problem(case, "bad_action", item, f"action {s.action!r}: use one of {list(STEP_ACTIONS)}"))
            continue
        if s.action == "goto":
            url = s.url or s.data or s.target or ""
            if not url:
                out["problems"].append(_problem(case, "goto_without_url", item, "goto needs `url`"))
                continue
            s.url = url
            path = _path_of(url)
            if re.match(r"^\w+://", url) and cx.brief.url and not _same_site(url, cx.brief.url):
                out["problems"].append(_problem(case, "page_not_in_map", item, f"{url} is not on the site under test"))
            elif path not in cx.idx.pages:
                out["problems"].append(_problem(case, "page_not_in_map", item, f"{path} is not a page of ui_map.json or the "
                                                f"brief ({', '.join(sorted(cx.idx.pages))})"))
            for d in cx.idx.page_settings.get(path, []):
                if not _mentions_setting(case, d["setting"]):
                    out["problems"].append(_problem(case, "setting_precondition_missing", item,
                                                    f"page {path} is used only when admin setting {d['setting']} is on "
                                                    "(no default: off unless set in the admin); add a precondition "
                                                    f"naming {d['setting']}, or use the page of the default branch"))
            continue
        if s.action == "wait_for":
            if s.data and DURATION.match(str(s.data)):
                out["problems"].append(_problem(case, "fixed_wait", item, f"wait_for {s.data!r} is a fixed wait: wait for "
                                                "a target's state or a URL instead"))
                continue
            if not (s.target or s.locator or s.url):
                out["problems"].append(_problem(case, "step_without_target", item, "wait_for needs a `target` (an element "
                                                "state) or a `url`"))
                continue
        if s.action in ELEMENT_ACTIONS or s.target or s.locator:
            t, loc, problem = _resolve(s.target or s.locator, case, cx)
            if problem:
                code = "step_without_target" if problem == "no target" else "target_not_found"
                out["problems"].append(_problem(case, code, item, problem))
            else:
                s.locator = loc
                note_target(t, item)
                if s.action not in {"click", "hover"}:
                    hidden_on_load(t, item)
        if s.action == "drag":
            # a drag picks up `target` and drops it on `to`: both are elements of the page, resolved like any step target
            if not s.to:
                out["problems"].append(_problem(case, "drag_without_end", item, "drag needs `to`: the UI target the element "
                                                "is dropped on (e.g. drag logo T7 onto logo T5 to swipe a carousel left)"))
            else:
                t_to, loc_to, problem_to = _resolve(s.to, case, cx)
                if problem_to:
                    out["problems"].append(_problem(case, "target_not_found", item, f"drag `to`: {problem_to}"))
                else:
                    s.to_locator = loc_to
                    note_target(t_to, item)
                    hidden_on_load(t_to, item)
        if s.action in {"click", "hover", "drag"}:
            opened["done"] = True
        if s.action in DATA_ACTIONS:
            if s.data is None or str(s.data) == "":
                out["problems"].append(_problem(case, "data_missing", item, f"{s.action} needs `data`"))
            elif s.action != "press":
                s.data_source = _data_source(str(s.data), cx, case, item, out, step=s)
                if s.data_source == "generated" and str(s.data) not in case.data_generated:
                    case.data_generated.append(str(s.data))

    # a case starts in a fresh browser: it must open its page and create the state it checks itself
    if case.automatable and not case.needs_clarification and case.assertions:
        first = case.steps[0].action if case.steps else None
        if first != "goto":
            out["problems"].append(_problem(case, "no_entry_page", "step 1", "a case runs alone in a fresh browser, with no "
                                            "page open: its first step must be `goto` a page of the map"
                                            + ("" if case.steps else " (the case has no steps at all)")))
        if not any(s.action in INTERACTION_ACTIONS for s in case.steps):
            for pc in case.preconditions:
                if ui_state_precondition(pc):
                    out["problems"].append(_problem(case, "ui_state_not_set_up", "preconditions",
                                                    f"precondition {pc!r} asks for a component state that no step creates, and "
                                                    "nothing is open when the case starts: write the steps that open it "
                                                    "(click its opener target, then wait_for the component), then the steps "
                                                    "of the case, and keep the precondition only for facts about the site"))
                    break

    # assertions
    ids: set = set()
    for n, a in enumerate(case.assertions, 1):
        a.id = a.id if a.id and a.id not in ids else f"A{n}" if f"A{n}" not in ids else f"A{n}-{len(ids)}"
        ids.add(a.id)
        a.kind = (a.kind or "").strip().lower()
        if a.kind not in ASSERTION_KINDS:
            out["problems"].append(_problem(case, "bad_assertion_kind", a.id, f"kind {a.kind!r}: use one of {list(ASSERTION_KINDS)}"))
            continue
        need = []
        if a.kind in VALUE_KINDS and a.kind not in EXPECTED_OPTIONAL and a.expected in (None, "") and a.derived is None:
            need.append("expected (or derived)")
        if a.kind == "role" and a.expected in (None, ""):
            need.append("expected (the role)")
        if a.kind == "attribute" and not a.attribute:
            need.append("attribute")
        if a.kind == "attribute" and (a.attribute or "").strip().lower() in {"class", "style", "classname"}:
            need.append("attribute: a CSS class or style is not what a user sees and the executor reads the page, not its "
                        "classes; check what the class changes (the form that is shown or hidden, an element's text, "
                        "aria-selected / aria-expanded)")
        if a.kind == "each_text_matches":
            a.match = (a.match or "contains").strip().lower().replace(" ", "_")
            if a.match not in EACH_MATCH_MODES:
                need.append(f"match in {list(EACH_MATCH_MODES)}")
        if a.kind in ("count", "per_row"):
            a.count_op = (a.count_op or "eq").lower()
            if a.count_op not in COUNT_OPS or not re.fullmatch(r"\d+", _expected_str(a.expected) if a.expected is not None else ""):
                need.append(f"a whole-number expected and count_op in {list(COUNT_OPS)}")
        if a.kind not in NO_TARGET_KINDS:
            t, loc, problem = _resolve(a.target or a.locator, case, cx)
            if problem:
                need.append("target: " + problem)
            else:
                a.locator = loc
                note_target(t, a.id)
                if not (a.kind == "hidden" or a.negate):
                    hidden_on_load(t, a.id)
        if need:
            out["problems"].append(_problem(case, "assertion_incomplete", a.id, "; ".join(need)))
        if a.derived is not None:
            if a.expected not in (None, ""):
                out["warnings"].append(_problem(case, "expected_dropped_for_derived", a.id,
                                                f"expected {a.expected!r} dropped: a derived value is computed by its "
                                                "formula at run time"))
                a.expected = None
            _check_derived(a, case, cx, out)
        if not need and _tautological(a, a.locator):
            out["problems"].append(_problem(case, "tautological_assertion", a.id,
                                            f"{a.kind} {a.expected!r} on {a.target or a.locator}: the locator already requires "
                                            "that text, so the check passes whenever the element is found. Check the result "
                                            "of the case's action instead (the form that is shown, the element that appears "
                                            "or goes away)"))
        _check_source(a, case, cx, out, check_literal=not need)
        if isinstance(a.expected, str) and PLACEHOLDER.search(a.expected):  # names of the data the value echoes
            _data_source(a.expected, cx, case, a.id, out)
        if a.source == "kb" and a.ref and a.ref not in case.trace.kb_citations and not any(
                p["case"] == case.id and p["item"] == a.id and p["code"] == "citation_invalid" for p in out["problems"]):
            case.trace.kb_citations.append(a.ref)
    for a in case.assertions:
        if a.after_step is not None and not 1 <= a.after_step <= max(len(case.steps), 1):
            out["problems"].append(_problem(case, "after_step_out_of_range", a.id,
                                            f"after_step {a.after_step}: the case has steps 1..{len(case.steps)}"))
            a.after_step = None
    for item, why in expects_defect(case):
        out["problems"].append(_problem(case, "expects_defect", item,
                                        f"{why}. A case checks what the page SHOULD do and fails while the defect is there: write it "
                                        "the right way round (e.g. 'the button has an accessible name', with the title saying what "
                                        "is checked, not 'defect')"))
    for aid, why in url_already_matches(case):
        out["problems"].append(_problem(case, "url_already_matches", aid,
                                        f"{why}, so the check passes even when the action does nothing. Start on another page "
                                        "(the requirement's Given), or check what the action changes"))
    for aid, why in live_differs(case, cx):
        out["warnings"].append(_problem(case, "live_page_differs", aid,
                                        f"expected to fail: {why}. Keep the case if the requirement is right (the site is then "
                                        "wrong)"))
    for x, y in contradicting_pairs(case):
        out["problems"].append(_problem(case, "contradictory_assertions", y.id,
                                        f"{x.id} and {y.id} ask for opposite states of {x.target or x.locator} at the same moment "
                                        "(after the same step): both cannot hold. A toggle checks it shown right after the opening "
                                        "step and hidden right after the closing step: set `after_step` on each check"))
    # pages of assertion targets that a setting decides
    for tid in used_targets:
        for d in cx.idx.page_settings.get(_path_of(cx.idx.targets[tid].page), []):
            if not _mentions_setting(case, d["setting"]) and not any(
                    p["case"] == case.id and p["code"] == "setting_precondition_missing" and d["setting"] in p["detail"]
                    for p in out["problems"]):
                out["problems"].append(_problem(case, "setting_precondition_missing", tid,
                                                f"{tid} is on {cx.idx.targets[tid].page}, a page used only when admin "
                                                f"setting {d['setting']} is on; add a precondition naming it, or use the "
                                                "page of the default branch"))
    case.trace.ui_target_ids = used_targets

    if case.needs_clarification:
        from src.qa_gen.agentic.obligations import _shown_live, task_specifies_behavior

        for rid in case.requirement_ids:
            requirement = cx.req.get(rid)
            if requirement and requirement.status == "unclear" and task_specifies_behavior(requirement):
                out["problems"].append(_problem(case, "clarification_but_task_specified", "case",
                                                f"{rid}: the task specifies a testable expected behavior; use the task as the "
                                                "expected result and write an ordinary case instead of asking for a clarification"))
                break
            rt = [t for t in cx.m.targets if rid in t.requirement_ids]
            live = [t.id for t in rt if "found by the live probe from the text" in (t.note or "")]
            if live and _shown_live(rt):
                out["problems"].append(_problem(case, "clarification_but_live_confirmed", "case",
                                                f"{rid}: the live page shows the text the task quotes (target {', '.join(live)}), so there "
                                                "is something to check against the task's own words: write an ordinary case on that target "
                                                "(`source: task`, the quote as `ref`) instead of asking; the code's doubt is about the KB, "
                                                "not about this site"))
                break
        case.automatable = False
    elif not case.assertions:
        out["problems"].append(_problem(case, "nothing_checked", "case", "no assertion and no needs_clarification question"))

    if not case.writes_data and _post_form_submission(case, cx):
        case.writes_data = True
        out["warnings"].append(_problem(case, "auto_fixed:writes_data_inferred", "case",
                                        "a clicked live control belongs to a POST form; marked this case as writing data "
                                        "so execution requires the write guard"))
    if case.writes_data and not case.cleanup and not any(m.group(3) in ("unique", "run_id") for s in case.steps
                                                         for m in PLACEHOLDER.finditer(str(s.data or ""))):
        out["problems"].append(_problem(case, "writes_without_cleanup", "case",
                                        "the case writes data: add cleanup steps or use {{unique}} data"))
    _check_data_dependency(case, cx, out)
    case.expected = [f"{a.id}: {a.says or _say(a)}" for a in case.assertions]


def generated_inputs(case: TestCase, data: Optional[Dict[str, Any]] = None) -> List[str]:
    """Values the case made up and puts into the site: typed or selected data marked `generated` by the gate, and literal
    query values of the URLs it opens (not {{data.x}}, not a value of the user's test data)."""
    from urllib.parse import unquote_plus

    known = {_expected_str(v) for v in (data or {}).values()}
    vals = [str(s.data) for s in case.steps if s.data_source == "generated" and s.action in {"fill", "select"} and s.data]
    for s in case.steps:
        if (s.action or "") != "goto":
            continue
        for m in _QUERY_VALUE.finditer(s.url or s.data or ""):
            v = unquote_plus(m.group(1))
            if v and "{{" not in v and v not in known:
                vals.append(v)
    return list(dict.fromkeys(vals))


def _data_target(ref: Optional[str], cx: _Ctx) -> Optional[UiTarget]:
    r = (ref or "").strip()
    t = cx.idx.targets.get(r)
    if t is None and r:
        tid = cx.idx.by_locator.get(_norm_loc(r))
        t = cx.idx.targets.get(tid) if tid else None
    return t


def expects_items(a: Assertion, cx: _Ctx) -> bool:
    """The assertion holds only when the store has matching data: a count of at least one, or a list (a target of kind
    list, or one the template renders only for a non-empty collection) that is visible or holds a text."""
    if a.kind in ("count", "per_row") and not a.negate:
        v = _expected_str(a.expected) if a.expected is not None else ""
        if not re.fullmatch(r"\d+", v):
            return False
        n, op = int(v), (a.count_op or "eq").lower()
        return (op in {"gte", "eq"} and n >= 1) or (op == "gt" and n >= 0)
    # "every item matches X" passes on an EMPTY list, so it too assumes the store has matching items
    shows = (a.kind == "visible" and not a.negate) or (a.kind == "hidden" and a.negate) or (
        a.kind in TEXT_ON_ELEMENT_KINDS and not a.negate) or (a.kind == "each_text_matches" and not a.negate)
    if not shows:
        return False
    t = _data_target(a.target or a.locator, cx)
    return t is not None and (t.kind == "list" or any(needs_items(c) for c in t.shown_when))


def needs_items(condition: str) -> bool:
    """A `shown_when` condition that renders the element only for a non-empty collection (a count, a loop), not negated."""
    return bool(DATA_COND.search(condition or "")) and not NEGATED_COND.search(condition or "")


def _check_data_dependency(case: TestCase, cx: _Ctx, out: Dict[str, List[Any]]) -> None:
    """A made-up input (a search term, a filter value) is not known to match anything in the store: a case that then
    expects results must state the data it needs (a precondition), use the user's test data, or ask (seen live: a
    generated term asserted to return products, approved by the judge)."""
    if case.needs_clarification:
        return
    made_up = generated_inputs(case, cx.data)
    if not made_up:
        return
    own = [p for p in case.preconditions if not _CODE_SETTING_PRECONDITION.match(p.strip())
           and not p.strip().startswith(ASSUMED_DATA_PREFIX)]
    stated = _SETTING_PATH.sub(" ", " ".join([*own, *case.state_requirements, *case.setup])).lower()
    if DATA_STATED.search(stated) or any(v.lower() in stated for v in made_up):
        return
    for a in case.assertions:
        if a.kind in ASSERTION_KINDS and expects_items(a, cx):
            # The case is kept, and its assumption is said out loud: a precondition naming the made-up value(s) as
            # ASSUMED store data (any kind of data: a search term, a filter value, a code ...), and
            # `review.data_assumed` so the executor reports "needs test data" (blocked), never an app bug, when only
            # those results are missing. The precondition starts with ASSUMED_DATA_PREFIX, which never counts as
            # data the user stated: the judge still sees an assumption, and the user is asked for real test data.
            vals = ", ".join(repr(v) for v in made_up[:3])
            auto_pre = (f"{ASSUMED_DATA_PREFIX} the store holds at least one item that the entered value(s) {vals} "
                        "match; give real test data (`data:` in the test data file) to make this case reliable")
            if auto_pre not in case.preconditions:
                case.preconditions.append(auto_pre)
            case.review["data_assumed"] = sorted(set(case.review.get("data_assumed") or []) | set(made_up))
            case.review["data_assumed_asserts"] = [x.id for x in case.assertions
                                                   if x.kind in ASSERTION_KINDS and expects_items(x, cx)]
            out["warnings"].append(_problem(case, "auto_fixed:data_dependency_precondition_added", a.id,
                                            f"{a.id} expects results for made-up value(s) {made_up}; "
                                            f"added precondition: '{auto_pre}'"))
            return


def _say(a: Assertion) -> str:
    what = a.target or a.locator or "the page"
    neg = " not" if a.negate else ""
    val = _expected_str(a.expected) if a.expected is not None else (a.derived.formula if a.derived else "")
    words = {"visible": f"{what} is{neg} visible", "hidden": f"{what} is{neg} hidden",
             "text_contains": f"{what} does{neg} contain {val!r}", "text_equals": f"{what} text is{neg} {val!r}",
             "url_contains": f"the URL does{neg} contain {val!r}", "count": f"{what} count {a.count_op or 'eq'} {val}",
             "per_row": f"{what} items per row {a.count_op or 'eq'} {val}",
             "enabled": f"{what} is{neg} enabled", "disabled": f"{what} is{neg} disabled",
             "attribute": f"{what} [{a.attribute}] is{neg} {val!r}", "value": f"{what} value is{neg} {val!r}",
             "response_status": f"the page answers{neg} {val}",
             "each_text_matches": f"every {what} text does{neg} {(a.match or 'contains').replace('_', ' ')} {val!r}",
             "accessible_name": (f"{what} accessible name is{neg} {val!r}" if val else
                                 f"{what} does{neg} have an accessible name"),
             "focused": f"{what} is{neg} focused", "role": f"{what} role is{neg} {val!r}"}
    return words.get(a.kind, a.kind)


def _signature(case: TestCase) -> str:
    return json.dumps([sorted(case.preconditions), case.needs_clarification or "",
                       [(s.action, s.locator or s.target, s.to_locator or s.to, s.url, s.data) for s in case.steps],
                       sorted((a.kind, a.locator or a.target or "", _expected_str(a.expected) if a.expected is not None else "",
                               a.negate, a.count_op or "", a.after_step or 0) for a in case.assertions)], sort_keys=True, default=str)


# ----------------------------------------------------------------------------------------------------------------------
# auto-fix: what code can repair without another model round
# ----------------------------------------------------------------------------------------------------------------------
def _norm_word(v: Optional[str]) -> str:
    return re.sub(r"[\s-]+", "_", (v or "").strip().lower())


def _req_key(rid: str) -> Optional[Tuple[str, int]]:
    """`R2`, `r2`, `R-2`, `REQ2`, `Req 2` -> ('r', 2): spellings of one requirement id."""
    m = re.fullmatch(r"\s*([A-Za-z]+)[\s_.-]*(\d+)\s*", rid or "")
    return (m.group(1)[0].lower(), int(m.group(2))) if m else None


def _case_target_ids(case: TestCase, cx: _Ctx) -> List[str]:
    """Map target ids the case names in its steps and assertions, in order."""
    out: List[str] = []
    for ref in [*(s.target for s in case.steps), *(a.target for a in case.assertions)]:
        t = _data_target(ref, cx)
        if t is not None and t.id not in out:
            out.append(t.id)
    return out


def _next_target(case: TestCase, i: int, cx: _Ctx) -> Optional[str]:
    """The first map target a later step (or else an assertion) acts on: what a fixed wait was really waiting for."""
    for st in case.steps[i + 1:]:
        t = _data_target(st.target or st.locator, cx)
        if t is not None:
            return t.id
    for a in case.assertions:
        t = _data_target(a.target or a.locator, cx)
        if t is not None:
            return t.id
    return None


def _fill_fact(a: Assertion, case: TestCase, cx: _Ctx) -> Optional[str]:
    """Fill an assertion that names a harvested fact: source, citation, the literal (and the target when the fact belongs
    to exactly one map target). A problem string when the fact is unknown or does not fit."""
    from src.qa_gen.agentic.expected_facts import TEXT_KINDS, cut_at_placeholder, fill_from_fact

    fid = (a.fact or "").strip()
    f = next((x for x in cx.facts if x.id == fid), None)
    if f is None:
        return f"unknown_fact: {fid} is not one of the harvested facts ({len(cx.facts)} given)"
    if not a.target and a.kind not in NO_TARGET_KINDS and len(f.target_ids) == 1:
        a.target = f.target_ids[0]
    if a.kind in {"accessible_name", "each_text_matches", "role", "visible", "hidden", "focused", "enabled", "disabled",
                  "count", "per_row"}:
        a.source, a.ref = "kb", f.cite
        if a.kind == "accessible_name" and a.expected in (None, "") and f.kind in TEXT_KINDS and f.text:
            a.expected = cut_at_placeholder(f.text) or None
        return None
    return fill_from_fact(a, cx.facts)


NAME_ATTRIBUTES = ("placeholder", "title", "aria-label")


def _attribute_holding(text: str, needle: str) -> Optional[str]:
    """The attribute (placeholder, title, aria-label) whose value in `text` holds `needle`, else None."""
    for m in re.finditer(r"(?<![\w-])(placeholder|title|aria-label)\s*=\s*", text or ""):
        seg = text[m.end():m.end() + len(needle) + 200]
        nxt = re.search(r"[\"']\s+[\w:-]+\s*=\s*[\"']|[\"']\s*/?>", seg[1:])  # the end of this attribute's value
        if has_value(seg[:nxt.start() + 2] if nxt else seg, needle):
            return m.group(1).lower()
    return None


def _field_text_attribute(a: Assertion, cx: _Ctx) -> Optional[str]:
    """Where the literal of a text check on an input comes from: the name source of the label fact it names
    (placeholder, title, aria-label, label ...), else the attribute of the cited line that holds it. None: the value."""
    from src.qa_gen.agentic.expected_facts import cut_at_placeholder

    f = next((x for x in cx.facts if x.id == (a.fact or "").strip()), None) if a.fact else None
    if f is not None and f.kind == "label" and isinstance(f.value, str):
        return f.value.lower()
    want = cut_at_placeholder(_expected_str(a.expected)) if a.expected not in (None, "") else ""
    mm = _CITE_PARTS.match((a.ref or "").strip().strip("[]`").strip()) if a.source == "kb" else None
    lines = cx.repo.lines(mm.group("path")) if mm and want else None
    if not lines:
        return None
    s, e = int(mm.group("a")), min(int(mm.group("b") or mm.group("a")), len(lines))
    return next((x for x in (_attribute_holding(lines[n - 1], want) for n in range(s, e + 1)) if x), None)


def _setting_text(d: Dict[str, Any], what: str) -> str:
    if _off(d):
        why = "no default: off unless set in the admin" if d.get("default") is None else f"default {d['default']!r}"
        return (f"Admin setting {d['setting']} is set so that {what} is used ({why}); the store under test must have it "
                "(added by code)")
    return (f"Admin setting {d['setting']} = {d['default']} (the default, {d.get('code') or 'etc/config.xml'}); the live "
            "store may have changed it")


def _add_setting_preconditions(case: TestCase, cx: _Ctx, fixed: Any) -> None:
    """Preconditions for the admin settings that decide a target or page the case uses (map `config_dependent` /
    `pages_behind_a_setting`, and setting facts of its targets): the case then states what it depends on."""
    tids = _case_target_ids(case, cx)
    paths = [_path_of(s.url or s.data or "") for s in case.steps if (s.action or "") == "goto" and (s.url or s.data)]
    paths += [_path_of(cx.idx.targets[t].page) for t in tids]
    wanted: List[Tuple[Dict[str, Any], str]] = []
    for tid in tids:
        wanted += [(d, tid) for d in cx.idx.settings.get(tid, []) if _off(d)]  # on-by-default ones: _check_case notes them
    for path in dict.fromkeys(paths):
        wanted += [(d, f"page {path}") for d in cx.idx.page_settings.get(path, [])]
    for f in cx.facts:
        if f.kind == "setting" and f.setting_path and set(f.target_ids) & set(tids) and f.subtype in (None, "read"):
            wanted.append(({"setting": f.setting_path, "default": f.default, "code": f.default_cite},
                           ", ".join(sorted(set(f.target_ids) & set(tids)))))
    for d, what in wanted:
        if not d.get("setting") or _mentions_setting(case, d["setting"]):
            continue
        case.preconditions.append(_setting_text(d, what))
        case.review["environment_dependent"] = True
        fixed("setting_precondition_added", "case", f"{what} depends on admin setting {d['setting']}")


def _message_fact_of(a: Assertion, field_id: str, cx: "_Ctx") -> Any:
    """The validation / message fact an assertion on a field expects: the fact it names, else a validation fact of that
    field whose text is the expected value. None when the expected value is not a message."""
    facts = list(cx.facts or [])
    named = next((f for f in facts if a.fact and f.id == a.fact), None)
    if named is not None:
        return named if named.kind in ("validation", "message") else None
    want = _expected_str(a.expected).strip().lower()
    return next((f for f in facts if f.kind == "validation" and field_id in (f.target_ids or [])
                 and (f.text or "").strip().lower() == want), None)


def _autofix_case(case: TestCase, cx: _Ctx, out: Dict[str, List[Any]]) -> None:
    """Repairs of one case; each is recorded as a warning `auto_fixed:<code>` (problems only for an unusable fact)."""
    from src.qa_gen.agentic.obligations import infer_covers

    def fixed(code: str, item: str, detail: str) -> None:
        out["warnings"].append(_problem(case, f"auto_fixed:{code}", item, detail))

    req_ids: List[str] = []
    for r in case.requirement_ids:
        hits = [x for x in cx.req if _req_key(x) is not None and _req_key(x) == _req_key(r)]
        if r not in cx.req and len(hits) == 1:
            fixed("requirement_id", "case", f"{r} -> {hits[0]}")
            r = hits[0]
        req_ids.append(r)
    case.requirement_ids = list(dict.fromkeys(req_ids))
    t = _norm_word(case.type)
    if t not in CASE_TYPES and t in TYPE_ALIASES:
        fixed("alias", "case", f"type {case.type!r} -> {TYPE_ALIASES[t]!r}")
        case.type = TYPE_ALIASES[t]

    steps: List[Step] = []
    for i, st in enumerate(case.steps):
        item, act = f"step {i + 1}", _norm_word(st.action)
        if act in DROPPED_ACTIONS:
            fixed("step_dropped", item, f"{st.action!r}: Playwright scrolls to an element by itself")
            continue
        if act in ACTION_ALIASES:
            fixed("alias", item, f"action {st.action!r} -> {ACTION_ALIASES[act]!r}")
            st.action = act = ACTION_ALIASES[act]
        elif act == "submit" and (st.target or st.locator):
            fixed("alias", item, "action 'submit' -> 'click' on its target")
            st.action = act = "click"
        if act in {"wait", "sleep", "pause"} or (act == "wait_for" and st.data and DURATION.match(str(st.data))):
            own = _data_target(st.target or st.locator, cx)
            tid = own.id if own is not None else _next_target(case, i, cx)
            if tid:
                fixed("fixed_wait", item, f"fixed wait {st.data or st.action!r} -> wait_for {tid}")
                steps.append(Step(action="wait_for", target=tid))
                continue
        if st.note and FIXED_WAIT.search(st.note) and act not in {"wait", "sleep", "pause"}:
            fixed("fixed_wait", item, f"note {st.note!r} dropped: Playwright waits for the element itself")
            st.note = None
        if act == "goto" and not (st.url or st.data or st.target):
            tid = _next_target(case, i, cx)
            page = cx.idx.targets[tid].page if tid else ""
            if page and "{" not in page:
                fixed("goto_url", item, f"goto without url -> {page} (the page of {tid})")
                st.url = page
        steps.append(st)
    case.steps = steps

    ids: set = set()
    for n, a in enumerate(case.assertions, 1):  # the same numbering as _check_case, so repairs name the right item
        a.id = a.id if a.id and a.id not in ids else f"A{n}" if f"A{n}" not in ids else f"A{n}-{len(ids)}"
        ids.add(a.id)
        k = _norm_word(a.kind)
        if k not in ASSERTION_KINDS and k in KIND_ALIASES:
            fixed("alias", a.id, f"kind {a.kind!r} -> {KIND_ALIASES[k]!r}")
            a.kind = KIND_ALIASES[k]
        src = _norm_word(a.source)
        if src not in {"task", "kb"} and _CITE_PARTS.match((a.ref or "").strip().strip("[]`").strip()):
            fixed("source", a.id, f"source {a.source!r} -> 'kb' (the ref is a code citation)")
            a.source = "kb"
        if a.fact:
            problem = _fill_fact(a, case, cx)
            if problem:
                out["problems"].append(_problem(case, "fact_invalid", a.id, problem))
            else:
                fixed("fact_filled", a.id, f"{a.fact}: {a.source} {a.ref} expected {a.expected!r}")
        t = _data_target(a.target, cx)
        if t is not None and t.kind == "field" and a.kind in TEXT_ON_ELEMENT_KINDS:
            attr = _field_text_attribute(a, cx)
            if attr in NAME_ATTRIBUTES:  # the hint or title of the input, not what is typed in it
                fixed("field_text_to_attribute", a.id, f"{a.kind} on input {t.id} reads no text; the literal is its "
                                                        f"{attr}: kind -> 'attribute' [{attr}]")
                a.kind, a.attribute = "attribute", attr
            elif attr in {"label", "aria-labelledby"}:
                fixed("field_text_to_accessible_name", a.id, f"{a.kind} on input {t.id} reads no text; the literal is its "
                                                              f"{attr}: kind -> 'accessible_name'")
                a.kind = "accessible_name"
            else:
                # a message about the field (its validation error) is in its own element when stage 2 found one: read it
                # there; the field's value is what was typed (seen live: "expected 'Please enter a valid email address',
                # actual 'invalid-email'" reported as an app bug)
                msg = next((x for x in cx.idx.targets.values() if x.kind == "message" and x.for_target == t.id), None)
                if msg is not None:
                    fixed("field_text_to_message", a.id, f"{a.kind} on input {t.id} reads no text; its message is "
                                                          f"{msg.id}: target -> {msg.id}")
                    a.target, a.locator = msg.id, msg.locator
                else:
                    fixed("field_text_to_value", a.id, f"{a.kind} on input {t.id} reads no text: kind -> 'value'")
                    a.kind = "value"
        elif t is not None and t.kind == "field" and a.kind in ("value", "attribute") and a.expected not in (None, ""):
            # a validation message checked as the field's value (or an attribute of it): the validator writes the
            # message in its own element next to the field, the value is what was typed (seen live, run after run: the
            # empty-form case expected the input's value to be "This is a required field." and failed as an app bug)
            msg_fact = _message_fact_of(a, t.id, cx)
            if msg_fact is not None:
                msg = next((x for x in cx.idx.targets.values() if x.kind == "message" and x.for_target == t.id), None)
                if msg is not None:
                    fixed("field_message_to_message_target", a.id,
                          f"{a.kind} on input {t.id} expects the message {msg_fact.text!r} ({msg_fact.id}), which the "
                          f"validator writes in {msg.id}: kind -> 'text_contains', target -> {msg.id}")
                    a.kind, a.attribute, a.target, a.locator = "text_contains", None, msg.id, msg.locator
                else:
                    out["problems"].append(_problem(
                        case, "message_read_as_value", a.id,
                        f"{a.kind} on input {t.id} expects the message {msg_fact.text!r} ({msg_fact.id}), but a field's "
                        "value is what was typed, never its validation message: check the message's own element "
                        "(text_contains on the element the validator writes next to the field)"))

    if cx.obligations:
        known = {o.id for o in cx.obligations}
        bad = [x for x in case.covers if x not in known]
        if bad:
            fixed("unknown_covers_dropped", "case", f"covers {bad} are not planned obligations")
            case.covers = [x for x in case.covers if x in known]
        if not case.requirement_ids and case.covers:
            reqs = sorted({o.requirement_id for o in cx.obligations if o.id in case.covers})
            if reqs:
                fixed("requirement_id", "case", f"requirement ids {reqs} from the obligations it covers")
                case.requirement_ids = reqs
    if not case.requirement_ids:
        reqs = sorted({r for tid in _case_target_ids(case, cx) for r in cx.idx.targets[tid].requirement_ids if r in cx.req})
        if len(reqs) == 1:
            fixed("requirement_id", "case", f"requirement id {reqs[0]} from the targets it uses")
            case.requirement_ids = reqs
    if cx.obligations and not case.covers:
        inferred = infer_covers(case, cx.obligations)
        if inferred:
            fixed("covers_inferred", "case", f"covers {inferred}")
            case.covers = inferred
    _add_setting_preconditions(case, cx, fixed)

    # Auto-clear writes_data when every step is read-only and no step targets a mutating path.
    # Filling a search box and pressing Enter is a GET request — it does not persist server data.
    _MUTATING_PATHS_RE = re.compile(
        r"/(?:cart|checkout|order|account|wishlist|compare|review|newsletter|contact|login|register|logout)",
        re.I,
    )
    _READ_ONLY_ACTIONS_SET = {"fill", "press", "click", "goto", "wait_for", "hover", "drag", "go_back", "reload"}
    if case.writes_data:
        _all_read_only = all((s.action or "goto") in _READ_ONLY_ACTIONS_SET for s in case.steps)
        _has_mutating_url = any(
            _MUTATING_PATHS_RE.search(s.url or "") or _MUTATING_PATHS_RE.search(str(s.data or ""))
            for s in case.steps
        )
        if _all_read_only and not _has_mutating_url:
            case.writes_data = False
            fixed("writes_data_cleared",
                  "case",
                  "writes_data was true but every step is read-only (no mutating URL); "
                  "auto-cleared to false so the case is not blocked at execution")


def autofix_cases(cs: CaseSet, brief: ContextBrief, m: UiMap, repo: RepoAtCommit, ledger: Optional[EvidenceLedger],
                  test_data: Optional[Dict[str, Any]] = None, facts: Optional[Sequence[Any]] = None,
                  obligations: Optional[Sequence[Any]] = None) -> Dict[str, List[Dict[str, Any]]]:
    """Repair the cases in place (see `_autofix_case`); returns {warnings: auto_fixed:<code> entries, problems}.
    `validate_cases(..., autofix=True)` runs this first and keeps its entries in `cs.validation`."""
    cx = _Ctx(brief, m, repo, ledger, test_data or {}, facts, obligations, autofix=True)
    out: Dict[str, List[Any]] = {"problems": [], "warnings": []}
    for case in cs.cases:
        _autofix_case(case, cx, out)
    return out


# ----------------------------------------------------------------------------------------------------------------------
# the set
# ----------------------------------------------------------------------------------------------------------------------
def _obligation_detail(o: Any) -> str:
    bits = [f"{o.level} {o.type} obligation {o.id} not covered: {o.title}"]
    if o.target_ids:
        bits.append(f"targets {o.target_ids}")
    if o.fact_ids:
        bits.append(f"facts {o.fact_ids}")
    if o.data:
        bits.append(f"data {o.data}")
    if o.hints:
        bits.append("hints: " + "; ".join(o.hints[:4]))
    return ". ".join(bits) + (f". Write a case with \"covers\": [\"{o.id}\"], or add the not_covered entry "
                              f"{{\"requirement_id\": \"{o.requirement_id}\", \"obligation_id\": \"{o.id}\", "
                              f"\"reason\": \"{o.id}: <why it cannot be tested on the site>\"}}")


def fresh_case_id(base: str, taken: Any) -> str:
    """`<base>-2`, `<base>-3` ...: the first suffix no case in `taken` uses."""
    k = 2
    while f"{base}-{k}" in taken:
        k += 1
    return f"{base}-{k}"


def unique_case_ids(cases: Sequence[Any]) -> List[Tuple[str, str]]:
    """Rename repeated case ids in place (the second `C3` becomes `C3-2`, never an id another case has) and return the
    (old, new) pairs. The designer runs this on its own output too, so the gates, the revision request and the merge of a
    targeted revision all use the same ids."""
    taken = {c.id for c in cases}
    seen: set = set()
    renamed: List[Tuple[str, str]] = []
    for c in cases:
        if c.id in seen:
            new = fresh_case_id(c.id, taken)
            renamed.append((c.id, new))
            c.id = new
            taken.add(new)
        seen.add(c.id)
    return renamed


WHOLE_MARKS = {"*", "all", "whole", "requirement"}  # an obligation_id that means the whole requirement (obligations._WHOLE)


def not_covered_obligation(n: Any) -> Optional[str]:
    """The test obligation a `not_covered` entry explains: its `obligation_id`, else an obligation id of its requirement
    named in the reason (`<requirement>.<kind>.<n>`, the same test obligations._explained uses); None for an entry about
    the whole requirement."""
    get = n.get if isinstance(n, dict) else (lambda k, d=None: getattr(n, k, d))
    oid = str(get("obligation_id") or "").strip()
    if oid.lower() in WHOLE_MARKS:
        return None
    if oid:
        return oid
    rid = str(get("requirement_id") or "").strip()
    m = re.search(r"(?<![\w.])" + re.escape(rid) + r"\.\w+\.\d+\b", str(get("reason") or "")) if rid else None
    return m.group(0) if m else None


def not_covered_key(n: Any) -> Tuple[str, Optional[str]]:
    """(requirement id, obligation id or None): what one `not_covered` entry is about."""
    rid = str((n.get("requirement_id") if isinstance(n, dict) else getattr(n, "requirement_id", "")) or "").strip()
    return rid, not_covered_obligation(n)


def whole_requirement_reasons(not_covered: Sequence[Any]) -> set:
    """Requirement ids with a `not_covered` entry for the WHOLE requirement (not for one of its obligations)."""
    return {rid for rid, oid in map(not_covered_key, not_covered or []) if oid is None}


def not_covered_entries(not_covered: Sequence[Any]) -> List[Dict[str, Any]]:
    """The entries as dicts that carry `obligation_id` (None for a whole-requirement entry): what check_coverage gets."""
    out = []
    for n in not_covered or []:
        d = dict(n) if isinstance(n, dict) else n.model_dump()
        whole = str(d.get("obligation_id") or "").strip().lower() in WHOLE_MARKS
        d["obligation_id"] = "*" if whole else not_covered_obligation(n)  # '*': check_coverage reads it as the whole requirement
        out.append(d)
    return out


def _judge_key(x: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    oid = str(x.get("obligation_id") or "").strip()
    return str(x.get("requirement_id") or "").strip(), (None if not oid or oid.lower() in WHOLE_MARKS else oid)


def without_rejected(entries: Sequence[Dict[str, Any]], judge: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The `not_covered` entries (dicts of `not_covered_entries`) minus the ones the judge did not accept: a rejected
    reason explains nothing. The judge answers per (requirement, obligation) entry; an answer without an obligation_id
    for a requirement withdraws all its entries that the judge did not accept explicitly."""
    judge = judge or {}
    answers = [x for x in judge.get("not_covered") or [] if isinstance(x, dict)]
    rejected = {_judge_key(x) for x in answers if not x.get("accept", True)}
    accepted = {_judge_key(x) for x in answers if x.get("accept", True)}
    answered = {k[0] for k in rejected | accepted}
    rejected |= {(str(r), None) for r in judge.get("not_covered_rejected") or [] if str(r) not in answered}
    out = []
    for e in entries:
        key = _judge_key(e)
        if key in rejected or ((key[0], None) in rejected and key not in accepted):
            continue
        out.append(e)
    return out


def _check_obligations(cs: CaseSet, cx: _Ctx, out: Dict[str, List[Any]], judge: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Coverage of the planned obligations: a `must` one with no case and no reason is a set-level problem (case ''),
    a `should` one a warning; a covers id that is not planned is a warning on its case. The `not_covered` entries the
    judge did not accept (`judge`: its last answer) explain nothing."""
    from src.qa_gen.agentic.obligations import check_coverage

    res = check_coverage(cs.cases, cx.obligations, without_rejected(not_covered_entries(cs.not_covered), judge))
    by_id = {o.id: o for o in cx.obligations}
    must, should = [], []
    for p in res["problems"]:
        if p["code"] == "unknown_obligation":
            out["warnings"].append(p)
            continue
        o = by_id.get(p["item"])
        must.append(p["item"])
        out["problems"].append({**p, "case": "", "detail": _obligation_detail(o) if o else p["detail"]})
    for w in res["warnings"]:
        if w["code"] == "obligation_not_covered":
            should.append(w["item"])
            o = by_id.get(w["item"])
            w = {**w, "case": "", "detail": _obligation_detail(o) if o else w["detail"]}
        out["warnings"].append(w)
    return {"planned": len(cx.obligations), "must": sum(1 for o in cx.obligations if o.level == "must"),
            "covered": {k: v for k, v in res["covered"].items() if v}, "explained": res["explained"],
            "inferred": res["inferred"], "not_covered_must": must, "not_covered_should": should}


_TOKEN = re.compile(r"[\w?&#=:./-]{2,40}")


def _gap_norm(v: Any) -> str:
    return str(v or "").strip().lower().lstrip("?&#")


def _contains_text(hay: str, phrase: str) -> bool:
    if not phrase:
        return False
    if not re.fullmatch(r"[\w\s]+", phrase):
        return phrase in hay
    pattern = re.escape(phrase).replace(r"\ ", r"\s+")
    return re.search(rf"(?<!\w){pattern}(?!\w)", hay) is not None


# Clauses of a requirement: each outcome it names needs a check of its own. Concepts are generic UI outcomes.
_CLAUSE_SPLIT = re.compile(r"\s*(?:,\s*(?:and\s+)?|;|\bwhile\b|\bwhereas\b|\band\s+(?=(?:it|they|the|its|then|also|displays?|shows?|hides?|marks?|opens?|closes?)\b)|\bthen\b)\s*", re.I)
_CONCEPTS = (
    # (name, words in the requirement clause, words an assertion's expected value or attribute must hold)
    ("active", r"\b(?:marks?|marked|active|selected|highlight\w*|current|expanded|checked)\b",
     r"active|selected|current|expanded|checked|highlight|aria-|open|[-+]"),
    ("hidden", r"\b(?:hid(?:e|es|ing|den)|clos(?:e|es|ed|ing)|collaps\w+|disappear\w*|remov\w+|dismiss\w*|not\s+(?:shown|displayed|visible))\b",
     r"hid|clos|collaps|disappear|remov|dismiss|not visible|not shown|not displayed"),
    ("shown", r"\b(?:display(?:s|ed|ing)?|shows?|shown|showing|appears?|reveal\w*|opens?|visible)\b",
     r"display|show|shown|appear|reveal|open|visible|text|heading|contain"),
)
_OTHER = re.compile(r"\b(?:previous|prior|other|another|earlier|last|first)\b", re.I)
_QUOTED_TASK_VALUE = re.compile(r"""(?<!\w)"([^"\n]{2,100})"|(?<!\w)'([^'\n]{2,100})'|“([^”\n]{2,100})”|‘([^’\n]{2,100})’""")
_COUNT_ENTITY = re.compile(
    r"\b(?:products?|items?|entries|records?|users?|accounts?|customers?|orders?|articles?|categories|brands?|"
    r"cards?|slides?|links?|images?|options?|results?|sections?|controls?|rows?)\b", re.I)
_ONES = r"one|two|three|four|five|six|seven|eight|nine"
_TENS = r"twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety"
_COUNT_NUMBER = re.compile(
    r"\b(?P<number>\d{1,4}|zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|" + _TENS + r"(?:[- ](?:" + _ONES + r"))?)"
    r"\s+(?:of\s+)?(?P<entity>" + _COUNT_ENTITY.pattern + r")\b", re.I)
_NUMBER_WORDS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20,
    "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_CHANGE_VERB = re.compile(r"\b(?:chang\w*|updat\w*|switch\w*|toggl\w*|increas\w*|decreas\w*|"
                          r"increment\w*|decrement\w*|refresh\w*|reflect\w*)\b", re.I)
_CHANGE_SUBJECT_STOP = {
    "a", "an", "the", "and", "or", "to", "of", "for", "from", "with", "without", "when", "after", "before",
    "if", "then", "is", "are", "be", "it", "they", "this", "that", "user", "click", "clicking", "select",
    "selecting", "different", "new", "should", "will", "can", "does", "do", "control", "button", "option",
    "value", "state",
}
_ROUTE_OUTCOME = re.compile(r"\b(?:destination|destinations|new tab|correct page|product page|external link|"
                            r"external links|redirect|redirects|url|route)\b", re.I)
_NAV_VERB = re.compile(r"\b(?:navigate|navigates|open|opens|go|goes|redirect|redirects|link|links)\b", re.I)
_POST_WRITE_ACTIONS = {"submit", "subscribe", "save", "send", "register", "order", "cart", "update", "join",
                       "wishlist", "compare", "purchase", "checkout", "delete", "remove"}
_WEAK_TARGET_WORDS = {"a", "an", "the", "button", "link", "field", "form", "control", "click", "on", "to", "of"}


def _assertion_hay(a: Assertion) -> str:
    return " ".join(str(x or "") for x in (a.kind, "not" if a.negate else "",
                                           _expected_str(a.expected) if a.expected is not None else "", a.attribute)).lower()


def _requirement_text(r: Any) -> str:
    page_should = getattr(r, "page_should", None)
    if isinstance(page_should, dict):
        should_contain = page_should.get("contain") or []
        should_do = page_should.get("do") or []
    else:
        should_contain = getattr(page_should, "contain", []) or []
        should_do = getattr(page_should, "do", []) or []
    return " ".join(str(v) for v in (
        getattr(r, "text", ""), getattr(r, "task_quote", ""), *should_contain, *should_do
    ) if v)


def _as_count(value: Any) -> Optional[int]:
    text = _expected_str(value).strip().lower()
    if text.isdigit():
        return int(text)
    parts = text.replace("-", " ").split()
    if len(parts) == 2 and parts[0] in _NUMBER_WORDS and parts[1] in _NUMBER_WORDS:
        return _NUMBER_WORDS[parts[0]] + _NUMBER_WORDS[parts[1]]
    return _NUMBER_WORDS.get(text)


def _explicit_counts(text: str) -> List[Tuple[int, str, str]]:
    out = []
    for match in _COUNT_NUMBER.finditer(text):
        word = match.group("number").lower()
        number = _as_count(word)
        if number is None:
            continue
        prefix = text[max(0, match.start() - 24):match.start()].lower()
        op = "gte" if re.search(r"\b(?:at least|minimum of?)\s*$", prefix) else (
            "lte" if re.search(r"\b(?:at most|up to|maximum of?)\s*$", prefix) else "eq")
        entity = re.sub(r"s$", "", match.group("entity").lower())
        item = (number, entity, op)
        if item not in out:
            out.append(item)
    return out


def _number_written(text: str, expected: int) -> bool:
    return any(_as_count(match.group("number")) == expected for match in _COUNT_NUMBER.finditer(text))


def _assertion_text(a: Assertion) -> str:
    return " ".join(str(x or "") for x in (
        a.target, a.locator, a.attribute, a.says,
        _expected_str(a.expected) if a.expected is not None else "",
    )).lower()


def _change_subjects(text: str) -> set[str]:
    subjects: set[str] = set()
    for match in _CHANGE_VERB.finditer(text):
        before = text[max(0, match.start() - 64):match.start()]
        after = text[match.end():match.end() + 64].split(",", 1)[0].split(";", 1)[0]
        tokens = re.findall(r"[a-z0-9]+", before.lower())[-4:] + re.findall(r"[a-z0-9]+", after.lower())[:5]
        subjects.update(token.rstrip("s") for token in tokens if len(token) > 2 and token not in _CHANGE_SUBJECT_STOP)
    return subjects


def _matches_entity(assertion: Assertion, entity: str) -> bool:
    hay = _assertion_text(assertion)
    return bool(re.search(rf"\b{re.escape(entity)}s?\b", hay))


def _task_literal_gaps(r: Any, cases: Sequence[TestCase], reasons: str) -> List[Dict[str, Any]]:
    quote = str(getattr(r, "task_quote", "") or "")
    if not quote:
        return []
    assertion_text = " ".join(" ".join(str(x or "") for x in (
        _expected_str(a.expected) if a.expected is not None else "", a.attribute, a.locator
    )).lower() for c in cases for a in c.assertions)
    interaction_text = " ".join(str(step.target or step.locator or "").lower() for c in cases for step in c.steps
                                if step.action in {"click", "select", "check", "uncheck"})
    out = []
    for match in _QUOTED_TASK_VALUE.finditer(quote):
        value = next((group for group in match.groups() if group is not None), "").strip()
        normalized = value.lower()
        if (not value or _contains_text(assertion_text, normalized) or _contains_text(interaction_text, normalized)
                or _contains_text(reasons, normalized)):
            continue
        out.append({
            "requirement_id": r.id, "code": "task_literal_unchecked", "value": value,
            "detail": f"{r.id} explicitly names {value!r} in the task, but no assertion of "
                      f"{', '.join(c.id for c in cases)} checks that value; add an assertion for it or explain in "
                      "`not_covered` why it cannot be checked",
        })
    return out


def _count_gaps(r: Any, cases: Sequence[TestCase], reasons: str) -> List[Dict[str, Any]]:
    out = []
    for expected, entity, op in _explicit_counts(_requirement_text(r)):
        if _contains_text(reasons, f"{expected} {entity}"):
            continue
        assertions = [a for c in cases for a in c.assertions if a.kind == "count" and not a.negate
                      and (_matches_entity(a, entity) or sum(x.kind == "count" for c0 in cases for x in c0.assertions) == 1)]
        if not assertions:
            out.append({
                "requirement_id": r.id, "code": "task_count_unchecked", "value": f"{expected} {entity}",
                "detail": f"{r.id} specifies {expected} {entity}, but no count assertion checks that quantity",
            })
            continue
        correct = [a for a in assertions if _as_count(a.expected) == expected
                   and (a.count_op or "eq").lower() == op]
        if not correct:
            got = [f"{a.count_op or 'eq'} {_expected_str(a.expected)}" for a in assertions]
            out.append({
                "requirement_id": r.id, "code": "task_count_mismatch", "value": f"{expected} {entity}",
                "detail": f"{r.id} specifies {op} {expected} {entity}, but its count assertion(s) expect "
                          f"{', '.join(got)}",
            })
    return out


def _navigation_gap(r: Any, cases: Sequence[TestCase], reasons: str) -> Optional[Dict[str, Any]]:
    text = _requirement_text(r)
    if re.search(r"\bdestinations?\b", reasons):
        return None
    if not _NAV_VERB.search(text) or not _ROUTE_OUTCOME.search(text):
        return None
    if re.search(r"\b(?:slides?|carousel|between tabs)\b", text, re.I) and not re.search(
            r"\b(?:product page|correct page|destination|new tab|external link|url|route)\b", text, re.I):
        return None
    valid = False
    for case in cases:
        clicks = [i for i, step in enumerate(case.steps, 1) if step.action == "click"]
        if not clicks:
            continue
        for assertion in case.assertions:
            if assertion.kind != "url_contains" or assertion.negate or not assertion.expected:
                continue
            expected = _expected_str(assertion.expected).strip().strip("/")
            if not expected or expected == "/":
                continue
            after = assertion.after_step or len(case.steps)
            if any(after >= i for i in clicks):
                valid = True
                break
        if valid:
            break
    if valid:
        return None
    return {
        "requirement_id": r.id, "code": "navigation_destination_unchecked", "value": "destination",
        "detail": f"{r.id} requires navigation to a destination, but no case checks a non-root URL after clicking a link; "
                  "assert the destination URL after the click, not only that the link is visible or enabled",
    }


def _changed_state_gap(r: Any, cases: Sequence[TestCase], reasons: str) -> Optional[Dict[str, Any]]:
    text = _requirement_text(r)
    if any(_contains_text(reasons, phrase) for phrase in ("changed state", "preview", "state change")):
        return None
    if not _CHANGE_VERB.search(text):
        return None
    # A presence check can pass even when an interaction leaves the relevant value unchanged.
    state_kinds = {"attribute", "value", "text_contains", "text_equals", "url_contains", "count"}
    for case in cases:
        actions = [i for i, step in enumerate(case.steps, 1) if step.action in {"click", "select", "fill", "check", "uncheck"}]
        if not actions:
            continue
        for assertion in case.assertions:
            if assertion.kind not in state_kinds or assertion.negate:
                continue
            after = assertion.after_step or len(case.steps)
            if not any(after >= i for i in actions):
                continue
            hay = _assertion_text(assertion)
            subjects = _change_subjects(text)
            if not subjects or any(re.search(rf"\b{re.escape(s.lower())}\b", hay) for s in subjects):
                return None
    return {
        "requirement_id": r.id, "code": "changed_state_unchecked", "value": "changed state",
        "detail": f"{r.id} says an interaction changes or updates state, but no post-action value/text/attribute assertion "
                  "checks the changed subject; visibility of the control or page alone does not prove a change",
    }


def _end_state_order_gap(r: Any, cases: Sequence[TestCase], reasons: str) -> Optional[Dict[str, Any]]:
    text = _requirement_text(r)
    if any(_contains_text(reasons, phrase) for phrase in ("end state", "end-state", "carousel")):
        return None
    if not re.search(r"\b(?:disabled|enabled)\b", text, re.I) or not re.search(
            r"\b(?:ends?|start|beginning|appropriate ends?)\b", text, re.I):
        return None
    direction = re.compile(r"\b(next|forward|right|previous|prev|back|left)\b", re.I)
    if re.search(r"\b(?:next|forward|right)\b", text, re.I) and re.search(
            r"\b(?:previous|prev|back|left)\b", text, re.I):
        found = {
            "previous" if (match := direction.search(str(a.target or a.locator or "")))
            and match.group(1).lower() in {"previous", "prev", "back", "left"} else "next"
            for case in cases for a in case.assertions if a.kind in {"disabled", "enabled"}
            and direction.search(str(a.target or a.locator or ""))
        }
        if found != {"next", "previous"}:
            return {
                "requirement_id": r.id, "code": "end_state_unchecked", "value": "both ends",
                "detail": f"{r.id} requires the controls at both ends to be checked, but cases assert only "
                          f"{', '.join(sorted(found)) or 'neither'} direction; add a disabled/enabled check for each end",
            }
    for case in cases:
        for assertion in case.assertions:
            if assertion.kind not in {"disabled", "enabled"}:
                continue
            target = str(assertion.target or assertion.locator or "").lower()
            match = direction.search(target)
            if not match:
                continue
            expected_direction = "previous" if match.group(1).lower() in {"previous", "prev", "back", "left"} else "next"
            after = assertion.after_step or len(case.steps)
            interactions = [s for i, s in enumerate(case.steps, 1) if i <= after and s.action == "click"
                            and direction.search(str(s.target or s.locator or ""))]
            if not interactions:
                continue
            last_direction = direction.search(str(interactions[-1].target or interactions[-1].locator or ""))
            actual_direction = ("previous" if last_direction and last_direction.group(1).lower() in {"previous", "prev", "back", "left"}
                                else "next")
            if actual_direction != expected_direction and assertion.kind == "disabled":
                return {
                    "requirement_id": r.id, "code": "end_state_order_unchecked", "value": expected_direction,
                    "detail": f"{case.id} checks the {expected_direction} control as disabled after interacting with the "
                              f"{actual_direction} control; assert the end state immediately after reaching that end",
                }
    return None


def _post_form_submission(case: TestCase, cx: "_Ctx") -> bool:
    inventory = (cx.m.validation or {}).get("live", {}).get("inventory") or {}
    items = [item for page_items in inventory.values() if isinstance(page_items, list) for item in page_items
             if isinstance(item, dict)]
    for step in case.steps:
        if step.action != "click":
            continue
        target_words = set(re.findall(r"[a-z0-9]+", str(step.target or step.locator or "").lower())) - _WEAK_TARGET_WORDS
        if not target_words:
            continue
        if target_words.intersection(_POST_WRITE_ACTIONS):
            return True
        for item in items:
            form = item.get("form")
            if not isinstance(form, dict) or str(form.get("method") or "").lower() != "post":
                continue
            item_words = set(re.findall(r"[a-z0-9]+", " ".join(str(item.get(k) or "") for k in ("name", "text")).lower()))
            if item.get("role") != "button" or not target_words.intersection(item_words):
                continue
            if target_words.intersection(_POST_WRITE_ACTIONS) or item_words.intersection(_POST_WRITE_ACTIONS):
                return True
    return False


def clause_gaps(r: Any, cases: Sequence[TestCase], reasons: str) -> List[Dict[str, Any]]:
    """Outcomes of a requirement's clauses that no assertion of its cases checks: `marks it as active` (an assertion about
    the active / selected / expanded state), `displays its content` (something shown), `hides the previous content` (a
    hidden / negated-visible check, and when the clause says previous / other / another, a case that clicks two different
    elements first). A `not_covered` reason of the requirement that names the concept explains it."""
    gaps: List[Dict[str, Any]] = []
    text = f"{r.text} {r.task_quote or ''}"
    seen = set()
    asserts = [(c, a) for c in cases for a in c.assertions]
    for clause in (c.strip() for c in _CLAUSE_SPLIT.split(text) if c and c.strip()):
        for name, rx, holds in _CONCEPTS:
            if not re.search(rx, clause, re.I) or (name, clause) in seen:
                continue
            seen.add((name, clause))
            two_elements = bool(_OTHER.search(clause)) and name == "hidden"
            ok = False
            for c, a in asserts:
                hay = _assertion_hay(a)
                if name == "hidden":
                    good = (a.kind == "hidden" or (a.negate and a.kind in {"visible", "text_contains"}) or
                            (a.kind in {"attribute", "value", "text_contains", "text_equals"} and re.search(holds, hay)))
                elif name == "shown":
                    good = (a.kind in {"visible", "text_contains", "text_equals", "count"} and not a.negate) or re.search(holds, hay)
                else:
                    good = (a.kind in {"attribute", "value", "text_contains", "text_equals"} and not a.negate
                            and re.search(holds, hay))
                if not good:
                    continue
                if two_elements:  # the previous one hidden needs a second element clicked in the case
                    clicks = {(s.target or s.locator or "").strip().lower() for s in c.steps if s.action == "click"}
                    if len([x for x in clicks if x]) < 2:
                        continue
                ok = True
                break
            if ok or name in reasons or (two_elements and re.search(r"only one|one tab|single|several|multiple|second|more than one", reasons)):
                continue
            how = {"active": "an assertion of the active / selected / expanded state (aria-selected, aria-expanded, an icon or "
                             "text that changes), not only that something is visible",
                   "hidden": "a hidden check" + (" in a case that first clicks two different elements (open one, then the other), "
                                                 "so the previous one can be seen to close" if two_elements else ""),
                   "shown": "an assertion that it is shown"}[name]
            gaps.append({"requirement_id": r.id, "code": "clause_unchecked", "value": name,
                         "detail": f"{r.id} says {clause!r}, but no case of {', '.join(c.id for c in cases)} checks it: add "
                                   f"{how}; or say in `not_covered` why this page cannot show it (for example: it has only "
                                   "one such element)"})
    return gaps


def requirement_gaps(cs: CaseSet, cx: "_Ctx") -> List[Dict[str, Any]]:
    """What a requirement's cases leave unchecked, found by code (the judge missed both in live runs, also with thinking on):

    * `page_should_unchecked`: a `page_should.contain` value that the requirement's own words name (one token, such as
      `active` or `?char=`) and that no assertion of its cases holds in its expected value, attribute or locator (a check
      that only *says* it does not count);
    * `filter_results_unchecked`: a case covers an obligation whose fact is a list filter (`url_param`/`filter`), and no
      case of it checks the listed items (`each_text_matches`, or an assertion naming that fact): the URL alone proves only
      that the link was followed, not that the list was narrowed.

    A gap does not itself invalidate a case, but it keeps the set from being marked complete: it is a revision instruction
    for the designer, and the report marks the requirement only partly verified. Explicit task counts, quoted literals,
    destination checks, state changes and end-state order are checked here too. A `not_covered` entry whose reason names
    the limitation can explain a gap."""
    gaps: List[Dict[str, Any]] = []
    facts = {f.id: f for f in cx.facts}
    for r in cx.brief.requirements:
        if r.status == "unclear":
            from src.qa_gen.agentic.obligations import task_specifies_behavior
            if not task_specifies_behavior(r):
                continue
        cases = [c for c in cs.cases if r.id in c.requirement_ids and not c.needs_clarification]
        if not cases:
            continue  # requirement coverage reports it
        reasons = " ".join(_gap_norm(n.reason) for n in cs.not_covered if n.requirement_id == r.id)
        gaps.extend(_task_literal_gaps(r, cases, reasons))
        gaps.extend(_count_gaps(r, cases, reasons))
        for gap in (_navigation_gap(r, cases, reasons), _changed_state_gap(r, cases, reasons),
                    _end_state_order_gap(r, cases, reasons)):
            if gap:
                gaps.append(gap)
        outcome_text = _requirement_text(r).lower()
        if re.search(r"\bimages?\s+(?:must\s+)?load\b|\bimage loading\b", outcome_text) and not re.search(
                r"\bimage load\b", reasons):
            gaps.append({"requirement_id": r.id, "code": "image_load_unchecked", "value": "image load",
                         "detail": f"{r.id} requires images to load, but visibility only proves an image element exists; "
                                   "the runner has no image-load assertion, so explain the limitation in `not_covered` "
                                   "instead of treating visibility as proof"})
        if re.search(r"\bconsole\b.{0,50}\b(?:errors?|warnings?)\b|\b(?:errors?|warnings?)\b.{0,50}\bconsole\b",
                     outcome_text) and not re.search(r"\bconsole\b", reasons):
            gaps.append({"requirement_id": r.id, "code": "console_health_unchecked", "value": "console errors",
                         "detail": f"{r.id} requires checking browser-console health, but no assertion verifies console "
                                   "messages; explain the limitation in `not_covered` rather than claiming it passed"})
        hay = " ".join(_gap_norm(x) for c in cases for a in c.assertions
                       for x in (_expected_str(a.expected) if a.expected is not None else "", a.attribute, a.locator,
                                 a.target if a.kind in {"visible", "hidden", "count", "each_text_matches"} else ""))
        words = _gap_norm(f"{r.text} {r.task_quote or ''}")
        for v in r.page_should.contain:
            nv = _gap_norm(v)
            if not nv or not _TOKEN.fullmatch(nv) or not _contains_text(words, nv) or _contains_text(reasons, nv):
                continue
            matches = _contains_text(hay, nv) or (nv.endswith("s") and _contains_text(hay, nv[:-1]))
            if matches:
                continue
            gaps.append({"requirement_id": r.id, "code": "page_should_unchecked", "value": v,
                         "detail": f"{r.id} says the page should show {v!r} ({r.text!r}), but no assertion of "
                                   f"{', '.join(c.id for c in cases)} checks it: add one (its text, an attribute such as "
                                   f"class, or a locator holding it), or say in `not_covered` why {v!r} cannot be checked"})
        said = " ".join(str(g.get("value")) for g in gaps if g["requirement_id"] == r.id)  # already asked for by value
        gaps.extend(g for g in clause_gaps(r, cases, reasons)
                    if not (said and re.search(dict((n, rx) for n, rx, _ in _CONCEPTS)[g["value"]], said, re.I)))
        covers = {oid for c in cases for oid in c.covers}
        for o in cx.obligations:
            if o.requirement_id != r.id or o.id not in covers:
                continue
            for fid in o.fact_ids:
                f = facts.get(fid)
                if f is None or f.kind != "url_param" or f.subtype != "filter":
                    continue
                mine = [c for c in cases if o.id in c.covers]
                if any((a.kind == "each_text_matches" and not a.negate) or a.fact == fid for c in mine for a in c.assertions):
                    continue
                how = f"{f.match.replace('_', ' ')} " if f.match else "matches "
                gaps.append({"requirement_id": r.id, "code": "filter_results_unchecked", "value": f.param or f.text,
                             "detail": f"{', '.join(c.id for c in mine)} cover{'s' if len(mine) == 1 else ''} {o.id}, a list filtered on `{f.param}` (each "
                                       f"item {how}the `{f.param}` value, {f.cite}), but no assertion checks the listed "
                                       "items: add `each_text_matches` on the repeated item (with the store-data "
                                       "precondition it needs), or explain in `not_covered` why the list cannot be read"})
    return gaps


def recheck_obligations(cs: CaseSet, judge: Optional[Dict[str, Any]]) -> None:
    """Redo the obligation coverage of an already validated `cs` with the judge's answer (`judge`): a `not_covered` entry it
    rejected explains nothing, so its obligation is a set-level problem again. Only the obligation part of
    `cs.validation` changes; nothing changes when the judge rejected nothing."""
    from types import SimpleNamespace

    from src.qa_gen.agentic.obligations import Obligation

    v = cs.validation
    if not cs.obligations or v.get("obligations") is None:
        return
    cx = SimpleNamespace(obligations=[Obligation.model_validate(o) for o in cs.obligations])
    out: Dict[str, List[Any]] = {"problems": [], "warnings": []}
    report = _check_obligations(cs, cx, out, judge)  # type: ignore[arg-type]
    if report == v["obligations"]:
        return

    def mine(p: Dict[str, Any]) -> bool:  # the set-level obligation entries, which this call recomputes
        return p.get("code") == "obligation_not_covered" and not p.get("case")

    v["problems"] = [p for p in v.get("problems", []) if not mine(p)] + [p for p in out["problems"] if mine(p)]
    v["warnings"] = [p for p in v.get("warnings", []) if not mine(p)] + [p for p in out["warnings"] if mine(p)]
    counts: Dict[str, int] = {}
    for p in v["problems"]:
        counts[p["code"]] = counts.get(p["code"], 0) + 1
    v["problem_counts"] = counts
    v["obligations"] = report
    v["ok"] = (not v["problems"] and not v.get("requirements_not_covered") and not v.get("requirements_need_question")
               and not v.get("unknown_not_covered_ids") and not v.get("requirement_gaps"))


def validate_cases(cs: CaseSet, brief: ContextBrief, m: UiMap, repo: RepoAtCommit, ledger: Optional[EvidenceLedger],
                   test_data: Optional[Dict[str, Any]] = None, facts: Optional[Sequence[Any]] = None,
                   obligations: Optional[Sequence[Any]] = None, autofix: bool = False,
                   judge: Optional[Dict[str, Any]] = None) -> CaseSet:
    """Run the gates on `cs` in place: per-case problems and warnings go to `case.review` and `cs.validation`.
    `facts` (expected_facts.harvest) let assertions name a fact and let a literal move to a fact's line; `obligations`
    (obligations.plan) add the coverage check (`judge`: the judge's last answer, whose rejected `not_covered` entries
    explain no obligation); `autofix` repairs first what code can (`autofix_cases`)."""
    cx = _Ctx(brief, m, repo, ledger, test_data or {}, facts, obligations, autofix)
    out: Dict[str, List[Any]] = {"problems": [], "warnings": []}
    unique_case_ids(cs.cases)
    if autofix:
        for case in cs.cases:
            _autofix_case(case, cx, out)
    sigs: Dict[str, str] = {}
    for case in cs.cases:
        _check_case(case, cx, out)
        sig = _signature(case)
        if case.steps and sig in sigs:
            out["problems"].append(_problem(case, "duplicate_case", "case", f"same steps and checks as {sigs[sig]}"))
        sigs.setdefault(sig, case.id)
    obligation_report = _check_obligations(cs, cx, out, judge) if cx.obligations else None
    for case in cs.cases:
        case.review["gate_problems"] = [p for p in out["problems"] if p["case"] == case.id]
        case.review["gate_warnings"] = [p for p in out["warnings"] if p["case"] == case.id]

    cov: Dict[str, List[str]] = {r.id: [] for r in brief.requirements}
    for case in cs.cases:
        for r in case.requirement_ids:
            cov.setdefault(r, []).append(case.id)
    reasons = whole_requirement_reasons(cs.not_covered)  # an entry for one obligation does not excuse the requirement
    unknown_nc = [n.requirement_id for n in cs.not_covered if n.requirement_id not in cx.req]
    not_covered, need_question = [], []
    for r in brief.requirements:
        if r.id in reasons:
            continue
        if r.status == "unclear":
            from src.qa_gen.agentic.obligations import task_specifies_behavior

            if task_specifies_behavior(r):
                if not cov.get(r.id):
                    not_covered.append(r.id)
            elif not any(c.needs_clarification for c in cs.cases if r.id in c.requirement_ids):
                need_question.append(r.id)
        elif not cov.get(r.id):
            not_covered.append(r.id)
    cs.coverage = cov
    by_code: Dict[str, int] = {}
    for p in out["problems"]:
        by_code[p["code"]] = by_code.get(p["code"], 0) + 1
    fixes: Dict[str, int] = {}
    for w in out["warnings"]:
        if w["code"].startswith("auto_fixed:"):
            fixes[w["code"]] = fixes.get(w["code"], 0) + 1
    cs.validation = {
        "cases_in": len(cs.cases),
        "problems": out["problems"], "warnings": out["warnings"], "problem_counts": by_code,
        "requirements_not_covered": not_covered, "requirements_need_question": need_question,
        "unknown_not_covered_ids": unknown_nc,
        "data_generated": sorted({v for c in cs.cases for v in c.data_generated}),
        "resolve_live": sorted({w["detail"].split(" ")[0] for w in out["warnings"] if w["code"] == "resolve_live"}),
    }
    if autofix:
        cs.validation["auto_fixed"] = fixes
    if obligation_report is not None:
        cs.validation["obligations"] = obligation_report
    cs.validation["requirement_gaps"] = requirement_gaps(cs, cx)
    cs.validation["ok"] = (not out["problems"] and not not_covered and not need_question and not unknown_nc
                           and not cs.validation["requirement_gaps"])
    return cs


def case_issues(cs: CaseSet, judge: Optional[Dict[str, Any]] = None) -> Dict[str, List[str]]:
    """Per case id: its gate problems and (when given) the judge's problems with it, as revision instructions."""
    out: Dict[str, List[str]] = {}
    for p in cs.validation.get("problems", []):
        if p.get("case"):
            out.setdefault(p["case"], []).append(f"{p['item']}: {p['detail']}")
    for c in (judge or {}).get("cases", []):
        if c.get("verdict") == "approve" and not c.get("bad_assertions"):
            continue
        why = "; ".join(c.get("problems") or []) or "the judge asked for changes"
        bad = "; ".join(f"{b.get('id')}: {b.get('reason')}" for b in c.get("bad_assertions") or [])
        out.setdefault(c["case_id"], []).append(f"(judge: {c.get('verdict')}): {why}" + (f" | assertions: {bad}" if bad else ""))
    return out


def set_issues(cs: CaseSet, judge: Optional[Dict[str, Any]] = None) -> List[str]:
    """Problems of the set, not of one case: uncovered obligations and requirements, questions owed, unknown not_covered
    ids, and (when given) the judge's coverage gaps and rejected not_covered reasons."""
    v = cs.validation
    out: List[str] = [f"{p['item']}: {p['detail']}" for p in v.get("problems", []) if not p.get("case")]
    for r in v.get("requirements_not_covered", []):
        out.append(f"{r}: no case and no entry in `not_covered`. Write a case for it, a case with needs_clarification, "
                   "or say in `not_covered` why it cannot be tested on the site.")
    for r in v.get("requirements_need_question", []):
        out.append(f"{r}: the brief marks it unclear (neither the task nor the code says what should happen). Write a case "
                   "for it with `needs_clarification` holding the question for a person, or say in `not_covered` why it "
                   "cannot be tested on the site.")
    for r in v.get("unknown_not_covered_ids", []):
        out.append(f"not_covered names {r}, which is not a requirement of the brief.")
    for g in v.get("requirement_gaps", []):
        out.append(f"{g['requirement_id']} (code, coverage gap): {g['detail']}")
    if judge:
        for g in judge.get("coverage_gaps", []):
            out.append(f"{g['requirement_id']} (judge, coverage gap): {g['missing']}")
        listed = {p.get("item") for p in v.get("problems", []) if not p.get("case")}  # already said above
        for x in judge.get("not_covered", []):
            if not x.get("accept", True):
                what = x.get("obligation_id") or x["requirement_id"]
                if what in listed:
                    continue
                out.append(f"{what} (judge): the `not_covered` reason is not accepted ({x.get('reason')}); "
                           "write a case for it")
    return out


def issues_for_revision(cs: CaseSet, judge: Optional[Dict[str, Any]] = None) -> List[str]:
    """The gate problems (and the judge's verdicts, when given) as instructions for the designer's revision turn: the
    problems of each case, then those of the set."""
    return [f"{cid} {text}" for cid, items in case_issues(cs, judge).items() for text in items] + set_issues(cs, judge)


def set_from_output(out: DesignerOutput, brief: ContextBrief, m: UiMap, stage: Dict[str, Any],
                    test_data: Optional[Dict[str, Any]] = None) -> CaseSet:
    td = test_data or {}
    return CaseSet(
        run_id=brief.run_id, project=brief.project, kb={k: (brief.kb or {}).get(k) for k in ("snapshot", "commit", "theme")},
        stage=stage, task=brief.task, base_url=brief.url,
        requirements=[{"id": r.id, "status": r.status, "text": r.text, "task_quote": r.task_quote} for r in brief.requirements],
        test_data={"data": td.get("data") or {}, "secrets": td.get("secrets") or [], "source": td.get("source")},
        cases=[c.model_copy(deep=True) for c in out.cases],
        not_covered=[n.model_copy(deep=True) for n in out.not_covered],
        not_ui_testable=[n.model_dump() for n in brief.not_ui_testable],
    )
