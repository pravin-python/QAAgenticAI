from __future__ import annotations

"""Stages 3 + 4 runner (Designer + Judge): reads `requirements.json` and `ui_map.json` of a run, runs the designer with
the judge loop, and writes exactly two files next to them: `cases.json` (for the next agent: the cases, facts, obligations
and the judge's report under the key `judge`) and `cases.md` (for people: summary, coverage, obligations, every case, the
judge's verdicts). A CSV is not written; `render_csv` / `export_cases` / `qa_kb.py testgen-export` make one on request.

The run ledger starts with the citations stages 1 and 2 already verified (the brief's requirements, the map's targets
and pages), so the designer may cite them without reading them again; anything else it cites must be read in this run.

Before the designer runs, code prepares the evidence (`prepare_evidence`): the expected-result facts harvested from the
code (expected_facts.harvest), the test obligations of every requirement (obligations.plan) and numbered excerpts of every
range the brief and the map cite (`evidence_excerpts`). All their citations go into the ledger, they go into the prompt,
and facts and obligations are stored in `cases.json`; the obligations the planner dropped (past its caps) are logged in the
stage info, shown to the judge and listed in `cases.md`, never silent. Each round: auto-fix + gates on every case, the judge only on the
gate-clean cases whose content changed (verdicts are cached by content hash), and a partial `cases.json` / `cases.md`
(`stage.partial: true`) so a run cut off by its time limit still leaves its last evaluated set on disk.
"""

import csv
import hashlib
import io
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.qa_gen.agentic.context_checks import _CITE_PARTS, RepoAtCommit, _cite
from src.qa_gen.agentic.design_checks import (case_issues, issues_for_revision, load_test_data, recheck_obligations,
                                              set_from_output, set_issues, validate_cases, whole_requirement_reasons)
from src.qa_gen.agentic.explore_stage import load_brief
from src.qa_gen.agentic.models import CaseSet, ContextBrief, DesignerOutput, NotCovered, TestCase, UiMap

STAGE_GOAL = ("Write test cases for every requirement and every planned test obligation (functional, negative, boundary, "
              "regression and ui (incl. accessible names, keyboard) where the code shows the signal) whose expected results come only from the task "
              "or the code; auto-fix what code can, check them by code gates and a fresh-context critic")
EXCERPT_MAX_LINES = 600  # all excerpts of the design prompt together
EXCERPT_PAD = 3  # lines around each cited range: a value is often a few lines from the line stage 1 or 2 cited
EXCERPT_RANGE_MAX = 80  # a wider citation (a whole-file page citation) shows its first lines
EXCERPT_FIRST_PASS = 30  # every range gets this many lines first, so one big file cannot crowd out the rest
REVISION_EXCERPT_PAD = 6


def load_map(run_dir: Path) -> UiMap:
    return UiMap.model_validate(json.loads((Path(run_dir) / "ui_map.json").read_text(encoding="utf-8")))


def seed_ledger(ledger: Any, brief: ContextBrief, m: UiMap) -> int:
    n = 0
    for r in brief.requirements:
        for c in r.code:
            ledger.add_citation_string(c, origin="stage1")
            n += 1
    for t in m.targets:
        for c in t.code:
            ledger.add_citation_string(c, origin="stage2")
            n += 1
    for p in m.pages:
        for c in p.code:
            ledger.add_citation_string(c, origin="stage2")
            n += 1
    return n


# ----------------------------------------------------------------------------------------------------------------------
# evidence prepared before the designer runs
# ----------------------------------------------------------------------------------------------------------------------
def _merge_ranges(ranges: Sequence[Tuple[int, int]], gap: int = 2) -> List[Tuple[int, int]]:
    out: List[List[int]] = []
    for a, b in sorted(ranges):
        if out and a <= out[-1][1] + gap + 1:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def _numbered(lines: List[str], a: int, b: int) -> str:
    return "\n".join(f"{n}: {lines[n - 1][:300]}" for n in range(a, b + 1))


def evidence_excerpts(brief: ContextBrief, m: UiMap, repo: RepoAtCommit, max_lines: int = EXCERPT_MAX_LINES,
                      pad: int = EXCERPT_PAD) -> List[Dict[str, Any]]:
    """Numbered code of every range the brief (requirements) and the map (targets, pages) cite, each padded by `pad` lines,
    merged per file, at most `max_lines` lines in all. Order: files in the order they are first cited (requirements
    first), ranges by line. Every range first gets EXCERPT_FIRST_PASS lines, the rest is shared in the same order, so the
    result is the same for the same inputs. Each item: {cite, path, start, end, text}."""
    cites = [c for r in brief.requirements for c in r.code] + [c for t in m.targets for c in t.code]
    cites += [c for p in m.pages for c in p.code]
    per_file: Dict[Tuple[str, str], List[Tuple[int, int]]] = {}
    texts: Dict[str, List[str]] = {}
    for c in cites:
        mm = _CITE_PARTS.match(str(c).strip().strip("[]`").strip())
        if not mm:
            continue
        path = mm.group("path")
        if path not in texts:
            texts[path] = repo.lines(path) or []
        lines = texts[path]
        a, b = int(mm.group("a")), int(mm.group("b") or mm.group("a"))
        if not lines or a > len(lines):
            continue
        b = min(b, len(lines), a + EXCERPT_RANGE_MAX - 1)
        per_file.setdefault((path, mm.group("commit")), []).append((max(1, a - pad), min(len(lines), b + pad)))
    ranges = [(path, commit, a, b) for (path, commit), rs in per_file.items() for a, b in _merge_ranges(rs)]
    budget = max_lines
    ends: List[int] = []
    for _, _, a, b in ranges:  # first pass: the start of every range
        take = max(0, min(b - a + 1, EXCERPT_FIRST_PASS, budget))
        ends.append(a + take - 1)
        budget -= take
    for i, (_, _, a, b) in enumerate(ranges):  # second pass: the rest, in order
        extra = max(0, min(b - ends[i], budget))
        ends[i] += extra
        budget -= extra
    out = []
    for (path, commit, a, _), e in zip(ranges, ends):
        if e >= a:
            out.append({"cite": _cite(path, a, e, commit), "path": path, "start": a, "end": e,
                        "text": _numbered(texts[path], a, e)})
    return out


