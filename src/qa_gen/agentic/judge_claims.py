from __future__ import annotations

"""Stage 4b, after the judge: code checks the judge's claims against what code itself established, and overrules the
claims the evidence refutes.

Why: the judge is a small model with no tools. In live runs it kept rejecting assertions the code gates had already
proved, with claims the evidence contradicts, the same ones run after run:
- "the cited line is the rule definition, not the message shown for <field>" (a validator writes one rule message next
  to every field with the rule; code linked the field to the rule);
- "the steps do not fill or leave the fields empty" (a page opens with its fields empty: submitting at once IS the empty
  case);
- "the text has a placeholder %1 / only shows the title text" (code cut the literal at the placeholder; a title is an
  accessible name);
- "the preconditions do not name the setting a/b/c" (they do).
Each false claim sent a correct case back to the designer, whose rewrite often broke it (new gate problems), and the case
ended as `revise`: never executed.

What code can prove, per assertion: its expected literal is written on its cited lines, and the fact it names belongs to
its target (or to the field its message target belongs to); per case: which fields a step fills before the submit, and
which settings the preconditions name. A claim is overruled only when it is one of the kinds below, every kind found in
it is refuted, and it says nothing code cannot decide (store data, a branch, navigation, a locator, priority ...): an
unknown claim always stands. Every overruled claim is kept in the verdict (`overruled_by_code`, with the reason), so a
person can audit it; the designer never sees it.
"""

import re
from typing import Any, Dict, List, Optional, Sequence, Set

from src.qa_gen.agentic.context_checks import _CITE_PARTS, RepoAtCommit

_AID = re.compile(r"\bA\d+\b")
_BAD_MARK = re.compile(r"bad[_ ]assertion|does not follow (?:the|its) source|assertion_id", re.I)
# an admin setting path (section/group/field), never a file path (`lib/web/mage/validation.js`)
_SETTING_PATH = re.compile(r"(?<![\w/.@-])[a-z][a-z0-9_]*/[a-z0-9_]+/[a-z0-9_]+(?![\w/.@-])")

# claim kinds code can check
CLAIM_TEXT = re.compile(
    r"rule definition|\bdefinition\b|\bgeneric\b|placeholder|%\d|\{\d\}|does(?: not|n't) (?:say|show|state|contain|"
    r"include|mention)|not the message|only (?:shows?|sets?|defines?|says?)|does(?: not|n't) (?:exactly )?match|"
    r"(?:title|label|placeholder) text|does not account", re.I)
CLAIM_EMPTY = re.compile(
    r"(?:do(?:es)? not|don't|doesn't|never|without|no step)\s+(?:\w+\s+){0,3}?(?:fill|leav|set up the empty|interact|"
    r"enter|type|clear)|precondition is empty|empty state|set up the empty", re.I)
CLAIM_SETTING = re.compile(r"admin (?:settings?|preconditions?|config)|\bsettings?\b|\bconfig(?:uration)?\b", re.I)
# "the case fills the wrong fields": a test of one empty field fills the OTHER fields on purpose (seen live: "C3 expects the
# Content message but filled Name and Email instead of Content" on the empty-Content case)
CLAIM_WRONG_FILL = re.compile(
    r"\bfill(?:s|ed|ing)?\b[^.;]{0,100}?\binstead of\b|\b(?:fill(?:s|ed)?|typ(?:es|ed)) (?:in )?the wrong (?:fields?|inputs?)|"
    r"\bwrong fields?\b", re.I)
# "pressing Enter in the field does not submit the form": it does in a single-line field (HTML implicit submission), not
# in a textarea (seen live: two correct keyboard-submit cases held back for this)
CLAIM_ENTER = re.compile(
    r"\benter\b[^.;]{0,140}?\b(?:does not|doesn't|do not|don't|will not|won't|cannot|can't|never)\s+(?:\w+\s+){0,2}"
    r"submit", re.I)
SINGLE_LINE_TYPES = {"text", "email", "password", "search", "tel", "url", "number", "date", "datetime-local", "month",
                     "week", "time"}
# anything code cannot decide: the claim stands
UNDECIDABLE = re.compile(
    r"store data|made[- ]up|test data|data_dependency|map[_ ]warning|ambiguous|other templates?|wrong (?:element|target|"
    r"field|page|locator)|duplicate|priority|negat|\bbranch|only when|unless|navigat|stale|time ?out|coverage|weaker|"
    r"partial|redirect|\burl\b|\bcount\b|derived|formula|invalid value|valid value|out of stock|logged|login|session|"
    r"cookie|ajax|hidden|not visible|disabled|another case|instead of|should (?:also )?(?:check|test|verify)", re.I)

