from __future__ import annotations

"""Browser / HTTP session layer for live QA: safety allowlist, subprocess suite runner, response capture,
failure artifacts and the isolated test-data / cart-reset fixture (cookies and session state).

Split out of `playwright_runner.py` (behaviour unchanged).
Layer 1: depends only on `price_math_oracle`.
"""

import re as _re
import json
import os
import shutil
import subprocess
import sys
import types
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from src.config import AppSettings, get_settings
from pathlib import Path
from dataclasses import dataclass, field
from datetime import datetime, timezone
from src.db.connection import get_connection
from src.qa_gen.test_feedback import parse_junit, record_test_run
from urllib.parse import urlparse
from src.execution.price_math_oracle import CartTotals, OracleResult, totals_from_payload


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


_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _urlopen(req: urllib.request.Request, *, timeout: float) -> Any:
    """Open `req` directly for loopback targets (`LOCAL_HOSTS`) so ambient `HTTP_PROXY` settings never hijack local
    test/staging servers; non-loopback hosts still use Python's default proxy configuration."""
    if (urlparse(req.full_url).hostname or "").lower() in LOCAL_HOSTS:
        return _DIRECT_OPENER.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)  # noqa: S310 - validated allowlisted http(s) URL


# ---------------------------------------------------------------- XHR / Fetch / GraphQL capture
_GQL_OP = _re.compile(r"^\s*(?:query|mutation|subscription)\s+([A-Za-z_][A-Za-z0-9_]*)")


_API_URL_HINT = _re.compile(r"(/graphql|/rest/|/api/|/wp-json/|/store-api/|/checkout|/cart|\.json(?:\?|$)|/V1/)", _re.I)


class ResponseCapture:
    """Records API responses a page makes. `attach(page)` registers it with `page.on("response", ...)` (Playwright sync
    API); `on_response(response)` is duck-typed (`.url`, `.status`, `.headers`, `.text()`, `.request.method`,
    `.request.resource_type`, `.request.post_data`) so it is unit-tested without a browser. A record is kept for XHR and
    fetch calls, JSON bodies and GraphQL, and for anything with status >= 400."""

    def __init__(self, *, max_body_chars: int = 200_000, capture_all: bool = False, max_records: int = 500) -> None:
        self.records: List[Dict[str, Any]] = []
        self.max_body_chars = max_body_chars
        self.capture_all = capture_all
        self.max_records = max_records

    def attach(self, page: Any) -> "ResponseCapture":
        page.on("response", self.on_response)
        return self

    def on_response(self, response: Any) -> None:
        try:
            url = str(response.url)
            status = int(response.status)
            req = response.request
            method = str(getattr(req, "method", "GET"))
            rtype = str(getattr(req, "resource_type", "") or "")
            headers = {str(k).lower(): str(v) for k, v in (getattr(response, "headers", None) or {}).items()}
            ctype = headers.get("content-type", "")
            post = getattr(req, "post_data", None)
            is_gql = "/graphql" in url.lower() or (isinstance(post, str) and '"query"' in post)
            api_like = rtype in {"xhr", "fetch"} or "json" in ctype or is_gql
            if not (api_like or status >= 400 or (self.capture_all and _API_URL_HINT.search(url))):
                return
            try:
                body = response.text()
            except Exception:  # redirects and closed pages have no body
                body = ""
            parsed: Any = None
            if body and ("json" in ctype or body.lstrip()[:1] in "{["):
                try:
                    parsed = json.loads(body)
                except ValueError:
                    parsed = None
            op = ""
            if is_gql and isinstance(post, str):
                try:
                    pj = json.loads(post)
                    first = pj[0] if isinstance(pj, list) and pj else pj
                    op = str(first.get("operationName") or "")
                    if not op:
                        m = _GQL_OP.match(str(first.get("query") or ""))
                        op = m.group(1) if m else ""
                except (ValueError, AttributeError):
                    pass
            self.records.append({
                "seq": len(self.records) + 1, "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), "url": url, "method": method,
                "status": status, "resource_type": rtype, "kind": "graphql" if is_gql else ("xhr" if rtype in {"xhr", "fetch"} else "http"),
                "graphql_operation": op, "content_type": ctype, "body": body[: self.max_body_chars], "json": parsed,
                "graphql_errors": bool(isinstance(parsed, dict) and parsed.get("errors")),
            })
            if len(self.records) > self.max_records:
                del self.records[: len(self.records) - self.max_records]
        except Exception:  # capture must never break the test it observes
            return

    def network_errors(self) -> List[Dict[str, Any]]:
        """HTTP >= 400 and GraphQL responses that carry `errors` (GraphQL answers 200 even when it fails)."""
        out: List[Dict[str, Any]] = []
        for r in self.records:
            if r["status"] >= 400 or r["graphql_errors"]:
                out.append({"url": r["url"], "method": r["method"], "status": r["status"], "kind": r["kind"], "graphql_operation": r["graphql_operation"],
                            "body": r["body"][:2000]})
        return out

    def find(self, url_part: str = "", *, kind: str = "") -> List[Dict[str, Any]]:
        return [r for r in self.records if url_part in r["url"] and (not kind or r["kind"] == kind)]

    def latest_totals(self, currency: str = "") -> Optional[Tuple[CartTotals, Dict[str, Any]]]:
        """The most recent response that carries recognisable cart totals, with its record (the evidence)."""
        for r in reversed(self.records):
            if r["status"] < 400 and r["json"] is not None:
                t = totals_from_payload(r["json"], currency)
                if t is not None:
                    return t, r
        return None


