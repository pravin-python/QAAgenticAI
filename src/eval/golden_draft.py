from __future__ import annotations

"""
Draft a golden file from the knowledge base itself (`qa_kb.py golden-draft`).

It writes questions whose gold evidence is known from the extracted facts, so `eval` can run on a project today:

  * answerable, code:   "Where is the endpoint `GET /v1/x` handled?"  gold = the handler's file and lines
                        "Where is `Class.method` defined?"            gold = the symbol's file and lines
  * answerable, brd:    "What does REQ-001 require?"                  gold = the requirement's pages
  * unanswerable:       near-miss endpoints that do not exist (a real path with one segment changed) and technologies the
                        repository never mentions (checked against the stored text), a quarter of the file

HONEST LIMIT: these questions are mechanical and are derived from what the extractors already found, so a good score proves
that retrieval finds *known facts*, not that it answers what real users ask. Treat the result as a regression baseline and
replace or add real questions (a person's own) before trusting any tuned number. Every line is flagged `"draft": true`.
"""

import json
import random
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.config import AppSettings, get_settings
from src.db.repository import KnowledgeRepository
from src.ingestion import lifecycle as lc

ABSENT_TECH = ["kafka", "rabbitmq", "redis", "graphql", "websocket", "saml", "oauth2", "stripe", "paypal", "elasticsearch", "mongodb", "kubernetes", "terraform", "grpc"]
MAX_SPAN = 40


def _mutate_path(path: str, rng: random.Random) -> str:
    parts = [p for p in path.split("/") if p]
    if not parts:
        return "/missing"
    i = rng.randrange(len(parts))
    parts[i] = parts[i] + "-archive" if not parts[i].startswith((":", "{", "<")) else "history"
    return "/" + "/".join(parts)


def draft_golden(project_id: str, count: int = 40, seed: int = 7, settings: Optional[AppSettings] = None) -> List[Dict[str, Any]]:
    settings = settings or get_settings()
    rng = random.Random(seed)
    answerable: List[Dict[str, Any]] = []
    existing_paths: List[str] = []
    with KnowledgeRepository(settings.database_url).connect() as conn:
        snap = lc.active_snapshot(conn, project_id)
        if snap is None:
            raise ValueError(f"No active snapshot for project '{project_id}'.")
        with conn.cursor() as cur:
            cur.execute("SELECT subject_key, evidence_span FROM facts WHERE project_id = %s AND snapshot_id = %s AND fact_type = 'endpoint' AND valid_until IS NULL ORDER BY subject_key", (project_id, snap))
            endpoints = list(cur.fetchall())
            cur.execute(
                "SELECT name, source_path, line_start, line_end, node_kind FROM kg_nodes WHERE project_id = %s AND snapshot_id = %s AND node_kind IN ('class', 'function', 'method', 'php_class', 'php_method') "
                "AND source_path IS NOT NULL AND line_start IS NOT NULL AND (line_end - line_start) BETWEEN 3 AND %s ORDER BY source_path, line_start", (project_id, snap, MAX_SPAN * 3))
            symbols = list(cur.fetchall())
            cur.execute("SELECT req_uid, title, source_id, pdf_page_start, pdf_page_end FROM requirements WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL ORDER BY req_uid", (project_id, snap))
            reqs = list(cur.fetchall())
            absent = []
            for tech in ABSENT_TECH:
                cur.execute("SELECT 1 FROM knowledge_units WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL AND unit_type <> 'wiki_chunk' AND content ILIKE %s LIMIT 1", (project_id, snap, f"%{tech}%"))
                if not cur.fetchone():
                    absent.append(tech)

    for ep in endpoints:
        # evidence_span is `path::handler:line@commit` for Python routes and `path:line@commit` otherwise
        m = re.match(r"^(?P<path>[^:@]+?)(?:::(?P<fn>[^:@]+))?:(?P<line>\d+)@", ep["evidence_span"] or "")
        method, _, path = (ep["subject_key"] or "").partition(" ")
        if not m or not path:
            continue
        existing_paths.append(path)
        line = int(m.group("line"))
        gold = [{"path": m.group("path"), "line_start": max(1, line - 2), "line_end": line + MAX_SPAN}]
        if m.group("fn"):
            # The route string lives in a decorator that is not part of the function's text, so the question names the
            # handler (retrievable) and asks for the route; `query_facts('endpoints')` answers the other direction.
            answerable.append({"question": f"Which HTTP route does the function `{m.group('fn').split('.')[-1]}` in `{m.group('path')}` serve?", "category": "endpoint", "gold": gold})
        else:
            answerable.append({"question": f"Where is the endpoint `{method} {path}` handled?", "category": "endpoint", "gold": gold})
    for s in symbols:
        label = s["name"].split("::")[-1]
        answerable.append({"question": f"Where is `{label}` defined and what does it do?", "category": "symbol",
                           "gold": [{"path": s["source_path"], "line_start": s["line_start"], "line_end": s["line_end"]}]})
    for r in reqs:
        answerable.append({"question": f"What does requirement {r['req_uid']} ({r['title'][:60]}) require?", "category": "requirement",
                           "gold": [{"source_id": r["source_id"], "page_start": r["pdf_page_start"], "page_end": r["pdf_page_end"] or r["pdf_page_start"]}]})

    unanswerable: List[Dict[str, Any]] = []
    for path in existing_paths[:20]:
        unanswerable.append({"question": f"What does the endpoint `GET {_mutate_path(path, rng)}` do?", "category": "near_miss"})
    for tech in absent[:10]:
        unanswerable.append({"question": f"How is {tech.capitalize()} used in this project?", "category": "absent_technology"})
    rng.shuffle(unanswerable)

    n_un = max(1, count // 4) if unanswerable else 0
    n_ans = count - n_un
    by_cat: Dict[str, List[Dict[str, Any]]] = {}
    for a in answerable:
        by_cat.setdefault(a["category"], []).append(a)
    picked: List[Dict[str, Any]] = []
    while len(picked) < n_ans and any(by_cat.values()):  # round-robin so every kind is represented
        for cat in sorted(by_cat):
            if by_cat[cat] and len(picked) < n_ans:
                picked.append(by_cat[cat].pop(rng.randrange(len(by_cat[cat]))))
    items = [{**p, "answerable": True} for p in picked] + [{**u, "answerable": False} for u in unanswerable[:n_un]]
    rng.shuffle(items)
    return [{"id": f"d{i + 1:03d}", "draft": True, **it} for i, it in enumerate(items)]


def write_golden(project_id: str, out: Path, count: int = 40, seed: int = 7) -> Dict[str, Any]:
    items = draft_golden(project_id, count, seed)
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text("\n".join(json.dumps(i, ensure_ascii=False) for i in items) + "\n", encoding="utf-8")
    cats: Dict[str, int] = {}
    for i in items:
        cats[i["category"]] = cats.get(i["category"], 0) + 1
    return {"file": str(out), "questions": len(items), "answerable": sum(1 for i in items if i["answerable"]), "unanswerable": sum(1 for i in items if not i["answerable"]), "by_category": cats,
            "warning": "Mechanical questions derived from the extractors' own output: a regression baseline, not a measure of real user questions. Review and add real ones."}
