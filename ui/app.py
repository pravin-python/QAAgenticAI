"""Disposable Streamlit UI around the agentic test-generation pipeline (`qa_kb.py testgen`).

Three pages, in this order: Projects (the list, and add a project = ingest it), Tasks (start a run) and Catalogue (test one page / functionality against the QA catalogues and what
the live page does, then approve or reject the cases and run the approved ones). Tasks and Catalogue each have Cases (what the designer
wrote, no AI judge: you approve or reject it yourself) and Report (what the browser run found). It adds no logic of its own: a run is the same `qa_kb.py testgen` / `testgen-catalogue` /
`testgen-execute` command, started as a background process, and every view only reads the files those commands leave in
`testgen_output/<project>/<run_id>/` (the approve / reject decisions are written by `user_review`, as `testgen-review` does).
Regular-task runs and catalogue runs are kept apart: the sidebar run list, Cases and Report follow the page.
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
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class _QuietClosedSockets:
    """Windows: a browser tab that closes or reloads makes asyncio log `ConnectionResetError: [WinError 10054]` from
    `_ProactorBasePipeTransport._call_connection_lost`. It is harmless (the connection was already gone), so drop only
    that record; every other asyncio error is still logged."""

    def filter(self, record: Any) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        return not (isinstance(exc, ConnectionResetError) and getattr(exc, "winerror", None) == 10054)


if os.name == "nt":
    import logging

    _asyncio_log = logging.getLogger("asyncio")
    if not any(isinstance(f, _QuietClosedSockets) for f in _asyncio_log.filters):  # Streamlit re-runs this script
        _asyncio_log.addFilter(_QuietClosedSockets())

OUT = ROOT / "testgen_output"  # the pipeline's default base folder (pipeline.DEFAULT_OUTPUT_DIR)
JOBS = OUT / ".ui_jobs"  # one <project>__<run_id>.json (+ .exit) per run started from this UI
INGEST = OUT / ".ui_ingest"  # the same files for "Add a project" (ingest) jobs, kept apart so they never show up as test runs
# One running log, not one file per run: every task-mode run and every catalogue-mode run (and the execute run of
# either's cases) appends to GENERAL_LOG. Ingest jobs keep their own per-job log file (a different concern, not a test
# run). A header line tells one run's section apart from the next in the shared file.
GENERAL_LOG = JOBS / "general.log"
_LOG_HEADER_RE = re.compile(r"^=== (?P<key>\S+) started .*? ===\s*$", re.M)


def _log_header(key: str, label: str) -> bytes:
    # `label` is free text (a task, which may hold newlines the user typed in the textarea): collapsed to one line, so
    # it can never split this header across lines and make `_LOG_HEADER_RE` miss it (seen live: a multi-line task hid
    # a running job's whole log behind "no output yet", though the job itself was working fine).
    label = re.sub(r"\s+", " ", label).strip()
    return f"\n=== {key} started {datetime.now().isoformat(timespec='seconds')} :: {label} ===\n".encode("utf-8")


def _log_section(log_path: Path, key: str) -> str:
    """This run's own slice of a shared log file: from its header to the next run's header, or the end of the file.
    "" if the file or this run's header is not there."""
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    matches = list(_LOG_HEADER_RE.finditer(text))
    starts = [m.end() for m in matches if m.group("key") == key]
    if not starts:
        return ""
    start = starts[-1]  # the newest section, if this run's key was ever reused (e.g. re-running the same cases)
    end = next((m.start() for m in matches if m.start() > start), len(text))
    return text[start:end]


