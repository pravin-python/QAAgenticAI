from __future__ import annotations

"""
Run the generated tests and bring the result back (`qa_kb.py run-generated-tests`), and promote them into a repository
(`qa_kb.py promote-tests`).

The runner executes only the files in `<DATA_DIR>/generated_tests/<project>/`, against the base URL you give, and records the
JUnit result with `record_test_run`. Until the tests are promoted into the repository and the repository is re-ingested,
no marker link exists, so a passing run cannot make a requirement `verified`; a failing run still marks it `failed`.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.config import AppSettings, get_settings


def _generated_dir(project_id: str, settings: AppSettings) -> Path:
    return settings.resolved_data_dir / "generated_tests" / project_id


def run_generated_tests(project_id: str, base_url: str, kind: str = "pytest", timeout: int = 600, record: bool = True,
                        settings: Optional[AppSettings] = None, label: str = "") -> Dict[str, Any]:
    settings = settings or get_settings()
    if kind not in {"pytest", "playwright"}:
        raise ValueError("kind must be pytest or playwright")
    if not re.match(r"^https?://[A-Za-z0-9._\-]+(:\d+)?(/.*)?$", base_url or ""):
        raise ValueError("--base-url must be an http(s) URL")
    folder = _generated_dir(project_id, settings)
    if not folder.exists() or not any(folder.iterdir()):
        return {"status": "no_generated_tests", "message": "Run `generate-tests` first."}

    from urllib.parse import urlparse

    report = Path(tempfile.mkdtemp(prefix="qa_run_")) / "junit.xml"
    env = dict(os.environ, QA_BASE_URL=base_url)
    if (urlparse(base_url).hostname or "").lower() in {"localhost", "127.0.0.1", "::1"}:
        existing_np = env.get("NO_PROXY") or env.get("no_proxy") or ""
        parts = [p.strip() for p in existing_np.split(",") if p.strip()]
        for h in ("127.0.0.1", "localhost", "::1"):
            if h not in parts:
                parts.append(h)
        env["NO_PROXY"] = env["no_proxy"] = ",".join(parts)
    if kind == "pytest":
        files = sorted(folder.glob("test_*.py"))
        if not files:
            return {"status": "no_generated_tests", "message": "No pytest files were generated."}
        cmd = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", f"--junitxml={report}", "-q", *[str(f) for f in files]]
        cwd = folder
    else:
        npx = shutil.which("npx")
        if npx is None:
            return {"status": "skipped", "message": "npx is not installed; Playwright specs were not run."}
        env["PLAYWRIGHT_JUNIT_OUTPUT_NAME"] = str(report)
        cmd = [npx, "playwright", "test", "--reporter=junit", *[str(f) for f in sorted(folder.glob("*.spec.ts"))]]
        cwd = folder
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "message": f"The run took longer than {timeout}s and was stopped."}
    if not report.exists():
        return {"status": "no_report", "exit_code": proc.returncode, "output_tail": (proc.stdout + proc.stderr)[-800:]}
    result: Dict[str, Any] = {"status": "ran", "kind": kind, "exit_code": proc.returncode, "base_url": base_url, "report": str(report)}
    if record:
        from src.qa_gen.test_feedback import record_test_run

        result["recorded"] = record_test_run(project_id, report.read_text(encoding="utf-8"), label or f"generated-{kind}", settings)
    return result


def promote_tests(project_id: str, target_dir: Path, overwrite: bool = False, settings: Optional[AppSettings] = None) -> Dict[str, Any]:
    """Copy the generated files into a repository folder (never overwriting unless asked). Commit them and re-ingest: the
    `REQ-*` marker in each file then links the test to its requirement."""
    settings = settings or get_settings()
    folder = _generated_dir(project_id, settings)
    if not folder.exists():
        return {"status": "no_generated_tests", "copied": [], "skipped": []}
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    copied: List[str] = []
    skipped: List[str] = []
    for f in sorted(p for p in folder.iterdir() if p.is_file() and p.suffix in {".py", ".ts"}):
        dest = target_dir / f.name
        if dest.exists() and not overwrite:
            skipped.append(f.name)
            continue
        shutil.copy2(f, dest)
        copied.append(f.name)
    return {"status": "ok", "target": str(target_dir), "copied": copied, "skipped_existing": skipped,
            "next": "Review the files, commit them to the repository, then re-ingest (`sync-repo`) so each `REQ-*` marker creates a verified_by link."}


def run_impacted_checkout_gate(
    project_id: str,
    base_url: str,
    *,
    changed_files: Optional[List[Any]] = None,
    driver: str = "http",
    framework: Optional[str] = None,
    allow_hosts: Optional[List[str]] = None,
    use_qa_hooks: bool = True,
    options: Optional[Dict[str, Any]] = None,
    use_graph: bool = True,
    record: bool = True,
    repo_root: Optional[Path] = None,
    server_logs: Any = None,
    settings: Optional[AppSettings] = None,
) -> Dict[str, Any]:
    """Phase 5D: select the impacted checkout scenarios for `changed_files` (graph blast radius; `None` = the whole pairwise
    matrix and all 7 gate steps), run the 7-step checkout gate for each one against an allowlisted `base_url`, feed the JUnit
    result back (`record_test_run`) and triage any failure (layer plus `file:line@commit`; a screenshot note when there is one).

    `driver="http"` is the browser-less API gate; `driver="playwright"` needs Playwright and reports `status: skipped` with a
    message when it is not installed. Nothing here writes a lesson: lessons only come from `admit_verified_fix`."""
    import uuid
    from datetime import datetime, timezone

    from src.execution.playwright_runner import (
        CheckoutFixture, HttpCheckoutDriver, HttpFixtureAdapter, ResponseCapture, run_checkout_gate, run_checkout_gate_in_browser, validate_target_url,
    )
    from src.execution.triage_loop import triage_layers
    from src.frameworks.playbooks import CHECKOUT_GATE_STEPS, checkout_pairwise_matrix
    from src.qa_gen.checkout_impact import select_impacted_checkout_tests

    if driver not in {"http", "playwright"}:
        raise ValueError("driver must be 'http' or 'playwright'")
    settings = settings or get_settings()
    safe_url = validate_target_url(base_url, allow_hosts=allow_hosts)
    if changed_files is None:
        selection: Dict[str, Any] = {"scenarios": checkout_pairwise_matrix(), "gate_steps": [s.step_id for s in CHECKOUT_GATE_STEPS], "summary": "full checkout suite (no change list given)",
                                     "graph_used": False, "full_suite": True}
    else:
        selection = select_impacted_checkout_tests(changed_files, project_id=project_id if use_graph else None)
    run_id = f"run_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:8]}"
    artifacts_dir = settings.raw_dir / project_id / "test_runs" / run_id
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    if not selection["scenarios"]:
        out = {"status": "nothing_to_run", "run_id": run_id, "selection": selection, "message": selection.get("summary", "no checkout scenario is affected")}
        (artifacts_dir / "run_summary.json").write_text(json.dumps(out, indent=2, default=str), encoding="utf-8")
        return out

    results: List[Dict[str, Any]] = []
    for sc in selection["scenarios"]:
        sdir = artifacts_dir / sc["scenario_id"]
        capture = ResponseCapture()
        fixture = None
        if driver == "http" and use_qa_hooks:
            fixture = CheckoutFixture(HttpFixtureAdapter(safe_url, allow_hosts=allow_hosts), run_id=f"{run_id[-8:]}_{sc['scenario_id'].lower()}", scenario=sc,
                                 stock=0 if sc.get("cart_state") == "saved_out_of_stock" else 25)
        if driver == "http":
            res = run_checkout_gate(safe_url, driver=HttpCheckoutDriver(safe_url, allow_hosts=allow_hosts), artifacts_dir=sdir, scenario=sc, step_ids=selection["gate_steps"],
                                    options=options, allow_hosts=allow_hosts, capture=capture, fixture=fixture)
        else:
            res = run_checkout_gate_in_browser(safe_url, artifacts_dir=sdir, framework=framework, scenario=sc, step_ids=selection["gate_steps"], options=options, allow_hosts=allow_hosts)
        results.append(res)

    ran = [r for r in results if r.get("steps")]
    if not ran:
        return {"status": "skipped", "run_id": run_id, "selection": selection, "message": results[0]["message"], "artifacts_dir": str(artifacts_dir)}
    totals = {k: sum(r["totals"].get(k, 0) for r in ran) for k in ("passed", "failed", "skipped")}
    status = "failed" if totals["failed"] else ("passed" if totals["passed"] else "skipped")
    junit = "<testsuites>" + "".join(r["junit_xml"] for r in ran) + "</testsuites>"
    (artifacts_dir / "junit.xml").write_text(junit, encoding="utf-8")
    failing = next((r for r in ran if r["status"] == "failed"), None)
    summary: Dict[str, Any] = {
        "run_id": run_id, "project_id": project_id, "base_url": safe_url, "runner_kind": "playwright" if driver == "playwright" else "mixed", "playbook_id": "checkout_e2e_gate",
        "status": status, "totals": totals, "selection": {k: selection.get(k) for k in ("scenario_ids", "gate_steps", "summary", "graph_used", "surfaces", "baseline_fallback")},
        "scenarios": [{"scenario_id": (r.get("scenario") or {}).get("scenario_id"), "status": r["status"], "totals": r["totals"], "artifacts_dir": r.get("artifacts_dir")} for r in ran],
        "cases": [], "console_errors": (failing or {}).get("console_errors", []), "network_errors": (failing or {}).get("network_errors", []),
        "api_responses": (failing or {}).get("api_responses", []), "price_integrity": (failing or {}).get("price_integrity"), "artifacts_dir": str(artifacts_dir),
    }
    try:
        from src.qa_gen.test_feedback import parse_junit

        summary["cases"] = parse_junit(junit)
    except Exception:
        pass
    if failing is not None:
        summary["triage"] = triage_layers(summary, project_id=project_id if use_graph else None, repo_root=repo_root, server_logs=server_logs)
        shot = failing.get("screenshot")
        if shot:
            from src.execution.vision_triage import analyze_failure_screenshot

            summary["vision_triage"] = analyze_failure_screenshot(shot, context={"scenario": failing.get("scenario"), "layer": summary["triage"]["layer"]}, settings=settings)
    if record:
        try:
            from src.qa_gen.test_feedback import record_test_run

            summary["feedback"] = record_test_run(project_id, junit, label=run_id, settings=settings)
        except Exception as exc:
            summary["feedback"] = {"error": f"{type(exc).__name__}: {exc}"}
        try:
            from src.execution.playwright_runner import _record_run_row

            _record_run_row(settings, run_id, project_id, safe_url, summary["runner_kind"], status, totals, artifacts_dir, summary)
        except Exception:
            pass
    (artifacts_dir / "run_summary.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    return summary
