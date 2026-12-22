from __future__ import annotations

"""Stage 2 (Explorer): an ADK agent with the read-only KB tools and `ui_scan` maps each stage 1 requirement to the page,
the elements and the locators a test uses. No browser.

The stage runner (`explore_stage.run_explore`) builds an evidence pack by code first (`explore_pack.build_pack`: elements
with stable ids, form actions and their default branch, the pages' templates, JS widgets, toggles) and puts it in the
prompt, so the model mostly chooses elements by `eid` instead of rediscovering them with rate-limited tool calls.

Flow: explore -> parse JSON (one repair turn, tools removed) -> code checks (the runner's `validate`: auto-fixes from the
pack, then `explore_checks.validate_ui_map`) -> while blocking problems remain and rounds are left (QA_EXPLORER_ROUNDS,
default 2), a revision turn in the same session with only the problems code could not fix -> checks again. The BEST round
is kept (fewest blocking problems, then most requirements covered), not the last one: a revision can make a map worse.
After every evaluated round `on_round` lets the runner write the best map so far, so a timeout or a crash keeps the work.
Time is active time (rate-limit waits excluded, `researcher.Deadline`); at the soft limit the final JSON is forced.
"""

import asyncio
import contextvars
import json
import time
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from pydantic import ValidationError

from src.qa_gen.agentic.models import ContextBrief, ExplorerOutput
from src.qa_gen.agentic.researcher import (CallLog, Deadline, _env_float, _env_int, _run, bound_model, extract_json,
                                           json_repair_prompt,
                                           force_final, grant_calls, guarded_callbacks, run_budget, timeout_limit, wait_bounded)

AGENT_NAME = "testgen_explorer"
MAX_SCAN_ELEMENTS = 90
PACK_HEADING = ("CODE ALREADY READ FOR YOU: elements with eid, form actions with their setting branches and default page, "
                "the pages' templates, JS widgets bound to fields, toggles that reveal hidden elements")

# repo + live themes of the current run, set by the stage runner (falls back to the project's KB state)
_SCAN_CTX: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar("testgen_scan_ctx", default=None)


def explorer_budget() -> int:
    """Tool calls for the first round. Lower than before the pack (was 60): the pack answers what most calls looked for."""
    return _env_int("QA_EXPLORER_TOOL_BUDGET", 40, 5)


def revision_allowance() -> int:
    return _env_int("QA_EXPLORER_REVISION_CALLS", 12, 0)


def revision_rounds() -> int:
    """Revision turns after the first answer while blocking problems remain (QA_EXPLORER_ROUNDS, default 2)."""
    return _env_int("QA_EXPLORER_ROUNDS", 2, 0)


def run_seconds() -> int:
    """Active-time limit of the stage (rate-limit waits do not count); the final JSON is forced when it is reached."""
    return _env_int("QA_EXPLORER_SECONDS", 900, 60)


def hard_factor() -> float:
    """Wall-time cap = hard_factor x run_seconds(); the run is cancelled there and the best round so far is kept."""
    return _env_float("QA_EXPLORER_HARD_FACTOR", 2.5, 1.0)


def pack_chars() -> int:
    """Size limit of the evidence pack in the prompt (characters of JSON)."""
    return _env_int("QA_EXPLORER_PACK_CHARS", 24000, 2000)


def set_scan_context(repo: Any, themes: List[str], configured: Optional[str]) -> contextvars.Token:
    return _SCAN_CTX.set({"repo": repo, "themes": themes, "configured": configured})


def _scan_ctx(project_id: str) -> Dict[str, Any]:
    ctx = _SCAN_CTX.get()
    if ctx is not None:
        return ctx
    from src.qa_gen.agentic.context_checks import RepoAtCommit
    from src.qa_gen.agentic.context_stage import kb_state
    from src.qa_gen.agentic.themes import candidate_themes

    kb = kb_state(project_id)
    repo = RepoAtCommit(kb["repo_dir"], kb["commit"])
    return {"repo": repo, "themes": candidate_themes(repo, kb.get("theme")) if repo.head_matches else [],
            "configured": kb.get("theme")}


