from __future__ import annotations

"""Stage 3 (Designer): an ADK agent with the read-only KB tools writes the test cases from the brief, the UI map and the
user's test data. No browser.

Code prepares the evidence before the model runs (design_stage): the expected-result FACTS harvested from the code (each
with its exact citation), the test OBLIGATIONS planned per requirement, and numbered CODE EXCERPTS of every range the
brief and the map cite. The model writes cases that name the obligations they cover (`covers`) and the facts they assert
(`fact`); code fills the literals and citations, so the model reads with tools only what is missing. Why: in live runs
most designer turns re-read code stages 1 and 2 had already read, and rate limits then used up the time limit.

Flow: design -> parse JSON (one repair turn) -> evaluate (stage 4: auto-fix + code gates on the cases that changed) ->
while problems are left, a TARGETED revision turn in the same session: only the failing cases (each with its problems,
facts and code lines) and the set-level problems (uncovered obligations, requirements) are sent; the reply holds
replacements and new cases keyed by id, merged by code; gate-clean cases are frozen. At most `max_rounds()` revisions.
There is no AI judge: a case leaving design is `pending_review` (or `rejected_by_checks` / `needs_clarification`) until
the user approves or rejects it themselves (user_review.apply_decisions / testgen-review); only an approved case is ever
executed. Time is ACTIVE time (researcher.Deadline): provider rate-limit waits and the evaluation (the gates) do not
count; at the soft limit the model is told to answer now, without tools. The hard cap (a multiple of the soft limit)
counts ACTIVE time too (researcher.wait_bounded around the whole run), so provider back-off and the paused evaluation
never use it up and never discard a round already written. Repeated case ids are renamed on the designer's output before the gates, so the
gates, the revision request and the merge use the same ids.
"""

import asyncio
import json
import re
import time
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from pydantic import ValidationError

from src.qa_gen.agentic.models import ContextBrief, DesignerOutput, UiMap
from src.qa_gen.agentic.researcher import (CallLog, Deadline, _env_float, _env_int, _run, bound_model, extract_json,
                                           json_repair_prompt,
                                           force_final, grant_calls, guarded_callbacks, run_budget,
                                           wait_bounded)

AGENT_NAME = "testgen_designer"


def designer_budget() -> int:
    """Tool calls of the first design turn. The prompt already holds the facts and code excerpts, so few are needed.
    0 means NO tool calls (the first turn is a forced final answer), never an unlimited budget."""
    return _env_int("QA_DESIGNER_TOOL_BUDGET", 12, 0)


def revision_allowance() -> int:
    """Extra tool calls of each revision turn; 0 means none (the revision is a forced final answer)."""
    return _env_int("QA_DESIGNER_REVISION_CALLS", 6, 0)


def max_rounds() -> int:
    """Revision rounds after the first design (the plan: at most 2)."""
    return _env_int("QA_DESIGN_ROUNDS", 2, 0)


def run_seconds() -> int:
    """Active-time limit (provider waits and the gate evaluation excluded) for design + revisions; then the answer is forced and
    the last evaluated set is kept. The hard cap, also of active time, is QA_DESIGNER_HARD_FACTOR (2.5) times this."""
    return _env_int("QA_DESIGNER_SECONDS", 1800, 60)


_OBLIGATION_ID = re.compile(r"^\s*(?P<req>[^\s.]+)\.[A-Za-z_]\w*\.\d+\s*$")


def normalize_not_covered(data: Any, obligations: Optional[Dict[str, str]] = None) -> Any:
    """The reply's `not_covered` entries keyed the same way everywhere: `requirement_id` is the REQUIREMENT, an entry for
    one test obligation carries `obligation_id` and starts its `reason` with that id (what obligations.check_coverage and
    design_checks.not_covered_key read); the requirement is the one the id's prefix names, whatever `requirement_id` says
    ('*' / 'all' as obligation_id: the whole requirement). A model that put the obligation id into `requirement_id` (as an earlier prompt
    worded it) is repaired here. `obligations`: planned obligation id -> its requirement id (else the id's own prefix)."""
    if not isinstance(data, dict) or not isinstance(data.get("not_covered"), list):
        return data
    from src.qa_gen.agentic.design_checks import WHOLE_MARKS

    known = obligations or {}
    entries = []
    for n in data["not_covered"]:
        if not isinstance(n, dict):
            entries.append(n)
            continue
        n = dict(n)
        rid = str(n.get("requirement_id") or "").strip()
        oid = str(n.get("obligation_id") or "").strip()
        if not oid and (rid in known or (not known and _OBLIGATION_ID.match(rid))):
            oid = rid
            rid = ""
        if oid.lower() in WHOLE_MARKS:  # '*' / 'all': the whole requirement
            n.update(requirement_id=rid, obligation_id="*")
        elif oid:
            m = _OBLIGATION_ID.match(oid)
            # the obligation id names its requirement: when `requirement_id` says another one, the id wins (a wrong
            # requirement_id must not excuse the wrong requirement)
            rid = known.get(oid) or (m.group("req") if m else "") or rid
            reason = str(n.get("reason") or "").strip()
            if oid not in reason:
                reason = f"{oid}: {reason}" if reason else oid
            n.update(requirement_id=rid, obligation_id=oid, reason=reason)
        entries.append(n)
    return {**data, "not_covered": entries}


