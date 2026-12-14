from __future__ import annotations

"""Stage 4b (Judge, LLM rubric): a fresh-context agent with NO tools reads each test case next to its sources and scores it.

Code builds everything the judge sees: the task, the requirements, the UI targets the cases use (with their conditions
and settings) and, for every assertion, the text of the task quote or of the cited code lines. The judge cannot read
more, so it judges only from what the sources say. Its reply is checked by code: unknown case ids are dropped, scores are
clamped to 1-5, a case it skipped is `not_judged`. A case is approved only when the gates found no problem AND the judge
says approve with every score >= MIN_SCORE.

Per case the payload also holds the harvested facts its assertions name, the test obligations it covers, the values it
made up, and the stage 2 map's own doubts about the targets and pages it uses (`map_warnings`: a page behind an admin
setting, a widget whose templates no target uses, an ambiguous locator ...): in live runs the judge approved cases built
on a wrong map element because it could not see those doubts. `only` limits the judging to some cases (the ones that
changed since the last round); the others are listed as context so coverage gaps are judged on the whole set.
"""

import asyncio
import json
import os
import time
from typing import Any, Dict, List, Optional, Tuple

from pydantic import ValidationError

from src.qa_gen.agentic.context_checks import _CITE_PARTS, RepoAtCommit
from src.qa_gen.agentic.models import CaseSet, ContextBrief, JudgeOutput, UiMap
from src.qa_gen.agentic.researcher import _env_int, _run, bound_model, extract_json

AGENT_NAME = "testgen_judge"
MIN_SCORE = 3
EXCERPT_LINES = 14
SCORES = ("relevance", "assertions_follow_source", "clarity", "testability")