_SCAN_KEEP = ("line", "tag", "id", "name", "type", "classes", "text", "text_computed", "title", "placeholder", "aria_label",
              "label", "role", "testid", "href", "method", "action", "onclick", "mage_init", "form", "constraints", "aria",
              "disabled", "ancestors", "shown_when", "hidden_initially", "inside_hidden", "data_bind")


def scan_for_agent(repo: Any, path: str, themes: List[str], configured: Optional[str], around_line: int = 0) -> Dict[str, Any]:
    """The `ui_scan` result, without the database (tests call this). Each element carries the evidence pack's `eid`
    (computed over ALL elements of the file before the list is cut, so it is the same id the pack uses)."""
    from src.qa_gen.agentic.explore_checks import _live_copy
    from src.qa_gen.agentic.explore_pack import element_ids
    from src.qa_gen.agentic.ui_scan import scan_file
    from src.retrieval.evidence import code_citation, get_ledger

    rel = (path or "").strip().strip("`").split("@")[0]
    if ":" in rel and rel.rsplit(":", 1)[1].replace("-", "").isdigit():  # a citation was passed: keep the file part
        rel = rel.rsplit(":", 1)[0]
    rel = rel.lstrip("/")
    out: Dict[str, Any] = {}
    live = _live_copy(rel, repo, themes) if configured else None
    if live:
        out["note"] = (f"The live theme {configured} renders its own copy of this template: {live}. "
                       "These are its elements; cite this file.")
        out["requested"] = rel
        rel = live
    lines = repo.lines(rel)
    if lines is None:
        return {"error": f"file not found at the KB commit: {rel}"}
    all_els = scan_file(repo, rel) or []
    eids = dict(zip((id(e) for e in all_els), element_ids(rel, all_els)))
    commit = (repo.commit or "")[:10]
    els = list(all_els)
    try:
        near = int(around_line or 0)
    except (TypeError, ValueError):
        near = 0
    if near:
        els = sorted(els, key=lambda e: abs(e["line"] - near))
    els = els[:MAX_SCAN_ELEMENTS]
    els.sort(key=lambda e: e["line"])
    ledger = get_ledger()
    if ledger is not None:  # the whole file was read: any range of it may be cited
        ledger.add_citation_string(code_citation(rel, 1, len(lines), commit), origin="read_source")
    rows = []
    for e in els:
        row: Dict[str, Any] = {"eid": eids.get(id(e), f"{rel}:{e['line']}")}
        row.update({k: e[k] for k in _SCAN_KEEP if e.get(k) not in (None, [], {}, "", False)})
        row["locators"] = [o["playwright"] for o in e.get("locators", [])][:4]
        row["citation"] = code_citation(rel, e["line"], e["line"], commit)
        rows.append(row)
    out.update(file=rel, lines=len(lines), elements=rows,
               note_locators="locators: best first (test id, id, name, aria-label, role+name, placeholder, label, text, "
                             "class). Scope a button or field to its `form` when the page may have another one with the "
                             "same name. Put the element's `eid` in the target: code fills locator, citation and constraints.")
    if len(all_els) > len(els):
        out["elements_omitted"] = len(all_els) - len(els)
    return out


def ui_scan(project_id: str, path: str, around_line: int = 0) -> Dict[str, Any]:
    """Elements of a storefront template a test can target, with an `eid`, ranked Playwright locators and a citation each.

    Pass a template path (`app/design/frontend/<Vendor>/<theme>/<Module>/templates/<name>.phtml`,
    `app/code/<Vendor>/<Module>/view/frontend/templates/<name>.phtml`, a Knockout `view/frontend/web/template/<name>.html`)
    or a citation. If the live theme renders its own copy, that copy is scanned and the result says so. Each element
    lists: eid, line, tag, id, name, classes, visible text / title / placeholder / label, the form it is in, constraints
    (required, maxlength, validators ...), ancestors, `shown_when` (template conditions) and `locators` (best first).
    Copy `eid` into the target and `citation` into `code`. Do not call it for a file the evidence pack already lists.

    Args:
        project_id: Project slug.
        path: Template path (or a citation `path:a-b@commit`).
        around_line: Optional line number: list the elements nearest to it first (large templates).
    """
    ctx = _scan_ctx(project_id)
    return scan_for_agent(ctx["repo"], path, ctx["themes"], ctx["configured"], around_line)


