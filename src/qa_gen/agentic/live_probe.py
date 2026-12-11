from __future__ import annotations

"""Live probe (stage 2b): one read-only visit of the live pages of `ui_map.json`, to learn what the code cannot say: is each
target's element really visible when the page loads, or hidden behind an icon, menu or tab? The code (templates) says an
element exists; CSS and scripts decide whether a visitor sees it. Without this the designer writes "wait until the search box is
visible" for a box that opens only after a click, and every such case fails in the executor.

Result: `live_probe.json` in the run folder and, for every target the probe reached, `target.live` in `ui_map.json`
(`count`, `visible`, `hidden_by`, `reveal`). A target that is hidden at load and has a verified `reveal` also gets the click
in its `navigation`, which the designer turns into a step. The probe loads pages and clicks one opener per hidden target; it
types, submits and logs in nowhere. The same host rule as the executor applies (`validate_target_url`: production hosts are
refused unless listed), and every request to another host is blocked.
"""

import json
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urlsplit

PROBE_TIMEOUT_S = 240
_GENERIC = {"input", "text", "form", "button", "field", "element", "header", "main", "wrapper", "container", "content", "icon", "page"}


def _tokens(target: Any) -> List[str]:
    """Words that tie an opener to the hidden element: ids and classes in its locator, and its name."""
    words = re.findall(r"[A-Za-z][A-Za-z0-9]{3,}", " ".join([target.locator or "", target.name or ""]).replace("-", " ").replace("_", " "))
    out: List[str] = []
    for w in (w.lower() for w in words):
        if w not in _GENERIC and w not in {"page", "locator", "getbyrole", "name", "role", "first", "button"} and w not in out:
            out.append(w)
    return out[:6]


def probe_inputs(ui_map: Any) -> List[Dict[str, Any]]:
    """Pages to visit with the targets on them. Only fixed paths (no `{term}` templates) and targets with a locator."""
    by_page: Dict[str, List[Dict[str, Any]]] = {}
    for t in ui_map.targets:
        if not t.locator or "{" in (t.page or "") or not (t.page or "").startswith("/"):
            continue
        by_page.setdefault(t.page, []).append({"id": t.id, "locator": t.locator, "tokens": _tokens(t),
                                               "alternatives": list(t.alternatives or [])})
    return [{"path": p, "targets": ts} for p, ts in by_page.items()]


def remap_dead_pages(run_dir: Path, dead: Sequence[str]) -> Optional[str]:
    """A page path that came from code (a framework route such as `/catalog/category/view/`) is not always a URL of the
    site: the live probe got a 404 for it. Move its targets to the page the task gave (`requirements.json` url), which
    is known to exist, and drop the dead page. Returns that path, or None when nothing could be moved."""
    from src.qa_gen.agentic.design_stage import load_map
    from src.qa_gen.agentic.explore_stage import load_brief, write_map

    brief = load_brief(run_dir)
    target = urlsplit(brief.url or "").path or ""
    m = load_map(run_dir)
    dead_set = set(dead)
    moved = [p for p in m.pages if p.path in dead_set]
    if not moved:
        return None
    if not target.startswith("/") or target.rstrip("/") in {d.rstrip("/") for d in dead}:
        # no known-live page to move them to: keep them, but say so, so no case opens a URL that does not exist
        for p in moved:
            p.note = ((p.note + " ") if p.note else "") + "LIVE PROBE: this path answered 404, it is not a URL of the site. Do not goto it; reach the element by clicking from a page that exists."
        for t in m.targets:
            if t.page in dead_set:
                t.note = ((t.note + " ") if t.note else "") + "LIVE PROBE: its page path answered 404 (a code route, not a URL): reach it by clicks from a live page."
        write_map(m, run_dir)
        return None
    keep = next((p for p in m.pages if p.path == target), None)
    for p in moved:
        if keep is None:
            p.path, p.how_to_reach = target, [f"open {target} (the page the task gave; the code route {p.path} is not a URL of the site)"]
            keep = p
        else:
            keep.requirement_ids = sorted(dict.fromkeys([*keep.requirement_ids, *p.requirement_ids]))
    m.pages = [p for p in m.pages if p.path not in dead_set]
    for t in m.targets:
        if t.page in dead_set:
            t.page = target
    write_map(m, run_dir)
    return target


