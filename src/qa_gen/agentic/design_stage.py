from __future__ import annotations

"""Stage 3 runner (Designer): reads `requirements.json` and `ui_map.json` of a run, runs the designer with the code-gate
evaluation loop, and writes exactly two files next to them: `cases.json` (for the next agent: the cases, facts and
obligations) and `cases.md` (for people: summary, coverage, obligations, every case). A CSV is not written; `render_csv` /
`export_cases` / `qa_kb.py testgen-export` make one on request.

There is no AI judge here (removed: in live runs it was wrong more often than right -- see git history). A case leaving
design is never `approved`: it is `rejected_by_checks` (a gate problem), `needs_clarification` (an open question), or
`pending_review`. Only the user decides from there (`user_review.apply_decisions` / `qa_kb.py testgen-review`); only an
approved case is ever executed (`execute_stage.decide_cases`).

The run ledger starts with the citations stages 1 and 2 already verified (the brief's requirements, the map's targets
and pages), so the designer may cite them without reading them again; anything else it cites must be read in this run.

Before the designer runs, code prepares the evidence (`prepare_evidence`): the expected-result facts harvested from the
code (expected_facts.harvest), the test obligations of every requirement (obligations.plan) and numbered excerpts of every
range the brief and the map cite (`evidence_excerpts`). All their citations go into the ledger, they go into the prompt,
and facts and obligations are stored in `cases.json`; the obligations the planner dropped (past its caps) are logged in the
stage info and listed in `cases.md`, never silent. Each round: auto-fix + code gates on every case, and a partial
`cases.json` / `cases.md` (`stage.partial: true`) so a run cut off by its time limit still leaves its last evaluated set
on disk.
"""

import csv
import hashlib
import io
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.qa_gen.agentic.context_checks import _CITE_PARTS, RepoAtCommit, _cite
from src.qa_gen.agentic.design_checks import (_say, case_issues, issues_for_revision, load_test_data, recheck_obligations,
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
    """One planner-dropped obligation (a model or a dict) as a plain row for cases.json and cases.md."""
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


def _summary_md(cs: CaseSet) -> List[str]:
    """The run at a glance for a person: counts, requirement handling, obligations, done-when, how it ended."""
    status: Dict[str, int] = {}
    for c in cs.cases:
        status[c.review.get("status", "?")] = status.get(c.review.get("status", "?"), 0) + 1
    s = (cs.validation or {}).get("summary") or {}
    rep = (cs.validation or {}).get("obligations") or {}
    out = ["## Summary", "", f"- Cases: {len(cs.cases)} (" + (", ".join(f"{k}: {v}" for k, v in sorted(status.items())) or "none") + ")",
           f"- Requirements: {len(cs.requirements)}; without a case, a question or an accepted reason: "
           f"{', '.join(s.get('requirements_without_a_case') or []) or 'none'}"]
    for observation in cs.stage.get("observations", []):
        out.append(f"- Live observation: {observation}")
    if cs.validation.get("area_coverage"):
        out += ["", "These are design counts. Browser results are tracked separately.", "",
                "| Area | Browser candidates | Manual | Gaps |", "|---|---:|---:|---:|"]
        for row in cs.validation["area_coverage"]:
            out.append(f"| {_cell(row['Area'])} | {row['Browser candidates']} | {row['Manual']} | {row['Gaps']} |")
        out.append("")
    for gap in cs.validation.get("expectation_gaps", []):
        out.append(f"- Missing expected behaviour: {gap}")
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
    if cs.done_when:
        out.append("- Done when: " + "; ".join(f"{k.replace('_', ' ')}: {_yes(v)}" for k, v in cs.done_when.items()))
    st = cs.stage or {}
    for key, label in (("failed", "FAILED"), ("stopped_early", "Stopped early"), ("partial", "PARTIAL (the run did not finish)")):
        if st.get(key):
            out.append(f"- {label}" + ("" if st[key] is True else f": {st[key]}"))
    return out


def _verdicts_md(cs: CaseSet) -> List[str]:
    out = ["## Cases", "", "| Case | Status | Code checks | Title |", "|---|---|---|---|"]
    for c in cs.cases:
        out.append(f"| {c.id} | {c.review.get('status')} | {len(c.review.get('gate_problems') or [])} problem(s) | "
                   f"{_cell(c.title)} |")
    return out


def render_md(cs: CaseSet) -> str:
    """cases.md, for people: summary, coverage, obligations (also the dropped ones), every case."""
    counts: Dict[str, int] = {}
    for c in cs.cases:
        counts[c.review.get("status", "?")] = counts.get(c.review.get("status", "?"), 0) + 1
    out = [f"# Test cases: {cs.project} ({cs.run_id})", "", f"Task: {cs.task or '-'}", "",
           f"Site: {cs.base_url or '-'} | KB commit {str((cs.kb or {}).get('commit') or '')[:10]} | "
           + ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())), ""]
    out += _summary_md(cs)
    out += ["", "## Coverage", "", "| Requirement | Candidate cases |", "|---|---|"]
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
                out.append(f"- {a.id}: {a.says or _say(a)}{when} [{a.source}: {a.ref}]")
        if c.data_generated:
            out.append(f"\nGenerated data (not from the user's test data): {', '.join(c.data_generated)}")
        probs = c.review.get("gate_problems") or []
        if probs:
            out += ["", "Code checks:"] + [f"- {p['item']}: {p['detail']}" for p in probs]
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
    """The run's two files: `cases.json` (for the next agent: the cases and everything around them, with each round's
    gate-problem history under the key `judge`, kept from before the AI judge was removed) and `cases.md` (for people).
    A CSV is not written: `render_csv` / `testgen-export` make one on request."""
    d = Path(run_dir)
    paths = {"cases_json": d / "cases.json", "cases_md": d / "cases.md"}
    cs.judge = {**(cs.judge or {}), "run_id": cs.run_id, "rounds": judged_rounds}
    paths["cases_json"].write_text(json.dumps(cs.model_dump(mode="json"), indent=1, ensure_ascii=False), encoding="utf-8")
    paths["cases_md"].write_text(render_md(cs), encoding="utf-8")
    return {k: str(v) for k, v in paths.items()}


