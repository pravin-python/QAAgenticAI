from __future__ import annotations

"""Deterministic test obligations for the Stage 3 designer: which cases a requirement needs, of which type, decided by code.

Why: left to the model, whether a negative, boundary, state, UI or accessibility case is written depended on what it
happened to read, so coverage changed from run to run. Here code derives the obligations from signals it can check: the
stage 1 requirement (status, change-mode diff), the stage 2 map (targets, their kind, state, shown_when, navigation) and
the expected-result facts (expected_facts.harvest: messages, limits, validation rules, URL parameters, accessible
names). The designer then writes one case per obligation and names it in `covers`; `check_coverage` reports what is left.

Rules (generic; nothing here names a feature or a page):

* functional `positive_flow` (must): one per requirement; a flow that needs store data (a list, a filter, a placeholder
  page) carries the hint "needs test data or a stated catalogue precondition".
* negative (must): one per message fact that reads as an error, an empty result or a rejected input, and per validation
  rule message; each fact is planned once, for the requirement it is most relevant to. A template text needs a code
  signal besides its wording (a condition around it, an error element); a notice counts only when it reads as rejected
  input or an empty result.
* boundary (must): a length/value limit (config default, JS option, HTML constraint) on an input target of the requirement:
  below and at a minimum, at and above a maximum. Planned for the best requirement that has a field, on the field the
  fact or the setting name points to (not simply the first field).
* state (should): a target the map says needs a request state (`?param=`) is hidden without it and shown with it.
* ui `toggle_reveals` (should): a target reached by clicking a trigger on the same page (a hidden form).
* ui accessibility (should; kinds `label_present`, `accessible_name`, `keyboard_submit`): accessible name of input / button targets and Enter submits a form; `must` when code shows a target
  has no accessible name at all (a defect to report).
* regression `changed_behaviour` (must): every requirement of a change-mode brief.
* an `unclear` requirement gets one `needs_clarification` obligation and nothing else.
Caps: 5 must and 4 should per requirement, ranked deterministically, the main flow first, then the best of each type;
  a must past the cap is kept as should (up to 4); what is past both caps is returned in the result's `.dropped` (and
  `last_plan_dropped`) with its reason, never lost silently. A requirement that names one of its own error / empty
  messages, or whose wording is about rejected input or an empty result as its outcome, gets no separate positive_flow:
  that message case is its main flow. Not when the wording also describes a working flow (accepts, saves, logs in,
  shows matching ...) or only mentions the state negated (`without any error`): it then keeps its positive_flow. Ids: `<req>.<kind>.<n>` after a stable sort.
"""

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from pydantic import BaseModel, ConfigDict, Field

from src.qa_gen.agentic.expected_facts import condition_error_polarity

MAX_MUST = 5
MAX_SHOULD = 4
OBLIGATION_TYPES = ("functional", "negative", "boundary", "regression", "ui")
TYPE_ALIASES = {"positive": "functional", "happy_path": "functional", "happy": "functional", "validation": "negative",
                "error": "negative", "edge": "boundary", "limit": "boundary", "accessibility": "ui", "visual": "ui",
                "layout": "ui", "change": "regression"}

_INVALID = re.compile(r"\b(minimum|maximum|min|max|invalid|required|too\s+(?:short|long|many|few)|at\s+least|at\s+most|"
                      r"please\s+(?:enter|use|provide|select)|length|characters?|not\s+(?:a\s+)?valid)\b", re.I)
_NO_MATCH = re.compile(r"\b(no|not|nothing|none|empty|unable|without)\b|n't\b|\bcannot\b", re.I)
_PARAM_COND = re.compile(r"""\$params\[\s*['"](\w+)['"]|getParam\(\s*['"](\w+)['"]|\$_GET\[\s*['"](\w+)['"]|[?&](\w+)=""")
_CLICKY = re.compile(r"^\s*(click|tap|press|hover|open|expand|toggle|focus)\b", re.I)
_OTHER_PAGE = re.compile(r"\bon\s+(/|\{)|\bfrom\s+(/|\{)|\bsubmit\b", re.I)
_DATA_COND = re.compile(r"count\s*\(|->count\(\)|getSize\(|getResultCount\(|foreach|loop|getItems\(|->getCollection\(|"
                        r"\.length\b|\|\s*length\b|\blen\s*\(|\.size\b|\.any\?|\.empty\?|^empty\s", re.I)
_TARGET_REF = re.compile(r"\b(T\d+)\b")
_ERROR_COND = re.compile(r"error|invalid|fail|exception|warning", re.I)
_ERROR_ELEMENT = re.compile(r"error|alert|warning|danger|invalid|empty|notice", re.I)
# a requirement about an error / rejected input or about an empty result (its main flow is that message)
_REQ_INVALID = re.compile(r"\b(reject\w*|refus\w*|invalid|not\s+(?:a\s+)?valid|too\s+(?:short|long)|error|fail\w*|denied|"
                          r"wrong|incorrect|below\s+the\s+minimum|above\s+the\s+maximum|shorter\s+than|longer\s+than|"
                          r"less\s+than\s+the\s+minimum|blocked|not\s+allowed)\b", re.I)
_REQ_EMPTY = re.compile(r"\b(no\s+(?:match\w*|results?|items?|records?|\w+\s+(?:found|available|match\w*))|nothing|empty|"
                        r"not\s+found|none\s+(?:found|match\w*))\b", re.I)
# a requirement worded as a working flow (its outcome is success, not the rejection / empty state it may also mention)
_REQ_WORKING = re.compile(
    r"\b(?:accept\w*|allow\w*|succe\w+|succeed\w*|log(?:s|ged)?\s+(?:the\s+\w+\s+)?in|sign(?:s|ed)?\s+(?:the\s+\w+\s+)?in|"
    r"creat\w+|sav(?:e|es|ed|ing)|stor(?:e|es|ed|ing)|submit\w*\s+(?:and|successfully)|redirect\w*|navigat\w+|"
    r"(?:shows?|displays?|lists?|returns?|renders?|finds?|opens?|loads?|reveals?)\s+(?:only\s+|all\s+|the\s+|any\s+|its\s+)?"
    r"(?:matching|matches|valid|correct|relevant|results?\b|products?\b|items?\b|page|list)|lists?\b|opens?\b|"
    r"hidden|not\s+(?:shown|displayed|visible)|no\s+longer)\b", re.I)
_NEGATOR = re.compile(r"\b(?:not|never|without|no|cannot|can't|unable|nor)\b|n't\b", re.I)
# an <input type="hidden"> field: never exposed to assistive tech, so an accessible-name / label obligation on it is
# meaningless (seen live: the designer kept writing accessible-name cases for hidden "product id" / "uenc" fields that the judge
# then rejected every round for having no accessible state to check)
_HIDDEN_INPUT = re.compile(r'type\s*=\s*["\']hidden["\']|\bhidden\s+(?:field|input)\b', re.I)

_MUST_ORDER = {"needs_clarification": 0, "positive_flow": 0, "changed_behaviour": 1}
_SHOULD_ORDER = {"state_hidden_without": 0, "state_shown_with": 0, "toggle_reveals": 1, "label_present": 2,
                 "accessible_name": 2, "keyboard_submit": 3}