def run_probe(run_dir: Path, base_url: str, allow_hosts: Sequence[str] = (), *, runner: Optional[Any] = None,
              _remapped: bool = False) -> Dict[str, Any]:
    """Visit the live pages of the run and write `live_probe.json` + `target.live` into `ui_map.json`. Returns a summary
    (never raises for a site that does not answer: `error` says why and nothing in the map changes)."""
    from src.execution.browser_session import validate_target_url
    from src.qa_gen.agentic.design_stage import load_map
    from src.qa_gen.agentic.explore_stage import write_map
    from src.qa_gen.agentic.spec_gen import runner_dir

    run_dir = Path(run_dir).resolve()  # node runs in the runner folder: its paths must not be relative
    m = load_map(run_dir)
    from src.qa_gen.agentic.exec_data import load_exec_settings

    configured = list(getattr(load_exec_settings(m.project), "allowed_hosts", None) or [])  # testgen.yaml execute.allowed_hosts
    allow_hosts = [*configured, *allow_hosts]
    base = validate_target_url(base_url, sorted({h.strip().lower() for h in allow_hosts if h and h.strip()}))  # refuses production unless listed
    host = (urlsplit(base).hostname or "").lower()
    pages = probe_inputs(m)
    if not pages:
        return {"ok": True, "skipped": "no target with a fixed page and a locator", "targets": 0}
    cfg = {"base": base, "hosts": sorted({host, *[h.strip().lower() for h in allow_hosts if h and h.strip()]}), "pages": pages}
    cfg_path, out_path = run_dir / ".probe_in.json", run_dir / "live_probe.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    try:
        if runner is not None:
            runner(cfg_path, out_path)
        else:
            r = subprocess.run(["node", "probe.mjs", str(cfg_path), str(out_path)], cwd=str(runner_dir()), capture_output=True,
                               text=True, timeout=PROBE_TIMEOUT_S)
            if r.returncode != 0:
                lines = [x for x in (r.stderr or r.stdout or "probe failed").strip().splitlines() if x.strip()]
                err = next((x for x in lines if re.search(r"Error|Cannot|ENOENT", x)), lines[-1])
                return {"ok": False, "error": err.strip()[:300]}
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {"ok": False, "error": f"probe did not finish: {exc}"[:300]}
    finally:
        cfg_path.unlink(missing_ok=True)
    res = json.loads(out_path.read_text(encoding="utf-8"))
    dead = [p for p, r in (res.get("pages") or {}).items() if (r.get("status") or 0) in (404, 410)]
    if dead and not _remapped:
        moved_to = remap_dead_pages(run_dir, dead)
        if moved_to:
            again = run_probe(run_dir, base_url, allow_hosts, runner=runner, _remapped=True)
            again["pages_moved"] = {"from": dead, "to": moved_to}
            return again
    hidden, revealed = [], []
    for t in m.targets:
        rec = (res.get("targets") or {}).get(t.id)
        if not rec or rec.get("error"):
            continue
        t.note = re.sub(r"\s*LIVE PROBE:.*$", "", t.note or "") or None  # a note from an earlier probe is stale
        t.live = {k: rec[k] for k in ("count", "visible", "hidden_by", "reveal", "reveal_candidates", "disabled", "matches_nothing") if rec.get(k) not in (None, [], "")}
        t.live["visible"] = bool(rec.get("visible"))
        if rec.get("working_locator"):  # the map's locator found nothing live, an alternative did: use it
            t.alternatives = [t.locator, *[a for a in t.alternatives if a != rec["working_locator"]]]
            t.locator = rec["working_locator"]
            t.live["locator_replaced_by_probe"] = True
            t.live.pop("matches_nothing", None)
            rec["matches_nothing"] = False
        if rec.get("matches_nothing"):
            t.note = ((t.note + " ") if t.note else "") + "LIVE PROBE: this locator matched nothing on the page as loaded (even after opening it). It may appear only after an earlier step (a search, a submit): reach it by those steps, or use an alternative locator."
        if rec.get("count") and not rec.get("visible"):
            hidden.append(t.id)
            rv = rec.get("reveal")
            if rv and rv.get("verified"):
                revealed.append(t.id)
                opener = _opener_target(m, t, rv)
                step = f"click {opener.id} ({rv.get('label') or rv.get('click')}) to show it"
                if not any(n.startswith(f"click {opener.id} ") for n in t.navigation):
                    t.navigation.append(step)
                t.live["reveal"] = {**rv, "target": opener.id}
    write_map(m, run_dir)
    return {"ok": True, "targets": len(res.get("targets") or {}), "hidden_on_load": hidden, "revealed_by_click": revealed,
            "pages": res.get("pages")}


def _opener_target(m: Any, hidden: Any, rv: Dict[str, Any]) -> Any:
    """The control that reveals `hidden`, as a UI target of the map (so a case can click it by id). It is found on the live
    page, so it borrows the code citations of the target it opens."""
    from src.qa_gen.agentic.models import UiTarget

    loc = f"page.locator({json.dumps(rv['click'])})"
    for x in m.targets:
        if x.locator == loc and x.page == hidden.page:
            return x
    n = 1 + max([int(re.sub(r"\D", "", x.id) or 0) for x in m.targets] or [0])
    t = UiTarget(id=f"T{n}", requirement_ids=list(hidden.requirement_ids), page=hidden.page, kind="element",
                 name=f"opener of {hidden.name or hidden.id}", locator=loc, code=list(hidden.code),
                 note=f"found by the live probe: clicking it makes {hidden.id} visible")
    m.targets.append(t)
    return t


def hidden_without_reveal(target: Any) -> bool:
    """True when the probe saw this target's element on the page but not visible (so a step must open it first)."""
    live = getattr(target, "live", None) or {}
    return bool(live) and live.get("count", 0) > 0 and live.get("visible") is False
