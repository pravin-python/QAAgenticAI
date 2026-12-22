from __future__ import annotations

"""Stage 5 (Executor): run the approved test cases of a run folder on the site and give every case a verdict.

The executor is an AI agent that drives the site through Playwright MCP, one fresh browser per case (`mcp_exec`). No Playwright
spec or test file is generated or run anywhere. This module is the stage's entry point and what it shares: which cases run
(`decide_cases`), the settings, the test data, the one login, carrying verdicts over with `--only`, and the input hashes. The
agent only reports what it saw and cites the browser call that shows it; `mcp_evidence` re-checks every claim against the saved
evidence and gives the verdict:

    pass              every step and check held, and code confirmed each claim from the saved page
    fail_app_bug      the steps ran and code confirmed a mismatch with the task / code, or the page itself answered 4xx / 5xx
    fail_test_defect  the case is at fault (kept for the report; the executor decides it only from evidence)
    fail_needs_review a step or check could not be backed by evidence: a person must look
    blocked           could not be run: missing test data, writes data, destructive click refused, login failed, the first page
                      unreachable, a host or write refused by the guard, or a question for a person is open
    skipped           not automatable, not approved by the review, or not in `--only`

Outputs in the run folder: `artifacts/<case>/` (evidence), `execution.json` (for the next agent) and `report.md` (for people).
Secrets (`exec_data`) never reach any of them: every text file the run wrote is redacted at the end, also when the run failed.
`cases.csv` and `judge.json` are never written here.
"""

import hashlib
import json
import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence
from urllib.parse import urlsplit

VERDICTS = ("pass", "fail_app_bug", "fail_test_defect", "fail_needs_review", "blocked", "skipped")
FAILING = ("fail_app_bug", "fail_test_defect", "fail_needs_review")
DEFAULT_TIMEOUT_S = 1800  # a child process (the login); env QA_EXEC_TIMEOUT overrides
LOG_LIMIT = 400_000  # bytes of child-process output kept in the logs
STEP_INDEX_BASE = 1  # `failed_step["i"]` counts the case's steps from 1 (mcp_exec: enumerate(case.steps, 1))


def find_npx() -> str:
    """The path of `npx`, or "". On Windows this is `npx.cmd` (a bare "npx" cannot be started). A program started before Node.js was
    installed keeps the PATH it was launched with (an editor terminal keeps it until the whole editor restarts), so the usual install
    folders are searched too, and the folder found is put on this process's PATH so npx can find its own `node`."""
    import shutil

    found = shutil.which("npx")
    if not found:
        homes = [os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"),
                 os.path.join(os.environ.get("LOCALAPPDATA") or "", "Programs"), os.environ.get("NVM_SYMLINK")]
        for home in homes:
            for folder in ([os.path.join(home, "nodejs")] if home and os.path.basename(home) != "nodejs" else [home] if home else []):
                for name in ("npx.cmd", "npx.exe", "npx"):
                    if os.path.isfile(os.path.join(folder, name)):
                        found = os.path.join(folder, name)
                        break
                if found:
                    break
            if found:
                break
    if found:
        folder = os.path.dirname(found)
        if folder and folder.lower() not in [x.lower() for x in os.environ.get("PATH", "").split(os.pathsep)]:
            os.environ["PATH"] = folder + os.pathsep + os.environ.get("PATH", "")
    return found or ""


class ExecuteError(ValueError):
    """A usage problem found before any browser starts (no cases.json, unknown case id, unknown auth profile ...)."""


@dataclass
class RunnerResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    duration_s: float = 0.0