def _log_text(meta: Dict[str, Any]) -> str:
    """A job's own log text: its section of the shared log it was started into, or (a job started before logs were
    merged) its own now-gone per-run .log file."""
    log_path = meta.get("log")
    if log_path:
        return _log_section(Path(log_path), Path(meta["stem"]).name)
    try:
        return Path(meta["stem"]).with_suffix(".log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


# Runs a command and records its exit code in a file (so "finished" survives a Streamlit restart). A Python one-liner instead
# of `bash -c`: on Windows `bash` is WSL's launcher, which fails when no Linux distribution is installed.
_EXIT_WRAPPER = "import subprocess,sys;rc=subprocess.call(sys.argv[2:]);open(sys.argv[1],'w').write(str(rc)+chr(10))"


def _with_exit_file(exit_path: Path, cmd: List[str]) -> List[str]:
    return [sys.executable, "-c", _EXIT_WRAPPER, str(exit_path), *cmd]


def _detach_kwargs() -> Dict[str, Any]:
    """Keep the job alive when Streamlit restarts: a new session on POSIX, a new process group on Windows."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "DETACHED_PROCESS", 0)}
    return {"start_new_session": True}


def _popen_logged(cmd: List[str], log_path: Path, exit_path: Path, key: str, label: str) -> subprocess.Popen:
    """Start `cmd` in the background; its stdout+stderr are appended to `log_path`, preceded by a header naming this
    run (`key`, the job's unique stem name, so its section can be found again; `label` is just the human-readable
    text after it). `exit_path` records the exit code, written by the wrapper, so "finished" survives a Streamlit restart."""
    JOBS.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "160", "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
    with open(log_path, "ab") as log:
        log.write(_log_header(key, label))
        log.flush()
        return subprocess.Popen(_with_exit_file(exit_path, cmd), cwd=ROOT, env=env,
                                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **_detach_kwargs())
# Stage names shown to the user. "UI map" (the explore stage: elements from the templates, no browser) was "Explore",
# too close to "Live explore"; the internal keys and file names stay as they were.
BROWSE, RULES, ELEMENTS, CHECK_SITE, WRITE, WRITE_REVIEW, RUN, RERUN = (
    "Live explore", "Context", "UI map", "Live probe", "Design", "Design", "Execute", "Previous cases")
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
REVIEW_COLOURS = {"approved": "green", "pending_review": "blue", "rejected_by_checks": "red", "rejected": "red",
                  "rejected_by_user": "red", "needs_clarification": "violet"}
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


# ----------------------------------------------------------------------------------------------------------------------
# login / signup credentials (sidebar): per-project key/value pairs, edited in the UI, fed to every run as --test-data
# ----------------------------------------------------------------------------------------------------------------------
CREDS_DIR = ROOT / "credentials"  # one <project>.yaml (what the user edits) + <project>.testdata.yaml (generated, exec_data schema)
_PASSWORD_KEY = re.compile(r"pass|pwd|token|otp|secret", re.I)
DEFAULT_CREDENTIALS: Dict[str, Dict[str, str]] = {
    "sign_in": {"login_url": "/customer/account/login", "username": "testuser@example.com", "password": "Test@1234"},
    "sign_up": {"first_name": "Test", "last_name": "User", "email": "newuser@example.com",
                "password": "Test@1234", "confirm_password": "Test@1234", "phone": "9999999999"},
}
LOGIN_URL_KEY = "login_url"  # a sign-in key read as a literal path/URL (an auth profile field), never put under data/secrets


def credentials_path(project: str) -> Path:
    return CREDS_DIR / f"{project}.yaml"


def load_credentials(project: str) -> Dict[str, Dict[str, str]]:
    """The sign-in / sign-up key-value pairs of this project: what was saved, else the default sample values."""
    import yaml

    path = credentials_path(project)
    if path.is_file():
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except Exception:
            doc = {}
        if isinstance(doc, dict) and (doc.get("sign_in") or doc.get("sign_up")):
            return {"sign_in": {str(k): str(v) for k, v in (doc.get("sign_in") or {}).items()},
                    "sign_up": {str(k): str(v) for k, v in (doc.get("sign_up") or {}).items()}}
    return {g: dict(v) for g, v in DEFAULT_CREDENTIALS.items()}


def save_credentials(project: str, creds: Dict[str, Dict[str, str]]) -> None:
    import yaml

    CREDS_DIR.mkdir(parents=True, exist_ok=True)
    credentials_path(project).write_text(
        yaml.safe_dump({"sign_in": creds.get("sign_in") or {}, "sign_up": creds.get("sign_up") or {}},
                       sort_keys=False, allow_unicode=True), encoding="utf-8")


def has_login_profile(project: str) -> bool:
    """Whether the saved sign-in credentials are enough to actually log in (`login_url` + a username-like key + a
    password-like key, all non-empty) -- what the "Sign in with saved credentials" checkbox needs to be usable."""
    sign_in = load_credentials(project).get("sign_in") or {}
    login_url = (sign_in.get(LOGIN_URL_KEY) or "").strip()
    user_key = next((k for k in sign_in if k.strip().lower() != LOGIN_URL_KEY and not _PASSWORD_KEY.search(k) and (sign_in.get(k) or "").strip()), None)
    pass_key = next((k for k in sign_in if _PASSWORD_KEY.search(k) and (sign_in.get(k) or "").strip()), None)
    return bool(login_url and user_key and pass_key)


AUTH_PROFILE_NAME = "default"  # the one auth profile generated from the Settings page's "Sign in" credentials


def test_data_path(project: str) -> Optional[Path]:
    """`--test-data` file (exec_data schema: `data:` / `secrets:` / `auth_profiles:`) generated from the saved
    credentials, or None if the user never saved any for this project. A key whose name looks like a password/token
    is kept as a secret. When the sign-in group has enough to log in (see `has_login_profile`), an auth profile named
    `AUTH_PROFILE_NAME` is added too, for the "Sign in with saved credentials" checkbox (Tasks / Catalogue)."""
    import yaml

    creds = load_credentials(project)
    data: Dict[str, str] = {}
    secrets: Dict[str, str] = {}
    for group in ("sign_in", "sign_up"):
        for key, value in (creds.get(group) or {}).items():
            key = key.strip()
            if not key or (group == "sign_in" and key.lower() == LOGIN_URL_KEY):
                continue
            name = f"{group}_{key}"
            (secrets if _PASSWORD_KEY.search(key) else data)[name] = str(value)
    if not data and not secrets:
        return None
    doc: Dict[str, Any] = {"data": data, "secrets": secrets}
    if has_login_profile(project):
        sign_in = creds.get("sign_in") or {}
        user_key = next(k for k in sign_in if k.strip().lower() != LOGIN_URL_KEY and not _PASSWORD_KEY.search(k) and (sign_in.get(k) or "").strip())
        pass_key = next(k for k in sign_in if _PASSWORD_KEY.search(k) and (sign_in.get(k) or "").strip())
        user_name, pass_name = f"sign_in_{user_key}", f"sign_in_{pass_key}"
        doc["auth_profiles"] = {AUTH_PROFILE_NAME: {
            "login_url": sign_in[LOGIN_URL_KEY].strip(),
            "user": f"{{{{data.{user_name}}}}}" if user_name in data else f"{{{{secret.{user_name}}}}}",
            "password": f"{{{{secret.{pass_name}}}}}" if pass_name in secrets else f"{{{{data.{pass_name}}}}}",
        }}
    out_path = CREDS_DIR / f"{project}.testdata.yaml"
    CREDS_DIR.mkdir(parents=True, exist_ok=True)  # may not exist yet if the user never saved on the Settings page
    out_path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return out_path


def view_settings(ctx: Dict[str, Any]) -> None:
    """Its own page (reached from the top nav, not a sidebar pop-up): edit the sign-in / sign-up credentials of the
    project picked in the sidebar (prefilled with sample values), add new key/value rows, or remove ones you don't
    need. Saved values are used as this project's `--test-data` on every run (Tasks and Catalogue)."""
    project = ctx["project"]
    if not project:
        st.info("No project yet. Add one on the Projects page.")
        return
    st.subheader(f"Login / signup credentials · {project}")
    st.caption("Sample values are prefilled below. Change a value, or add a new row (type a Key in the blank last row), "
               "for the sign-in or sign-up fields this project's test cases should use.")
    creds = load_credentials(project)
    edited: Dict[str, Dict[str, str]] = {}
    c1, c2 = st.columns(2)
    for col, (group, label) in zip((c1, c2), (("sign_in", "Sign in"), ("sign_up", "Sign up"))):
        col.markdown(f"**{label}**")
        rows = [{"Key": k, "Value": v} for k, v in creds.get(group, {}).items()]
        table = col.data_editor(pd.DataFrame(rows, columns=["Key", "Value"]), hide_index=True, width="stretch",
                               num_rows="dynamic", key=f"creds_{group}_{project}")
        edited[group] = {str(r["Key"]).strip(): str(r["Value"] or "") for r in table.to_dict("records") if str(r.get("Key") or "").strip()}
    if st.button("Save credentials", type="primary", key=f"save_creds_{project}"):
        save_credentials(project, edited)
        st.success("Saved. New and changed runs for this project will use these values.")


def run_dirs(project: str) -> List[Path]:
    base = OUT / project
    if not base.is_dir():
        return []
    return sorted((p for p in base.iterdir() if p.is_dir() and not p.name.startswith(".")), key=lambda p: p.name, reverse=True)


KIND_TASK, KIND_CATALOGUE, KIND_PROJECTS = "Regular tasks", "Catalogue", "Projects"


def is_catalogue_run(d: Path) -> bool:
    """A run made by `testgen-catalogue` (folder `<time>-catalogue-<slug>`, holds catalogue.json); every other run is a regular task."""
    return (d / "catalogue.json").exists() or "-catalogue-" in d.name


def runs_of_kind(project: str, kind: str) -> List[Path]:
    return [d for d in run_dirs(project) if is_catalogue_run(d) == (kind == KIND_CATALOGUE)]


def stages_done(d: Path) -> List[str]:
    return [label for label, f in STAGES if ((d / "report.json").exists() if label == RUN else (d / f).exists())]


def run_summary(d: Path) -> Dict[str, Any]:
    """One row for the run table: task, stages reached, case count, verdict counts."""
    cases = read_json(d / "cases.json") or {}
    ex = read_json(d / "execution.json") or {}
    site_report = read_json(d / "report.json") or {}
    req = read_json(d / "requirements.json") or {}
    task = (cases.get("task") or req.get("task") or "").split("\n\nExpected behaviour")[0].strip()
    counts = ((ex.get("summary") or {}).get("counts")) or {}
    approved = sum(1 for c in cases.get("cases") or [] if (c.get("review") or {}).get("status") == "approved")
    return {"run": d.name, "task": task, "site": cases.get("base_url") or req.get("url") or "", "stages": stages_done(d),
            "cases": len(cases.get("cases") or []), "approved": approved, "counts": counts or {"sitecheck_sections": len(site_report.get("coverage") or [])},
            "executed": bool(ex or site_report),
            "modified": datetime.fromtimestamp(d.stat().st_mtime)}


# ----------------------------------------------------------------------------------------------------------------------
# background runs: `qa_kb.py testgen` as a detached process, state kept in files so a browser refresh loses nothing
# ----------------------------------------------------------------------------------------------------------------------
@st.cache_resource
def _procs() -> Dict[str, subprocess.Popen]:
    return {}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "run"


def start_job(project: str, url: str, task: str, expected: str, *, probe: bool, allow_host: bool,
             test_data: Optional[Path] = None) -> Dict[str, Any]:
    from src.qa_gen.agentic.pipeline import check_url  # the CLI's own URL check

    url = check_url(url)
    task = task.strip()
    if not task:
        raise ValueError("the task is empty")
    run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{_slug(task)}"
    JOBS.mkdir(parents=True, exist_ok=True)
    stem = JOBS / f"{project}__{run_id}"
    # stages 1-3 only (no AI judge, and never executes on its own): review_run's "Run the N approved case(s)" button
    # (start_execute_job) is the deliberate, separate next step, once the user has approved something
    cmd = [sys.executable, str(ROOT / "qa_kb.py"), "testgen", f"--url={url}", f"--task={task}", f"--expected={expected.strip()}",
           f"--project={project}", f"--run-id={run_id}", "--probe" if probe else "--no-probe"]
    if allow_host:
        cmd.append(f"--allow-host={urlsplit(url).hostname}")
    if test_data:
        cmd.append(f"--test-data={test_data}")
    proc = _popen_logged(cmd, GENERAL_LOG, stem.with_suffix(".exit"), stem.name, f"{project}: {task[:80]}")
    meta = {"project": project, "run_id": run_id, "url": url, "task": task, "expected": expected.strip(), "pid": proc.pid,
            "started": time.time(), "probe": probe, "stem": str(stem), "kind": "task", "log": str(GENERAL_LOG)}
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
    # never os.kill(pid, 0) here: on Windows any signal other than CTRL_C/CTRL_BREAK TERMINATES the process, so every
    # status poll used to kill the running job's wrapper (no .exit file, shown as "stopped" while it was still writing)
    from src.db.checkpoints import pid_alive

    return "running" if pid_alive(meta.get("pid")) else "stopped"


def stop_reason(meta: Dict[str, Any]) -> str:
    """Why the pipeline stopped before its last stage, as the CLI prints it ("Not executed: ..." / "Stopped after the X stage: ...")."""
    text = ANSI.sub("", _log_text(meta))
    if not text:
        return ""
    text = re.sub(r"\s+", " ", text)  # the terminal wraps long lines
    m = (re.search(r"Not executed: (.+?)\. Test cases:", text) or re.search(r"Stopped after the (\w+) stage: (.+?)\. No test cases", text)
         or re.search(r"Stopped after (\w+): (.+?)\. Run folder", text))
    if not m:
        return ""
    return m.group(1) if "Not executed" in m.group(0) else f"stopped after the {m.group(1)} stage: {m.group(2)}"


def stop_job(meta: Dict[str, Any]) -> None:
    """Stop the job and everything it started (the pipeline and its browser)."""
    if os.name == "nt":  # no process groups / killpg on Windows: end the whole process tree
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(meta["pid"])], capture_output=True)
        return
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
    text = _log_text(meta)
    return "\n".join(ANSI.sub("", text).replace("\r", "\n").splitlines()[-lines:])


def probe_error(d: Path) -> str:
    """The reason the live probe could not check the UI map (recorded by the pipeline in ui_map.json), or ""."""
    live = ((read_json(d / "ui_map.json") or {}).get("validation") or {}).get("live") or {}
    return str(live.get("error") or "") if live.get("ok") is False else ""


