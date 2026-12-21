from __future__ import annotations

"""Stage 1 (Context) runner: task mode (AI researcher + code checks) or change mode (code only). Writes `requirements.json`
to data/testgen/<project>/<run_id>/.
"""

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.config import get_settings
from src.db.connection import get_connection
from src.qa_gen.agentic.context_checks import RepoAtCommit, issues_for_revision, validate_brief
from src.qa_gen.agentic.models import ContextBrief, ResearcherOutput

STAGE_GOAL = "Find every requirement in the task or the change, and the code behind each one"


def kb_state(project_id: str, theme: Optional[str] = None) -> Dict[str, Any]:
    """Snapshot, commit and mirror folder of the project's KB, and the live storefront theme (`theme`, else testgen.yaml):
    site configuration that the code does not hold, used to tell which template file the site really renders."""
    from src.qa_gen.agentic.themes import configured_theme

    settings = get_settings()
    with get_connection(settings.database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT active_snapshot_id FROM projects WHERE project_id = %s", (project_id,))
        row = cur.fetchone()
        if not row or not row["active_snapshot_id"]:
            raise LookupError(f"project '{project_id}' has no active KB snapshot")
        snap = int(row["active_snapshot_id"])
        cur.execute(
            "SELECT commit_sha FROM knowledge_units WHERE project_id = %s AND snapshot_id = %s AND commit_sha IS NOT NULL LIMIT 1",
            (project_id, snap),
        )
        c = cur.fetchone()
    repo_dir = settings.raw_dir / project_id / "git_mirror"
    return {"snapshot": snap, "commit": (c or {}).get("commit_sha") or "", "repo_dir": repo_dir if repo_dir.exists() else None,
            "theme": theme or configured_theme(project_id)}


def new_run_id(label: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (label or "run").lower()).strip("-")[:40] or "run"
    return f"{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{slug}"


def run_dir(project_id: str, run_id: str, base: Optional[Path] = None) -> Path:
    root = base or (get_settings().resolved_data_dir / "testgen")
    d = root / project_id / run_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def write_brief(brief: ContextBrief, out_dir: Path) -> Path:
    path = out_dir / "requirements.json"
    path.write_text(json.dumps(brief.model_dump(mode="json", exclude_none=False), indent=1, ensure_ascii=False), encoding="utf-8")
    return path


def _brief_from_output(out: ResearcherOutput, *, run_id: str, project_id: str, task: str, url: Optional[str],
                       kb: Dict[str, Any], stage: Dict[str, Any]) -> ContextBrief:
    kb_meta = {"snapshot": kb["snapshot"], "commit": kb["commit"], "theme": kb.get("theme"),
               "thorough": bool(kb.get("thorough", False))}
    if kb.get("live_clues"):
        kb_meta["live_clues"] = kb["live_clues"]
    return ContextBrief(
        run_id=run_id, project=project_id, mode="task", task=task, url=url,
        kb=kb_meta, stage=stage,
        requirements=[r.model_copy(deep=True, update={"live": None}) for r in out.requirements],  # `live` is set by code only
        candidate_urls=list(out.candidate_urls),
        not_ui_testable=[n.model_copy(deep=True) for n in out.not_ui_testable],
    )


# ----------------------------------------------------------------------------------------------------------------------
# task mode
# ----------------------------------------------------------------------------------------------------------------------
def _attach_resolved_routes(kb: Dict[str, Any], url: Optional[str], repo: RepoAtCommit) -> None:
    """Resolve live `<form action>` paths via this project's own routes.xml (including core vendor/ modules)."""
    clues = kb.get("live_clues")
    if not clues or repo.repo_dir is None:
        return
    from urllib.parse import urlsplit
    from src.qa_gen.agentic.context_checks import classify_url

    resolved_routes: List[Dict[str, str]] = []
    seen_paths: set = set()
    for f in clues.get("forms") or []:
        act = str(f.get("action") or "").strip()
        if not act:
            continue
        p = urlsplit(act).path or "/"
        p = "/" + "/".join([s for s in p.split("/") if s][:3]) + ("/" if p.endswith("/") else "")
        if p in seen_paths or p == "/":
            continue
        seen_paths.add(p)
        info_u = classify_url(p, url, repo)
        if info_u.get("controller_file"):
            resolved_routes.append({
                "path": p,
                "controller": info_u["controller_file"],
                **({"routes_xml": info_u["routes_xml"]} if info_u.get("routes_xml") else {}),
            })
    if resolved_routes:
        clues["resolved_form_routes"] = resolved_routes


def run_task_context(project_id: str, task: str, url: Optional[str] = None, run_id: Optional[str] = None,
                     out_base: Optional[Path] = None, provider_name: Optional[str] = None,
                     model_name: Optional[str] = None, theme: Optional[str] = None,
                     *, probe: bool = True, allow_hosts: Any = (), thorough: bool = False) -> Dict[str, Any]:
    from src.providers.model_fallback import stage_model, stage_provider
    from src.providers.registry import get_provider_registry
    from src.qa_gen.agentic.live_probe import prescan_live_page
    from src.qa_gen.agentic.researcher import (AGENT_NAME, call_timeout, research_task, researcher_budget,
                                               revision_allowance, run_seconds)
    from src.retrieval.evidence import clear_ledger, start_ledger

    provider_name, model_name = stage_provider("context", provider_name), stage_model("context", model_name)

    kb = kb_state(project_id, theme)
    kb["thorough"] = bool(thorough)
    if probe and url:
        clues = prescan_live_page(url, project_id, tuple(allow_hosts or ()))
        if clues:
            kb["live_clues"] = clues
    run_id = run_id or new_run_id(task[:40])
    from .homepage_probe import homepage_brief

    homepage = homepage_brief(task, url, project_id, run_id, kb)
    if homepage:
        d = run_dir(project_id, run_id, out_base)
        return {"brief": homepage, "path": str(write_brief(homepage, d)), "run_dir": str(d)}
    repo = RepoAtCommit(kb["repo_dir"], kb["commit"])
    _attach_resolved_routes(kb, url, repo)
    try:
        prov, model = get_provider_registry().resolve_llm_model(provider_name=provider_name, model_name=model_name, fast=False)
    except Exception:
        prov, model = provider_name or "default", model_name or "default"
    stage = {"n": 1, "name": "Context", "goal": STAGE_GOAL,
             "done_by": f"AI researcher `{AGENT_NAME}` ({prov}: {model}), KB tools only; then code checks",
             "mode_scope": "thorough" if thorough else "main",
             "tool_budget": researcher_budget(), "revision_extra_calls": revision_allowance(),
             "time_limit_seconds": run_seconds(), "request_timeout_seconds": call_timeout()}
    ledger = start_ledger()
    info: Dict[str, Any] = {}

    def validate(out: ResearcherOutput) -> List[str]:
        b = _brief_from_output(out, run_id=run_id, project_id=project_id, task=task, url=url, kb=kb, stage=stage)
        return issues_for_revision(validate_brief(b, repo, ledger))

    try:
        out, info = research_task(project_id, task, url, kb, validate, provider_name, model_name)
        run_errors = [e["error"] for e in (info.get("errors") or []) if e.get("error", "").startswith("researcher ")]
        if out is None:
            out = ResearcherOutput(requirements=[])
            stage["failed"] = run_errors[-1] if run_errors else "the researcher never returned valid JSON"
        elif run_errors:
            stage["stopped_early"] = run_errors[-1]  # e.g. time limit during the revision: round-1 answer kept
        brief = _brief_from_output(out, run_id=run_id, project_id=project_id, task=task, url=url, kb=kb, stage=stage)
        validate_brief(brief, repo, ledger)
        if "failed" in stage:  # no answer is never "done", even though zero requirements pass every per-item check
            brief.done_when["researcher_answered"] = False
            brief.validation["ok"] = False
        if model_used := _fallback_model():
            stage["model_used"] = model_used
    finally:
        clear_ledger()
    stage.update(rounds=info.get("rounds"), seconds=info.get("seconds"), tool_calls=len(info.get("kb_calls") or []),
                 repeat_reads_skipped=info.get("repeat_reads_skipped", 0),
                 parse_errors=info.get("errors") or [])
    if info.get("revision_dropped"):
        stage["revision_dropped"] = info["revision_dropped"]
    brief.stage = stage
    brief.kb_calls = info.get("kb_calls") or []
    d = run_dir(project_id, run_id, out_base)
    return {"brief": brief, "path": str(write_brief(brief, d)), "run_dir": str(d)}


def _fallback_model() -> Optional[str]:
    try:
        from src.providers.model_fallback import model_used

        return model_used()
    except Exception:
        return None


# ----------------------------------------------------------------------------------------------------------------------
# change mode
# ----------------------------------------------------------------------------------------------------------------------
def run_change_context(project_id: str, from_sha: Optional[str] = None, to_sha: Optional[str] = None,
                       patch_text: Optional[str] = None, pr_title: str = "", pr_body: str = "", url: Optional[str] = None,
                       run_id: Optional[str] = None, out_base: Optional[Path] = None,
                       theme: Optional[str] = None) -> Dict[str, Any]:
    """Diff -> changed functions -> pages. With `patch_text` the diff is given directly (its `-` side must be the KB commit);
    with commits it is read from the mirror. The KB side is the snapshot commit: `new` when it equals `to_sha`, else `old`."""
    from src.ingestion.git_ingestor import diff_commits
    from src.qa_gen.agentic.change_context import build_change_requirements, changed_units, parse_unified_diff

    t0 = time.perf_counter()
    kb = kb_state(project_id, theme)
    repo = RepoAtCommit(kb["repo_dir"], kb["commit"])
    _attach_resolved_routes(kb, url, repo)
    if patch_text is None:
        if not (from_sha and to_sha) or kb["repo_dir"] is None:
            raise ValueError("change mode needs --from and --to commits (and the project's git mirror) or a patch file")
        patch_text = diff_commits(kb["repo_dir"], from_sha, to_sha)
    commit = kb["commit"]
    # "old": the KB still holds the code before the change, so the removed / context side of each hunk is mapped
    kb_side = "new" if to_sha and commit and (commit.startswith(to_sha[:10]) or to_sha.startswith(commit[:10])) else "old"
    changes = parse_unified_diff(patch_text)
    run_id = run_id or new_run_id(pr_title or f"change-{(to_sha or 'patch')[:10]}")
    with get_connection(get_settings().database_url) as conn, conn.cursor() as cur:
        units = changed_units(cur, project_id, kb["snapshot"], changes, kb_side, repo)
        reqs, not_ui, walk = build_change_requirements(units, commit[:10], cur, project_id, kb["snapshot"], repo, kb_side)
    brief = ContextBrief(
        run_id=run_id, project=project_id, mode="change", url=url,
        change={"from": from_sha, "to": to_sha, "pr_title": pr_title, "pr_body": pr_body, "kb_side": kb_side,
                "kb_side_note": ("citations point at the code before the change (the KB has not synced the new commit)"
                                 if kb_side == "old" else "citations point at the changed code"),
                "files": [{"path": c.path, "status": c.status, "hunks": len(c.hunks)} for c in changes]},
        kb={"snapshot": kb["snapshot"], "commit": commit, "theme": kb.get("theme")},
        stage={"n": 1, "name": "Context", "goal": STAGE_GOAL, "done_by": "code (change mode): diff -> KB units -> code graph -> pages",
               "graph_walk": walk, "seconds": None},
        requirements=reqs,
        candidate_urls=sorted({p for r in reqs for p in r.pages}),
        not_ui_testable=not_ui,
        done_when={"every_change_leads_to_a_page_or_is_not_ui_testable": len(reqs) + len(not_ui) == len(units)},
    )
    validate_brief(brief, repo, None, require_ledger=False)
    brief.stage["seconds"] = round(time.perf_counter() - t0, 1)
    d = run_dir(project_id, run_id, out_base)
    (d / "changed.diff").write_text(patch_text, encoding="utf-8")
    return {"brief": brief, "path": str(write_brief(brief, d)), "run_dir": str(d)}
