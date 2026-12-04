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
from src.ingestion.ui_selector_extractor import boundary_values, sample_valid_value
from src.ingestion.wiki_compiler import WikiCompiler, safe_inline

CLAUSE_WORDS = re.compile(r"\b(shall|must|should|may not|must not|within|at least|at most|no more than|no later than|only if|when|if|unless|required|prohibited)\b", re.I)
NUMBER = re.compile(
    r"(?P<n>\d+(?:\.\d+)?)\s*(?P<u>seconds?|secs?|ms|milliseconds?|minutes?|hours?|days?|weeks?|%|percent|times|attempts|characters|chars|MB|KB|GB|items|users|requests|retries)",
    re.I,
)
FIXED_WAIT = re.compile(r"\b(waitForTimeout|wait_for_timeout)\s*\(|\bsetTimeout\s*\(|\btime\.sleep\s*\(")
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
        out.append({
            "method": method.upper(), "path": path or "/", "handler": value.get("handler", ""),
            "span": r["evidence_span"], "required_roles": list(value.get("required_roles") or []),
        })
    return out


def _plugin_checklists(conn: Any, project_id: str, snap: int) -> List[Dict[str, Any]]:
    """Phase 5E: plugin / custom-module QA checklist items from `composer_package` facts."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT subject_key, object_value FROM facts WHERE project_id = %s AND snapshot_id = %s AND fact_type = 'composer_package' AND valid_until IS NULL",
            (project_id, snap),
        )
        rows = cur.fetchall()
    out: List[Dict[str, Any]] = []
    for r in rows:
        v = r["object_value"] if isinstance(r["object_value"], dict) else {}
        for item in v.get("qa_checklist") or []:
            if isinstance(item, dict) and item.get("case"):
                out.append({"plugin": r["subject_key"], "tier": v.get("tier") or "", "case": item["case"], "evidence": item.get("evidence") or ""})
    return out


def _form_rows(conn: Any, project_id: str, snap: int) -> List[Dict[str, Any]]:
    """Forms the extractor found (Phase 5C): exact locators, constraints and submit endpoint, straight from `kg_nodes.properties`."""
    with conn.cursor() as cur:
        cur.execute("SELECT name, source_path, line_start, community_id, properties FROM kg_nodes WHERE project_id = %s AND snapshot_id = %s AND node_kind = 'ui_form' ORDER BY source_path, line_start LIMIT 300",
                    (project_id, snap))
        rows = cur.fetchall()
    out = []
    for r in rows:
        p = r["properties"] if isinstance(r["properties"], dict) else {}
        out.append({"name": r["name"], "path": r["source_path"], "line": r["line_start"], "module": r["community_id"], "fields": p.get("fields") or [],
                    "action": p.get("action_path") or p.get("action_route_name"), "method": p.get("method") or "GET", "submit": p.get("submit_playwright"),
                    "submit_css": p.get("submit_locator"), "form_locator": (p.get("form_locators") or {}).get("best_playwright")})
    return out


def module_profiles(wiki_dir: Path) -> Dict[str, Dict[str, Any]]:
    """`risk_score` and `required_roles` from the `modules/*.md` frontmatter (written by the wiki compiler)."""
    import json

    profiles: Dict[str, Dict[str, Any]] = {}
    mod_dir = wiki_dir / "modules"
    if not mod_dir.is_dir():
        return profiles
    for f in sorted(mod_dir.glob("*.md")):
        head = f.read_text(encoding="utf-8", errors="replace")[:2500]
        risk = re.search(r"^risk_score:\s*(\d+)", head, re.M)
        roles = re.search(r"^required_roles:\s*(\[.*\])\s*$", head, re.M)
        try:
            role_list = json.loads(roles.group(1)) if roles else []
        except ValueError:
            role_list = []
        profiles[f.stem] = {"risk_score": int(risk.group(1)) if risk else 0, "required_roles": role_list}
    return profiles


def match_forms(statement: str, title: str, forms: List[Dict[str, Any]], limit: int = 2) -> List[Dict[str, Any]]:
    """Forms whose name, action, field names or template path share at least two meaningful words with the requirement."""
    want = _tokens(statement) | _tokens(title)
    scored = []
    for f in forms:
        have = _tokens(re.sub(r"[/_:{}\-.\[\]]", " ", " ".join([f["name"] or "", str(f["action"] or ""), f["path"] or ""] + [str(x.get("name")) for x in f["fields"]])))
        score = len(want & have)
        if score >= 2:
            scored.append((score, f))
    scored.sort(key=lambda t: (-t[0], t[1]["path"] or ""))
    return [f for _s, f in scored[:limit]]


def load_module_qa_matrix(wiki_dir: Path) -> Dict[str, List[Dict[str, str]]]:
    """Phase 5C: parse `## QA Test Scenarios & Edge Cases [EXTRACTED]` table rows from `modules/*.md`."""
    matrix: Dict[str, List[Dict[str, str]]] = {}
    mod_dir = wiki_dir / "modules"
    if not mod_dir.is_dir():
        return matrix
    marker = "## QA Test Scenarios & Edge Cases [EXTRACTED]"
    cols = ("id", "kind", "scenario", "preconditions", "valid_inputs", "invalid_inputs", "expected", "expected_db", "selectors", "evidence")
    for f in sorted(mod_dir.glob("*.md")):
        text = f.read_text(encoding="utf-8", errors="replace")
        if marker not in text:
            continue
        section = text.split(marker, 1)[1].split("\n## ", 1)[0]
        rows: List[Dict[str, str]] = []
        for line in section.splitlines():
            s = line.strip()
            if not s.startswith("| QA-"):
                continue
            parts = [p.strip() for p in re.split(r"(?<!\\)\|", s.strip("|"))]
            if len(parts) >= len(cols):
                row = {k: parts[i].replace("\\|", "|") for i, k in enumerate(cols)}
                row["module"] = f.stem
                rows.append(row)
        if rows:
            matrix[f.stem] = rows
    return matrix


def match_qa_matrix(statement: str, title: str, matrix_by_module: Dict[str, List[Dict[str, str]]], limit: int = 6) -> List[Dict[str, str]]:
    """QA matrix rows from `modules/*.md` sharing meaningful terms with the requirement."""
    want = _tokens(statement) | _tokens(title)
    scored: List[Tuple[int, Dict[str, str]]] = []
    for mod, rows in matrix_by_module.items():
        mod_toks = _tokens(mod.replace("_", " "))
        for row in rows:
            have = mod_toks | _tokens(re.sub(r"[`/_:{}\-.\[\]]", " ", f"{row['scenario']} {row['expected_db']} {row['selectors']}"))
            score = len(want & have)
            if score >= 2:
                scored.append((score, row))
    scored.sort(key=lambda t: (-t[0], t[1]["id"]))
    return [r for _s, r in scored[:limit]]


def match_plugin_checklists(statement: str, title: str, checklists: List[Dict[str, Any]], limit: int = 4) -> List[Dict[str, Any]]:
    """Phase 5E plugin QA checklist items matching the requirement."""
    want = _tokens(statement) | _tokens(title)
    scored: List[Tuple[int, Dict[str, Any]]] = []
    for item in checklists:
        have = _tokens(re.sub(r"[`/_:{}\-.\\]", " ", f"{item['plugin']} {item['case']}"))
        score = len(want & have)
        if score >= 2:
            scored.append((score, item))
    scored.sort(key=lambda t: (-t[0], t[1]["plugin"], t[1]["case"]))
    return [i for _s, i in scored[:limit]]


def _form_risk(form: Dict[str, Any], profiles: Dict[str, Dict[str, Any]]) -> int:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", form.get("module") or "").strip("_") or "root"
    return int(profiles.get(slug, {}).get("risk_score", 0))


def _req_risk(req: Dict[str, Any], forms: List[Dict[str, Any]], matrix: Dict[str, List[Dict[str, str]]], profiles: Dict[str, Dict[str, Any]]) -> int:
    scores = [_form_risk(f, profiles) for f in match_forms(req["statement"], req["title"], forms)]
    for row in match_qa_matrix(req["statement"], req["title"], matrix):
        scores.append(int(profiles.get(row.get("module", ""), {}).get("risk_score", 0)))
    return max(scores) if scores else 0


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
        if ep.get("required_roles"):
            n += 1
            roles_str = ", ".join(ep["required_roles"][:6])
            lines += [
                f"def test_tc_{slug}_{n:02d}_{_slug(ep['method'] + '_' + ep['path'])[:32]}_authz():",
                f"    # {rid} TC-{n:02d}: authorization guard on {ep['method']} {ep['path']} requires [{roles_str}] ({ep['span']})",
                f'    pytest.skip("verify unauthenticated / under-privileged request to {ep["method"]} {ep["path"]} returns 401/403 (required_roles: {roles_str})")',
                "",
            ]
    for c in cases:
        n += 1
        what = c["clause"].replace('"', "'").replace("\n", " ")[:200]
        lines += [f"def test_tc_{slug}_{n:02d}_clause():", f"    # {rid} TC-{n:02d}: {what}"]
        for b in c["boundaries"]:
            lines.append(f"    #   boundary: {b['value']} {b['unit']} -> {b['expect']}")
        lines += [f'    pytest.skip("manual verification required: {what}")', ""]
    return "\n".join(lines) + "\n"


def render_playwright(req: Dict[str, Any], cases: List[Dict[str, Any]], endpoints: List[Dict[str, Any]], forms: Optional[List[Dict[str, Any]]] = None) -> str:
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
    for fi, form in enumerate(forms or [], 1):  # Phase 5C: exact repo-extracted locators, never guessed ones
        n += 1
        env = f"QA_FORM_PAGE_{fi}"
        lines += [f"test('{rid} TC-{n:02d} form {form['name']} accepts valid input ({form['path']}:{form['line']})', async ({{ page }}) => {{",
                  f"  test.skip(!process.env.{env}, 'set {env} to the page path that renders {form['path']}');",
                  f"  await page.goto(BASE + (process.env.{env} ?? '/'));"]
        for fld in form["fields"]:
            loc = fld.get("playwright")
            if not loc:
                continue
            value = sample_valid_value({"constraints": {**fld.get("constraints", {}), "type": fld.get("type")}})
            if fld.get("type") == "select":
                lines.append(f"  await {loc}.selectOption('{value}');")
            elif fld.get("type") in {"checkbox", "radio"}:
                lines.append(f"  await {loc}.check();")
            else:
                lines.append(f"  await {loc}.fill('{value}');")
        if form.get("submit"):
            lines.append(f"  await {form['submit']}.click();  // submits {form['method']} {form['action'] or '(no static action)'}")
        else:
            lines.append("  // no static submit locator was extracted for this form")
        lines += ["  // assert the outcome the requirement states here", "});", ""]
        for fld in form["fields"]:
            for b in boundary_values({"constraints": {**fld.get("constraints", {}), "type": fld.get("type")}})[:3]:
                n += 1
                lines += [f"test.fixme('{rid} TC-{n:02d} {form['name']}.{fld.get('name')}: {b['input']} -> {b['expect']}', async ({{ page }}) => {{",
                          f"  // locator: {fld.get('playwright') or fld.get('locator') or '(none extracted)'}  (from {form['path']}:{fld.get('line')})", "});", ""]
    for c in cases:
        n += 1
        what = c["clause"].replace("'", "\\'").replace("\n", " ")[:200]
        lines += [f"test.fixme('{rid} TC-{n:02d} {what}', async ({{ page }}) => {{", "  // steps to write by hand; boundaries:"]
        lines += [f"  //   {b['value']} {b['unit']} -> {b['expect']}" for b in c["boundaries"]]
        lines += ["});", ""]
    code = "\n".join(lines) + "\n"
    if FIXED_WAIT.search(code):  # a fixed sleep is the main source of flaky UI tests: web-first assertions wait by themselves
        raise ValueError("generated Playwright code must not contain waitForTimeout / fixed sleeps; use expect(locator) auto-waiting")
    return code


def render_plan(
    project_id: str,
    req: Dict[str, Any],
    cases: List[Dict[str, Any]],
    endpoints: List[Dict[str, Any]],
    kinds: List[str],
    forms: Optional[List[Dict[str, Any]]] = None,
    qa_scenarios: Optional[List[Dict[str, str]]] = None,
    plugin_cases: Optional[List[Dict[str, Any]]] = None,
) -> str:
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
    if forms:
        lines += ["", "## UI selectors extracted from the repository", ""]
        for f in forms:
            lines.append(f"- `{f['name']}` (`{f['path']}:{f['line']}`) submits `{f['method']} {f['action'] or '(no static action)'}`: "
                         + ", ".join(f"`{x.get('playwright') or x.get('locator')}`" for x in f["fields"] if x.get("playwright") or x.get("locator")))
    if qa_scenarios:
        lines += ["", "## QA Matrix Scenarios (from modules/*.md)", "", "| Id | Kind | Scenario | Expected DB | Selectors | Evidence |", "|---|---|---|---|---|---|"]
        for s in qa_scenarios:
            lines.append(f"| {s['id']} | {s['kind']} | {s['scenario'].replace('|', '/')} | {s['expected_db'].replace('|', '/')} | {s['selectors'].replace('|', '/')} | {s['evidence']} |")
    if plugin_cases:
        lines += ["", "## Plugin QA Checks (from customizations/)", ""]
        for pc in plugin_cases:
            lines.append(f"- `{pc['plugin']}` ({pc['tier']}): {pc['case']} (`{pc['evidence']}`)")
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
        forms = _form_rows(conn, project_id, snap)
        plugin_checks = _plugin_checklists(conn, project_id, snap)
    if not reqs:
        return {"status": "no_requirements", "message": "No requirements found. Ingest a BRD first, or check the ids.", "files": []}
    profiles = module_profiles(settings.wiki_dir / project_id)
    qa_matrix = load_module_qa_matrix(settings.wiki_dir / project_id)
    if profiles and (forms or qa_matrix):  # high-risk modules first (risk_score from the module frontmatter)
        reqs.sort(key=lambda r: -_req_risk(r, forms, qa_matrix, profiles))
    out_dir.mkdir(parents=True, exist_ok=True)
    files: List[str] = []
    summary: List[Dict[str, Any]] = []
    for req in reqs:
        cases = [{"clause": c, "boundaries": boundary_cases(c)} for c in extract_clauses(req["statement"])]
        eps = match_endpoints(req["statement"], req["title"], endpoints)
        matched_forms = match_forms(req["statement"], req["title"], forms)
        matched_matrix = match_qa_matrix(req["statement"], req["title"], qa_matrix)
        matched_plugins = match_plugin_checklists(req["statement"], req["title"], plugin_checks)
        made: List[str] = []
        slug = _slug(req["req_uid"])
        if kind in {"pytest", "both"}:
            f = out_dir / f"test_{slug}.py"
            f.write_text(render_pytest(req, cases, eps, allow_writes), encoding="utf-8")
            made.append(f.name)
        if kind in {"playwright", "both"}:
            f = out_dir / f"{slug}.spec.ts"
            f.write_text(render_playwright(req, cases, eps, matched_forms), encoding="utf-8")
            made.append(f.name)
        wiki._write_file(f"testplans/TP-{req['req_uid']}.md", render_plan(project_id, req, cases, eps, made, matched_forms, matched_matrix, matched_plugins))
        files += made
        summary.append({"requirement": req["req_uid"], "clauses": len(cases), "endpoints": len(eps), "forms": len(matched_forms), "matrix_scenarios": len(matched_matrix), "plugin_checks": len(matched_plugins), "boundary_cases": sum(len(c["boundaries"]) for c in cases), "files": made})
    wiki.append_log(f"Generated test plans for {len(reqs)} requirement(s)")
    return {"status": "ok", "project_id": project_id, "output_dir": str(out_dir), "requirements": len(reqs), "files": files, "plans": f"testplans/ ({len(reqs)})", "summary": summary,
            "next": "Review the files, copy them into the repository's tests folder, commit, and re-ingest: the REQ marker then links each test to its requirement."}


def select_impacted_checkout_tests(changed_files: Any, **kwargs: Any) -> Dict[str, Any]:
    """Phase 5D hook: only the checkout scenarios a change can affect (graph blast radius). Implemented in `checkout_impact.py`."""
    from src.qa_gen.checkout_impact import select_impacted_checkout_tests as _select

    return _select(changed_files, **kwargs)