class Obligation(BaseModel):
    """One test the requirement needs. `must` ones must be covered by a case (or explained), `should` ones are reported."""

    model_config = ConfigDict(extra="ignore")

    id: str = ""  # <req>.<kind>.<n>, stable for the same inputs
    requirement_id: str
    type: str  # one of OBLIGATION_TYPES (the case type expected to cover it)
    kind: str  # positive_flow, message_on_no_match, message_on_invalid, message_on_error, validation_rule, limit_below,
    #            limit_at, limit_above, state_shown_with, state_hidden_without, toggle_reveals, accessible_name,
    #            label_present, keyboard_submit, changed_behaviour, needs_clarification
    level: str = "must"  # must | should
    title: str = ""
    target_ids: List[str] = Field(default_factory=list)
    page: Optional[str] = None
    fact_ids: List[str] = Field(default_factory=list)
    hints: List[str] = Field(default_factory=list)  # setup / state / navigation / data the case needs
    reason: str = ""  # why code derived it, with a citation
    data: Dict[str, Any] = Field(default_factory=dict)  # boundary: {"length"|"value": n, "limit": n, "side": ...}


# ----------------------------------------------------------------------------------------------------------------------
# accessors (models or plain dicts)
# ----------------------------------------------------------------------------------------------------------------------
def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _id_key(x: str) -> Tuple[str, int, str]:
    m = re.match(r"([A-Za-z]*)(\d*)(.*)", x or "")
    return (m.group(1), int(m.group(2) or 0), m.group(3)) if m else (x, 0, "")


def _facts(facts: Optional[Sequence[Any]]) -> List[Any]:
    from src.qa_gen.agentic.expected_facts import Fact

    return [f if isinstance(f, Fact) else Fact.model_validate(f) for f in (facts or [])]


def _score(f: Any, rid: str) -> int:
    return int((f.scores or {}).get(rid, 0))


def _owner(f: Any, order: Dict[str, int], fields: Optional[Dict[str, set]] = None) -> Optional[str]:
    """The requirement a fact is planned for: the one it scores highest for (first in the brief on a tie). With
    `fields` (requirement -> its field target ids; an input limit), only requirements with a field can own it: first
    those whose fields include the fact's targets, then those with any field; ownership then does not depend on which
    requirement stage 2 happened to give the field to."""
    rids = [r for r in f.requirement_ids if r in order]
    if fields is not None:
        own = [r for r in rids if fields.get(r, set()) & set(f.target_ids or [])]
        rids = own or [r for r in rids if fields.get(r)] or rids
    if not rids:
        return None
    return sorted(rids, key=lambda r: (-_score(f, r), order[r]))[0]


def _short(text: str, n: int = 70) -> str:
    t = re.sub(r"\s+", " ", text or "").strip()
    return t if len(t) <= n else t[:n - 3].rstrip() + "..."


# ----------------------------------------------------------------------------------------------------------------------
# signal classification
# ----------------------------------------------------------------------------------------------------------------------
_NOT_EMPTY = re.compile(r"!\s*(?:empty\s*\(|[$\w>.:-]*?is_?empty\s*\()|\bnot\s+(?:empty|[\w.]*is_?empty)\b", re.I)


def _negated(c: str) -> bool:
    """A condition that negates a check (`!$c->count()`, `not (...)`, unless); `!empty($x)` is a check that data IS
    there, not a negation."""
    c = _NOT_EMPTY.sub("nonempty(", c)
    return c.startswith(("not (", "unless", "ifnot", "empty ")) or "!" in c or re.search(r"\bnot\s+\w", c) is not None


def _error_cond(c: str) -> bool:
    """The condition holds when there is an error. The no-error branch of an error condition (`not (if error)`,
    `unless form.errors`, `!$block->hasError()`, `errors.length === 0`) does not."""
    return condition_error_polarity(c) == 1


def _empty_state_cond(c: str) -> bool:
    """The condition holds for an empty result: a loop's empty branch, or a negated data / count check (not the
    absence of an error count: `not (if errors.length)` is the no-error branch)."""
    if condition_error_polarity(c) == -1:
        return False
    return c.startswith("empty ") or (_negated(c) and _DATA_COND.search(c) is not None)


def _error_signal(f: Any) -> bool:
    """Code says the message is shown for an error or an empty state: an error-type source (flash error, exception, an
    error call), an error / empty / negated condition around it, or an error-like element around it."""
    if f.subtype in ("flash_error", "exception", "error_call"):
        return True
    conds = list(f.conditions or [])
    if any(_error_cond(c) for c in conds):
        return True
    if any(_empty_state_cond(c) for c in conds):
        return True
    return bool(f.element and _ERROR_ELEMENT.search(f.element))


_COND_STOP = {"if", "not", "and", "the", "this", "block", "get", "has", "is", "are", "count", "items", "item", "status",
              "enabled", "config", "value", "data", "php", "then", "else", "elseif", "endif", "null", "true", "false",
              "field", "fields", "these", "your", "you", "please", "with", "for", "can", "will"}


def _cond_words(text: str) -> set:
    t = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text or "")
    return {w for w in re.findall(r"[a-z]{3,}", t.lower()) if w not in _COND_STOP}


def negative_kind(f: Any) -> Optional[str]:
    """Which negative obligation a message / validation fact calls for, or None when it is not an error-like message.
    A template text needs a signal from code besides its wording (a condition around it, an error element): a static
    instruction such as 'Please enter your email below' is not an error message. A notice or warning counts only when
    its text reads as rejected input or an empty result."""
    if f.kind == "validation":
        return "validation_rule"
    if f.kind != "message" or (f.subtype or "").startswith("flash_success"):
        return None
    if f.subtype in ("flash_error", "exception", "error_call"):
        return "message_on_invalid" if f.subtype == "error_call" and _INVALID.search(f.text) else "message_on_error"
    template = (f.source_file_role or "") == "template"
    conds = list(f.conditions or [])
    if template and not _error_signal(f):
        # error-like words alone are not enough: the condition must be about what the text says (`isTooShort()` ->
        # 'too short'); a feature flag or an else-branch around a static note is not an error state
        wordy = _INVALID.search(f.text) or _NO_MATCH.search(f.text)
        if not (wordy and any(_cond_words(c) & _cond_words(f.text) for c in conds if condition_error_polarity(c) != -1)):
            return None
    if _INVALID.search(f.text):
        return "message_on_invalid"
    if _NO_MATCH.search(f.text) or any(_empty_state_cond(c) for c in conds):
        return "message_on_no_match"
    if f.subtype in ("flash_warning", "flash_notice", "message_call"):
        return None
    if any(_error_cond(c) for c in conds):
        return "message_on_error"
    return None


def limit_side(name: str) -> str:
    n = (name or "").lower()
    if re.search(r"max|most|upper|limit", n):
        return "max"
    return "min"


def is_input_limit(f: Any) -> bool:
    """A limit a tester can reach by typing: a length (a configured text length, minlength, a JS minimum length) or an HTML min/max
    of a field. Counts of shown items and delays are not input limits."""
    if f.kind not in ("limit", "js_const") or not isinstance(f.value, (int, float)) or isinstance(f.value, bool):
        return False
    name = f"{f.text} {f.setting_path or ''}".lower()
    if re.search(r"length|len\b|chars|minlength|maxlength", name):
        return True
    return f.kind == "limit" and f.text in ("min", "max") and bool(f.target_ids)


def _measure(f: Any) -> str:
    return "value" if f.text in ("min", "max") else "length"