def safe_name(case_id: str) -> str:
    """A case id as a file / folder name (C1, R2-C3 stay as they are)."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(case_id)).strip("._") or "case"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _origin(url: str) -> str:
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}" if p.scheme and p.netloc else url.rstrip("/")


def _ed():
    from src.qa_gen.agentic import exec_data

    return exec_data


def _verdict(verdict: str, reason: str, confidence: str = "high", *, blocked_kind: Optional[str] = None, flaky: bool = False,
             failed_step: Optional[Dict[str, Any]] = None, failed_asserts: Optional[List[Dict[str, Any]]] = None,
             hints: Optional[List[str]] = None) -> Dict[str, Any]:
    return {"verdict": verdict, "reason": reason, "confidence": confidence, "blocked_kind": blocked_kind, "flaky": flaky,
            "failed_step": failed_step, "failed_asserts": failed_asserts or [], "hints": hints or []}


def decide_cases(cases: Sequence[Any], *, only: Optional[Sequence[str]], allow_writes: bool,
                 missing: Dict[str, List[str]], login_missing: Sequence[str] = ()) -> Dict[str, Dict[str, Any]]:
    """case id -> `{"state": "runnable"}` or a final verdict dict (skipped / blocked) with the exact reason. Order of checks:
    not selected, question open, not automatable, not approved, writes data, missing test data."""
    wanted = {o.strip() for o in only or [] if o and o.strip()}
    out: Dict[str, Dict[str, Any]] = {}
    for c in cases:
        status = (c.review or {}).get("status")
        if wanted and c.id not in wanted:
            out[c.id] = _verdict("skipped", "not selected (--only)")
        elif status == "needs_clarification" or c.needs_clarification:
            # before "not automatable": the design gates mark every case with a question not automatable, which hid the
            # question from the report (seen live: "C2 SKIPPED, not automatable" for "is View All expected here?")
            out[c.id] = _verdict("blocked", f"needs clarification: {c.needs_clarification or 'a question is open'}",
                                 blocked_kind="clarification")
        elif not c.automatable:
            out[c.id] = _verdict("skipped", "not automatable")
        elif status != "approved":
            out[c.id] = _verdict("skipped", f"review status is {status or 'missing'}, not approved")
        elif c.writes_data and not allow_writes:
            out[c.id] = _verdict("blocked", "writes data: needs --allow-writes (test environments only)", blocked_kind="writes")
        elif missing.get(c.id) or login_missing:
            names = list(missing.get(c.id) or []) + [n for n in login_missing if n not in (missing.get(c.id) or [])]
            out[c.id] = _verdict("blocked", "needs test data " + ", ".join(names), blocked_kind="data")
        else:
            out[c.id] = {"state": "runnable"}
    return out


def _int(v: Any) -> Optional[int]:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _case_step(case: Any, i: Optional[int]) -> Any:
    if i is None:
        return None
    k = i - STEP_INDEX_BASE
    steps = getattr(case, "steps", None) or []
    return steps[k] if 0 <= k < len(steps) else None


def _fc():
    from src.qa_gen.agentic import failure_cause

    return failure_cause


def default_runner(cmd: List[str], *, cwd: Path, env: Dict[str, str], timeout: float) -> RunnerResult:
    """Run `cmd` in its own process group with a hard timeout (the whole group is killed), output captured, nothing printed."""
    t0 = time.monotonic()
    p = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         encoding="utf-8", errors="replace", start_new_session=True)
    timed_out = False
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        if os.name == "nt":
            # Windows has no killpg or SIGKILL. Stop browser descendants as well.
            try:
                subprocess.run(["taskkill.exe", "/PID", str(p.pid), "/T", "/F"],
                               capture_output=True, timeout=5, check=True)
            except (OSError, subprocess.SubprocessError):
                p.kill()
            out, err = p.communicate(timeout=5)
            return RunnerResult(p.returncode, out or "", err or "", True, round(time.monotonic() - t0, 2))
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(p.pid, sig)
            except (ProcessLookupError, PermissionError):
                break
            try:
                out, err = p.communicate(timeout=5)
                break
            except subprocess.TimeoutExpired:
                continue
        else:
            out, err = "", ""
        if p.poll() is None:
            out, err = "", ""
    return RunnerResult(p.returncode if p.returncode is not None else -9, out or "", err or "", timed_out,
                        round(time.monotonic() - t0, 2))


def _as_runner_result(r: Any) -> RunnerResult:
    if isinstance(r, RunnerResult):
        return r
    if isinstance(r, tuple):
        return RunnerResult(*r)
    if isinstance(r, dict):
        return RunnerResult(r.get("returncode", 0), r.get("stdout", ""), r.get("stderr", ""), bool(r.get("timed_out")),
                            r.get("duration_s", 0.0))
    return RunnerResult(getattr(r, "returncode", 0), getattr(r, "stdout", "") or "", getattr(r, "stderr", "") or "",
                        bool(getattr(r, "timed_out", False)), getattr(r, "duration_s", 0.0) or 0.0)


def _timeout_seconds() -> float:
    try:
        return max(5.0, float(os.getenv("QA_EXEC_TIMEOUT") or DEFAULT_TIMEOUT_S))
    except ValueError:
        return float(DEFAULT_TIMEOUT_S)


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def redact_run_files(run_dir: Path, exec_data: Any) -> int:
    """`redact_dir` on the run folder (every text file the run wrote; the symlinked node_modules is not followed)."""
    try:
        return len(_ed().redact_dir(run_dir, exec_data))
    except Exception:
        return 0


def write_paths(settings: Any, exec_data: Any) -> List[str]:
    """Where a run without --allow-writes may still post: `execute.write_paths` of testgen.yaml plus the login URL of every
    auth profile of the test data (a case that signs in through the form posts its login, which changes no store data)."""
    out = [str(x) for x in getattr(settings, "write_paths", None) or []]
    for prof in (getattr(exec_data, "auth_profiles", None) or {}).values():
        raw = str(getattr(prof, "login_url", "") or "")
        path = (urlsplit(raw).path if "://" in raw else raw.split("?", 1)[0]).rstrip("/")
        if path and path != "/":
            out.append(path)
    return sorted(set(out))


def _clean_previous(run_dir: Path, ids: Iterable[str]) -> None:
    """Remove the evidence an earlier run left for these cases (it would be read as part of this one)."""
    import shutil

    for cid in ids:
        d = run_dir / "artifacts" / safe_name(cid)
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)


def run_execute(run_dir: Path, *, base_url: Optional[str] = None, test_data: Optional[Path] = None, auth: Optional[str] = None,
                allow_hosts: Sequence[str] = (), allow_writes: bool = False, only: Optional[Sequence[str]] = None,
                headed: bool = False, fresh_login: bool = False, project: Optional[str] = None,
                runner: Optional[Callable[..., Any]] = None, mcp_options: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Stage 5: run the approved cases of `run_dir` with the MCP executor and write `execution.json` and `report.md`. See the
    module docstring. Raises `ExecuteError` / `ExecutionSafetyError` for usage problems before any browser starts. `runner(cmd,
    cwd=, env=, timeout=)` replaces the login script's process (tests); `mcp_options` (driver, tool_factory, provider_name,
    model_name, seconds, progress) are for tests and offline replays."""
    from src.execution.browser_session import validate_target_url
    from src.qa_gen.agentic import mcp_exec
    from src.qa_gen.agentic.design_stage import load_cases
    from src.qa_gen.agentic.report import render_report

    ed = _ed()
    run_dir = Path(run_dir)
    run_dir = run_dir.parent if run_dir.is_file() else run_dir
    # absolute: `_run_one` passes paths under `run_dir` (e.g. `guard_file`) to the MCP server as a CLI arg while also
    # setting the server's cwd to a directory under `run_dir` -- a relative `run_dir` doubles into the server's resolved path
    run_dir = run_dir.resolve()
    if not (run_dir / "cases.json").is_file():
        raise ExecuteError(f"No cases.json in {run_dir}. Run testgen-design first.")
    started = time.monotonic()
    t_start = _now()
    case_set = load_cases(run_dir)
    ids = [c.id for c in case_set.cases]
    wanted = [o.strip() for o in only or [] if o and o.strip()]
    unknown = [o for o in wanted if o not in ids]
    if unknown:
        raise ExecuteError(f"--only names unknown case id(s): {', '.join(unknown)} (the run has {', '.join(ids)})")

    project_id = project or case_set.project
    settings = ed.load_exec_settings(project_id)
    base = (base_url or getattr(settings, "base_url", None) or (_origin(case_set.base_url) if case_set.base_url else "")).strip()
    if not base:
        raise ExecuteError("No site URL: pass --url, or set base_url in cases.json / testgen.yaml.")
    hosts = sorted({h.strip().lower() for h in [*(getattr(settings, "allowed_hosts", None) or []), *allow_hosts] if h and h.strip()})
    base = validate_target_url(base, hosts)  # raises before any browser starts
    (run_dir / "executor.md").write_text(render_executor_checklist(case_set, base), encoding="utf-8")
    host = (urlsplit(base).hostname or "").lower()
    allowed_hosts = sorted({host, *hosts})
    allow_writes = bool(allow_writes or getattr(settings, "allow_writes", False))

    td = Path(test_data) if test_data else None
    src = (case_set.test_data or {}).get("source")
    if td is None and src:  # the path the design stage was given: relative to where it ran, or to the run folder
        td = next((p for p in (Path(str(src)), run_dir / str(src)) if p.is_file()), None)
    if td is not None and not td.is_file():
        raise ExecuteError(f"Test data file not found: {td}")
    exec_data = ed.load_exec_data(td)
    for k, v in sorted(((case_set.test_data or {}).get("data") or {}).items()):  # values the designer saw (never secrets)
        if isinstance(v, (str, int, float)) and not isinstance(v, bool):
            exec_data.data.setdefault(str(k), str(v))

    auth_name = auth or getattr(settings, "auth", None)
    profile = None
    login_missing: List[str] = []
    if auth_name:
        profile = exec_data.auth_profiles.get(auth_name)
        if profile is None:
            have = ", ".join(sorted(exec_data.auth_profiles)) or "none"
            raise ExecuteError(f"Unknown auth profile {auth_name!r} (test data defines: {have}).")
        login_missing = ed.profile_missing(profile, exec_data)

    opts = dict(mcp_options or {})
    report_ask = opts.pop("report_ask", None)  # replaces the model that writes a catalogue run's report (tests)
    try:
        res = mcp_exec.execute_mcp(run_dir, case_set, settings=settings, base=base, allowed_hosts=allowed_hosts,
                                   allow_writes=allow_writes, exec_data=exec_data, profile=profile, login_missing=login_missing,
                                   only=wanted, headed=headed, fresh_login=fresh_login, t_start=t_start, started=started,
                                   test_data=td, project_id=project_id, ed=ed, render_report=render_report, login_runner=runner,
                                   **opts)
        if (run_dir / "catalogue.json").is_file() and (run_dir / "execution.json").is_file() and res.get("mode") == "executed":
            # a catalogue run has no expected behaviour from the user, so its report is written by the AI (see ai_report)
            from src.qa_gen.agentic import ai_report

            res["ai_report"] = ai_report.write_ai_report(run_dir, redact=lambda t: ed.redact(t, exec_data),
                                                         ask=report_ask, model_label=ai_report.model_label())
        return res
    finally:
        redact_run_files(run_dir, exec_data)  # also when the run failed or raised