def prepare_evidence(brief: ContextBrief, m: UiMap, repo: RepoAtCommit, ledger: Any, themes: Optional[Sequence[str]] = None,
                     test_data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Facts, obligations and excerpts for the designer, with their citations added to the run ledger. Never raises: a
    part that fails is left empty and its error is reported (the designer then reads the code itself)."""
    from src.qa_gen.agentic.expected_facts import harvest, seed_facts
    from src.qa_gen.agentic.obligations import plan

    ev: Dict[str, Any] = {"facts": [], "obligations": [], "obligations_dropped": [], "excerpts": [], "errors": []}
    try:
        ev["facts"] = harvest(brief, m, repo, list(themes) if themes else None)
    except Exception as exc:  # noqa: BLE001 - the designer can still read the code itself
        ev["errors"].append(f"facts: {type(exc).__name__}: {str(exc)[:200]}")
    try:
        planned = plan(brief, m, ev["facts"], test_data)
        ev["obligations"] = list(planned)
        # a plain list (an older caller or a stub) has no `.dropped`: nothing is claimed about what was left out
        ev["obligations_dropped"] = [_dropped_row(o) for o in getattr(planned, "dropped", None) or []]
    except Exception as exc:  # noqa: BLE001
        ev["errors"].append(f"obligations: {type(exc).__name__}: {str(exc)[:200]}")
    try:
        ev["excerpts"] = evidence_excerpts(brief, m, repo)
    except Exception as exc:  # noqa: BLE001
        ev["errors"].append(f"excerpts: {type(exc).__name__}: {str(exc)[:200]}")
    seeded = seed_facts(ledger, ev["facts"]) if ledger is not None else 0
    for x in ev["excerpts"]:
        if ledger is not None:
            ledger.add_citation_string(x["cite"], origin="excerpt")
    by_type: Dict[str, int] = {}
    for o in ev["obligations"]:
        by_type[f"{o.type}/{o.level}"] = by_type.get(f"{o.type}/{o.level}", 0) + 1
    ev["stats"] = {"facts": len(ev["facts"]), "facts_seeded_citations": seeded, "obligations": len(ev["obligations"]),
                   "obligations_by_type": dict(sorted(by_type.items())), "excerpts": len(ev["excerpts"]),
                   "excerpt_lines": sum(x["end"] - x["start"] + 1 for x in ev["excerpts"])}
    if ev["obligations_dropped"]:  # never silent: id and reason of every test the planner did not ask for
        ev["stats"]["obligations_dropped"] = [{"id": d["id"], "reason": d["reason"]} for d in ev["obligations_dropped"]]
    if ev["errors"]:
        ev["stats"]["errors"] = ev["errors"]
    return ev


def _dropped_row(o: Any) -> Dict[str, Any]:
    """One planner-dropped obligation (a model or a dict) as a plain row for cases.json, the judge and cases.md."""
    get = o.get if isinstance(o, dict) else (lambda k, d=None: getattr(o, k, d))
    return {"id": str(get("id") or ""), "requirement_id": str(get("requirement_id") or ""), "type": get("type"),
            "level": get("level"), "title": str(get("title") or ""), "reason": " ".join(str(get("reason") or "").split())[:400]}


def output_from_set(cs: CaseSet) -> DesignerOutput:
    """The designer's part of an existing `cases.json` (for re-judging): code-made fields are dropped."""
    cases = []
    for c in cs.cases:
        d = c.model_dump(exclude={"review", "expected", "data_generated"})
        d["trace"]["ui_target_ids"] = []
        cases.append(TestCase.model_validate(d))
    return DesignerOutput(cases=cases, not_covered=[NotCovered(**n.model_dump()) for n in cs.not_covered])


# ----------------------------------------------------------------------------------------------------------------------
# reports
# ----------------------------------------------------------------------------------------------------------------------
def _step_text(n: int, s: Any) -> str:
    bits = [f"{n}. {s.action}"]
    if s.url:
        bits.append(s.url)
    if s.target:
        bits.append(s.target)
    if s.locator and s.locator != s.target:
        bits.append(f"`{s.locator}`")
    if getattr(s, "to", None):
        bits.append(f"onto {s.to}" + (f" `{s.to_locator}`" if s.to_locator and s.to_locator != s.to else ""))
    if s.data is not None:
        bits.append(f"data `{s.data}`" + (f" ({s.data_source})" if s.data_source else ""))
    if s.note:
        bits.append(f"- {s.note}")
    return " ".join(bits)


def _cell(text: str) -> str:
    """Text safe inside a Markdown table cell."""
    return " ".join(str(text or "").split()).replace("|", "\\|")


def _yes(v: Any) -> str:
    return "yes" if v else "NO"


def _judge_counts(cs: CaseSet) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for c in cs.cases:
        v = (c.review.get("judge") or {}).get("verdict") or "not judged"
        counts[v] = counts.get(v, 0) + 1
    return counts


def _summary_md(cs: CaseSet) -> List[str]:
    """The run at a glance for a person: counts, requirement handling, obligations, judge, done-when, how it ended."""
    status: Dict[str, int] = {}
    for c in cs.cases:
        status[c.review.get("status", "?")] = status.get(c.review.get("status", "?"), 0) + 1
    s = (cs.validation or {}).get("summary") or {}
    rep = (cs.validation or {}).get("obligations") or {}
    out = ["## Summary", "", f"- Cases: {len(cs.cases)} (" + (", ".join(f"{k}: {v}" for k, v in sorted(status.items())) or "none") + ")",
           f"- Requirements: {len(cs.requirements)}; without an approved case, a question or an accepted reason: "
           f"{', '.join(s.get('requirements_without_approved_case') or []) or 'none'}"]
    if s.get("requirements_with_question_only"):
        out.append(f"- Requirements with only a question for a person: {', '.join(s['requirements_with_question_only'])}")
    if cs.obligations:
        must = [o for o in cs.obligations if o.get("level") == "must"]
        out.append(f"- Planned test obligations: {len(cs.obligations)} ({len(must)} must); covered by a case: "
                   f"{len(rep.get('covered') or {})}; explained: {len(rep.get('explained') or {})}; must still not covered: "
                   f"{', '.join(rep.get('not_covered_must') or []) or 'none'}")
    if cs.obligations_dropped:
        out.append(f"- Obligations the planner did NOT ask for (past its caps): {len(cs.obligations_dropped)} (listed below)")
    out.append("- Code checks: " + (f"{len((cs.validation or {}).get('problems') or [])} problem(s)"
                                    if (cs.validation or {}).get("problems") else "no problems"))
    jm = (cs.judge or {}).get("model") or (cs.stage or {}).get("judge_model")
    out.append("- Judge" + (f" ({jm[0]}: {jm[1]})" if isinstance(jm, (list, tuple)) and len(jm) == 2 else f" ({jm})" if jm else "")
               + ": " + (", ".join(f"{k}: {v}" for k, v in sorted(_judge_counts(cs).items())) or "no cases"))
    if cs.done_when:
        out.append("- Done when: " + "; ".join(f"{k.replace('_', ' ')}: {_yes(v)}" for k, v in cs.done_when.items()))
    st = cs.stage or {}
    for key, label in (("failed", "FAILED"), ("stopped_early", "Stopped early"), ("partial", "PARTIAL (the run did not finish)")):
        if st.get(key):
            out.append(f"- {label}" + ("" if st[key] is True else f": {st[key]}"))
    return out


def _verdicts_md(cs: CaseSet) -> List[str]:
    out = ["## Verdicts", "", "| Case | Status | Code checks | Judge | Title |", "|---|---|---|---|---|"]
    for c in cs.cases:
        j = c.review.get("judge") or {}
        out.append(f"| {c.id} | {c.review.get('status')} | {len(c.review.get('gate_problems') or [])} problem(s) | "
                   f"{j.get('verdict') or '-'} | {_cell(c.title)} |")
    return out


def _judge_set_md(cs: CaseSet) -> List[str]:
    """The judge's answers about the SET: coverage gaps and its verdict on each `not_covered` reason."""
    sl = (cs.judge or {}).get("set_level") or {}
    gaps, answers = sl.get("coverage_gaps") or [], sl.get("not_covered") or []
    if not gaps and not answers:
        return []
    out = ["", "## Judge: the set", ""]
    out += [f"- Coverage gap: {g.get('requirement_id')}: {g.get('missing')}" for g in gaps]
    for x in answers:
        what = x.get("obligation_id") or x.get("requirement_id")
        out.append(f"- Not covered {what}: " + ("accepted" if x.get("accept", True) else "REJECTED") +
                   (f" ({x['reason']})" if x.get("reason") else ""))
    return out


def render_md(cs: CaseSet) -> str:
    """cases.md, for people: summary, coverage, obligations (also the dropped ones), the judge's verdicts, every case."""
    counts: Dict[str, int] = {}
    for c in cs.cases:
        counts[c.review.get("status", "?")] = counts.get(c.review.get("status", "?"), 0) + 1
    out = [f"# Test cases: {cs.project} ({cs.run_id})", "", f"Task: {cs.task or '-'}", "",
           f"Site: {cs.base_url or '-'} | KB commit {str((cs.kb or {}).get('commit') or '')[:10]} | "
           + ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())), ""]
    out += _summary_md(cs)
    out += ["", "## Coverage", "", "| Requirement | Approved cases |", "|---|---|"]
    for r in cs.requirements:
        out.append(f"| {_cell(r['id'] + ': ' + str(r['text']))} | {', '.join(cs.coverage.get(r['id']) or []) or '**none**'} |")
    for n in cs.not_covered:
        what = n.requirement_id + (f" ({n.obligation_id})" if n.obligation_id else "")
        out.append(f"\nNot covered: {what}: {n.reason}")
    if cs.obligations:  # the tests code planned, and which case covers each
        rep = (cs.validation or {}).get("obligations") or {}
        status = {c.id: c.review.get("status") for c in cs.cases}
        out += ["", "## Test obligations (planned by code)", "", "| Obligation | Level | Type | Covered by |", "|---|---|---|---|"]
        for o in cs.obligations:
            by = [f"{cid} ({status.get(cid)})" for cid in (rep.get("covered") or {}).get(o["id"], [])]
            why = (rep.get("explained") or {}).get(o["id"])
            out.append(f"| {_cell(o['id'] + ': ' + str(o.get('title') or ''))} | {o.get('level')} | {o.get('type')} | "
                       f"{_cell(', '.join(by) or (why or '**none**'))} |")
    if cs.obligations_dropped:  # past the planner's caps: nobody was asked to write these tests
        out += ["", "## Test obligations NOT planned (past the planner's caps)", "",
                "| Obligation | Level | Type | Why not planned |", "|---|---|---|---|"]
        for o in cs.obligations_dropped:
            out.append(f"| {_cell(str(o.get('id')) + ': ' + str(o.get('title') or ''))} | {o.get('level')} | {o.get('type')} | "
                       f"{_cell(o.get('reason') or '')} |")
    if cs.cases:
        out += [""] + _verdicts_md(cs)
    out += _judge_set_md(cs)
    for c in cs.cases:
        out += ["", f"## {c.id}: {c.title}", "",
                f"- Status: **{c.review.get('status')}** | type {c.type} | priority {c.priority} | requirements "
                f"{', '.join(c.requirement_ids)} | automatable {c.automatable} | writes data {c.writes_data}"
                + (f" | covers {', '.join(c.covers)}" if c.covers else "")]
        if c.needs_clarification:
            out.append(f"- Needs clarification: {c.needs_clarification}")
        for label, items in (("Preconditions", c.preconditions), ("State", c.state_requirements), ("Setup", c.setup),
                             ("Cleanup", c.cleanup)):
            if items:
                out.append(f"- {label}: " + "; ".join(items))
        if c.steps:
            out += ["", "Steps:", ""] + [_step_text(i, s) for i, s in enumerate(c.steps, 1)]
        if c.assertions:
            out += ["", "Expected:", ""]
            for a in c.assertions:
                when = f" (after step {a.after_step})" if a.after_step else ""
                out.append(f"- {a.id}: {a.says or a.kind}{when} [{a.source}: {a.ref}]")
        if c.data_generated:
            out.append(f"\nGenerated data (not from the user's test data): {', '.join(c.data_generated)}")
        probs = c.review.get("gate_problems") or []
        if probs:
            out += ["", "Code checks:"] + [f"- {p['item']}: {p['detail']}" for p in probs]
        j = c.review.get("judge") or {}
        if j:
            out.append(f"\nJudge: {j.get('verdict')} (relevance {j.get('relevance')}, sources {j.get('assertions_follow_source')}, "
                       f"clarity {j.get('clarity')}, testability {j.get('testability')})"
                       + ("" if not j.get("problems") else ": " + "; ".join(j["problems"])))
            bad = j.get("bad_assertions") or []
            if bad:
                out.append("Judge on the assertions: " + "; ".join(f"{b.get('id')}: {b.get('reason')}" for b in bad))
        else:
            out.append("\nJudge: not judged")
    if cs.not_ui_testable:
        out += ["", "## Not UI-testable (needs unit or integration tests)", ""]
        out += [f"- {n.get('item')}: {n.get('reason')}" for n in cs.not_ui_testable]
    return "\n".join(out) + "\n"