# ----------------------------------------------------------------------------------------------------------------------
# planning
# ----------------------------------------------------------------------------------------------------------------------
class PlanResult(list):
    """The planned obligations (a plain list of Obligation) plus `dropped`: the obligations past both caps that are not
    asked for (each with its reason), for the stage to log. Never silently lost."""

    dropped: List[Obligation]

    def __init__(self, items: Iterable[Obligation] = (), dropped: Optional[List[Obligation]] = None) -> None:
        super().__init__(items)
        self.dropped = list(dropped or [])


last_plan_dropped: List[Obligation] = []  # the `dropped` of the last plan() call (same as its result's .dropped)


_LIMIT_IN_TEXT = re.compile(r"\b(min(?:imum)?|max(?:imum)?|length|chars?|characters?|digits?|limit|at\s+least|at\s+most|between\s+\d+)\b", re.I)
_TASK_OUTCOME = re.compile(
    r"\b(?:open|close|show|display|contain|return|navigate|select|change|load|filter|require|reject|indicate|include|render|"
    r"have|has|"
    r"appear|visible|disabled|enabled|work|submit|add|remove|update|match|link|fail|error|without)\w*\b",
    re.I,
)
_VAGUE_TASK_OUTCOME = re.compile(
    r"\b(?:look(?:s)? good|work(?:s|ing)? (?:well|correctly|properly)|as expected|make it better|user[- ]friendly|"
    r"appropriate behavio[u]?r)\b",
    re.I,
)


def task_specifies_behavior(r: Any) -> bool:
    """Whether a task-mode requirement carries a concrete user-specified outcome, even if code cannot verify it."""
    quote = str(_get(r, "task_quote") or "").strip()
    text = str(_get(r, "text") or "").strip()
    return (_get(r, "source") == "task" and len(quote.split()) >= 3 and bool(_TASK_OUTCOME.search(text))
            and not _VAGUE_TASK_OUTCOME.search(f"{text} {quote}"))


def _wants_boundary_in_main(r: Any) -> bool:
    """In main mode, only plan boundary pairs when the requirement/task text actually mentions a limit or length."""
    text = f"{_get(r, 'text') or ''} {_get(r, 'task_quote') or ''}"
    return bool(_LIMIT_IN_TEXT.search(text))


def plan(brief: Any, m: Any, facts: Optional[Sequence[Any]], test_data: Optional[Dict[str, Any]] = None,
         *, thorough: Optional[bool] = None) -> PlanResult:
    """Test obligations of every requirement of `brief` (ContextBrief or dict), from the map `m` (UiMap, dict or None)
    and the harvested `facts`. Deterministic: the same inputs give the same obligations, ids and order. The result is a
    list; its `.dropped` (and the module's `last_plan_dropped`) holds what did not fit either cap.
    In main mode (`thorough=False`), only core functional/negative flows (and explicitly mentioned boundaries) are planned;
    accessibility, state, toggle-reveals and unrequested boundary checks are skipped unless `thorough=True`."""
    global last_plan_dropped
    reqs = list(_get(brief, "requirements") or [])
    order = {_get(r, "id"): i for i, r in enumerate(reqs)}
    fl = _facts(facts)
    targets = list(_get(m, "targets") or []) if m is not None else []
    kb = _get(brief, "kb") or {}
    if thorough is None:
        thorough = bool(kb["thorough"]) if isinstance(kb, dict) and "thorough" in kb else True
    change_mode = (_get(brief, "mode") or "") == "change"
    data_names = sorted(((test_data or {}).get("data") or {}).keys())
    fields_of = {rid: {_get(t, "id") for t in targets if _get(t, "kind") == "field" and rid in (_get(t, "requirement_ids") or [])}
                 for rid in order}
    claimed: set = set()  # targets / triggers already planned for an earlier requirement (ui obligations)
    out: List[Obligation] = []
    dropped_all: List[Obligation] = []
    for r in reqs:
        rid = _get(r, "id")
        rt = sorted((t for t in targets if rid in (_get(t, "requirement_ids") or [])), key=lambda t: _id_key(_get(t, "id")))
        rf = sorted((f for f in fl if rid in f.requirement_ids), key=lambda f: (-_score(f, rid), f.cite, f.id))
        if ((_get(r, "status") or "cited") == "unclear" and not _shown_live(rt)
                and not task_specifies_behavior(r)):
            out.append(_clarification(r))
            continue
        negatives = _negatives(r, rt, rf, order)
        main_negative = _main_negative(r, negatives, rf)
        must: List[List[Obligation]] = []
        if main_negative is None:
            must.append([_positive(r, rt, rf, data_names)])
        else:  # the requirement IS an error / empty-state behaviour: its message case is its main flow
            main_negative.reason += "; this message is what the requirement asks for, so it is also its main flow"
            main_negative.data["_main"] = True
        if change_mode or _get(r, "source") == "change" or _get(r, "changed"):
            must.append([_regression(r, rt, rf)])
        must += negatives
        if thorough or _wants_boundary_in_main(r):
            must += _boundaries(r, rt, rf, order, fields_of)
        taken = set(claimed)  # this requirement's own ui claims count only for what survives the caps
        if thorough:
            should: List[List[Obligation]] = _states(r, rt, rf) + _toggles(r, rt, taken)
            name_must, name_should = _accessibility(r, rt, rf, taken)
            must += name_must
            should += name_should
        else:
            should = []
        kept_must, over_groups = _cap(must, MAX_MUST, _MUST_ORDER)
        over, dropped_must = _cap(over_groups, MAX_SHOULD, {})  # whole groups, best first
        for o in over:  # past the cap a must obligation is still asked for, as should (not dropped silently)
            o.level = "should"
            o.reason += f" (should: past the cap of {MAX_MUST} must obligations for {rid})"
        kept_should, dropped_should = _cap(should, MAX_SHOULD, _SHOULD_ORDER)
        dropped = [o for g in dropped_must for o in g] + [o for g in dropped_should for o in g]
        for o in dropped:
            o.reason += (f" (not planned: past the caps of {MAX_MUST} must + {MAX_SHOULD} demoted, {MAX_SHOULD} should "
                         f"obligations for {rid})")
        kept = kept_must + over + kept_should
        for o in kept:
            claimed.update(o.data.get("_claim") or [])
        numbered = _number(rid, kept + dropped)
        out += numbered[:len(kept)]
        dropped_all += numbered[len(kept):]
    last_plan_dropped = list(dropped_all)
    return PlanResult(out, dropped_all)


def _cut(text: str) -> str:
    """A message literal up to its first placeholder, lower-cased and trimmed, for matching against requirement text."""
    return re.split(r"%\d|%s|\{\{|\{\$|\$\w", text or "", maxsplit=1)[0].strip().strip("'\"").lower()


def _outside_negation(text: str, rx: "re.Pattern[str]") -> Optional["re.Match[str]"]:
    """First match of `rx` in `text` that is not negated within its clause (`without any error`, `never an empty page`,
    `no wrong data`): a state the wording only rules out is not what the requirement is about."""
    for m in rx.finditer(text):
        clause = re.split(r"[,;:.()]|\b(?:but|and|while|whereas)\b", text[:m.start()], flags=re.I)[-1]
        if not _NEGATOR.search(" ".join(clause.split()[-4:])):
            return m
    return None


def _works(text: str) -> bool:
    """The wording describes a working flow (accepts, saves, logs in, opens, shows matching ...), not negated."""
    return _outside_negation(text, _REQ_WORKING) is not None