def save_failure_artifacts(
    artifacts_dir: Path,
    *,
    page: Any = None,
    capture: Optional[ResponseCapture] = None,
    oracle: Optional[OracleResult] = None,
    evidence: Optional[Dict[str, Any]] = None,
    step_id: str = "",
    note: str = "",
) -> Dict[str, Any]:
    """On a failed check, keep what is needed to see why: `failure.png` (when a page is available), the API response that
    carried the wrong number (`api_response_failed.json`), the recent captured responses, and the oracle verdict."""
    artifacts_dir = Path(artifacts_dir)
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    saved: Dict[str, Any] = {"screenshot": None, "api_response": None, "oracle": None, "recent_responses": None}
    if page is not None:
        try:
            shot = artifacts_dir / "failure.png"
            page.screenshot(path=str(shot), full_page=True)
            saved["screenshot"] = str(shot)
        except Exception as exc:
            saved["screenshot_error"] = f"{type(exc).__name__}: {exc}"
    else:
        saved["screenshot_error"] = "no browser page (HTTP-only run): no screenshot available"
    if evidence is not None:
        f = artifacts_dir / "api_response_failed.json"
        f.write_text(json.dumps({"step": step_id, "note": note, **{k: evidence.get(k) for k in ("url", "method", "status", "kind", "graphql_operation", "body", "json", "time")}},
                                indent=2, default=str), encoding="utf-8")
        saved["api_response"] = str(f)
    if oracle is not None:
        f = artifacts_dir / "price_integrity_failure.json"
        f.write_text(json.dumps({"step": step_id, "note": note, **oracle.to_dict()}, indent=2), encoding="utf-8")
        saved["oracle"] = str(f)
    if capture is not None and capture.records:
        f = artifacts_dir / "api_responses.json"
        f.write_text(json.dumps([{k: v for k, v in r.items() if k != "json"} for r in capture.records[-40:]], indent=2, default=str), encoding="utf-8")
        saved["recent_responses"] = str(f)
        errs = capture.network_errors()
        if errs:
            (artifacts_dir / "network_errors.json").write_text(json.dumps(errs, indent=2, default=str), encoding="utf-8")
    return saved


# ---------------------------------------------------------------- isolated test data and cart-reset fixture
class HttpFixtureAdapter:
    """Talks to the storefront's QA hooks (default `POST /__qa/reset|seed|cleanup`). A real shop needs its own adapter
    (admin API calls that create a fresh guest or customer session, a known in-stock SKU, a reset coupon); none is shipped
    for Magento, Shopify, WooCommerce or Shopware because no live shop was available to verify one. Only resources this
    run created are ever deleted."""

    def __init__(self, base_url: str, *, reset_path: str = "/__qa/reset", seed_path: str = "/__qa/seed", cleanup_path: str = "/__qa/cleanup",
                 allow_hosts: Optional[Sequence[str]] = None, timeout: float = 10.0) -> None:
        self.base_url = validate_target_url(base_url, allow_hosts=allow_hosts)
        self.paths = {"reset": reset_path, "seed": seed_path, "cleanup": cleanup_path}
        self.timeout = timeout

    def _post(self, key: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        req = urllib.request.Request(self.base_url + self.paths[key], data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with _urlopen(req, timeout=self.timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
        return json.loads(raw) if raw.strip() else {}

    def reset_session(self, token: str, *, customer: str = "guest") -> Dict[str, Any]:
        return self._post("reset", {"session": token, "customer": customer})

    def seed_product(self, token: str, *, sku: str = "", product_type: str = "simple", stock: int = 25, price: str = "") -> Dict[str, Any]:
        return self._post("seed", {"session": token, "sku": sku, "type": product_type, "stock": stock, "price": price})

    def cleanup(self, token: str, created: Dict[str, List[str]]) -> Dict[str, Any]:
        return self._post("cleanup", {"session": token, "created": created})


class CheckoutFixture:
    """Pre/post isolation for a checkout test: a fresh session token, a known in-stock product and a reset coupon before,
    and cleanup of exactly what the test created afterwards, even when the test fails. Leftover carts, sessions and orders
    therefore cannot cause false failures in the next run."""

    def __init__(self, adapter: Any, *, run_id: str = "", scenario: Optional[Dict[str, Any]] = None, stock: int = 25) -> None:
        self.adapter = adapter
        self.token = f"qa_{run_id or uuid.uuid4().hex[:10]}"
        self.scenario = scenario or {}
        self.stock = stock
        self.created: Dict[str, List[str]] = {}
        self.product: Dict[str, Any] = {}
        self.session: Dict[str, Any] = {}
        self.cleanup_result: Optional[Dict[str, Any]] = None
        self.cleanup_error: Optional[str] = None

    def track(self, kind: str, ident: str) -> None:
        if ident and ident not in self.created.setdefault(kind, []):
            self.created[kind].append(ident)

    def __enter__(self) -> "CheckoutFixture":
        self.session = self.adapter.reset_session(self.token, customer=self.scenario.get("customer", "guest")) or {}
        self.product = self.adapter.seed_product(self.token, product_type=self.scenario.get("product", "simple"), stock=self.stock) or {}
        self.track("session", self.token)
        if self.product.get("sku"):
            self.track("product", str(self.product["sku"]))
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        try:
            self.cleanup_result = self.adapter.cleanup(self.token, self.created)
        except Exception as e:  # cleanup problems are reported, never raised over the test result
            self.cleanup_error = f"{type(e).__name__}: {e}"
        return False


class _AdaptedResponse:
    """urllib result shaped like a Playwright response, so the HTTP driver feeds the same ResponseCapture."""

    def __init__(self, url: str, status: int, headers: Dict[str, str], body: str, method: str, post: Optional[str]) -> None:
        self.url, self.status, self.headers, self._body = url, status, headers, body
        self.request = types.SimpleNamespace(method=method, resource_type="fetch", post_data=post)

    def text(self) -> str:
        return self._body
