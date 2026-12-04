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
from src.ingestion.lesson_gate import is_vision_evidence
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
    if is_vision_evidence(evidence_span, test_ref):
        return {"status": "rejected_unconfirmed", "reason": "A screenshot or vision triage note is a read-only hint and can never create a lesson."}
    # One verified fail-then-pass run is ONE confirmation (Phase 5A item 5): by default the lesson stays a hidden
    # candidate until a second independent run (different run id, and a different commit or day) repeats it.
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
        run_id=str(passed_run.get("run_id") or ""),
        commit_sha=str(passed_run.get("commit_sha") or ""),
        observed_at=str(passed_run.get("finished_at") or passed_run.get("observed_at") or ""),
    )


# ======================================================================
# Phase 5D item 6: multi-layer failure triage (UI vs API vs DB vs plugin) down to `file:line@commit`
# ======================================================================
# Deterministic, no LLM, strictly read-only. It links the signals a failed run left behind (network errors and
# captured API responses, console errors, server logs, the price-integrity oracle result, the failure message) and
# decides which LAYER broke:
#
#   ui_selector       the page or a locator broke, with no server-side error (stale selector, moved element)
#   api_5xx           an HTTP 5xx from application code
#   framework_plugin  an HTTP 5xx whose top application frame is a plugin / interceptor / observer, or that the graph
#                     says is intercepted (`plugins_for`)
#   db_error          the server log or the response body carries a database error
#   api_4xx           the server rejected the request (validation or business rule, for example a coupon)
#   price_integrity   the page or API showed totals that do not add up (math oracle)
#   visual_only       a failure with no network, console or server evidence (a vision triage note may help)
#
# The culprit is pinned in this order: (1) the first application frame of a stack trace in the server log or the
# response body, (2) the knowledge graph (`graph()` on the failing route or the plugged class), (3) none. The commit is
# then taken from `git blame` of that exact line when a repository is available. A vision note is attached as a
# read-only hint and never feeds the culprit, the layer or a lesson.
import json
import subprocess
from pathlib import Path
from typing import Callable

TRIAGE_LAYERS = ("ui_selector", "api_5xx", "framework_plugin", "db_error", "api_4xx", "price_integrity", "visual_only", "unknown")

_FRAME_PATTERNS = [
    re.compile(r"#\d+\s+(?P<file>[^\s(]+\.php)\((?P<line>\d+)\)"),                      # PHP trace
    re.compile(r"(?:in|at)\s+(?P<file>[^\s:()]+\.php)(?::|\s+on line\s+)(?P<line>\d+)"),  # PHP "in x.php on line 9"
    re.compile(r'File "(?P<file>[^"]+)", line (?P<line>\d+)'),                          # Python
    re.compile(r"\bat\s+(?:[^\s(]+\s+)?\(?(?P<file>[^\s():]+\.(?:m?js|jsx|tsx?|cjs)):(?P<line>\d+)(?::\d+)?\)?"),  # Node
]
_DB_PATTERNS = re.compile(
    r"SQLSTATE\[|Integrity constraint violation|Duplicate entry|deadlock detected|Lock wait timeout|psycopg\w*\.|"
    r"OperationalError|IntegrityError|ProgrammingError|QueryException|DBALException|relation \"[^\"]+\" does not exist|"
    r"no such table|Unknown column|syntax error at or near|SequelizeDatabaseError|MongoServerError|ER_[A-Z_]{4,}", re.I)
_PLUGIN_PATH = re.compile(r"(/Plugin/|\\Plugin\\|Interceptor\.php|/Observer/|/plugins?/|_plugin\.|/hooks?/|/Interceptor/)", re.I)
_SELECTOR_MSG = re.compile(
    r"waiting for (?:locator|selector)|strict mode violation|locator\.\w+: Timeout|element\(s\) not found|no node found for selector|"
    r"selector resolved to|Timeout \d+ms exceeded|not visible|intercepts pointer events|element is not (?:attached|enabled|visible)", re.I)
_VENDOR_PATH = re.compile(r"(/vendor/|\\vendor\\|site-packages|node_modules|/lib/python|/usr/lib/|<frozen|/generated/|/var/cache/|/python\d[\d.]*/lib/)", re.I)
_SPAN_RE = re.compile(r"^(?P<path>[^:@\s]+):(?P<l1>\d+)(?:-(?P<l2>\d+))?(?:@(?P<sha>[0-9A-Za-z]{6,40}))?")