def render_csv(cs: CaseSet) -> str:
    """One row per case, for a spreadsheet. Not written by a run: `testgen-export --format csv` makes it on request."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "status", "title", "type", "priority", "requirements", "preconditions", "steps", "expected",
                "sources", "automatable", "needs_clarification", "covers"])
    for c in cs.cases:
        w.writerow([c.id, c.review.get("status"), c.title, c.type, c.priority, " ".join(c.requirement_ids),
                    "\n".join(c.preconditions + c.state_requirements), "\n".join(_step_text(i, s) for i, s in enumerate(c.steps, 1)),
                    "\n".join(c.expected), "\n".join(f"{a.id}: {a.source} {a.ref}" for a in c.assertions), c.automatable,
                    c.needs_clarification or "", " ".join(c.covers)])
    return buf.getvalue()


def write_outputs(cs: CaseSet, judged_rounds: List[Dict[str, Any]], run_dir: Path) -> Dict[str, str]:
    """The run's two files: `cases.json` (for the next agent: the cases and everything around them, and the judge's report
    under the key `judge`) and `cases.md` (for people). A CSV is not written: `render_csv` / `testgen-export` make one on
    request."""
    d = Path(run_dir)
    paths = {"cases_json": d / "cases.json", "cases_md": d / "cases.md"}
    cs.judge = {**(cs.judge or {}), "run_id": cs.run_id, "rounds": judged_rounds}
    paths["cases_json"].write_text(json.dumps(cs.model_dump(mode="json"), indent=1, ensure_ascii=False), encoding="utf-8")
    paths["cases_md"].write_text(render_md(cs), encoding="utf-8")
    return {k: str(v) for k, v in paths.items()}


def load_cases(run_dir: Path) -> CaseSet:
    """`cases.json` of a run folder. The judge's report is its key `judge`; a run folder from before that change keeps it
    in `judge.json`, which is used when `cases.json` has none."""
    d = Path(run_dir)
    if d.is_file():
        d = d.parent
    data = json.loads((d / "cases.json").read_text(encoding="utf-8"))
    legacy = d / "judge.json"
    if not data.get("judge") and legacy.exists():
        try:
            data["judge"] = json.loads(legacy.read_text(encoding="utf-8"))
        except ValueError:
            pass
    return CaseSet.model_validate(data)


def export_cases(run_dir: Path, fmt: str) -> str:
    """cases.json of a run folder as CSV text (`csv`) or Markdown (`md`), for `testgen-export`."""
    cs = load_cases(run_dir)
    if fmt == "csv":
        return render_csv(cs)
    if fmt == "md":
        return render_md(cs)
    raise ValueError(f"unknown format {fmt!r}: use csv or md")


def summarize(cs: CaseSet, judged: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """A requirement is handled by an approved case, by a question for a person (`needs_clarification`, gate-clean), or
    by a `not_covered` reason the judge did not reject."""
    status: Dict[str, int] = {}
    for c in cs.cases:
        status[c.review.get("status", "?")] = status.get(c.review.get("status", "?"), 0) + 1
    rejected = set((judged or {}).get("not_covered_rejected") or [])
    reasons = whole_requirement_reasons(cs.not_covered) - rejected  # an obligation's entry does not excuse a requirement
    questions = {r for c in cs.cases if c.review.get("status") == "needs_clarification" for r in c.requirement_ids}
    return {"cases": len(cs.cases), "status": status,
            "requirements_with_question_only": sorted(r for r, ids in cs.coverage.items() if not ids and r in questions),
            "not_covered_reasons_rejected_by_judge": sorted(rejected),
            "requirements_without_approved_case": [r for r, ids in cs.coverage.items() if not ids
                                                   and r not in reasons and r not in questions]}


# ----------------------------------------------------------------------------------------------------------------------
# runners
# ----------------------------------------------------------------------------------------------------------------------
def map_state(run_dir: Path, m: UiMap) -> Dict[str, Any]:
    """Which `ui_map.json` the cases were designed from: its hash, and whether the live probe checked it (and how). Later
    stages compare it with the map on disk: a re-explore renumbers the targets, a re-probe changes what is known live."""
    p = Path(run_dir) / "ui_map.json"
    try:
        sha = hashlib.sha256(p.read_bytes()).hexdigest()[:16] if p.is_file() else None
    except OSError:
        sha = None
    live = (m.validation or {}).get("live") or {}
    probed = any(t.live for t in m.targets)
    return {"sha": sha, "probed": probed, "probe_ok": live.get("ok", probed) if live or probed else None,
            "probe_error": live.get("error")}


def _setup(run_path: Path, repo_dir: Optional[Path]) -> Tuple[Path, ContextBrief, UiMap, RepoAtCommit, List[str]]:
    from src.config import get_settings
    from src.qa_gen.agentic.themes import candidate_themes

    run_dir = Path(run_path)
    if run_dir.is_file():
        run_dir = run_dir.parent
    brief = load_brief(run_dir)
    m = load_map(run_dir)
    kb = brief.kb or {}
    rd = repo_dir or (get_settings().raw_dir / brief.project / "git_mirror")
    repo = RepoAtCommit(rd if rd.exists() else None, kb.get("commit") or "")
    themes = candidate_themes(repo, kb.get("theme")) if repo.head_matches else []
    return run_dir, brief, m, repo, themes


def set_level(judged: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The judge's answers about the SET in a judgement (coverage gaps, its verdicts on the `not_covered` entries): also
    present in a failed call's result, which carries the last good ones. None when there are none."""
    sl = {k: list((judged or {}).get(k) or []) for k in ("coverage_gaps", "not_covered", "not_covered_rejected")}
    return sl if any(sl.values()) else None


