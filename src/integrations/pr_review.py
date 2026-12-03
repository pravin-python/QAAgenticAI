from __future__ import annotations

"""
Pull request review bot, powered by the verified Tri-Store (no LLM).

For the files a pull request changes, it reports what the knowledge base already knows, each line cited to a span of the
active snapshot (`path:line@commit`, the commit the base was ingested at):

  * blast radius: modules and files whose code calls into the changed symbols
  * requirements linked to the changed files (task links and test markers), and links that are already suspect
  * framework wiring declared in the changed files (plugins, observers, routes ...)
  * conformance findings the Conformance Runner already recorded in those files
  * a reminder when code changed but no test file did

It never approves or blocks anything: it informs a human reviewer.
"""

import re
from typing import Any, Dict, List, Optional

from src.config import AppSettings, get_settings
from src.db.repository import KnowledgeRepository
from src.ingestion import lifecycle as lc

TEST_PATH = lc.TEST_PATH
MAX_ROWS = 12


def _norm(path: str) -> str:
    return (path or "").replace("\\", "/").lstrip("./")


def review_changes(project_id: str, changed_files: List[str], title: str = "", settings: Optional[AppSettings] = None) -> Dict[str, Any]:
    settings = settings or get_settings()
    files = sorted({_norm(f) for f in changed_files if f})
    repo = KnowledgeRepository(settings.database_url)
    with repo.connect() as conn:
        snap = lc.active_snapshot(conn, project_id)
        if snap is None:
            return {"project_id": project_id, "status": "not_ingested", "markdown": f"No active knowledge snapshot for `{project_id}`; ingest it first.\n"}
        with conn.cursor() as cur:
            cur.execute("SELECT commit_sha FROM kg_nodes WHERE project_id = %s AND snapshot_id = %s AND commit_sha IS NOT NULL LIMIT 1", (project_id, snap))
            row = cur.fetchone()
            commit = (row["commit_sha"] if row else "") or ""

            cur.execute("SELECT node_id, name, source_path, community_id, line_start FROM kg_nodes WHERE project_id = %s AND snapshot_id = %s "
                        "AND source_path = ANY(%s) AND node_kind <> 'file'", (project_id, snap, files))
            symbols = list(cur.fetchall())
            known = {s["source_path"] for s in symbols}
            cur.execute("SELECT source_path FROM kg_nodes WHERE project_id = %s AND snapshot_id = %s AND node_kind = 'file' AND source_path = ANY(%s)", (project_id, snap, files))
            known |= {r["source_path"] for r in cur.fetchall()}
            modules = sorted({s["community_id"] for s in symbols if s["community_id"]})

            blast: List[Dict[str, Any]] = []
            ids = [s["node_id"] for s in symbols]
            if ids:
                cur.execute(
                    "SELECT DISTINCT s.name AS caller, s.source_path AS caller_path, s.line_start AS line, s.community_id AS module, d.name AS callee "
                    "FROM kg_edges e JOIN kg_nodes s ON s.project_id = e.project_id AND s.snapshot_id = e.snapshot_id AND s.node_id = e.src_node_id "
                    "JOIN kg_nodes d ON d.project_id = e.project_id AND d.snapshot_id = e.snapshot_id AND d.node_id = e.dst_node_id "
                    "WHERE e.project_id = %s AND e.snapshot_id = %s AND e.dst_node_id = ANY(%s) AND e.edge_kind IN ('calls', 'instantiates', 'injects') "
                    "AND NOT (s.source_path = ANY(%s)) ORDER BY s.source_path, s.line_start LIMIT 60",
                    (project_id, snap, ids, files),
                )
                blast = list(cur.fetchall())

            wiring: List[Dict[str, Any]] = []
            for f in files:
                cur.execute(
                    "SELECT e.edge_kind, e.scope, e.evidence_span, s.name AS src_name, d.name AS dst_name FROM kg_edges e "
                    "JOIN kg_nodes s ON s.project_id = e.project_id AND s.snapshot_id = e.snapshot_id AND s.node_id = e.src_node_id "
                    "JOIN kg_nodes d ON d.project_id = e.project_id AND d.snapshot_id = e.snapshot_id AND d.node_id = e.dst_node_id "
                    "WHERE e.project_id = %s AND e.snapshot_id = %s AND e.evidence_span LIKE %s AND e.edge_kind NOT IN ('contains', 'defined_in') "
                    "ORDER BY e.edge_kind LIMIT 8", (project_id, snap, f.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + ":%"),
                )
                wiring += list(cur.fetchall())

            # requirements reach changed code directly (task links) or through the test files that call it
            link_keys = sorted(set(files) | {b["caller_path"] for b in blast if b.get("caller_path")})
            cur.execute(
                "SELECT src_kind, src_key, dst_kind, dst_key, link_type, origin, status FROM trace_links WHERE project_id = %s AND valid_until IS NULL "
                "AND (src_key = ANY(%s) OR dst_key = ANY(%s))", (project_id, link_keys, link_keys),
            )
            links = list(cur.fetchall())
            symbol_names = [s["name"] for s in symbols]
            if symbol_names:
                cur.execute(
                    "SELECT src_kind, src_key, dst_kind, dst_key, link_type, origin, status FROM trace_links WHERE project_id = %s AND valid_until IS NULL "
                    "AND (src_key = ANY(%s) OR dst_key = ANY(%s))", (project_id, symbol_names, symbol_names),
                )
                links += list(cur.fetchall())

            cur.execute(
                "SELECT subject_key, predicate, evidence_span, object_value FROM facts WHERE project_id = %s AND snapshot_id = %s AND fact_type = 'conformance_finding' "
                "AND valid_until IS NULL", (project_id, snap),
            )
            findings = [f for f in cur.fetchall() if _norm((f["evidence_span"] or "").split(":", 1)[0]) in files]

    reqs = sorted({l["src_key"] if l["src_kind"] == "requirement" else l["dst_key"] for l in links if "requirement" in (l["src_kind"], l["dst_kind"])})
    suspect = [l for l in links if l["status"] == "suspect"]
    code_changed = [f for f in files if not TEST_PATH.search(f) and not f.endswith((".md", ".txt", ".yml", ".yaml", ".json", ".lock"))]
    tests_changed = [f for f in files if TEST_PATH.search(f)]
    unknown = [f for f in files if f not in known]

    md: List[str] = [f"## QA knowledge-base review{(' - ' + title) if title else ''}", "",
                     f"_Knowledge as of snapshot commit `{commit[:10] or 'unknown'}`; every line below is cited to that commit. This is information for the reviewer, not an approval._", ""]
    md.append(f"**{len(files)} changed file(s)**, {len(modules)} module(s): {', '.join(f'`{m}`' for m in modules[:8]) or 'none known'}")
    if blast:
        md += ["", "### Blast radius (callers outside the changed files)"]
        for b in blast[:MAX_ROWS]:
            md.append(f"- `{b['caller']}` ({b['module']}) calls `{b['callee']}` - `[{b['caller_path']}:{b['line']}@{commit[:10]}]`")
        if len(blast) > MAX_ROWS:
            md.append(f"- ... and {len(blast) - MAX_ROWS} more")
    if reqs:
        md += ["", "### Linked requirements", ", ".join(f"`{r}`" for r in reqs[:20])]
    if suspect:
        md += ["", "### Links that were already suspect"]
        md += [f"- `{l['src_key']}` -> `{l['dst_key']}` ({l['link_type']})" for l in suspect[:MAX_ROWS]]
    if wiring:
        md += ["", "### Framework wiring declared in these files"]
        md += [f"- {w['edge_kind']} ({w['scope']}): `{w['src_name']}` -> `{w['dst_name']}` - `[{w['evidence_span']}]`" for w in wiring[:MAX_ROWS]]
    if findings:
        md += ["", "### Conformance findings already recorded"]
        md += [f"- **{f['predicate']}** `{f['subject_key']}`: {f['object_value'].get('message', '')} - `[{f['evidence_span']}]`" for f in findings[:MAX_ROWS]]
    notes: List[str] = []
    if code_changed and not tests_changed:
        notes.append("Code changed but no test file did.")
    if unknown:
        notes.append(f"{len(unknown)} changed file(s) are not in the knowledge base (new files, or ingested before they existed): " + ", ".join(f"`{u}`" for u in unknown[:6]))
    if notes:
        md += ["", "### Notes", *[f"- {n}" for n in notes]]
    if len(md) <= 6 and not (blast or reqs or wiring or findings):
        md += ["", "Nothing in the knowledge base links to these files yet."]

    return {
        "project_id": project_id, "status": "ok", "commit": commit, "files": len(files), "modules": modules, "blast_radius": len(blast),
        "requirements": reqs, "suspect_links": len(suspect), "wiring": len(wiring), "conformance_findings": len(findings),
        "tests_missing": bool(code_changed and not tests_changed), "unknown_files": unknown, "markdown": "\n".join(md) + "\n",
    }