def parse_stack_frames(text: str) -> List[Dict[str, Any]]:
    """Every `file:line` frame found in PHP, Python or Node stack traces, in order, de-duplicated."""
    frames: List[Dict[str, Any]] = []
    seen = set()
    for i, pat in enumerate(_FRAME_PATTERNS):
        for m in pat.finditer(text or ""):
            f = m.group("file").replace("\\", "/")
            key = (f, int(m.group("line")))
            if key in seen:
                continue
            seen.add(key)
            frames.append({"file": f, "line": int(m.group("line")), "pos": m.start(), "vendor": bool(_VENDOR_PATH.search(f)), "python": i == 2})
    frames.sort(key=lambda fr: fr["pos"])
    # PHP and Node traces list the failing frame FIRST; a Python traceback lists it LAST ("most recent call last")
    py = [fr for fr in frames if fr["python"]]
    return [fr for fr in frames if not fr["python"]] + py[::-1]


def to_repo_relative(path: str, repo_root: Optional[Path]) -> Optional[str]:
    """Map a path seen in a server log (often a container or deploy path) to a file of the repository.
    Returns the repo-relative path, or None when a repo is given and the file is not in it."""
    p = (path or "").replace("\\", "/")
    if repo_root is None:
        return p
    root = Path(repo_root).resolve()
    root_s = root.as_posix().rstrip("/")
    if p.lower().startswith(root_s.lower() + "/"):
        rel = p[len(root_s) + 1:]
        return rel if (root / rel).is_file() else None
    parts = [x for x in p.strip("/").split("/") if x]
    for i in range(len(parts)):
        cand = "/".join(parts[i:])
        if (root / cand).is_file():
            return cand
    return None