def usable_judgement(judged: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """What the revision may use of a judgement: all of it when the call succeeded, else only the carried set-level answers
    (a failed call with nothing reused still keeps a rejected `not_covered` reason alive), else None."""
    if not judged:
        return None
    return judged if not judged.get("error") else set_level(judged)


def judge_report(cs: CaseSet, judged: Optional[Dict[str, Any]], stage: Dict[str, Any]) -> Dict[str, Any]:
    """The judge's data kept in cases.json under `judge` (formerly judge.json), without the rounds (write_outputs adds
    them): the final verdict of each case with the content hash it was given on (a later re-judge reuses it while the
    case is unchanged and the model is the same), and the set-level answers with the key they depend on."""
    return {"run_id": cs.run_id, "model": stage.get("judge_model"), "judged": judged is not None,
            "error": (judged or {}).get("error") or (judged or {}).get("error_this_round"),
            "final": [{"case": c.id, "status": c.review.get("status"), "content_hash": content_hash(cs, c.id),
                       "gate_problems": c.review.get("gate_problems"), "judge": c.review.get("judge")} for c in cs.cases],
            "set_level": set_level(judged) or {}, "set_key": set_key(cs)}


def _finish(cs: CaseSet, judged: Optional[Dict[str, Any]], stage: Dict[str, Any]) -> CaseSet:
    from src.qa_gen.agentic.design_checks import recheck_obligations
    from src.qa_gen.agentic.judge import finalize

    finalize(cs, judged)
    recheck_obligations(cs, usable_judgement(judged))  # a reason the judge rejected explains no obligation
    s = summarize(cs, judged)
    cs.stage = stage
    cs.done_when = {
        "every_requirement_has_an_approved_case_or_a_reason": not s["requirements_without_approved_case"],
        "every_case_passes_the_code_gates": not any(c.review.get("gate_problems") for c in cs.cases),
        "every_case_judged": judged is not None and not judged.get("error") and not judged.get("not_judged"),
    }
    if (cs.validation or {}).get("obligations") is not None:
        cs.done_when["every_must_obligation_covered_or_explained"] = not cs.validation["obligations"]["not_covered_must"]
    cs.validation["summary"] = s
    cs.judge = judge_report(cs, judged, stage)
    return cs


def _content(cs: CaseSet, case_id: str) -> str:
    c = next((c for c in cs.cases if c.id == case_id), None)
    if c is None:
        return ""
    d = c.model_dump(exclude={"review", "expected", "data_generated"})
    for a in d.get("assertions") or []:  # a field that is not set is not part of the content (hashes of older runs stay valid)
        if a.get("after_step") is None:
            a.pop("after_step", None)
    return json.dumps(d, sort_keys=True, default=str)


def content_hash(cs: CaseSet, case_id: str) -> str:
    """Key of a judged case: the same evaluated content gets the same verdict, so it is never judged twice."""
    return hashlib.sha1(_content(cs, case_id).encode("utf-8")).hexdigest()[:16]


def carry_forward(cs: CaseSet, failed: Dict[str, Any], last: Dict[str, Tuple[str, Dict[str, Any]]]) -> Dict[str, Any]:
    """The judge failed this round: cases unchanged since the last judgement keep that verdict; the rest stay not judged."""
    kept = [v for cid, (content, v) in last.items() if any(c.id == cid for c in cs.cases) and _content(cs, cid) == content]
    if not kept:
        return failed
    ids = {c.id for c in cs.cases}
    return {"cases": kept, "coverage_gaps": [], "not_judged": sorted(ids - {v["case_id"] for v in kept}),
            "unknown_case_ids": [], "not_covered": [], "not_covered_rejected": [], "carried_forward": True,
            "error_this_round": failed.get("error"), "errors": failed.get("errors") or [], "seconds": failed.get("seconds")}


def judge_plan(cs: CaseSet, cache: Dict[str, Dict[str, Any]]) -> Tuple[List[str], Dict[str, Dict[str, Any]]]:
    """(case ids to judge now, verdicts reused from the cache by content hash). Cases the gates rejected and questions for
    a person are not judged: their status does not depend on the judge, and the judge only echoed the gate's findings."""
    to_judge: List[str] = []
    reused: Dict[str, Dict[str, Any]] = {}
    for c in cs.cases:
        if c.review.get("gate_problems") or c.needs_clarification:
            continue
        v = cache.get(content_hash(cs, c.id))
        if v is not None:
            reused[c.id] = {**v, "case_id": c.id}
        else:
            to_judge.append(c.id)
    return to_judge, reused


def set_key(cs: CaseSet) -> str:
    """What the judge's set-level answers (coverage gaps, not_covered) depend on besides the cases it judges."""
    return json.dumps([sorted((n.requirement_id, n.reason) for n in cs.not_covered),
                       sorted((c.id, c.title, tuple(c.requirement_ids), tuple(c.covers)) for c in cs.cases)], default=str)


def carried_set_answers(cs: CaseSet, last: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The set-level answers of the last good judgement (`last`) that still apply to `cs`: its coverage gaps, and its
    verdicts on the not_covered entries of requirements whose entries are unchanged since (judge.check_judge stores the
    designer's reasons each verdict was given on, `designer_reasons`)."""
    last = last or {}
    now: Dict[str, List[str]] = {}
    for n in cs.not_covered:
        now.setdefault(n.requirement_id, []).append(n.reason)
    same = {x.get("requirement_id") for x in last.get("not_covered") or [] if x.get("requirement_id") in now and (
        x.get("designer_reasons") is None or sorted(x["designer_reasons"]) == sorted(now[x["requirement_id"]]))}
    nc = [x for x in last.get("not_covered") or [] if x.get("requirement_id") in same]
    return {"coverage_gaps": list(last.get("coverage_gaps") or []), "not_covered": nc,
            "not_covered_rejected": sorted({r for r in last.get("not_covered_rejected") or [] if r in same})}


def combine_judgement(cs: CaseSet, fresh: Optional[Dict[str, Any]], reused: Dict[str, Dict[str, Any]], to_judge: List[str],
                      last: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """One round's judgement from this round's judge reply (`fresh`, None when nothing was sent) and the cached verdicts
    of unchanged cases. A failed judge keeps the cached verdicts (the rest stay not judged); with nothing cached the
    failure stands (every case not judged)."""
    if fresh is None:
        base: Dict[str, Any] = {"cases": [], "not_judged": [], "unknown_case_ids": [],
                                "coverage_gaps": list((last or {}).get("coverage_gaps") or []),
                                "not_covered": list((last or {}).get("not_covered") or []),
                                "not_covered_rejected": list((last or {}).get("not_covered_rejected") or []),
                                "judge_not_called": True}
    elif fresh.get("error"):
        # the call failed: the set-level answers of the last good judgement still stand (a rejected not_covered reason
        # stays rejected while that entry is unchanged), and the cases sent stay not judged
        carried = carried_set_answers(cs, last)
        if not reused:
            return {**fresh, **carried}
        base = {"cases": [], "not_judged": sorted(to_judge), "unknown_case_ids": [], **carried, "carried_forward": True,
                "error_this_round": fresh.get("error"), "errors": fresh.get("errors") or [], "seconds": fresh.get("seconds")}
    else:
        base = dict(fresh)
    order = {c.id: i for i, c in enumerate(cs.cases)}
    base["cases"] = sorted([*reused.values(), *base.get("cases", [])], key=lambda v: order.get(v["case_id"], 1 << 30))
    base["reused"] = sorted(reused, key=lambda cid: order.get(cid, 0))
    base["judged_now"] = list(to_judge)
    return base


def _round_score(cs: CaseSet, judged: Optional[Dict[str, Any]]) -> Tuple[int, int]:
    """(cases the gates pass and the judge approves, minus gate problems) of one evaluated round."""
    ok = {v["case_id"] for v in (judged or {}).get("cases", []) if v.get("verdict") == "approve"}
    approved = sum(1 for c in cs.cases if c.id in ok and not c.review.get("gate_problems"))
    return approved, -len(cs.validation.get("problems") or [])


def _case_refs(c: TestCase, problems: List[str]) -> List[str]:
    """kb citations of the case's assertions that a problem names (by citation or by assertion id), else all of them."""
    named, refs = [], []
    for a in c.assertions:
        if a.source != "kb" or not a.ref:
            continue
        refs.append(a.ref)
        if any(a.ref in p or f"{a.id}:" in p for p in problems):
            named.append(a.ref)
    return list(dict.fromkeys(named or refs))


def revision_request(cs: CaseSet, judged: Optional[Dict[str, Any]], repo: RepoAtCommit, ledger: Any = None,
                     max_facts: int = 8) -> Dict[str, Any]:
    """The targeted revision for the designer: every case with a gate problem or a judge verdict other than approve,
    each with its problems, the facts that matter (named by its assertions, of the obligations it covers, of its targets)
    and the code around the citations a problem names (added to the run ledger, so they may be cited); the set-level
    problems; and the frozen (clean) case ids."""
    from src.qa_gen.agentic.expected_facts import facts_for_prompt

    judge = judged if judged and not judged.get("error") else None
    per_case = case_issues(cs, judge)
    obls = {o.get("id"): o for o in cs.obligations or []}
    failing, frozen = [], []
    for c in cs.cases:
        probs = per_case.get(c.id) or []
        if not probs:
            frozen.append(c.id)
            continue
        want = [a.fact for a in c.assertions if a.fact]
        want += [f for oid in c.covers for f in (obls.get(oid) or {}).get("fact_ids") or []]
        targets = set(c.trace.ui_target_ids)
        facts = [f for f in cs.facts or [] if f.get("id") in set(want)]
        facts += [f for f in cs.facts or [] if f not in facts and set(f.get("target_ids") or []) & targets]
        code: Dict[str, str] = {}
        for ref in _case_refs(c, probs)[:4]:
            mm = _CITE_PARTS.match(ref.strip().strip("[]`").strip())
            lines = repo.lines(mm.group("path")) if mm else None
            if not mm or not lines:
                continue
            a = max(1, int(mm.group("a")) - REVISION_EXCERPT_PAD)
            b = min(len(lines), int(mm.group("b") or mm.group("a")) + REVISION_EXCERPT_PAD, a + 40)
            wide = _cite(mm.group("path"), a, b, mm.group("commit"))
            code[wide] = _numbered(lines, a, b)
            if ledger is not None:
                ledger.add_citation_string(wide, origin="revision")
        item: Dict[str, Any] = {"id": c.id, "problems": probs,
                                "case": c.model_dump(mode="json", exclude={"review", "expected", "data_generated"},
                                                     exclude_none=True)}
        if facts:
            item["facts"] = facts_for_prompt(facts[:max_facts])
        if code:
            item["code"] = code
        failing.append(item)
    return {"failing": failing, "set_problems": set_issues(cs, judge), "frozen": frozen}


async def judge_cached(cs: CaseSet, brief: ContextBrief, m: UiMap, repo: RepoAtCommit, jprov: Optional[str],
                       jmodel: Optional[str], cache: Dict[str, Dict[str, Any]], last: Dict[str, Any]) -> Dict[str, Any]:
    """One judgement of `cs`: the judge sees only the cases whose content has no cached verdict (one retry on an error);
    unchanged cases keep their verdict. `cache` (content hash -> verdict) and `last` ({judged, set_key}: the last good
    judgement and the set key it was given on) are updated. With nothing new to judge there is no call, and the set-level
    answers of the last good judgement stand."""
    from src.qa_gen.agentic import judge as judge_module

    to_judge, reused = judge_plan(cs, cache)
    key = set_key(cs)
    fresh = None
    # nothing new to judge: no call; a changed not_covered list is new
    if to_judge or (key != last.get("set_key") and cs.not_covered):
        fresh = await judge_module.judge_async(cs, brief, m, repo, jprov, jmodel, only=to_judge)
        if fresh.get("error"):  # one retry: a rate limit or a time-out is not the designer's fault
            retry = await judge_module.judge_async(cs, brief, m, repo, jprov, jmodel, only=to_judge)
            retry["errors"] = [*(fresh.get("errors") or []), *(retry.get("errors") or [])]
            fresh = retry
    judged = combine_judgement(cs, fresh, reused, to_judge if fresh is not None else [], last.get("judged"))
    if fresh is not None and not fresh.get("error"):
        cache.update({content_hash(cs, v["case_id"]): v for v in fresh.get("cases", [])})
        last["set_key"] = key
    if not judged.get("error") and not judged.get("error_this_round"):  # a failed call never replaces a good answer
        last["judged"] = judged
    return judged


def run_design(run_path: Path, test_data_path: Optional[Path] = None, provider_name: Optional[str] = None,
               model_name: Optional[str] = None, judge_provider: Optional[str] = None, judge_model: Optional[str] = None,
               use_judge: bool = True, repo_dir: Optional[Path] = None) -> Dict[str, Any]:
    from src.providers.registry import get_provider_registry
    from src.qa_gen.agentic.designer import (AGENT_NAME, design, designer_budget, max_rounds, revision_allowance,
                                             run_seconds)
    from src.qa_gen.agentic.explorer import _SCAN_CTX, set_scan_context
    from src.qa_gen.agentic.judge import judge_model_choice, resolve_judge_model
    from src.retrieval.evidence import clear_ledger, start_ledger

    from src.providers.model_fallback import stage_model, stage_provider

    # the same per-stage models whether run alone (testgen-design) or from the pipeline: CLI > providers.yaml testgen_stages
    provider_name, model_name = stage_provider("designer", provider_name), stage_model("designer", model_name)
    judge_provider, judge_model = stage_provider("judge", judge_provider), stage_model("judge", judge_model)
    run_dir, brief, m, repo, themes = _setup(run_path, repo_dir)
    test_data = load_test_data(test_data_path)
    jp, jm = judge_model_choice(judge_provider, judge_model)
    prov, model = get_provider_registry().resolve_llm_model(provider_name=provider_name, model_name=model_name, fast=False)
    jprov, jmodel = resolve_judge_model(jp, jm, (prov, model))
    stage: Dict[str, Any] = {
        "n": 3, "name": "Designer + Judge", "goal": STAGE_GOAL,
        "done_by": f"AI designer `{AGENT_NAME}` ({prov}: {model}), KB tools only; code facts, obligations, auto-fix and "
                   "gates; " + (f"AI judge `testgen_judge` ({jprov}: {jmodel}), fresh context, no tools" if use_judge
                                else "no AI judge"),
        "input": ["requirements.json", "ui_map.json"] + ([str(test_data_path)] if test_data_path else []),
        "tool_budget": designer_budget(), "revision_extra_calls": revision_allowance(), "max_revision_rounds": max_rounds(),
        "time_limit_seconds": run_seconds(), "judge_same_model_as_designer": (jprov, jmodel) == (prov, model),
        "designer_model": [prov, model], "judge_model": f"{jprov}: {jmodel}" if use_judge else None,
        "ui_map": map_state(run_dir, m),
    }
    ledger = start_ledger()
    stage["ledger_seeded_citations"] = seed_ledger(ledger, brief, m)
    token = set_scan_context(repo, themes, (brief.kb or {}).get("theme"))
    ev = prepare_evidence(brief, m, repo, ledger, themes, test_data)
    stage["evidence"] = ev["stats"]
    facts, obligations = ev["facts"], ev["obligations"]
    dropped_rows = list(ev.get("obligations_dropped") or [])
    fact_rows = [f.model_dump(mode="json") for f in facts]
    obligation_rows = [o.model_dump(mode="json") for o in obligations]
    judged_rounds: List[Dict[str, Any]] = []
    evaluated: List[Tuple[int, CaseSet, Optional[Dict[str, Any]]]] = []
    cache: Dict[str, Dict[str, Any]] = {}  # content hash -> verdict of that exact case content
    last: Dict[str, Any] = {"judged": None, "set_key": None}

    async def judge_round(cs: CaseSet) -> Optional[Dict[str, Any]]:
        return await judge_cached(cs, brief, m, repo, jprov, jmodel, cache, last)

    async def evaluate(out: DesignerOutput, rnd: int) -> Tuple[Any, List[str], Dict[str, Any]]:
        cs = set_from_output(out, brief, m, stage, test_data)
        cs.facts, cs.obligations, cs.obligations_dropped = fact_rows, obligation_rows, dropped_rows
        # the last good judgement's rejected `not_covered` reasons (still unchanged in this set) explain no obligation
        validate_cases(cs, brief, m, repo, ledger, test_data, facts=facts, obligations=obligations, autofix=True,
                       judge=carried_set_answers(cs, last["judged"]))
        evaluated.append((rnd, cs, None))  # the gated set is kept even if the judge call never returns
        judged = await judge_round(cs) if use_judge else None
        evaluated[-1] = (rnd, cs, judged)
        from src.qa_gen.agentic.judge_claims import overruled_count

        by_case: Dict[str, List[str]] = {}
        for p in cs.validation["problems"]:  # what each round's gates found, per case (a count alone hid round 2's)
            by_case.setdefault(p.get("case") or "(set)", []).append(f"{p.get('code')} {p.get('item')}")
        judged_rounds.append({"round": rnd, "gate_problems": len(cs.validation["problems"]),
                              "gate_problems_by_case": by_case, "judge_claims_overruled": overruled_count(judged),
                              "auto_fixed": cs.validation.get("auto_fixed") or {},
                              "requirements_not_covered": cs.validation["requirements_not_covered"],
                              "obligations_not_covered": (cs.validation.get("obligations") or {}).get("not_covered_must", []),
                              "judge": judged})
        # a failed call with nothing reused has no verdicts, but its carried set-level answers (a rejected `not_covered`
        # reason) still count: they keep the loop from ending early
        ok_judge = usable_judgement(judged)
        recheck_obligations(cs, ok_judge)
        issues = issues_for_revision(cs, ok_judge)
        _write_partial(cs, judged, stage, judged_rounds, run_dir, rnd)
        return (cs, judged), issues, revision_request(cs, ok_judge, repo, ledger)

    try:
        res, info = design(brief.project, brief, m, test_data, evaluate, provider_name, model_name,
                           facts=facts, obligations=obligations, excerpts=ev["excerpts"])
    finally:
        clear_ledger()
        _SCAN_CTX.reset(token)
    if res is not None and len(evaluated) > 1:  # keep the best round, not merely the last one
        rnd, cs_best, judged_best = max(evaluated, key=lambda x: (_round_score(x[1], x[2]), x[0]))
        if cs_best is not res[0]:
            res = (cs_best, judged_best)
            stage["kept_round"] = rnd
    if res is None and evaluated:  # cut off after the gates of a round (e.g. while judging): keep that gated set
        rnd, cs_last, judged_last = evaluated[-1]
        res = (cs_last, judged_last)
        stage["kept_round"] = rnd
    errors = [e["error"] for e in (info.get("errors") or []) if e.get("error", "").startswith("designer ")]
    # the unreadable replies (error, size, start and end): without them a failed stage said only "never returned valid JSON"
    parse_errors = [e for e in (info.get("errors") or []) if not e.get("error", "").startswith("designer ")]
    if parse_errors:
        stage["parse_errors"] = parse_errors[-4:]
    if res is None:
        cs, judged = CaseSet(run_id=brief.run_id, project=brief.project, kb=brief.kb or {}, stage=stage, cases=[]), None
        stage["failed"] = errors[-1] if errors else "the designer never returned valid JSON"
        cs.validation = {"problems": [], "warnings": [], "requirements_not_covered": [r.id for r in brief.requirements]}
        cs.coverage = {r.id: [] for r in brief.requirements}
        cs.facts, cs.obligations, cs.obligations_dropped = fact_rows, obligation_rows, dropped_rows
    else:
        cs, judged = res
        if errors:
            stage["stopped_early"] = errors[-1]
    stage.update(rounds=info.get("rounds"), seconds=info.get("seconds"), tool_calls=len(info.get("kb_calls") or []),
                 repeat_reads_skipped=info.get("repeat_reads_skipped", 0), parse_errors=info.get("errors") or [])
    for k in ("time", "tool_stats", "final_forced"):
        if info.get(k):
            stage[k] = info[k]
    stage.pop("partial", None)
    cs.kb_calls = info.get("kb_calls") or []
    _finish(cs, judged, stage)
    if "failed" in stage:
        cs.validation["ok"] = False
    paths = write_outputs(cs, judged_rounds, run_dir)
    return {"cases": cs, "paths": paths, "run_dir": str(run_dir)}


def _write_partial(cs: CaseSet, judged: Optional[Dict[str, Any]], stage: Dict[str, Any], judged_rounds: List[Dict[str, Any]],
                   run_dir: Path, rnd: int) -> None:
    """cases.json / cases.md of the round just evaluated, marked partial: a run cut off later keeps it on disk."""
    try:
        p = cs.model_copy(deep=True)
        _finish(p, judged, {**stage, "partial": True, "rounds_evaluated": rnd})
        write_outputs(p, judged_rounds, run_dir)
    except Exception:  # noqa: BLE001 - a failed snapshot must not end the run
        pass


def previous_judgement(old: CaseSet, model: Optional[str]) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """What an earlier judgement (`old.judge`, from cases.json; or judge.json of an old run folder, see `load_cases`) lets a
    re-judge skip: (verdicts by case content hash, {judged: set-level answers, set_key}). Only when the same judge `model`
    gave them: another model is asked precisely because its opinion is wanted."""
    prev = old.judge or {}
    if not model or prev.get("model") != model:
        return {}, {"judged": None, "set_key": None}
    cache = {f["content_hash"]: {**f["judge"], "case_id": f.get("case") or f["judge"].get("case_id")}
             for f in prev.get("final") or [] if f.get("content_hash") and isinstance(f.get("judge"), dict)}
    sl = prev.get("set_level") or {}
    # the set key counts only when the last call succeeded (else its set-level answers were never given on this set)
    return cache, {"judged": sl or None, "set_key": None if prev.get("error") else prev.get("set_key")}


def run_judge(run_path: Path, test_data_path: Optional[Path] = None, judge_provider: Optional[str] = None,
              judge_model: Optional[str] = None, use_judge: bool = True, repo_dir: Optional[Path] = None,
              fresh: bool = False) -> Dict[str, Any]:
    """Stage 4 again on an existing `cases.json` (after a person edited it, or with another judge model). The run ledger
    holds only the stage 1-2 citations and the cases' own, re-checked against the KB commit (no designer reads). The
    judge reads only the cases whose content changed since its last judgement in `cases.json['judge']` (the same judge
    model; `fresh` judges all again); the others keep their verdict."""
    import asyncio

    from src.providers.model_fallback import stage_model, stage_provider
    from src.qa_gen.agentic.judge import judge_model_choice
    from src.retrieval.evidence import clear_ledger, start_ledger

    judge_provider, judge_model = stage_provider("judge", judge_provider), stage_model("judge", judge_model)
    run_dir, brief, m, repo, themes = _setup(run_path, repo_dir)
    old = load_cases(run_dir)
    now_map = map_state(run_dir, m)
    was = (old.stage or {}).get("ui_map") or {}
    map_changed = bool(was.get("sha") and now_map["sha"] and was["sha"] != now_map["sha"])
    # a case designed against an older map names targets by id; explore renumbers them, so an id may now be another element
    retargeted = sorted({c.id for c in old.cases for x in [*c.steps, *c.assertions]
                         if map_changed and x.target and x.locator and (t := next((t for t in m.targets if t.id == x.target), None))
                         and t.locator and x.locator not in (t.locator, *t.alternatives)})
    test_data = load_test_data(test_data_path) if test_data_path else old.test_data
    jp, jm = judge_model_choice(judge_provider, judge_model)
    ledger = start_ledger()
    seed_ledger(ledger, brief, m)
    try:
        from src.qa_gen.agentic.expected_facts import seed_facts

        seed_facts(ledger, old.facts or [])
        out = output_from_set(old)
        for c in out.cases:  # a re-judge has no designer reads: the cases' own citations count as read if they are real
            for cite in [*c.trace.kb_citations, *(a.ref for a in c.assertions if a.source == "kb")]:
                ledger.add_citation_string(cite, origin="cases.json")
        from src.providers.registry import get_provider_registry
        from src.qa_gen.agentic.judge import resolve_judge_model

        keep = {k: v for k, v in old.stage.items() if k not in {"done_by", "rounds", "stopped_early", "failed", "kept_round",
                                                                 "judge_same_model_as_designer", "judge_model", "partial",
                                                                 "rounds_evaluated"}}
        # the "different from the designer" rule compares with the model that DESIGNED the cases, when cases.json says it
        dm = old.stage.get("designer_model")
        designer = (tuple(dm) if isinstance(dm, (list, tuple)) and len(dm) == 2
                    else get_provider_registry().resolve_llm_model(fast=False))
        jprov, jmodel = resolve_judge_model(jp, jm, designer)
        stage = {**keep, "rejudged": True, "previous": {k: old.stage.get(k) for k in ("done_by", "rounds", "stopped_early")
                                                        if k in old.stage},
                 "done_by": f"re-judge of cases.json: code gates; " + (f"AI judge `testgen_judge` ({jprov}: {jmodel})"
                                                                         if use_judge else "no AI judge"),
                 "judge_model": f"{jprov}: {jmodel}" if use_judge else None,
                 "judge_same_model_as_designer": bool(use_judge) and (jprov, jmodel) == tuple(designer),
                 "ui_map": now_map}
        if map_changed:
            stage["ui_map_changed_since_design"] = {"designed_from": was.get("sha"), "now": now_map["sha"],
                                                    "cases_retargeted": retargeted}
        cs = set_from_output(out, brief, m, stage, test_data)
        cs.facts, cs.obligations = list(old.facts or []), list(old.obligations or [])
        cs.obligations_dropped = list(old.obligations_dropped or [])
        if map_changed:  # what the code and the live page say may differ now (live rules, new message targets): harvest again
            ev = prepare_evidence(brief, m, repo, ledger, themes, test_data)
            if ev["facts"]:
                cs.facts = [f.model_dump(mode="json") for f in ev["facts"]]
        cache, last = ({}, {"judged": None, "set_key": None}) if fresh or not use_judge else previous_judgement(old, stage["judge_model"])
        validate_cases(cs, brief, m, repo, ledger, test_data, facts=cs.facts, obligations=cs.obligations, autofix=True,
                       judge=carried_set_answers(cs, last["judged"]))
        judged = asyncio.run(judge_cached(cs, brief, m, repo, jprov, jmodel, cache, last)) if use_judge else None
    finally:
        clear_ledger()
    cs.kb_calls = old.kb_calls
    _finish(cs, judged, stage)
    paths = write_outputs(cs, [{"round": "rejudge", "gate_problems": len(cs.validation["problems"]), "judge": judged}], run_dir)
    return {"cases": cs, "paths": paths, "run_dir": str(run_dir)}
