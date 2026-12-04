from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from src.config import AppSettings, get_settings
from src.db.connection import get_connection


def _run_git(repo_dir: Path, args: List[str]) -> Tuple[int, str, str]:
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()


def _archived_snapshot_ids(project_id: str, settings: AppSettings) -> Set[int]:
    """Snapshot IDs currently preserved on disk by snapshot_archive.py."""
    arch_dir = settings.resolved_data_dir / "snapshots" / project_id
    ids: Set[int] = set()
    if not arch_dir.exists():
        return ids
    for p in arch_dir.glob("*.jsonl.gz"):
        try:
            ids.add(int(p.name.split(".", 1)[0]))
        except ValueError:
            continue
    return ids


def _acquire_project_lock(conn: Any, project_id: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(hashtext(%s)) AS locked", (f"reconcile:{project_id}",))
        row = cur.fetchone()
    return bool(row and row.get("locked"))


def _release_project_lock(conn: Any, project_id: str) -> None:
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(hashtext(%s))", (f"reconcile:{project_id}",))
    except Exception:
        pass


def _write_report_and_event(
    conn: Any,
    project_id: str,
    event_type: str,
    report: Dict[str, Any],
    settings: AppSettings,
) -> str:
    reports_dir = settings.resolved_data_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    report_path = reports_dir / f"{event_type}_{project_id}_{ts}.json"
    report_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO events (project_id, event_type, subject_key, payload)
            VALUES (%s, %s, %s, %s::jsonb)
            """,
            (project_id, event_type, project_id, json.dumps(report, default=str)),
        )
    conn.commit()
    return str(report_path)


def _check_git_drift(
    mirror_dir: Path,
    indexed_commit: Optional[str],
    active_paths: List[str],
) -> Dict[str, Any]:
    if not mirror_dir.exists() or not (mirror_dir / ".git").exists():
        return {
            "status": "missing-ref",
            "indexed_commit": indexed_commit,
            "mirror_tip": None,
            "detail": f"Git mirror not found at {mirror_dir}",
            "missing_files": [],
        }

    rc_tip, tip, err_tip = _run_git(mirror_dir, ["rev-parse", "HEAD"])
    if rc_tip != 0 or not tip:
        return {
            "status": "missing-ref",
            "indexed_commit": indexed_commit,
            "mirror_tip": None,
            "detail": f"Could not resolve HEAD in {mirror_dir}: {err_tip}",
            "missing_files": [],
        }

    if not indexed_commit:
        return {
            "status": "rewrite",
            "indexed_commit": None,
            "mirror_tip": tip,
            "detail": "Active snapshot has no indexed commit SHA recorded.",
            "missing_files": [],
        }

    # Verify whether indexed_commit exists in mirror and is an ancestor of mirror HEAD
    rc_cat, _, _ = _run_git(mirror_dir, ["cat-file", "-e", f"{indexed_commit}^{{commit}}"])
    if rc_cat != 0:
        return {
            "status": "rewrite",
            "indexed_commit": indexed_commit,
            "mirror_tip": tip,
            "detail": "Indexed commit is missing from mirror (force-push or Git GC prune). Full rebuild required.",
            "missing_files": [],
        }

    if indexed_commit == tip:
        git_state = "in-sync"
        detail = "Mirror HEAD matches active snapshot commit."
    else:
        rc_anc, _, _ = _run_git(mirror_dir, ["merge-base", "--is-ancestor", indexed_commit, tip])
        if rc_anc == 0:
            git_state = "fast-forward"
            detail = f"Mirror HEAD ({tip[:10]}) is ahead of indexed commit ({indexed_commit[:10]}). Incremental sync-repo applicable."
        else:
            git_state = "rewrite"
            detail = f"History rewritten/diverged: {indexed_commit[:10]} is NOT an ancestor of {tip[:10]}. Full rebuild required."

    # Check whether indexed code files exist at the indexed commit tree
    missing_files: List[str] = []
    if active_paths:
        rc_ls, ls_out, _ = _run_git(mirror_dir, ["ls-tree", "-r", "--name-only", indexed_commit])
        if rc_ls == 0:
            tree_files = set(ls_out.splitlines())
            for p in active_paths:
                norm_p = p.replace("\\", "/")
                if norm_p not in tree_files:
                    missing_files.append(norm_p)

    return {
        "status": git_state,
        "indexed_commit": indexed_commit,
        "mirror_tip": tip,
        "detail": detail,
        "missing_files": missing_files[:50],
        "missing_files_count": len(missing_files),
    }


def _check_wiki_health(wiki_dir: Path, expected_module_count: int) -> Dict[str, Any]:
    missing_core: List[str] = []
    for fname in ("PROJECT_OVERVIEW.md", "INDEX.md"):
        if not (wiki_dir / fname).exists():
            missing_core.append(fname)

    wiki_git_ok = (wiki_dir / ".git").exists()
    wiki_head = None
    if wiki_git_ok:
        rc, out, _ = _run_git(wiki_dir, ["rev-parse", "HEAD"])
        if rc == 0:
            wiki_head = out
        else:
            wiki_git_ok = False

    index_broken_links: List[str] = []
    index_path = wiki_dir / "INDEX.md"
    if index_path.exists():
        import re

        text = index_path.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r"\]\(([^)]+\.md)\)", text):
            rel = m.group(1).strip()
            if rel.startswith(("http://", "https://", "file://", "#")):
                continue
            if not (wiki_dir / rel).exists():
                index_broken_links.append(rel)

    return {
        "wiki_dir": str(wiki_dir),
        "exists": wiki_dir.exists(),
        "wiki_git_ok": wiki_git_ok,
        "wiki_head": wiki_head,
        "missing_core_files": missing_core,
        "has_graph_html": (wiki_dir / "graph.html").exists(),
        "index_broken_links": index_broken_links[:50],
        "index_broken_links_count": len(index_broken_links),
        "expected_module_count": expected_module_count,
    }


def reconcile_project(
    project_id: str,
    repair: bool = False,
    skip_embeddings: bool = False,
    settings: Optional[AppSettings] = None,
) -> Dict[str, Any]:
    """
    Doc 10 §3 Deterministic KB Reconciler.

    - Pass A (default, read-only): acquires per-project advisory lock, skips any `building`/`validating`
      snapshots, checks git mirror ancestry (`git merge-base --is-ancestor`), partition counts,
      orphan embeddings, missing files, and wiki INDEX integrity; writes report file + `events` row.
    - Pass B (only with `repair=True`): rebuilds derived state into a NEW atomic snapshot
      (`sync_repository` for fast-forward, full `ingest_repository` for rewrite/corrupt), verifies
      counts and sample citations, and leaves the previous snapshot archived and restorable.
    - Never deletes/purges in the same run (GC is a separate command: `run_gc`).
    """
    settings = settings or get_settings()
    mirror_dir = settings.raw_dir / project_id / "git_mirror"
    wiki_dir = settings.wiki_dir / project_id

    with get_connection(settings.database_url) as conn:
        if not _acquire_project_lock(conn, project_id):
            return {
                "project_id": project_id,
                "status": "locked",
                "message": "Another reconcile or ingest holds the per-project advisory lock.",
            }
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT active_snapshot_id, active_embed_model FROM projects WHERE project_id = %s",
                    (project_id,),
                )
                proj = cur.fetchone()
            if not proj:
                raise KeyError(f"Project '{project_id}' not found.")

            active_snap = int(proj["active_snapshot_id"]) if proj.get("active_snapshot_id") else None

            # Inspect in-flight snapshots (never touch building / validating)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT snapshot_id, status, created_at
                    FROM snapshots
                    WHERE project_id = %s AND status IN ('building', 'validating')
                    ORDER BY snapshot_id
                    """,
                    (project_id,),
                )
                in_flight = [dict(r) for r in cur.fetchall()]

            if active_snap is None:
                report = {
                    "project_id": project_id,
                    "active_snapshot_id": None,
                    "status": "corrupt",
                    "in_flight_snapshots": in_flight,
                    "detail": "Project exists but has no active published snapshot.",
                }
                report["report_path"] = _write_report_and_event(conn, project_id, "reconcile_report", report, settings)
                return report

            # Active repo source & indexed commit
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT source_id, uri, version_label, content_sha256
                    FROM sources
                    WHERE project_id = %s AND source_type = 'github_repo'
                    ORDER BY ingested_at DESC
                    LIMIT 1
                    """,
                    (project_id,),
                )
                repo_src = cur.fetchone()

                cur.execute(
                    """
                    SELECT COUNT(*) AS units,
                           COUNT(*) FILTER (WHERE unit_type = 'code_file') AS code_files,
                           COUNT(*) FILTER (WHERE unit_type = 'code_symbol') AS code_symbols,
                           COUNT(*) FILTER (WHERE unit_type = 'wiki_chunk') AS wiki_chunks
                    FROM knowledge_units
                    WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL
                    """,
                    (project_id, active_snap),
                )
                unit_counts = dict(cur.fetchone())

                cur.execute(
                    """
                    SELECT DISTINCT split_part(symbol_or_path, '::', 1) AS path
                    FROM knowledge_units
                    WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL
                      AND unit_type IN ('code_file', 'code_symbol')
                      AND symbol_or_path IS NOT NULL
                    """,
                    (project_id, active_snap),
                )
                active_code_paths = [r["path"] for r in cur.fetchall() if r.get("path")]

                cur.execute(
                    "SELECT COUNT(*) AS c FROM kg_nodes WHERE project_id = %s AND snapshot_id = %s",
                    (project_id, active_snap),
                )
                kg_node_count = int(cur.fetchone()["c"])

                cur.execute(
                    "SELECT COUNT(*) AS c FROM kg_edges WHERE project_id = %s AND snapshot_id = %s",
                    (project_id, active_snap),
                )
                kg_edge_count = int(cur.fetchone()["c"])

                cur.execute(
                    """
                    SELECT COUNT(DISTINCT community_id) AS c
                    FROM kg_nodes
                    WHERE project_id = %s AND snapshot_id = %s AND community_id IS NOT NULL
                    """,
                    (project_id, active_snap),
                )
                comm_count = int(cur.fetchone()["c"])

                # Embeddings count & orphan embeddings check (embeddings whose unit_id has no live knowledge_units row)
                cur.execute(
                    "SELECT COUNT(*) AS c FROM unit_embeddings WHERE project_id = %s",
                    (project_id,),
                )
                total_embeddings = int(cur.fetchone()["c"])

                cur.execute(
                    """
                    SELECT COUNT(*) AS c
                    FROM unit_embeddings ue
                    LEFT JOIN knowledge_units ku
                      ON ku.project_id = ue.project_id AND ku.unit_id = ue.unit_id
                    WHERE ue.project_id = %s AND ku.unit_id IS NULL
                    """,
                    (project_id,),
                )
                orphan_embeddings = int(cur.fetchone()["c"])

                # Embedding coverage: active units that have no vector for the active model. Informational, never drift:
                # filtered assets and provider-refused chunks legitimately stay lexical-only, but they must be visible.
                units_without_embedding = 0
                without_by_type: Dict[str, int] = {}
                if proj.get("active_embed_model"):
                    cur.execute(
                        """
                        SELECT ku.unit_type, COUNT(*) AS c
                        FROM knowledge_units ku
                        WHERE ku.project_id = %s AND ku.snapshot_id = %s AND ku.valid_until IS NULL
                          AND NOT EXISTS (
                              SELECT 1 FROM unit_embeddings ue
                              WHERE ue.project_id = ku.project_id AND ue.unit_id = ku.unit_id AND ue.model_id = %s
                                AND ue.embed_status = 'ready' AND ue.embedding_arr IS NOT NULL
                          )
                        GROUP BY ku.unit_type
                        """,
                        (project_id, active_snap, proj["active_embed_model"]),
                    )
                    without_by_type = {r["unit_type"]: int(r["c"]) for r in cur.fetchall()}
                    units_without_embedding = sum(without_by_type.values())

                cur.execute(
                    """
                    SELECT COUNT(*) AS c FROM knowledge_units
                    WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL
                      AND metadata ->> 'indexed_text_truncated' = 'true'
                    """,
                    (project_id, active_snap),
                )
                units_indexed_text_truncated = int(cur.fetchone()["c"])

                # Non-active snapshots holding stale rows (skipping building/validating)
                cur.execute(
                    """
                    SELECT s.snapshot_id, s.status, s.expired_at, s.purge_after,
                           (SELECT COUNT(*) FROM knowledge_units ku
                            WHERE ku.project_id = s.project_id AND ku.snapshot_id = s.snapshot_id) AS unit_rows
                    FROM snapshots s
                    WHERE s.project_id = %s
                      AND s.snapshot_id <> %s
                      AND s.status NOT IN ('building', 'validating')
                    ORDER BY s.snapshot_id
                    """,
                    (project_id, active_snap),
                )
                other_snapshots = [dict(r) for r in cur.fetchall()]

            git_report: Optional[Dict[str, Any]] = None
            if repo_src:
                git_report = _check_git_drift(
                    mirror_dir,
                    indexed_commit=repo_src.get("version_label"),
                    active_paths=active_code_paths,
                )

            wiki_report = _check_wiki_health(wiki_dir, expected_module_count=comm_count)

            # Classify overall state according to Doc 10 §3.4
            issues: List[str] = []
            classification = "in-sync"
            if git_report:
                if git_report["status"] == "missing-ref":
                    classification = "missing-ref"
                    issues.append(git_report["detail"])
                elif git_report["status"] == "rewrite":
                    classification = "rewrite"
                    issues.append(git_report["detail"])
                elif git_report["status"] == "fast-forward":
                    classification = "fast-forward"
                    issues.append(git_report["detail"])
                if git_report.get("missing_files_count", 0) > 0:
                    if classification == "in-sync":
                        classification = "corrupt"
                    issues.append(
                        f"{git_report['missing_files_count']} indexed code file(s) missing from commit tree"
                    )

            if wiki_report["missing_core_files"] or wiki_report["index_broken_links_count"] > 0:
                if classification == "in-sync":
                    classification = "corrupt"
                if wiki_report["missing_core_files"]:
                    issues.append(f"Missing core wiki files: {wiki_report['missing_core_files']}")
                if wiki_report["index_broken_links_count"] > 0:
                    issues.append(f"{wiki_report['index_broken_links_count']} broken link(s) in INDEX.md")

            stale_other_units = sum(int(s.get("unit_rows") or 0) for s in other_snapshots)
            if orphan_embeddings > 0 or stale_other_units > 0:
                if classification == "in-sync":
                    classification = "orphan"
                if orphan_embeddings > 0:
                    issues.append(f"{orphan_embeddings} orphan embedding row(s) with no matching knowledge_unit")
                if stale_other_units > 0:
                    issues.append(f"{stale_other_units} unit row(s) still present in retired non-active snapshots")

            report: Dict[str, Any] = {
                "project_id": project_id,
                "active_snapshot_id": active_snap,
                "status": classification,
                "issues": issues,
                "in_flight_snapshots_skipped": len(in_flight),
                "counts": {
                    **unit_counts,
                    "kg_nodes": kg_node_count,
                    "kg_edges": kg_edge_count,
                    "total_embeddings": total_embeddings,
                    "orphan_embeddings": orphan_embeddings,
                    "units_without_embedding": units_without_embedding,
                    "units_indexed_text_truncated": units_indexed_text_truncated,
                    "units_without_embedding_by_type": without_by_type,
                    "retired_snapshot_units": stale_other_units,
                },
                "git": git_report,
                "wiki": wiki_report,
                "repair_requested": repair,
                "repair_result": None,
            }
            report["report_path"] = _write_report_and_event(
                conn, project_id, "reconcile_report", report, settings
            )

            if not repair or classification == "in-sync":
                return report

            # Pass B: Repair into a NEW atomic snapshot (only if no LIVE building/validating snapshot exists).
            # Phase 5B: a crashed build (owner gone, or no heartbeat past the limit) is marked failed first, so it cannot block forever.
            if in_flight:
                try:
                    from src.db.checkpoints import clear_stale_building

                    cleared = clear_stale_building(project_id, conn=conn, settings=settings)
                    report["stale_building_cleared"] = cleared.get("cleared", [])
                    gone = {c["snapshot_id"] for c in cleared.get("cleared", [])}
                    in_flight = [f for f in in_flight if f["snapshot_id"] not in gone]
                except Exception as exc:
                    report["stale_building_cleared_error"] = f"{type(exc).__name__}: {exc}"
            if in_flight:
                report["repair_result"] = {
                    "skipped": True,
                    "reason": "Skipped repair because a building/validating snapshot is in progress.",
                }
                return report
        finally:
            _release_project_lock(conn, project_id)

    # Run Pass B outside the advisory lock so ingest_repository/sync_repository can manage its own transaction cleanly
    from src.ingestion.pipeline import ingest_repository, sync_repository

    if not repo_src:
        report["repair_result"] = {
            "skipped": True,
            "reason": "No github_repo source registered; cannot auto-rebuild repo.",
        }
        return report

    if classification == "fast-forward":
        rebuilt = sync_repository(
            project_id=project_id,
            repo_source=repo_src["uri"],
            compile_wiki_with_llm=False,
            skip_embeddings=skip_embeddings,
            settings=settings,
        )
        repair_mode = "incremental_sync"
    elif classification in {"rewrite", "corrupt"}:
        rebuilt = ingest_repository(
            project_id=project_id,
            repo_source=repo_src["uri"],
            compile_wiki_with_llm=False,
            skip_embeddings=skip_embeddings,
            incremental=False,
            settings=settings,
        )
        repair_mode = "full_rebuild"
    else:
        report["repair_result"] = {
            "skipped": True,
            "reason": f"Status '{classification}' requires separate GC (`qa_kb.py gc`) or fixing missing repo source.",
        }
        return report

    # Verify new snapshot sample citation resolves
    new_snap = int(rebuilt["snapshot_id"])
    new_commit = rebuilt.get("commit_sha")
    sample_verified = False
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT symbol_or_path FROM knowledge_units
                WHERE project_id = %s AND snapshot_id = %s AND unit_type IN ('code_file','code_symbol')
                  AND symbol_or_path IS NOT NULL
                LIMIT 1
                """,
                (project_id, new_snap),
            )
            sample = cur.fetchone()
    if sample and new_commit and mirror_dir.exists():
        sample_path = str(sample["symbol_or_path"]).split("::")[0].replace("\\", "/")
        rc, _, _ = _run_git(mirror_dir, ["cat-file", "-e", f"{new_commit}:{sample_path}"])
        sample_verified = rc == 0

    report["repair_result"] = {
        "mode": repair_mode,
        "previous_snapshot_id": active_snap,
        "new_snapshot_id": new_snap,
        "new_commit_sha": new_commit,
        "units_stored": rebuilt.get("units_stored", 0),
        "sample_citation_verified": sample_verified,
        "rollback_available": active_snap in _archived_snapshot_ids(project_id, settings),
    }
    return report