# assertions about the page as it loads: they need no user action first
PAGE_LOAD_KINDS = {"accessible_name", "visible", "role", "attribute", "enabled", "disabled", "label_present"}
REQUIRED_RULES = {"required", "required-entry", "validate-required"}
TEXT_READS = {"text_contains", "text_equals", "each_text_matches"}
# fact kind -> the assertion kinds that read what the fact states
READS = {"validation": TEXT_READS, "message": TEXT_READS, "title": TEXT_READS,
         "label": {"accessible_name", "attribute", "label_present"}}
FILL_ACTIONS = {"fill", "type", "select", "check", "press", "set_input_files", "upload"}
SUBMIT_ACTIONS = {"click", "press", "submit"}


def _cited_text(ref: Optional[str], repo: RepoAtCommit) -> Optional[str]:
    m = _CITE_PARTS.match((ref or "").strip().strip("[]`").strip())
    if not m:
        return None
    lines = repo.lines(m.group("path"))
    if not lines:
        return None
    a, b = int(m.group("a")), min(int(m.group("b") or m.group("a")), len(lines))
    return "\n".join(lines[a - 1:b])


def _targets(m: Any) -> Dict[str, Any]:
    return {t.id: t for t in getattr(m, "targets", []) or []}


def _fact(cs: Any, fid: Optional[str]) -> Optional[Dict[str, Any]]:
    if not fid:
        return None
    for f in cs.facts or []:
        f = f if isinstance(f, dict) else f.model_dump()
        if f.get("id") == fid:
            return f
    return None


def assertion_evidence(a: Any, cs: Any, m: Any, repo: RepoAtCommit) -> Dict[str, Any]:
    """What code established about one assertion:
    `text_on_cited_line` (True / False; None when there is no literal or no kb citation), `fact`, `rule` (a validation
    fact's rule), `fact_belongs_to` (the assertion's target, or the field its message target belongs to, when the fact
    lists it; None when it does not), `field` (the field of a message target)."""
    from src.qa_gen.agentic.design_checks import _expected_str, has_value, literal_fragments

    out: Dict[str, Any] = {"text_on_cited_line": None, "fact": None, "rule": None, "fact_belongs_to": None, "field": None}
    t = _targets(m).get(a.target or "")
    if t is not None and getattr(t, "for_target", None):
        out["field"] = t.for_target
    if a.source == "kb" and a.ref and a.expected not in (None, ""):
        text = _cited_text(a.ref, repo)
        frags = literal_fragments(_expected_str(a.expected), a.kind)
        if text is not None and frags:
            out["text_on_cited_line"] = all(has_value(text, f) for f in frags)
    f = _fact(cs, a.fact)
    if f is not None:
        out["fact"] = f.get("id")
        if f.get("kind") == "validation":
            out["rule"] = f.get("value")
        owners = set(f.get("target_ids") or [])
        for x in (a.target, out["field"]):
            if x and x in owners:
                out["fact_belongs_to"] = x
                break
    return out


def evidence_lines(c: Any, cs: Any, m: Any, repo: RepoAtCommit) -> List[str]:
    """What code verified about a case's assertions, in words, for the judge (it may not dispute these)."""
    out: List[str] = []
    for a in c.assertions:
        ev = assertion_evidence(a, cs, m, repo)
        bits = []
        if ev["text_on_cited_line"]:
            bits.append(f"the expected text is written on the cited line ({a.ref})")
        if ev["fact"] and ev["fact_belongs_to"]:
            what = f"rule `{ev['rule']}`" if ev["rule"] else "it"
            whose = (f"{ev['fact_belongs_to']}, the field of {a.target}" if ev["fact_belongs_to"] == ev["field"]
                     else ev["fact_belongs_to"])
            bits.append(f"fact {ev['fact']} ({what}) belongs to {whose}")
        if bits:
            out.append(f"{a.id}: " + "; ".join(bits))
    return out


def _filled_before_submit(c: Any, m: Any) -> Set[str]:
    """Target ids (and locators) a step fills before the case's last submit-like step."""
    steps = list(c.steps)
    last = max((i for i, s in enumerate(steps) if s.action in SUBMIT_ACTIONS), default=len(steps))
    targets = _targets(m)
    out: Set[str] = set()
    for s in steps[:last]:
        if s.action in FILL_ACTIONS and (s.data or "").strip():
            for x in (s.target, s.locator):
                if x:
                    out.add(x)
                    t = targets.get(x)
                    if t is not None and t.locator:
                        out.add(t.locator)
    return out