# A model sometimes writes a word for `kind` / `locator_basis` that is not in the schema's enum but clearly means one
# of its values (HTML/DOM vocabulary a model reaches for naturally: "fieldset", "dropdown", "textarea", ...). Fixing
# this ourselves is more reliable than a repair turn: a small/fast model asked to retry often repeats the exact same
# word verbatim (it is not "wrong JSON" to it), which is what actually happened live - the explorer failed twice in a
# row on `kind: "fieldset"`. This coercion works for any site or task; a word not listed here still goes through
# ExplorerOutput's own validation (and the repair turn), nothing is silently invented.
_KIND_SYNONYMS = {
    "fieldset": "form", "input": "field", "textarea": "field", "select": "field", "checkbox": "field",
    "radio": "field", "radiobutton": "field", "dropdown": "field", "textbox": "field", "text_input": "field",
    "image": "element", "icon": "element", "text": "element", "span": "element", "div": "element", "label": "element",
    "table": "list", "ul": "list", "ol": "list", "grid": "list", "anchor": "link", "hyperlink": "link",
    "section": "element", "container": "element", "modal": "element", "dialog": "element", "popup": "element",
}
_KINDS = {"page", "form", "field", "button", "link", "element", "message", "list", "widget"}
_KIND_PREFIXES = (("btn", "button"), ("button", "button"), ("link", "link"), ("input", "field"), ("field", "field"),
                  ("form", "form"), ("list", "list"), ("menu", "list"), ("nav", "list"), ("msg", "message"), ("message", "message"),
                  ("alert", "message"), ("widget", "widget"))
_LOCATOR_BASIS_SYNONYMS = {"id": "css", "selector": "css", "xpath": "css", "text": "semantic", "role": "semantic"}


def _normalize_target_enums(data: Dict[str, Any]) -> Dict[str, Any]:
    for t in data.get("targets") or []:
        if not isinstance(t, dict):
            continue
        k = str(t.get("kind") or "").strip().lower()
        if k in _KIND_SYNONYMS:
            t["kind"] = _KIND_SYNONYMS[k]
        elif k and k not in _KINDS:
            # any other word (an HTML tag such as h1, a role, a made-up kind) is the generic "element" unless it names a
            # control: one odd word must not fail the whole map (seen live: kind "h1" stopped a run after 48 s)
            t["kind"] = next((v for pre, v in _KIND_PREFIXES if k.startswith(pre)), "element")
        b = str(t.get("locator_basis") or "").strip().lower()
        if b in _LOCATOR_BASIS_SYNONYMS:
            t["locator_basis"] = _LOCATOR_BASIS_SYNONYMS[b]
        elif b and b not in ("kb_selector", "semantic", "css", "unknown"):
            t["locator_basis"] = "unknown"  # the checks set it from the locator anyway
    return data


def parse_output(text: str) -> ExplorerOutput:
    data = extract_json(text)
    # A model sometimes appends page objects to targets. Move only unambiguous
    # page rows, leaving malformed controls for normal validation and repair.
    from .models import UiPage

    if isinstance(data.get("targets"), list) and isinstance(data.get("pages", []), list):
        targets = []
        for row in data["targets"]:
            if (isinstance(row, dict) and isinstance(row.get("path"), str)
                    and row["path"].startswith("/") and set(row) <= set(UiPage.model_fields)):
                pages = data.setdefault("pages", [])
                if row not in pages:
                    pages.append(row)
            else:
                targets.append(row)
        data["targets"] = targets
    return ExplorerOutput.model_validate(_normalize_target_enums(data))


def build_explorer(project_id: str, log: CallLog, provider_name: Optional[str] = None, model_name: Optional[str] = None) -> Any:
    from google.adk.agents import LlmAgent

    from src.mcp_config import with_mcp
    from src.providers.registry import get_provider_registry
    from src.providers.temperature import factual_generate_config
    from src.retrieval.sandbox import SOURCE_DATA_RULE
    from src.retrieval.tools import graph, query_facts, read_source, search
    from src.skill_loader import load_skill

    model = bound_model(get_provider_registry().get_adk_model(provider_name=provider_name, model_name=model_name), stage="explorer")
    instruction = load_skill("testgen-explorer", fallback="Map each requirement to pages, elements and locators; reply with JSON only.")
    instruction += f"\n\nActive project_id: `{project_id}`. Pass it to every tool.\n\n{SOURCE_DATA_RULE}"
    tools, instruction = with_mcp(AGENT_NAME, [ui_scan, search, read_source, graph, query_facts], instruction)
    return LlmAgent(
        name=AGENT_NAME,
        model=model,
        description="Stage 2 of test generation: where and how to exercise each requirement, from the KB only.",
        instruction=lambda _ctx, _text=instruction: _text,
        tools=tools,
        generate_content_config=factual_generate_config(),
        # argument normalisation, loop guard, repeat reads (ui_scan included), budget, deadline, tool errors
        **guarded_callbacks(log, run_budget(explorer_budget())),
    )


