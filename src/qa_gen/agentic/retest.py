from __future__ import annotations

"""Catalogue mode, retest: the saved suite of one page and what changed since it was decided.

A page (project + area + page path) keeps a suite in `<out>/<project>/.suites/<key>.json`: per catalogue run, the cases the
user approved or rejected and the KB commit the run was made at. `sync_suite` rebuilds a run's part from its `cases.json`
each time the user saves decisions.

When the page is tested again:

1. every approved case of the suite runs again, automatically, on a copy of its own run's files
   (`<new run>/previous/<source run>/`: the cases, `ui_map.json`, `requirements.json`). Rejected cases never run;
2. the live page is explored again, and only behaviours that are new or changed since the suite was decided are kept;
3. the code of the KB is compared with the commit of the suite: changes that reach the page become requirements `CHG-n`.

Catalogue rows are not tracked by past decision: every row is offered again each run (there is no per-row "already
decided" memory). Only what 2-3 found is designed into new cases; if nothing changed, no case is generated.
"""

import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence
from urllib.parse import urlsplit

SUITES = ".suites"  # a dot folder: the UI lists run folders and skips dot folders
DECIDED = {"approve": "approved", "reject": "rejected"}
_QUOTED = re.compile(r"\"([^\"]{2,})\"|“([^”]{2,})”")
_URL = re.compile(r"https?://[^\s\"'<>)]+")
_PRIVATE = re.compile(r"[-]")  # icon-font glyphs in accessible names (" 0")


# ----------------------------------------------------------------------------------------------------------------------
# the suite file
# ----------------------------------------------------------------------------------------------------------------------
def page_path(url: str) -> str:
    """The page's path without the trailing slash ("/checkout/cart"; the homepage is "/"): one page, one suite."""
    return "/" + (urlsplit(url or "").path or "/").strip("/")


def suite_key(area_id: str, url: str) -> str:
    path = re.sub(r"[^a-z0-9]+", "-", page_path(url).lower()).strip("-") or "home"
    return f"{area_id}__{path}"


def suite_path(project: str, area_id: str, url: str, out_base: Optional[Path] = None) -> Path:
    from src.qa_gen.agentic.pipeline import DEFAULT_OUTPUT_DIR

    return Path(out_base or DEFAULT_OUTPUT_DIR) / project / SUITES / f"{suite_key(area_id, url)}.json"


