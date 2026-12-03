from __future__ import annotations

"""
Jira and Linear hooks.

Outbound: `sync_task` turns a recorded task (and the requirements it implements) into a tracker issue. It is a dry run
unless `apply=True`, so nothing leaves the machine by accident. The created issue key is stored as a trace link
(`task -> tracker issue`, type `tracked_in`), which also makes the sync idempotent.

Inbound: `apply_tracker_status` maps a Jira/Linear status-change webhook back onto the task through that link and records
it with `record_task`. A tracker can move a task between planned / in_progress / blocked, but never to `verified`:
that status comes only from a test run (see qa_gen/test_feedback.py).
"""

import base64
import json
from typing import Any, Dict, List, Optional

from src.config import AppSettings, get_settings
from src.db.repository import KnowledgeRepository
from src.ingestion import lifecycle as lc

STATUS_MAP = {
    "to do": "planned", "todo": "planned", "backlog": "planned", "open": "planned", "planned": "planned",
    "in progress": "in_progress", "in review": "in_progress", "started": "in_progress", "doing": "in_progress",
    "blocked": "blocked", "on hold": "blocked",
}
NEVER_FROM_TRACKER = {"verified"}


def map_status(name: str) -> Optional[str]:
    mapped = STATUS_MAP.get((name or "").strip().lower())
    return mapped if mapped not in NEVER_FROM_TRACKER else None