def brief_for_prompt(brief: ContextBrief) -> Dict[str, Any]:
    return {
        "task": brief.task,
        "start_url": brief.url,
        "live_theme": (brief.kb or {}).get("theme"),
        "requirements": [
            {"id": r.id, "text": r.text, "status": r.status, "code": r.code, "pages": r.pages,
             "page_should": r.page_should.model_dump(), "unclear_reason": r.unclear_reason,
             **({"seen_on_live_page": r.live} if r.live else {})}
            for r in brief.requirements
        ],
        "candidate_urls": brief.candidate_urls,
    }


def pack_instructions() -> str:
    """How the model uses the pack (kept next to the prompt so tests and the skill say the same)."""
    return (
        "How to use it:\n"
        "- `requirements[].elements` lists, best first, the element ids (`eid` = `<file>:<line>`) that may serve each "
        "requirement; `elements` describes each one (tag, id, name, text, form, constraints, shown_when, best locator). "
        "Choose elements BY EID and copy the eid into the target's `eid`: code fills the locator, citation and constraints.\n"
        "- `forms` gives every branch of a form's action: the page it submits to, the admin setting that selects it and "
        "whether the default configuration takes it (`default_taken`). Map results on the default branch's page; name "
        "the other page in that page's `how_to_reach` with its setting.\n"
        "- `widgets`: JavaScript components bound to a field. When one `unbinds_core`, its Knockout template's root "
        "elements are what the user sees, not the core container it replaces.\n"
        "- `toggles`: a hidden element becomes visible only after its trigger is clicked: add the trigger as a target "
        "and put the click in `navigation` of the targets behind it.\n"
        "- `notes` warn about cited templates that are not live or not on the default page.\n"
        "- Every file of the pack may be cited at any line without reading it. Call tools ONLY for what the pack does "
        "not cover (`dropped` > 0 and you need an element that is not listed, a page or template the pack does not "
        "name, a condition you must read). Ask for several independent reads in ONE reply."
    )


def explore_prompt(brief: ContextBrief, pack_view: Optional[Dict[str, Any]] = None) -> str:
    kb = brief.kb or {}
    pack_part = ""
    if pack_view:
        pack_part = (f"\n\n{PACK_HEADING}:\n" + json.dumps(pack_view, ensure_ascii=False, separators=(",", ":"))
                     + "\n\n" + pack_instructions())
    return (
        "STAGE 1 OUTPUT (requirements with their code and pages):\n"
        + json.dumps(brief_for_prompt(brief), indent=1, ensure_ascii=False)
        + pack_part
        + f"\n\nKB snapshot {kb.get('snapshot')} at commit {str(kb.get('commit') or '')[:10]}: copy citations from tool "
          "results or the pack only.\n\n"
        "Map every requirement to its page and to every element a test touches or reads (trigger, input, action, "
        "result, message, list items), then reply with the JSON object only."
    )


def revision_prompt(issues: List[str], fixed: Optional[List[str]] = None) -> str:
    done = ""
    if fixed:
        done = ("\n\nCode already repaired these (it re-applies them to your next answer; do not undo them):\n- "
                + "\n- ".join(fixed[:20]))
    return (
        "The code checker found these problems in your UI map, after its own repairs:\n- " + "\n- ".join(issues) + done +
        "\n\nFix only these problems: use the evidence pack first, read only the code it does not cover (several reads "
        "in one reply), then reply with the COMPLETE corrected JSON object only (all targets, not just the changed ones; "
        "keep every target these problems do not name exactly as it was, with its eid). If an element cannot be found "
        "in the code, drop the target and say why in `unmapped` for its requirement."
    )


