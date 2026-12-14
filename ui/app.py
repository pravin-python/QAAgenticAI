"""Disposable Streamlit UI around the agentic test-generation pipeline (`qa_kb.py testgen`).

Three views: Projects (pick a project, start a run), Cases (what the designer + judge wrote), Report (what the browser run found).
It adds no logic of its own: a run is the same `qa_kb.py testgen` command, started as a background process, and every view
only reads the files that command leaves in `testgen_output/<project>/<run_id>/`. Delete the `ui/` folder to remove it.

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
STAGES = [  # (label, file the stage leaves in the run folder)
    ("Context", "requirements.json"),
    ("Explore", "ui_map.json"),
    ("Live probe", "live_probe.json"),
    ("Design + judge", "cases.json"),
    ("Execute", "execution.json"),
]
VERDICTS = {  # execution.json verdict -> (label, streamlit colour)
    "pass": ("PASS", "green"),
    "fail_app_bug": ("FAIL · app bug", "red"),
    "fail_test_defect": ("FAIL · test defect", "orange"),
    "fail_needs_review": ("FAIL · needs review", "orange"),
    "blocked": ("BLOCKED", "violet"),
    "skipped": ("SKIPPED", "gray"),
}
REVIEW_COLOURS = {"approved": "green", "revise": "orange", "rejected_by_checks": "red", "rejected": "red"}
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


def start_job(project: str, url: str, task: str, expected: str, *, execute: bool, probe: bool, judge: bool, allow_host: bool) -> Dict[str, Any]:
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
            "started": time.time(), "execute": execute, "probe": probe, "judge": judge, "stem": str(stem)}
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
    m = re.search(r"Not executed: (.+?)\. Test cases:", text) or re.search(r"Stopped after the (\w+) stage: (.+?)\. No test cases", text)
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


def render_job(meta: Dict[str, Any]) -> None:
    status = job_status(meta)
    d = OUT / meta["project"] / meta["run_id"]
    done = stages_done(d) if d.is_dir() else []
    wanted = [(l, f) for l, f in STAGES if (l != "Execute" or meta["execute"]) and (l != "Live probe" or meta["probe"])]
    left = st.columns(len(wanted))
    current_marked = False
    probe_failed = probe_error(d) if d.is_dir() else ""
    for col, (label, _) in zip(left, wanted):
        if label in done:
            col.markdown(f"✅ **{label}**")
        elif label == "Live probe" and probe_failed:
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
        st.warning(f"The live probe could not check the site, so the cases are designed from the code only: elements that are "
                   f"hidden on load or shown by script may be missing. Reason: {probe_failed}.{hint}")
    if status == "incomplete":
        reason = stop_reason(meta)
        has_cases = (OUT / meta["project"] / meta["run_id"] / "cases.json").exists()
        st.warning(f"The browser run did not happen: {reason}. "
                   + ("The cases the designer wrote are in the Cases tab, with the reason each one was not approved."
                      if has_cases else "No test cases were written. Starting the run again often helps; the log below shows the stage that failed."))
    st.code(log_tail(meta) or "(no output yet)", language=None, height=260)
    if status == "running" and st.button("Stop this run", key=f"stop_{meta['run_id']}"):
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
        with st.expander("Options"):
            execute = st.checkbox("Run the approved cases in a browser", value=True,
                                  help="Off: stop after the cases are written (no report).")
            probe = st.checkbox("Check the UI map on the live site first (read-only page visits)", value=True)
            judge = st.checkbox("AI judge reviews the cases", value=True)
            allow_host = st.checkbox("Allow this site's host for the browser run", value=False,
                                     help="Hosts other than localhost are refused unless allowed here or in testgen.yaml. "
                                          "Clicks such as 'place order' and data writes stay blocked.")
        go = st.form_submit_button("Start testing", type="primary", disabled=bool(running))
    if running:
        st.info("A run for this project is in progress; wait for it or stop it below.")
    if go:
        try:
            meta = start_job(project, url, task, expected, execute=execute, probe=probe, judge=judge, allow_host=allow_host)
        except ValueError as exc:
            st.error(str(exc))
        else:
            st.session_state["select_run"] = meta["run_id"]
            st.rerun()

    if jobs:
        st.subheader("Runs started from this page")
        latest = jobs[0]
        live_job_panel(latest["project"], latest["run_id"])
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


def live_job_panel(project: str, run_id: str) -> None:
    """The progress of one run; re-reads every 3 s while it runs, and reloads the page once when it ends."""
    meta = read_json(JOBS / f"{project}__{run_id}.json")
    if not meta:
        return
    active = job_status(meta) == "running"

    @st.fragment(run_every=3 if active else None)
    def panel() -> None:
        render_job(meta)
        if active and job_status(meta) != "running":
            st.rerun()  # the run just ended: refresh the run lists and the other views

    panel()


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
        status = status_of(c)
        with st.expander(f"{c['id']} · {c['title']}"):
            st.markdown(f":{REVIEW_COLOURS.get(status, 'gray')}[{status}] · {c.get('type')} · {c.get('priority')} priority"
                        + (" · writes data" if c.get("writes_data") else "") + ("" if c.get("automatable", True) else " · manual only"))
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
            v = verdicts.get(c["id"])
            if v:
                label, colour = VERDICTS.get(v.get("verdict"), (v.get("verdict"), "gray"))
                st.markdown(f"**Result:** :{colour}[{label}]" + (f" — {v['reason']}" if v.get("reason") else ""))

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

    with_evidence = [c for c in results if c["verdict"] not in ("pass", "skipped")]
    if with_evidence:
        st.markdown("**Details of cases that did not pass**")
    for c in with_evidence:
        label, colour = VERDICTS.get(c["verdict"], (c["verdict"], "gray"))
        with st.expander(f"{c['id']} · {c['title']}"):
            st.markdown(f":{colour}[{label}] — {c.get('reason') or ''}")
            if c.get("failed_step"):
                st.markdown("**Failed step**")
                st.json(c["failed_step"], expanded=False)
            for fa in c.get("failed_asserts") or []:
                st.markdown(f"- :red[{fa if isinstance(fa, str) else json.dumps(fa, ensure_ascii=False)}]")
            for h in c.get("hints") or []:
                st.markdown(f"- {h}")
            shot = (c.get("evidence") or {}).get("screenshot")
            if shot and (d / shot).resolve().is_relative_to(d.resolve()) and (d / shot).is_file():
                st.image(str(d / shot), caption=f"{c['id']} at the end of the run")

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
ctx = sidebar()
tab_projects, tab_cases, tab_report = st.tabs(["Projects", "Cases", "Report"])
with tab_projects:
    view_projects(ctx)
with tab_cases:
    view_cases(ctx)
with tab_report:
    view_report(ctx)