def validate_leniently(data: Dict[str, Any]) -> DesignerOutput:
    """DesignerOutput.model_validate that does not lose a whole answer for one bad element. A reply of 20,000 characters failed
    on a single assertion that was written in the shape of a step (no `kind`); everything else in it was fine. Each element the
    schema rejects (an assertion, a step, a data item) is dropped, or the whole case when the fault is in the case itself, and
    the rest is validated again. What was dropped is logged; the gates then report a case left without checks, so the
    revision turn can write it again. Nothing is invented. Raises the last error when nothing can be kept."""
    import logging

    from pydantic import ValidationError

    data = json.loads(json.dumps(data))  # a private copy: the repair edits it
    dropped: List[str] = []
    for _ in range(60):
        try:
            out = DesignerOutput.model_validate(data)
            if dropped:
                logging.getLogger(__name__).warning("designer reply: dropped %d invalid element(s): %s", len(dropped), "; ".join(dropped[:8]))
            return out
        except ValidationError as e:
            fixed = False
            for err in e.errors():
                loc = list(err["loc"])
                if not loc or loc[0] != "cases" or len(loc) < 2 or not isinstance(loc[1], int):
                    continue
                cases = data.get("cases")
                if not isinstance(cases, list) or loc[1] >= len(cases):
                    continue
                # the deepest list element on the path is what to drop (an assertion / step), else the case
                cut = None
                for depth in range(len(loc) - 1, 1, -1):
                    if isinstance(loc[depth], int):
                        cut = depth
                        break
                try:
                    if cut is not None:
                        node = cases[loc[1]]
                        for part in loc[2:cut]:
                            node = node[part]
                        node.pop(loc[cut])
                        dropped.append(f"case {loc[1] + 1} {'.'.join(str(x) for x in loc[2:cut + 1])}: {err['msg']}")
                    else:
                        dropped.append(f"case {loc[1] + 1}: {err['msg']}")
                        cases.pop(loc[1])
                    fixed = True
                    break  # indexes moved: validate again before touching the next error
                except (KeyError, IndexError, TypeError, AttributeError):
                    continue
            if not fixed:
                raise
    return DesignerOutput.model_validate(data)


def parse_output(text: str, obligations: Optional[Dict[str, str]] = None) -> DesignerOutput:
    return validate_leniently(normalize_not_covered(extract_json(text), obligations))


def parse_patch(text: str, obligations: Optional[Dict[str, str]] = None) -> Tuple[DesignerOutput, List[str]]:
    """A revision reply: {cases: [replacements and new cases], not_covered: [...], drop: [ids]} (cases may be empty)."""
    data = extract_json(text)
    drop = data.get("drop") or data.get("remove") or []
    data = normalize_not_covered({**data, "cases": data.get("cases") or []}, obligations)
    return validate_leniently(data), [str(x).strip() for x in (drop if isinstance(drop, list) else [drop])]


