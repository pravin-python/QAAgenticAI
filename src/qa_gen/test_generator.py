from __future__ import annotations

"""
Traceable test plans and test suites from the knowledge base (`qa_kb.py generate-tests`), deterministic and without an LLM.

For each requirement (`REQ-*`) it writes:
  * a test plan `testplans/TP-<REQ>.md` in the project wiki: the acceptance clauses, boundary cases, matched endpoints and
    the exact BRD page to cite;
  * a pytest module and/or a Playwright spec under `<DATA_DIR>/generated_tests/<project>/`, every test carrying the
    `REQ-*` id so it links back to the requirement once it is committed to the repository.

Honesty rules: a check is generated only where the knowledge base supports it (an endpoint that exists gets a smoke test);
every other clause becomes a *skipped* / `fixme` test that says what a person must verify. A skipped test never counts as
verification, and generated files live outside the application repository until a person reviews and copies them.
"""

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.config import AppSettings, get_settings
from src.db.repository import KnowledgeRepository
from src.ingestion import lifecycle as lc
from src.ingestion.wiki_compiler import WikiCompiler, safe_inline

CLAUSE_WORDS = re.compile(r"\b(shall|must|should|may not|must not|within|at least|at most|no more than|no later than|only if|when|if|unless|required|prohibited)\b", re.I)
NUMBER = re.compile(
    r"(?P<n>\d+(?:\.\d+)?)\s*(?P<u>seconds?|secs?|ms|milliseconds?|minutes?|hours?|days?|weeks?|%|percent|times|attempts|characters|chars|MB|KB|GB|items|users|requests|retries)",
    re.I,
)
UPPER = re.compile(r"\b(within|at most|no more than|no later than|maximum|max|limit|timeout|up to|not exceed)\b", re.I)
LOWER = re.compile(r"\b(at least|minimum|min|no less than|not fewer than)\b", re.I)
STOP = {"the", "a", "an", "of", "to", "and", "or", "for", "with", "shall", "must", "should", "system", "user", "users", "that", "this", "when", "from", "have", "will", "each", "any"}


def _slug(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "_", text).strip("_").lower()


def extract_clauses(statement: str) -> List[str]:
    parts = re.split(r"(?<=[.;!?])\s+|\n+", statement or "")
    clauses = [p.strip() for p in parts if p.strip() and CLAUSE_WORDS.search(p)]
    return clauses or ([statement.strip()] if (statement or "").strip() else [])


def boundary_cases(clause: str) -> List[Dict[str, Any]]:
    """Boundary values around each number with a unit: the limit itself and one step beyond it."""
    cases: List[Dict[str, Any]] = []
    for m in NUMBER.finditer(clause):
        n, unit = float(m.group("n")), m.group("u")
        shown = (lambda v: str(int(v)) if float(v).is_integer() else str(v))
        around = clause[max(0, m.start() - 40): m.end() + 10]
        if LOWER.search(around):
            cases += [{"value": shown(n), "unit": unit, "expect": "accepted (at the minimum)"}, {"value": shown(n - 1), "unit": unit, "expect": "rejected (below the minimum)"}]
        elif UPPER.search(around):
            cases += [{"value": shown(n), "unit": unit, "expect": "accepted (at the limit)"}, {"value": shown(n + 1), "unit": unit, "expect": "rejected (beyond the limit)"}]
        else:
            cases.append({"value": shown(n), "unit": unit, "expect": "behaves as the requirement states for this value"})
    return cases


def _tokens(text: str) -> set:
    return {t for t in re.findall(r"[a-z]{4,}", (text or "").lower()) if t not in STOP}


def match_endpoints(statement: str, title: str, endpoints: List[Dict[str, Any]], limit: int = 3) -> List[Dict[str, Any]]:
    """Endpoints whose path or handler shares at least two meaningful words with the requirement."""
    want = _tokens(statement) | _tokens(title)
    scored = []
    for ep in endpoints:
        have = _tokens(re.sub(r"[/_:{}\-.]", " ", ep["path"] + " " + (ep.get("handler") or "")))
        score = len(want & have)
        if score >= 2 or (score >= 1 and len(have) <= 2 and (want & have)):
            scored.append((score, ep))
    scored.sort(key=lambda t: (-t[0], t[1]["path"]))
    return [ep for _s, ep in scored[:limit]]


def _path_sample(path: str) -> str:
    p = re.sub(r"\{[^}]*\}|:[A-Za-z_]+|<[^>]*>", "1", path)
    p = re.sub(r"\(\?P<[^>]*>[^)]*\)", "1", p)
    return p if p.startswith("/") else "/" + p