def _needs_no_action(a: Any, m: Any) -> bool:
    t = _targets(m).get(a.target or "")
    if a.kind not in PAGE_LOAD_KINDS or t is None:
        return False
    return not (t.navigation or t.state or getattr(t, "runtime", False))


def _empty_refuted(c: Any, ids: Sequence[str], cs: Any, m: Any, repo: RepoAtCommit) -> Optional[str]:
    """The claim "the steps do not fill / leave empty / interact" is refuted when every assertion it is about checks
    either the page as it loads (no action needed) or a `required` rule's message for a field no step fills before the
    submit (an untouched field IS empty)."""
    filled = _filled_before_submit(c, m)
    targets = _targets(m)
    for a in [a for a in c.assertions if a.id in ids]:
        if _needs_no_action(a, m):
            continue
        ev = assertion_evidence(a, cs, m, repo)
        field = ev["field"]
        ft = targets.get(field or "")
        if (ev["rule"] in REQUIRED_RULES and field and ev["fact_belongs_to"]
                and field not in filled and not (ft is not None and ft.locator in filled)):
            continue
        return None
    return ("a page opens with its fields empty: the case submits without filling the fields whose `required` message "
            "it checks, and its other checks need no action")


def _text_refuted(c: Any, ids: Sequence[str], cs: Any, m: Any, repo: RepoAtCommit) -> Optional[str]:
    """The claim "the source does not say it / it is a definition / a placeholder / not for this field" is refuted when,
    for every assertion it is about, code found the expected text on the cited line and the named fact belongs to the
    assertion's target (or its field)."""
    targets = _targets(m)
    for a in [a for a in c.assertions if a.id in ids]:
        ev = assertion_evidence(a, cs, m, repo)
        if not ev["text_on_cited_line"] or not ev["fact"] or not ev["fact_belongs_to"]:
            return None
        f = _fact(cs, ev["fact"]) or {}
        t = targets.get(a.target or "")
        reads = READS.get(str(f.get("kind")))
        # the assertion must read what the fact is: a message as the text of its own element (never a field's value),
        # a label as the accessible name; other fact kinds (a URL parameter, a limit) need more than a literal on a line
        if reads is None or a.kind not in reads or (t is not None and t.kind == "field" and a.kind in TEXT_READS):
            return None
    return ("code found the expected text on the cited line, and the fact belongs to the checked element (a validator "
            "rule's message is written next to every field with the rule; a text is checked up to its placeholder)")


def _case_settings(c: Any, m: Any, cs: Any = None) -> Set[str]:
    """The admin settings the case's targets (and the fields of its message targets) depend on: from the map's
    `config_dependent` list and from the harvested setting facts of those targets."""
    targets = _targets(m)
    ids = set(c.trace.ui_target_ids) | {a.target for a in c.assertions if a.target} | {s.target for s in c.steps if s.target}
    ids |= {targets[t].for_target for t in list(ids) if t in targets and targets[t].for_target}
    out: Set[str] = set()
    for x in (getattr(m, "validation", None) or {}).get("config_dependent") or []:
        if isinstance(x, dict) and x.get("target") in ids:
            out |= {d.get("setting") for d in x.get("defaults") or [] if isinstance(d, dict) and d.get("setting")}
    for f in (getattr(cs, "facts", None) or []):
        f = f if isinstance(f, dict) else f.model_dump()
        if f.get("setting_path") and set(f.get("target_ids") or []) & ids:
            out.add(f["setting_path"])
    return out


def _setting_refuted(c: Any, text: str, m: Any, cs: Any = None) -> Optional[str]:
    """The claim "the preconditions do not name the admin setting" is refuted when every setting it names (else every
    setting the map ties the case's targets to) is in the preconditions or the setup. No setting known: it stands."""
    paths = set(_SETTING_PATH.findall(text)) or _case_settings(c, m, cs)
    if not paths:
        return None
    said = " ".join([*(c.preconditions or []), *[str(x) for x in (c.setup or [])]])
    return "the preconditions name every admin setting involved" if all(p in said for p in paths) else None


def _enter_refuted(c: Any, m: Any) -> Optional[str]:
    """The claim "Enter does not submit" is refuted when every Enter the case presses is in a single-line field (its input
    type from the template is text, email, password ...): HTML submits a form on Enter there (implicit submission)."""
    targets = _targets(m)
    by_loc = {t.locator: t for t in targets.values() if t.locator}
    presses = [s for s in c.steps if s.action == "press" and str(s.data or "").strip().lower() == "enter"]
    if not presses:
        return None
    kinds = []
    for s in presses:
        t = targets.get(s.target or "") or by_loc.get(s.locator or "")
        typ = str(((getattr(t, "constraints", None) or {}).get("type") or "")).lower() if t is not None else ""
        if t is None or t.kind != "field" or typ not in SINGLE_LINE_TYPES:
            return None
        kinds.append(typ)
    return (f"Enter is pressed in a single-line field (input type {', '.join(sorted(set(kinds)))}): HTML submits the form "
            "on Enter there (implicit submission); only a textarea does not")