def render_job(meta: Dict[str, Any], where: str = "", show_stages: bool = True) -> None:
    status = job_status(meta)
    d = OUT / meta["project"] / meta["run_id"]
    if meta.get("stages"):  # catalogue and execute-only jobs name their own stages
        labels = [OLD_STAGE_NAMES.get(l, l) for l in meta["stages"]]
        if meta.get("kind") == "catalogue":
            labels = [l for l in labels if l not in CATALOGUE_HIDDEN]
        if meta.get("kind") == "execute" and RUN in labels and REPORT not in labels:
            labels.append(REPORT)  # executing the approved cases also writes the report
        wanted = [(l, STAGE_FILES[l]) for l in labels if l in STAGE_FILES]
    else:
        # a plain testgen job never executes (it always stops after design, for the user's own review): only an
        # execute-only job (meta.get("stages") == [RUN]) reaches the RUN stage, handled in the branch above
        wanted = [(l, f) for l, f in STAGES if l != RUN and (l != CHECK_SITE or meta["probe"])]
    # a stage is done when this job wrote its file (an execute-only job finds the execution.json of an earlier run)
    done = [l for l, f in wanted if d.is_dir() and (
        ((d / "report.json").exists() if l == RUN else (d / f).exists())
        and ((d / "report.json").stat().st_mtime if l == RUN and (d / "report.json").exists()
             else (d / f).stat().st_mtime) >= meta["started"] - 2)] if d.is_dir() else []
    probe_failed = probe_error(d) if d.is_dir() else ""
    if show_stages:
        # omitted where the full six-stage flow strip is already shown right above (task and catalogue run panels):
        # this per-job row names only the stages *that job* runs, which duplicates it there.
        left = st.columns(len(wanted))
        current_marked = False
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
        hint = (" List the host in testgen.yaml (`execute.allowed_hosts`).") if "allowlist" in probe_failed else ""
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
def sidebar(kind: str) -> Dict[str, Any]:
    """`kind` is the page being shown (Tasks, Catalogue or Projects): the run list, Cases and Report follow it."""
    st.sidebar.title("🧪 QA Agent")
    info = load_projects()
    projects = [p["project_id"] for p in info["projects"]]
    if info["error"]:
        st.sidebar.warning(f"Knowledge base not reachable, showing projects that have runs.\n\n{info['error']}")
    if not projects:
        st.sidebar.error("No projects yet. Add one on the Projects page.")
        return {"project": None, "info": None, "kind": kind, "run": None}
    project = st.sidebar.selectbox("Project", projects, key="project")  # on every page, so the choice survives a visit to Projects
    if kind == KIND_PROJECTS:
        if st.sidebar.button("Refresh", width="stretch"):
            st.cache_data.clear()
            st.rerun()
        return {"project": project, "info": next(p for p in info["projects"] if p["project_id"] == project), "kind": kind, "run": None}
    # Regular-task runs and catalogue runs are kept apart: the Tasks page lists task runs, the Catalogue page catalogue runs.
    pending = st.session_state.pop("select_run", None)  # set by a run that was just started or finished
    runs = runs_of_kind(project, kind)
    run_name = None
    # a run that was just started is listed at once, before the pipeline has made its folder (only while its job is running)
    starting = {m["run_id"] for m in jobs_for(project) if m.get("run_id") and not (OUT / project / m["run_id"]).is_dir()
                and (job_status(m) == "running" or m["run_id"] == pending) and is_catalogue_run(OUT / project / m["run_id"]) == (kind == KIND_CATALOGUE)}
    if runs or starting:
        names = sorted({r.name for r in runs} | starting, reverse=True)
        if pending in names:
            st.session_state[f"run_{kind}"] = pending
        run_name = st.sidebar.selectbox("Catalogue run" if kind == KIND_CATALOGUE else "Task run", names, key=f"run_{kind}",
                                        help="The Cases and Report tabs show this run")
    else:
        st.sidebar.caption("No catalogue runs for this project yet." if kind == KIND_CATALOGUE else "No task runs for this project yet.")
    if st.sidebar.button("Refresh", width="stretch"):
        st.cache_data.clear()
        st.rerun()
    return {"project": project, "info": next(p for p in info["projects"] if p["project_id"] == project), "kind": kind,
            "run": (OUT / project / run_name) if run_name else None}


# ----------------------------------------------------------------------------------------------------------------------
# view 1: projects + start a run
# ----------------------------------------------------------------------------------------------------------------------
def view_projects(ctx: Dict[str, Any]) -> None:
    project = ctx["project"]
    sites = project_sites()
    st.subheader(f"Start a test run · {project}")
    jobs = jobs_for(project)
    running = [m for m in jobs if job_status(m) == "running"]
    # the form shows the run picked in the sidebar (its URL, task and expected behaviour); change them and start to run a variation
    from src.qa_gen.agentic.pipeline import EXPECTED_HEADER

    d = ctx["run"]
    with st.form("start", border=True, clear_on_submit=True):
        url = st.text_input("URL", value=(sites.get(project) or [""])[0], key=f"url_{project}", placeholder="https://shop.example.com",
                            help="The site under test.")
        task = st.text_area("Task", value="", height=90, key=f"task_{project}", placeholder="Test the search feature",
                            help="What should be tested?")
        expected = st.text_area("Expected behaviour", value="", height=90, key=f"expected_{project}",
                                placeholder="A query with no match shows 'Your search returned no results.'",
                                help="What should happen? Optional, but test cases may quote it as their expected result.")
        probe = True
        allow_host = True
        has_login = has_login_profile(project)
        with_login = st.checkbox("Test with login credentials", value=False, key=f"start_withlogin_{project}",
                                 disabled=not has_login,
                                 help="Writes the cases as a signed-in customer, using the \"Sign in\" credentials saved "
                                 "on the Settings page (you still pick whether to actually sign in when you run the "
                                 "approved cases)." if has_login else "Save a login URL, a username and a password "
                                 "under \"Sign in\" on the Settings page to use this.")
        go = st.form_submit_button("Start testing", type="primary", disabled=bool(running))
    if running:
        st.info("A run for this project is in progress; wait for it or stop it below.")
    st.caption("No AI judge: once the cases are written, approve or reject them on the Cases tab, then run the "
               "approved ones there.")
    if go:
        st.session_state[f"want_login_{project}"] = with_login
        task_for_run = task.strip()
        if with_login and task_for_run:
            task_for_run += ("\n\n(Test as a signed-in customer: sign in first with the saved credentials "
                             "- data.sign_in_username / secret.sign_in_password.)")
        try:
            meta = start_job(project, url, task_for_run, expected, probe=probe, allow_host=allow_host, test_data=test_data_path(project))
        except ValueError as exc:
            st.error(str(exc))
        else:
            st.session_state["select_run"] = meta["run_id"]
            st.rerun()

    jobs = [m for m in jobs if m.get("kind") != "catalogue"]
    shown = next((m for m in jobs if d and m.get("run_id") == d.name), None)  # the job of the selected run
    if d:
        st.divider()
        st.subheader(f"Run · {d.name}")
        cs, rq = read_json(d / "cases.json") or {}, read_json(d / "requirements.json") or {}
        if cs or rq:
            # cases.json / requirements.json hold the task as the user actually gave it; prefer them over any job's
            # meta, since a later "execute" job for the same run_id carries a synthetic task ("Run the approved cases
            # of ...") rather than the original one.
            d_task, _, d_expected = (cs.get("task") or rq.get("task") or "").partition(f"\n\n{EXPECTED_HEADER}\n")
            d_url = cs.get("base_url") or rq.get("url") or ""
        else:
            sel = next((m for m in jobs if m.get("run_id") == d.name and m.get("task") and m.get("kind") != "execute"), None)
            d_url, d_task, d_expected = (sel.get("url") or "", sel.get("task") or "", sel.get("expected") or "") if sel else ("", "", "")
        with st.container(height=220, border=True):
            st.markdown(f"**URL:** {d_url or '—'}\n\n---\n\n**Task:** {d_task or '—'}\n\n---\n\n**Expected behaviour:** {d_expected or '—'}")
        # the job's own strip below only lists the stages *that job* runs (e.g. an execute-only job knows just
        # Execute/Report); show the full six-stage picture first so the page is never missing earlier stages. Not
        # gated on d.is_dir(): the run folder is only created once Context finishes (run_dir() is called at the end
        # of run_task_context), so a run freshly started has no folder yet for the first few minutes -- task_flow's
        # file checks are safe against a missing folder (each just reads as "not done yet"), so the strip still shows
        # Context as the current stage instead of showing nothing at all.
        render_task_flow(d, any(m.get("run_id") == d.name and job_status(m) == "running" for m in jobs))
        if shown:
            live_job_panel(Path(shown["stem"]).name, "projects", show_stages=False)
        elif d.is_dir():
            s = run_summary(d)
            st.caption(f"Stages done: {' → '.join(s['stages']) or 'none'} · {s['cases']} case(s)"
                       + (f" · {', '.join(f'{k} {v}' for k, v in s['counts'].items())}" if s["counts"] else "")
                       + " · not started from this page (no live log).")


def live_job_panel(stem_name: str, where: str, show_stages: bool = True) -> None:
    """The progress of one job (`<project>__<run_id>[__exec]`); re-reads every 3 s while it runs, and reloads the page once when it ends."""
    meta = read_json(JOBS / f"{stem_name}.json")
    if not meta:
        return
    active = job_status(meta) == "running"

    @st.fragment(run_every=3 if active else None)
    def panel() -> None:
        render_job(meta, where, show_stages=show_stages)
        if active and job_status(meta) != "running":
            st.rerun()  # the run just ended: refresh the run lists and the other views

    panel()


def render_case(c: Dict[str, Any], v: Optional[Dict[str, Any]] = None) -> None:
    """One case: status, question, preconditions, steps, expected results, the gates' findings, the result."""
    status = (c.get("review") or {}).get("status", "?")
    user = ((c.get("review") or {}).get("user_decision") or {}).get("decision")
    st.markdown(f":{REVIEW_COLOURS.get(status, 'gray')}[{status}]" + (" (your decision)" if user else "")
                + f" · {c.get('priority')} priority"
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
    problems = [f"{g.get('code')}: {g.get('detail')}" for g in rv.get("gate_problems") or []]
    for p in problems:
        st.markdown(f"- :orange[{p}]")
    if v:
        label, colour = VERDICTS.get(v.get("verdict"), (v.get("verdict"), "gray"))
        st.markdown(f"**Result:** :{colour}[{label}]" + (f" — {v['reason']}" if v.get("reason") else ""))


# ----------------------------------------------------------------------------------------------------------------------
# page: projects (the list, and "Add a project" = ingest the repository, and a BRD if given, into the knowledge base)
# ----------------------------------------------------------------------------------------------------------------------
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,39}$")


