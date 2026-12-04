from __future__ import annotations

"""
Bring test results back into the knowledge base (`qa_kb.py record-test-run --junit report.xml`).

Per requirement named by the run (a `REQ-*` id in the test name, class, output or properties, or a test file that is
marker-linked to exactly one requirement):

  * any failing test      -> requirement `failed`, the linked tasks become `blocked` with the result, and a hidden
                             *candidate* lesson is kept (a failure alone is not a lesson, see lesson_gate.py)
  * only passing tests    -> requirement `verified`, but only when an active marker link proves the test names the
                             requirement; skipped tests never verify anything
  * tasks that implement the requirement get the result text, and `verified` once all their requirements are verified

Everything is also written to `events`. JUnit XML is parsed without entity expansion or network access.
"""

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from lxml import etree

from src.config import AppSettings, get_settings
from src.db.repository import KnowledgeRepository
from src.ingestion import lifecycle as lc

REQ = lc.REQ_MARKER


def parse_junit(xml_text: str) -> List[Dict[str, Any]]:
    data = xml_text.encode("utf-8") if isinstance(xml_text, str) else xml_text
    if re.search(rb"<!DOCTYPE|<!ENTITY", data, re.I):
        raise ValueError("JUnit reports with DTD or entity declarations are not accepted")
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False, load_dtd=False)
    root = etree.fromstring(data, parser)
    cases: List[Dict[str, Any]] = []
    for tc in root.iter("testcase"):
        status, message = "passed", ""
        for child in tc:
            tag = etree.QName(child).localname
            if tag in {"failure", "error"}:
                status, message = "failed", (child.get("message") or child.text or "")[:300]
            elif tag == "skipped" and status == "passed":
                status, message = "skipped", (child.get("message") or "")[:200]
        props = " ".join(f"{p.get('name', '')}={p.get('value', '')}" for p in tc.iter("property"))
        out = " ".join((e.text or "") for e in tc if etree.QName(e).localname in {"system-out", "system-err"})
        cases.append({"name": tc.get("name") or "", "classname": tc.get("classname") or "", "file": tc.get("file") or "", "status": status, "message": message,
                      "text": " ".join([tc.get("name") or "", tc.get("classname") or "", props, out])})
    return cases


def _guess_paths(case: Dict[str, Any]) -> List[str]:
    if case["file"]:
        return [case["file"].replace("\\", "/").lstrip("./")]
    parts = [p for p in case["classname"].split(".") if p]
    return ["/".join(parts[:i]) + ".py" for i in range(len(parts), 0, -1)]