def git_blame_commit(repo_root: Path, file: str, line: int, *, timeout: int = 20) -> Optional[str]:
    """Commit (12 chars) that last changed this exact line, or None (no git, not a repository, uncommitted line)."""
    try:
        proc = subprocess.run(["git", "-C", str(repo_root), "blame", "-L", f"{int(line)},{int(line)}", "--porcelain", "--", file],
                              capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    sha = proc.stdout.split()[0]
    return None if set(sha) == {"0"} else sha[:12]


def _collect_graph_nodes(obj: Any, out: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Pull `{source_path, line_start, commit_sha}` candidates out of any `graph()` result shape."""
    out = [] if out is None else out
    if isinstance(obj, dict):
        sp = obj.get("source_path") or obj.get("file")
        ls = obj.get("line_start") or obj.get("line")
        if sp and ls:
            out.append({"file": str(sp).replace("\\", "/"), "line": int(ls), "line_end": int(obj.get("line_end") or ls),
                        "commit": obj.get("commit_sha") or "", "name": obj.get("name") or obj.get("node_id") or ""})
        span = obj.get("evidence_span")
        m = _SPAN_RE.match(span) if isinstance(span, str) else None
        if m:
            out.append({"file": m.group("path").replace("\\", "/"), "line": int(m.group("l1")), "line_end": int(m.group("l2") or m.group("l1")),
                        "commit": m.group("sha") or "", "name": obj.get("edge_kind") or obj.get("subject_key") or ""})
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _collect_graph_nodes(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _collect_graph_nodes(v, out)
    return out


def _default_graph_fn(project_id: str) -> Callable[..., Dict[str, Any]]:
    def call(operation: str, target: str, depth: int = 2) -> Dict[str, Any]:
        from src.retrieval.tools import graph

        return graph(project_id, operation, target, depth)

    return call


def _failing_endpoints(run_summary: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    for src in (run_summary.get("network_errors") or []), (run_summary.get("api_responses") or []):
        for e in src:
            st = int(e.get("status") or 0)
            if st >= 400:
                u = str(e.get("url") or "")
                p = urlparse(u).path if "://" in u else u.split("?", 1)[0]
                if p and p not in out:
                    out.append(p)
    for p in _extract_failing_paths(run_summary):
        if p not in out:
            out.append(p)
    return out


def _read_server_logs(run_summary: Dict[str, Any], server_logs: Any) -> str:
    chunks: List[str] = []
    for src in (server_logs, run_summary.get("server_logs")):
        if isinstance(src, str):
            chunks.append(src)
        elif isinstance(src, (list, tuple)):
            chunks.extend(str(x) for x in src)
    adir = run_summary.get("artifacts_dir")
    if adir and not chunks:
        for name in ("server_logs.json", "server.log", "server_logs.txt"):
            f = Path(adir) / name
            if f.is_file():
                try:
                    chunks.append(f.read_text(encoding="utf-8", errors="replace")[-200_000:])
                except OSError:
                    pass
    return "\n".join(chunks)


def triage_layers(
    run_summary: Dict[str, Any],
    *,
    project_id: Optional[str] = None,
    repo_root: Optional[Path] = None,
    server_logs: Any = None,
    graph_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    blame_fn: Optional[Callable[[Path, str, int], Optional[str]]] = None,
    vision_note: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Classify the failed run into a layer and pin the culprit to `file:line@commit` where the evidence allows it.

    `graph_fn(operation, target, depth=2)` defaults to `src.retrieval.tools.graph` for `project_id` (optional: without
    a project or when the graph is unreachable only the stack-trace evidence is used). Strictly read-only."""
    net = [e for e in (run_summary.get("network_errors") or [])] + [e for e in (run_summary.get("api_responses") or []) if int(e.get("status") or 0) >= 400]
    console = [str(c) for c in (run_summary.get("console_errors") or [])]
    failed_cases = [c for c in (run_summary.get("cases") or []) if c.get("status") == "failed"]
    messages = " ".join(f"{c.get('name', '')} {c.get('message', '')}" for c in failed_cases)
    server_text = _read_server_logs(run_summary, server_logs)
    bodies = " ".join(str(e.get("body") or e.get("response_body") or "") for e in net)
    oracle = run_summary.get("price_integrity") or {}
    all_text = "\n".join([server_text, bodies, "\n".join(console), messages])

    layers: List[Dict[str, Any]] = []
    s5 = [e for e in net if int(e.get("status") or 0) >= 500]
    s4 = [e for e in net if 400 <= int(e.get("status") or 0) < 500]
    frames = parse_stack_frames("\n".join([server_text, bodies]))
    app_frames: List[Dict[str, Any]] = []
    for fr in frames:
        rel = to_repo_relative(fr["file"], Path(repo_root) if repo_root else None)
        if rel and not fr["vendor"]:
            app_frames.append({**fr, "repo_file": rel})
    plugin_frame = next((f for f in app_frames if _PLUGIN_PATH.search(f["repo_file"]) or _PLUGIN_PATH.search(f["file"])), None)

    if oracle and oracle.get("ok") is False:
        layers.append({"layer": "price_integrity", "evidence": [v for v in (oracle.get("violations") or [])][:5] or ["totals do not add up"]})
    if _DB_PATTERNS.search(server_text + " " + bodies):
        blob = server_text + " " + bodies
        m = _DB_PATTERNS.search(blob)
        layers.append({"layer": "db_error", "evidence": [re.sub(r"\s+", " ", blob[m.start(): m.start() + 160])] if m else []})
    if s5:
        top = app_frames[0] if app_frames else None
        is_plugin = bool(plugin_frame) or (top is not None and _PLUGIN_PATH.search(top["repo_file"]) is not None)
        layers.append({"layer": "framework_plugin" if is_plugin else "api_5xx", "evidence": [f"HTTP {e.get('status')} {e.get('url')}" for e in s5][:5]})
    if s4:
        layers.append({"layer": "api_4xx", "evidence": [f"HTTP {e.get('status')} {e.get('url')}" for e in s4][:5]})
    if not net and not server_text.strip() and (_SELECTOR_MSG.search(messages) or _SELECTOR_MSG.search(" ".join(console))) and not oracle:
        layers.append({"layer": "ui_selector", "evidence": [(_SELECTOR_MSG.search(messages) or _SELECTOR_MSG.search(" ".join(console))).group(0)]})
    if not layers:
        if failed_cases or run_summary.get("status") in {"failed", "error"}:
            sel = _SELECTOR_MSG.search(messages)
            layers.append({"layer": "ui_selector", "evidence": [sel.group(0)]} if sel
                          else {"layer": "visual_only", "evidence": ["no network, console or server evidence: only the screenshot can show what broke"]})
        else:
            layers.append({"layer": "unknown", "evidence": []})

    order = {n: i for i, n in enumerate(("price_integrity", "db_error", "framework_plugin", "api_5xx", "api_4xx", "ui_selector", "visual_only", "unknown"))}
    layers.sort(key=lambda l: order[l["layer"]])
    primary = layers[0]["layer"]

    # ---- pin the culprit -------------------------------------------------------------------------------------
    culprit: Optional[Dict[str, Any]] = None
    graph_used, graph_error = False, None
    if app_frames:
        top = app_frames[0]
        culprit = {"file": top["repo_file"], "line": top["line"], "via": "stack_frame", "commit": "", "confidence": "high"}
        context_frames = [f"{f['repo_file']}:{f['line']}" for f in app_frames[1:6]]
    else:
        context_frames = []
    endpoints = _failing_endpoints(run_summary)
    nodes: List[Dict[str, Any]] = []
    if (culprit is None or primary in {"framework_plugin", "api_4xx"}) and endpoints and (graph_fn or project_id):
        gfn = graph_fn or _default_graph_fn(project_id or "")
        try:
            for path in endpoints[:4]:
                for op in ("route_trace", "plugins_for"):
                    try:
                        nodes += _collect_graph_nodes(gfn(op, path))
                    except Exception as exc:  # one operation failing must not stop the others
                        graph_error = f"{type(exc).__name__}: {exc}"
            graph_used = bool(nodes)
        except Exception as exc:
            graph_error = f"{type(exc).__name__}: {exc}"
    kw = {t for t in re.findall(r"[a-z]{4,}", (messages + " " + " ".join(endpoints) + " " + bodies).lower())}
    def _score(n: Dict[str, Any]) -> int:
        return sum(1 for t in kw if t in (n["file"] + " " + n["name"]).lower())
    nodes = [n for n in nodes if not _VENDOR_PATH.search(n["file"])]
    nodes.sort(key=lambda n: (-_score(n), n["line"]))
    if culprit is None and nodes:
        n = nodes[0]
        rel = to_repo_relative(n["file"], Path(repo_root) if repo_root else None) if repo_root else n["file"]
        culprit = {"file": rel or n["file"], "line": n["line"], "line_range": [n["line"], n["line_end"]], "via": "graph", "commit": n["commit"], "confidence": "medium"}
        if primary == "api_5xx" and _PLUGIN_PATH.search(culprit["file"]):
            for layer_entry in layers:
                if layer_entry["layer"] == "api_5xx":
                    layer_entry["layer"] = "framework_plugin"
                    layer_entry["evidence"].append(f"graph culprit {culprit['file']}:{culprit['line']}")
            layers.sort(key=lambda l: order[l["layer"]])
            primary = layers[0]["layer"]
    elif culprit is not None and primary in {"framework_plugin"} and nodes:
        culprit["related_graph_nodes"] = [f"{n['file']}:{n['line']}" for n in nodes[:3]]

    if culprit is not None:
        if repo_root is not None:
            sha = (blame_fn or git_blame_commit)(Path(repo_root), culprit["file"], int(culprit["line"]))
            if sha:
                culprit["commit"] = sha
                culprit["commit_via"] = "git_blame"
            try:
                lines = (Path(repo_root) / culprit["file"]).read_text(encoding="utf-8", errors="replace").splitlines()
                culprit["snippet"] = lines[int(culprit["line"]) - 1].strip()[:200]
            except (OSError, IndexError):
                pass
        culprit["span"] = f"{culprit['file']}:{culprit['line']}@{culprit['commit'] or 'unknown'}"

    result: Dict[str, Any] = {
        "run_id": run_summary.get("run_id"),
        "layer": primary,
        "layers": layers,
        "culprit": culprit,
        "stack_frames": context_frames,
        "failing_endpoints": endpoints,
        "graph_used": graph_used,
        "graph_error": graph_error,
        "signals": {"http_5xx": len(s5), "http_4xx": len(s4), "console_errors": len(console), "server_log_chars": len(server_text),
                    "price_oracle_failed": bool(oracle and oracle.get("ok") is False)},
        "read_only": True,
        "next_step": ("Fix the culprit, re-run the same scenario until it passes, then call record_triage_lesson() with the failing and the passing run: "
                      "the lesson becomes a candidate and is only admitted after a second independent confirmation."),
    }
    if primary == "visual_only":
        result["hint"] = "No server-side evidence: run vision_triage.analyze_failure_screenshot() on failure.png for a read-only note."
    if vision_note:
        # a hint only: never used for the layer, the culprit or a lesson
        result["vision_note"] = {"read_only": True, "citable": False, "can_create_lesson": False,
                                 "summary": str(vision_note.get("diagnosis") or vision_note.get("summary") or "")[:300]}
    return result


def record_triage_lesson(
    project_id: str,
    triage: Dict[str, Any],
    *,
    failed_run: Dict[str, Any],
    passed_run: Dict[str, Any],
    module_slug: str,
    symptom: str,
    root_cause: str,
    fix: str,
    test_ref: str,
    flaky: bool = False,
    settings: Optional[AppSettings] = None,
) -> Dict[str, Any]:
    """Turn a triage result plus a verified fix into a lesson, ONLY through `admit_verified_fix` (and so through the
    2-confirmation gate). The evidence span is the triage culprit (`file:line@commit`); a triage with no culprit, or one
    whose culprit came only from a vision note, cannot produce a lesson."""
    culprit = (triage or {}).get("culprit")
    if not culprit or not culprit.get("span") or culprit.get("via") not in {"stack_frame", "graph"}:
        return {"status": "rejected_unconfirmed", "reason": "No code culprit was pinned (file:line@commit), so there is no code evidence for a lesson."}
    span = str(culprit["span"]).replace("@unknown", "")
    if "@" not in span:
        return {"status": "rejected_unconfirmed", "reason": "The culprit has no commit (is the repository available for git blame?), so the evidence span is incomplete."}
    return admit_verified_fix(project_id, module_slug=module_slug, symptom=symptom, root_cause=root_cause, fix=fix, evidence_span=span,
                              failed_run=failed_run, passed_run=passed_run, test_ref=test_ref, flaky=flaky, settings=settings)