def build_designer(project_id: str, log: CallLog, provider_name: Optional[str] = None, model_name: Optional[str] = None) -> Any:
    from google.adk.agents import LlmAgent

    from src.mcp_config import with_mcp
    from src.providers.registry import get_provider_registry
    from src.providers.temperature import factual_generate_config
    from src.qa_gen.agentic.explorer import ui_scan
    from src.qa_gen.agentic.form_rules import form_rules
    from src.retrieval.sandbox import SOURCE_DATA_RULE
    from src.retrieval.tools import query_facts, read_source, search
    from src.skill_loader import load_skill

    model = bound_model(get_provider_registry().get_adk_model(provider_name=provider_name, model_name=model_name), stage="designer")
    instruction = load_skill("testgen-designer", fallback="Write test cases with cited expected results; reply with JSON only.")
    instruction += f"\n\nActive project_id: `{project_id}`. Pass it to every tool.\n\n{SOURCE_DATA_RULE}"
    tools, instruction = with_mcp(AGENT_NAME, [read_source, search, form_rules, ui_scan, query_facts], instruction)
    budget = run_budget(designer_budget())
    return LlmAgent(
        name=AGENT_NAME,
        model=model,
        description="Stage 3 of test generation: test cases whose expected results come from the task or the code.",
        instruction=lambda _ctx, _text=instruction: _text,
        tools=tools,
        generate_content_config=factual_generate_config(),
        # argument normalisation, loop guard, repeat reads, budget, deadline (forced final answer), tool errors
        **guarded_callbacks(log, budget),
    )


# ----------------------------------------------------------------------------------------------------------------------
# prompts
# ----------------------------------------------------------------------------------------------------------------------
_EMPTY_STATE = re.compile(r"(?:^|[\s._#\-\[\]=\"'])(?:empty|is-empty|no-?items?|no-?results?|nothing|blank|zero-state)(?=$|[\s._#\-\[\]=\"'])", re.I)


def _is_empty_state(t: Any) -> bool:
    """True when the target is shown only while something is empty (any site: the class, id, name or the template
    condition says so)."""
    hay = " ".join([t.locator or "", t.name or "", *t.shown_when, *t.state])
    return bool(_EMPTY_STATE.search(hay))


def map_for_prompt(m: UiMap) -> Dict[str, Any]:
    from src.qa_gen.agentic.design_checks import map_warnings

    v = m.validation or {}
    live_labels = (v.get("live") or {}).get("labels") or {}
    targets = []
    for t in m.targets:
        if not t.locator:  # a case cannot act on or check it (the gate: "UI target has no locator")
            continue
        d = {"id": t.id, "requirement_ids": t.requirement_ids, "page": t.page, "kind": t.kind, "name": t.name,
             "locator": t.locator, "locator_basis": t.locator_basis, "navigation": t.navigation, "state": t.state,
             "shown_when": t.shown_when, "code": t.code, "note": t.note}
        if _is_empty_state(t):
            d["note"] = ((t.note + " ") if t.note else "") + ("EMPTY-STATE element: it is shown only while the list, cart, "
                                                              "results or form has nothing in it. Never wait for or assert it "
                                                              "after the action that fills it.")
        for k in ("label", "eid", "constraints", "live", "runtime", "for_target"):  # filled by stage 2 code when known
            val = getattr(t, k, None)
            if val not in (None, "", {}, []):
                d[k] = val
        targets.append(d)
    doubts: Dict[str, List[str]] = {}
    for k, ws in sorted(map_warnings(m).items()):  # settings are listed above already
        kept = [w for w in ws if not w.startswith(("config_dependent", "pages_behind_a_setting"))]
        if kept:
            doubts[k] = kept
    return {
        "pages": [p.model_dump() for p in m.pages],
        "targets": targets,
        "unmapped": [u.model_dump() for u in m.unmapped],
        "admin_settings": [{"target": x["target"], "settings": x.get("defaults")} for x in v.get("config_dependent") or []],
        "pages_behind_a_setting": [{"page": x["page"], "conditions": x.get("conditions"), "settings": x.get("defaults")}
                                   for x in v.get("pages_behind_a_setting") or [] if not x.get("default_takes_this_branch")],
        # what stage 2's own checks doubt about a target, page or requirement mapping: prefer certain elements
        **({"map_doubts": doubts} if doubts else {}),
        # texts the task quotes, as the live page showed them when it loaded (stage 2b): a text the page shows is a fact about the site
        # under test; one it does not show is not on that page as loaded
        **({"live_labels": [{"page": p, "text": k, "live": v["says"], "requirements": v["requirements"],
                             **({"target": v["target"]} if v.get("target") else {})}
                            for p, ls in sorted(live_labels.items()) for k, v in ls.items()]} if live_labels else {}),
    }