def failed_requirements(case: Any, row: Dict[str, Any], ctx: Any, facts: Sequence[Any]) -> Optional[List[str]]:
    """The requirements of a multi-requirement case that its failure is about: those of the failed checks' facts and UI
    targets (a failed step: its target's). None when it cannot be narrowed (one requirement, or nothing names one): then
    the failure counts against every requirement of the case. Seen live: a case for "URL updated" and "term kept in the
    field" failed on the field and the report marked both requirements failing."""
    own = list(getattr(case, "requirement_ids", None) or [])
    if len(own) < 2:
        return None
    by_fact = {}
    for f in facts or []:
        f = f if isinstance(f, dict) else f.model_dump()
        by_fact[f.get("id")] = set(f.get("requirement_ids") or [])
    by_aid = {a.id: a for a in getattr(case, "assertions", None) or []}
    found: set = set()
    refs = []
    for fa in row.get("failed_asserts") or []:
        a = by_aid.get(fa.get("id"))
        if a is not None:
            refs.append((a.target, a.locator, a.fact))
    fs = row.get("failed_step") or {}
    cs_ = _case_step(case, _int(fs.get("i"))) if fs else None
    if cs_ is not None:
        refs.append((getattr(cs_, "target", None), getattr(cs_, "locator", None), None))
    for target, locator, fact in refs:
        reqs = set(by_fact.get(fact) or ())
        t = ctx.target_of(target, locator) if ctx is not None and (target or locator) else None
        if t is not None:
            reqs |= set(t.get("requirement_ids") or [])
        reqs &= set(own)
        if not reqs:
            return None  # one failed check names no requirement of the case: no narrowing
        found |= reqs
    return sorted(found) if found and found != set(own) else None