def run_gc(
    project_id: str,
    action: str = "expire",
    retention_days: int = 14,
    max_share: float = 0.20,
    settings: Optional[AppSettings] = None,
) -> Dict[str, Any]:
    """
    Doc 10 §3 Pass C — Separate, capped Garbage Collection.

    - `action='expire'`: soft-expires non-active, non-building, non-validating, non-archived snapshots
      by setting `expired_at = now(), purge_after = now() + retention_days`.
      Refuses and expires NOTHING if candidate rows exceed `max_share` (default 20%) of project units.
    - `action='purge'`: deletes ONLY snapshots whose `purge_after <= now()`, after re-verifying
      they are not active, not in-flight, and not archived, plus orphan `unit_embeddings` with no
      matching `knowledge_units` row (still subject to `max_share` cap).
    """
    settings = settings or get_settings()
    act = (action or "expire").strip().lower()
    if act not in {"expire", "purge"}:
        raise ValueError("action must be 'expire' or 'purge'.")

    archived_ids = _archived_snapshot_ids(project_id, settings)

    with get_connection(settings.database_url) as conn:
        if not _acquire_project_lock(conn, project_id):
            return {"project_id": project_id, "action": act, "status": "locked"}
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT active_snapshot_id FROM projects WHERE project_id = %s",
                    (project_id,),
                )
                proj = cur.fetchone()
                if not proj:
                    raise KeyError(f"Project '{project_id}' not found.")
                active_snap = int(proj["active_snapshot_id"]) if proj.get("active_snapshot_id") else None

                cur.execute(
                    "SELECT COUNT(*) AS c FROM knowledge_units WHERE project_id = %s",
                    (project_id,),
                )
                total_units = int(cur.fetchone()["c"])

                cur.execute(
                    "SELECT COUNT(*) AS c FROM unit_embeddings WHERE project_id = %s",
                    (project_id,),
                )
                total_embeddings = int(cur.fetchone()["c"])

            protected = set(archived_ids)
            if active_snap is not None:
                protected.add(active_snap)

            if act == "expire":
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT s.snapshot_id, s.status,
                               (SELECT COUNT(*) FROM knowledge_units ku
                                WHERE ku.project_id = s.project_id AND ku.snapshot_id = s.snapshot_id) AS unit_rows
                        FROM snapshots s
                        WHERE s.project_id = %s
                          AND s.status NOT IN ('building', 'validating')
                          AND s.expired_at IS NULL
                        ORDER BY s.snapshot_id
                        """,
                        (project_id,),
                    )
                    candidates = [
                        dict(r) for r in cur.fetchall() if int(r["snapshot_id"]) not in protected
                    ]

                cand_units = sum(int(c["unit_rows"]) for c in candidates)
                share = (cand_units / total_units) if total_units > 0 else 0.0
                if cand_units > 0 and share > max_share:
                    result = {
                        "project_id": project_id,
                        "action": "expire",
                        "status": "cap_exceeded",
                        "candidate_snapshots": [int(c["snapshot_id"]) for c in candidates],
                        "candidate_units": cand_units,
                        "total_units": total_units,
                        "candidate_share": round(share, 4),
                        "max_share": max_share,
                        "expired_snapshots": [],
                        "message": (
                            f"Refused to expire: candidate share {share:.1%} exceeds cap {max_share:.1%}. "
                            "Nothing was modified."
                        ),
                    }
                    _write_report_and_event(conn, project_id, "gc_cap_refused", result, settings)
                    return result

                purge_at = datetime.now(timezone.utc) + timedelta(days=max(0, int(retention_days)))
                expired_ids = [int(c["snapshot_id"]) for c in candidates]
                closed_rows = {"knowledge_units": 0, "requirements": 0, "facts": 0}
                if expired_ids:
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            UPDATE snapshots
                            SET expired_at = now(), purge_after = %s
                            WHERE project_id = %s AND snapshot_id = ANY(%s)
                              AND status NOT IN ('building', 'validating')
                            """,
                            (purge_at, project_id, expired_ids),
                        )
                        # Close bi-temporal validity strictly on retired, non-active snapshots
                        for tbl in ("knowledge_units", "requirements", "facts"):
                            cur.execute(
                                f"""
                                UPDATE {tbl}
                                SET valid_until = now()
                                WHERE project_id = %s
                                  AND snapshot_id = ANY(%s)
                                  AND snapshot_id <> %s
                                  AND valid_until IS NULL
                                """,
                                (project_id, expired_ids, active_snap or -1),
                            )
                            closed_rows[tbl] = cur.rowcount or 0
                    conn.commit()
                result = {
                    "project_id": project_id,
                    "action": "expire",
                    "status": "ok",
                    "expired_snapshots": expired_ids,
                    "expired_valid_until_rows": closed_rows,
                    "candidate_units": cand_units,
                    "candidate_share": round(share, 4),
                    "purge_after": purge_at.isoformat() if expired_ids else None,
                    "protected_archived_snapshots": sorted(archived_ids),
                }
                _write_report_and_event(conn, project_id, "gc_expire", result, settings)
                return result

            # action == 'purge'
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT s.snapshot_id,
                           (SELECT COUNT(*) FROM knowledge_units ku
                            WHERE ku.project_id = s.project_id AND ku.snapshot_id = s.snapshot_id) AS unit_rows
                    FROM snapshots s
                    WHERE s.project_id = %s
                      AND s.status NOT IN ('building', 'validating')
                      AND s.expired_at IS NOT NULL
                      AND s.purge_after IS NOT NULL
                      AND s.purge_after <= now()
                    ORDER BY s.snapshot_id
                    """,
                    (project_id,),
                )
                ready = [dict(r) for r in cur.fetchall() if int(r["snapshot_id"]) not in protected]

                cur.execute(
                    """
                    SELECT ue.unit_id, ue.model_id
                    FROM unit_embeddings ue
                    LEFT JOIN knowledge_units ku
                      ON ku.project_id = ue.project_id AND ku.unit_id = ue.unit_id
                    WHERE ue.project_id = %s AND ku.unit_id IS NULL
                    """,
                    (project_id,),
                )
                orphan_emb_rows = list(cur.fetchall())

            purge_units = sum(int(r["unit_rows"]) for r in ready)
            unit_share = (purge_units / total_units) if total_units > 0 else 0.0
            emb_share = (len(orphan_emb_rows) / total_embeddings) if total_embeddings > 0 else 0.0
            if (purge_units > 0 and unit_share > max_share) or (len(orphan_emb_rows) > 0 and emb_share > max_share):
                result = {
                    "project_id": project_id,
                    "action": "purge",
                    "status": "cap_exceeded",
                    "purged_snapshots": [],
                    "purged_orphan_embeddings": 0,
                    "unit_share": round(unit_share, 4),
                    "orphan_embedding_share": round(emb_share, 4),
                    "max_share": max_share,
                    "message": "Refused to purge: candidate share exceeds cap. Nothing was deleted.",
                }
                _write_report_and_event(conn, project_id, "gc_cap_refused", result, settings)
                return result

            purged_ids = [int(r["snapshot_id"]) for r in ready]
            deleted_units = 0
            deleted_orphan_embs = 0
            with conn.cursor() as cur:
                if purged_ids:
                    cur.execute(
                        """
                        DELETE FROM unit_embeddings
                        WHERE project_id = %s AND unit_id IN (
                            SELECT ku.unit_id FROM knowledge_units ku
                            WHERE ku.project_id = %s AND ku.snapshot_id = ANY(%s)
                              AND NOT EXISTS (
                                  SELECT 1 FROM knowledge_units live
                                  WHERE live.project_id = ku.project_id
                                    AND live.unit_id = ku.unit_id
                                    AND NOT (live.snapshot_id = ANY(%s))
                              )
                        )
                        """,
                        (project_id, project_id, purged_ids, purged_ids),
                    )
                    cur.execute(
                        "DELETE FROM knowledge_units WHERE project_id = %s AND snapshot_id = ANY(%s)",
                        (project_id, purged_ids),
                    )
                    deleted_units = cur.rowcount or 0
                    cur.execute(
                        "DELETE FROM kg_edges WHERE project_id = %s AND snapshot_id = ANY(%s)",
                        (project_id, purged_ids),
                    )
                    cur.execute(
                        "DELETE FROM kg_nodes WHERE project_id = %s AND snapshot_id = ANY(%s)",
                        (project_id, purged_ids),
                    )
                    cur.execute(
                        "DELETE FROM query_cache WHERE project_id = %s AND snapshot_id = ANY(%s)",
                        (project_id, purged_ids),
                    )
                    cur.execute(
                        "DELETE FROM snapshots WHERE project_id = %s AND snapshot_id = ANY(%s)",
                        (project_id, purged_ids),
                    )
                if orphan_emb_rows:
                    orphan_ids = [r["unit_id"] for r in orphan_emb_rows]
                    cur.execute(
                        "DELETE FROM unit_embeddings WHERE project_id = %s AND unit_id = ANY(%s)",
                        (project_id, orphan_ids),
                    )
                    deleted_orphan_embs = cur.rowcount or 0
            conn.commit()

            result = {
                "project_id": project_id,
                "action": "purge",
                "status": "ok",
                "purged_snapshots": purged_ids,
                "purged_units": deleted_units,
                "purged_orphan_embeddings": deleted_orphan_embs,
            }
            _write_report_and_event(conn, project_id, "gc_purge", result, settings)
            return result
        finally:
            _release_project_lock(conn, project_id)


def reconcile_all_projects(
    *,
    repair: bool = False,
    gc_expire: bool = True,
    gc_purge: bool = False,
    retention_days: int = 14,
    max_share: float = 0.20,
    skip_framework_packs: bool = True,
    settings: Optional[AppSettings] = None,
) -> Dict[str, Any]:
    """
    Nightly batch entrypoint: runs deterministic reconciliation (report-only by default,
    plus optional capped GC expire/purge with automatic `valid_until` closure on retired
    snapshots) across all ingested user projects.
    """
    settings = settings or get_settings()
    fw_prefix = "_fw"
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT project_id FROM projects ORDER BY project_id")
            project_ids = [r["project_id"] for r in cur.fetchall()]

    if skip_framework_packs:
        project_ids = [pid for pid in project_ids if not pid.startswith(fw_prefix)]

    results: Dict[str, Any] = {}
    errors: Dict[str, str] = {}
    for pid in project_ids:
        try:
            rep = reconcile_project(pid, repair=repair, settings=settings)
            entry: Dict[str, Any] = {
                "status": rep.get("status"),
                "issues": rep.get("issues", []),
                "orphan_embeddings": (rep.get("counts") or {}).get("orphan_embeddings", 0),
                "report_path": rep.get("report_path"),
            }
            if rep.get("repair_result"):
                entry["repair_result"] = rep["repair_result"]
            if gc_expire:
                entry["gc_expire"] = run_gc(
                    pid,
                    action="expire",
                    retention_days=retention_days,
                    max_share=max_share,
                    settings=settings,
                )
            if gc_purge:
                entry["gc_purge"] = run_gc(
                    pid,
                    action="purge",
                    retention_days=retention_days,
                    max_share=max_share,
                    settings=settings,
                )
            results[pid] = entry
        except Exception as exc:
            errors[pid] = f"{type(exc).__name__}: {exc}"

    return {
        "ran_at": datetime.now(timezone.utc).isoformat(),
        "projects_checked": len(project_ids),
        "repair": repair,
        "gc_expire": gc_expire,
        "gc_purge": gc_purge,
        "projects": results,
        "errors": errors,
    }