def _requirement_for_prompt(r: Any, m: UiMap, task: str = "") -> Dict[str, Any]:
    """One requirement for the designer. An `unclear` one whose quoted text the live probe found shown on the page is no longer a
    question for a person: the code could not say what happens, but the page has the thing the task names, so it is written as
    `live_confirmed` with the target to check (the obligation planner does the same)."""
    from src.qa_gen.agentic.obligations import _shown_live

    d = {"id": r.id, "text": r.text, "task_quote": r.task_quote, "status": r.status, "code": r.code,
         "page_should": r.page_should.model_dump(), "pages": r.pages, "unclear_reason": r.unclear_reason}
    rt = [t for t in m.targets if r.id in t.requirement_ids]
    from .task_expectations import specified_by_user

    if r.status == "unclear" and not r.live and not _shown_live(rt):
        d.update(status="task_specified", unclear_reason=None,
                 live_note="The task states this behaviour and the code does not contradict it. Write an ordinary case with source "
                           "task and the task's own words as ref; use a manual_check assertion for what the browser cannot "
                           "measure. NEVER ask a question and never set needs_clarification.")
    elif r.live:  # catalogue mode: seen on the live page by the browsing agent (checked by code against the browser's results)
        d.update(status="live_observed", unclear_reason=None, seen_on_live_page=r.live,
                 live_note="The live page was seen doing this (the browsing agent's record, checked against the browser's results). "
                           "Write an ordinary case from the requirement's own words in the task (`source: \"task\"`, the quote as "
                           "`ref`), naming elements as the live page names them; assert only what the line says. No code citation "
                           "is needed and no question is asked.")
    elif r.status == "unclear" and _shown_live(rt):
        live = [t.id for t in rt if "found by the live probe from the text" in (t.note or "")]
        d.update(status="live_confirmed", unclear_reason=None,
                 live_note=f"The code did not say what happens, but the live page shows the text the task quotes (target {', '.join(live)}). "
                           "Write an ordinary case on that target from the task's own words (`source: task`); do not ask a question.")
    return d


def design_prompt(brief: ContextBrief, m: UiMap, test_data: Dict[str, Any], facts: Optional[Sequence[Any]] = None,
                  obligations: Optional[Sequence[Any]] = None, excerpts: Optional[Sequence[Dict[str, Any]]] = None) -> str:
    from src.qa_gen.agentic.expected_facts import facts_for_prompt
    from src.qa_gen.agentic.explorer import brief_for_prompt
    from src.qa_gen.agentic.obligations import obligations_for_prompt

    kb = brief.kb or {}
    data = {"data": (test_data or {}).get("data") or {}, "secret_names": (test_data or {}).get("secrets") or []}
    parts = [
        "Check each distinct outcome in the user's expected behaviour, even when two elements share the same text. "
        "Use separate assertions for heading, link, URL, price, SKU, stock and enabled state when requested. "
        "For zero result links assert count eq 0 on the links as well as any requested message. "
        "Preserve the requested action and submission method. Never replace a search or click with a direct result URL. "
        "For task_specified requirements, use source task and ref from the Expected behaviour section for literal checks. "
        "Name semantic targets like the results heading and product links in the results. Include a literal Enter press "
        "when requested and click the verified opener first for a hidden input.",
        "STAGE 1 OUTPUT (the task and its requirements, with the code behind each):\n"
        + json.dumps({**brief_for_prompt(brief), "requirements": [
            _requirement_for_prompt(r, m, brief.task) for r in brief.requirements]}, indent=1, ensure_ascii=False),
        "STAGE 2 OUTPUT (the UI map: where and how to reach each thing; never the expected result). A target with "
        "`live.visible` false is on the page but HIDDEN when it loads: start the case with the click in its `navigation` / "
        "`live.reveal` (a click step on the opener) and only then wait for, assert or use the target; `live_labels` lists the texts the task "
        "quotes as the live page showed them (a text it shows has a target, named there; one it does not show is not on the page as loaded); `live.disabled` true means it is on the page but disabled until the user does something (type in the field), so do not click it first:\n"
        + json.dumps(map_for_prompt(m), indent=1, ensure_ascii=False),
        "USER TEST DATA (use it before inventing values; secrets only by name as {{secret.NAME}}):\n"
        + json.dumps(data, indent=1, ensure_ascii=False),
    ]
    if obligations:
        thorough = bool((brief.kb or {}).get("thorough"))
        instr = (
            "OBLIGATIONS (the tests code planned for each requirement from the brief, the map and the facts). Every `must` "
            "one needs a case that names it in `covers`, or a `not_covered` entry naming its id with the reason; write the "
            "`should` ones when you can. One case may cover several obligations when one run checks them all. `hints` say what the "
            "case needs (navigation, state, admin settings, store data); `data` holds a boundary input:\n"
            if thorough
            else "OBLIGATIONS (MAIN MODE — focus on the feature's main user flows). Every `must` obligation needs a case "
                 "that names it in `covers` (or a `not_covered` entry). Do NOT write extra cases for minor UI details or "
                 "unplanned checks; merge basic UI checks (element visible, placeholder, button label) into the relevant "
                 "main `functional` case assertions. `hints` say what the case needs; `data` holds a boundary input:\n"
        )
        parts.append(instr + json.dumps(obligations_for_prompt(obligations), indent=1, ensure_ascii=False))
    if facts:
        parts.append(
            "FACTS (expected results code found in the cited code, each with the citation of the line that holds it). To "
            "assert one, put `\"fact\": \"<id>\"` in the assertion and leave `expected` empty: code fills the literal "
            "(cut at a %1 placeholder), `source` and `ref`. A `setting_path`/`default` is an admin setting: a value built "
            "from it is the default only, so name the setting in a precondition:\n"
            + json.dumps(facts_for_prompt(facts), indent=1, ensure_ascii=False))
    if excerpts:
        parts.append(
            "CODE EXCERPTS (already read for you, line numbers first; cite any line shown as `path:a-b@commit` and do NOT "
            "read these ranges again):\n"
            + "\n".join(f"--- {x['cite']}\n{x['text']}" for x in excerpts))
    parts.append(
        f"KB snapshot {kb.get('snapshot')} at commit {str(kb.get('commit') or '')[:10]}: copy citations from the brief, "
        "the UI map, the facts, the excerpts or tool results only. Read with the tools only what is still missing "
        "(a message or limit not in the facts or excerpts), in as few calls as you can.\n\n"
        "Write the test cases, then reply with the JSON object only: plain JSON, every value a literal (a 128-character "
        "input is written out in full, never as code such as \"a\".repeat(128) or a concatenation).")
    return "\n\n".join(parts)