# "the checks contradict each other" (seen live: a toggle case that shows a panel after one click and hides it after the next
# was held back as "visible and hidden on the same element")
CLAIM_CONTRADICT = re.compile(r"contradict|conflict|mutually exclusive|both (?:visible|shown|displayed) and (?:hidden|not)|"
                              r"(?:visible|shown) and (?:hidden|not visible) (?:at|in) the same|cannot (?:both )?hold|opposite", re.I)
_OTHER_ISSUE = re.compile(r"wrong (?:element|target|locator|page)|not the (?:tab|element|button)|missing|does not (?:click|open)|"
                          r"navigat|precondition|source|citation|locator", re.I)


def _contradiction_refuted(c: Any) -> Optional[str]:
    """The claim "two checks contradict" is refuted when no two visible / hidden checks of one element are made at the same
    moment with opposite states (each check is made after its `after_step`, or after the last step)."""
    from src.qa_gen.agentic.design_checks import contradicting_pairs

    if contradicting_pairs(c):
        return None
    return ("no two checks of one element ask for opposite states at the same moment: each check is made after its own step "
            "(`after_step`), so showing a panel and hiding it again is a toggle, not a contradiction")


# "the locator matches several elements" (seen live: a case clicking the Menu button was held back because the template has two
# copies). The executor is never given the locator: it gets the words the live probe found for the element, and the probe says
# how many copies are shown. A claim stands only when two copies are shown at once, or the probe has no words for the element.
CLAIM_AMBIGUOUS = re.compile(r"ambigu|match(?:es)? (?:multiple|several|more than one|\d+) |several elements|multiple elements|"
                             r"first-match|without a (?:specific |exact )?locator|which (?:one|element|button|of the)", re.I)
_OTHER_AMBIG = re.compile(r"wrong (?:element|page)|does not (?:click|open)|navigat|precondition|citation", re.I)
# "the case does not check X; R1 is covered by C5": a claim that asks for a check another case of this set already makes
CLAIM_COVERED = re.compile(r"(?:covered|checked|tested|verified|handled) (?:by|in|elsewhere in) (?:case )?(C\d+)\b", re.I)


def _case_targets(c: Any) -> List[str]:
    out = [getattr(s, "target", None) for s in c.steps] + [getattr(a, "target", None) for a in c.assertions]
    return [str(t) for t in dict.fromkeys(out) if t]


def _ambiguity_refuted(c: Any, m: Any) -> Optional[str]:
    tmap = _targets(m)
    seen = False
    for tid in _case_targets(c):
        t = tmap.get(tid)
        if t is None:
            continue  # a target named in words is not a locator
        live = getattr(t, "live", None) or {}
        if (live.get("count") or 0) > 1:
            seen = True
            if (live.get("shown_count") or 0) > 1 or not live.get("described"):
                return None
    if not seen:
        return None  # the probe did not see several copies: nothing refutes the claim
    return ("the executor is not given a locator: it is told each element in the words the live probe found, and the probe shows "
            "at most one copy of each element on screen, so no step depends on a first match")


def _covered_refuted(text: str, c: Any, cs: Any) -> Optional[str]:
    ids = {x.id for x in cs.cases}
    for cid in CLAIM_COVERED.findall(text):
        if cid.upper() in ids and cid.upper() != c.id:
            return f"{cid.upper()} already makes that check, a case need not repeat it"
    return None


