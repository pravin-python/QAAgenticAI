from __future__ import annotations

"""
Phase 5C wiki upgrades and Phase 5E pages (deterministic, no LLM).

  * `module_qa_profile()`  ->  `risk_score`, `has_ui_selectors`, `required_roles` for the `modules/*.md` frontmatter;
  * `build_qa_matrix()`    ->  the `## QA Test Scenarios & Edge Cases [EXTRACTED]` section of a module article: scenarios with
                               preconditions, valid inputs, invalid / boundary inputs, expected database state and UI selectors,
                               every row carrying the span it was derived from;
  * `render_extra_pages()` ->  `architecture/db_state_machines.md`, `architecture/validation_rules.md`, `architecture/test_environment.md`,
                               `architecture/risk_hotspots.md` and the `sources/` + `customizations/` composer pages.

Nothing here invents a check: a row exists only because an extractor found the field, rule, table, role or transition it cites.
Wiki pages stay navigation aids; the cited raw lines are the evidence.
"""

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from src.ingestion import composer_analyzer, schema_extractor, test_environment
from src.ingestion.git_ingestor import EXPOSURE_PATH
from src.ingestion.ui_selector_extractor import boundary_values, sample_valid_value

MAX_ROWS = 60
UI_KINDS = {"ui_form", "ui_field", "ui_element"}


def _cell(v: Any) -> str:
    return "" if v is None else str(v).replace("|", "\\|").replace("\n", " ")


def _span(node: Dict[str, Any], commit_sha: str) -> str:
    return f"{node.get('source_path') or 'unknown'}:{node.get('line_start') or 1}@{commit_sha[:10]}"


def _props(node: Dict[str, Any]) -> Dict[str, Any]:
    return node.get("properties") or {}