def _about_the_state(own: str) -> Tuple[bool, set]:
    """(whether the requirement's own wording is about a rejected input / error or an empty result as its outcome,
    the negative kinds that state calls for). Not when the wording also describes a working flow, or only mentions the
    state negated; when in doubt the requirement keeps its positive flow."""
    kinds: set = set()
    if _works(own):
        return False, kinds
    if _outside_negation(own, _REQ_INVALID):
        kinds |= {"message_on_invalid", "validation_rule", "message_on_error"}
    if _outside_negation(own, _REQ_EMPTY):
        kinds.add("message_on_no_match")
    return bool(kinds), kinds


def _main_negative(r: Any, negatives: List[List[Obligation]], rf: List[Any]) -> Optional[Obligation]:
    """The negative obligation that is the requirement's own behaviour, i.e. the requirement is ABOUT that error /
    empty / rejected state, not about a working flow that merely mentions one: the first negative whose message the
    requirement names (its text or page_should.contain) or, without a named message, whose kind the requirement's
    wording is about (rejected input / an error, an empty result as its outcome). Either only when the wording does
    not also describe a working flow (`accepts a valid email and rejects an invalid one`, `logs in without any error`):
    those keep their positive flow. None for a requirement about a working flow."""
    ps = _get(r, "page_should") or {}
    own = " ".join([str(_get(r, "text") or ""), str(_get(r, "task_quote") or "")])
    if _works(own):
        return None
    said = " ".join([own] + [str(x) for x in (_get(ps, "contain") or [])]).lower()
    by_id = {f.id: f for f in rf}
    for g in negatives:
        o = g[0]
        for fid in o.fact_ids:
            lit = _cut(getattr(by_id.get(fid), "text", "") or "")
            if len(lit) >= 6 and lit in said:
                return o
    about, kinds = _about_the_state(own)
    if not about:
        return None
    words = _plain_words(own)

    def overlap(o: Obligation) -> int:  # the negative whose message shares the requirement's words comes first
        return len(words & _plain_words(" ".join(getattr(by_id.get(fid), "text", "") or "" for fid in o.fact_ids)))

    ranked = sorted((g[0] for g in negatives if g[0].kind in kinds), key=lambda o: (-overlap(o), -_rank_score(o)))
    return ranked[0] if ranked else None


_PLAIN_STOP = {"the", "and", "for", "with", "this", "that", "shows", "show", "when", "page", "message", "user", "field",
               "customer", "value", "your", "are", "not", "has", "have", "can", "will"}


def _plain_words(text: str) -> set:
    return {w for w in re.findall(r"[a-z]{3,}", (text or "").lower()) if w not in _PLAIN_STOP}


def _cap(groups: List[List[Obligation]], limit: int,
         order: Dict[str, int]) -> Tuple[List[Obligation], List[List[Obligation]]]:
    """(kept obligations, groups that did not fit). Whole groups are kept (a boundary pair stays together). First the
    best group of each obligation type, so one type cannot crowd out another (e.g. a second message must not drop the
    only boundary pair), then the rest in rank order until `limit`. The requirement's main flow (its positive flow, or
    the negative that replaces it) ranks first. The groups left over come in rank order."""
    def rank(ig: Tuple[int, List[Obligation]]) -> Tuple[int, int, int]:
        o = ig[1][0]
        return (0 if o.data.get("_main") else order.get(o.kind, 5), -_rank_score(o), ig[0])

    ranked = sorted(enumerate(groups), key=rank)
    kept: List[Obligation] = []
    taken: set = set()
    seen_types: set = set()
    for i, g in ranked:
        if g[0].type in seen_types:
            continue
        seen_types.add(g[0].type)
        if len(kept) + len(g) <= limit:
            kept += g
            taken.add(i)
    for i, g in ranked:
        if i not in taken and len(kept) + len(g) <= limit:
            kept += g
            taken.add(i)
    return kept, [g for i, g in ranked if i not in taken]


def _rank_score(o: Obligation) -> int:
    return int(o.data.get("_score", 0))


def _number(rid: str, obls: List[Obligation]) -> List[Obligation]:
    counts: Dict[str, int] = {}
    for o in obls:
        counts[o.kind] = counts.get(o.kind, 0) + 1
        o.id = f"{rid}.{o.kind}.{counts[o.kind]}"
        for k in ("_score", "_main", "_claim"):
            o.data.pop(k, None)
    return obls


def _first_cite(r: Any) -> str:
    code = list(_get(r, "code") or [])
    return code[0] if code else "the task"


def _page_of(rt: List[Any], r: Any) -> Optional[str]:
    for t in rt:
        if _get(t, "page"):
            return _get(t, "page")
    pages = list(_get(r, "pages") or [])
    return pages[0] if pages else None


def _shown_live(rt: List[Any]) -> bool:
    """True when the live probe found, on the live page, a text the task quotes for this requirement (a target it created from
    the quoted text, shown). The code could not say what happens (an unclear requirement), but the page itself has the thing the
    task names, so there is something to check against the task's own words instead of a question for a person (seen live: a
    demo-content file said there was no "Shop Now" button, and the live page showed five)."""
    for t in rt:
        live = _get(t, "live") or {}
        if "found by the live probe from the text" in (_get(t, "note") or "") and live.get("visible"):
            return True
    return False


def _clarification(r: Any) -> Obligation:
    rid = _get(r, "id")
    return Obligation(requirement_id=rid, type="functional", kind="needs_clarification", level="must",
                      title=f"Ask what should happen: {_short(_get(r, 'text') or '')}", id=f"{rid}.needs_clarification.1",
                      hints=["write a case with `needs_clarification` holding the question, or explain in not_covered"],
                      reason=f"{rid} is unclear in the brief: {_get(r, 'unclear_reason') or 'no code says what happens'}")


def _navigation_hints(rt: List[Any]) -> List[str]:
    out: List[str] = []
    for t in rt:
        for step in _get(t, "navigation") or []:
            h = f"to reach {_get(t, 'id')}: {step}"
            if h not in out:
                out.append(h)
    return out[:4]


def _needs_data(rt: List[Any], rf: List[Any]) -> bool:
    if any(_get(t, "kind") == "list" or "{" in (_get(t, "page") or "") for t in rt):
        return True
    if any(f.kind == "url_param" and f.subtype == "filter" for f in rf):
        return True
    return any(_DATA_COND.search(c) for t in rt for c in (_get(t, "shown_when") or []))


def _setting_hints(rt: List[Any], rf: List[Any]) -> Tuple[List[str], List[str]]:
    """Preconditions for admin settings that gate the requirement's targets (with their default)."""
    ids = {_get(t, "id") for t in rt}
    hints, fids = [], []
    for f in rf:
        if f.kind not in ("setting", "limit") or not f.setting_path or not (set(f.target_ids) & ids):
            continue
        if f.subtype == "url_from_setting":
            hints.append(f"{', '.join(f.target_ids)} goes to a URL built from admin setting {f.setting_path} (default "
                         f"'{f.default}'): assert the parameter change, never the default as a literal")
        elif f.kind == "setting":
            state = "on" if f.default not in (None, "", "0") else "off unless set"
            hints.append(f"precondition: admin setting {f.setting_path} must be enabled (default {f.default!r}, {state}; "
                         f"{f.default_cite or f.cite})")
        else:
            continue
        fids.append(f.id)
    return hints, fids