def record_test_run(project_id: str, junit_xml: str, label: str = "", settings: Optional[AppSettings] = None, commit_sha: str = "") -> Dict[str, Any]:
    from src.ingestion.living_memory import record_lesson, record_task

    settings = settings or get_settings()
    cases = parse_junit(junit_xml)
    totals = {s: sum(1 for c in cases if c["status"] == s) for s in ("passed", "failed", "skipped")}
    per_req: Dict[str, Dict[str, Any]] = {}
    unmapped = 0
    failures_for_lessons: List[Dict[str, Any]] = []

    with KnowledgeRepository(settings.database_url).connect() as conn:
        snap = lc.active_snapshot(conn, project_id)
        with conn.cursor() as cur:
            cur.execute("SELECT src_key, dst_key, status FROM trace_links WHERE project_id = %s AND src_kind = 'requirement' AND link_type = 'verified_by' "
                        "AND origin = 'marker' AND valid_until IS NULL", (project_id,))
            marker_links = list(cur.fetchall())
            cur.execute("SELECT req_uid FROM requirements WHERE project_id = %s AND valid_until IS NULL", (project_id,))
            known = {r["req_uid"] for r in cur.fetchall()}
        by_file: Dict[str, List[str]] = {}
        for l in marker_links:
            by_file.setdefault(l["dst_key"], []).append(l["src_key"])
        active_marker = {(l["src_key"]) for l in marker_links if l["status"] == "active"}

        for c in cases:
            reqs = {m.group(0) for m in REQ.finditer(c["text"]) if m.group(0) in known}
            # generated tests carry the id in snake case (test_req_ch_001...); accept it only when it names a known requirement
            for m in re.finditer(r"(?<![a-z0-9])req_[a-z0-9]+(?:_[a-z0-9]+)*", c["text"].lower()):
                parts = m.group(0).split("_")
                for i in range(len(parts), 1, -1):  # the longest prefix that names a known requirement wins
                    if "-".join(parts[:i]).upper() in known:
                        reqs.add("-".join(parts[:i]).upper())
                        break
            if not reqs:
                for path in _guess_paths(c):
                    linked = by_file.get(path)
                    if linked and len(set(linked)) == 1:
                        reqs = {linked[0]}
                        break
            if not reqs:
                unmapped += 1
                continue
            for r in reqs:
                bucket = per_req.setdefault(r, {"passed": 0, "failed": 0, "skipped": 0, "tests": []})
                bucket[c["status"]] += 1
                bucket["tests"].append(f"{c['classname']}::{c['name']}")
            if c["status"] == "failed":
                failures_for_lessons.append(c)

        changes: Dict[str, str] = {}
        for req, b in per_req.items():
            if b["failed"]:
                new = "failed"
            elif b["passed"] and req in active_marker:
                new = "verified"
            else:
                continue
            with conn.cursor() as cur:
                cur.execute("UPDATE requirements SET status = %s WHERE project_id = %s AND req_uid = %s AND valid_until IS NULL", (new, project_id, req))
            conn.commit()
            changes[req] = new
            lc.append_event(conn, project_id, f"requirement_{new}", req, {"run": label, "tests": b["tests"][:10], "counts": {k: b[k] for k in ("passed", "failed", "skipped")}})

        # tasks that implement these requirements
        task_updates: List[Dict[str, Any]] = []
        if per_req:
            with conn.cursor() as cur:
                cur.execute("SELECT t.task_id, t.title, t.status, t.requirement_ids FROM tasks t WHERE t.project_id = %s AND t.requirement_ids && %s", (project_id, list(per_req)))
                tasks = list(cur.fetchall())
                cur.execute("SELECT req_uid, status FROM requirements WHERE project_id = %s AND valid_until IS NULL", (project_id,))
                status_now = {r["req_uid"]: r["status"] for r in cur.fetchall()}
            for t in tasks:
                reqs = list(t["requirement_ids"])
                if any(status_now.get(r) == "failed" for r in reqs):
                    new_status = "blocked"
                elif reqs and all(status_now.get(r) == "verified" for r in reqs):
                    new_status = "verified"
                else:
                    new_status = t["status"]
                result = f"run {label or 'unnamed'}: " + ", ".join(f"{r} {status_now.get(r)}" for r in reqs)
                record_task(project_id, t["task_id"], t["title"], status=new_status, req_ids=reqs, test_result=result, settings=settings)
                task_updates.append({"task_id": t["task_id"], "status": new_status})

        lc.append_event(conn, project_id, "test_run", label or None, {"totals": totals, "requirements": changes, "unmapped_tests": unmapped, "snapshot": snap})

    lessons = []
    for c in failures_for_lessons[:20]:
        module = (c["classname"].split(".")[-2] if c["classname"].count(".") >= 1 else c["classname"]) or "tests"
        lessons.append(record_lesson(project_id, module, symptom=f"Test {c['name']} failed: {c['message']}"[:300],
                                     root_cause="unconfirmed: the root cause of this failing test is not determined yet", fix="", settings=settings,
                                     test_ref=f"{c['classname']}::{c['name']}", run_id=label, commit_sha=commit_sha)["status"])

    # Phase 5A item 5 + auto-promotion: a finished run can both promote waiting fix-confirmed
    # candidates (1/2 -> 2/2) AND disprove contradicted lessons (quarantine / retire).
    contradictions: List[Dict[str, Any]] = []
    promotions: List[Dict[str, Any]] = []
    try:
        from src.ingestion.lesson_promotion import apply_run_observation

        for c in cases:
            if c["status"] in {"passed", "failed"} and label:
                obs = apply_run_observation(
                    project_id,
                    test_ref=f"{c['classname']}::{c['name']}",
                    test_name=c["name"],
                    status=c["status"],
                    run_id=label,
                    commit_sha=commit_sha,
                    settings=settings,
                )
                for a in obs:
                    if not a.get("changed"):
                        continue
                    if a.get("action") == "auto_promoted" or a.get("promoted"):
                        promotions.append(a)
                    else:
                        contradictions.append(a)
    except Exception:
        pass

    return {
        "project_id": project_id,
        "run": label,
        "totals": totals,
        "lesson_promotions": promotions,
        "lesson_contradictions": contradictions,
        "requirements": {r: {k: v for k, v in b.items() if k != "tests"} for r, b in per_req.items()},
        "status_changes": changes,
        "tasks": task_updates,
        "unmapped_tests": unmapped,
        "candidate_lessons": lessons.count("candidate"),
        "note": "Skipped tests verify nothing; `verified` needs an active marker link (a committed test that names the requirement).",
    }