def module_qa_profile(member_nodes: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Frontmatter values for one module article."""
    risk, basis = 0, "no bug-fix history and no payment/auth path"
    exposure_paths = []
    for n in member_nodes:
        p = _props(n)
        if n.get("node_kind") == "file" and isinstance(p.get("risk_score"), (int, float)) and p["risk_score"] > risk:
            risk, basis = int(p["risk_score"]), f"{p.get('fix_commits', 0)} bug-fix commit(s) touched {n.get('source_path')}"
        if n.get("source_path") and EXPOSURE_PATH.search(n["source_path"]) and n.get("node_kind") == "file":
            exposure_paths.append(n["source_path"])
    if exposure_paths and risk < 15:
        risk, basis = 15, f"payment/checkout/auth exposure ({exposure_paths[0]}); no bug-fix history read"
    roles: List[str] = []
    for n in member_nodes:
        for r in _props(n).get("required_roles") or []:
            if r not in roles:
                roles.append(r)
    return {
        "risk_score": risk, "risk_basis": basis, "has_ui_selectors": any(n.get("node_kind") in UI_KINDS for n in member_nodes),
        "required_roles": sorted(roles)[:30],
    }


def frontmatter_lines(profile: Dict[str, Any]) -> str:
    return (
        f"risk_score: {profile['risk_score']}\n"
        f"risk_basis: {json.dumps(profile['risk_basis'])}\n"
        f"has_ui_selectors: {'true' if profile['has_ui_selectors'] else 'false'}\n"
        f"required_roles: {json.dumps(profile['required_roles'])}\n"
    )


def build_qa_matrix(
    slug: str, member_nodes: List[Dict[str, Any]], edges: List[Dict[str, Any]], node_by_id: Dict[str, Dict[str, Any]], commit_sha: str,
) -> Tuple[List[Dict[str, Any]], str]:
    """(rows, markdown section). Rows are dicts so a test generator can read them without parsing Markdown."""
    ids = {n["node_id"] for n in member_nodes}
    rows: List[Dict[str, Any]] = []
    tables = [n for n in member_nodes if n.get("node_kind") in {"db_table", "mg_db_table"} and _props(n).get("column_details")]
    machines = [n for n in member_nodes if n.get("node_kind") == "state_machine"]
    rule_sets = [n for n in member_nodes if n.get("node_kind") == "validation_rule_set"]
    forms = [n for n in member_nodes if n.get("node_kind") == "ui_form"]
    guarded = [n for n in member_nodes if _props(n).get("required_roles") and n.get("node_kind") not in {"mg_module", "file", "ui_form"}]
    table_names = ", ".join(f"`{t['name']}`" for t in tables[:4])
    db_hint = (f"module tables (confirm which one the flow writes): {table_names}" if tables else "no table extracted for this module")
    seq = [0]

    def add(kind: str, scenario: str, pre: str, valid: str, invalid: str, expected: str, db: str, selectors: str, evidence: str, tag: str = "EXTRACTED") -> None:
        if len(rows) >= MAX_ROWS:
            return
        seq[0] += 1
        rows.append({"id": f"QA-{slug[:24]}-{seq[0]:02d}", "kind": kind, "scenario": scenario, "preconditions": pre, "valid_inputs": valid, "invalid_inputs": invalid,
                     "expected": expected, "expected_db": db, "selectors": selectors, "evidence": evidence, "tag": tag})

    def target_roles(form: Dict[str, Any]) -> List[str]:
        out: List[str] = []
        for e in edges:
            if e["src_node_id"] == form["node_id"] and e["edge_kind"] == "submits_to":
                out += _props(node_by_id.get(e["dst_node_id"], {})).get("required_roles") or []
        return list(dict.fromkeys(out))

    for form in forms[:12]:
        p = _props(form)
        fields = [f for f in (p.get("fields") or []) if f.get("name")]
        valid = ", ".join(f"{f['name']}=`{sample_valid_value({'constraints': {**f.get('constraints', {}), 'type': f.get('type')}})}`" for f in fields[:8]) or "(no visible fields)"
        sel = ", ".join(f"`{s}`" for s in (p.get("selectors") or [])[:8]) or "(no static locator)"
        roles = target_roles(form)
        pre = "page reachable" + (f"; role(s): {', '.join(roles)}" if roles else "") + ("; CSRF token present" if p.get("csrf_token") else "")
        endpoint = f"{p.get('method') or 'GET'} {p.get('submit_endpoint') or '(no static action)'}"
        add("form-valid", f"Submit `{form['name']}` with valid data", pre, valid, "-", f"request {endpoint} accepted (no validation error)", db_hint, sel, _span(form, commit_sha),
            "INFERRED" if p.get("submit_basis", "") and "convention" in (p.get("submit_basis") or "") else "EXTRACTED")
        for f in fields:
            for case in boundary_values({"constraints": {**f.get("constraints", {}), "type": f.get("type")}}):
                add("form-boundary", f"`{form['name']}` field `{f['name']}`: {case['input']}", pre, "-", f"{f['name']} = {case['input']}", case["expect"],
                    "no row written on rejection", f"`{f.get('playwright') or f.get('locator') or f['name']}`", f"{form.get('source_path')}:{f.get('line') or form.get('line_start')}@{commit_sha[:10]}")
        if p.get("csrf_token") is False and (p.get("method") or "GET").upper() != "GET":
            add("form-security", f"Submit `{form['name']}` without a CSRF token", pre, "-", "token removed", "rejected (403/419) if the framework enforces CSRF",
                "no row written", sel, _span(form, commit_sha), "INFERRED")
    for rs in rule_sets[:15]:
        p = _props(rs)
        for field, toks in list((p.get("rules") or {}).items())[:12]:
            for case in schema_extractor.rule_boundaries(toks):
                add("validation", f"`{rs['name']}.{field}`: {case['input']}", "request reaches the validator", "-", f"{field} = {case['input']}", case["expect"],
                    "no row written on rejection", "-", _span(rs, commit_sha))
    for t in tables[:12]:
        p = _props(t)
        nn = p.get("not_null_columns") or []
        if nn:
            add("db-state", f"After a successful write to `{t['name']}`, NOT NULL columns are filled", "valid flow executed", "-", "-", "row exists", f"`{t['name']}`: " + ", ".join(nn[:8]) + " are not null",
                "-", _span(t, commit_sha))
        for u in (p.get("unique_columns") or [])[:3]:
            add("db-state", f"Duplicate `{t['name']}` value for unique key {u}", "one row already exists", "-", f"second row with the same {u}", "rejected (unique violation / validation error)",
                f"still one row per {u}", "-", _span(t, commit_sha))
        for fk in (p.get("foreign_keys") or [])[:3]:
            add("db-state", f"`{t['name']}` row referencing a missing parent ({fk.get('references')})", "parent row absent", "-", f"{fk.get('column')} = unknown id", "rejected (foreign key)",
                "no orphan row", "-", _span(t, commit_sha))
    for m in machines[:8]:
        p = _props(m)
        for a, b in (p.get("illegal_transitions") or [])[:6]:
            add("state-machine", f"`{m['name']}`: illegal transition `{a}` -> `{b}`", f"entity in state `{a}`", "-", f"request that moves it to `{b}`", "rejected; state stays `" + a + "`",
                f"{p.get('db_column') or m['name']} unchanged", "-", _span(m, commit_sha), "INFERRED")
        for a, b in (p.get("transitions") or [])[:4]:
            add("state-machine", f"`{m['name']}`: declared transition `{a}` -> `{b}`", f"entity in state `{a}`", "-", "-", f"state becomes `{b}`", f"{p.get('db_column') or m['name']} = {b}", "-", _span(m, commit_sha))
    for g in guarded[:12]:
        roles = _props(g).get("required_roles")
        add("authorization", f"`{g['name']}` without the required role", "anonymous or under-privileged user", "-", "request with no / wrong credentials", "401 or 403, no side effect",
            "no row written", "-", _span(g, commit_sha))
        add("authorization", f"`{g['name']}` with the required role", "role(s): " + ", ".join(roles[:4]), "valid request", "-", "allowed", db_hint, "-", _span(g, commit_sha))
    for n in member_nodes:
        p = _props(n)
        if n.get("node_kind") == "file" and p.get("status_codes"):
            codes = ", ".join(f"{c} (line {l})" for c, l in list(p["status_codes"].items())[:6])
            add("http-status", f"Responses declared in `{n.get('source_path')}`", "-", "-", "-", f"status codes returned by the code: {codes}", "-", "-", _span(n, commit_sha))
        for c in (p.get("api_contracts") or [])[:3]:
            add("api-contract", f"{c['method']} {c['path']} follows its contract", "-", "required body fields: " + (", ".join(c.get("required_fields", [])[:8]) or "none"),
                "omit a required field / exceed a constraint", "contract status codes: " + (", ".join(c.get("status_codes", [])) or "?"), db_hint, "-", c.get("evidence", _span(n, commit_sha)))
    header = "## QA Test Scenarios & Edge Cases [EXTRACTED]"
    if not rows:
        return rows, header + "\n- No form, validation rule, schema, state machine, guard or contract was extracted for this module, so no scenario can be derived.\n"
    lines = [header, "",
             "Each row comes from an extracted fact and cites its span; `INFERRED` rows follow a convention (confirm in a test). A scenario is a starting point, not a verified result.", "",
             "| Id | Kind | Scenario | Preconditions | Valid inputs | Invalid / boundary inputs | Expected result | Expected DB state | UI selectors | Evidence |",
             "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |"]
    for r in rows:
        tagged = r["scenario"] + (" [INFERRED]" if r["tag"] == "INFERRED" else "")
        lines.append(f"| {r['id']} | {r['kind']} | {_cell(tagged)} | {_cell(r['preconditions'])} | {_cell(r['valid_inputs'])} | {_cell(r['invalid_inputs'])} | {_cell(r['expected'])} | "
                     f"{_cell(r['expected_db'])} | {_cell(r['selectors'])} | `{r['evidence']}` |")
    if len(rows) >= MAX_ROWS:
        lines.append(f"\n_Showing the first {MAX_ROWS} scenarios; use `graph` / `query_facts` for the rest._")
    return rows, "\n".join(lines) + "\n"


def render_hotspots(project_id: str, snapshot_id: int, commit_sha: str, facts: List[Dict[str, Any]]) -> Optional[str]:
    hs = [f for f in facts if f.get("fact_type") == "bugfix_hotspot"]
    meta = next((f for f in facts if f.get("fact_type") == "bugfix_hotspot_meta"), None)
    if not hs:
        return None
    hs.sort(key=lambda f: -f["object_value"]["risk_score"])
    lines = [f"---\nid: arch-risk-hotspots\nproject_id: {project_id}\nsnapshot_id: {snapshot_id}\ntype: architecture\nstatus: verified\ncommit: {commit_sha}\n---\n",
             "# Bug-Fix Hotspots & Regression Priority [INFERRED]", "",
             "Files that `fix:` / `bug:` commits keep touching. `risk_score` (0-100) = 70% fix weight + 30% churn + up to 20 for payment/auth paths; it ranks files for "
             "regression priority and is **not** a defect probability.", ""]
    if meta:
        m = meta["object_value"]
        lines += [f"History read: {m.get('commits_read')} commits ({m.get('fix_commits')} bug-fix); shallow clone: {m.get('shallow')}.", ""]
    lines += ["| File | Risk | Fix commits | Commits | Basis | Last fix |", "| :--- | ---: | ---: | ---: | :--- | :--- |"]
    for f in hs[:60]:
        v = f["object_value"]
        last = v.get("last_fix") or {}
        lines.append(f"| `{v['path']}` | {v['risk_score']} | {v['fix_commits']} | {v['commits']} | {_cell(v['basis'])} | {_cell((last.get('subject') or '-')[:80])} {last.get('sha', '')[:10]} |")
    return "\n".join(lines) + "\n"


def render_extra_pages(project_id: str, snapshot_id: int, commit_sha: str, facts: List[Dict[str, Any]]) -> Dict[str, str]:
    """Relative path -> Markdown for every Phase 5C / 5E page that has content."""
    pages: Dict[str, str] = {}
    for rel, builder in (
        ("architecture/db_state_machines.md", schema_extractor.render_db_state_machines),
        ("architecture/validation_rules.md", schema_extractor.render_validation_rules),
        ("architecture/test_environment.md", test_environment.render_test_environment),
        ("architecture/risk_hotspots.md", render_hotspots),
    ):
        text = builder(project_id, snapshot_id, commit_sha, facts)
        if text:
            pages[rel] = text
    pages.update(composer_analyzer.render_composer_pages(project_id, snapshot_id, commit_sha, facts))
    return pages
