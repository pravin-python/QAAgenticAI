from __future__ import annotations

"""
Sandboxed Live QA Execution Runner (`src/execution/playwright_runner.py`).

Safety guardrails (Rule of Two, Sec 12):
  * Executes ONLY against allowlisted staging / localhost `base_url` targets (never arbitrary hosts).
  * Stores immutable run artifacts under `<DATA_DIR>/raw/<project>/test_runs/<run_id>/`:
    `junit.xml`, `console_logs.json`, `network_errors.json`, `dom_snapshot.html`, `failure.png`, `run_summary.json`.
  * Feeds JUnit XML into `src/qa_gen/test_feedback.record_test_run()` (candidate lessons only on failure;
    never writes directly to `lessons/` or `PROJECT_OVERVIEW.md`).
"""

import json
import os
import shutil
import subprocess
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence
from urllib.parse import urlparse

from src.config import AppSettings, get_settings
from src.db.connection import get_connection
from src.qa_gen.test_feedback import parse_junit, record_test_run

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class ExecutionSafetyError(ValueError):
    pass


def validate_target_url(base_url: str, allow_hosts: Optional[Sequence[str]] = None) -> str:
    """Refuse non-HTTP(S) URLs and non-allowlisted hosts so QA tests never hit unintended production targets."""
    raw = (base_url or "").strip().rstrip("/")
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ExecutionSafetyError(f"Invalid QA target URL '{base_url}'. Must be http(s)://host[:port].")
    host = parsed.hostname.lower()
    allowed = {h.strip().lower() for h in (allow_hosts or []) if h and h.strip()} | LOCAL_HOSTS
    if host not in allowed:
        raise ExecutionSafetyError(
            f"Target host '{host}' is not in the staging allowlist ({sorted(allowed)}). "
            "Pass allow_hosts explicitly for non-localhost staging environments."
        )
    return raw


@dataclass
class RunExecutionOutput:
    exit_code: int
    junit_xml: str
    stdout: str = ""
    stderr: str = ""
    console_logs: List[str] = field(default_factory=list)
    network_errors: List[Dict[str, Any]] = field(default_factory=list)
    dom_snapshot: Optional[str] = None


ExecutorFn = Callable[[List[str], Dict[str, str], Path], RunExecutionOutput]


def _default_subprocess_executor(cmd: List[str], env: Dict[str, str], artifacts_dir: Path) -> RunExecutionOutput:
    junit_path = artifacts_dir / "junit.xml"
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=600)
    junit_xml = junit_path.read_text(encoding="utf-8", errors="replace") if junit_path.exists() else ""
    console_logs: List[str] = []
    network_errors: List[Dict[str, Any]] = []
    dom_snapshot: Optional[str] = None
    cfile = artifacts_dir / "console_logs.json"
    nfile = artifacts_dir / "network_errors.json"
    dfile = artifacts_dir / "dom_snapshot.html"
    if cfile.exists():
        try:
            console_logs = json.loads(cfile.read_text(encoding="utf-8", errors="replace"))
        except ValueError:
            pass
    if nfile.exists():
        try:
            network_errors = json.loads(nfile.read_text(encoding="utf-8", errors="replace"))
        except ValueError:
            pass
    if dfile.exists():
        dom_snapshot = dfile.read_text(encoding="utf-8", errors="replace")[:50_000]
    return RunExecutionOutput(
        exit_code=proc.returncode,
        junit_xml=junit_xml,
        stdout=proc.stdout[-8000:],
        stderr=proc.stderr[-8000:],
        console_logs=console_logs,
        network_errors=network_errors,
        dom_snapshot=dom_snapshot,
    )


def _build_command(runner_kind: str, test_target: Path, junit_path: Path, headed: bool) -> List[str]:
    if runner_kind == "pytest":
        return [sys.executable, "-m", "pytest", str(test_target), f"--junitxml={junit_path}", "-q"]
    npx = shutil.which("npx") or "npx"
    cmd = [npx, "playwright", "test", str(test_target), "--reporter=junit"]
    if headed:
        cmd.append("--headed")
    if sys.platform == "win32" and not str(npx).lower().endswith(".exe"):
        return ["cmd", "/c", *cmd]
    return cmd