def _positive(r: Any, rt: List[Any], rf: List[Any], data_names: List[str]) -> Obligation:
    rid = _get(r, "id")
    hints = _navigation_hints(rt)
    fids: List[str] = []
    for f in rf:
        if f.kind == "url_param" and f.subtype == "filter":
            hints.append(f"each listed item's `{f.param}`-filtered field {f.match.replace('_', ' ') if f.match else 'matches'}"
                         f" the value of `{f.param}` ({f.cite})")
            fids.append(f.id)
        elif f.kind == "url_param" and f.subtype == "form_get":
            hints.append(f"after submit the URL holds `{f.text}` ({f.cite})")
            fids.append(f.id)
        elif f.kind in ("title", "redirect") or (f.kind == "message" and f.subtype == "flash_success"):
            fids.append(f.id)
    sh, sf = _setting_hints(rt, rf)
    hints += sh
    fids += sf
    if _needs_data(rt, rf):
        hints.append("needs test data or a stated catalogue precondition"
                     + (f" (test data names: {', '.join(data_names)})" if data_names else ""))
    return Obligation(requirement_id=rid, type="functional", kind="positive_flow", level="must",
                      title=f"Positive: {_short(_get(r, 'text') or '')}", target_ids=[_get(t, "id") for t in rt],
                      page=_page_of(rt, r), fact_ids=sorted(set(fids)), hints=hints,
                      reason=f"every requirement needs its main flow ({_first_cite(r)})")


def _regression(r: Any, rt: List[Any], rf: List[Any]) -> Obligation:
    rid = _get(r, "id")
    ch = _get(r, "changed") or {}
    hints = []
    file = ch.get("file") if isinstance(ch, dict) else None
    if file:
        hints.append(f"changed code: {file}" + (f" lines {ch.get('lines')}" if ch.get("lines") else ""))
    diff = ch.get("diff") if isinstance(ch, dict) else None
    if isinstance(diff, dict):
        for sign, key in (("+", "added"), ("-", "removed")):
            for line in (diff.get(key) or [])[:2]:
                hints.append(f"{sign} {_short(str(line), 90)}")
    hints.append("assert the new behaviour; a removed text is asserted with negate")
    fids = [f.id for f in rf if file and f.cite.startswith(file + ":")]
    return Obligation(requirement_id=rid, type="regression", kind="changed_behaviour", level="must",
                      title=f"Regression: {_short(_get(r, 'text') or '')}", target_ids=[_get(t, "id") for t in rt],
                      page=_page_of(rt, r), fact_ids=fids, hints=hints,
                      reason=f"change-mode requirement ({file or _first_cite(r)})")


def _field_targets(rt: List[Any]) -> List[Any]:
    return [t for t in rt if _get(t, "kind") == "field"]


def _cite_ranges(codes: Iterable[str]) -> List[Tuple[str, int, int]]:
    from src.retrieval.evidence import parse_citation

    out = []
    for c in codes:
        p = parse_citation(str(c).strip().strip("[]`"))
        if p and p.kind == "code" and p.key:
            out.append((p.key, p.start or 1, p.end or p.start or 1))
    return out


def _cited_by(f: Any, ranges: List[Tuple[str, int, int]]) -> bool:
    """The fact's line (or one of its other lines) lies in a range the requirement cites."""
    for path, a, b in _cite_ranges([f.cite] + list(f.also_at)):
        if any(p == path and pa <= a and b <= pb for p, pa, pb in ranges):
            return True
    return False


def _negatives(r: Any, rt: List[Any], rf: List[Any], order: Dict[str, int]) -> List[List[Obligation]]:
    rid = _get(r, "id")
    out: List[List[Obligation]] = []
    field = _field_targets(rt)
    rcites = _cite_ranges(_get(r, "code") or [])
    for f in rf:
        kind = negative_kind(f)
        if not kind or _owner(f, order) != rid:
            continue
        if not (f.target_ids or rid in (f.cited_by or []) or _cited_by(f, rcites)):
            continue  # a message only reached by layout expansion is context, not an obligation
        tids = sorted(set(f.target_ids) | {_get(t, "id") for t in field}, key=_id_key) or [_get(t, "id") for t in rt][:2]
        hints = _navigation_hints([t for t in rt if _get(t, "id") in tids])
        if kind == "message_on_no_match":
            hints.append("use a value that matches nothing (generated, e.g. a random string)")
        elif kind == "message_on_invalid" and f.setting_path:
            hints.append(f"use a value that breaks {f.setting_path} (default {f.default}, {f.default_cite})")
        elif kind == "validation_rule":
            hints.append(f"enter a value that breaks rule `{f.value}` and submit; {f.note or ''}".strip())
        if f.conditions:
            hints.append(f"shown when: {f.conditions[0]}")
        if f.element or f.shown_at:
            hints.append(f"shown in {f.element or 'the element'} at {f.shown_at or f.cite}")
        expect = f"{f.text!r}" + ((" (cut the literal at its placeholder; the value is admin-set, never assert its default)"
                                   if f.setting_path else " (cut the literal at its placeholder)")
                                  if re.search(r"%\d|%s|%d", f.text) else "")
        hints.append(f"expect {expect}")
        o = Obligation(requirement_id=rid, type="negative", kind=kind, level="must",
                       title=f"Negative: shows {_short(f.text, 60)!r}", target_ids=tids, page=_page_of(rt, r),
                       fact_ids=[f.id], hints=hints, reason=f"message in code at {f.cite}", data={"_score": _score(f, rid)})
        out.append([o])
    return out


def _boundaries(r: Any, rt: List[Any], rf: List[Any], order: Dict[str, int],
                fields_of: Optional[Dict[str, set]] = None) -> List[List[Obligation]]:
    rid = _get(r, "id")
    fields = _field_targets(rt)
    if not fields:
        return []
    out: List[List[Obligation]] = []
    seen: set = set()
    limits = [f for f in rf if is_input_limit(f) and _owner(f, order, fields_of) == rid]
    for f in limits:
        key = f.setting_path or f.id
        if key in seen:
            continue
        seen.add(key)
        msgs = [g for g in rf if g.kind == "message" and f.setting_path and g.setting_path == f.setting_path]
        out.append(_pair(r, rt, f, _limit_field(f, fields, f.setting_path or f.text), msgs))
    # a message bound to a limit setting whose config line was not harvested: the default still gives the pair
    for g in rf:
        if g.kind == "message" and g.setting_path and g.setting_path not in seen and _owner(g, order, fields_of) == rid:
            val = _num(g.default)
            if isinstance(val, (int, float)) and re.search(r"length|len\b|chars", g.setting_path, re.I):
                seen.add(g.setting_path)
                out.append(_pair(r, rt, g, _limit_field(g, fields, g.setting_path), [g], value=val, name=g.setting_path))
    return out


_LIMIT_WORDS = {"min", "max", "minimum", "maximum", "length", "len", "limit", "size", "chars", "characters", "count",
                "minlength", "maxlength", "text", "value", "number", "num", "get", "is", "xml", "path", "config",
                "page", "locator", "getbyrole", "getbylabel", "getbyplaceholder", "textbox", "button", "input", "field",
                "box", "name", "the"}


def _name_words(text: str) -> set:
    t = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text or "")
    return {w for w in re.findall(r"[a-z0-9]+", t.lower()) if len(w) > 2 and w not in _LIMIT_WORDS}