def _carried(row: Dict[str, Any], previous: Any, only: Sequence[str]) -> Optional[Dict[str, Any]]:
    """With --only, a case that was not selected keeps its verdict of the previous run when the case did not change since
    (same content hash): one rerun never erases the other results. The row says it was carried over."""
    if not previous or row["id"] in set(only or ()) or row.get("reason") != "not selected (--only)":
        return None
    old = next((r for r in previous.get("cases") or [] if r.get("id") == row["id"]), None)
    if not old or not old.get("case_hash") or old.get("case_hash") != row.get("case_hash"):
        return None
    if old.get("reason") == "not selected (--only)":
        return None
    if old.get("verdict") == "skipped":  # not run then either (not approved, not automatable): its reason still holds
        return dict(old)
    when = old.get("carried_from") or (previous.get("timings") or {}).get("finished")
    return {**old, "carried_from": when, "reason": f"{old.get('reason')} (from the run of {when}, not run again)"
            if not old.get("carried_from") else old.get("reason")}


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    except (OSError, ValueError):
        return None


def _file_sha(path: Path) -> Optional[str]:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16] if path.is_file() else None
    except OSError:
        return None


def run_inputs(run_dir: Path, case_set: Any) -> Dict[str, Any]:
    """What an execution was made from: hashes of `cases.json` / `ui_map.json` and of every case's content (the design
    stage's `content_hash`), and whether the UI map was checked on the live site. The report compares them with the files
    it is rendered from, so a re-designed or re-explored run never shows old verdicts under new cases."""
    from src.qa_gen.agentic.design_stage import content_hash

    ui = _read_json(run_dir / "ui_map.json") or {}
    probed = any((t.get("live") or {}) for t in ui.get("targets") or [] if isinstance(t, dict))
    map_sha = _file_sha(run_dir / "ui_map.json")
    designed = ((getattr(case_set, "stage", None) or {}).get("ui_map") or {})
    live = ((ui.get("validation") or {}).get("live") or {}) if isinstance(ui.get("validation"), dict) else {}
    return {"cases_json": _file_sha(run_dir / "cases.json"), "ui_map_json": map_sha, "ui_map_probed": probed,
            "requirements_absent_live": list(live.get("requirements_absent_live") or []),
            "designed_with_probe": designed.get("probed"),
            "ui_map_changed_since_design": bool(designed.get("sha") and map_sha and designed["sha"] != map_sha),
            "case_hashes": {c.id: content_hash(case_set, c.id) for c in case_set.cases}}