def judge_model_choice(provider_name: Optional[str], model_name: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """The judge model asked for: the CLI, else QA_JUDGE_PROVIDER / QA_JUDGE_MODEL; (None, None) when nothing is set
    (then `resolve_judge_model` picks one)."""
    return (provider_name or os.getenv("QA_JUDGE_PROVIDER") or None, model_name or os.getenv("QA_JUDGE_MODEL") or None)


def resolve_judge_model(judge_provider: Optional[str], judge_model: Optional[str], designer: Tuple[str, str],
                        registry: Any = None) -> Tuple[str, str]:
    """(provider, model) the judge really runs on. The plan asks for a model different from the designer's when one is
    available: with nothing set, the first model of the designer's provider list (`llm.models` in providers.yaml) that
    is neither the designer's nor the provider's small `fast_model`; else the designer's own model."""
    if registry is None:
        from src.providers.registry import get_provider_registry

        registry = get_provider_registry()
    if judge_provider or judge_model:
        return registry.resolve_llm_model(provider_name=judge_provider or designer[0], model_name=judge_model, fast=False)
    prov, model = designer
    try:
        llm = registry._get_spec(prov).llm
        others = [x for x in (llm.models or []) if x not in {model, llm.fast_model}]
    except Exception:  # noqa: BLE001 - no list: the designer's model
        others = []
    return (prov, others[0]) if others else (prov, model)


def excerpt(ref: str, repo: RepoAtCommit, values: Optional[List[str]] = None) -> Optional[str]:
    """The cited lines, numbered. A long range keeps its first lines plus every line that holds one of `values` (the
    expected texts), and says which lines were cut, so the judge sees what the code checks accepted."""
    from src.qa_gen.agentic.design_checks import has_value

    m = _CITE_PARTS.match((ref or "").strip().strip("[]`").strip())
    if not m:
        return None
    lines = repo.lines(m.group("path"))
    if lines is None:
        return None
    a, b = int(m.group("a")), min(int(m.group("b") or m.group("a")), len(lines))
    keep = set(range(a, min(b, a + EXCERPT_LINES - 1) + 1))
    for v in values or []:
        hits = [n for n in range(a, b + 1) if has_value(lines[n - 1], v)]
        for n in hits[:3]:
            keep |= {k for k in (n - 1, n, n + 1) if a <= k <= b}
    out, prev = [], None
    for n in sorted(keep):
        if prev is not None and n != prev + 1:
            out.append(f"... (lines {prev + 1}-{n - 1} not shown)")
        out.append(f"{n}: {lines[n - 1][:300]}")
        prev = n
    if prev is not None and prev < b:
        out.append(f"... (lines {prev + 1}-{b} not shown)")
    return "\n".join(out)


# stage 2 validation lists that cast doubt on a target, a page or a requirement's mapping (explore_checks), with what each
# means for a test built on it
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
    from src.qa_gen.agentic.design_checks import _path_of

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


def _case_map_warnings(c: Any, m: UiMap, doubts: Dict[str, List[str]]) -> List[str]:
    from src.qa_gen.agentic.design_checks import _path_of

    targets = {t.id: t for t in m.targets}
    keys = [f"target:{t}" for t in c.trace.ui_target_ids]
    keys += [f"page:{_path_of(s.url or s.data or '')}" for s in c.steps if s.action == "goto" and (s.url or s.data)]
    keys += [f"page:{_path_of(targets[t].page)}" for t in c.trace.ui_target_ids if t in targets]
    keys += [f"req:{r}" for r in c.requirement_ids]
    out: List[str] = []
    for k in dict.fromkeys(keys):
        out += [f"{k.split(':', 1)[1]}: {w}" for w in doubts.get(k, [])]
    return out


def _case_facts_and_obligations(c: Any, cs: CaseSet) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """The facts a case's assertions name (and the facts of the obligations it covers), and those obligations."""
    from src.qa_gen.agentic.expected_facts import facts_for_prompt
    from src.qa_gen.agentic.obligations import obligations_for_prompt

    obls = [o for o in (cs.obligations or []) if o.get("id") in set(c.covers)]
    want = [a.fact for a in c.assertions if a.fact] + [f for o in obls for f in o.get("fact_ids") or []]
    by_id = {f.get("id"): f for f in (cs.facts or [])}
    facts = [by_id[f] for f in dict.fromkeys(want) if f in by_id]
    return facts_for_prompt(facts, max_items=8), obligations_for_prompt(obls)


def judge_payload(cs: CaseSet, brief: ContextBrief, m: UiMap, repo: RepoAtCommit,
                  only: Optional[Any] = None) -> Dict[str, Any]:
    """What the judge sees. `only`: ids of the cases to judge (default all); the rest are listed as context."""
    from src.qa_gen.agentic.design_checks import generated_inputs, not_covered_entries

    from src.qa_gen.agentic.judge_claims import evidence_lines

    judged = [c for c in cs.cases if only is None or c.id in set(only)]
    targets = {t.id: t for t in m.targets}
    used = {tid for c in judged for tid in c.trace.ui_target_ids}
    # the field a message target belongs to: the judge needs it to see that the message is that field's
    used = sorted(used | {targets[t].for_target for t in used if t in targets and targets[t].for_target
                          and targets[t].for_target in targets})
    settings = {x["target"]: [d.get("setting") for d in x.get("defaults") or []]
                for x in (m.validation or {}).get("config_dependent") or []}
    doubts = map_warnings(m)
    sources: Dict[str, str] = {}
    cases = []
    from src.qa_gen.agentic.design_checks import _expected_str, literal_fragments

    def add(ref: Optional[str], values: List[str]) -> None:
        if ref and ref not in sources:
            text = excerpt(ref, repo, values)
            if text:
                sources[ref] = text

    for c in judged:
        for a in c.assertions:
            vals = literal_fragments(_expected_str(a.expected), a.kind) if a.expected is not None else []
            if a.source == "kb":
                add(a.ref, vals)
            if a.derived is not None:  # the rule and the inputs the formula follows
                add(a.derived.rule_ref, [])
                for i in a.derived.inputs:
                    if str(i.get("source") or "").lower() != "task" and i.get("ref"):
                        add(str(i["ref"]), [_expected_str(i.get("value"))] if i.get("value") is not None else [])
        cases.append({
            "id": c.id, "title": c.title, "type": c.type, "priority": c.priority, "requirement_ids": c.requirement_ids,
            "preconditions": c.preconditions, "state_requirements": c.state_requirements, "setup": c.setup,
            "cleanup": c.cleanup, "writes_data": c.writes_data, "needs_clarification": c.needs_clarification,
            "steps": [s.model_dump(exclude_none=True, exclude={"data_source"}) for s in c.steps],
            "assertions": [a.model_dump(exclude_none=True) for a in c.assertions],
            "already_found_by_code": [f"{p['item']}: {p['detail']}" for p in c.review.get("gate_problems", [])],
            # values the case typed, clicked or opened itself: the code accepted them without a source; check that the
            # cited code really shows them back (an echoed parameter, a link built from it)
            "values_the_case_entered_itself": [f"{p['item']}: {p['detail']}" for p in c.review.get("gate_warnings", [])
                                               if p.get("code") == "value_from_case_data"],
        })
        facts, obls = _case_facts_and_obligations(c, cs)
        extra = {"covers": c.covers, "obligations_covered": obls, "facts": facts,
                 # established by code: the judge may not dispute these (judge_claims overrules claims against them)
                 "verified_by_code": evidence_lines(c, cs, m, repo),
                 # values the case made up (not the user's test data): a result that needs matching store data must say so
                 "values_the_case_made_up": generated_inputs(c, (cs.test_data or {}).get("data") or {}),
                 "map_warnings": _case_map_warnings(c, m, doubts),
                 "repaired_by_code": [f"{p['item']}: {p['detail']}" for p in c.review.get("gate_warnings", [])
                                      if str(p.get("code", "")).startswith("auto_fixed:")]}
        cases[-1].update({k: v for k, v in extra.items() if v})
    others = [{"id": c.id, "title": c.title, "type": c.type, "requirement_ids": c.requirement_ids, "covers": c.covers,
               "state": ("rejected by the code checks" if c.review.get("gate_problems") else
                         "question for a person" if c.needs_clarification else "judged before, unchanged")}
              for c in cs.cases if only is not None and c.id not in set(only)]
    out_extra = {"other_cases_not_to_judge": others} if others else {}
    if cs.obligations_dropped:  # tests the planner did not ask the designer for (past its caps): said, never silent
        out_extra["obligations_dropped_by_planner"] = [
            {k: o.get(k) for k in ("id", "requirement_id", "type", "level", "title", "reason") if o.get(k)}
            for o in cs.obligations_dropped]
    return {
        "task": brief.task,
        "requirements": [{"id": r.id, "text": r.text, "task_quote": r.task_quote, "status": r.status,
                          "page_should": r.page_should.model_dump(), "unclear_reason": r.unclear_reason}
                         for r in brief.requirements],
        # each entry with its obligation_id (None: the whole requirement), so the judge answers per entry
        "not_covered_by_designer": not_covered_entries(cs.not_covered),
        "test_data_names": sorted((cs.test_data or {}).get("data") or {}),
        "ui_targets": [{k: v for k, v in {
                            "id": t.id, "page": t.page, "kind": t.kind, "name": t.name, "locator": t.locator,
                            "for_target": t.for_target, "navigation": t.navigation, "state": t.state,
                            "shown_when": t.shown_when, "admin_settings": settings.get(t.id, []), "note": t.note,
                            "validation_rules_live": (t.live or {}).get("validation_rules")}.items()
                        if v not in (None, [], "") or k in ("navigation", "state")}
                       for tid in used if (t := targets.get(tid))],
        "cited_code": sources,
        "cases": cases,
        **out_extra,
    }


def judge_prompt(payload: Dict[str, Any]) -> str:
    return ("Judge these test cases. Everything you may use is below; `cited_code` holds the exact code lines each "
            "kb assertion cites (line numbers first).\n\n" + json.dumps(payload, indent=1, ensure_ascii=False) +
            "\n\nReply with the JSON object only.")


def parse_judge(text: str) -> JudgeOutput:
    return JudgeOutput.model_validate(extract_json(text))


def check_judge(out: JudgeOutput, cs: CaseSet, only: Optional[Any] = None) -> Dict[str, Any]:
    """The judge's reply, cleaned: only known cases (of `only`, when given), scores in 1-5, verdicts known; skipped
    cases listed."""
    ids = {c.id for c in cs.cases if only is None or c.id in set(only)}
    req_ids = {r["id"] for r in cs.requirements}
    cases: Dict[str, Dict[str, Any]] = {}
    dropped = []
    for r in out.cases:
        if r.case_id not in ids:
            dropped.append(r.case_id)
            continue
        d = r.model_dump()
        for k in SCORES:
            d[k] = max(1, min(5, int(d.get(k) or 1)))
        d["verdict"] = (d.get("verdict") or "revise").strip().lower()
        if d["verdict"] not in {"approve", "revise", "reject"}:
            d["verdict"] = "revise"
        if d["verdict"] == "approve" and min(d[k] for k in SCORES) < MIN_SCORE:
            d["verdict"] = "revise"
            d["problems"] = [*d.get("problems", []), f"a score below {MIN_SCORE} (code rule: approve needs every score >= {MIN_SCORE})"]
        if d["verdict"] == "approve" and (d.get("bad_assertions") or not d.get("priority_ok", True)):
            d["verdict"] = "revise"
            d["problems"] = [*d.get("problems", []), "approved with bad assertions or a wrong priority (code rule: "
                                                     "approve needs neither)"]
        cases[r.case_id] = d
    gaps = [g.model_dump() for g in out.coverage_gaps if g.requirement_id in req_ids]
    designer_reasons: Dict[str, List[str]] = {}
    for n in cs.not_covered:
        designer_reasons.setdefault(n.requirement_id, []).append(n.reason)
    nc = []
    for x in out.not_covered:
        rid = str(x.get("requirement_id"))
        if rid not in designer_reasons:
            continue
        entry = {"requirement_id": rid, "accept": bool(x.get("accept", True)), "reason": str(x.get("reason") or ""),
                 # what the verdict was given on: a later round reuses it only while these entries are unchanged
                 "designer_reasons": sorted(designer_reasons[rid])}
        if x.get("obligation_id"):
            entry["obligation_id"] = str(x["obligation_id"])
        nc.append(entry)
    return {"cases": list(cases.values()), "coverage_gaps": gaps, "not_judged": sorted(ids - set(cases)),
            "unknown_case_ids": dropped, "not_covered": nc,
            "not_covered_rejected": sorted({x["requirement_id"] for x in nc if not x["accept"]})}


def build_judge(provider_name: Optional[str] = None, model_name: Optional[str] = None) -> Any:
    from google.adk.agents import LlmAgent

    from src.providers.registry import get_provider_registry
    from src.providers.temperature import factual_generate_config
    from src.skill_loader import load_skill

    model = bound_model(get_provider_registry().get_adk_model(provider_name=provider_name, model_name=model_name), stage="judge")
    instruction = load_skill("testgen-judge", fallback="Judge each test case against its sources; reply with JSON only.")
    return LlmAgent(
        name=AGENT_NAME, model=model,
        description="Stage 4b of test generation: a fresh-context critic of the test cases, no tools.",
        instruction=lambda _ctx, _text=instruction: _text,
        tools=[],
        generate_content_config=factual_generate_config(),
    )


async def judge_async(cs: CaseSet, brief: ContextBrief, m: UiMap, repo: RepoAtCommit, provider_name: Optional[str] = None,
                      model_name: Optional[str] = None, only: Optional[Any] = None) -> Dict[str, Any]:
    """One judge call in a NEW session (fresh context every round). Returns the checked verdicts, or {"error": ...}.
    `only`: ids of the cases to judge (the others are context)."""
    t0 = time.perf_counter()
    errors: List[Dict[str, Any]] = []
    try:  # a judge that cannot start leaves the gates standing, like one that fails later
        agent = build_judge(provider_name, model_name)
        payload = judge_payload(cs, brief, m, repo, only)
    except Exception as exc:  # noqa: BLE001
        msg = f"judge could not start: {type(exc).__name__}: {str(exc)[:300]}"
        return {"error": msg, "errors": [{"error": msg}], "seconds": round(time.perf_counter() - t0, 1)}

    async def flow(turn: Any) -> Optional[JudgeOutput]:
        reply = await turn(judge_prompt(payload))
        for attempt in range(2):
            try:
                return parse_judge(reply)
            except (ValueError, ValidationError, json.JSONDecodeError) as exc:
                errors.append({"error": f"{type(exc).__name__}: {str(exc)[:300]}", "reply_head": (reply or "")[:300]})
                if attempt == 0:
                    reply = await turn("Your reply was not the JSON object described. Reply with ONLY that JSON object now.")
        return None

    try:
        out = await asyncio.wait_for(_run(agent, flow), timeout=_env_int("QA_JUDGE_SECONDS", 900, 60))
    except asyncio.TimeoutError:
        out = None
        errors.append({"error": "judge stopped at the time limit (QA_JUDGE_SECONDS)"})
    except Exception as exc:  # noqa: BLE001 - the gates still stand without the judge
        out = None
        errors.append({"error": f"judge failed: {type(exc).__name__}: {str(exc)[:300]}"})
    res: Dict[str, Any] = check_judge(out, cs, only) if out is not None else {"error": (errors[-1]["error"] if errors else "no answer")}
    if out is not None:  # claims the code evidence refutes are overruled (kept in the verdict for audit)
        from src.qa_gen.agentic.judge_claims import verify_claims

        try:
            res = verify_claims(res, cs, m, repo)
        except Exception as exc:  # noqa: BLE001 - the judge's own verdicts stand when the check cannot run
            errors.append({"error": f"claim check failed: {type(exc).__name__}: {str(exc)[:200]}"})
    res["errors"] = errors
    res["seconds"] = round(time.perf_counter() - t0, 1)
    return res


def finalize(cs: CaseSet, judged: Optional[Dict[str, Any]]) -> CaseSet:
    """The review status of each case after the last round: approved only when the gates are clean and the judge approves."""
    verdicts = {c["case_id"]: c for c in (judged or {}).get("cases", [])}
    for c in cs.cases:
        j = verdicts.get(c.id)
        c.review["judge"] = j
        if c.review.get("gate_problems"):
            status = "rejected_by_checks"
        elif c.needs_clarification:
            status = "needs_clarification"
        elif judged is None or judged.get("error"):
            status = "not_judged"
        elif j is None:
            status = "not_judged"
        elif j["verdict"] == "approve":
            status = "approved"
        elif j["verdict"] == "reject":
            status = "rejected_by_judge"
        else:
            status = "revise"
        c.review["status"] = status
    approved = {c.id for c in cs.cases if c.review["status"] == "approved"}
    cs.coverage = {r: [cid for cid in ids if cid in approved] for r, ids in cs.coverage.items()}
    return cs