def _endpoint_rows(conn: Any, project_id: str, snap: int) -> List[Dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute("SELECT subject_key, object_value, evidence_span FROM facts WHERE project_id = %s AND snapshot_id = %s AND fact_type = 'endpoint' AND valid_until IS NULL",
                    (project_id, snap))
        rows = cur.fetchall()
    out = []
    for r in rows:
        method, _, path = (r["subject_key"] or "").partition(" ")
        value = r["object_value"] if isinstance(r["object_value"], dict) else {}
        out.append({"method": method.upper(), "path": path or "/", "handler": value.get("handler", ""), "span": r["evidence_span"]})
    return out


# ---------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------
def render_pytest(req: Dict[str, Any], cases: List[Dict[str, Any]], endpoints: List[Dict[str, Any]], allow_writes: bool = False) -> str:
    rid, slug = req["req_uid"], _slug(req["req_uid"])
    cite = f"[doc:{req['source_id']} p.{req['pdf_page_start']}]"
    lines = [
        f'"""Generated by QAAgenticAI for {rid} {cite}. Review before use; a skipped test verifies nothing."""',
        "import os", "", "import httpx", "import pytest", "",
        f'REQ_ID = "{rid}"  # {rid}', 'BASE_URL = os.environ.get("QA_BASE_URL", "http://localhost:8000")', "",
    ]
    n = 0
    for ep in endpoints:
        n += 1
        method = "get" if ep["method"] in {"GET", "ROUTE", "ANY"} else ep["method"].lower()
        if method in {"post", "put", "patch"} and allow_writes:
            lines += [
                f"def test_tc_{slug}_{n:02d}_{_slug(ep['method'] + '_' + ep['path'])[:40]}():",
                f"    # {rid} TC-{n:02d}: {ep['method']} {ep['path']} must not fail with a server error on an empty body (declared at {ep['span']})",
                "    # WARNING: this request may create or change data on BASE_URL. Run it against a test environment only.",
                f'    r = httpx.{method}(BASE_URL + "{_path_sample(ep["path"])}", json={{}}, timeout=10)',
                '    assert r.status_code < 500, f"server error {r.status_code}"', "",
            ]
            continue
        if method not in {"get", "head", "options"}:
            lines += [f"def test_tc_{slug}_{n:02d}_{_slug(ep['method'] + '_' + ep['path'])[:40]}():", f"    # {rid} TC-{n:02d}: {ep['method']} {ep['path']} (declared at {ep['span']})",
                      f'    pytest.skip("state-changing endpoint {ep["method"]} {ep["path"]}: write the request body and assertions by hand")', ""]
            continue
        lines += [
            f"def test_tc_{slug}_{n:02d}_{_slug(ep['method'] + '_' + ep['path'])[:40]}():",
            f"    # {rid} TC-{n:02d}: smoke test of the endpoint this requirement maps to (declared at {ep['span']})",
            f'    r = httpx.{method}(BASE_URL + "{_path_sample(ep["path"])}", timeout=10)',
            '    assert r.status_code < 500, f"server error {r.status_code}"',
            '    if "json" in r.headers.get("content-type", ""):', "        r.json()  # a JSON response must parse", "",
        ]
    for c in cases:
        n += 1
        what = c["clause"].replace('"', "'").replace("\n", " ")[:200]
        lines += [f"def test_tc_{slug}_{n:02d}_clause():", f"    # {rid} TC-{n:02d}: {what}"]
        for b in c["boundaries"]:
            lines.append(f"    #   boundary: {b['value']} {b['unit']} -> {b['expect']}")
        lines += [f'    pytest.skip("manual verification required: {what}")', ""]
    return "\n".join(lines) + "\n"


def render_playwright(req: Dict[str, Any], cases: List[Dict[str, Any]], endpoints: List[Dict[str, Any]]) -> str:
    rid = req["req_uid"]
    cite = f"[doc:{req['source_id']} p.{req['pdf_page_start']}]"
    lines = [f"// Generated by QAAgenticAI for {rid} {cite}. Review before use.", "import { test, expect } from '@playwright/test';", "",
             "const BASE = process.env.QA_BASE_URL ?? 'http://localhost:3000';", ""]
    n = 0
    for ep in endpoints:
        if ep["method"] not in {"GET", "ROUTE", "ANY"} or re.match(r"^/?(api|v\d+)/", ep["path"].lstrip("/") + "/") or ep["path"].lstrip("/").startswith(("api", "v1", "v2")):
            continue
        n += 1
        lines += [f"test('{rid} TC-{n:02d} page {ep['path']} loads', async ({{ page }}) => {{", f"  const r = await page.goto(BASE + '{_path_sample(ep['path'])}');",
                  "  expect(r?.status() ?? 0).toBeLessThan(500);", "});", ""]
    for c in cases:
        n += 1
        what = c["clause"].replace("'", "\\'").replace("\n", " ")[:200]
        lines += [f"test.fixme('{rid} TC-{n:02d} {what}', async ({{ page }}) => {{", "  // steps to write by hand; boundaries:"]
        lines += [f"  //   {b['value']} {b['unit']} -> {b['expect']}" for b in c["boundaries"]]
        lines += ["});", ""]
    return "\n".join(lines) + "\n"


def render_plan(project_id: str, req: Dict[str, Any], cases: List[Dict[str, Any]], endpoints: List[Dict[str, Any]], kinds: List[str]) -> str:
    rid = req["req_uid"]
    lines = [
        "---", f"id: TP-{rid}", f"project_id: {project_id}", "type: task", "status: draft", f"requirement: {rid}", "---",
        f"# Test plan for {rid}", "",
        f"**Requirement** `[doc:{req['source_id']} p.{req['pdf_page_start']}]`: {safe_inline(req['title'], 120, 20)}", "",
        f"> {(req['statement'] or '').strip()[:600]}", "", "## Test cases", "", "| Id | Check | Automation |", "|---|---|---|",
    ]
    n = 0
    for ep in endpoints:
        n += 1
        lines.append(f"| TC-{n:02d} | Endpoint `{ep['method']} {ep['path']}` answers without a server error (`[{ep['span']}]`) | smoke test generated |")
    for c in cases:
        n += 1
        lines.append(f"| TC-{n:02d} | {c['clause'].replace('|', '/')[:180]} | {'boundary cases listed, ' if c['boundaries'] else ''}manual / to be written |")
    if any(c["boundaries"] for c in cases):
        lines += ["", "## Boundary values", ""]
        for c in cases:
            for b in c["boundaries"]:
                lines.append(f"- {b['value']} {b['unit']}: {b['expect']} (from: {c['clause'][:100]})")
    lines += ["", "## Generated files", *[f"- {k}" for k in kinds], "",
              "Generated tests are skipped or `fixme` where the knowledge base cannot supply a check. A requirement becomes `tested` only when a committed "
              "test names `" + rid + "`, and `verified` only after a run in which that test passed (`record-test-run`)."]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------
def generate_tests(project_id: str, req_ids: Optional[List[str]] = None, kind: str = "both", settings: Optional[AppSettings] = None, allow_writes: bool = False) -> Dict[str, Any]:
    if kind not in {"pytest", "playwright", "both"}:
        raise ValueError("kind must be pytest, playwright or both")
    settings = settings or get_settings()
    out_dir = settings.resolved_data_dir / "generated_tests" / project_id
    wiki = WikiCompiler(settings.wiki_dir / project_id)
    with KnowledgeRepository(settings.database_url).connect() as conn:
        snap = lc.active_snapshot(conn, project_id)
        if snap is None:
            raise ValueError(f"No active snapshot for project '{project_id}'. Ingest the repository and the BRD first.")
        with conn.cursor() as cur:
            sql = "SELECT req_uid, title, statement, source_id, pdf_page_start, category FROM requirements WHERE project_id = %s AND valid_until IS NULL"
            params: List[Any] = [project_id]
            if req_ids:
                sql += " AND req_uid = ANY(%s)"
                params.append([r.upper() for r in req_ids])
            cur.execute(sql + " ORDER BY req_uid", params)
            reqs = list(cur.fetchall())
        endpoints = _endpoint_rows(conn, project_id, snap)
    if not reqs:
        return {"status": "no_requirements", "message": "No requirements found. Ingest a BRD first, or check the ids.", "files": []}
    out_dir.mkdir(parents=True, exist_ok=True)
    files: List[str] = []
    summary: List[Dict[str, Any]] = []
    for req in reqs:
        cases = [{"clause": c, "boundaries": boundary_cases(c)} for c in extract_clauses(req["statement"])]
        eps = match_endpoints(req["statement"], req["title"], endpoints)
        made: List[str] = []
        slug = _slug(req["req_uid"])
        if kind in {"pytest", "both"}:
            f = out_dir / f"test_{slug}.py"
            f.write_text(render_pytest(req, cases, eps, allow_writes), encoding="utf-8")
            made.append(f.name)
        if kind in {"playwright", "both"}:
            f = out_dir / f"{slug}.spec.ts"
            f.write_text(render_playwright(req, cases, eps), encoding="utf-8")
            made.append(f.name)
        wiki._write_file(f"testplans/TP-{req['req_uid']}.md", render_plan(project_id, req, cases, eps, made))
        files += made
        summary.append({"requirement": req["req_uid"], "clauses": len(cases), "endpoints": len(eps), "boundary_cases": sum(len(c["boundaries"]) for c in cases), "files": made})
    wiki.append_log(f"Generated test plans for {len(reqs)} requirement(s)")
    return {"status": "ok", "project_id": project_id, "output_dir": str(out_dir), "requirements": len(reqs), "files": files, "plans": f"testplans/ ({len(reqs)})", "summary": summary,
            "next": "Review the files, copy them into the repository's tests folder, commit, and re-ingest: the REQ marker then links each test to its requirement."}
