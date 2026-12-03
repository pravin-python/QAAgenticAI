from __future__ import annotations

"""
Closed-Loop Failure Triage & Fix-Confirmed Lesson Admission (`src/execution/triage_loop.py`).

Flow:
  1. Playwright/Pytest run fails -> `triage_failed_run()` correlates failing network 4xx/5xx paths
     and test failures against `kg_edges` (`routes_to`, `plugins_for`, `observes`, `handles_webhook`,
     `calls_api`) and `cross_repo_edges` to surface exact declaring code spans (`file:line@commit`).
  2. Triage is strictly READ-ONLY (never writes directly to `lessons/`).
  3. After a fix is applied and a follow-up test run PASSES, `admit_verified_fix()` verifies that
     the prior run failed and the new run passed, then admits the lesson through `lesson_gate.py`
     and semantic deduplication (`cosine >= 0.85`).
"""

import re
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from src.config import AppSettings, get_settings
from src.db.connection import get_connection
from src.ingestion.cross_repo import normalize_api_path
from src.ingestion.living_memory import record_lesson

_PATH_RE = re.compile(r"(/(?:api|rest|wp-json|store-api|checkout|cart|catalog|products|orders)[A-Za-z0-9_./:-]*)")


def _extract_failing_paths(run_summary: Dict[str, Any]) -> List[str]:
    paths: List[str] = []
    for err in run_summary.get("network_errors") or []:
        url = str(err.get("url") or "")
        p = urlparse(url).path if "://" in url else url.split("?", 1)[0]
        if p and p not in paths:
            paths.append(p)
    for c in run_summary.get("cases") or []:
        if c.get("status") != "failed":
            continue
        for m in _PATH_RE.finditer(f"{c.get('name', '')} {c.get('message', '')}"):
            if m.group(1) not in paths:
                paths.append(m.group(1))
    return paths


def triage_failed_run(
    project_id: str,
    run_summary: Dict[str, Any],
    *,
    settings: Optional[AppSettings] = None,
) -> Dict[str, Any]:
    """
    Correlate a failed QA run's network 4xx/5xx errors and failed test cases against the knowledge graph
    to locate the responsible route handlers, plugins, hooks, and cross-repo backend endpoints.
    Strictly read-only.
    """
    settings = settings or get_settings()
    failing_paths = _extract_failing_paths(run_summary)
    failed_cases = [c for c in (run_summary.get("cases") or []) if c.get("status") == "failed"]

    suspected_handlers: List[Dict[str, Any]] = []
    cross_repo_hits: List[Dict[str, Any]] = []

    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT active_snapshot_id FROM projects WHERE project_id = %s", (project_id,))
            proj = cur.fetchone()
            snap_id = int(proj["active_snapshot_id"]) if proj and proj["active_snapshot_id"] else None
            if snap_id and failing_paths:
                for raw_path in failing_paths[:15]:
                    norm = normalize_api_path(raw_path)
                    like_pat = f"%{raw_path.strip('/')}%"
                    cur.execute(
                        """
                        SELECT subject_key, object_value, evidence_span
                        FROM facts
                        WHERE project_id = %s AND snapshot_id = %s AND fact_type = 'endpoint'
                          AND valid_until IS NULL AND subject_key ILIKE %s
                        LIMIT 10
                        """,
                        (project_id, snap_id, like_pat),
                    )
                    for row in cur.fetchall():
                        suspected_handlers.append({
                            "failing_path": raw_path,
                            "matched_endpoint": row["subject_key"],
                            "handler": (row["object_value"] or {}).get("handler") if isinstance(row["object_value"], dict) else "",
                            "evidence_span": row["evidence_span"],
                        })
                    cur.execute(
                        """
                        SELECT src_node_id, dst_node_id, edge_kind, scope, evidence_span
                        FROM kg_edges
                        WHERE project_id = %s AND snapshot_id = %s
                          AND edge_kind IN ('routes_to','plugins_for','intercepts','observes','handles_webhook','calls_api')
                          AND (src_node_id ILIKE %s OR dst_node_id ILIKE %s)
                        LIMIT 15
                        """,
                        (project_id, snap_id, like_pat, like_pat),
                    )
                    for row in cur.fetchall():
                        suspected_handlers.append({
                            "failing_path": raw_path,
                            "edge": f"{row['src_node_id']} --{row['edge_kind']}--> {row['dst_node_id']}",
                            "scope": row["scope"],
                            "evidence_span": row["evidence_span"],
                        })
                    try:
                        cur.execute(
                            """
                            SELECT src_project_id, src_node_id, dst_project_id, dst_node_id, method, api_path, evidence_span
                            FROM cross_repo_edges
                            WHERE (src_project_id = %s OR dst_project_id = %s) AND api_path = %s
                            LIMIT 10
                            """,
                            (project_id, project_id, norm),
                        )
                        cross_repo_hits.extend(dict(r) for r in cur.fetchall())
                    except Exception:
                        conn.rollback()

    return {
        "run_id": run_summary.get("run_id"),
        "project_id": project_id,
        "status": run_summary.get("status"),
        "failed_test_count": len(failed_cases),
        "failing_paths": failing_paths,
        "suspected_handlers": suspected_handlers,
        "cross_repo_hits": cross_repo_hits,
        "console_error_count": len(run_summary.get("console_errors") or []),
        "next_step": "Fix root cause, re-run QA suite until PASS, then call admit_verified_fix() to promote the lesson through lesson_gate.py.",
    }


def admit_verified_fix(
    project_id: str,
    *,
    module_slug: str,
    symptom: str,
    root_cause: str,
    fix: str,
    evidence_span: str,
    failed_run: Dict[str, Any],
    passed_run: Dict[str, Any],
    test_ref: str,
    flaky: bool = False,
    settings: Optional[AppSettings] = None,
) -> Dict[str, Any]:
    """
    Closed-loop admission gate: promotes a lesson into `lessons/<module>.md` ONLY when:
      1. `flaky` is False (Section 8 Rule 7: flaky tests never poison lessons),
      2. `failed_run` actually recorded a failure, and
      3. `passed_run` passed with 0 failures.
    Routes through `living_memory.record_lesson` (which enforces `lesson_gate.py` + cosine >= 0.85 dedup).
    """
    if flaky:
        return {"status": "skipped_flaky", "reason": "Flaky tests are isolated and never admitted into lessons/."}
    prior_failed = failed_run.get("status") == "failed" or int((failed_run.get("totals") or {}).get("failed", 0)) > 0
    now_passed = passed_run.get("status") == "passed" and int((passed_run.get("totals") or {}).get("failed", 0)) == 0
    if not (prior_failed and now_passed):
        return {
            "status": "rejected_unconfirmed",
            "reason": "Fix confirmation requires a failing run before the fix and a passing run with 0 failures after the fix.",
        }
    return record_lesson(
        project_id=project_id,
        module_slug=module_slug,
        symptom=symptom,
        root_cause=root_cause,
        fix=fix,
        evidence_span=evidence_span,
        test_ref=f"{test_ref} (failed:{failed_run.get('run_id')} -> passed:{passed_run.get('run_id')})",
        verified_by_test=True,
        settings=settings,
    )