def _record_run_row(
    settings: AppSettings,
    run_id: str,
    project_id: str,
    base_url: str,
    runner_kind: str,
    status: str,
    totals: Dict[str, int],
    artifacts_dir: Path,
    summary: Dict[str, Any],
) -> None:
    try:
        with get_connection(settings.database_url) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM projects WHERE project_id = %s", (project_id,))
                if not cur.fetchone():
                    return
                cur.execute(
                    """
                    INSERT INTO test_runs (
                        run_id, project_id, base_url, runner_kind, status,
                        passed_count, failed_count, skipped_count, artifacts_dir, summary_json
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
                    """,
                    (
                        run_id, project_id, base_url, runner_kind, status,
                        int(totals.get("passed", 0)), int(totals.get("failed", 0)), int(totals.get("skipped", 0)),
                        str(artifacts_dir), json.dumps(summary, default=str),
                    ),
                )
            conn.commit()
    except Exception:
        pass


def run_live_qa_suite(
    project_id: str,
    base_url: str,
    *,
    runner_kind: str = "playwright",
    test_path: Optional[Path] = None,
    playbook_id: Optional[str] = None,
    framework: Optional[str] = None,
    headed: bool = False,
    allow_hosts: Optional[Sequence[str]] = None,
    executor: Optional[ExecutorFn] = None,
    record_feedback: bool = True,
    settings: Optional[AppSettings] = None,
) -> Dict[str, Any]:
    """
    Execute Playwright or Pytest suite against an allowlisted staging `base_url`, persist artifacts,
    log the run to `test_runs`, and feed JUnit XML into `test_feedback.record_test_run()`.
    """
    if runner_kind not in {"playwright", "pytest"}:
        raise ValueError("runner_kind must be 'playwright' or 'pytest'")
    safe_url = validate_target_url(base_url, allow_hosts=allow_hosts)
    settings = settings or get_settings()

    run_id = f"run_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:8]}"
    artifacts_dir = settings.raw_dir / project_id / "test_runs" / run_id
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    junit_path = artifacts_dir / "junit.xml"

    target = Path(test_path) if test_path else (settings.resolved_data_dir / "generated_tests" / project_id)
    if playbook_id:
        from src.frameworks.playbooks import write_playbook_spec

        target = write_playbook_spec(artifacts_dir / "specs", playbook_id, framework=framework)

    env = dict(os.environ)
    env["QA_BASE_URL"] = safe_url
    env["QA_ARTIFACTS_DIR"] = str(artifacts_dir)
    env["PLAYWRIGHT_JUNIT_OUTPUT_NAME"] = str(junit_path)

    cmd = _build_command(runner_kind, target, junit_path, headed=headed)
    exec_fn = executor or _default_subprocess_executor
    out = exec_fn(cmd, env, artifacts_dir)

    if out.junit_xml and not junit_path.exists():
        junit_path.write_text(out.junit_xml, encoding="utf-8")
    if out.console_logs:
        (artifacts_dir / "console_logs.json").write_text(json.dumps(out.console_logs, indent=2), encoding="utf-8")
    if out.network_errors:
        (artifacts_dir / "network_errors.json").write_text(json.dumps(out.network_errors, indent=2), encoding="utf-8")
    if out.dom_snapshot:
        (artifacts_dir / "dom_snapshot.html").write_text(out.dom_snapshot, encoding="utf-8")

    cases = parse_junit(out.junit_xml) if out.junit_xml.strip() else []
    totals = {s: sum(1 for c in cases if c["status"] == s) for s in ("passed", "failed", "skipped")}
    if totals["failed"] > 0 or out.exit_code != 0:
        status = "failed" if totals["failed"] > 0 or cases else "error"
    elif totals["passed"] > 0:
        status = "passed"
    else:
        status = "skipped"

    feedback: Optional[Dict[str, Any]] = None
    if record_feedback and out.junit_xml.strip():
        try:
            feedback = record_test_run(project_id, out.junit_xml, label=run_id, settings=settings)
        except Exception as exc:
            feedback = {"error": f"{type(exc).__name__}: {exc}"}

    summary = {
        "run_id": run_id,
        "project_id": project_id,
        "base_url": safe_url,
        "runner_kind": runner_kind,
        "playbook_id": playbook_id,
        "status": status,
        "exit_code": out.exit_code,
        "totals": totals,
        "cases": cases,
        "console_errors": out.console_logs,
        "network_errors": out.network_errors,
        "artifacts_dir": str(artifacts_dir),
        "feedback": feedback,
    }
    (artifacts_dir / "run_summary.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    _record_run_row(settings, run_id, project_id, safe_url, runner_kind, status, totals, artifacts_dir, summary)
    return summary
