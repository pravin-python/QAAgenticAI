from __future__ import annotations

"""
Webhook listener (FastAPI): `qa_kb.py serve-webhook`.

  POST /webhook/github   GitHub push / pull_request / ping, signature-checked with WEBHOOK_SECRET
  POST /webhook/jira     Jira issue status change (header X-Webhook-Token = WEBHOOK_SECRET)
  POST /webhook/linear   Linear issue update (header Linear-Signature = HMAC-SHA256 of the body)
  GET  /health

Which repositories are served, and what happens for each, is declared in `webhooks.yaml`:

  repositories:
    owner/repo:
      project: ecommerce          # knowledge-base project slug
      repo: https://github.com/owner/repo.git
      branch: main
      sync: true                  # merge / push to `branch` -> incremental sync (Agent 6)
      review: false               # opened / updated pull request -> KB review comment (needs GITHUB_TOKEN)

Nothing is accepted without WEBHOOK_SECRET, a repository that is not listed is ignored, and every delivery id is
processed once. Work runs in the background so the sender gets its answer at once.
"""

import hashlib
import hmac
import json
import logging
import threading
from collections import OrderedDict, defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import yaml
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request

from src.config import AppSettings, get_settings
from src.integrations.github import pull_request_files, post_comment, verify_signature

logger = logging.getLogger(__name__)

REVIEW_ACTIONS = {"opened", "synchronize", "reopened", "ready_for_review"}


def load_hooks(path: Optional[Path] = None, settings: Optional[AppSettings] = None) -> Dict[str, Dict[str, Any]]:
    p = Path(path) if path else (settings or get_settings()).webhook_config_path
    if not p.exists():
        return {}
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return {str(name): dict(cfg or {}) for name, cfg in (data.get("repositories") or {}).items()}