def load_suite(project: str, area_id: str, url: str, out_base: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    p = suite_path(project, area_id, url, out_base)
    try:
        data = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("runs") else None


def suite_cases(suite: Optional[Dict[str, Any]], decision: Optional[str] = None) -> List[Dict[str, Any]]:
    """Every decided case of the suite (`decision` approved / rejected to filter), oldest run first; each has `run`."""
    out: List[Dict[str, Any]] = []
    for run in sorted((suite or {}).get("runs") or {}):
        for c in suite["runs"][run].get("cases") or []:
            if decision is None or c.get("decision") == decision:
                out.append({**c, "run": run})
    return out


def known_behaviours(suite: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The live behaviours the decided cases of the suite cover, newest run first (each has `run`)."""
    out: List[Dict[str, Any]] = []
    for run in sorted((suite or {}).get("runs") or {}, reverse=True):
        out += [{**b, "run": run} for b in suite["runs"][run].get("behaviours") or []]
    return out


def suite_commit(suite: Optional[Dict[str, Any]]) -> Optional[str]:
    """The KB commit of the newest run of the suite: code changes are measured from there."""
    runs = (suite or {}).get("runs") or {}
    for run in sorted(runs, reverse=True):
        if runs[run].get("kb_commit"):
            return runs[run]["kb_commit"]
    return None


def sync_suite(run_dir: Path) -> Optional[Dict[str, Any]]:
    """Rebuild this catalogue run's part of its page's suite from the user's decisions in `cases.json`. Returns the suite
    (None for a run that is not a catalogue run). Cases nobody decided on are not part of the suite."""
    d = Path(run_dir)
    meta = _read(d / "catalogue.json")
    cs = _read(d / "cases.json")
    if not meta or not cs:
        return None
    project = cs.get("project") or d.parent.name
    area_id = (meta.get("area") or {}).get("id") or ""
    url = meta.get("url") or cs.get("base_url") or ""
    p = suite_path(project, area_id, url, d.parent.parent)
    suite = _read(p) or {"project": project, "area": area_id, "page": page_path(url), "url": url, "runs": {}}
    decided: List[Dict[str, Any]] = []
    for c in cs.get("cases") or []:
        ud = ((c.get("review") or {}).get("user_decision") or {})
        if ud.get("decision") not in DECIDED:
            continue
        decided.append({"id": c["id"], "title": c.get("title"), "type": c.get("type"), "decision": DECIDED[ud["decision"]],
                        "at": ud.get("at"), "note": ud.get("note")})
    if decided:
        suite["runs"][d.name] = {
            "kb_commit": (cs.get("kb") or {}).get("commit"), "url": url, "cases": decided,
            "behaviours": [{k: b.get(k) for k in ("id", "element", "action", "result", "kind", "text")}
                           for b in meta.get("behaviours") or []],
            "changes": list(meta.get("code_changes") or [])}
    else:
        suite["runs"].pop(d.name, None)
    suite["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(suite, indent=1, ensure_ascii=False), encoding="utf-8")
    return suite


# ----------------------------------------------------------------------------------------------------------------------
# what changed on the live page
# ----------------------------------------------------------------------------------------------------------------------
def _norm(s: Any) -> str:
    return re.sub(r"\s+", " ", _PRIVATE.sub("", str(s or ""))).strip().lower()


def behaviour_key(b: Dict[str, Any]) -> tuple:
    return _norm(b.get("element")), _norm(b.get("action") or "none")


def _facts(b: Dict[str, Any]) -> set:
    """The page's own words in a behaviour's result: quoted texts and URLs (the model's other words vary run to run)."""
    text = str(b.get("result") or b.get("text") or "")
    return {_norm(m.group(1) or m.group(2)) for m in _QUOTED.finditer(text)} | {u.rstrip(".,;").lower() for u in _URL.findall(text)}


def diff_behaviours(seen: Sequence[Dict[str, Any]], known: Sequence[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """`new` (element + action not in the suite), `changed` (same element + action, but the page's texts / URLs in the
    result differ; with `before`), `same`."""
    by_key: Dict[tuple, Dict[str, Any]] = {}
    for b in known:
        by_key.setdefault(behaviour_key(b), b)  # newest run first
    out: Dict[str, List[Dict[str, Any]]] = {"new": [], "changed": [], "same": []}
    for b in seen:
        old = by_key.get(behaviour_key(b))
        if old is None:
            out["new"].append(b)
        elif _facts(b) != _facts(old):
            out["changed"].append({**b, "before": old.get("text") or old.get("result"), "before_run": old.get("run")})
        else:
            out["same"].append({**b, "same_as": f"{old.get('run')}:{old.get('id')}"})
    return out


# ----------------------------------------------------------------------------------------------------------------------
# what changed in the code
# ----------------------------------------------------------------------------------------------------------------------
def same_commit(a: Optional[str], b: Optional[str]) -> bool:
    return bool(a and b and (a.startswith(b[:10]) or b.startswith(a[:10])))


def _mirror_has_one_commit(repo_dir: Optional[Path]) -> bool:
    """True when the project's git mirror holds a single commit (a shallow/one-shot ingest), in which case `same_commit`
    is vacuously always true and the code-diff path below never has anything to diff against -- that is a limit of the
    mirror, not a finding that nothing changed, and must not be reported as one (seen live: `car`'s mirror is 1 commit)."""
    if repo_dir is None:
        return False
    import subprocess

    try:
        out = subprocess.run(["git", "-C", str(repo_dir), "rev-list", "--count", "HEAD"],
                             capture_output=True, text=True, timeout=10, check=False)
        return out.returncode == 0 and out.stdout.strip() in ("0", "1")
    except Exception:  # noqa: BLE001 - this only shapes a message; a git/subprocess problem falls back to the old wording
        return False


def changes_for_page(requirements: Iterable[Any], url: str) -> List[Dict[str, Any]]:
    """The change-mode requirements whose pages include this page, as `CHG-n` lines."""
    page = page_path(url)
    out: List[Dict[str, Any]] = []
    for r in requirements:
        r = r.model_dump() if hasattr(r, "model_dump") else dict(r)
        pages = {page_path(p) for p in r.get("pages") or []}
        if page in pages:
            out.append({"id": f"CHG-{len(out) + 1}", "text": r.get("text"), "code": list(r.get("code") or []),
                        "changed": r.get("changed"), "pages": sorted(pages)})
    return out


def code_changes(project: str, from_commit: Optional[str], url: str) -> Dict[str, Any]:
    """KB commit of the suite -> the KB's commit now: the changed code that reaches this page (change mode, no AI)."""
    from src.ingestion.git_ingestor import diff_commits
    from src.qa_gen.agentic.change_context import build_change_requirements, changed_units, parse_unified_diff
    from src.qa_gen.agentic.context_checks import RepoAtCommit
    from src.qa_gen.agentic.context_stage import kb_state
    from src.config import get_settings
    from src.db.connection import get_connection

    kb = kb_state(project)
    to = kb.get("commit") or ""
    res: Dict[str, Any] = {"from": from_commit, "to": to, "changes": []}
    if not from_commit:
        res["note"] = "the suite has no KB commit"
        return res
    if kb.get("repo_dir") is None:
        res["error"] = "the project's git mirror is missing"
        return res
    if same_commit(from_commit, to):
        if _mirror_has_one_commit(kb["repo_dir"]):
            res["note"] = ("code-diff coverage unavailable: the project's git mirror holds only one commit, so there "
                          "is nothing to diff the suite's commit against -- this does NOT confirm the code is unchanged")
            res["shallow_mirror"] = True
        else:
            res["note"] = "the KB is at the same commit as the suite: no code change"
        return res
    patch = diff_commits(kb["repo_dir"], from_commit, to)
    repo = RepoAtCommit(kb["repo_dir"], to)
    with get_connection(get_settings().database_url) as conn, conn.cursor() as cur:
        units = changed_units(cur, project, kb["snapshot"], parse_unified_diff(patch), "new", repo)
        reqs, _not_ui, _walk = build_change_requirements(units, to[:10], cur, project, kb["snapshot"], repo, "new")
    res["changed_units"] = len(units)
    res["changes"] = changes_for_page(reqs, url)
    return res


# ----------------------------------------------------------------------------------------------------------------------
# the approved cases run again
# ----------------------------------------------------------------------------------------------------------------------
COPIED = ("ui_map.json", "requirements.json")  # what the executor resolves targets and requirements from


def prepare_previous(run_dir: Path, suite: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Copy each source run's approved cases (and the files they resolve their targets from) to `previous/<run>/`. A case
    the source run no longer has approved is left out, with the reason."""
    d = Path(run_dir)
    base = d.parent
    by_run: Dict[str, List[str]] = {}
    for c in suite_cases(suite, "approved"):
        by_run.setdefault(c["run"], []).append(c["id"])
    out: List[Dict[str, Any]] = []
    for run, ids in sorted(by_run.items()):
        src = base / run
        cs = _read(src / "cases.json")
        row: Dict[str, Any] = {"run": run, "dir": str(d / "previous" / run), "cases": [], "left_out": []}
        if not cs:
            row["error"] = f"the run folder {run} or its cases.json is gone"
            out.append(row)
            continue
        have = {c["id"]: c for c in cs.get("cases") or []}
        for cid in ids:
            c = have.get(cid)
            if c is None:
                row["left_out"].append({"id": cid, "why": "no longer in the run's cases.json"})
            elif (c.get("review") or {}).get("status") != "approved":
                row["left_out"].append({"id": cid, "why": f"no longer approved ({(c.get('review') or {}).get('status')})"})
            else:
                row["cases"].append(cid)
        if row["cases"]:
            dst = Path(row["dir"])
            dst.mkdir(parents=True, exist_ok=True)
            cs["cases"] = [have[i] for i in row["cases"]]
            (dst / "cases.json").write_text(json.dumps(cs, indent=1, ensure_ascii=False), encoding="utf-8")
            for name in COPIED:
                if (src / name).is_file():
                    shutil.copy2(src / name, dst / name)
        out.append(row)
    return out


def run_previous(run_dir: Path, suite: Dict[str, Any], *, project: str, allow_hosts: Sequence[str] = (),
                 executor: Optional[Callable[..., Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Run the suite's approved cases again (each source run's on its own copy) and write `previous.json`."""
    if executor is None:
        from src.qa_gen.agentic.execute_stage import run_execute as executor  # noqa: N811
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    sources = prepare_previous(run_dir, suite)
    for row in sources:
        if not row["cases"]:
            continue
        try:
            res = executor(Path(row["dir"]), project=project, allow_hosts=tuple(allow_hosts))
            row["counts"] = {k: v for k, v in (res.get("counts") or {}).items() if v}
            row["verdicts"] = {c["id"]: {"verdict": c.get("verdict"), "reason": c.get("reason")} for c in res.get("cases") or []}
        except Exception as exc:  # noqa: BLE001 - one source run failing must not stop the others or the new cases
            row["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
    total: Dict[str, int] = {}
    for row in sources:
        for k, v in (row.get("counts") or {}).items():
            total[k] = total.get(k, 0) + v
    out = {"started": started, "finished": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "cases": sum(len(r["cases"]) for r in sources), "counts": total, "sources": sources,
           "rejected_not_run": len(suite_cases(suite, "rejected"))}
    (Path(run_dir) / "previous.json").write_text(json.dumps(out, indent=1, ensure_ascii=False), encoding="utf-8")
    return out


def _read(p: Path) -> Any:
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None
    except (OSError, ValueError):
        return None