def _limit_field(f: Any, fields: List[Any], name: str) -> Optional[Any]:
    """The field a limit applies to: the field the fact was found on; the only field of the requirement; the field whose
    name, locator or id shares a word with the setting / option name (`.../minimum_password_length` -> the password
    field); else None (the obligation then names the setting and leaves the field to the designer)."""
    hit = next((t for t in fields if _get(t, "id") in (f.target_ids or [])), None)
    if hit is not None:
        return hit
    if len(fields) == 1:
        return fields[0]
    leaf = (name or "").rsplit("/", 1)[-1]
    want = _name_words(leaf) or _name_words(name)
    scored = []
    for t in fields:
        have = _name_words(" ".join(str(_get(t, k) or "") for k in ("name", "locator", "id_attr", "name_attr")))
        scored.append((len(want & have), t))
    best = max(s for s, _ in scored)
    winners = [t for s, t in scored if s == best]
    return winners[0] if best > 0 and len(winners) == 1 else None


def _num(v: Any) -> Any:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return int(f) if f.is_integer() else f


def _boundary_title(measure: str, side: str, kind: str, n: Any, name: str) -> str:
    """A human sentence for a boundary obligation: the real action a tester takes and its real consequence, not the
    bare numbers (seen live: a title of "Boundary: length 12 for quantity (max 12)" meant nothing to a reviewer who
    cannot see the obligation's own fields; a title is what they read, so it must say what was typed and what
    happened to it, not cite the measurement alone)."""
    word = "length" if measure == "length" else "value"
    limit_word = "maximum" if side == "max" else "minimum"
    if kind == "limit_at":
        return f"Entering the {limit_word} allowed {word} ({n}) for {name} is accepted"
    off = "one more than" if side == "max" else "one less than"
    return f"Entering {off} the {limit_word} allowed {word} ({n}) for {name} is rejected"


def _pair(r: Any, rt: List[Any], f: Any, field: Any, msgs: List[Any], value: Any = None,
          name: Optional[str] = None) -> List[Obligation]:
    rid = _get(r, "id")
    n = f.value if value is None else value
    name = name or f.setting_path or f.text
    side = limit_side(f.text if value is None else name)
    measure = _measure(f) if value is None else "length"
    fid = field and _get(field, "id")
    fids = [f.id] + [g.id for g in msgs if g.id != f.id]
    src = f.default_cite or f.cite
    admin = f"; admin setting {f.setting_path}, default {n}" if f.setting_path else ""
    msg = f"; outside the limit expect {msgs[0].text!r} (cut at its placeholder)" if msgs else ""
    base = _navigation_hints([t for t in rt if _get(t, "id") == fid] or rt)
    sides = [("limit_below", n - 1, "rejected / below the limit"), ("limit_at", n, "accepted")] if side == "min" else \
        [("limit_at", n, "accepted"), ("limit_above", n + 1, "rejected / above the limit")]
    out = []
    for kind, v, what in sides:
        if measure == "length" and v < 0:
            continue
        # a limit whose violation has a known message is the stronger test: ranked first among equals
        data = {measure: v, "limit": n, "side": side, "_score": _score(f, rid) + (5 if msgs else 0)}
        where = fid or f"the field {name} applies to (code does not tie it to one mapped field)"
        hint = (f"type a value of {measure} {v} in {where} ({'limit-1' if v == n - 1 else 'limit+1' if v == n + 1 else 'the limit'}"
                f"{admin}): {what}")
        out.append(Obligation(requirement_id=rid, type="boundary", kind=kind, level="must",
                              title=_boundary_title(measure, side, kind, n, name), target_ids=[fid] if fid else [],
                              page=_get(field, "page") or _page_of(rt, r), fact_ids=fids,
                              hints=base + [hint + (msg if kind != "limit_at" else "")],
                              reason=f"{side} {measure} {n} at {src}", data=data))
    return out


def _params(t: Any) -> List[str]:
    found: List[str] = []
    for text in list(_get(t, "shown_when") or []) + list(_get(t, "state") or []):
        for m in _PARAM_COND.finditer(text):
            p = next(g for g in m.groups() if g)
            if p not in found:
                found.append(p)
    return found


def _states(r: Any, rt: List[Any], rf: List[Any]) -> List[List[Obligation]]:
    rid = _get(r, "id")
    out: List[List[Obligation]] = []
    for t in rt:
        params = _params(t)
        if not (_get(t, "state") and params):
            continue
        tid, page = _get(t, "id"), _get(t, "page")
        fids = [f.id for f in rf if tid in f.target_ids and f.kind in ("setting", "url_param", "label")]
        q = " or ".join(f"?{p}=<value>" for p in params)
        cond = (_get(t, "shown_when") or ["(state)"])[0]
        cite = (_get(t, "code") or [""])[0]
        hid = Obligation(requirement_id=rid, type="ui", kind="state_hidden_without", level="should",
                         title=f"State: {_get(t, 'name') or tid} is not shown without {q}", target_ids=[tid], page=page,
                         fact_ids=fids, hints=[f"open {page} without {', '.join(params)}: {tid} is hidden"],
                         reason=f"rendered only when {cond} ({cite})")
        shown = Obligation(requirement_id=rid, type="functional", kind="state_shown_with", level="should",
                           title=f"State: {_get(t, 'name') or tid} is shown with {q}", target_ids=[tid], page=page,
                           fact_ids=fids, hints=[f"first create the state: open {page}{q.split(' or ')[0]} (or use the "
                                                 f"page's filter); then {tid} is visible"] + list(_get(t, "state") or []),
                           reason=f"rendered only when {cond} ({cite})")
        out.append([hid, shown])
    return out


def _toggles(r: Any, rt: List[Any], claimed: set) -> List[List[Obligation]]:
    rid = _get(r, "id")
    out: List[List[Obligation]] = []
    for t in rt:
        tid = _get(t, "id")
        nav = [s for s in (_get(t, "navigation") or []) if _CLICKY.match(s) and not _OTHER_PAGE.search(s)]
        trigger = sorted(set(_TARGET_REF.findall(" ".join(nav + list(_get(t, "state") or [])))) - {tid}, key=_id_key)
        key = ("toggle", tuple(trigger) if trigger else nav[0].lower(), _get(t, "page")) if nav else None
        if not nav or key in claimed:
            continue
        claimed.add(key)
        out.append([Obligation(requirement_id=rid, type="ui", kind="toggle_reveals", level="should",
                               title=f"UI: {nav[0]} reveals {_get(t, 'name') or tid}", target_ids=trigger + [tid],
                               page=_get(t, "page"), hints=[f"before: {tid} is hidden", f"{nav[0]}", f"after: {tid} is visible"],
                               reason=f"the map reaches {tid} only through: {'; '.join(nav)}", data={"_claim": [key]})])
    return out


def _submit_button(fld: Any, buttons: List[Any]) -> Optional[Any]:
    """The button that submits the field's form: on the same page, not the trigger that reveals the field, a submit
    button by its locator or name when there are several."""
    trig = " ".join(list(_get(fld, "navigation") or []) + list(_get(fld, "state") or []))
    cands = [b for b in buttons if _get(b, "page") == _get(fld, "page") and not re.search(
        r"\b" + re.escape(_get(b, "id")) + r"\b", trig) and not _locator_named_in(b, trig)]
    subm = [b for b in cands if re.search(r"submit", f"{_get(b, 'locator') or ''} {_get(b, 'name') or ''}", re.I)]
    if subm:
        return subm[0]
    return cands[0] if len(cands) == 1 else None


