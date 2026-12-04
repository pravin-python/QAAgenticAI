from __future__ import annotations

"""
Snapshot archive: "as of" queries and rollback.

Only the active snapshot holds rows in PostgreSQL (carried-forward rows move to the new snapshot at publish). So that an older
state is not lost, the snapshot that is about to be replaced is first written to
`<DATA_DIR>/snapshots/<project>/<snapshot_id>.jsonl.gz`: one JSON line per row (units without their vectors, outline, graph,
facts, requirements) plus a header with the snapshot's own record.

  * `query_as_of`   answers structured questions (summary, endpoints, tech_stack, frameworks, conformance, requirements,
                    files, modules) about an archived snapshot, without touching the database state.
  * `rollback`      loads an archive into a NEW snapshot and publishes it, so the project's active state is that older one
                    (and the wiki can be reset to the commit that snapshot recorded). The rolled-back-from snapshot stays
                    in the archive, so a rollback can itself be undone.

Embeddings are not archived: they are keyed by unit id and content hash and remain in `unit_embeddings`, so restored units
keep their vectors; a unit whose vector is gone is simply found by text until it is re-embedded.
"""

import gzip
import json
import logging
import subprocess
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

log = logging.getLogger("qa_agentic_ai.snapshots")

# table -> (extra filter, columns that identify a row across snapshots when the primary key has no snapshot_id)
TABLES: List[Tuple[str, str]] = [
    ("knowledge_units", "valid_until IS NULL"),
    ("outline_nodes", "TRUE"),
    ("kg_nodes", "TRUE"),
    ("kg_edges", "TRUE"),
    ("requirements", "valid_until IS NULL"),
    ("facts", "valid_until IS NULL"),
]
# conflict target and what to refresh when the row already exists (keys without snapshot_id in the primary key move to the new snapshot)
CONFLICT = {
    "knowledge_units": ("(project_id, snapshot_id, unit_id)", True),
    "outline_nodes": ("(snapshot_id, node_id)", True),
    "kg_nodes": ("(project_id, snapshot_id, node_id)", False),
    "kg_edges": ("(project_id, snapshot_id, src_node_id, dst_node_id, edge_kind, scope)", False),
    "requirements": ("(project_id, req_uid, valid_from)", True),
    "facts": ("(project_id, snapshot_id, fact_id)", True),
}
KEEP_DEFAULT = 25