def decide_action(event: str, payload: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Pure decision: what a delivery asks for. Returns {'action': pong|sync|review|ignore, ...}."""
    branch = cfg.get("branch", "main")
    if event == "ping":
        return {"action": "pong"}
    if event == "push":
        if cfg.get("sync", True) and payload.get("ref") == f"refs/heads/{branch}" and not payload.get("deleted"):
            return {"action": "sync", "reason": f"push to {branch}", "commit": (payload.get("after") or "")[:10]}
        return {"action": "ignore", "reason": "not a push to the tracked branch"}
    if event == "pull_request":
        pr = payload.get("pull_request") or {}
        action = payload.get("action")
        if action == "closed" and pr.get("merged") and (pr.get("base") or {}).get("ref") == branch and cfg.get("sync", True):
            return {"action": "sync", "reason": f"PR #{pr.get('number')} merged into {branch}", "commit": (pr.get("merge_commit_sha") or "")[:10]}
        if action in REVIEW_ACTIONS and cfg.get("review", False):
            return {"action": "review", "number": pr.get("number"), "title": pr.get("title", ""), "head": ((pr.get("head") or {}).get("sha") or "")[:10]}
        return {"action": "ignore", "reason": f"pull_request {action} needs no action"}
    return {"action": "ignore", "reason": f"event '{event}' is not handled"}


class Runner:
    """What a decided action does. Replaceable in tests."""

    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings
        self._locks: Dict[str, threading.Lock] = defaultdict(threading.Lock)
        self.results: "OrderedDict[str, Any]" = OrderedDict()

    def _remember(self, key: str, value: Any) -> None:
        self.results[key] = value
        while len(self.results) > 200:
            self.results.popitem(last=False)

    def sync(self, project: str, repo: str, branch: str, delivery: str) -> None:
        from src.ingestion.pipeline import sync_repository

        with self._locks[project]:  # one sync per project at a time
            try:
                stats = sync_repository(project, repo_source=repo, branch=branch, settings=self.settings)
                self._remember(delivery, {"action": "sync", "ok": True, "commit": stats.get("commit_sha")})
            except Exception as exc:
                self._remember(delivery, {"action": "sync", "ok": False, "error": f"{type(exc).__name__}: {exc}"})

    def review(self, project: str, full_name: str, number: int, title: str, delivery: str) -> None:
        from src.integrations.pr_review import review_changes

        token = self.settings.github_token
        if not token:
            self._remember(delivery, {"action": "review", "ok": False, "error": "GITHUB_TOKEN is not set"})
            return
        try:
            files = [f["filename"] for f in pull_request_files(full_name, number, token)]
            result = review_changes(project, files, title, self.settings)
            posted = post_comment(full_name, number, result["markdown"], token)
            self._remember(delivery, {"action": "review", "ok": True, "comment": posted})
        except Exception as exc:
            self._remember(delivery, {"action": "review", "ok": False, "error": f"{type(exc).__name__}: {exc}"})


class NightlyReconcileScheduler:
    """
    Lightweight background cron loop hosted inside `serve-webhook`.
    Periodically runs `reconcile_all_projects` (report-only by default + optional capped GC
    expire/`valid_until` cleanup) without requiring an external crontab daemon.
    """

    def __init__(
        self,
        settings: AppSettings,
        reconcile_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    ) -> None:
        self.settings = settings
        self._reconcile_fn = reconcile_fn
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.last_run: Optional[Dict[str, Any]] = None

    @property
    def enabled(self) -> bool:
        return bool(getattr(self.settings, "nightly_reconcile_enabled", False))

    @property
    def interval_seconds(self) -> float:
        hours = float(getattr(self.settings, "nightly_reconcile_interval_hours", 24.0) or 24.0)
        return max(60.0, hours * 3600.0)

    def run_once(self, *, repair: Optional[bool] = None, gc_expire: Optional[bool] = None, gc_purge: Optional[bool] = None) -> Dict[str, Any]:
        fn = self._reconcile_fn
        if fn is None:
            from src.ingestion.reconciler import reconcile_all_projects

            fn = reconcile_all_projects
        out = fn(
            repair=bool(getattr(self.settings, "nightly_reconcile_repair", False) if repair is None else repair),
            gc_expire=bool(getattr(self.settings, "nightly_gc_expire", True) if gc_expire is None else gc_expire),
            gc_purge=bool(getattr(self.settings, "nightly_gc_purge", False) if gc_purge is None else gc_purge),
            retention_days=int(getattr(self.settings, "nightly_gc_retention_days", 14)),
            max_share=float(getattr(self.settings, "nightly_gc_max_share", 0.20)),
            settings=self.settings,
        )
        self.last_run = out
        return out

    def _loop(self) -> None:
        while not self._stop.wait(self.interval_seconds):
            try:
                self.run_once()
            except Exception as exc:
                logger.warning("Nightly reconciliation scheduler run failed: %s", exc)
                self.last_run = {"error": f"{type(exc).__name__}: {exc}"}

    def start(self) -> None:
        if not self.enabled or (self._thread and self._thread.is_alive()):
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="qa-nightly-reconcile", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)


def create_app(settings: Optional[AppSettings] = None, hooks: Optional[Dict[str, Dict[str, Any]]] = None, runner: Optional[Any] = None,
               tracker_handler: Optional[Callable[..., Dict[str, Any]]] = None,
               reconcile_fn: Optional[Callable[..., Dict[str, Any]]] = None) -> FastAPI:
    settings = settings or get_settings()
    hooks = hooks if hooks is not None else load_hooks(settings=settings)
    runner = runner or Runner(settings)
    scheduler = NightlyReconcileScheduler(settings, reconcile_fn=reconcile_fn)
    seen: "OrderedDict[str, bool]" = OrderedDict()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        scheduler.start()
        try:
            yield
        finally:
            scheduler.stop()

    app = FastAPI(title="QAAgenticAI webhooks", docs_url=None, redoc_url=None, lifespan=lifespan)

    def _secret() -> str:
        if not settings.webhook_secret:
            raise HTTPException(503, "WEBHOOK_SECRET is not set; the listener refuses every delivery until it is")
        return settings.webhook_secret

    def _once(delivery: str, event: str = "", repository: str = "") -> bool:
        """True the first time a delivery id is seen. Stored in PostgreSQL so a restart does not replay it; the in-memory
        list is the fallback when no database is configured or reachable."""
        if not delivery:
            return True
        if delivery in seen:
            return False
        seen[delivery] = True
        while len(seen) > 2000:
            seen.popitem(last=False)
        url = getattr(settings, "database_url", None)
        if url:
            try:
                import psycopg

                with psycopg.connect(url, autocommit=True) as conn:
                    conn.execute("DELETE FROM webhook_deliveries WHERE received_at < now() - interval '30 days'")
                    row = conn.execute(
                        "INSERT INTO webhook_deliveries (delivery_id, source, event, repository) VALUES (%s, 'github', %s, %s) ON CONFLICT DO NOTHING RETURNING delivery_id",
                        (delivery, event, repository),
                    ).fetchone()
                    return row is not None
            except Exception:
                return True  # the in-memory check above already passed
        return True

    @app.get("/health")
    def health() -> Dict[str, Any]:
        return {
            "status": "ok",
            "repositories": sorted(hooks),
            "secret_configured": bool(settings.webhook_secret),
            "scheduler": {
                "enabled": scheduler.enabled,
                "interval_hours": round(scheduler.interval_seconds / 3600.0, 2),
                "last_run": scheduler.last_run,
            },
        }

    @app.post("/maintenance/reconcile", status_code=200)
    async def maintenance_reconcile(request: Request, repair: Optional[bool] = None, gc_expire: Optional[bool] = None, gc_purge: Optional[bool] = None) -> Dict[str, Any]:
        secret = _secret()
        if not hmac.compare_digest(request.headers.get("x-webhook-token", ""), secret):
            raise HTTPException(401, "bad token")
        return scheduler.run_once(repair=repair, gc_expire=gc_expire, gc_purge=gc_purge)

    @app.post("/webhook/github", status_code=202)
    async def github(request: Request, background: BackgroundTasks) -> Dict[str, Any]:
        secret = _secret()
        body = await request.body()
        if not verify_signature(secret, body, request.headers.get("x-hub-signature-256")):
            raise HTTPException(401, "bad signature")
        event = request.headers.get("x-github-event", "")
        delivery = request.headers.get("x-github-delivery", "")
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except ValueError:
            raise HTTPException(400, "body is not JSON")
        full_name = (payload.get("repository") or {}).get("full_name", "")
        if not _once(delivery, event, full_name):
            return {"status": "duplicate", "delivery": delivery}
        cfg = hooks.get(full_name)
        if event == "ping":
            return {"status": "pong"}
        if cfg is None:
            return {"status": "ignored", "reason": f"repository '{full_name}' is not listed in webhooks.yaml"}
        decision = decide_action(event, payload, cfg)
        if decision["action"] == "sync":
            background.add_task(runner.sync, cfg["project"], cfg.get("repo") or f"https://github.com/{full_name}.git", cfg.get("branch", "main"), delivery)
        elif decision["action"] == "review":
            background.add_task(runner.review, cfg["project"], full_name, int(decision["number"]), decision["title"], delivery)
        return {"status": "accepted" if decision["action"] in {"sync", "review"} else "ignored", **decision}

    @app.post("/webhook/jira", status_code=202)
    async def jira(request: Request) -> Dict[str, Any]:
        secret = _secret()
        if not hmac.compare_digest(request.headers.get("x-webhook-token", ""), secret):
            raise HTTPException(401, "bad token")
        payload = await request.json()
        project = request.query_params.get("project") or ""
        handler = tracker_handler or _default_tracker
        return handler(project, "jira", payload, settings)

    @app.post("/webhook/linear", status_code=202)
    async def linear(request: Request) -> Dict[str, Any]:
        secret = _secret()
        body = await request.body()
        expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(request.headers.get("linear-signature", ""), expected):
            raise HTTPException(401, "bad signature")
        project = request.query_params.get("project") or ""
        handler = tracker_handler or _default_tracker
        return handler(project, "linear", json.loads(body.decode("utf-8") or "{}"), settings)

    return app


def _default_tracker(project: str, kind: str, payload: Dict[str, Any], settings: AppSettings) -> Dict[str, Any]:
    from src.integrations.trackers import apply_tracker_status

    if not project:
        return {"status": "ignored", "reason": "add ?project=<slug> to the webhook URL"}
    return apply_tracker_status(project, kind, payload, settings)