# ----------------------------------------------------------------------------------------------------------------------
# rounds: what the code check of one answer found, and which answer is best
# ----------------------------------------------------------------------------------------------------------------------
class RoundCheck(list):
    """The code check of one answer: a list of the issues that go back to the model (so older callers that expect
    `validate(output) -> list of issues` keep working), plus `blocking` (problems that make the map fail, the stage's
    blocking validation keys), `covered` (requirements with at least one target), `fixed` (lines describing the
    deterministic repairs code applied) and `result` (whatever the checker built: the checked UiMap)."""

    def __init__(self, issues: Optional[List[str]] = None, blocking: Optional[int] = None, covered: int = 0,
                 fixed: Optional[List[str]] = None, result: Any = None, covered_clean: Optional[int] = None) -> None:
        super().__init__(issues or [])
        self.blocking = len(self) if blocking is None else int(blocking)
        self.covered = int(covered)
        # requirements with a target that has no blocking problem; unknown -> at most one requirement per blocking problem
        self.covered_clean = (max(0, self.covered - self.blocking) if covered_clean is None
                              else min(int(covered_clean), self.covered))
        self.fixed: List[str] = list(fixed or [])
        self.result = result

    @property
    def issues(self) -> List[str]:
        return list(self)


def covered_requirements(out: ExplorerOutput, brief: ContextBrief) -> int:
    """Requirements of the brief that at least one target names."""
    ids = {r.id for r in brief.requirements}
    return len({rid for t in out.targets for rid in t.requirement_ids if rid in ids})


def as_check(value: Union[RoundCheck, List[str], None], out: ExplorerOutput, brief: ContextBrief) -> RoundCheck:
    """A validate() result as a RoundCheck (a plain list of issues counts every issue as blocking)."""
    if isinstance(value, RoundCheck):
        return value
    issues = list(value or [])
    return RoundCheck(issues=issues, blocking=len(issues), covered=covered_requirements(out, brief))


def round_score(check: RoundCheck, round_no: int) -> Tuple[int, int, int, int, int]:
    """Higher is better: more requirements covered by a target without a blocking problem (a round that gives up on
    requirements by listing them in `unmapped` does not beat one that maps them), then fewer blocking problems, then
    more requirements covered, then fewer issues, then the later round (on a full tie the model's latest answer, which
    saw the most feedback)."""
    return (check.covered_clean, -check.blocking, check.covered, -len(check.issues), round_no)


async def _bounded(agent: Any, flow: Any, deadline: Deadline, log: Optional[CallLog]) -> Any:
    """researcher.run_bounded with THIS module's `_run` (tests replace explorer._run with a scripted model): the cap is of
    ACTIVE time (rate-limit waits do not use it up), plus the wall-clock ceiling."""
    from src.providers.model_fallback import release_wait_meter, use_wait_meter

    if log is not None:
        log.deadline = deadline
    token = use_wait_meter(deadline)
    try:
        return await wait_bounded(_run(agent, flow), deadline)
    finally:
        release_wait_meter(token)


Validate = Callable[[ExplorerOutput], Union[RoundCheck, List[str]]]
OnRound = Callable[[ExplorerOutput, RoundCheck, Dict[str, Any]], None]