class JiraClient:
    kind = "jira"

    def __init__(self, base_url: str, email: str, token: str, project_key: str, client: Any = None) -> None:
        self.base, self.project_key = base_url.rstrip("/"), project_key
        self.auth = "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode()
        self.client = client

    def _http(self):
        import httpx

        return self.client or httpx.Client(timeout=30.0)

    def create_issue(self, title: str, body: str) -> Dict[str, Any]:
        payload = {"fields": {"project": {"key": self.project_key}, "summary": title[:250], "issuetype": {"name": "Task"},
                              "description": {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": body[:30000]}]}]}}}
        c = self._http()
        r = c.post(f"{self.base}/rest/api/3/issue", json=payload, headers={"Authorization": self.auth, "Accept": "application/json"})
        r.raise_for_status()
        key = r.json()["key"]
        return {"key": key, "url": f"{self.base}/browse/{key}"}


class LinearClient:
    kind = "linear"

    def __init__(self, api_key: str, team_id: str, client: Any = None) -> None:
        self.api_key, self.team_id, self.client = api_key, team_id, client

    def create_issue(self, title: str, body: str) -> Dict[str, Any]:
        import httpx

        query = "mutation($input: IssueCreateInput!) { issueCreate(input: $input) { success issue { identifier url } } }"
        c = self.client or httpx.Client(timeout=30.0)
        r = c.post("https://api.linear.app/graphql", json={"query": query, "variables": {"input": {"teamId": self.team_id, "title": title[:250], "description": body[:30000]}}},
                   headers={"Authorization": self.api_key, "Content-Type": "application/json"})
        r.raise_for_status()
        data = r.json()
        if data.get("errors") or not data["data"]["issueCreate"]["success"]:
            raise RuntimeError(f"Linear rejected the issue: {json.dumps(data.get('errors'))[:300]}")
        issue = data["data"]["issueCreate"]["issue"]
        return {"key": issue["identifier"], "url": issue["url"]}


def make_client(kind: str, settings: AppSettings, http: Any = None):
    if kind == "jira":
        if not (settings.jira_base_url and settings.jira_email and settings.jira_api_token and settings.jira_project_key):
            raise ValueError("Jira needs JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN and JIRA_PROJECT_KEY in .env")
        return JiraClient(settings.jira_base_url, settings.jira_email, settings.jira_api_token, settings.jira_project_key, http)
    if kind == "linear":
        if not (settings.linear_api_key and settings.linear_team_id):
            raise ValueError("Linear needs LINEAR_API_KEY and LINEAR_TEAM_ID in .env")
        return LinearClient(settings.linear_api_key, settings.linear_team_id, http)
    raise ValueError("tracker must be 'jira' or 'linear'")


def task_payload(conn: Any, project_id: str, task_id: str) -> Dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM tasks WHERE project_id = %s AND task_id = %s", (project_id, task_id))
        task = cur.fetchone()
        if not task:
            raise KeyError(f"no task {task_id} in project {project_id}")
        reqs: List[Dict[str, Any]] = []
        if task["requirement_ids"]:
            cur.execute("SELECT req_uid, title, statement, pdf_page_start, source_id FROM requirements WHERE project_id = %s AND req_uid = ANY(%s) AND valid_until IS NULL",
                        (project_id, list(task["requirement_ids"])))
            reqs = list(cur.fetchall())
        cur.execute("SELECT dst_key FROM trace_links WHERE project_id = %s AND src_kind = 'task' AND src_key = %s AND link_type = 'tracked_in' AND valid_until IS NULL", (project_id, task_id))
        tracked = [r["dst_key"] for r in cur.fetchall()]
    lines = [f"Task {task_id} ({task['status']}) from the QA knowledge base.", ""]
    for r in reqs:
        lines.append(f"- {r['req_uid']}: {(r['statement'] or '')[:300]} [doc:{r['source_id']} p.{r['pdf_page_start']}]")
    return {"title": f"{task_id}: {task['title']}", "body": "\n".join(lines), "already_tracked_as": tracked, "status": task["status"], "requirements": [r["req_uid"] for r in reqs]}


def sync_task(project_id: str, task_id: str, tracker: str, apply: bool = False, settings: Optional[AppSettings] = None, http: Any = None) -> Dict[str, Any]:
    settings = settings or get_settings()
    if tracker not in {"jira", "linear"}:
        raise ValueError("tracker must be 'jira' or 'linear'")
    with KnowledgeRepository(settings.database_url).connect() as conn:
        payload = task_payload(conn, project_id, task_id.upper())
        if payload["already_tracked_as"]:
            return {"status": "already_tracked", "task_id": task_id.upper(), "tracker_keys": payload["already_tracked_as"], "applied": False}
        if not apply:
            return {"status": "dry_run", "task_id": task_id.upper(), "tracker": tracker, "would_create": {"title": payload["title"], "body": payload["body"]}, "applied": False}
        issue = make_client(tracker, settings, http).create_issue(payload["title"], payload["body"])
        key = f"{tracker}:{issue['key']}"
        lc.upsert_link(conn, project_id, ("task", task_id.upper()), ("tracker", key), "tracked_in", "tracker_sync", evidence_span=issue["url"])
        lc.append_event(conn, project_id, "tracker_synced", task_id.upper(), {"tracker": tracker, "issue": issue})
        return {"status": "created", "task_id": task_id.upper(), "tracker": tracker, "issue": issue, "applied": True}


def parse_tracker_event(kind: str, payload: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """{'key': 'jira:ABC-1', 'status_name': 'In Progress'} from a Jira or Linear status-change webhook, else None."""
    if kind == "jira":
        issue = payload.get("issue") or {}
        status = ((issue.get("fields") or {}).get("status") or {}).get("name")
        return {"key": f"jira:{issue['key']}", "status_name": status} if issue.get("key") and status else None
    if kind == "linear":
        data = payload.get("data") or {}
        status = (data.get("state") or {}).get("name")
        ident = data.get("identifier")
        return {"key": f"linear:{ident}", "status_name": status} if ident and status else None
    return None


def apply_tracker_status(project_id: str, kind: str, payload: Dict[str, Any], settings: Optional[AppSettings] = None) -> Dict[str, Any]:
    from src.ingestion.living_memory import record_task

    settings = settings or get_settings()
    ev = parse_tracker_event(kind, payload)
    if not ev:
        return {"status": "ignored", "reason": "not a status change"}
    status = map_status(ev["status_name"])
    with KnowledgeRepository(settings.database_url).connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT src_key FROM trace_links WHERE project_id = %s AND dst_kind = 'tracker' AND dst_key = %s AND valid_until IS NULL", (project_id, ev["key"]))
            row = cur.fetchone()
        if not row:
            return {"status": "ignored", "reason": f"{ev['key']} is not linked to a task"}
        task_id = row["src_key"]
        if status is None:
            lc.append_event(conn, project_id, "tracker_status_ignored", task_id, {"status_name": ev["status_name"], "reason": "unmapped status, or a status only a test run may set"})
            return {"status": "ignored", "task_id": task_id, "reason": f"status '{ev['status_name']}' is not applied from a tracker"}
        info = task_payload(conn, project_id, task_id)
    out = record_task(project_id, task_id, info["title"].split(": ", 1)[-1], status=status, req_ids=info["requirements"], settings=settings)
    return {"status": "applied", "task_id": task_id, "new_status": status, "record": {k: out.get(k) for k in ("wiki_file", "status")}}