def revision_prompt(issues: List[str]) -> str:
    """The whole-set revision (used when the evaluation gives no per-case request)."""
    return (
        "The checker (code gates) found these problems in your test cases:\n- "
        + "\n- ".join(issues)
        + "\n\nFix them: read the code you need, then reply with the COMPLETE corrected JSON object only (all cases, not "
          "just the changed ones). Where neither the task nor the code says what should happen, write a manual_check "
          "assertion quoting the task instead of asking a question (never set needs_clarification). Drop a case you cannot fix and say why in `not_covered` if its "
          "requirement is left without a case."
    )


def targeted_revision_prompt(revision: Dict[str, Any], notes: Optional[Sequence[str]] = None) -> str:
    """Only what failed: the failing cases (each with its problems and the facts and code lines that matter) and the
    set-level problems. Frozen cases are named, never re-sent, so they cannot regress. `notes`: what the merge of the
    previous revision did differently from the reply (renamed or ignored ids)."""
    frozen = list(revision.get("frozen") or [])
    failing = list(revision.get("failing") or [])
    out = ["The checker (code gates) reviewed your test cases."]
    if notes:
        out.append("HOW YOUR LAST REPLY WAS MERGED:\n- " + "\n- ".join(notes))
    if frozen:
        out.append(f"FROZEN (approved or clean; keep them, do not send them again): {', '.join(frozen)}")
    if failing:
        out.append("FAILING CASES, each with its problems and the facts and code lines that matter. Send each one back "
                   "corrected with the SAME id, or remove it with \"drop\" (then say in not_covered why, if its requirement "
                   "or obligation is left without a case):\n" + json.dumps(failing, indent=1, ensure_ascii=False))
    if revision.get("set_problems"):
        out.append("SET-LEVEL PROBLEMS (cases that are missing; add NEW cases with ids no case uses yet and `covers`, or a "
                   "not_covered entry {\"requirement_id\": \"<the requirement id>\", \"obligation_id\": \"<the obligation "
                   "id>\", \"reason\": \"<the obligation id>: <why it cannot be tested on the site>\"}; leave out "
                   "obligation_id only for a whole requirement):\n- " + "\n- ".join(revision["set_problems"]))
    out.append("Reply with ONLY this JSON object: {\"cases\": [corrected cases and new cases], \"not_covered\": [entries to "
               "add, or to replace the entry with the same requirement_id and obligation_id], \"drop\": [ids of failing "
               "cases you remove, or the requirement id / obligation id of a not_covered entry you withdraw]}. Use "
               "`\"fact\": \"<id>\"` to assert a harvested fact. Read code only for what is not shown here. "
               "Where neither the task nor the code says what should happen, write a manual_check assertion quoting the task; never set needs_clarification.")
    return "\n\n".join(out)