def valid_repo(repo: str) -> bool:
    """A git URL (https / ssh) or a folder on this machine. Never something that could be read as a command-line option."""
    if not repo or repo.startswith("-") or any(c.isspace() for c in repo):
        return False
    return bool(re.match(r"^(https?://|ssh://|git@)\S+$", repo)) or Path(repo).expanduser().is_dir()


def add_site_to_config(project: str, site: str) -> str:
    """Append `projects.<project>.sites: [site]` to testgen.yaml as text (a YAML round trip would drop its comments).
    Returns "" when written or already there, else the reason it was left alone. The file is restored if the result does not parse."""
    import yaml

    path = ROOT / "testgen.yaml"
    try:
        before = path.read_text(encoding="utf-8")
        known = (yaml.safe_load(before) or {}).get("projects") or {}
    except Exception as exc:
        return f"testgen.yaml could not be read ({type(exc).__name__})"
    if project in known:
        return "" if (known[project] or {}).get("sites") else f"testgen.yaml already has a `{project}` entry without sites; add the URL there"
    text = before if before.endswith("\n") else before + "\n"
    path.write_text(text + f"  {project}:\n    sites: [{json.dumps(site)}]   # added from the UI (Projects page)\n", encoding="utf-8")
    try:
        ok = ((yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("projects") or {}).get(project, {}).get("sites") == [site]
    except Exception:
        ok = False
    if not ok:
        path.write_text(before, encoding="utf-8")
        return "testgen.yaml was left unchanged: the new entry did not parse"
    project_sites.clear()
    return ""


def start_ingest_job(project: str, repo: str, *, branch: str, brd: Optional[Any]) -> Dict[str, Any]:
    """`qa_kb.py ingest-repo` (or `ingest-project` when a BRD file is given) as a detached process, state kept in files like a test run."""
    job_id = f"{time.strftime('%Y%m%d-%H%M%S')}-ingest"
    INGEST.mkdir(parents=True, exist_ok=True)
    stem = INGEST / f"{project}__{job_id}"
    cmd = [sys.executable, str(ROOT / "qa_kb.py"), "ingest-project" if brd is not None else "ingest-repo", f"--project={project}", f"--repo={repo}"]
    if branch:
        cmd.append(f"--branch={branch}")
    if brd is not None:
        brd_path = INGEST / f"{project}__{job_id}__{_slug(Path(brd.name).stem)}{Path(brd.name).suffix.lower()}"
        brd_path.write_bytes(brd.getvalue())
        cmd.append(f"--brd={brd_path}")
    env = {**os.environ, "NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "160", "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
    with open(stem.with_suffix(".log"), "wb") as log:
        proc = subprocess.Popen(_with_exit_file(stem.with_suffix(".exit"), cmd), cwd=ROOT, env=env,
                                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **_detach_kwargs())
    meta = {"project": project, "run_id": job_id, "repo": repo, "branch": branch, "brd": brd.name if brd is not None else "",
            "pid": proc.pid, "started": time.time(), "stem": str(stem), "kind": "ingest"}
    stem.with_suffix(".json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    _procs()[stem.name] = proc
    return meta


def ingest_jobs() -> List[Dict[str, Any]]:
    if not INGEST.is_dir():
        return []
    return sorted((m for m in (read_json(p) for p in INGEST.glob("*.json")) if m), key=lambda m: m["started"], reverse=True)


def ingest_panel(meta: Dict[str, Any]) -> None:
    """Progress of one ingest job; re-reads every 3 s while it runs, and reloads the page once when it ends (so the project appears)."""
    active = job_status(meta) == "running"

    @st.fragment(run_every=3 if active else None)
    def panel() -> None:
        status = job_status(meta)
        icon = {"running": "🟡 Adding", "done": "🟢 Added", "incomplete": "🟠 Stopped early", "failed": "🔴 Failed (see the log)",
                "stopped": "⚪ Stopped"}[status]
        elapsed = f" · {int((time.time() - meta['started']) // 60)} min {int((time.time() - meta['started']) % 60)} s" if status == "running" else ""
        st.caption(f"{icon} · `{meta['project']}`{elapsed} · {meta['repo']}" + (f" · branch {meta['branch']}" if meta.get("branch") else "")
                   + (f" · BRD {meta['brd']}" if meta.get("brd") else ""))
        st.code(log_tail(meta) or "(no output yet)", language=None, height=220)
        if status == "running" and st.button("Stop", key=f"stop_ingest_{Path(meta['stem']).name}"):
            stop_job(meta)
            st.rerun()
        if active and status != "running":
            st.cache_data.clear()
            st.rerun()

    panel()


def view_history(default_project: str) -> None:
    """Every run, any project and either kind (regular task or catalogue), mixed into one table you filter instead of
    switching between a project and a radio: the jobs started from this UI, then the run folders."""
    st.subheader("Run history")
    info = load_projects()
    all_projects = [p["project_id"] for p in info["projects"]] or ([default_project] if default_project else [])
    f1, f2 = st.columns(2)
    project_pick = f1.multiselect("Project", all_projects, default=all_projects, key="history_projects")
    kind_pick = f2.multiselect("Run kind", [KIND_TASK, KIND_CATALOGUE], default=[KIND_TASK, KIND_CATALOGUE], key="history_kinds")
    if not project_pick or not kind_pick:
        st.caption("Pick at least one project and one run kind to see runs.")
        return

    started_rows, run_rows = [], []
    for project in project_pick:
        for kind in kind_pick:
            cat = kind == KIND_CATALOGUE
            for m in jobs_for(project):
                if m.get("run_id") and is_catalogue_run(OUT / project / m["run_id"]) == cat:
                    started_rows.append({"Project": project, "Kind": kind, "Run": m["run_id"], "Task": (m.get("task") or "")[:80],
                                         "Status": job_status(m), "Started": datetime.fromtimestamp(m["started"])})
            for r in runs_of_kind(project, kind):
                s = run_summary(r)
                c = s["counts"]
                run_rows.append({"Project": project, "Kind": kind, "Run": s["run"], "Task": s["task"][:90],
                                 "Stages": " → ".join(s["stages"]) or "—", "Cases": s["cases"], "Approved": s["approved"],
                                 "Pass": c.get("pass", 0) if s["executed"] else None,
                                 "Fail": (c.get("fail_app_bug", 0) + c.get("fail_test_defect", 0) + c.get("fail_needs_review", 0)) if s["executed"] else None,
                                 "Blocked": c.get("blocked", 0) if s["executed"] else None, "Modified": s["modified"]})

    if started_rows:
        st.markdown("**Started from this page**")
        st.dataframe(pd.DataFrame(started_rows), hide_index=True, width="stretch",
                     column_config={"Started": st.column_config.DatetimeColumn(format="YYYY-MM-DD HH:mm")})
    if not run_rows:
        st.caption("No runs for this project / kind selection yet.")
        return
    st.markdown("**All runs**")
    st.dataframe(pd.DataFrame(run_rows), hide_index=True, width="stretch",
                 column_config={"Modified": st.column_config.DatetimeColumn(format="YYYY-MM-DD HH:mm")})
    st.caption("Pick a run in the sidebar of the Tasks or Catalogue page to open its cases and report.")


def view_project_list(ctx: Dict[str, Any]) -> None:
    sites = project_sites()
    info = load_projects()
    rows = []
    for p in info["projects"]:
        runs = runs_of_kind(p["project_id"], KIND_TASK)
        rows.append({"Project": p["project_id"], "KB snapshot": p["active_snapshot_id"], "Sources": p["source_count"],
                     "Sites": ", ".join(sites.get(p["project_id"], [])) or "—", "Task runs": len(runs),
                     "Catalogue runs": len(runs_of_kind(p["project_id"], KIND_CATALOGUE)),
                     "Last task run": datetime.fromtimestamp(runs[0].stat().st_mtime) if runs else None})
    st.subheader("Projects")
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch",
                     column_config={"Last task run": st.column_config.DatetimeColumn(format="YYYY-MM-DD HH:mm")})
        st.caption("The project picked in the sidebar is the one the Tasks and Catalogue pages test.")
    else:
        st.info("No projects yet. Add the first one below.")

    st.subheader("Add a project")
    st.caption("This reads the repository into the knowledge base so the tests can be written from the code. "
               "It can take several minutes; it runs in the background and you can leave this page.")
    jobs = ingest_jobs()
    busy = any(job_status(m) == "running" for m in jobs)
    existing = {p["project_id"] for p in info["projects"]}
    with st.form("add_project", border=True):
        c1, c2 = st.columns(2)
        name = c1.text_input("Project name", placeholder="my-shop", help="Lower case letters, digits, - and _ (2 to 40 characters). It names the project everywhere.")
        site = c2.text_input("Site URL (optional)", placeholder="https://shop.example.com",
                             help="The live site. It is saved to testgen.yaml so a test run can pick the project from the URL.")
        repo = st.text_input("Repository", placeholder="https://github.com/org/repo.git  or  /path/to/local/repo",
                             help="A git URL or a folder on this machine.")
        brd = None  # the BRD upload is hidden for now (start_ingest_job still handles a file: show st.file_uploader here to bring it back)
        with st.expander("Options"):
            branch = st.text_input("Branch (default: the repository's default)", value="")
        go = st.form_submit_button("Add project", type="primary", disabled=busy)
    if busy:
        st.info("A project is being added; wait for it or stop it below.")
    if go:
        name, repo, site, branch = name.strip().lower(), repo.strip(), site.strip(), branch.strip()
        error = ""
        if not SLUG_RE.match(name):
            error = "The project name must be 2 to 40 characters: lower case letters, digits, - and _, starting with a letter or digit."
        elif name in existing:
            error = f"`{name}` already exists. Pick another name."
        elif not valid_repo(repo):
            error = "The repository must be a git URL (https://… or git@…) or an existing folder on this machine."
        elif branch and (branch.startswith("-") or any(c.isspace() for c in branch)):
            error = "The branch name is not valid."
        elif site:
            try:
                from src.qa_gen.agentic.pipeline import check_url

                site = check_url(site)
            except Exception as exc:
                error = f"The site URL is not valid: {exc}"
        if error:
            st.error(error)
        else:
            note = add_site_to_config(name, site) if site else ""
            start_ingest_job(name, repo, branch=branch, brd=brd)
            if note:
                st.session_state["add_note"] = note
            st.rerun()
    if st.session_state.get("add_note"):
        st.warning(st.session_state["add_note"])
    if jobs:
        st.markdown("**Latest project job**")
        ingest_panel(jobs[0])
        if len(jobs) > 1:
            st.dataframe(pd.DataFrame([{"Project": m["project"], "Repository": m["repo"], "Status": job_status(m),
                                        "Started": datetime.fromtimestamp(m["started"])} for m in jobs[1:]]),
                         hide_index=True, width="stretch",
                         column_config={"Started": st.column_config.DatetimeColumn(format="YYYY-MM-DD HH:mm")})


# ----------------------------------------------------------------------------------------------------------------------
# view 2: cases
# ----------------------------------------------------------------------------------------------------------------------
def _no_run_hint(ctx: Dict[str, Any]) -> str:
    if ctx.get("kind") == KIND_CATALOGUE:
        return "No catalogue run for this project yet. Start one in the \"Test a page\" tab."
    return "No task run for this project yet. Start one in the \"Start a run\" tab."


SITE_CHECK_BROWSERS = [("Chrome", "chrome"), ("Edge", "msedge"), ("Firefox", "firefox"),
                       ("Safari (WebKit)", "webkit"), ("Chromium", "chromium")]


def sitecheck_browser_picker(run_id: str) -> List[str]:
    """Browser checkboxes shared by the task and catalogue Cases review panels."""
    st.markdown("**Browsers to run**")
    cols = st.columns(len(SITE_CHECK_BROWSERS))
    selected = []
    for col, (label, browser_id) in zip(cols, SITE_CHECK_BROWSERS):
        if col.checkbox(label, value=browser_id == "chrome", key=f"sitecheck_browser_{run_id}_{browser_id}"):
            selected.append(browser_id)
    st.caption("Each selected browser must be installed for Playwright on this machine.")
    if not selected:
        st.caption("Select at least one browser to enable the run button.")
    return selected


def task_review_section(project: str, d: Path, cs: Dict[str, Any], verdicts: Dict[str, Any]) -> None:
    """Regular tasks only: approve or reject each case yourself (there is no AI judge), then run the approved ones.
    Catalogue mode has its own version of this under its "Test a page" tab (review_run), with catalogue-only context
    (behaviours, area, retests) this run has none of."""
    from src.qa_gen.agentic.user_review import apply_decisions

    cases = cs.get("cases") or []
    if not cases:
        return
    # Older manually added cases could reuse C1 because their numeric ID parser was over-escaped.
    # Repair collisions before building the review table, whose decisions are keyed by case ID.
    seen_ids = set()
    next_case_num = max((int(m.group(1)) for c in cases
                         if (m := re.fullmatch(r"C(\d+)", str(c.get("id") or "")))), default=0) + 1
    repaired_ids = False
    for case in cases:
        if case.get("id") in seen_ids:
            while f"C{next_case_num}" in seen_ids:
                next_case_num += 1
            case["id"] = f"C{next_case_num}"
            next_case_num += 1
            repaired_ids = True
        seen_ids.add(case.get("id"))
    if repaired_ids:
        from src.qa_gen.agentic.design_stage import load_cases, render_md

        repaired = load_cases(d)
        # Keep the UI's repaired IDs in sync with the validated model and its markdown export.
        for model_case, case in zip(repaired.cases, cases):
            model_case.id = case["id"]
        (d / "cases.json").write_text(json.dumps(repaired.model_dump(mode="json"), indent=1, ensure_ascii=False), encoding="utf-8")
        (d / "cases.md").write_text(render_md(repaired), encoding="utf-8")
        cs["cases"] = cases
    busy = _job_running(project)
    with st.expander("Add new testcase"):
        with st.form(f"add_task_case_{d.name}"):
            title = st.text_input("Title", key=f"new_case_title_{d.name}")
            case_type = st.selectbox("Type", ["functional", "negative", "boundary", "regression", "ui"],
                                     key=f"new_case_type_{d.name}")
            priority = st.selectbox("Priority", ["high", "medium", "low"], index=1,
                                    key=f"new_case_priority_{d.name}")
            steps_text = st.text_area("Steps (one action per line; e.g. click: Mini Cart)",
                                      key=f"new_case_steps_{d.name}")
            expected_text = st.text_area("Expected behavior (one check per line)",
                                         key=f"new_case_expected_{d.name}")
            add_case = st.form_submit_button("Add testcase", type="primary", width="stretch")
        if add_case:
            if not title.strip() or not steps_text.strip() or not expected_text.strip():
                st.error("Enter a title, at least one step, and expected behavior.")
            else:
                try:
                    from src.qa_gen.agentic.design_stage import load_cases, render_md
                    from src.qa_gen.agentic.models import Assertion, Step

                    case_set = load_cases(d)
                    next_num = max((int(m.group(1)) for c in case_set.cases
                                    if (m := re.fullmatch(r"C(\d+)", c.id))), default=0) + 1
                    steps = []
                    for line in steps_text.splitlines():
                        action, sep, target = line.partition(":")
                        steps.append(Step(action=(action.strip().lower() if sep else "click"),
                                          target=(target.strip() if sep else line.strip())))
                    assertions = [Assertion(id=f"A{i}", kind="text_contains", expected=line.strip(),
                                            source="task", ref=f"Manually added in run {d.name}", says=line.strip())
                                  for i, line in enumerate(expected_text.splitlines(), 1) if line.strip()]
                    from src.qa_gen.agentic.models import TestCase
                    new_case = TestCase(id=f"C{next_num}", title=title.strip(), type=case_type, priority=priority,
                                        steps=steps, assertions=assertions,
                                        review={"status": "pending_review", "auto_status": "pending_review",
                                                "gate_problems": [], "gate_warnings": [],
                                                "user_decision": {"decision": "added_manually", "note": "Requires code checks before approval."}})
                    case_set.cases.append(new_case)
                    case_set.coverage = {r: list(ids) for r, ids in (case_set.coverage or {}).items()}
                    data = case_set.model_dump(mode="json")
                    (d / "cases.json").write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
                    (d / "cases.md").write_text(render_md(case_set), encoding="utf-8")
                    st.success(f"Added {new_case.id}. It is pending review.")
                    st.rerun()
                except Exception as exc:
                    st.error(f"Could not add testcase: {exc}")
    manual = [c for c in cases if not c.get("automatable", True) and not c.get("needs_clarification")]
    if manual:
        st.caption(f"{len(manual)} manual checks are listed in the case details below the browser review table.")
        cases = [c for c in cases if c not in manual]
    if not cases:
        return
    rows = [{"Approve": (c.get("review") or {}).get("status") == "approved", "ID": c["id"], "Title": c["title"],
             "Checks": CHECK_LABELS.get((c.get("review") or {}).get("auto_status", (c.get("review") or {}).get("status")),
                                        (c.get("review") or {}).get("status")),
             "Your decision": ((c.get("review") or {}).get("user_decision") or {}).get("decision") or "—",
             "Result": VERDICTS.get((verdicts.get(c["id"]) or {}).get("verdict"), ("—",))[0]} for c in cases]
    st.markdown("**No AI judge: tick the cases to run, then save.** Unticked cases are saved as rejected by you. Cases "
                "the code checks rejected, or with an open question, cannot be approved (the reason is shown when you save).")
    editor_key = f"taskrev_{d.name}_{d.stat().st_mtime_ns}"
    ta, tb = st.columns(2)
    if ta.button("Approve all", key=f"task_approve_all_{d.name}", width="stretch"):
        out = apply_decisions(d, {c["id"]: "approve" for c in cases}, note="ui")
        for cid, why in out["refused"].items():
            st.warning(f"{cid} not approved: {why}")
        st.rerun()
    if tb.button("Clear all", key=f"task_clear_all_{d.name}", width="stretch"):
        apply_decisions(d, {c["id"]: "reject" for c in cases}, note="ui")
        st.rerun()
    edited = st.data_editor(pd.DataFrame(rows), hide_index=True, width="stretch", key=editor_key,
                            disabled=["ID", "Title", "Checks", "Your decision", "Result"],
                            column_config={"Approve": st.column_config.CheckboxColumn(width="small")})
    b1, b2, b3 = st.columns(3)
    if b1.button("Save decisions", type="primary", key=f"tasksave_{d.name}", width="stretch"):
        want = {r["ID"]: ("approve" if r["Approve"] else "reject") for r in edited.to_dict("records")}
        out = apply_decisions(d, want, note="ui")
        for cid, why in out["refused"].items():
            st.warning(f"{cid} not approved: {why}")
        st.success(f"Saved: {len(out['changed'])} case(s) changed.")
        if not out["refused"]:
            st.rerun()
    if b2.button("Clear my decisions", key=f"taskreset_{d.name}", width="stretch",
                 help="Forget your decisions: every case goes back to the status the code checks gave it."):
        apply_decisions(d, {c["id"]: "reset" for c in cases})
        st.rerun()
    with_login = st.checkbox("Sign in with saved credentials first", value=False,
                             key=f"task_withlogin_{d.name}", disabled=True,
                             help="Sitecheck runs these checklists in a fresh guest session.")
    selected_browsers = sitecheck_browser_picker(d.name)
    n_ok = sum(1 for c in (read_json(d / "cases.json") or {}).get("cases") or [] if (c.get("review") or {}).get("status") == "approved")
    if b3.button(f"Run the {n_ok} approved case(s)", key=f"taskrun_{d.name}", width="stretch", disabled=busy or not n_ok or not selected_browsers,
                 help="Runs the approved testcase headings through Sitecheck; its report and screenshots appear in the Report tab."):
        start_execute_job(project, d, allow_host=True, test_data=test_data_path(project),
                          auth=AUTH_PROFILE_NAME if with_login else "", browsers=selected_browsers)
        st.session_state["select_run"] = d.name
        st.rerun()
    st.divider()


def view_cases(ctx: Dict[str, Any]) -> None:
    d = ctx["run"]
    if not d:
        st.info(_no_run_hint(ctx))
        return
    running = any(m.get("run_id") == d.name and job_status(m) == "running" for m in jobs_for(ctx["project"]))
    st.subheader("Cases")
    # the stage flow is shown even before cases.json exists (Context/Explore still running, or the run stopped early):
    # it reads each stage's own file, not cases.json, so it is never blank while a run is in progress.
    if ctx.get("kind") == KIND_CATALOGUE:
        render_catalogue_flow(d, running)
    else:
        render_task_flow(d, running)
    cs = read_json(d / "cases.json")
    if not cs:
        st.warning(f"Run `{d.name}` has no cases yet. Stages done: {', '.join(stages_done(d)) or 'none'}.")
        return
    ex = read_json(d / "execution.json") or {}
    verdicts = {c["id"]: c for c in ex.get("cases") or []}
    cases = cs.get("cases") or []

    st.caption(f"Run `{d.name}` · {cs.get('base_url') or ''}")
    st.markdown("**Task:** " + ((cs.get("task") or "").replace("\n\n", "\n\n> ") if cs.get("task") else "—"))
    coverage = (cs.get("validation") or {}).get("area_coverage")
    if coverage:
        st.subheader("Coverage by requested area")
        st.caption("Design counts only. Manual cases require a person and cannot be approved for browser execution.")
        st.dataframe(pd.DataFrame(coverage), hide_index=True, width="stretch")
        for observation in (cs.get("stage") or {}).get("observations", []):
            st.warning(observation)
    for gap in (cs.get("validation") or {}).get("expectation_gaps", []):
        st.warning(gap)
    not_covered = cs.get("not_covered") or []
    if not_covered:
        # a requirement the task or expected behaviour named, with no case and no case even attempted for it: shown
        # up front, not buried in a collapsed expander below the case table, so it is never missed the way it was
        # when 2 of 7 requirements (image gallery, details accordion) silently had no case in a real run.
        st.error(f"⚠️ {len(not_covered)} requirement(s) named in the task/expected behaviour have NO test case, and "
                 "the designer gave a reason instead of writing one. Check the reason is actually true on the site "
                 "before accepting it (a reason can itself be a pipeline gap, e.g. a locator the live probe could not "
                 "find even though the element is really there).")
        st.dataframe(pd.DataFrame(not_covered), hide_index=True, width="stretch")
    status_of = lambda c: (c.get("review") or {}).get("status", "?")
    m = st.columns(5 if not_covered else 4)
    m[0].metric("Cases", len(cases))
    m[1].metric("Approved", sum(status_of(c) == "approved" for c in cases))
    m[2].metric("Pending review", sum(status_of(c) == "pending_review" for c in cases))
    m[3].metric("Rejected", sum(status_of(c).startswith("reject") for c in cases))
    if not_covered:
        m[4].metric("Not covered", len(not_covered))

    if ctx.get("kind") == KIND_CATALOGUE:
        review_run(ctx["project"], d, _job_running(ctx["project"]))
    else:
        task_review_section(ctx["project"], d, cs, verdicts)

    statuses = sorted({status_of(c) for c in cases})
    pick_status = st.multiselect("Review status", statuses, default=statuses)
    shown = [c for c in cases if status_of(c) in pick_status]

    from src.qa_gen.agentic.user_review import requirement_stages, case_stage, STAGE_LABELS

    stage_map = requirement_stages(d)
    stage_of = {c["id"]: case_stage(c.get("requirement_ids") or [], stage_map) for c in shown}
    found_by = {cid: STAGE_LABELS.get(s, "—") if s else "—" for cid, s in stage_of.items()}
    stage_options = sorted(set(found_by.values()))
    if len(stage_options) > 1:  # worth a filter only when a stage (live vs context) is actually known for this run
        pick_stage = st.multiselect("Found by (catalogue mode)", stage_options, default=stage_options)
        shown = [c for c in shown if found_by[c["id"]] in pick_stage]

    st.dataframe(pd.DataFrame([{"ID": c["id"], "Title": c["title"], "Priority": c.get("priority"),
                                "Review": status_of(c), "Found by": found_by.get(c["id"], "—"),
                                "Result": VERDICTS.get((verdicts.get(c["id"]) or {}).get("verdict"), ("—",))[0]} for c in shown]),
                 hide_index=True, width="stretch")

    if (d / "cases.md").exists():
        st.download_button("Download cases.md", (d / "cases.md").read_bytes(), file_name=f"{d.name}-cases.md")


# ----------------------------------------------------------------------------------------------------------------------
# view 3: report
# ----------------------------------------------------------------------------------------------------------------------
GALLERY_COLUMNS = 3
GALLERY_VISIBLE = 6  # tiles in view by default (2 rows of 3); the rest are reached by scrolling


@st.dialog("Screenshot", width="large")
def _show_full_screenshot(path: str, caption: str) -> None:
    st.caption(caption)
    st.image(path, width="stretch")


def _screenshot_gallery(items: List[Tuple[str, str]], key: str) -> None:
    """Tiles of (path, caption), 3 per row. The box shows the first 6 and scrolls for more; a tile's button opens the full image."""
    if not items:
        return
    rows = -(-len(items) // GALLERY_COLUMNS)
    visible_rows = GALLERY_VISIBLE // GALLERY_COLUMNS
    box = st.container(height=420 if rows > visible_rows else "content", border=True)
    with box:
        for r in range(rows):
            cols = st.columns(GALLERY_COLUMNS)
            for c in range(GALLERY_COLUMNS):
                i = r * GALLERY_COLUMNS + c
                if i >= len(items):
                    break
                path, caption = items[i]
                with cols[c]:
                    st.image(path, caption=caption, width="stretch")
                    if st.button("Open full view", key=f"{key}-{i}", width="stretch"):
                        _show_full_screenshot(path, caption)


def _render_screenshots(d: Path, case: Dict[str, Any], case_id: str) -> None:
    """Show a case's screenshots as tiles: the final one, then the per-step ones (paths in `evidence` are relative to the run folder)."""
    ev = case.get("evidence") or {}
    final = ev.get("screenshot")
    step_shots = ev.get("step_screenshots") or {}
    items: List[Tuple[str, str]] = []
    if final and (d / final).is_file():
        items.append((str(d / final), f"{case_id} at the end of the run"))
    keys = sorted(step_shots, key=lambda x: int(x) if str(x).isdigit() else 9999)
    items += [(str(d / step_shots[k]), f"{case_id} · step {k}") for k in keys if (d / step_shots[k]).is_file()]
    _screenshot_gallery(items, f"shots-{case_id}")


def view_report(ctx: Dict[str, Any]) -> None:
    d = ctx["run"]
    if not d:
        st.info(_no_run_hint(ctx))
        return
    ex = read_json(d / "execution.json")
    st.subheader("Report")
    st.caption(f"Run `{d.name}`")
    if (d / "report.json").is_file() and (d / "screenshots").is_dir():
        report = d / "report.md"
        if report.is_file():
            st.markdown(report.read_text(encoding="utf-8"))
        screenshots = sorted(p for p in (d / "screenshots").rglob("*")
                             if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"})
        if screenshots:
            st.markdown(f"**Sitecheck screenshots ({len(screenshots)})**")
            _screenshot_gallery([(str(s), str(s.relative_to(d))) for s in screenshots], "sitecheck-shots")
        b1, b2 = st.columns(2)
        if report.is_file():
            b1.download_button("Download report.md", report.read_bytes(), file_name=f"{d.name}-report.md", width="stretch")
        b2.download_button("Download Sitecheck report.json", (d / "report.json").read_bytes(),
                           file_name=f"{d.name}-report.json", width="stretch")
        return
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
        with st.expander("Report written by the AI (report.md)" if is_catalogue_run(d) else "Full report (report.md)", expanded=is_catalogue_run(d)):
            st.markdown(report.read_text(encoding="utf-8"))
        b1, b2 = st.columns(2)
        b1.download_button("Download report.md", report.read_bytes(), file_name=f"{d.name}-report.md", width="stretch")
        b2.download_button("Download execution.json", (d / "execution.json").read_bytes(), file_name=f"{d.name}-execution.json",
                           width="stretch")


# ----------------------------------------------------------------------------------------------------------------------
# view: catalogue (one page / functionality against the QA catalogues + its live behaviour; approve; run the approved)
# ----------------------------------------------------------------------------------------------------------------------
# Catalogue flow as the user sees it: Live explore + Context -> Design -> (your approval) -> Execute -> Report. The UI map and the live probe
# still run inside the generation job (they feed the design) but are not shown as steps of their own.
REPORT, APPROVAL = "Report", "Your approval"
CATALOGUE_STAGES = [BROWSE, RULES, WRITE]
CATALOGUE_HIDDEN = (ELEMENTS, CHECK_SITE)
STAGE_FILES[WRITE] = "cases.json"
STAGE_FILES[REPORT] = "report.md"
STAGE_FILES[RERUN] = "previous.json"  # a retest: the saved approved cases run again first
# Status of a case before your decision (code gates only, no AI judge).
CHECK_LABELS = {"pending_review": "passed the checks", "rejected_by_checks": "failed the checks",
                "needs_clarification": "open question", "approved": "approved"}


def _spawn(stem: Path, cmd: List[str], meta: Dict[str, Any]) -> Dict[str, Any]:
    """Start `cmd` in the background like `start_job` (exit-code file, job json), its output appended to GENERAL_LOG."""
    stem.with_suffix(".exit").unlink(missing_ok=True)
    proc = _popen_logged(cmd, GENERAL_LOG, stem.with_suffix(".exit"), stem.name, meta.get("task") or stem.name)
    meta = {**meta, "pid": proc.pid, "started": time.time(), "stem": str(stem), "log": str(GENERAL_LOG)}
    stem.with_suffix(".json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    _procs()[stem.name] = proc
    return meta


def start_catalogue_job(project: str, site: str, area: str, page: str, items: List[str], *, catalogues: List[str],
                        allow_host: bool, allow_writes: bool, with_login: bool, retest: bool = False,
                        fresh: bool = False, test_data: Optional[Path] = None) -> Dict[str, Any]:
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
    if test_data:
        cmd.append(f"--test-data={test_data}")
    stages = ([RERUN] if retest and not fresh else []) + list(CATALOGUE_STAGES)
    return _spawn(JOBS / f"{project}__{run_id}", cmd, {
        "project": project, "run_id": run_id, "url": url, "task": f"Catalogue: {area_obj.label} ({url})", "expected": "",
        "execute": False, "probe": True, "stages": stages, "kind": "catalogue", "allow_host": allow_host})


def start_execute_job(project: str, run_dir: Path, *, allow_host: bool, auth: str = "", test_data: Optional[Path] = None,
                      browsers: Optional[List[str]] = None) -> Dict[str, Any]:
    cs = read_json(run_dir / "cases.json") or {}
    host = urlsplit(cs.get("base_url") or "").hostname
    cmd = [sys.executable, str(ROOT / "qa_kb.py"), "testgen-execute", f"--run={run_dir}", f"--project={project}"]
    if allow_host and host:
        cmd.append(f"--allow-host={host}")
    if browsers:
        cmd.append(f"--browsers={','.join(browsers)}")
    if auth.strip():
        cmd.append(f"--auth={auth.strip()}")
    return _spawn(JOBS / f"{project}__{run_dir.name}__exec", cmd, {
        "project": project, "run_id": run_dir.name, "url": cs.get("base_url") or "", "task": f"Run the approved cases of {run_dir.name}",
        "expected": "", "execute": True, "probe": False, "stages": [RUN, REPORT], "kind": "execute"})


def _job_running(project: str) -> bool:
    return any(job_status(m) == "running" for m in jobs_for(project))


def _flow_states(done: List[tuple], running: bool) -> List[tuple]:
    """Turn an ordered [(label, is_done), ...] list into [(label, state), ...] -- done | now | waiting_you | next --
    the first not-done entry is "current" (waiting_you for the Approval step, else now/next), everything after it "next"."""
    out, current = [], False
    for label, ok in done:
        if ok:
            out.append((label, "done"))
        elif not current:
            current = True
            out.append((label, "waiting_you" if label == APPROVAL and not running else "now" if running else "next"))
        else:
            out.append((label, "next"))
    return out


def catalogue_flow(d: Path, running: bool) -> List[tuple]:
    """The steps of a catalogue run as (label, state). Read from the files the pipeline leaves. No box for UI map
    (the explore stage): it still runs (Design needs its `ui_map.json`), but catalogue mode already explores the live
    page itself first (BROWSE, Playwright MCP), so this strip shows no separate code-based mapping step for it either
    -- and the pipeline (`fold_explore_stage=True`) does not count it in its own "Stage N/M" log lines, so the two
    stay in sync: context, design give 2 boxes here, matching the log's n=2 (catalogue never asks for the live probe
    either, so there is no box for that)."""
    cs = read_json(d / "cases.json") or {}
    decided = any((c.get("review") or {}).get("user_decision") for c in cs.get("cases") or [])
    return _flow_states([(BROWSE, (d / "live_explore.json").exists()), (RULES, (d / "requirements.json").exists()),
                          (WRITE, (d / "cases.json").exists()), (APPROVAL, decided),
                          (RUN, (d / "execution.json").exists() or (d / "report.json").exists()),
                          (REPORT, (d / "report.md").exists())], running)


def task_flow(d: Path, running: bool) -> List[tuple]:
    """The steps of a regular-task run as (label, state). Task mode runs Context before Explore/Live probe -- the
    opposite order of catalogue mode -- and never writes live_explore.json, so it needs its own file checks. One box
    per stage the log counts ("Stage N/M" in the terminal: context, explore, live probe, design = 4): Explore and the
    live probe used to be folded into a single "Live explore" box, so the log's "Stage 4/4 · Design" landed on what
    looked like this strip's 3rd box."""
    cs = read_json(d / "cases.json") or {}
    decided = any((c.get("review") or {}).get("user_decision") for c in cs.get("cases") or [])
    return _flow_states([(RULES, (d / "requirements.json").exists()), (ELEMENTS, (d / "ui_map.json").exists()),
                          (CHECK_SITE, (d / "live_probe.json").exists()), (WRITE, (d / "cases.json").exists()),
                          (APPROVAL, decided), (RUN, (d / "execution.json").exists() or (d / "report.json").exists()),
                          (REPORT, (d / "report.md").exists())], running)


def _render_flow(flow: List[tuple]) -> None:
    icons = {"done": "✅", "now": "⏳", "waiting_you": "", "next": "○"}
    # APPROVAL is the one step with no file of its own (`decided`, not a stage file): its label should say what state it
    # is actually in, not repeat "Your approval" under every icon from done to still-to-come.
    approval_text = {"done": "Approved", "waiting_you": "Required approval"}
    for_state = lambda label, state: approval_text.get(state, "Approval") if label == APPROVAL else label
    cols = st.columns(len(flow), gap="medium")
    for col, (label, state) in zip(cols, flow):
        text = for_state(label, state)
        if state == "waiting_you":
            # fit-content so the red box hugs the text (only a hair of padding beyond it), not the whole column
            inner = (f"<div style='display:inline-block;width:fit-content;border:2px solid #e03131;"
                     f"border-radius:6px;padding:0.3em;'><b>{text}</b></div>")
        elif state == "next":
            inner = f"<span style='color:gray'>{icons[state]} {text}</span>"
        else:
            inner = f"<b>{icons[state]} {text}</b>"
        # every column is the same width regardless of its label's length, so without centering, shorter and longer
        # labels line up flush-left and the row reads as uneven spacing rather than six equal steps. Markdown shortcodes
        # (:gray[], **bold**) do not render once nested inside a raw HTML block, so this uses plain HTML throughout.
        col.markdown(f"<div style='text-align:center'>{inner}</div>", unsafe_allow_html=True)


def render_catalogue_flow(d: Path, running: bool) -> None:
    _render_flow(catalogue_flow(d, running))


def render_task_flow(d: Path, running: bool) -> None:
    _render_flow(task_flow(d, running))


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
    has_login = has_login_profile(project)
    with_login = o3.checkbox("Test with login credentials", value=False, key=f"cat_login_{project}", disabled=not has_login,
                             help="Adds rows that need a logged-in customer, using the \"Sign in\" credentials saved on the "
                             "Settings page (you still pick whether to actually sign in when you run the approved cases)."
                             if has_login else "Save a login URL, a username and a password under \"Sign in\" on the "
                             "Settings page to use this.")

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
                f"{len(no)} rejected case(s), which never run. New cases are generated for what changed: behaviour of "
                "the live page that is new or different, code changed since then that reaches this page, and whichever "
                "catalogue checks you tick below.")
        with st.expander(f"Saved cases for this page ({len(ok) + len(no)})"):
            st.dataframe(pd.DataFrame([{"Decision": c["decision"], "ID": c["id"], "Title": c.get("title"),
                                        "From run": c["run"]} for c in ok + no]), hide_index=True, width="stretch")
        fresh = st.checkbox("Start over: ignore the saved cases", value=False, key=f"cat_fresh_{project}_{area}",
                            help="Generate for every ticked check and every behaviour of the page; the saved cases do not run.")

    # ---- 2. which catalogue rows -------------------------------------------------------------------------------------
    try:
        sel = cat.select_items(area, catalogues=catalogues or list(cat.DEFAULT_CATALOGUES), allow_writes=allow_writes,
                               have=cat.run_has(allow_writes=allow_writes, auth=with_login))
    except ValueError as exc:
        st.error(str(exc))
        return
    chosen = {it.id for it in sel["chosen"]}
    st.markdown(f"**Catalogue checks for {a.label}:** {len(sel['usable'])} can be generated here, "
                f"{len(sel['skipped'])} cannot (listed below). The recommended ones are ticked; tick as many as you want.")
    table = pd.DataFrame([{"Use": it.id in chosen, "ID": it.id, "Check": it.name, "Pass when": it.pass_,
                           "Priority": it.priority, "Only if present": it.conditional,
                           "Scope": "this page" if "any" not in it.areas else "any page"} for it in sel["usable"]])
    edited = st.data_editor(table, hide_index=True, width="stretch",
                            key=f"cat_rows_{project}_{area}_{allow_writes}_{with_login}",
                            disabled=["ID", "Check", "Pass when", "Priority", "Only if present", "Scope"],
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
        st.session_state[f"want_login_{project}"] = with_login
        try:
            meta = start_catalogue_job(project, site, area, rel_page, picked, catalogues=catalogues, allow_host=True,
                                       allow_writes=allow_writes, with_login=with_login, retest=bool(suite), fresh=fresh,
                                       test_data=test_data_path(project))
        except (ValueError, KeyError) as exc:
            st.error(str(exc))
        else:
            st.session_state["select_run"] = meta["run_id"]
            st.rerun()

    jobs = [m for m in jobs_for(project) if m.get("kind") in ("catalogue", "execute")]
    d = ctx["run"]
    job = next((m for m in jobs if d and m.get("run_id") == d.name), None)  # the job of the run picked in the sidebar
    if d:
        st.divider()
        st.markdown(f"**Run · {d.name}**")
        # the full six-stage picture, like the Tasks page; the job's own strip below (show_stages=False) would
        # otherwise only list the stages *that job* runs and duplicate it
        render_catalogue_flow(d, bool(job and job_status(job) == "running"))
    if job:
        live_job_panel(Path(job["stem"]).name, "catalogue", show_stages=False)


def review_run(project: str, d: Path, busy: bool) -> None:
    from src.qa_gen.agentic.user_review import apply_decisions, requirement_stages, case_stage, STAGE_LABELS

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
    if meta.get("exploration_warning"):
        st.error(f"\"{BROWSE}\": {meta['exploration_warning']}")
    elif ex_info and not meta.get("behaviours"):
        st.caption(f"\"{BROWSE}\" recorded no behaviour: {ex_info.get('stop_reason') or 'the page had nothing new to see'}")
    if not cs:
        st.info("No cases yet: the run is still going, or it stopped before the design stage (see the job log above).")
        return
    cases = cs.get("cases") or []
    ex = read_json(d / "execution.json") or {}
    verdicts = {c["id"]: c for c in ex.get("cases") or []}
    stages = requirement_stages(d)
    rows, differs = [], {}
    for c in cases:
        rv = c.get("review") or {}
        auto = rv.get("auto_status", rv.get("status"))
        live = [w["detail"] for w in rv.get("gate_warnings") or [] if w.get("code") == "live_page_differs"]
        if live:
            differs[c["id"]] = live
        stage = case_stage(c.get("requirement_ids") or [], stages)
        rows.append({"Approve": rv.get("status") == "approved", "ID": c["id"], "Title": c["title"],
                     "Found by": STAGE_LABELS.get(stage, "—") if stage else "—",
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
    found_options = sorted({r["Found by"] for r in rows})
    if len(found_options) > 1:
        pick_found = st.multiselect("Found by", found_options, default=found_options,
                                    help="Live: the live explorer actually saw this on the page. Context: from the QA "
                                    "catalogue, checked against the code. Mixed: a case that cites both.",
                                    key=f"found_by_{d.name}")
        rows = [r for r in rows if r["Found by"] in pick_found]
    st.caption(f"{sum(1 for r in rows if r['Found by'].startswith('live'))} from the live explorer, "
               f"{sum(1 for r in rows if r['Found by'].startswith('context'))} from context, "
               f"{sum(1 for r in rows if r['Found by'].startswith('live + context'))} from both.")
    editor_key = f"rev_{d.name}_{d.stat().st_mtime_ns}"
    ta, tb = st.columns(2)
    if ta.button("Approve all", key=f"approve_all_{d.name}", width="stretch"):
        out = apply_decisions(d, {c["id"]: "approve" for c in cases}, note="ui")
        for cid, why in out["refused"].items():
            st.warning(f"{cid} not approved: {why}")
        st.rerun()
    if tb.button("Clear all", key=f"clear_all_{d.name}", width="stretch"):
        apply_decisions(d, {c["id"]: "reject" for c in cases}, note="ui")
        st.rerun()
    edited = st.data_editor(pd.DataFrame(rows), hide_index=True, width="stretch", key=editor_key,
                            disabled=["ID", "Title", "Found by", "Checks", "Your decision", "Result"],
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
    with_login = st.checkbox("Sign in with saved credentials first", value=False,
                             key=f"cat_withlogin_{d.name}", disabled=True,
                             help="Sitecheck runs these checklists in a fresh guest session.")
    selected_browsers = sitecheck_browser_picker(d.name)
    n_ok = sum(1 for c in (read_json(d / "cases.json") or {}).get("cases") or [] if (c.get("review") or {}).get("status") == "approved")
    if b3.button(f"Run the {n_ok} approved case(s)", key=f"run_{d.name}", width="stretch", disabled=busy or not n_ok or not selected_browsers,
                 help="Runs the approved testcase headings through Sitecheck; its report and screenshots appear in the Report tab."):
        # Sitecheck runs the approved testcase checklist in fresh guest browser sessions.
        start_execute_job(project, d, allow_host=True, test_data=test_data_path(project),
                          auth=AUTH_PROFILE_NAME if with_login else "", browsers=selected_browsers)
        st.session_state["select_run"] = d.name
        st.rerun()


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
        if src.get("error"):
            st.warning(f"{src['run']}: {src['error']}")
        for cid in src.get("cases") or []:
            c, v = cases.get(cid) or {"id": cid, "title": "?"}, ex.get(cid) or {}
            rows.append({"From run": src["run"], "ID": cid, "Title": c.get("title"),
                         "Result": VERDICTS.get(v.get("verdict"), ("—",))[0], "Reason": v.get("reason") or ""})
            details.append((src["run"], c, v or None))
        for lo in src.get("left_out") or []:
            rows.append({"From run": src["run"], "ID": lo["id"], "Title": "", "Result": "not run", "Reason": lo["why"]})
    counts = prev.get("counts") or {}
    m = st.columns(4)
    m[0].metric("Ran again", prev.get("cases", 0))
    m[1].metric("Passed", counts.get("pass", 0))
    m[2].metric("Failed", sum(v for k, v in counts.items() if k.startswith("fail")))
    m[3].metric("Rejected, not run", prev.get("rejected_not_run", 0))
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    for run, c, v in details:
        with st.expander(f"{run} · {c.get('id')} · {c.get('title')}"):
            render_case(c, v)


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


def view_site_context(ctx: Dict[str, Any]) -> None:
    """Free text about the site, saved per project; the researcher reads it on every task run of that project."""
    from src.qa_gen.agentic.site_context import estimated_tokens, load_site_context, save_site_context, WARN_TOKENS

    project = ctx["project"]
    st.subheader(f"Site context · {project}")
    st.caption("Describe the site in your own words: its pages, flows, rules, roles, quirks. It is added to the "
               "requirements prompt for every task run of this project. No length limit here.")
    key = f"site_context_{project}"
    if key not in st.session_state:
        st.session_state[key] = load_site_context(project)
    text = st.text_area("Site context", key=key, height=420, label_visibility="collapsed",
                        placeholder="Example: The store sells outdoor gear. Guests can check out without an account. "
                                    "Free shipping starts at 75 EUR. Returns are accepted for 30 days.")
    tokens = estimated_tokens(text)
    if tokens > WARN_TOKENS:
        st.warning(f"About {tokens:,} tokens (estimate). This may be more than the researcher model can read; the run "
                   "may fail. Shorten the text if that happens.")
    else:
        st.caption(f"About {tokens:,} tokens (estimate) · {len(text):,} characters")
    if st.button("Save site context", type="primary", key=f"save_{key}"):
        save_site_context(project, text)
        st.success("Saved. Runs started from now on use this text." if text.strip()
                   else "Cleared. Runs started from now on use no site context.")


def page_tasks() -> None:
    t_run, t_cases, t_context, t_report = st.tabs(["Start a run", "Cases", "Site context", "Report"])
    with t_run:
        if ctx["project"]:
            view_projects(ctx)
        else:
            st.info("No project yet. Add one on the Projects page.")
    with t_cases:
        view_cases(ctx)
    with t_context:
        if ctx["project"]:
            view_site_context(ctx)
        else:
            st.info("No project yet. Add one on the Projects page.")
    with t_report:
        view_report(ctx)


def page_catalogue() -> None:
    t_test, t_cases, t_report = st.tabs(["Test a page", "Cases", "Report"])
    with t_test:
        if ctx["project"]:
            view_catalogue(ctx)
        else:
            st.info("No project yet. Add one on the Projects page.")
    with t_cases:
        view_cases(ctx)
    with t_report:
        view_report(ctx)


def page_projects() -> None:
    view_project_list(ctx)
    st.divider()
    view_history(ctx["project"])


def page_settings() -> None:
    view_settings(ctx)


page = st.navigation([st.Page(page_projects, title="Projects", url_path="projects", default=True),
                      st.Page(page_tasks, title="Tasks", url_path="tasks"),
                      st.Page(page_catalogue, title="Catalogue", url_path="catalogue"),
                      st.Page(page_settings, title="Settings", url_path="settings", icon="🔑")], position="top")
ctx = sidebar({"Catalogue": KIND_CATALOGUE, "Projects": KIND_PROJECTS, "Settings": KIND_PROJECTS}.get(page.title, KIND_TASK))
page.run()
