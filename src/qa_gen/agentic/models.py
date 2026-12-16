from __future__ import annotations

"""Data model of stage 1 (Context) of the agentic test-generation pipeline: the context brief written as `requirements.json`.

The shape follows the plan (~/Desktop/agentic-testgen-plan.md, stage 1) and the hand-run diagnosis files: requirements with
code citations, what each page should contain and do, candidate URLs and the "not UI-testable" list. Everything an AI wrote is
re-checked by code (`context_checks.py`); the result of those checks is kept in `validation`.
"""

import re
from typing import Any, Dict, List, Literal, Optional

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

RequirementStatus = Literal["cited", "unclear"]
RequirementSource = Literal["task", "code", "change"]

# `{{chars:129}}` in a step value: a made-up text of exactly 129 characters, written by code. A model that has to type a long
# literal (a boundary test at a 128-character limit) tends to loop on "aaaaaaaa..." until the provider cuts the stream
# (litellm "The model is repeating the same chunk", 2026-12-15), so the value is never written by the model.
CHARS_PLACEHOLDER = re.compile(r"\{\{\s*chars:(\d{1,4})\s*\}\}")
_FILLER = "abcdefghij"


def filler_text(n: int) -> str:
    """`n` characters of text that is not one repeated character (a copy of it by an agent does not degenerate)."""
    n = max(0, int(n))
    return (_FILLER * (n // len(_FILLER) + 1))[:n]


class PageShould(BaseModel):
    model_config = ConfigDict(extra="ignore")

    contain: List[str] = Field(default_factory=list)  # text / elements the page must show
    do: List[str] = Field(default_factory=list)  # behaviour the page must have

    @field_validator("contain", "do", mode="before")
    @classmethod
    def _listify(cls, v: Any) -> List[str]:
        if v is None:
            return []
        if isinstance(v, str):
            return [v]
        return [str(x) for x in v if str(x).strip()]


class Requirement(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    text: str
    source: RequirementSource = "task"
    task_quote: Optional[str] = None  # the words of the task this requirement comes from (task mode)
    status: RequirementStatus = "cited"
    code: List[str] = Field(default_factory=list)  # citations `path:a-b@commit10`
    page_should: PageShould = Field(default_factory=PageShould)
    pages: List[str] = Field(default_factory=list)  # candidate URL paths for this requirement
    unclear_reason: Optional[str] = None
    # catalogue mode: what the live page showed for this requirement (set by code from the live exploration, never by the
    # model): {"by": "browse", "behaviour" | "feature": ..., "element", "result", "call", "url"}. A requirement with `live` is a
    # fact seen on the site: it needs no code citation to be tested.
    live: Optional[Dict[str, Any]] = None
    # change mode only
    changed: Optional[Dict[str, Any]] = None  # file, symbol, kind, lines, diff excerpt
    trace: List[str] = Field(default_factory=list)  # how a page was reached from the change (graph path)

    @field_validator("code", "pages", mode="before")
    @classmethod
    def _listify(cls, v: Any) -> List[str]:
        if v is None:
            return []
        if isinstance(v, str):
            return [v]
        return [str(x).strip().strip("[]") for x in v if str(x).strip()]


class NotUiTestable(BaseModel):
    model_config = ConfigDict(extra="ignore")

    item: str
    reason: str
    code: List[str] = Field(default_factory=list)


class ResearcherOutput(BaseModel):
    """What the task-mode researcher must return (before code checks)."""

    model_config = ConfigDict(extra="ignore")

    requirements: List[Requirement]
    candidate_urls: List[str] = Field(default_factory=list)
    not_ui_testable: List[NotUiTestable] = Field(default_factory=list)


class ContextBrief(BaseModel):
    """`requirements.json`."""

    model_config = ConfigDict(extra="allow")

    run_id: str
    project: str
    mode: Literal["task", "change"]
    task: Optional[str] = None
    url: Optional[str] = None
    change: Optional[Dict[str, Any]] = None  # from / to commits, PR title and body, files changed
    kb: Dict[str, Any]
    stage: Dict[str, Any]
    requirements: List[Requirement]
    candidate_urls: List[str] = Field(default_factory=list)
    not_ui_testable: List[NotUiTestable] = Field(default_factory=list)
    done_when: Dict[str, Any] = Field(default_factory=dict)
    validation: Dict[str, Any] = Field(default_factory=dict)
    kb_calls: List[Dict[str, Any]] = Field(default_factory=list)


# ----------------------------------------------------------------------------------------------------------------------
# Stage 2 (Explorer): the UI map, `ui_map.json`. From the KB only; the executor resolves it on the live site later.
# ----------------------------------------------------------------------------------------------------------------------
TargetKind = Literal["page", "form", "field", "button", "link", "element", "message", "list", "widget"]
LocatorBasis = Literal["kb_selector", "semantic", "css", "unknown"]


class UiTarget(BaseModel):
    """Where and how a test reaches one thing on a page. Never the expected result: that stays in the requirements."""

    model_config = ConfigDict(extra="ignore")

    id: str
    requirement_ids: List[str] = Field(default_factory=list)
    page: str  # URL path (pattern) the element is on, e.g. /brands or /catalogsearch/result/?q={term}
    kind: TargetKind = "element"
    name: str = ""  # short human name: "brand search box"
    locator: Optional[str] = None  # Playwright locator code, preferred first: page.locator('#search_brand')
    alternatives: List[str] = Field(default_factory=list)
    locator_basis: LocatorBasis = "unknown"  # set by the code checks from the locator, not trusted from the model
    navigation: List[str] = Field(default_factory=list)  # steps from the page URL to the element ("click the header search icon")
    state: List[str] = Field(default_factory=list)  # needed state: "logged in", "cart has an item", "URL has ?keyword="
    shown_when: List[str] = Field(default_factory=list)  # the template conditions it is rendered under
    code: List[str] = Field(default_factory=list)  # citations `path:a-b@commit10`; at least one, or the target is dropped
    note: Optional[str] = None
    eid: Optional[str] = None  # evidence-pack element id `<live file>:<line>` (explore_pack); code fills the rest from it
    constraints: Dict[str, Any] = Field(default_factory=dict)  # field constraints from the template (set by code)
    live: Dict[str, Any] = Field(default_factory=dict)  # what the live page showed (live_probe): count, visible, hidden_by, reveal
    # created by a script after a user action (a client-side validation message): in no template, absent on page load
    runtime: bool = False
    for_target: Optional[str] = None  # the target this one belongs to (the field a validation message is about)

    @field_validator("requirement_ids", "alternatives", "navigation", "state", "shown_when", "code", mode="before")
    @classmethod
    def _listify(cls, v: Any) -> List[str]:
        if v is None:
            return []
        if isinstance(v, str):
            return [v]
        return [str(x).strip() for x in v if str(x).strip()]


class UiPage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    path: str
    how_to_reach: List[str] = Field(default_factory=list)  # entry URL -> links or menus -> the page
    requirement_ids: List[str] = Field(default_factory=list)
    code: List[str] = Field(default_factory=list)
    handle: Optional[str] = None  # layout handle of the page (set by code)
    note: Optional[str] = None


class Unmapped(BaseModel):
    model_config = ConfigDict(extra="ignore")

    requirement_id: str
    reason: str


class ExplorerOutput(BaseModel):
    """What the explorer must return (before code checks)."""

    model_config = ConfigDict(extra="ignore")

    targets: List[UiTarget]
    pages: List[UiPage] = Field(default_factory=list)
    unmapped: List[Unmapped] = Field(default_factory=list)


class UiMap(BaseModel):
    """`ui_map.json`, next to the stage 1 `requirements.json` of the same run."""

    model_config = ConfigDict(extra="allow")

    run_id: str
    project: str
    kb: Dict[str, Any]
    stage: Dict[str, Any]
    requirements: List[Dict[str, Any]] = Field(default_factory=list)  # id + text of the stage 1 requirements, for reading
    targets: List[UiTarget]
    pages: List[UiPage] = Field(default_factory=list)
    unmapped: List[Unmapped] = Field(default_factory=list)
    coverage: Dict[str, List[str]] = Field(default_factory=dict)  # requirement id -> target ids
    done_when: Dict[str, Any] = Field(default_factory=dict)
    validation: Dict[str, Any] = Field(default_factory=dict)
    kb_calls: List[Dict[str, Any]] = Field(default_factory=list)


# ----------------------------------------------------------------------------------------------------------------------
# Stage 3 (Designer) and stage 4 (Judge): the test cases and the judge's report, both in `cases.json` (key `judge`).
# The expected result of every check comes from the task or the KB code (`source` + `ref`), never from the live site.
# ----------------------------------------------------------------------------------------------------------------------
CaseType = Literal["functional", "negative", "boundary", "regression", "ui"]
ASSERTION_KINDS = ("visible", "hidden", "text_contains", "text_equals", "url_contains", "count", "enabled", "disabled",
                   "attribute", "value", "response_status",
                   # every repeated item's text matches (a filter really filters), and the accessibility checks
                   "each_text_matches", "accessible_name", "focused", "role",
                   # layout, measured by code in the real page: how many repeated items stand side by side in one row
                   "per_row")
EACH_MATCH_MODES = ("contains", "starts_with", "ends_with", "equals")  # Assertion.match of `each_text_matches`
STEP_ACTIONS = ("goto", "click", "fill", "select", "check", "uncheck", "press", "hover", "drag", "wait_for", "go_back", "reload")


def _opt_str(v: Any) -> Optional[str]:
    """A scalar the model wrote where text is meant (`"data": 10`, `"id": 1`) becomes text; null stays None."""
    if v is None or isinstance(v, str):
        return v
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, (int, float)):
        return str(int(v)) if isinstance(v, float) and v.is_integer() else str(v)
    return v  # lists / maps are still a type error


def _str_list(v: Any) -> List[str]:
    if v is None:
        return []
    if isinstance(v, str):
        return [v] if v.strip() else []
    return [str(x).strip() for x in v if str(x).strip()]


class Step(BaseModel):
    model_config = ConfigDict(extra="ignore")

    action: str  # one of STEP_ACTIONS (checked by code, so a wrong one is reported, not a parse failure)
    target: Optional[str] = None  # a UI target id of ui_map.json (T3), or Playwright locator code
    locator: Optional[str] = None  # filled by code from the UI target
    to: Optional[str] = Field(default=None, validation_alias=AliasChoices("to", "to_target", "drop_target", "end_target"))  # drag: the UI target (or locator code) the element is dropped on; `target` is where it is picked up
    to_locator: Optional[str] = None  # filled by code from `to`
    url: Optional[str] = None  # goto: a path of the UI map (`/brands?keyword=zzqq`)
    data: Optional[str] = None  # fill / select / press: a literal, {{data.name}}, {{secret.name}} or {{unique}}
    data_source: Optional[str] = None  # set by code: user | secret | generated | unique
    note: Optional[str] = None

    @field_validator("action", "target", "locator", "to", "to_locator", "url", "data", "note", mode="before")
    @classmethod
    def _text(cls, v: Any) -> Any:
        return _opt_str(v)


class DerivedValue(BaseModel):
    """An expected value the executor computes from the page at run time: `formula` over `inputs`, following the rule at `rule_ref`."""

    model_config = ConfigDict(extra="ignore")

    formula: str  # e.g. "subtotal * (1 - discount / 100)"
    inputs: List[Dict[str, Any]] = Field(default_factory=list)  # {name, value?, data?, source: task|kb, ref}
    rule_ref: str = ""  # citation of the code that does the calculation


class Assertion(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = ""  # A1, A2 ... (numbered by code when missing)
    kind: str  # one of ASSERTION_KINDS
    target: Optional[str] = None  # UI target id or locator code (not for url_contains / response_status)
    locator: Optional[str] = None  # filled by code
    attribute: Optional[str] = None  # kind attribute
    expected: Optional[Any] = None  # literal: text, number, URL part, status code
    count_op: Optional[str] = None  # kind count and per_row: eq (default) | gte | lte | gt | lt
    negate: bool = False  # "does NOT contain", "is NOT visible"
    derived: Optional[DerivedValue] = None
    source: str = ""  # task | kb (anything else is rejected: observations are never a source)
    ref: str = ""  # the task quote, or a code citation `path:a-b@commit`
    says: str = ""  # the expected result in words, for the manual case
    # id of a code-harvested fact (expected_facts.Fact, `F1a2b3c`): code then fills source, ref and the literal
    fact: Optional[str] = None
    match: Optional[str] = None  # each_text_matches: contains (default) | starts_with | ends_with | equals
    # the check is made right after this step (1-based); None = after the last step. A toggle case checks "shown" after the
    # opening click and "hidden" after the closing click: two checks of one element at ONE moment cannot both hold.
    after_step: Optional[int] = None

    @field_validator("after_step", mode="before")
    @classmethod
    def _after(cls, v: Any) -> Any:
        try:
            return int(v) if v not in (None, "") and not isinstance(v, bool) else None
        except (TypeError, ValueError):
            return None

    @field_validator("id", "source", "ref", "says", mode="before")
    @classmethod
    def _text(cls, v: Any) -> Any:
        return "" if v is None else _opt_str(v)

    @field_validator("kind", "target", "locator", "attribute", "count_op", "fact", "match", mode="before")
    @classmethod
    def _opt_text(cls, v: Any) -> Any:
        return _opt_str(v)


class CaseTrace(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kb_citations: List[str] = Field(default_factory=list)
    ui_target_ids: List[str] = Field(default_factory=list)  # set by code from the steps and assertions

    @field_validator("kb_citations", "ui_target_ids", mode="before")
    @classmethod
    def _listify(cls, v: Any) -> List[str]:
        return _str_list(v)


class TestCase(BaseModel):
    __test__ = False  # not a pytest class
    model_config = ConfigDict(extra="ignore")

    id: str
    title: str
    type: str = "functional"  # one of CaseType (checked by code)
    priority: str = "medium"  # high | medium | low
    requirement_ids: List[str] = Field(default_factory=list)
    preconditions: List[str] = Field(default_factory=list)
    state_requirements: List[str] = Field(default_factory=list)
    setup: List[str] = Field(default_factory=list)
    cleanup: List[str] = Field(default_factory=list)
    steps: List[Step] = Field(default_factory=list)
    assertions: List[Assertion] = Field(default_factory=list)
    expected: List[str] = Field(default_factory=list)  # built by code from the assertions ("A1: ...")
    trace: CaseTrace = Field(default_factory=CaseTrace)
    automatable: bool = True
    writes_data: bool = False
    needs_clarification: Optional[str] = None  # the question, when neither the task nor the code says what should happen
    data_generated: List[str] = Field(default_factory=list)  # set by code: values not from the user's test data
    review: Dict[str, Any] = Field(default_factory=dict)  # set by code: status, gate problems, judge rubric
    covers: List[str] = Field(default_factory=list)  # ids of the test obligations (obligations.Obligation) this case meets

    @field_validator("requirement_ids", "preconditions", "state_requirements", "setup", "cleanup", "covers", mode="before")
    @classmethod
    def _listify(cls, v: Any) -> List[str]:
        return _str_list(v)

    @field_validator("id", "title", "type", "priority", mode="before")
    @classmethod
    def _text(cls, v: Any) -> Any:
        return _opt_str(v)

    @field_validator("needs_clarification", mode="before")
    @classmethod
    def _question(cls, v: Any) -> Any:
        if v is None or v is False or (isinstance(v, str) and not v.strip()):
            return None
        return _opt_str(v)


class NotCovered(BaseModel):
    model_config = ConfigDict(extra="ignore")

    requirement_id: str
    reason: str
    # the test obligation (obligations.Obligation id) this entry explains; None / missing: the whole requirement ('*' or
    # 'all' also mean the whole requirement). The id's own prefix is the requirement (designer.normalize_not_covered).
    obligation_id: Optional[str] = None

    @field_validator("obligation_id", mode="before")
    @classmethod
    def _oid(cls, v: Any) -> Any:
        v = _opt_str(v)
        return v.strip() or None if isinstance(v, str) else v


class DesignerOutput(BaseModel):
    """What the designer must return (before code checks)."""

    model_config = ConfigDict(extra="ignore")

    cases: List[TestCase]
    not_covered: List[NotCovered] = Field(default_factory=list)


class CaseSet(BaseModel):
    """`cases.json`: the source of truth for the next agent, with the judge's report under `judge`; `cases.md` is rendered
    from it for people (a CSV on request: `qa_kb.py testgen-export --format csv`)."""

    model_config = ConfigDict(extra="allow")

    run_id: str
    project: str
    kb: Dict[str, Any]
    stage: Dict[str, Any]
    task: Optional[str] = None
    base_url: Optional[str] = None
    requirements: List[Dict[str, Any]] = Field(default_factory=list)
    test_data: Dict[str, Any] = Field(default_factory=dict)  # data names + values, secret NAMES only
    cases: List[TestCase]
    not_covered: List[NotCovered] = Field(default_factory=list)
    not_ui_testable: List[Dict[str, Any]] = Field(default_factory=list)
    coverage: Dict[str, List[str]] = Field(default_factory=dict)  # requirement id -> approved case ids
    done_when: Dict[str, Any] = Field(default_factory=dict)
    validation: Dict[str, Any] = Field(default_factory=dict)
    kb_calls: List[Dict[str, Any]] = Field(default_factory=list)
    facts: List[Dict[str, Any]] = Field(default_factory=list)  # expected-result facts harvested by code (audit, reruns)
    obligations: List[Dict[str, Any]] = Field(default_factory=list)  # test obligations planned by code
    # obligations the planner left out (past its caps), each with its reason: never lost silently
    obligations_dropped: List[Dict[str, Any]] = Field(default_factory=list)
    # the judge stage's data (formerly judge.json): {run_id, model, rounds, final: [{case, status, content_hash,
    # gate_problems, judge}], set_level: {coverage_gaps, not_covered, not_covered_rejected}, set_key}
    judge: Dict[str, Any] = Field(default_factory=dict)


class CaseRubric(BaseModel):
    """The judge's reading of one case (4b)."""

    model_config = ConfigDict(extra="ignore")

    case_id: str
    relevance: int = 0  # 1-5
    assertions_follow_source: int = 0  # 1-5
    clarity: int = 0  # 1-5
    testability: int = 0  # 1-5
    priority_ok: bool = True
    verdict: str = "revise"  # approve | revise | reject
    problems: List[str] = Field(default_factory=list)
    bad_assertions: List[Dict[str, Any]] = Field(default_factory=list)  # {id, reason}

    @field_validator("problems", mode="before")
    @classmethod
    def _listify(cls, v: Any) -> List[str]:
        return _str_list(v)


class CoverageGap(BaseModel):
    model_config = ConfigDict(extra="ignore")

    requirement_id: str
    missing: str


class JudgeOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    cases: List[CaseRubric] = Field(default_factory=list)
    coverage_gaps: List[CoverageGap] = Field(default_factory=list)
    # one per `not_covered` entry of the designer: is the reason a real one (not testable on the site), or a skipped case?
    not_covered: List[Dict[str, Any]] = Field(default_factory=list)  # {requirement_id, accept: bool, reason}