def repair_prompt(error: str, reply_chars: Optional[int] = None) -> str:
    return json_repair_prompt(error, reply_chars=reply_chars)


# ----------------------------------------------------------------------------------------------------------------------
# merging a targeted revision
# ----------------------------------------------------------------------------------------------------------------------
def merge_revision(current: DesignerOutput, patch: DesignerOutput, frozen: Iterable[str] = (),
                   drop: Iterable[str] = ()) -> Tuple[DesignerOutput, Dict[str, Any]]:
    """The set after a targeted revision. `current` must have unique ids (`unique_case_ids`, the ids the gates and the
    revision request used).
    - A frozen case stays as it was. A patch case with a frozen id that rewrites that case (same requirements, covers
      nothing more) is ignored; one that covers another requirement or obligation is a NEW case that reused the id and is
      added under a fresh id (`renamed`).
    - The first patch case with the id of a failing case replaces it; a second one with that id is added under a fresh id.
    - A new id is added at the end (a repeated new id gets a fresh id).
    - `drop` removes failing cases (a frozen id there is ignored and reported), withdraws the whole-requirement
      not_covered entries of a requirement id and the entry of an obligation id.
    - A patch not_covered entry replaces the current entry with the same (requirement, obligation) key, else is added.
    `info` lists what happened (replaced, added, renamed, ignored_frozen, ignored_drop, dropped), for the next prompt."""
    from src.qa_gen.agentic.design_checks import fresh_case_id, not_covered_key

    frozen, drop = set(frozen or []), set(drop or [])
    info: Dict[str, Any] = {"replaced": [], "added": [], "ignored_frozen": [], "dropped": [], "renamed": [],
                            "ignored_drop": sorted(x for x in drop if x in frozen)}
    current_by_id = {c.id: c for c in current.cases}
    taken = set(current_by_id) | {c.id for c in patch.cases}
    replacement: Dict[str, Any] = {}
    added: List[Any] = []

    def add_new(c: Any, why: str) -> None:
        if c.id in current_by_id or any(x.id == c.id for x in added):
            new_id = fresh_case_id(c.id, taken)
            info["renamed"].append({"from": c.id, "to": new_id, "why": why})
            c = c.model_copy(update={"id": new_id})
        taken.add(c.id)
        added.append(c)
        info["added"].append(c.id)

    for c in patch.cases:
        old = current_by_id.get(c.id)
        if old is not None and c.id in frozen:
            rewrite = set(c.requirement_ids) <= set(old.requirement_ids) and set(c.covers) <= set(old.covers)
            if rewrite:
                info["ignored_frozen"].append(c.id)
            else:
                add_new(c, "the id of a frozen case")
        elif old is not None and c.id not in drop and c.id not in replacement:
            replacement[c.id] = c
            info["replaced"].append(c.id)
        elif old is not None and c.id in drop:
            continue  # dropped and sent again: the drop wins
        elif old is not None:
            add_new(c, "a second case with the id of a failing case")
        elif c.id in drop:
            continue
        else:
            add_new(c, "a repeated new id")
    cases = []
    for c in current.cases:
        if c.id in frozen:
            cases.append(c)
        elif c.id in drop:
            info["dropped"].append(c.id)
        else:
            cases.append(replacement.get(c.id, c))
    cases += added
    latest: Dict[Tuple[str, Optional[str]], Any] = {}
    for n in patch.not_covered:  # one entry per key: the last one the reply sends
        latest[not_covered_key(n)] = n

    def withdrawn(n: Any) -> bool:
        rid, oid = not_covered_key(n)
        return (rid, oid) in latest or (oid is None and rid in drop) or (oid is not None and oid in drop)

    not_covered = [n for n in current.not_covered if not withdrawn(n)] + list(latest.values())
    return DesignerOutput(cases=cases, not_covered=not_covered), info