def load_cases(run_dir: Path) -> CaseSet:
    """`cases.json` of a run folder. The per-round gate-problem history is its key `judge` (named from before the AI
    judge was removed); a run folder from before that change keeps it in `judge.json`, which is used when `cases.json`
    has none."""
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


def summarize(cs: CaseSet) -> Dict[str, Any]:
    """Report unanswered questions separately from usable cases and accepted exclusions."""
    status: Dict[str, int] = {}
    for c in cs.cases:
        status[c.review.get("status", "?")] = status.get(c.review.get("status", "?"), 0) + 1
    reasons = whole_requirement_reasons(cs.not_covered)
    usable = {r for c in cs.cases if not c.needs_clarification and c.assertions
              and c.review.get("status") not in {"rejected_by_checks", "rejected_by_user"} for r in c.requirement_ids}
    questions = {r for c in cs.cases if c.needs_clarification for r in c.requirement_ids} - usable
    return {"cases": len(cs.cases), "status": status,
            "requirements_with_question_only": sorted(questions),
            "requirements_without_a_case": [r for r in cs.coverage if r not in usable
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


def _finish(cs: CaseSet, stage: Dict[str, Any]) -> CaseSet:
    """The review status of each case after design: `rejected_by_checks` when the gates found a problem,
    `needs_clarification` when the case itself asks a question, else `pending_review` -- design never approves a case;
    only the user does (`user_review.apply_decisions` / `qa_kb.py testgen-review`)."""
    from src.qa_gen.agentic.design_checks import recheck_obligations

    for c in cs.cases:
        if c.review.get("gate_problems"):
            status = "rejected_by_checks"
        elif c.needs_clarification:
            status = "needs_clarification"
        else:
            status = "pending_review"
        c.review["status"] = status
    recheck_obligations(cs, None)
    cs.stage = stage
    refresh_summary(cs)
    return cs


def refresh_summary(cs: CaseSet) -> None:
    """Recount usable cases after design or a review decision without changing approvals."""
    s = summarize(cs)
    cs.done_when = {
        "every_requirement_has_a_case_or_a_reason": not (s["requirements_without_a_case"]
                                                        or s["requirements_with_question_only"]),
        "every_case_passes_the_code_gates": not any(c.review.get("gate_problems") for c in cs.cases),
    }
    if (cs.validation or {}).get("obligations") is not None:
        cs.done_when["every_must_obligation_covered_or_explained"] = not cs.validation["obligations"]["not_covered_must"]
    from .task_expectations import expectation_gaps, expected_text

    if expected_text(cs.task):
        cs.validation["expectation_gaps"] = expectation_gaps(cs)
        cs.done_when["no_detected_expectation_gaps"] = (
            cs.done_when["every_requirement_has_a_case_or_a_reason"] and not cs.validation["expectation_gaps"])
    if cs.stage.get("profile") == "guest_homepage":
        from .homepage import area_coverage

        cs.validation["area_coverage"] = rows = area_coverage(cs)
        cs.done_when["all_requested_areas_designed"] = bool(rows) and not any(row["Gaps"] for row in rows)
    cs.validation["summary"] = s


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
    """A case's content, hashed: `review` is never part of it, so a user decision (or any other review-only change)
    never makes an already-run execution look stale (execute_stage, report.stale_cases)."""
    return hashlib.sha1(_content(cs, case_id).encode("utf-8")).hexdigest()[:16]


def _round_score(cs: CaseSet) -> Tuple[int, int, int]:
    """Prefer coverage of requested outcomes before rewarding additional cases."""
    clean = sum(1 for c in cs.cases if not c.review.get("gate_problems") and not c.needs_clarification)
    return -len(cs.validation.get("expectation_gaps") or []), clean, -len(cs.validation.get("problems") or [])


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


def revision_request(cs: CaseSet, repo: RepoAtCommit, ledger: Any = None, max_facts: int = 8) -> Dict[str, Any]:
    """The targeted revision for the designer: every case with a gate problem, each with its problems, the facts that
    matter (named by its assertions, of the obligations it covers, of its targets) and the code around the citations a
    problem names (added to the run ledger, so they may be cited); the set-level problems; and the frozen (clean) case
    ids."""
    from src.qa_gen.agentic.expected_facts import facts_for_prompt

    per_case = case_issues(cs)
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
    return {"failing": failing, "set_problems": set_issues(cs), "frozen": frozen}


def run_design(run_path: Path, test_data_path: Optional[Path] = None, provider_name: Optional[str] = None,
               model_name: Optional[str] = None, repo_dir: Optional[Path] = None) -> Dict[str, Any]:
    from src.providers.registry import get_provider_registry
    from src.qa_gen.agentic.designer import (AGENT_NAME, design, designer_budget, max_rounds, revision_allowance,
                                             run_seconds)
    from src.qa_gen.agentic.explorer import _SCAN_CTX, set_scan_context
    from src.retrieval.evidence import clear_ledger, start_ledger

    from src.providers.model_fallback import stage_model, stage_provider

    # the same per-stage model whether run alone (testgen-design) or from the pipeline: CLI > providers.yaml testgen_stages
    provider_name, model_name = stage_provider("designer", provider_name), stage_model("designer", model_name)
    run_dir, brief, m, repo, themes = _setup(run_path, repo_dir)
    test_data = load_test_data(test_data_path)
    from .homepage_probe import PROFILE

    if brief.stage.get("profile") == PROFILE:
        from .homepage import design_homepage

        return design_homepage(run_dir, brief, m, repo)
    prov, model = get_provider_registry().resolve_llm_model(provider_name=provider_name, model_name=model_name, fast=False)
    stage: Dict[str, Any] = {
        "n": 3, "name": "Designer", "goal": STAGE_GOAL,
        "done_by": f"AI designer `{AGENT_NAME}` ({prov}: {model}), KB tools only; code facts, obligations, auto-fix and "
                   "gates; no AI judge -- the user approves or rejects the cases themselves (qa_kb.py testgen-review)",
        "input": ["requirements.json", "ui_map.json"] + ([str(test_data_path)] if test_data_path else []),
        "tool_budget": designer_budget(), "revision_extra_calls": revision_allowance(), "max_revision_rounds": max_rounds(),
        "time_limit_seconds": run_seconds(), "designer_model": [prov, model],
        "ui_map": map_state(run_dir, m),
    }
    ledger = start_ledger()
    stage["ledger_seeded_citations"] = seed_ledger(ledger, brief, m)
    token = set_scan_context(repo, themes, (brief.kb or {}).get("theme"))
    ev = prepare_evidence(brief, m, repo, ledger, themes, test_data)
    stage["evidence"] = ev["stats"]
    facts, obligations = ev["facts"], ev["obligations"]
    from .category_navigation import navigation_design
    from .explicit_design import explicit_design

    menu = navigation_design(brief, obligations)
    draft = None
    if menu:
        draft, obligations = menu
        stage["evidence"].update(obligations=len(obligations),
                                 obligations_by_type={"functional/positive_flow": len(obligations)})
        stage["done_by"] = "Desktop category menu expansion from the live HTML, checked by the design gates"
    else:
        draft = explicit_design(brief, m, obligations)
        if draft:
            stage["done_by"] = "User-specified results with live targets, checked by the design gates"
    dropped_rows = list(ev.get("obligations_dropped") or [])
    fact_rows = [f.model_dump(mode="json") for f in facts]
    obligation_rows = [o.model_dump(mode="json") for o in obligations]
    judged_rounds: List[Dict[str, Any]] = []
    evaluated: List[Tuple[int, CaseSet]] = []

    def check_round(out: DesignerOutput, rnd: int) -> Tuple[Any, List[str], Dict[str, Any]]:
        cs = set_from_output(out, brief, m, stage, test_data)
        cs.facts, cs.obligations, cs.obligations_dropped = fact_rows, obligation_rows, dropped_rows
        validate_cases(cs, brief, m, repo, ledger, test_data, facts=facts, obligations=obligations, autofix=True)
        if draft is not None and not cs.validation["problems"]:
            # A missing template cannot justify excluding a literal the case now checks.
            checked = {str(a.expected).lower() for c in cs.cases for a in c.assertions
                       if a.expected and a.source == "task" and not a.negate}
            cs.not_ui_testable = [n for n in cs.not_ui_testable if not (
                any(f"'{value}'" in n.get("item", "").lower() or f'"{value}"' in n.get("item", "").lower()
                    for value in checked)
                and any(word in n.get("reason", "").lower() for word in ("template", "locating", "missing code")))]
        evaluated.append((rnd, cs))  # the gated set is kept whatever happens afterward
        by_case: Dict[str, List[str]] = {}
        for p in cs.validation["problems"]:  # what each round's gates found, per case (a count alone hid round 2's)
            by_case.setdefault(p.get("case") or "(set)", []).append(f"{p.get('code')} {p.get('item')}")
        judged_rounds.append({"round": rnd, "gate_problems": len(cs.validation["problems"]),
                              "gate_problems_by_case": by_case, "auto_fixed": cs.validation.get("auto_fixed") or {},
                              "requirements_not_covered": cs.validation["requirements_not_covered"],
                              "obligations_not_covered": (cs.validation.get("obligations") or {}).get("not_covered_must", [])})
        recheck_obligations(cs, None)
        issues = issues_for_revision(cs)
        _write_partial(cs, stage, judged_rounds, run_dir, rnd)
        return cs, issues, revision_request(cs, repo, ledger)

    async def evaluate(out: DesignerOutput, rnd: int):
        return check_round(out, rnd)

    try:
        if draft is not None:
            res, _, _ = check_round(draft, 1)
            info = {"rounds": 1, "kb_calls": []}
        else:
            res, info = design(brief.project, brief, m, test_data, evaluate, provider_name, model_name,
                               facts=facts, obligations=obligations, excerpts=ev["excerpts"])
    finally:
        clear_ledger()
        _SCAN_CTX.reset(token)
    if res is not None and len(evaluated) > 1:  # keep the best round, not merely the last one
        rnd, cs_best = max(evaluated, key=lambda x: (_round_score(x[1]), x[0]))
        if cs_best is not res:
            res = cs_best
            stage["kept_round"] = rnd
    if res is None and evaluated:  # cut off after the gates of a round: keep that gated set
        rnd, cs_last = evaluated[-1]
        res = cs_last
        stage["kept_round"] = rnd
    errors = [e["error"] for e in (info.get("errors") or []) if e.get("error", "").startswith("designer ")]
    # the unreadable replies (error, size, start and end): without them a failed stage said only "never returned valid JSON"
    parse_errors = [e for e in (info.get("errors") or []) if not e.get("error", "").startswith("designer ")]
    if parse_errors:
        stage["parse_errors"] = parse_errors[-4:]
    if res is None:
        cs = CaseSet(run_id=brief.run_id, project=brief.project, kb=brief.kb or {}, stage=stage, cases=[])
        stage["failed"] = errors[-1] if errors else "the designer never returned valid JSON"
        cs.validation = {"problems": [], "warnings": [], "requirements_not_covered": [r.id for r in brief.requirements]}
        cs.coverage = {r.id: [] for r in brief.requirements}
        cs.facts, cs.obligations, cs.obligations_dropped = fact_rows, obligation_rows, dropped_rows
    else:
        cs = res
        if errors:
            stage["stopped_early"] = errors[-1]
    stage.update(rounds=info.get("rounds"), seconds=info.get("seconds"), tool_calls=len(info.get("kb_calls") or []),
                 repeat_reads_skipped=info.get("repeat_reads_skipped", 0), parse_errors=info.get("errors") or [])
    for k in ("time", "tool_stats", "final_forced"):
        if info.get(k):
            stage[k] = info[k]
    stage.pop("partial", None)
    cs.kb_calls = info.get("kb_calls") or []
    _finish(cs, stage)
    if "failed" in stage:
        cs.validation["ok"] = False
    paths = write_outputs(cs, judged_rounds, run_dir)
    return {"cases": cs, "paths": paths, "run_dir": str(run_dir)}


def _write_partial(cs: CaseSet, stage: Dict[str, Any], judged_rounds: List[Dict[str, Any]], run_dir: Path, rnd: int) -> None:
    """cases.json / cases.md of the round just evaluated, marked partial: a run cut off later keeps it on disk."""
    try:
        p = cs.model_copy(deep=True)
        _finish(p, {**stage, "partial": True, "rounds_evaluated": rnd})
        write_outputs(p, judged_rounds, run_dir)
    except Exception:  # noqa: BLE001 - a failed snapshot must not end the run
        pass
