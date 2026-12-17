"""Disposable Streamlit UI around the agentic test-generation pipeline (`qa_kb.py testgen`).

Four views: Projects (pick a project, start a run), Catalogue (test one page / functionality against the QA catalogues and what
the live page does, then approve or reject the cases and run the approved ones), Cases (what the designer + judge wrote), Report
(what the browser run found). It adds no logic of its own: a run is the same `qa_kb.py testgen` / `testgen-catalogue` /
`testgen-execute` command, started as a background process, and every view only reads the files those commands leave in
`testgen_output/<project>/<run_id>/` (the approve / reject decisions are written by `user_review`, as `testgen-review` does).
Delete the `ui/` folder to remove it.

    venv/bin/streamlit run ui/app.py
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

OUT = ROOT / "testgen_output"  # the pipeline's default base folder (pipeline.DEFAULT_OUTPUT_DIR)
JOBS = OUT / ".ui_jobs"  # one <project>__<run_id>.json (+ .log, .exit) per run started from this UI
# Stage names shown to the user. "UI map" (the explore stage: elements from the templates, no browser) was "Explore",
# too close to "Live explore"; the internal keys and file names stay as they were.
BROWSE, RULES, ELEMENTS, CHECK_SITE, WRITE, WRITE_REVIEW, RUN, RERUN = (
    "Live explore", "Context", "UI map", "Live probe", "Design", "Design + judge", "Execute", "Previous cases")
STAGES = [  # (label, file the stage leaves in the run folder)
    (RULES, "requirements.json"),
    (ELEMENTS, "ui_map.json"),
    (CHECK_SITE, "live_probe.json"),
    (WRITE_REVIEW, "cases.json"),
    (RUN, "execution.json"),
]
STAGE_FILES = {BROWSE: "live_explore.json", **{label: f for label, f in STAGES}}
OLD_STAGE_NAMES = {  # labels stored in job files written under earlier names
    "Explore": ELEMENTS, "Browse the live page": BROWSE, "Find the rules in code": RULES,
    "Map the page elements from code": ELEMENTS, "Check the elements on the site": CHECK_SITE, "Write test cases": WRITE,
    "Write + AI review cases": WRITE_REVIEW, "Run in browser": RUN, "Re-run saved cases": RERUN}
VERDICTS = {  # execution.json verdict -> (label, streamlit colour)
    "pass": ("PASS", "green"),
    "fail_app_bug": ("FAIL · app bug", "red"),
    "fail_test_defect": ("FAIL · test defect", "orange"),
    "fail_needs_review": ("FAIL · needs review", "orange"),
    "blocked": ("BLOCKED", "violet"),
    "skipped": ("SKIPPED", "gray"),
}
REVIEW_COLOURS = {"approved": "green", "revise": "orange", "rejected_by_checks": "red", "rejected": "red", "rejected_by_user": "red",
                  "rejected_by_judge": "red", "needs_clarification": "violet"}
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

st.set_page_config(page_title="QA Agent", page_icon="🧪", layout="wide")


# ----------------------------------------------------------------------------------------------------------------------
# reading what the pipeline wrote
# ----------------------------------------------------------------------------------------------------------------------
def read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


@st.cache_data(ttl=30, show_spinner=False)
def load_projects() -> Dict[str, Any]:
    """Projects of the knowledge base (needs the database); without it, the projects that have run folders."""
    try:
        from src.retrieval.tools import list_projects

        return {"projects": list_projects()["projects"], "error": None}
    except Exception as exc:
        names = sorted(p.name for p in OUT.iterdir() if p.is_dir() and not p.name.startswith(".")) if OUT.is_dir() else []
        return {"projects": [{"project_id": n, "name": n, "active_snapshot_id": None, "source_count": None} for n in names],
                "error": f"{type(exc).__name__}: {str(exc)[:200]}"}


@st.cache_data(ttl=30, show_spinner=False)
def project_sites() -> Dict[str, List[str]]:
    """`projects.<id>.sites` of testgen.yaml: the URLs of each project."""
    try:
        import yaml

        data = yaml.safe_load((ROOT / "testgen.yaml").read_text(encoding="utf-8")) or {}
    except Exception:
        return {}
    return {pid: list((cfg or {}).get("sites") or []) for pid, cfg in (data.get("projects") or {}).items()}


def run_dirs(project: str) -> List[Path]:
    base = OUT / project
    if not base.is_dir():
        return []
    return sorted((p for p in base.iterdir() if p.is_dir() and not p.name.startswith(".")), key=lambda p: p.name, reverse=True)


def stages_done(d: Path) -> List[str]:
    return [label for label, f in STAGES if (d / f).exists()]


def run_summary(d: Path) -> Dict[str, Any]:
    """One row for the run table: task, stages reached, case count, verdict counts."""
    cases = read_json(d / "cases.json") or {}
    ex = read_json(d / "execution.json") or {}
    req = read_json(d / "requirements.json") or {}
    task = (cases.get("task") or req.get("task") or "").split("\n\nExpected behaviour")[0].strip()
    counts = ((ex.get("summary") or {}).get("counts")) or {}
    approved = sum(1 for c in cases.get("cases") or [] if (c.get("review") or {}).get("status") == "approved")
    return {"run": d.name, "task": task, "site": cases.get("base_url") or req.get("url") or "", "stages": stages_done(d),
            "cases": len(cases.get("cases") or []), "approved": approved, "counts": counts, "executed": bool(ex),
            "modified": datetime.fromtimestamp(d.stat().st_mtime)}


# ----------------------------------------------------------------------------------------------------------------------
# background runs: `qa_kb.py testgen` as a detached process, state kept in files so a browser refresh loses nothing
# ----------------------------------------------------------------------------------------------------------------------
@st.cache_resource
def _procs() -> Dict[str, subprocess.Popen]:
    return {}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "run"


def start_job(project: str, url: str, task: str, expected: str, *, execute: bool, probe: bool, judge: bool, allow_host: bool,
              thorough: bool = False) -> Dict[str, Any]:
    from src.qa_gen.agentic.pipeline import check_url  # the CLI's own URL check

    url = check_url(url)
    task = task.strip()
    if not task:
        raise ValueError("the task is empty")
    run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{_slug(task)}"
    JOBS.mkdir(parents=True, exist_ok=True)
    stem = JOBS / f"{project}__{run_id}"
    cmd = [sys.executable, str(ROOT / "qa_kb.py"), "testgen", f"--url={url}", f"--task={task}", f"--expected={expected.strip()}",
           f"--project={project}", f"--run-id={run_id}", "--execute" if execute else "--no-execute",
           "--probe" if probe else "--no-probe"]
    if thorough:
        cmd.append("--thorough")
    if not judge:
        cmd.append("--no-judge")
    if allow_host:
        cmd.append(f"--allow-host={urlsplit(url).hostname}")
    env = {**os.environ, "NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "160", "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
    with open(stem.with_suffix(".log"), "wb") as log:
        # bash records the exit code of the command, so "finished" survives a Streamlit restart
        proc = subprocess.Popen(["bash", "-c", '"$@"; echo $? > "$0"', str(stem.with_suffix(".exit")), *cmd], cwd=ROOT, env=env,
                                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    meta = {"project": project, "run_id": run_id, "url": url, "task": task, "expected": expected.strip(), "pid": proc.pid,
            "started": time.time(), "execute": execute, "probe": probe, "judge": judge, "thorough": thorough, "stem": str(stem)}
    stem.with_suffix(".json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    _procs()[stem.name] = proc
    return meta


def job_status(meta: Dict[str, Any]) -> str:
    """running | done | incomplete | failed | stopped. `incomplete`: the pipeline ended on purpose before the last stage (exit code 1
    with a reason in the log, e.g. no approved case to run); `failed`: any other non-zero exit, a crash or a usage error."""
    stem = Path(meta["stem"])
    proc = _procs().get(stem.name)
    if proc is not None:
        proc.poll()  # reaps the child once it has ended
    exit_file = stem.with_suffix(".exit")
    if exit_file.exists():
        try:
            code = exit_file.read_text().strip()
            return "done" if code == "0" else "incomplete" if code == "1" and stop_reason(meta) else "failed"
        except OSError:
            return "failed"
    try:
        os.kill(meta["pid"], 0)
        return "running"
    except OSError:
        return "stopped"


def stop_reason(meta: Dict[str, Any]) -> str:
    """Why the pipeline stopped before its last stage, as the CLI prints it ("Not executed: ..." / "Stopped after the X stage: ...")."""
    try:
        text = ANSI.sub("", Path(meta["stem"]).with_suffix(".log").read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return ""
    text = re.sub(r"\s+", " ", text)  # the terminal wraps long lines
    m = (re.search(r"Not executed: (.+?)\. Test cases:", text) or re.search(r"Stopped after the (\w+) stage: (.+?)\. No test cases", text)
         or re.search(r"Stopped after (\w+): (.+?)\. Run folder", text))
    if not m:
        return ""
    return m.group(1) if "Not executed" in m.group(0) else f"stopped after the {m.group(1)} stage: {m.group(2)}"


def stop_job(meta: Dict[str, Any]) -> None:
    try:
        os.killpg(meta["pid"], signal.SIGTERM)
    except OSError:
        pass


def jobs_for(project: str) -> List[Dict[str, Any]]:
    if not JOBS.is_dir():
        return []
    metas = [m for m in (read_json(p) for p in JOBS.glob(f"{project}__*.json")) if m]
    return sorted(metas, key=lambda m: m["started"], reverse=True)


def log_tail(meta: Dict[str, Any], lines: int = 40) -> str:
    try:
        text = Path(meta["stem"]).with_suffix(".log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(ANSI.sub("", text).replace("\r", "\n").splitlines()[-lines:])


def probe_error(d: Path) -> str:
    """The reason the live probe could not check the UI map (recorded by the pipeline in ui_map.json), or ""."""
    live = ((read_json(d / "ui_map.json") or {}).get("validation") or {}).get("live") or {}
    return str(live.get("error") or "") if live.get("ok") is False else ""


def render_job(meta: Dict[str, Any], where: str = "") -> None:
    status = job_status(meta)
    d = OUT / meta["project"] / meta["run_id"]
    if meta.get("stages"):  # catalogue and execute-only jobs name their own stages
        labels = [OLD_STAGE_NAMES.get(l, l) for l in meta["stages"]]
        wanted = [(l, STAGE_FILES[l]) for l in labels if l in STAGE_FILES]
    else:
        wanted = [(l, f) for l, f in STAGES if (l != RUN or meta["execute"]) and (l != CHECK_SITE or meta["probe"])]
    # a stage is done when this job wrote its file (an execute-only job finds the execution.json of an earlier run)
    done = [l for l, f in wanted if (d / f).exists() and (d / f).stat().st_mtime >= meta["started"] - 2] if d.is_dir() else []
    left = st.columns(len(wanted))
    current_marked = False
    probe_failed = probe_error(d) if d.is_dir() else ""
    for col, (label, _) in zip(left, wanted):
        if label in done:
            col.markdown(f"✅ **{label}**")
        elif label == CHECK_SITE and probe_failed:
            col.markdown(f"⚠️ **{label}**")
        elif status == "running" and not current_marked:
            col.markdown(f"⏳ **{label}**")
            current_marked = True
        else:
            col.markdown(f":gray[○ {label}]")
    elapsed = (time.time() - meta["started"]) if status == "running" else None
    icon = {"running": "🟡 Running", "done": "🟢 Finished", "incomplete": "🟠 Finished without a report",
            "failed": "🔴 Failed (see the log)", "stopped": "⚪ Stopped"}[status]
    st.caption(f"{icon}" + (f" · {int(elapsed // 60)} min {int(elapsed % 60)} s" if elapsed is not None else "") + f" · run `{meta['run_id']}`")
    if probe_failed:
        hint = (" Tick \"Allow this site's host for the browser run\" under Options, or list the host in testgen.yaml "
                "(`execute.allowed_hosts`).") if "allowlist" in probe_failed else ""
        st.warning(f"\"{CHECK_SITE}\" could not reach the site, so the cases are designed from the code only: elements that are "
                   f"hidden on load or shown by script may be missing. Reason: {probe_failed}.{hint}")
    if status == "incomplete":
        reason = stop_reason(meta)
        has_cases = (OUT / meta["project"] / meta["run_id"] / "cases.json").exists()
        st.warning(f"The browser run did not happen: {reason}. "
                   + ("The cases the designer wrote are in the Cases tab, with the reason each one was not approved."
                      if has_cases else "No test cases were written. Starting the run again often helps; the log below shows the stage that failed."))
    st.code(log_tail(meta) or "(no output yet)", language=None, height=260)
    if status == "running" and st.button("Stop this run", key=f"stop_{where}_{Path(meta['stem']).name}"):
        stop_job(meta)
        st.rerun()


# ----------------------------------------------------------------------------------------------------------------------
# sidebar: project + run (shared by all views)
# ----------------------------------------------------------------------------------------------------------------------
def sidebar() -> Dict[str, Any]:
    st.sidebar.title("🧪 QA Agent")
    info = load_projects()
    projects = [p["project_id"] for p in info["projects"]]
    if info["error"]:
        st.sidebar.warning(f"Knowledge base not reachable, showing projects that have runs.\n\n{info['error']}")
    if not projects:
        st.sidebar.error("No projects. Ingest a project first.")
        st.stop()
    project = st.sidebar.selectbox("Project", projects, key="project")
    runs = run_dirs(project)
    run_name = None
    if runs:
        names = [r.name for r in runs]
        if st.session_state.get("select_run") in names:  # set by a run that just finished/started
            st.session_state["run"] = st.session_state.pop("select_run")
        run_name = st.sidebar.selectbox("Run", names, key="run", help="Cases and Report show this run")
    else:
        st.sidebar.caption("No runs for this project yet.")
    if st.sidebar.button("Refresh", width="stretch"):
        st.cache_data.clear()
        st.rerun()
    return {"project": project, "info": next(p for p in info["projects"] if p["project_id"] == project),
            "run": (OUT / project / run_name) if run_name else None}


# ----------------------------------------------------------------------------------------------------------------------
# view 1: projects + start a run
# ----------------------------------------------------------------------------------------------------------------------
def view_projects(ctx: Dict[str, Any]) -> None:
    project = ctx["project"]
    sites = project_sites()
    rows = []
    for p in load_projects()["projects"]:
        runs = run_dirs(p["project_id"])
        rows.append({"Project": p["project_id"], "KB snapshot": p["active_snapshot_id"], "Sources": p["source_count"],
                     "Sites": ", ".join(sites.get(p["project_id"], [])) or "—", "Runs": len(runs),
                     "Last run": datetime.fromtimestamp(runs[0].stat().st_mtime) if runs else None})
    st.subheader("Projects")
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch",
                 column_config={"Last run": st.column_config.DatetimeColumn(format="YYYY-MM-DD HH:mm")})
    st.caption("The project selected in the sidebar is the one tested below.")

    st.subheader(f"Start a test run · {project}")
    jobs = jobs_for(project)
    running = [m for m in jobs if job_status(m) == "running"]
    with st.form("start", border=True):
        url = st.text_input("URL", value=(sites.get(project) or [""])[0], key=f"url_{project}", placeholder="https://shop.example.com",
                            help="The site under test.")
        task = st.text_area("Task", height=90, key=f"task_{project}", placeholder="Test the search feature",
                            help="What should be tested?")
        expected = st.text_area("Expected behaviour", height=90, key=f"expected_{project}",
                                placeholder="A query with no match shows 'Your search returned no results.'",
                                help="What should happen? Optional, but test cases may quote it as their expected result.")
        mode_choice = st.radio(
            "Test scope",
            ["Main mode (core flows only)", "Thorough mode (--thorough: full suite + accessibility & minor UI)"],
            index=0,
            horizontal=True,
            key=f"scope_{project}",
            help="Main mode focuses only on the main functional and negative user flows. Thorough mode adds accessibility, keyboard, boundary and minor UI checks.",
        )
        thorough = mode_choice.startswith("Thorough")
        with st.expander("Options"):
            execute = st.checkbox("Run the approved cases in a browser", value=True,
                                  help="Off: stop after the cases are written (no report).")
            probe = st.checkbox(f"{CHECK_SITE} first (read-only page visits)", value=True)
            judge = st.checkbox("AI judge reviews the cases", value=True)
            allow_host = st.checkbox("Allow this site's host for the browser run", value=False,
                                     help="Hosts other than localhost are refused unless allowed here or in testgen.yaml. "
                                          "Clicks such as 'place order' and data writes stay blocked.")
        go = st.form_submit_button("Start testing", type="primary", disabled=bool(running))
    if running:
        st.info("A run for this project is in progress; wait for it or stop it below.")
    if go:
        try:
            meta = start_job(project, url, task, expected, execute=execute, probe=probe, judge=judge, allow_host=allow_host,
                             thorough=thorough)
        except ValueError as exc:
            st.error(str(exc))
        else:
            st.session_state["select_run"] = meta["run_id"]
            st.rerun()

    jobs = [m for m in jobs if m.get("kind") != "catalogue"]
    if jobs:
        st.subheader("Runs started from this page")
        latest = jobs[0]
        live_job_panel(Path(latest["stem"]).name, "projects")
        if len(jobs) > 1:
            st.dataframe(pd.DataFrame([{"Run": m["run_id"], "Task": m["task"][:80], "Status": job_status(m),
                                        "Started": datetime.fromtimestamp(m["started"])} for m in jobs[1:]]),
                         hide_index=True, width="stretch",
                         column_config={"Started": st.column_config.DatetimeColumn(format="YYYY-MM-DD HH:mm")})

    runs = run_dirs(project)
    if runs:
        st.subheader("All runs")
        table = []
        for r in runs:
            s = run_summary(r)
            c = s["counts"]
            table.append({"Run": s["run"], "Task": s["task"][:90], "Stages": " → ".join(s["stages"]) or "—", "Cases": s["cases"],
                          "Approved": s["approved"],
                          "Pass": c.get("pass", 0) if s["executed"] else None,
                          "Fail": (c.get("fail_app_bug", 0) + c.get("fail_test_defect", 0) + c.get("fail_needs_review", 0)) if s["executed"] else None,
                          "Blocked": c.get("blocked", 0) if s["executed"] else None, "Modified": s["modified"]})
        st.dataframe(pd.DataFrame(table), hide_index=True, width="stretch",
                     column_config={"Modified": st.column_config.DatetimeColumn(format="YYYY-MM-DD HH:mm")})


def live_job_panel(stem_name: str, where: str) -> None:
    """The progress of one job (`<project>__<run_id>[__exec]`); re-reads every 3 s while it runs, and reloads the page once when it ends."""
    meta = read_json(JOBS / f"{stem_name}.json")
    if not meta:
        return
    active = job_status(meta) == "running"

    @st.fragment(run_every=3 if active else None)
    def panel() -> None:
        render_job(meta, where)
        if active and job_status(meta) != "running":
            st.rerun()  # the run just ended: refresh the run lists and the other views

    panel()


def _safe_artifact(run_dir: Optional[Path], rel_path: Optional[str]) -> Optional[Path]:
    if not run_dir or not rel_path:
        return None
    p = (run_dir / rel_path).resolve()
    if p.is_relative_to(run_dir.resolve()) and p.is_file():
        return p
    return None


def _render_screenshots(run_dir: Optional[Path], exec_row: Optional[Dict[str, Any]], cid: str) -> None:
    if not run_dir or not exec_row:
        return
    ev = exec_row.get("evidence") or {}
    step_shots = ev.get("step_screenshots") or {}
    rendered_steps = []
    for sk in sorted(step_shots, key=lambda x: int(x) if str(x).isdigit() else 9999):
        p = _safe_artifact(run_dir, step_shots[sk])
        if p is not None:
            rendered_steps.append((sk, p))
    if rendered_steps:
        st.markdown("**Step screenshots**")
        cols = st.columns(min(3, len(rendered_steps)))
        for idx, (sk, p) in enumerate(rendered_steps):
            cols[idx % len(cols)].image(str(p), caption=f"{cid} · Step {sk}", width="stretch")
    final_shot = _safe_artifact(run_dir, ev.get("screenshot"))
    if final_shot is not None and not rendered_steps:
        st.image(str(final_shot), caption=f"{cid} at the end of the run")


def render_case(c: Dict[str, Any], v: Optional[Dict[str, Any]] = None, links: Optional[List[str]] = None,
                run_dir: Optional[Path] = None) -> None:
    """One case: status, question, preconditions, steps, expected results, the judge's and the gates' findings, the result."""
    status = (c.get("review") or {}).get("status", "?")
    user = ((c.get("review") or {}).get("user_decision") or {}).get("decision")
    st.markdown(f":{REVIEW_COLOURS.get(status, 'gray')}[{status}]" + (" (your decision)" if user else "")
                + f" · {c.get('type')} · {c.get('priority')} priority"
                + (" · writes data" if c.get("writes_data") else "") + ("" if c.get("automatable", True) else " · manual only")
                + (f" · covers {', '.join(links)}" if links else ""))
    if c.get("needs_clarification"):
        st.warning(c["needs_clarification"])
    for label, key in (("Preconditions", "preconditions"), ("State needed", "state_requirements")):
        if c.get(key):
            st.markdown(f"**{label}:** " + "; ".join(c[key]))
    if c.get("steps"):
        st.markdown("**Steps**")
        st.dataframe(pd.DataFrame([{"#": i, "Action": s.get("action"), "Target": s.get("locator") or s.get("target") or "",
                                    "URL": s.get("url") or "", "Data": s.get("data") or "", "Note": s.get("note") or ""}
                                   for i, s in enumerate(c["steps"], 1)]), hide_index=True, width="stretch")
    if c.get("assertions"):
        st.markdown("**Expected results**")
        st.dataframe(pd.DataFrame([{"ID": a.get("id"), "Expected": a.get("says") or a.get("expected"), "Check": a.get("kind"),
                                    "Source": a.get("source"), "Reference": a.get("ref") or ""} for a in c["assertions"]]),
                     hide_index=True, width="stretch")
    rv = c.get("review") or {}
    judge = rv.get("judge") or {}
    problems = [*(judge.get("problems") or []), *(f"{g.get('code')}: {g.get('detail')}" for g in rv.get("gate_problems") or [])]
    if judge:
        st.caption(f"Judge: {judge.get('verdict')} · relevance {judge.get('relevance')}/5 · follows source "
                   f"{judge.get('assertions_follow_source')}/5 · clarity {judge.get('clarity')}/5 · testability {judge.get('testability')}/5")
    for p in problems:
        st.markdown(f"- :orange[{p}]")
    if v:
        label, colour = VERDICTS.get(v.get("verdict"), (v.get("verdict"), "gray"))
        st.markdown(f"**Result:** :{colour}[{label}]" + (f" — {v['reason']}" if v.get("reason") else ""))
        _render_screenshots(run_dir, v, str(c.get("id") or ""))


# ----------------------------------------------------------------------------------------------------------------------
# view 2: cases
# ----------------------------------------------------------------------------------------------------------------------
def view_cases(ctx: Dict[str, Any]) -> None:
    d = ctx["run"]
    if not d:
        st.info("No run yet. Start one in the Projects view.")
        return
    cs = read_json(d / "cases.json")
    if not cs:
        st.subheader("Cases")
        st.warning(f"Run `{d.name}` has no cases yet. Stages done: {', '.join(stages_done(d)) or 'none'}.")
        return
    ex = read_json(d / "execution.json") or {}
    verdicts = {c["id"]: c for c in ex.get("cases") or []}
    cases = cs.get("cases") or []

    st.subheader("Cases")
    st.caption(f"Run `{d.name}` · {cs.get('base_url') or ''}")
    st.markdown("**Task:** " + ((cs.get("task") or "").replace("\n\n", "\n\n> ") if cs.get("task") else "—"))
    status_of = lambda c: (c.get("review") or {}).get("status", "?")
    m = st.columns(4)
    m[0].metric("Cases", len(cases))
    m[1].metric("Approved", sum(status_of(c) == "approved" for c in cases))
    m[2].metric("Need revision", sum(status_of(c) == "revise" for c in cases))
    m[3].metric("Rejected", sum(status_of(c).startswith("reject") for c in cases))

    f1, f2 = st.columns(2)
    statuses = sorted({status_of(c) for c in cases})
    types = sorted({c.get("type", "") for c in cases})
    pick_status = f1.multiselect("Review status", statuses, default=statuses)
    pick_type = f2.multiselect("Type", types, default=types)
    shown = [c for c in cases if status_of(c) in pick_status and c.get("type", "") in pick_type]

    st.dataframe(pd.DataFrame([{"ID": c["id"], "Title": c["title"], "Type": c.get("type"), "Priority": c.get("priority"),
                                "Review": status_of(c), "Requirements": ", ".join(c.get("requirement_ids") or []),
                                "Result": VERDICTS.get((verdicts.get(c["id"]) or {}).get("verdict"), ("—",))[0]} for c in shown]),
                 hide_index=True, width="stretch")

    for c in shown:
        with st.expander(f"{c['id']} · {c['title']}"):
            render_case(c, verdicts.get(c["id"]), run_dir=d)

    if cs.get("not_covered"):
        with st.expander(f"Requirements without a case ({len(cs['not_covered'])})"):
            st.dataframe(pd.DataFrame(cs["not_covered"]), hide_index=True, width="stretch")
    if (d / "cases.md").exists():
        st.download_button("Download cases.md", (d / "cases.md").read_bytes(), file_name=f"{d.name}-cases.md")


# ----------------------------------------------------------------------------------------------------------------------
# view 3: report
# ----------------------------------------------------------------------------------------------------------------------
def view_report(ctx: Dict[str, Any]) -> None:
    d = ctx["run"]
    if not d:
        st.info("No run yet. Start one in the Projects view.")
        return
    ex = read_json(d / "execution.json")
    st.subheader("Report")
    st.caption(f"Run `{d.name}`")
    if not ex:
        st.warning("This run has no execution result yet (the browser stage has not run). "
                   f"Stages done: {', '.join(stages_done(d)) or 'none'}.")
        return
    counts = (ex.get("summary") or {}).get("counts") or {}
    cols = st.columns(len(VERDICTS) + 1)
    cols[0].metric("Total", (ex.get("summary") or {}).get("total", 0))
    for col, (key, (label, _)) in zip(cols[1:], VERDICTS.items()):
        col.metric(label, counts.get(key, 0))
    rt = ex.get("runner") or {}
    st.caption(f"Site {ex.get('base_url')} · Playwright {rt.get('playwright')} · {rt.get('duration_s')} s"
               + (" · timed out" if rt.get("timed_out") else ""))

    results = ex.get("cases") or []
    st.dataframe(pd.DataFrame([{"Case": c["id"], "Result": VERDICTS.get(c["verdict"], (c["verdict"],))[0], "Title": c["title"],
                                "Why": c.get("reason") or ""} for c in results]), hide_index=True, width="stretch")

    with_evidence = [c for c in results if c["verdict"] != "skipped" and (
        c["verdict"] != "pass" or (c.get("evidence") or {}).get("screenshot") or (c.get("evidence") or {}).get("step_screenshots")
    )]
    if with_evidence:
        st.markdown("**Case details & screenshots**")
    for c in with_evidence:
        label, colour = VERDICTS.get(c["verdict"], (c["verdict"], "gray"))
        with st.expander(f"{c['id']} · {c['title']} ({label})"):
            st.markdown(f":{colour}[{label}] — {c.get('reason') or ''}")
            if c.get("failed_step"):
                st.markdown("**Failed step**")
                st.json(c["failed_step"], expanded=False)
            for fa in c.get("failed_asserts") or []:
                st.markdown(f"- :red[{fa if isinstance(fa, str) else json.dumps(fa, ensure_ascii=False)}]")
            for h in c.get("hints") or []:
                st.markdown(f"- {h}")
            _render_screenshots(d, c, str(c.get("id") or ""))

    st.divider()
    report = d / "report.md"
    if report.exists():
        with st.expander("Full report (report.md)"):
            st.markdown(report.read_text(encoding="utf-8"))
        b1, b2 = st.columns(2)
        b1.download_button("Download report.md", report.read_bytes(), file_name=f"{d.name}-report.md", width="stretch")
        b2.download_button("Download execution.json", (d / "execution.json").read_bytes(), file_name=f"{d.name}-execution.json",
                           width="stretch")


# ----------------------------------------------------------------------------------------------------------------------
# view: catalogue (one page / functionality against the QA catalogues + its live behaviour; approve; run the approved)
# ----------------------------------------------------------------------------------------------------------------------
CATALOGUE_STAGES = [BROWSE, RULES, ELEMENTS, CHECK_SITE, WRITE]
STAGE_FILES[WRITE] = "cases.json"
STAGE_FILES[RERUN] = "previous.json"  # a retest: the saved approved cases run again first
# Status of a case before your decision, catalogue mode (code gates only, no AI judge).
CHECK_LABELS = {"not_judged": "passed the checks", "rejected_by_checks": "failed the checks",
                "needs_clarification": "open question", "approved": "approved"}


def _spawn(stem: Path, cmd: List[str], meta: Dict[str, Any]) -> Dict[str, Any]:
    """Start `cmd` in the background like `start_job` (log, exit-code file, job json)."""
    JOBS.mkdir(parents=True, exist_ok=True)
    for suffix in (".exit", ".log"):
        stem.with_suffix(suffix).unlink(missing_ok=True)
    env = {**os.environ, "NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "160", "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
    with open(stem.with_suffix(".log"), "wb") as log:
        proc = subprocess.Popen(["bash", "-c", '"$@"; echo $? > "$0"', str(stem.with_suffix(".exit")), *cmd], cwd=ROOT, env=env,
                                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    meta = {**meta, "pid": proc.pid, "started": time.time(), "stem": str(stem)}
    stem.with_suffix(".json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    _procs()[stem.name] = proc
    return meta


def start_catalogue_job(project: str, site: str, area: str, page: str, items: List[str], *, catalogues: List[str],
                        allow_host: bool, allow_writes: bool, with_login: bool, retest: bool = False,
                        fresh: bool = False) -> Dict[str, Any]:
    from src.qa_gen.agentic import catalogue as cat
    from src.qa_gen.agentic.pipeline import check_url

    site = check_url(site)
    area_obj = cat.load_areas()[area]
    url = cat.page_url(site, area_obj, page)  # refuses an area without a default page and no page given
    run_id = cat.new_run_id(area)
    cmd = [sys.executable, str(ROOT / "qa_kb.py"), "testgen-catalogue", f"--area={area}", f"--url={site}", f"--project={project}",
           f"--run-id={run_id}"]
    if page.strip():
        cmd.append(f"--page={page.strip()}")
    if items:
        cmd.append(f"--items={','.join(items)}")
    cmd += [f"--catalogue={c}" for c in catalogues]
    if allow_host:
        cmd.append(f"--allow-host={urlsplit(url).hostname}")
    if allow_writes:
        cmd.append("--allow-writes")
    if with_login:
        cmd.append("--with-login")
    if fresh:
        cmd.append("--fresh")
    stages = ([RERUN] if retest and not fresh else []) + list(CATALOGUE_STAGES)
    return _spawn(JOBS / f"{project}__{run_id}", cmd, {
        "project": project, "run_id": run_id, "url": url, "task": f"Catalogue: {area_obj.label} ({url})", "expected": "",
        "execute": False, "probe": True, "judge": False, "stages": stages, "kind": "catalogue", "allow_host": allow_host})


def start_execute_job(project: str, run_dir: Path, *, allow_host: bool, auth: str = "") -> Dict[str, Any]:
    cs = read_json(run_dir / "cases.json") or {}
    host = urlsplit(cs.get("base_url") or "").hostname
    cmd = [sys.executable, str(ROOT / "qa_kb.py"), "testgen-execute", f"--run={run_dir}", f"--project={project}"]
    if allow_host and host:
        cmd.append(f"--allow-host={host}")
    if auth.strip():
        cmd.append(f"--auth={auth.strip()}")
    return _spawn(JOBS / f"{project}__{run_dir.name}__exec", cmd, {
        "project": project, "run_id": run_dir.name, "url": cs.get("base_url") or "", "task": f"Run the approved cases of {run_dir.name}",
        "expected": "", "execute": True, "probe": False, "judge": False, "stages": [RUN], "kind": "execute"})


def _job_running(project: str) -> bool:
    return any(job_status(m) == "running" for m in jobs_for(project))


def catalogue_runs(project: str) -> List[Path]:
    return [d for d in run_dirs(project) if (d / "catalogue.json").exists()]


def view_catalogue(ctx: Dict[str, Any]) -> None:
    from src.qa_gen.agentic import catalogue as cat
    from src.qa_gen.agentic import retest

    project = ctx["project"]
    try:
        areas = cat.load_areas()
        known = cat.available_catalogues()
    except Exception as exc:
        st.error(f"The catalogues could not be read (catalogues/*.yaml): {exc}")
        return
    st.subheader(f"Test a page against the QA catalogue · {project}")
    st.caption("Pick a page or functionality. The cases come from three sources: the general catalogue checks you tick below, "
               "what the live page does (explored read-only with Playwright MCP), and the store's code in the knowledge base. "
               "Then you approve or reject each case, and only the approved ones run.")

    # ---- 1. what to test ---------------------------------------------------------------------------------------------
    c1, c2 = st.columns([2, 1])
    site = c1.text_input("Site URL", value=(project_sites().get(project) or [""])[0], key=f"cat_site_{project}",
                         placeholder="https://shop.example.com")
    area = c2.selectbox("Page / functionality", list(areas), format_func=lambda a: areas[a].label, key=f"cat_area_{project}")
    a = areas[area]
    page = st.text_input("Page path or URL", value=a.path or "", key=f"cat_page_{project}_{area}",
                         help="Relative to the site, or a full URL. Category, product and CMS pages need one (there is no default).",
                         placeholder="/some-category.html" if not a.path else "")
    o1, o3 = st.columns(2)
    catalogues = o1.multiselect("Catalogues", known, default=[c for c in cat.DEFAULT_CATALOGUES if c in known], key=f"cat_cats_{project}")
    allow_writes = o3.checkbox("Test environment: allow rows that write data", value=False, key=f"cat_writes_{project}",
                               help="Adds rows that need items in the cart, a coupon ... Never tick this for a live shop. "
                                    "The page exploration stays read-only either way.")
    with_login = o3.checkbox("I have a login profile for the run", value=False, key=f"cat_login_{project}",
                             help="Adds rows that need a logged-in customer (run them with a login profile).")

    # ---- the page's saved cases (a retest) ----------------------------------------------------------------------------
    rel_page = page if page.strip() != (a.path or "") else ""
    try:
        page_now = cat.page_url(site, a, rel_page) if site.strip() else ""
    except Exception:  # noqa: BLE001 - no page yet (category / product / CMS need one)
        page_now = ""
    suite = retest.load_suite(project, area, page_now, OUT) if page_now else None
    suite = suite if retest.suite_cases(suite) else None
    fresh = False
    if suite:
        ok, no = retest.suite_cases(suite, "approved"), retest.suite_cases(suite, "rejected")
        st.info(f"**This page was tested before.** Saved: {len(ok)} approved case(s), which run again automatically, and "
                f"{len(no)} rejected case(s), which never run. New cases are generated only for what changed: behaviour of "
                "the live page that is new or different, code changed since then that reaches this page, and the checks "
                "ticked below (checks you already decided on are not ticked).")
        with st.expander(f"Saved cases for this page ({len(ok) + len(no)})"):
            st.dataframe(pd.DataFrame([{"Decision": c["decision"], "ID": c["id"], "Title": c.get("title"),
                                        "Covers": ", ".join(c.get("covers") or []), "From run": c["run"]}
                                       for c in ok + no]), hide_index=True, width="stretch")
        fresh = st.checkbox("Start over: ignore the saved cases", value=False, key=f"cat_fresh_{project}_{area}",
                            help="Generate for every ticked check and every behaviour of the page; the saved cases do not run.")
    handled = retest.handled_items(suite) if suite and not fresh else {}

    # ---- 2. which catalogue rows -------------------------------------------------------------------------------------
    try:
        sel = cat.select_items(area, catalogues=catalogues or list(cat.DEFAULT_CATALOGUES), allow_writes=allow_writes,
                               have=cat.run_has(allow_writes=allow_writes, auth=with_login), exclude=handled)
    except ValueError as exc:
        st.error(str(exc))
        return
    chosen = {it.id for it in sel["chosen"]}
    st.markdown(f"**Catalogue checks for {a.label}:** {len(sel['usable'])} can be generated here, "
                f"{len(sel['skipped'])} cannot (listed below). The recommended ones are ticked; tick as many as you want.")
    table = pd.DataFrame([{"Use": it.id in chosen, "ID": it.id, "Check": it.name, "Pass when": it.pass_,
                           "Priority": it.priority, "Only if present": it.conditional,
                           "Scope": "this page" if "any" not in it.areas else "any page",
                           **({"Saved": handled.get(it.id, "")} if handled else {})} for it in sel["usable"]])
    edited = st.data_editor(table, hide_index=True, width="stretch",
                            key=f"cat_rows_{project}_{area}_{allow_writes}_{with_login}_{bool(handled)}",
                            disabled=["ID", "Check", "Pass when", "Priority", "Only if present", "Scope", "Saved"],
                            column_config={"Use": st.column_config.CheckboxColumn(width="small")}) if len(table) else table
    picked = list(edited.loc[edited["Use"], "ID"]) if len(edited) else []
    if sel["skipped"]:
        with st.expander(f"Checks that cannot be generated here ({len(sel['skipped'])})"):
            st.dataframe(pd.DataFrame([{"ID": s["id"], "Check": s["name"], "Why not": s["reason"]} for s in sel["skipped"]]),
                         hide_index=True, width="stretch")
    busy = _job_running(project)
    if len(picked) > cat.LARGE_PICK:
        st.info(f"{len(picked)} checks ticked: each becomes a requirement, so writing the test cases will take longer.")
    go = st.button("Retest the page" if suite and not fresh else "Generate test cases", type="primary",
                   disabled=busy,
                   key=f"cat_go_{project}")
    if busy:
        st.info("A run for this project is in progress; wait for it or stop it below.")
    if go:
        try:
            meta = start_catalogue_job(project, site, area, rel_page, picked, catalogues=catalogues, allow_host=True,
                                       allow_writes=allow_writes, with_login=with_login, retest=bool(suite), fresh=fresh)
        except (ValueError, KeyError) as exc:
            st.error(str(exc))
        else:
            st.session_state["select_run"] = meta["run_id"]
            st.session_state[f"cat_review_{project}"] = meta["run_id"]
            st.rerun()

    jobs = [m for m in jobs_for(project) if m.get("kind") in ("catalogue", "execute")]
    if jobs:
        st.markdown("**Latest catalogue job**")
        live_job_panel(Path(jobs[0]["stem"]).name, "catalogue")

    # ---- 3. approve / reject, then run -------------------------------------------------------------------------------
    st.divider()
    runs = catalogue_runs(project)
    if not runs:
        st.caption("No catalogue run yet.")
        return
    names = [r.name for r in runs]
    key = f"cat_review_{project}"
    if st.session_state.get(key) not in names:
        st.session_state[key] = names[0]
    run_name = st.selectbox("Review the cases of", names, key=key)
    review_run(project, OUT / project / run_name, busy)


def review_run(project: str, d: Path, busy: bool) -> None:
    from src.qa_gen.agentic.user_review import apply_decisions

    meta = read_json(d / "catalogue.json") or {}
    cs = read_json(d / "cases.json")
    again = meta.get("mode") == "retest"
    st.caption(f"{(meta.get('area') or {}).get('label', '')} · {meta.get('url', '')} · "
               f"{len(meta.get('items') or [])} catalogue check(s), {len(meta.get('behaviours') or [])} behaviour(s) "
               + ("new or changed on the live page" if again else "seen on the live page")
               + (f", {len(meta.get('code_changes') or [])} code change(s)" if again else ""))
    if again:
        previous_section(project, d, meta)
        changes_section(meta)
    if meta.get("nothing_new"):
        st.success("Nothing changed on this page since the saved cases, so no new case was generated.")
        return
    if again:
        st.markdown("#### New test cases (for what changed)")
    if meta.get("behaviours"):
        with st.expander(f"Behaviours {'new or changed' if again else 'seen'} on the live page ({len(meta['behaviours'])})"):
            st.dataframe(pd.DataFrame([{"ID": b["id"], "Element": b.get("element"), "Action": b.get("action"), "Result": b.get("result"),
                                        "Kind": b.get("kind")} for b in meta["behaviours"]]), hide_index=True, width="stretch")
    ex_info = meta.get("exploration") or {}
    if ex_info.get("outline") or ex_info.get("features"):
        missed = [f"{x['id']} {x['name']}" for x in ex_info.get("outline") or [] if not x.get("looked_at")]
        with st.expander(f"Page sections and features the browse checked"
                         + (f" ({len(missed)} section(s) not looked at)" if missed else "")):
            if ex_info.get("outline"):
                st.dataframe(pd.DataFrame([{"Section": f"{x['id']} {x['name']}", "Looked at": "yes" if x.get("looked_at") else "no",
                                            "Shows": ", ".join(x.get("names") or [])[:200]} for x in ex_info["outline"]]),
                             hide_index=True, width="stretch")
            if ex_info.get("features"):
                st.dataframe(pd.DataFrame([{"Check": f["id"], "Feature": f.get("name"), "On the page": "yes" if f.get("present") else "no",
                                            "Evidence": f.get("element") or f.get("note")} for f in ex_info["features"]]),
                             hide_index=True, width="stretch")
            if ex_info.get("features_not_answered"):
                st.caption("Not answered by the browse: " + ", ".join(ex_info["features_not_answered"]))
    if ex_info and not meta.get("behaviours"):
        st.warning(f"\"{BROWSE}\" recorded no behaviour: {ex_info.get('error') or ex_info.get('stop_reason') or 'no reason given'}")
    if not cs:
        st.info("No cases yet: the run is still going, or it stopped before the design stage (see the job log above).")
        return
    links = (meta.get("links") or {}).get("by_case") or {}
    cases = cs.get("cases") or []
    ex = read_json(d / "execution.json") or {}
    verdicts = {c["id"]: c for c in ex.get("cases") or []}
    rows, differs = [], {}
    for c in cases:
        rv = c.get("review") or {}
        auto = rv.get("auto_status", rv.get("status"))
        live = [w["detail"] for w in rv.get("gate_warnings") or [] if w.get("code") == "live_page_differs"]
        if live:
            differs[c["id"]] = live
        rows.append({"Approve": rv.get("status") == "approved", "ID": c["id"], "Title": c["title"], "Type": c.get("type"),
                     "Covers": ", ".join(links.get(c["id"]) or []),
                     "Checks": CHECK_LABELS.get(auto, auto) + (" · expected to fail: the live page differs" if live else ""),
                     "Your decision": (rv.get("user_decision") or {}).get("decision") or "—",
                     "Result": VERDICTS.get((verdicts.get(c["id"]) or {}).get("verdict"), ("—",))[0]})
    m = st.columns(4)
    m[0].metric("Cases", len(cases))
    m[1].metric("Approved", sum(r["Approve"] for r in rows))
    m[2].metric("Passed the checks", sum(r["Checks"].startswith(("passed the checks", "approved")) for r in rows))
    m[3].metric("Decided by you", sum(r["Your decision"] != "—" for r in rows))
    st.markdown("**Tick the cases to run, then save.** Unticked cases are saved as rejected by you. Cases the code checks "
                "rejected, or with an open question, cannot be approved (the reason is shown when you save).")
    edited = st.data_editor(pd.DataFrame(rows), hide_index=True, width="stretch", key=f"rev_{d.name}_{d.stat().st_mtime_ns}",
                            disabled=["ID", "Title", "Type", "Covers", "Checks", "Your decision", "Result"],
                            column_config={"Approve": st.column_config.CheckboxColumn(width="small")})
    if differs:
        with st.expander(f"{len(differs)} case(s) the live page already contradicts: they will fail if run"):
            st.caption("The browse saw the page do something else. Approve one if the check is right: its failure then "
                       "reports a defect of the site.")
            for cid, ds in differs.items():
                for x in ds:
                    st.markdown(f"- **{cid}**: {x}")
    b1, b2, b3 = st.columns(3)
    if b1.button("Save decisions", type="primary", key=f"save_{d.name}", width="stretch"):
        want = {r["ID"]: ("approve" if r["Approve"] else "reject") for r in edited.to_dict("records")}
        out = apply_decisions(d, want, note="ui")
        for cid, why in out["refused"].items():
            st.warning(f"{cid} not approved: {why}")
        st.success(f"Saved: {len(out['changed'])} case(s) changed."
                   + (f" This page now has {out['suite']['approved']} approved case(s), run again on every retest, and "
                      f"{out['suite']['rejected']} rejected (never run)." if out.get("suite") else ""))
        if not out["refused"]:
            st.rerun()
    if b2.button("Clear my decisions", key=f"reset_{d.name}", width="stretch",
                 help="Forget your decisions: every case goes back to the status the code checks gave it."):
        apply_decisions(d, {c["id"]: "reset" for c in cases})
        st.rerun()
    n_ok = sum(1 for c in (read_json(d / "cases.json") or {}).get("cases") or [] if (c.get("review") or {}).get("status") == "approved")
    if b3.button(f"Run the {n_ok} approved case(s)", key=f"run_{d.name}", width="stretch", disabled=busy or not n_ok,
                 help="Runs them in a browser through Playwright MCP (testgen-execute); results appear in the Report tab."):
        # The site the user typed for this run is allowed; writes and clicks such as 'place order' stay blocked.
        start_execute_job(project, d, allow_host=True)
        st.session_state["select_run"] = d.name
        st.rerun()
    for c in cases:
        with st.expander(f"{c['id']} · {c['title']}"):
            render_case(c, verdicts.get(c["id"]), links.get(c["id"]), run_dir=d)
    if meta.get("links", {}).get("not_kept"):
        st.caption("Catalogue checks / behaviours no requirement kept: " + ", ".join(meta["links"]["not_kept"]))


def previous_section(project: str, d: Path, meta: Dict[str, Any]) -> None:
    """A retest: the approved cases saved for the page, run again automatically, with their results."""
    st.markdown("#### Previously approved cases (run automatically)")
    prev = read_json(d / "previous.json")
    if not prev:
        st.info("The saved approved cases run first; their results appear here when they finish.")
        return
    rows, details = [], []
    for src in prev.get("sources") or []:
        sd = Path(src["dir"])
        cases = {c["id"]: c for c in (read_json(sd / "cases.json") or {}).get("cases") or []}
        ex = {c["id"]: c for c in (read_json(sd / "execution.json") or {}).get("cases") or []}
        links = ((read_json(OUT / project / src["run"] / "catalogue.json") or {}).get("links") or {}).get("by_case") or {}
        if src.get("error"):
            st.warning(f"{src['run']}: {src['error']}")
        for cid in src.get("cases") or []:
            c, v = cases.get(cid) or {"id": cid, "title": "?"}, ex.get(cid) or {}
            rows.append({"From run": src["run"], "ID": cid, "Title": c.get("title"), "Covers": ", ".join(links.get(cid) or []),
                         "Result": VERDICTS.get(v.get("verdict"), ("—",))[0], "Reason": v.get("reason") or ""})
            details.append((src["run"], c, v or None, links.get(cid)))
        for lo in src.get("left_out") or []:
            rows.append({"From run": src["run"], "ID": lo["id"], "Title": "", "Covers": "", "Result": "not run", "Reason": lo["why"]})
    counts = prev.get("counts") or {}
    m = st.columns(4)
    m[0].metric("Ran again", prev.get("cases", 0))
    m[1].metric("Passed", counts.get("pass", 0))
    m[2].metric("Failed", sum(v for k, v in counts.items() if k.startswith("fail")))
    m[3].metric("Rejected, not run", prev.get("rejected_not_run", 0))
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    for run, c, v, ln in details:
        with st.expander(f"{run} · {c.get('id')} · {c.get('title')}"):
            render_case(c, v, ln, run_dir=OUT / project / run)


def changes_section(meta: Dict[str, Any]) -> None:
    """A retest: what the run found new since the saved cases (only that is designed into new cases)."""
    diff = meta.get("behaviour_diff") or {}
    changes = meta.get("code_changes") or []
    cd = meta.get("code_diff") or {}
    with st.expander(f"What changed since the saved cases: {len(diff.get('new') or [])} new and {len(diff.get('changed') or [])} "
                     f"changed behaviour(s), {len(changes)} code change(s), {len(meta.get('items') or [])} check(s) not decided before"):
        seen = {b["id"]: b for b in meta.get("behaviours_seen") or []}
        if diff.get("new"):
            st.markdown("**New on the live page**")
            st.dataframe(pd.DataFrame([{"ID": i, "Behaviour": (seen.get(i) or {}).get("text")} for i in diff["new"]]),
                         hide_index=True, width="stretch")
        if diff.get("changed"):
            st.markdown("**Changed on the live page**")
            st.dataframe(pd.DataFrame([{"ID": c["id"], "Now": (seen.get(c["id"]) or {}).get("text"), "Before": c.get("before")}
                                       for c in diff["changed"]]), hide_index=True, width="stretch")
        if diff.get("same"):
            st.caption(f"{len(diff['same'])} behaviour(s) unchanged: covered by the saved cases, no new case.")
        if changes:
            st.markdown("**Code changed (reaching this page)**")
            st.dataframe(pd.DataFrame([{"ID": c["id"], "Change": c.get("text"), "Code": ", ".join(c.get("code") or [])}
                                       for c in changes]), hide_index=True, width="stretch")
        if cd.get("error") or cd.get("note"):
            st.caption(f"Code: {cd.get('error') or cd.get('note')} ({str(cd.get('from') or '')[:10]} → {str(cd.get('to') or '')[:10]})")


# ----------------------------------------------------------------------------------------------------------------------
ctx = sidebar()
tab_projects, tab_catalogue, tab_cases, tab_report = st.tabs(["Projects", "Catalogue", "Cases", "Report"])
with tab_projects:
    view_projects(ctx)
with tab_catalogue:
    view_catalogue(ctx)
with tab_cases:
    view_cases(ctx)
with tab_report:
    view_report(ctx)