def explore(project_id: str, brief: ContextBrief, validate: Validate, provider_name: Optional[str] = None,
            model_name: Optional[str] = None, pack_view: Optional[Dict[str, Any]] = None,
            on_round: Optional[OnRound] = None) -> Tuple[Optional[ExplorerOutput], Dict[str, Any]]:
    """Run the explorer and return (best answer or None, run info).

    `validate(output)` is the code check: a RoundCheck, or (older callers) a list of issues. While it finds issues and
    revision rounds are left, the model revises. `on_round(best_output, best_check, info)` runs after every evaluated
    round (the runner writes a partial ui_map.json). `pack_view` is the evidence pack for the prompt."""
    log = CallLog(label="explorer")
    agent = build_explorer(project_id, log, provider_name, model_name)
    info: Dict[str, Any] = {"rounds": [], "errors": []}
    t0 = time.perf_counter()
    best: Dict[str, Any] = {"out": None, "check": None, "round": 0, "score": None}
    deadline = Deadline(run_seconds(), hard_factor=hard_factor())

    def evaluate(out: ExplorerOutput, n: int) -> RoundCheck:
        check = as_check(validate(out), out, brief)
        info["rounds"].append({"round": n, "targets": len(out.targets), "issues": check.issues,
                               "blocking": check.blocking, "covered": check.covered, "covered_clean": check.covered_clean,
                               "autofixed": len(check.fixed)})
        score = round_score(check, n)
        if best["score"] is None or score > best["score"]:
            best.update(out=out, check=check, round=n, score=score)
        info["best_round"] = best["round"]
        if on_round is not None:
            try:
                on_round(best["out"], best["check"], info)
            except Exception as exc:  # noqa: BLE001 - a failed partial write must not end the run
                info["errors"].append({"error": f"partial write failed: {type(exc).__name__}: {str(exc)[:200]}"})
        return check

    async def answer(turn: Any, prompt: str) -> Optional[ExplorerOutput]:
        out = _parse_or_none(await turn(prompt), info)
        if out is None:  # one repair turn for unparseable output, with the tools really removed (not only asked)
            force_final(log, "the reply must be the JSON object")
            out = _parse_or_none(await turn(_repair_prompt(info["errors"][-1]["error"])), info)
        return out

    async def flow(turn: Any) -> Optional[ExplorerOutput]:
        out = await answer(turn, explore_prompt(brief, pack_view))
        if out is None:
            return None
        n = 1
        check = evaluate(out, n)
        while check.issues and n <= revision_rounds():
            if deadline.soft_reached():
                info["errors"].append({"error": f"explorer reached the {run_seconds()} s time limit (QA_EXPLORER_SECONDS) "
                                                f"after round {n}; no further revision"})
                break
            grant_calls(log, revision_allowance())  # also lifts a final answer forced in the previous round
            if log.loop_guard is not None:  # a revision may need a range again; a repeat inside it is still caught
                log.loop_guard.new_round()
            revised = await answer(turn, revision_prompt(check.issues, check.fixed))
            if revised is None:
                break
            n += 1
            before = sorted(check.issues)
            check = evaluate(revised, n)
            if sorted(check.issues) == before:
                # the same problems after a revision: more rounds repeat them (seen live: one unfixable warning sent
                # back three times), so stop and keep the best answer
                info["stopped_unchanged"] = n
                break
        return best["out"]

    try:
        out = asyncio.run(_bounded(agent, flow, deadline, log))
    except asyncio.TimeoutError:
        out = best["out"]
        info["errors"].append({"error": f"explorer stopped at the {timeout_limit(deadline)} "
                                        f"({deadline.hard_factor:g} x QA_EXPLORER_SECONDS {run_seconds()} s); "
                                        f"kept {'the best answer (round ' + str(best['round']) + ')' if out else 'no answer'}"})
    except Exception as exc:  # noqa: BLE001 - a model/API failure ends the run but keeps what was found
        out = best["out"]
        info["errors"].append({"error": f"explorer failed: {type(exc).__name__}: {str(exc)[:300]}"})
    info["kb_calls"] = log.calls
    info["repeat_reads_skipped"] = log.read_once.repeats if log.read_once else 0
    info["stats"] = log.stats()
    if log.final_forced:
        info["final_forced"] = log.final_forced
    info["time"] = deadline.summary()
    info["seconds"] = round(time.perf_counter() - t0, 1)
    return out, info


def _repair_prompt(error: str) -> str:
    """Tell the model exactly what was wrong (the field, the bad value, what is allowed), not just "retry" - a generic
    retry prompt often gets the identical bad reply back (seen live: `kind: "fieldset"` twice in a row), because the
    model does not know what to change. Mirrors designer.py's `repair_prompt`."""
    return json_repair_prompt(error).replace("corrected JSON object now", "corrected JSON object now (fix what is "
                                             "named above; keep everything else the same)")


def _parse_or_none(reply: str, info: Dict[str, Any]) -> Optional[ExplorerOutput]:
    try:
        return parse_output(reply)
    except (ValueError, ValidationError, json.JSONDecodeError) as exc:
        info["errors"].append({"error": f"{type(exc).__name__}: {str(exc)[:300]}", "reply_head": (reply or "")[:400]})
        return None