def _locator_named_in(b: Any, text: str) -> bool:
    """A navigation step that names the button by its CSS (`click the icon (button.action-open)`)."""
    for m in re.finditer(r"""['"]([.#]?[\w-]+(?:[.#][\w-]+)+|[\w-]+\.[\w-]+)['"]""", _get(b, "locator") or ""):
        if m.group(1) in text:
            return True
    return False


def _accessibility(r: Any, rt: List[Any], rf: List[Any], claimed: set) -> Tuple[List[List[Obligation]], List[List[Obligation]]]:
    rid = _get(r, "id")
    must: List[List[Obligation]] = []
    should: List[List[Obligation]] = []
    labels = {tid: f for f in rf if f.kind == "label" for tid in f.target_ids}
    seen_loc: set = set()
    for t in rt:
        tid, kind = _get(t, "id"), _get(t, "kind")
        if kind not in ("field", "button", "link") or ("name", tid) in claimed:
            continue
        loc = re.sub(r"\s+", "", _get(t, "locator") or "")
        if loc and (kind, _get(t, "page"), loc) in seen_loc:
            continue  # same locator on the same page: Playwright cannot tell them apart, one obligation covers all
        seen_loc.add((kind, _get(t, "page"), loc))
        if kind == "field" and _HIDDEN_INPUT.search(
                " ".join([_get(t, "locator") or "", _get(t, "name") or "", *( _get(t, "code") or [])])):
            continue  # hidden inputs have no accessible name to check
        f = labels.get(tid)
        missing = f is not None and f.value == "missing"
        if kind == "link" and not missing:
            continue
        claimed.add(("name", tid))
        claim = {"_claim": [("name", tid)]}
        okind = "label_present" if kind == "field" else "accessible_name"
        name = _get(t, "name") or tid
        if missing:
            o = Obligation(requirement_id=rid, type="ui", kind=okind, level="must",
                           title=f"{name} has no label a screen reader can announce (should have one)", target_ids=[tid], page=_get(t, "page"),
                           fact_ids=[f.id], hints=[f"check that {tid} exposes an accessible name; code gives none ({f.cite}): "
                                                   "report it as a defect (WCAG 4.1.2)"],
                           reason=f"no label, aria-label, title, placeholder or text in code at {f.cite}", data=dict(claim))
            must.append([o])
            continue
        hint = (f"{tid} is named {f.text!r} ({f.value}, {f.cite})" if f is not None and f.text
                else "accessible name not checked by code" if f is None else f"{tid}'s name is computed from data")
        should.append([Obligation(requirement_id=rid, type="ui", kind=okind, level="should",
                                  title=f"{name} has a label a screen reader can announce", target_ids=[tid], page=_get(t, "page"),
                                  fact_ids=[f.id] if f is not None else [], hints=[hint],
                                  reason=f"input/button target {tid} ({(_get(t, 'code') or [''])[0]})", data=dict(claim))])
    fields = [t for t in rt if _get(t, "kind") == "field"]
    buttons = [t for t in rt if _get(t, "kind") == "button"]
    for fld in fields:
        tid = _get(fld, "id")
        btn = _submit_button(fld, buttons)
        if btn is None or ("enter", tid) in claimed:
            continue
        claimed.add(("enter", tid))
        should.append([Obligation(requirement_id=rid, type="ui", kind="keyboard_submit", level="should",
                                  title=f"Pressing Enter in {_get(fld, 'name') or tid} submits the form like clicking "
                                        f"{_get(btn, 'name') or _get(btn, 'id')}",
                                  target_ids=[tid, _get(btn, "id")], page=_get(fld, "page"),
                                  hints=[f"fill {tid}, press Enter: same result as clicking {_get(btn, 'id')}"],
                                  reason=f"field {tid} and submit button {_get(btn, 'id')} on {_get(fld, 'page')}",
                                  data={"_claim": [("enter", tid)]})])
    return must, should


# ----------------------------------------------------------------------------------------------------------------------
# prompt and coverage
# ----------------------------------------------------------------------------------------------------------------------
def obligations_for_prompt(obls: Sequence[Any]) -> List[Dict[str, Any]]:
    """Compact obligations for the designer prompt (empty fields dropped)."""
    out = []
    for o in obls:
        o = o if isinstance(o, Obligation) else Obligation.model_validate(o)
        d: Dict[str, Any] = {"id": o.id, "type": o.type, "level": o.level, "title": o.title}
        for k, v in (("targets", o.target_ids), ("page", o.page), ("facts", o.fact_ids), ("hints", o.hints),
                     ("data", o.data), ("why", o.reason)):
            if v:
                d[k] = v
        out.append(d)
    return out


def _case_targets(case: Any) -> set:
    out = set(_get(_get(case, "trace") or {}, "ui_target_ids") or [])
    for s in _get(case, "steps") or []:
        if _get(s, "target"):
            out.add(_get(s, "target"))
    for a in _get(case, "assertions") or []:
        if _get(a, "target"):
            out.add(_get(a, "target"))
    return out


def _case_type(case: Any) -> str:
    t = str(_get(case, "type") or "functional").strip().lower()
    return TYPE_ALIASES.get(t, t)


def _fills(case: Any) -> List[str]:
    """The literal values the case types (`{{chars:N}}` counts as N characters; other generated `{{...}}` values are left out)."""
    from src.qa_gen.agentic.models import CHARS_PLACEHOLDER, filler_text

    out: List[str] = []
    for s in _get(case, "steps") or []:
        d = _get(s, "data")
        if _get(s, "action") not in ("fill", "type") or d is None:
            continue
        m = CHARS_PLACEHOLDER.fullmatch(str(d).strip())
        if m:
            out.append(filler_text(int(m.group(1))))
        elif "{{" not in str(d):
            out.append(str(d))
    return out


def _boundary_hit(o: Obligation, fills: List[str]) -> Optional[bool]:
    """Whether the case types the obligation's boundary: a value boundary compares the typed number, a length boundary
    the typed length. None when the obligation has no boundary or the case types nothing."""
    if not fills:
        return None
    if "value" in o.data:
        want = _num(o.data["value"])
        return want is not None and any(_num(x.strip()) == want for x in fills)
    if "length" in o.data:
        return any(len(x) == int(o.data["length"]) for x in fills)
    return None


def infer_covers(case: Any, obligations: Sequence[Any]) -> List[str]:
    """Obligations a case without `covers` most likely meets: same requirement and type, then the best match on facts,
    targets and (boundary) the length typed. Lets old-style designer output be checked for coverage."""
    obls = [o if isinstance(o, Obligation) else Obligation.model_validate(o) for o in obligations]
    reqs = set(_get(case, "requirement_ids") or [])
    ctype = _case_type(case)
    if _get(case, "needs_clarification"):
        hit = [o.id for o in obls if o.kind == "needs_clarification" and o.requirement_id in reqs]
        if hit:
            return sorted(hit)
    cands = [o for o in obls if o.requirement_id in reqs and o.type == ctype and o.kind != "needs_clarification"]
    if not cands:
        return []
    facts = {str(_get(a, "fact")) for a in _get(case, "assertions") or [] if _get(a, "fact")}
    targets = _case_targets(case)
    fills = _fills(case)
    scored = []
    for o in cands:
        s = 3 * len(facts & set(o.fact_ids)) + len(targets & set(o.target_ids))
        if o.type == "boundary":
            hit = _boundary_hit(o, fills)
            if hit:
                s += 5
            elif hit is False:
                s -= 2
        scored.append((s, o))
    best = max(s for s, _ in scored)
    if best <= 0:
        return [cands[0].id] if len(cands) == 1 else []
    return sorted(o.id for s, o in scored if s == best)