def merge_notes(info: Dict[str, Any]) -> List[str]:
    """What the merge of the last revision did differently from what the reply asked, for the next revision prompt."""
    notes = [f"your case {r['from']} was added as {r['to']} ({r['why']} was already used)" for r in info.get("renamed") or []]
    if info.get("ignored_frozen"):
        notes.append(f"ignored: you re-sent the frozen case(s) {', '.join(info['ignored_frozen'])}; they were kept unchanged")
    if info.get("ignored_drop"):
        notes.append(f"ignored: \"drop\" named the frozen case(s) {', '.join(info['ignored_drop'])}; they were kept")
    return notes


# ----------------------------------------------------------------------------------------------------------------------
# the run
# ----------------------------------------------------------------------------------------------------------------------
Evaluate = Callable[[DesignerOutput, int], Awaitable[Tuple[Any, ...]]]


def _mark_excerpts(log: CallLog, excerpts: Optional[Sequence[Dict[str, Any]]]) -> None:
    """Code put these ranges in the prompt: a read of them is answered as a repeat (ReadOnce), not run again."""
    from src.qa_gen.agentic.context_checks import _CITE_PARTS

    if log.read_once is None:
        return
    for x in excerpts or []:
        m = _CITE_PARTS.match(str(x.get("cite") or ""))
        if m:
            log.read_once.mark_read(m.group("path"), int(m.group("a")), int(m.group("b") or m.group("a")), m.group("commit"))


async def _bounded(agent: Any, flow: Any, deadline: Deadline, log: CallLog) -> Any:
    """researcher.run_bounded with this module's `_run` (so tests can replace it): provider waits are reported to the
    deadline, the soft limit is enforced by the guarded before_model, and the hard cap of ACTIVE time (researcher.
    wait_bounded) raises asyncio.TimeoutError. The evaluation between turns runs inside `deadline.paused()`, so neither
    the gate evaluation nor anything else uses that cap up, and a round already evaluated is never cut off by it."""
    from src.providers.model_fallback import release_wait_meter, use_wait_meter

    log.deadline = deadline
    token = use_wait_meter(deadline)
    try:
        return await wait_bounded(_run(agent, flow), deadline)
    finally:
        release_wait_meter(token)


