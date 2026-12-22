from __future__ import annotations

"""Stage 2 (Explorer) runner: reads the stage 1 `requirements.json` of a run, builds the evidence pack by code, runs the
explorer agent and the code checks, and writes `ui_map.json` next to it.

Order of work (why: the model is rate-limited and varies between runs; code is exact and repeatable):
1. `explore_pack.build_pack`: elements with eids, form branches, page templates, widgets, toggles; every pack file is
   seeded into the evidence ledger, so the model can cite it without reading it;
2. the explorer answers with the pack in its prompt;
3. each answer: map -> `autofix_map` + `validate_ui_map` (one call, with the pack) -> issues left for a revision; the best
   round is kept and written as a partial ui_map.json (validation.partial = true) after every round;
4. the final map is checked again (the ledger then holds every read of the run), ids are renumbered in a deterministic
   order (`normalize_target_ids`) and ui_map.json is written.
"""

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.qa_gen.agentic.context_checks import RepoAtCommit
from src.qa_gen.agentic.explore_checks import issues_for_revision, normalize_target_ids, validate_ui_map
from src.qa_gen.agentic.models import ContextBrief, ExplorerOutput, UiMap

STAGE_GOAL = "Find, from the KB only, where and how to exercise each requirement: page, path, elements, locators, conditions"
# validation keys that make `validation.ok` false (the same set validate_ui_map uses); they rank the rounds
BLOCKING_KEYS = ("targets_rejected", "not_in_live_theme", "locators_unparsed", "locators_not_in_code", "no_template_cited",
                 "templates_not_on_page", "targets_share_locator", "requirements_not_mapped", "unknown_requirement_ids",
                 "pages_not_in_brief")


def load_brief(path: Path) -> ContextBrief:
    p = Path(path)
    if p.is_dir():
        p = p / "requirements.json"
    return ContextBrief.model_validate(json.loads(p.read_text(encoding="utf-8")))


def map_from_output(out: ExplorerOutput, brief: ContextBrief, stage: Dict[str, Any]) -> UiMap:
    return UiMap(
        run_id=brief.run_id, project=brief.project,
        kb={k: (brief.kb or {}).get(k) for k in ("snapshot", "commit", "theme")}, stage=stage,
        requirements=[{"id": r.id, "status": r.status, "text": r.text} for r in brief.requirements],
        targets=[t.model_copy(deep=True) for t in out.targets],
        pages=[p.model_copy(deep=True) for p in out.pages],
        unmapped=[u.model_copy(deep=True) for u in out.unmapped],
    )