def check_claim(text: str, c: Any, ids: Sequence[str], cs: Any, m: Any, repo: RepoAtCommit,
                about_assertions: bool = False) -> Optional[str]:
    """Why code overrules this claim, or None when it stands. `ids`: the assertions the claim is about (all of the
    case's when it names none). `about_assertions`: the claim says assertions are bad (a `bad_assertions` entry, or a
    problem marked so): whatever else it says, it stands unless code established each of those assertions in full (the
    text on its line, its fact owning its element, the assertion reading what the fact is)."""
    if CLAIM_CONTRADICT.search(text) and not _OTHER_ISSUE.search(text):
        return _contradiction_refuted(c)
    if CLAIM_COVERED.search(text):
        r = _covered_refuted(text, c, cs)
        if r:
            return r
    if CLAIM_AMBIGUOUS.search(text) and not _OTHER_AMBIG.search(text):
        return _ambiguity_refuted(c, m)
    rest = text
    special = []
    for k, rx in (("empty", CLAIM_WRONG_FILL), ("enter", CLAIM_ENTER)):
        if rx.search(rest):
            special.append(k)
            rest = rx.sub(" ", rest)  # what is left must still be decidable
    if UNDECIDABLE.search(rest):
        return None
    kinds = {k for k, rx in (("text", CLAIM_TEXT), ("empty", CLAIM_EMPTY), ("setting", CLAIM_SETTING)) if rx.search(rest)}
    kinds |= set(special)
    if _SETTING_PATH.search(text):  # a claim naming a setting path is about that setting
        kinds.add("setting")
    if not kinds:
        return None
    if about_assertions:
        kinds.add("text")
    why = []
    for k in sorted(kinds):
        r = (_text_refuted(c, ids, cs, m, repo) if k == "text" else _empty_refuted(c, ids, cs, m, repo) if k == "empty"
             else _enter_refuted(c, m) if k == "enter" else _setting_refuted(c, text, m, cs))
        if r is None:
            return None
        why.append(r)
    return "; ".join(why) or None


def _ids_in(text: str, c: Any) -> List[str]:
    own = [a.id for a in c.assertions]
    named = [x for x in dict.fromkeys(_AID.findall(text)) if x in own]
    return named or own


_CODE_RULE = ("a score below", "approved with bad assertions")
# a `bad_assertions` entry whose own reason says the assertion is right (seen live: "... confirms the title is 'Email',
# so this assertion follows its source" listed as bad, which turned an approved case into `revise`)
_AFFIRMS = re.compile(r"follows (?:its|the) source|matches (?:its|the) (?:source|code|fact)|is correct\b|"
                      r"(?:fact|code|line) (?:\w+ ){0,2}confirms|assertion is (?:valid|fine|right)", re.I)
_CONTRAST = re.compile(r"\b(?:but|however|although|though|yet|except|not|no|never|wrong|missing|instead)\b|n't", re.I)


def self_retracted(reason: str) -> bool:
    """The reason says the assertion follows its source and says nothing against it."""
    return bool(_AFFIRMS.search(reason or "")) and not _CONTRAST.search(reason or "")


def verify_claims(judged: Dict[str, Any], cs: Any, m: Any, repo: RepoAtCommit) -> Dict[str, Any]:
    """Overrule the judge's claims the code evidence refutes (see the module doc). A case left with no claim at all is
    approved (its earlier verdict kept as `judge_verdict`); a case with claims left keeps its verdict without the
    refuted ones, so the designer is never asked to "fix" what is right."""
    if not judged or judged.get("error"):
        return judged
    cases = {c.id: c for c in cs.cases}
    for v in judged.get("cases") or []:
        c = cases.get(v.get("case_id"))
        if c is None or v.get("verdict") == "approve":
            continue
        over: List[Dict[str, str]] = []
        kept_bad = []
        for b in v.get("bad_assertions") or []:
            reason = str(b.get("reason") or "")
            aid = str(b.get("id") or "")
            if self_retracted(reason):
                over.append({"claim": f"{aid}: {reason}"[:400],
                             "why": "the judge's own reason says the assertion follows its source"})
                continue
            why = check_claim(reason, c, [aid] if aid in {a.id for a in c.assertions} else _ids_in(reason, c), cs, m, repo,
                              about_assertions=True)
            if why:
                over.append({"claim": f"{aid}: {reason}"[:400], "why": why})
            else:
                kept_bad.append(b)
        kept_probs = []
        for p in v.get("problems") or []:
            text = str(p)
            if text.startswith(_CODE_RULE):
                kept_probs.append(p)
                continue
            why = check_claim(text, c, _ids_in(text, c), cs, m, repo,
                              about_assertions=bool(_BAD_MARK.search(text)))
            if why:
                over.append({"claim": text[:400], "why": why})
            else:
                kept_probs.append(p)
        if not over:
            continue
        v["overruled_by_code"] = over
        v["bad_assertions"] = kept_bad
        real = [p for p in kept_probs if not str(p).startswith(_CODE_RULE)]
        if not kept_bad and not real and v.get("priority_ok", True):
            v["judge_verdict"] = v.get("verdict")
            v["verdict"] = "approve"
            v["problems"] = []
        else:
            v["problems"] = kept_probs
    return judged


def overruled_count(judged: Optional[Dict[str, Any]]) -> int:
    return sum(len(v.get("overruled_by_code") or []) for v in (judged or {}).get("cases") or [])