def render_executor_checklist(case_set: Any, base_url: str, settings: Any = None) -> str:
    """Human-readable Markdown index of exactly the cases selected for execution.

    `cases.json` remains the executor's source of truth; this file is a portable companion
    checklist in the same style as a hand-authored site checklist such as homepage.md.
    """
    approved = [c for c in case_set.cases if (c.review or {}).get("status") == "approved"]
    task = str(case_set.task or "—")
    from .design_checks import _say
    from .design_stage import _step_text

    def inline(value):
        # Embedded Markdown headings must never create additional checklist sections.
        return " ".join(str(value).splitlines()).strip()

    task_title, _, _ = task.partition("\n\nExpected behaviour (written by the user):\n")
    lines = [f"{case_set.project} test execution checklist", "",
             f"Task: {inline(task_title)}", "",
             "Scope rules:",
             "- Test desktop browser behavior as a guest.",
             "- Do not place orders, make payments, delete data, or change account settings.",
             "- Keep each testcase in its own fresh browser session."]
    description = str(getattr(settings, "site_description", None) or "").strip()
    if description:
        lines += ["", "About this site:", description]
    configured_rules = list(getattr(settings, "scope_rules", None) or [])
    if configured_rules:
        lines += ["", "Additional scope rules:", *[f"- {rule}" for rule in configured_rules]]
    known = list(getattr(settings, "known_issues", None) or [])
    if known:
        lines += ["", "Known issues:", *[f"- {issue}" for issue in known]]
    lines += [f"Site: {base_url}", f"Run: {case_set.run_id}", "",
             "## Approved testcases", ""]
    for case in approved:
        lines.append(f"# {inline(case.id)}: {inline(case.title)}")
        if case.preconditions:
            lines.extend(["", "Preconditions:", *[f"- {inline(item)}" for item in case.preconditions]])
        if case.steps:
            lines.extend(["", "Steps:"])
            for index, step in enumerate(case.steps, 1):
                if step.data_source == "secret":
                    step = step.model_copy(update={"data": "[requires saved credentials]"})
                lines.append(inline(_step_text(index, step)))
        expected = [(f"After step {a.after_step}: " if a.after_step else "") + inline(a.says or _say(a))
                    for a in case.assertions]
        lines.extend(["", "Expected behaviour:"])
        lines.extend(f"- {item}" for item in expected if item)
        if not expected:
            lines.append("- —")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def run_sitecheck(run_dir: Path, *, base_url: Optional[str] = None, project: Optional[str] = None,
                  allow_hosts: Sequence[str] = (), only: Optional[Sequence[str]] = None,
                  headed: bool = False, allow_writes: bool = False,
                  browsers: Sequence[str] = ("chrome",), **_legacy_options: Any) -> Dict[str, Any]:
    """Run the approved cases through Sitecheck and leave its native report and screenshot artifacts in the run folder.

    The former case-by-case executor remains available as `run_execute`; the CLI/UI execution path uses this
    adapter so Sitecheck owns the report format and evidence files.
    """
    import asyncio
    import os
    from dotenv import dotenv_values
    from openai import OpenAI

    from src.execution.browser_session import validate_target_url
    from src.providers.registry import get_provider_registry
    from src.qa_gen.agentic import mcp_exec
    from src.qa_gen.agentic.design_stage import load_cases
    from src.qa_gen.agentic.exec_data import load_exec_settings
    from sitecheck import BROWSERS, SiteCheck, clean_browsers, run_check

    if _legacy_options.get("auth"):
        raise ExecuteError("Sitecheck currently runs these checklists as a guest; remove --auth and run again.")
    if _legacy_options.get("test_data") or _legacy_options.get("fresh_login"):
        raise ExecuteError("Sitecheck checklists do not use executor test-data files or saved login sessions.")
    d = Path(run_dir).resolve()
    case_set = load_cases(d)
    approved = [c for c in case_set.cases if (c.review or {}).get("status") == "approved"]
    wanted = {str(x).strip() for x in only or () if str(x).strip()}
    if wanted:
        unknown = sorted(wanted - {c.id for c in case_set.cases})
        if unknown:
            raise ExecuteError(f"--only names unknown case id(s): {', '.join(unknown)}")
        approved = [c for c in approved if c.id in wanted]
    if not approved:
        raise ExecuteError("No approved cases to run.")
    requested_browsers = [str(b).strip().lower() for b in browsers if str(b).strip()]
    invalid_browsers = sorted(set(requested_browsers) - set(BROWSERS))
    if invalid_browsers:
        raise ExecuteError(f"Unknown browser(s): {', '.join(invalid_browsers)}. Choose from {', '.join(BROWSERS)}.")
    if not requested_browsers:
        raise ExecuteError("Select at least one browser on the Cases page.")
    selected_browsers = clean_browsers(requested_browsers)

    project_id = project or case_set.project
    exec_settings = load_exec_settings(project_id)
    if getattr(exec_settings, "auth", None):
        raise ExecuteError("Sitecheck runs the generated checklist as a guest; remove execute.auth from testgen.yaml.")
    base = (base_url or getattr(exec_settings, "base_url", None) or
            (_origin(case_set.base_url) if case_set.base_url else "")).strip()
    if not base:
        raise ExecuteError("No site URL: pass --url, or set base_url in cases.json / testgen.yaml.")
    hosts = sorted({str(h).strip().lower() for h in [*(getattr(exec_settings, "allowed_hosts", None) or []), *allow_hosts]
                    if h and str(h).strip()})
    base = validate_target_url(base, hosts)

    # Sitecheck's checklist parser starts a fresh section at each level-one heading.
    # Write only approved cases so rejected and pending cases cannot be run by this path.
    selected_set = case_set.model_copy(deep=True)
    selected_ids = {c.id for c in approved}
    selected_set.cases = [c for c in selected_set.cases if c.id in selected_ids]
    checklist_path = d / "executor.md"
    checklist_path.write_text(render_executor_checklist(selected_set, base, exec_settings), encoding="utf-8")

    registry = get_provider_registry()
    provider, model = registry.resolve_llm_model()
    spec = registry._get_spec(provider)
    api_key = registry._resolve_api_key(spec, required=False)
    if not api_key:
        from src.config import ROOT_DIR

        api_key = str(dotenv_values(ROOT_DIR / ".env").get(spec.api_key_env) or "")
    if not api_key and not spec.api_key_optional:
        raise ExecuteError(f"Missing API key {spec.api_key_env} for the configured Sitecheck model provider.")
    api_base = spec.api_base
    if spec.kind == "google_gemini":
        api_base = "https://generativelanguage.googleapis.com/v1beta/openai/"
    if not api_base:
        raise ExecuteError(f"Provider {provider!r} has no OpenAI-compatible API base for Sitecheck.")
    client = OpenAI(base_url=api_base, api_key=api_key or "not-needed")

    guard_dir = d / "artifacts"
    guard_dir.mkdir(parents=True, exist_ok=True)
    guard_file = guard_dir / "sitecheck_guard.ts"
    guard_log = guard_dir / "sitecheck_guard.jsonl"
    guard_file.write_text(mcp_exec.render_guard(
        hosts=sorted({(urlsplit(base).hostname or "").lower(), *hosts}),
        allow_writes=bool(allow_writes or getattr(exec_settings, "allow_writes", False)),
        write_paths=getattr(exec_settings, "write_paths", None) or [], log_file=str(guard_log)), encoding="utf-8")

    def event(kind: str, message: str, _payload: dict) -> None:
        print(f"[sitecheck:{kind}] {message}", flush=True)

    npx = find_npx()
    if not npx:
        raise ExecuteError("Node.js is not installed (no `npx` on PATH). The browser executor runs @playwright/mcp through npx: install "
                           "Node.js LTS (Windows: `winget install OpenJS.NodeJS.LTS`), restart the terminal and the app, then run again.")
    command = [npx, "-y", f"@playwright/mcp@{mcp_exec.mcp_version()}",
               "--init-page", str(guard_file.resolve())]
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        command.append("--no-sandbox")
    ctx = SiteCheck(client=client, model=model, out_dir=d, mcp_command=command,
                    headless=not headed, browsers=selected_browsers, on_event=event)
    result = asyncio.run(run_check(ctx, base, case_set.task or "Run the approved testcases.",
                                   checklist=str(checklist_path)))
    return {"base_url": base, "report_path": str(d / "report.md"), "checklist_path": str(checklist_path),
            "screenshots_dir": str(d / "screenshots"), "report": result.report.model_dump(),
            "sections": result.sections, "browsers": result.browsers, "usage": result.usage}