def design(project_id: str, brief: ContextBrief, m: UiMap, test_data: Dict[str, Any], evaluate: Evaluate,
           provider_name: Optional[str] = None, model_name: Optional[str] = None, *,
           facts: Optional[Sequence[Any]] = None, obligations: Optional[Sequence[Any]] = None,
           excerpts: Optional[Sequence[Dict[str, Any]]] = None) -> Tuple[Any, Dict[str, Any]]:
    """Run the designer. `evaluate(output, round)` is stage 4 (auto-fix, code gates) and returns `(evaluated set,
    issues)` or `(evaluated set, issues, revision)`; with a `revision` request ({failing, set_problems, frozen}) the
    revision is targeted and merged by code, else the whole set is asked again. A revision is asked while issues are
    left, at most `max_rounds()` times and while active time is left. Evaluation time does not count (deadline paused).
    Returns (last evaluated set or None, run info)."""
    from src.qa_gen.agentic.design_checks import unique_case_ids

    log = CallLog(label="designer")
    agent = build_designer(project_id, log, provider_name, model_name)
    _mark_excerpts(log, excerpts)
    if designer_budget() == 0:  # no tools at all (a ToolBudget of 0 would mean "no limit")
        force_final(log, "no tool calls allowed (QA_DESIGNER_TOOL_BUDGET=0)")
    info: Dict[str, Any] = {"rounds": [], "errors": []}
    t0 = time.perf_counter()
    best: Dict[str, Any] = {"set": None}
    deadline = Deadline(run_seconds(), hard_factor=_env_float("QA_DESIGNER_HARD_FACTOR", 2.5, 1.0))
    planned = {str(getattr(o, "id", "")): str(getattr(o, "requirement_id", "")) for o in obligations or []}
    parse_full = lambda text: parse_output(text, planned)  # noqa: E731
    parse_rev = lambda text: parse_patch(text, planned)  # noqa: E731

    def renamed(out: DesignerOutput) -> None:
        pairs = unique_case_ids(out.cases)  # the ids the gates, the revision request and the merge all use
        if pairs:
            info.setdefault("renamed_ids", []).extend({"from": a, "to": b} for a, b in pairs)

    async def flow(turn: Any) -> Any:
        async def parsed(reply: str, parse: Callable[[str], Any] = parse_full) -> Any:
            out = _parse_or_none(reply, info, parse)
            if out is None:  # one repair turn, telling the model what was wrong (tools removed)
                force_final(log, "the reply must be the JSON object")
                from src.providers.model_fallback import no_thinking

                with no_thinking():  # a repair only rewrites: thinking there added time and, seen live, looped again
                    reply = await turn(repair_prompt(info["errors"][-1]["error"], info["errors"][-1].get("reply_chars")))
                out = _parse_or_none(reply, info, parse)
            return out

        out = await parsed(await turn(design_prompt(brief, m, test_data, facts, obligations, excerpts)))
        if out is None:
            return None
        renamed(out)
        notes: List[str] = []
        for rnd in range(1, max_rounds() + 2):
            with deadline.paused():  # the gate evaluation does not use the designer's time
                res = await evaluate(out, rnd)
            evaluated, issues = res[0], res[1]
            revision = res[2] if len(res) > 2 else None
            best["set"] = evaluated
            info["rounds"].append({"round": rnd, "cases": len(out.cases), "issues": issues})
            if not issues or rnd > max_rounds():
                break
            if deadline.soft_reached():
                info["errors"].append({"error": f"designer reached the {run_seconds()} s time limit (QA_DESIGNER_SECONDS, "
                                                f"active time) after round {rnd}; the revision was skipped and the "
                                                "evaluated set kept"})
                break
            if revision_allowance() > 0:
                grant_calls(log, revision_allowance())  # also lifts a forced final answer of the round before
            else:  # 0 extra calls: the revision answers from what it has (grant_calls(0) could mean "no limit")
                force_final(log, "no tool calls for revisions (QA_DESIGNER_REVISION_CALLS=0)")
            if log.loop_guard is not None:
                log.loop_guard.new_round()
            if revision:
                patch = await parsed(await turn(targeted_revision_prompt(revision, notes)), parse_rev)
                if patch is None:
                    info["errors"].append({"error": "designer revision unreadable after a repair turn; kept the last set"})
                    break
                new, merged = merge_revision(out, patch[0], revision.get("frozen") or [], patch[1])
                renamed(new)
                notes = merge_notes(merged)
                info["rounds"][-1]["merge"] = merged
            else:
                new = await parsed(await turn(revision_prompt(issues)))
                if new is None:
                    info["errors"].append({"error": "designer revision unreadable after a repair turn; kept the last set"})
                    break
                renamed(new)
                notes = []
            if revision and new.model_dump() == out.model_dump():  # the same set again would be evaluated the same way
                info["rounds"][-1]["revision_changed_nothing"] = True
                break
            out = new
        return best["set"]

    try:
        res = asyncio.run(_bounded(agent, flow, deadline, log))
    except asyncio.TimeoutError:
        res = best["set"]
        info["errors"].append({"error": f"designer stopped at the {deadline.hard_seconds:.0f} s hard time limit "
                                        f"of active time ({deadline.hard_factor:g} x QA_DESIGNER_SECONDS {run_seconds()} s); "
                                        f"kept {'the last evaluated set' if res is not None else 'no answer'}"})
    except Exception as exc:  # noqa: BLE001
        res = best["set"]
        info["errors"].append({"error": f"designer failed: {type(exc).__name__}: {str(exc)[:300]}"})
    info["kb_calls"] = log.calls
    info["repeat_reads_skipped"] = log.read_once.repeats if log.read_once else 0
    info["tool_stats"] = log.stats()
    if log.final_forced:
        info["final_forced"] = log.final_forced
    info["time"] = deadline.summary()
    info["seconds"] = round(time.perf_counter() - t0, 1)
    return res, info


def _parse_or_none(reply: str, info: Dict[str, Any], parse: Callable[[str], Any] = parse_output) -> Any:
    try:
        return parse(reply)
    except (ValueError, ValidationError, json.JSONDecodeError) as exc:
        # the size and the end of the reply show a reply cut off at the output cap, or one repeating itself
        err = {"error": f"{type(exc).__name__}: {str(exc)[:300]}", "reply_chars": len(reply or ""),
               "reply_head": (reply or "")[:400], "reply_tail": (reply or "")[-300:]}
        pos = getattr(exc, "pos", None)
        if isinstance(pos, int):  # where the JSON broke (the position is in the extracted object, close to the reply's own)
            t = reply or ""
            start = max(0, t.find("{"))
            err["around_error"] = t[max(0, start + pos - 150): start + pos + 100]
        info["errors"].append(err)
        return None