def write_map(m: UiMap, out_dir: Path) -> Path:
    """Write ui_map.json atomically (a temporary file in the same folder, then os.replace): a run killed while writing
    leaves the previous map whole, never a truncated one."""
    path = Path(out_dir) / "ui_map.json"
    data = json.dumps(m.model_dump(mode="json"), indent=1, ensure_ascii=False)
    fd, tmp = tempfile.mkstemp(prefix=".ui_map.", suffix=".json.tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o644)  # mkstemp makes it private; the map is an ordinary output file
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def blocking_count(m: UiMap) -> int:
    """Number of blocking findings in a checked map (0 when it passes)."""
    v = m.validation or {}
    return sum(len(v.get(k) or []) for k in BLOCKING_KEYS)


def covered_count(m: UiMap) -> int:
    """Requirements with at least one target in a checked map."""
    return sum(1 for ids in (m.coverage or {}).values() if ids)


def covered_clean_count(m: UiMap) -> int:
    """Requirements with at least one target that no blocking finding names (the rounds are ranked by this first)."""
    v = m.validation or {}
    bad = {x.get("target") for k in BLOCKING_KEYS for x in (v.get(k) or []) if isinstance(x, dict)}
    return sum(1 for ids in (m.coverage or {}).values() if any(t not in bad for t in ids))


def describe_fix(x: Dict[str, Any]) -> str:
    """One line per auto-fix record, for the revision prompt."""
    s = f"{x.get('target')}: {x.get('fix')}"
    if x.get("from") or x.get("to"):
        s += f" ({x.get('from')} -> {x.get('to')})"
    return s


def check_output(out: ExplorerOutput, brief: ContextBrief, stage: Dict[str, Any], repo: RepoAtCommit, ledger: Any,
                 themes: List[str], pack: Optional[Dict[str, Any]]) -> Tuple[UiMap, List[str], List[str]]:
    """Map, auto-fix (with a pack) and check one answer: (checked map, issues for a revision, auto-fix lines)."""
    m = map_from_output(out, brief, stage)
    validate_ui_map(m, brief, repo, ledger, themes, pack=pack)
    fixed = [describe_fix(x) for x in (m.validation.get("autofixed") or [])]
    return m, issues_for_revision(m), fixed


def build_evidence(brief: ContextBrief, repo: RepoAtCommit, themes: List[str], ledger: Any,
                   stage: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """(pack, prompt view) for the run, or (None, None) when there is no code mirror or building fails (the explorer then
    works from the tools alone, as before the pack). Records what was built in `stage['pack']`."""
    from src.qa_gen.agentic.explore_pack import build_pack, pack_for_prompt, seed_pack
    from src.qa_gen.agentic.explorer import pack_chars

    if repo.repo_dir is None:
        stage["pack"] = {"built": False, "reason": "no code mirror"}
        return None, None
    try:
        pack = build_pack(brief, repo, themes, (brief.kb or {}).get("theme"))
        view = pack_for_prompt(pack, max_chars=pack_chars())
    except Exception as exc:  # noqa: BLE001 - the pack is an aid; the stage still runs without it
        stage["pack"] = {"built": False, "reason": f"{type(exc).__name__}: {str(exc)[:200]}"}
        return None, None
    seeded = seed_pack(ledger, pack)
    stage["pack"] = {"built": True, "elements": len(pack.get("elements") or {}), "files": len(pack.get("files") or {}),
                     "forms": len(pack.get("forms") or {}), "files_seeded": seeded,
                     "elements_in_prompt": len(view.get("elements") or {}), "elements_dropped": view.get("dropped", 0),
                     "prompt_chars": len(json.dumps(view, ensure_ascii=False, separators=(",", ":")))}
    return pack, view


def natural_key(s: str) -> Tuple[Any, ...]:
    """'R10' after 'R9', 'T2' before 'T10'."""
    return tuple((0, int(x), "") if x.isdigit() else (1, 0, x) for x in re.split(r"(\d+)", s or "") if x)


def finalize_map(m: UiMap, partial: bool) -> UiMap:
    """Deterministic order everywhere the model's order leaks in (two runs that choose the same elements give the same
    file): targets sorted and renumbered (`normalize_target_ids`), requirement ids of targets and pages, and coverage
    lists in natural order. Sets the partial flag."""
    normalize_target_ids(m)
    for x in [*m.targets, *m.pages]:
        x.requirement_ids = sorted(dict.fromkeys(x.requirement_ids), key=natural_key)
    m.coverage = {r: sorted(ids, key=natural_key) for r, ids in m.coverage.items()}
    m.validation["partial"] = partial
    return m


def recover_entry_page(brief, m):
    """Use the successfully prescanned task URL as a starting point, never as a verified outcome."""
    from urllib.parse import urlsplit
    from .models import UiPage

    if m.pages or m.targets or m.stage.get("failed") or brief.mode != "task":
        return False
    clues = (brief.kb or {}).get("live_clues") or {}
    url = urlsplit(brief.url or "")
    observed = urlsplit(clues.get("url") or "")
    if not url.hostname or (url.scheme, url.netloc) != (observed.scheme, observed.netloc):
        return False
    # The page the pre-scan really loaded is the entry page. It may differ from the typed URL by a trailing slash, or by a
    # redirect (a login page that adds a /referer/... segment, a store that redirects to its language path): the loaded page is
    # still the user's page, so it is used instead of leaving the map without any page (seen live: "mapped no UI target or page").
    path = observed.path or "/"
    if not path.startswith("/") or path.startswith("//"):
        return False
    m.pages.append(UiPage(path=path, requirement_ids=[r.id for r in brief.requirements],
                          how_to_reach=[f"Open {path}"], note="Entry page confirmed by the live HTML prescan"))
    m.validation["entry_page_from_prescan"] = path
    return True


def run_explore(run_path: Path, provider_name: Optional[str] = None, model_name: Optional[str] = None,
                repo_dir: Optional[Path] = None) -> Dict[str, Any]:
    from src.config import get_settings
    from src.providers.model_fallback import stage_model, stage_provider
    from src.providers.registry import get_provider_registry
    from src.qa_gen.agentic.explorer import (AGENT_NAME, RoundCheck, explore, explorer_budget, hard_factor,
                                             revision_allowance, revision_rounds, run_seconds, set_scan_context)
    from src.qa_gen.agentic.researcher import call_timeout
    from src.qa_gen.agentic.themes import candidate_themes
    from src.retrieval.evidence import clear_ledger, start_ledger

    provider_name, model_name = stage_provider("explorer", provider_name), stage_model("explorer", model_name)

    run_dir = Path(run_path)
    if run_dir.is_file():
        run_dir = run_dir.parent
    brief = load_brief(run_dir)
    kb = brief.kb or {}
    rd = repo_dir or (get_settings().raw_dir / brief.project / "git_mirror")
    repo = RepoAtCommit(rd if rd.exists() else None, kb.get("commit") or "")
    themes = candidate_themes(repo, kb.get("theme")) if repo.head_matches else []
    try:
        prov, model = get_provider_registry().resolve_llm_model(provider_name=provider_name, model_name=model_name, fast=False)
    except Exception:
        prov, model = provider_name or "default", model_name or "default"
    stage: Dict[str, Any] = {"n": 2, "name": "Explorer", "goal": STAGE_GOAL,
                             "done_by": f"AI explorer `{AGENT_NAME}` ({prov}: {model}) on an evidence pack built by code, "
                                        "KB tools + ui_scan only, no browser; then code auto-fixes and checks",
                             "input": "requirements.json", "tool_budget": explorer_budget(),
                             "revision_extra_calls": revision_allowance(), "revision_rounds": revision_rounds(),
                             "time_limit_seconds": run_seconds(), "hard_time_limit_seconds": round(run_seconds() * hard_factor()),
                             "request_timeout_seconds": call_timeout()}
    ledger = start_ledger()
    token = set_scan_context(repo, themes, kb.get("theme"))
    info: Dict[str, Any] = {}

    def validate(out: ExplorerOutput) -> RoundCheck:
        m, issues, fixed = check_output(out, brief, stage, repo, ledger, themes, pack)
        return RoundCheck(issues=issues, blocking=blocking_count(m), covered=covered_count(m), fixed=fixed, result=m,
                          covered_clean=covered_clean_count(m))

    def on_round(_out: ExplorerOutput, check: RoundCheck, run_info: Dict[str, Any]) -> None:
        if isinstance(check.result, UiMap):  # the best map so far, so a timeout or a crash keeps the work
            m = finalize_map(check.result.model_copy(deep=True), partial=True)
            m.stage = {**stage, "rounds": list(run_info.get("rounds") or []), "best_round": run_info.get("best_round")}
            write_map(m, run_dir)

    try:
        pack, view = build_evidence(brief, repo, themes, ledger, stage)
        out, info = explore(brief.project, brief, validate, provider_name, model_name, pack_view=view, on_round=on_round)
        errors = [e["error"] for e in (info.get("errors") or []) if e.get("error", "").startswith("explorer ")]
        if out is None:
            out = ExplorerOutput(targets=[])
            parse_errs = [e["error"] for e in (info.get("errors") or []) if e.get("error") and not e["error"].startswith("explorer ")]
            # Say what actually went wrong (e.g. a bad enum value), not a generic "not valid JSON" - the reply was
            # valid JSON every time this was seen live; it failed the schema, and the real error is more useful here
            # than in parse_errors alone, which this failure message otherwise duplicates without explaining.
            stage["failed"] = errors[-1] if errors else (parse_errs[-1] if parse_errs else "the explorer never returned valid JSON")
        elif errors:
            stage["stopped_early"] = errors[-1]
        m, _issues, _fixed = check_output(out, brief, stage, repo, ledger, themes, pack)
        if "failed" in stage:
            m.done_when["explorer_answered"] = False
            m.validation["ok"] = False
        finalize_map(m, partial=False)
    finally:
        clear_ledger()
        from src.qa_gen.agentic.explorer import _SCAN_CTX

        _SCAN_CTX.reset(token)
    stats = info.get("stats") or {}
    stage.update(rounds=info.get("rounds"), best_round=info.get("best_round"), seconds=info.get("seconds"),
                 tool_calls=len(info.get("kb_calls") or []), repeat_reads_skipped=info.get("repeat_reads_skipped", 0),
                 repeated_calls_blocked=stats.get("repeated_calls_blocked", 0), final_forced=info.get("final_forced"),
                 time=info.get("time"), parse_errors=info.get("errors") or [])
    if info.get("stopped_unchanged"):
        stage["stopped_unchanged_after_round"] = info["stopped_unchanged"]
    m.stage = stage
    recover_entry_page(brief, m)
    m.kb_calls = info.get("kb_calls") or []
    return {"ui_map": m, "path": str(write_map(m, run_dir)), "run_dir": str(run_dir)}