# words a not_covered reason uses for an obligation kind (the reason then explains only obligations of that kind)
_KIND_WORDS = {
    "positive_flow": r"positive|main\s+flow|happy\s+path|working\s+flow",
    "message_on_no_match": r"no[\s-]+match|empty|no\s+results?|nothing\s+found",
    "message_on_invalid": r"invalid|error\s+message|validation\s+message|rejected",
    "message_on_error": r"error\s+message|server\s+error|exception|fails?\b",
    "validation_rule": r"validation|validator|\brule\b",
    "limit_below": r"below\s+the\s+(?:minimum|limit)|shorter|fewer|under\s+the\s+(?:minimum|limit)|limit[-\s]?1\b",
    "limit_at": r"at\s+the\s+limit|exactly|boundary\s+value",
    "limit_above": r"above\s+the\s+(?:maximum|limit)|longer|more\s+than|exceed|truncat|over\s+the\s+(?:maximum|limit)|"
                   r"limit\s?\+\s?1\b|cannot\s+be\s+typed",
    "state_shown_with": r"state|parameter|\?\w+=",
    "state_hidden_without": r"state|parameter|\?\w+=",
    "toggle_reveals": r"toggle|reveal|hidden\s+form|opens?\s+the",
    "accessible_name": r"accessib|aria|screen\s*reader|accessible\s+name",
    "label_present": r"accessib|aria|label|screen\s*reader",
    "keyboard_submit": r"keyboard|enter\s+key|press(?:ing)?\s+enter",
    "changed_behaviour": r"regression|changed|change\s+mode|diff",
}
_WHOLE = {"*", "all", "whole", "requirement"}


_OBLIGATION_ID = re.compile(r"(?<![\w.])[A-Za-z]\w*\.(?:" + "|".join(sorted(_KIND_WORDS) + ["needs_clarification"])
                            + r")\.\d+(?![\w])")


def _explains_kind(o: Obligation, reason: str) -> bool:
    """A reason that names no obligation id speaks about this obligation: its kind's words, or (a boundary) its value.
    Obligation ids are removed first (`R2.positive_flow.1` is not the word 'positive')."""
    reason = _OBLIGATION_ID.sub(" ", reason)
    rx = _KIND_WORDS.get(o.kind)
    if rx and re.search(rx, reason, re.I):
        return True
    if o.type == "boundary":
        v = o.data.get("length", o.data.get("value"))
        return v is not None and re.search(rf"(?<![\d.]){re.escape(str(v))}(?![\d.])", reason) is not None
    return False


def _explained(o: Obligation, not_covered: Sequence[Any], cases: Sequence[Any],
               covered: Optional[Dict[str, List[str]]] = None) -> Optional[str]:
    """Why an uncovered obligation is acceptable. A not_covered entry explains an obligation when it names it: its
    `obligation_id` (and then exactly that obligation) or its id in the reason. An entry that names no obligation id
    (`obligation_id` empty) explains the whole requirement only when it says so (`obligation_id` '*' / 'all') or when
    no case is written for the requirement at all; otherwise only the obligations whose kind (or boundary value) the
    reason speaks of, and never the main positive flow unless the reason names it. An entry whose reason names any
    obligation id (this requirement's or another's) speaks about those obligations only."""
    rid = o.requirement_id
    r_cases = [c for c in cases if rid in (_get(c, "requirement_ids") or []) and not _get(c, "needs_clarification")]
    r_covered = any(ids for oid, ids in (covered or {}).items() if oid.startswith(rid + "."))
    for n in not_covered or []:
        nrid, reason = _get(n, "requirement_id"), str(_get(n, "reason") or "")
        oid = str(_get(n, "obligation_id") or "").strip()
        if oid == o.id or re.search(r"(?<![\w.])" + re.escape(o.id) + r"(?![\w])", reason):
            return f"not_covered: {_short(reason, 80)}"
        whole = oid.lower() in _WHOLE
        if nrid != rid or (oid and not whole) or (not whole and _OBLIGATION_ID.search(reason)):
            continue
        if whole or not (r_cases or r_covered):
            return f"not_covered (whole requirement): {_short(reason, 80)}"
        if _explains_kind(o, reason):
            return f"not_covered ({o.kind}): {_short(reason, 80)}"
    for c in cases:
        if _get(c, "needs_clarification") and rid in (_get(c, "requirement_ids") or []):
            return f"needs_clarification in {_get(c, 'id')}"
    return None


def check_coverage(cases: Sequence[Any], obligations: Sequence[Any],
                   not_covered: Optional[Sequence[Any]] = None) -> Dict[str, Any]:
    """{problems, warnings, covered: {obligation id: [case ids]}, inferred: {case id: [ids]}, explained: {id: why}}.
    Problems: `obligation_not_covered` (a must obligation no case covers and nothing explains), `unknown_obligation` (a
    case covers an id that does not exist). Warnings: the same for should obligations, `covers_type_mismatch`."""
    obls = [o if isinstance(o, Obligation) else Obligation.model_validate(o) for o in obligations]
    by_id = {o.id: o for o in obls}
    problems: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    covered: Dict[str, List[str]] = {o.id: [] for o in obls}
    inferred: Dict[str, List[str]] = {}
    for c in cases:
        cid = str(_get(c, "id") or "")
        claims = [str(x) for x in (_get(c, "covers") or [])]
        if not claims:
            claims = infer_covers(c, obls)
            if claims:
                inferred[cid] = claims
        for oid in claims:
            o = by_id.get(oid)
            if o is None:
                problems.append({"case": cid, "code": "unknown_obligation", "item": oid,
                                 "detail": f"{oid} is not one of the planned obligations"})
                continue
            if _case_type(c) != o.type:
                warnings.append({"case": cid, "code": "covers_type_mismatch", "item": oid,
                                 "detail": f"case type {_get(c, 'type')!r} covers a {o.type} obligation"})
            if o.kind == "positive_flow" and _case_type(c) == "ui":
                # the main flow of a requirement is a behaviour: a case about what is shown or named is not that case
                warnings.append({"case": cid, "code": "positive_flow_needs_functional_case", "item": oid,
                                 "detail": f"{oid} is the requirement's main flow; a {_case_type(c)} case does not cover it. Write a "
                                           "`functional` case that does what the requirement says and checks the outcome (keep this "
                                           "one as an extra check, or retype it `functional` if it already does that)"})
                continue
            covered[oid].append(cid)
    explained: Dict[str, str] = {}
    for o in obls:
        if covered[o.id]:
            continue
        why = _explained(o, not_covered or [], cases, covered)
        if why:
            explained[o.id] = why
            continue
        entry = {"case": "", "code": "obligation_not_covered", "item": o.id,
                 "detail": f"{o.level} {o.type} obligation not covered: {o.title}"}
        (problems if o.level == "must" else warnings).append(entry)
    return {"problems": problems, "warnings": warnings, "covered": covered, "inferred": inferred, "explained": explained}