def _json(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return str(value)


def archive_dir(project_id: str, data_dir: Optional[Path] = None) -> Path:
    if data_dir is None:
        from src.config import get_settings

        data_dir = get_settings().resolved_data_dir
    return Path(data_dir) / "snapshots" / project_id


def archive_snapshot(conn: Any, project_id: str, snapshot_id: int, data_dir: Optional[Path] = None, keep: int = KEEP_DEFAULT) -> Optional[Path]:
    """Write one snapshot's rows to disk. Never raises: a failed archive is logged and the publish goes on."""
    try:
        folder = archive_dir(project_id, data_dir)
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{int(snapshot_id)}.jsonl.gz"
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM snapshots WHERE snapshot_id = %s AND project_id = %s", (snapshot_id, project_id))
            header = cur.fetchone()
            if not header:
                return None
            counts: Dict[str, int] = {}
            tmp = target.with_suffix(".tmp")
            with gzip.open(tmp, "wt", encoding="utf-8") as fh:
                fh.write(json.dumps({"_header": True, "snapshot": header, "project_id": project_id, "format": 1}, default=_json) + "\n")
                for table, where in TABLES:
                    cur.execute(f"SELECT * FROM {table} WHERE project_id = %s AND snapshot_id = %s AND {where}", (project_id, snapshot_id))
                    n = 0
                    for row in cur:
                        fh.write(json.dumps({"_table": table, "row": row}, default=_json) + "\n")
                        n += 1
                    counts[table] = n
            tmp.replace(target)
        meta = folder / f"{int(snapshot_id)}.meta.json"
        meta.write_text(json.dumps({"snapshot_id": snapshot_id, "counts": counts, "archived_at": datetime.now().isoformat(timespec="seconds")}), encoding="utf-8")
        for old in sorted(folder.glob("*.jsonl.gz"), key=lambda p: int(p.name.split(".")[0]))[:-keep]:
            old.unlink(missing_ok=True)
            (folder / f"{old.name.split('.')[0]}.meta.json").unlink(missing_ok=True)
        return target
    except Exception as exc:  # the archive is a safety net, not a gate
        log.warning("snapshot archive failed for %s/%s: %s", project_id, snapshot_id, exc)
        try:
            conn.rollback()
        except Exception:
            pass
        return None


def list_archives(project_id: str, data_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    folder = archive_dir(project_id, data_dir)
    out = []
    for f in sorted(folder.glob("*.jsonl.gz"), key=lambda p: int(p.name.split(".")[0])) if folder.exists() else []:
        sid = int(f.name.split(".")[0])
        meta_file = folder / f"{sid}.meta.json"
        meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.exists() else {}
        out.append({"snapshot_id": sid, "bytes": f.stat().st_size, "counts": meta.get("counts", {}), "archived_at": meta.get("archived_at")})
    return out


def read_archive(project_id: str, snapshot_id: int, data_dir: Optional[Path] = None) -> Tuple[Dict[str, Any], Dict[str, List[Dict[str, Any]]]]:
    f = archive_dir(project_id, data_dir) / f"{int(snapshot_id)}.jsonl.gz"
    if not f.exists():
        raise FileNotFoundError(f"No archive for snapshot {snapshot_id} of '{project_id}'. Archives are written when a snapshot is replaced; the active snapshot has none yet.")
    header: Dict[str, Any] = {}
    tables: Dict[str, List[Dict[str, Any]]] = {t: [] for t, _ in TABLES}
    with gzip.open(f, "rt", encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            if rec.get("_header"):
                header = rec["snapshot"]
            else:
                tables[rec["_table"]].append(rec["row"])
    return header, tables


def query_as_of(project_id: str, snapshot_id: int, query_type: str, filter_value: str = "", data_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Structured questions about an archived snapshot. Same answer shape as `query_facts`, plus `as_of_snapshot`."""
    header, t = read_archive(project_id, snapshot_id, data_dir)
    qt = (query_type or "").lower().strip()
    flt = (filter_value or "").lower()
    base = {"as_of_snapshot": int(snapshot_id), "published_at": header.get("published_at"), "wiki_git_commit": header.get("wiki_git_commit")}
    if qt in {"custom_modules", "plugins", "packages"}:
        tiers = {"custom_modules": {"custom_module"}, "plugins": {"paid_plugin", "free_plugin"}, "packages": set()}[qt]
        rows = [r for r in t["facts"] if r["fact_type"] == "composer_package" and (not tiers or r["predicate"] in tiers)
                and (not flt or flt in (r["subject_key"] or "").lower() or flt in (r["predicate"] or "").lower())]
        rows.sort(key=lambda r: r["subject_key"] or "")
        by_tier: Dict[str, int] = {}
        for r in rows:
            by_tier[r["predicate"]] = by_tier.get(r["predicate"], 0) + 1
        shown = [{"name": r["subject_key"], "tier": r["predicate"], "kind": (r.get("object_value") or {}).get("kind"), "path": (r.get("object_value") or {}).get("path"),
                  "evidence_span": r.get("evidence_span")} for r in rows[:300]]
        return {**base, "count": len(rows), "returned": len(shown), "truncated": len(rows) > len(shown), "by_tier": by_tier, qt: shown}
    fact_types = {"endpoints": "endpoint", "tech_stack": "tech_stack", "frameworks": "framework", "conformance": "conformance_finding"}
    if qt in fact_types:
        rows = [r for r in t["facts"] if r["fact_type"] == fact_types[qt] and (not flt or flt in (r["subject_key"] or "").lower())]
        rows.sort(key=lambda r: r["subject_key"] or "")
        shown = [{k: r.get(k) for k in ("subject_key", "predicate", "object_value", "evidence_span", "confidence_tag")} for r in rows[:100]]
        return {**base, "count": len(rows), "returned": len(shown), "truncated": len(rows) > len(shown), qt: shown}
    if qt == "requirements":
        rows = [r for r in t["requirements"] if not flt or flt in f"{r['req_uid']} {r['title']} {r['statement']}".lower()]
        return {**base, "count": len(rows), "requirements": [{k: r.get(k) for k in ("req_uid", "title", "statement", "status", "pdf_page_start", "pdf_page_end")} for r in rows[:100]]}
    if qt == "files":
        rows = sorted((r for r in t["kg_nodes"] if r["node_kind"] == "file" and (not flt or flt in (r["source_path"] or "").lower())), key=lambda r: r["source_path"] or "")
        return {**base, "count": len(rows), "files": [{"source_path": r["source_path"], "community_id": r["community_id"], "commit_sha": r["commit_sha"]} for r in rows[:200]]}
    if qt == "modules":
        mods: Dict[str, Dict[str, int]] = {}
        for r in t["kg_nodes"]:
            m = mods.setdefault(r["community_id"] or "?", {"file_count": 0, "symbol_count": 0})
            m["file_count" if r["node_kind"] == "file" else "symbol_count"] += 1
        return {**base, "count": len(mods), "modules": [{"module": k, **v} for k, v in sorted(mods.items(), key=lambda kv: -kv[1]["symbol_count"])]}
    if qt == "summary":
        return {**base, "counts": {k: len(v) for k, v in t.items()}, "stats": header.get("stats_json")}
    return {**base, "error": f"as_of supports: summary | endpoints | tech_stack | frameworks | conformance | requirements | files | modules | custom_modules | plugins | packages (got '{query_type}')."}


def _column_types(cur: Any, table: str) -> Dict[str, str]:
    cur.execute("SELECT column_name, data_type FROM information_schema.columns WHERE table_name = %s AND table_schema = current_schema()", (table,))
    return {r["column_name"]: r["data_type"] for r in cur.fetchall()}


def rollback(conn: Any, project_id: str, snapshot_id: int, data_dir: Optional[Path] = None, reset_wiki: bool = False, wiki_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Make an archived snapshot the active one again, as a new snapshot (history is kept, and the replaced state is archived first)."""
    from psycopg.types.json import Jsonb

    header, tables = read_archive(project_id, snapshot_id, data_dir)
    with conn.cursor() as cur:
        cur.execute("SELECT active_snapshot_id FROM projects WHERE project_id = %s", (project_id,))
        row = cur.fetchone()
        if not row:
            raise KeyError(f"unknown project '{project_id}'")
        previous = row["active_snapshot_id"]
    if previous:
        archive_snapshot(conn, project_id, int(previous), data_dir)  # so the rollback can be undone

    with conn.cursor() as cur:
        cur.execute("INSERT INTO snapshots (project_id, status, trigger_type) VALUES (%s, 'building', %s) RETURNING snapshot_id", (project_id, f"rollback_to_{snapshot_id}"))
        new_id = int(cur.fetchone()["snapshot_id"])
        restored: Dict[str, int] = {}
        for table, _where in TABLES:
            rows = tables.get(table) or []
            if not rows:
                restored[table] = 0
                continue
            types = _column_types(cur, table)
            cols = [c for c in rows[0].keys() if c in types]
            target, refresh = CONFLICT[table]
            for r in rows:
                values = []
                for c in cols:
                    v = r[c]
                    if c == "snapshot_id":
                        v = new_id
                    elif types[c] in {"jsonb", "json"} and v is not None:
                        v = Jsonb(v)
                    values.append(v)
                update = "snapshot_id = EXCLUDED.snapshot_id, valid_until = NULL" if refresh and "valid_until" in cols else ("snapshot_id = EXCLUDED.snapshot_id" if refresh else None)
                if table == "knowledge_units":
                    update = ("snapshot_id = EXCLUDED.snapshot_id, content = EXCLUDED.content, indexed_text = EXCLUDED.indexed_text, "
                              "content_sha256 = EXCLUDED.content_sha256, context_prefix = EXCLUDED.context_prefix, valid_until = NULL")
                sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) ON CONFLICT {target} " + (f"DO UPDATE SET {update}" if update else "DO NOTHING")
                cur.execute(sql, values)
            restored[table] = len(rows)
        cur.execute("UPDATE snapshots SET status = 'published', published_at = now(), wiki_git_commit = %s, stats_json = %s WHERE snapshot_id = %s",
                    (header.get("wiki_git_commit"), Jsonb({**(header.get("stats_json") or {}), "rolled_back_to": snapshot_id, "replaced_snapshot": previous}), new_id))
        cur.execute("UPDATE projects SET active_snapshot_id = %s WHERE project_id = %s", (new_id, project_id))
        if previous and int(previous) != int(new_id):
            cur.execute("DELETE FROM knowledge_units WHERE project_id = %s AND snapshot_id = %s", (project_id, previous))
            cur.execute("DELETE FROM outline_nodes WHERE project_id = %s AND snapshot_id = %s", (project_id, previous))
            cur.execute("DELETE FROM facts WHERE project_id = %s AND snapshot_id = %s", (project_id, previous))
    conn.commit()

    wiki_note = None
    commit = header.get("wiki_git_commit")
    if reset_wiki and commit and wiki_dir and (Path(wiki_dir) / ".git").exists():
        proc = subprocess.run(["git", "checkout", commit, "--", "."], cwd=str(wiki_dir), capture_output=True, text=True)
        if proc.returncode == 0:
            subprocess.run(["git", "add", "."], cwd=str(wiki_dir), capture_output=True)
            subprocess.run(["git", "commit", "-m", f"Rollback wiki to snapshot {snapshot_id}", "--allow-empty"], cwd=str(wiki_dir), capture_output=True)
            wiki_note = f"wiki files reset to commit {commit[:10]}"
        else:
            wiki_note = f"wiki reset failed: {proc.stderr.strip()[:200]}"
    return {"project_id": project_id, "rolled_back_to": snapshot_id, "new_snapshot_id": new_id, "replaced_snapshot": previous, "restored_rows": restored, "wiki": wiki_note}
