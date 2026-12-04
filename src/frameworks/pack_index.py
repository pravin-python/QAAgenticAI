from __future__ import annotations

"""
Index a framework pack into PostgreSQL as a pseudo-project (`_fw_<framework>_<major_minor>`), so the
normal hybrid search, `read_source` and evidence ledger work on it.

* Stored official pages become citable `tech_doc` units: `[doc:<source_id> p.N]` (N = chunk number).
* Pack articles become non-citable `wiki_chunk` navigation aids.
"""

import hashlib
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.config import AppSettings, get_settings
from src.db.connection import detect_capabilities
from src.db.repository import KnowledgeRepository
from src.db.schema import init_database
from src.frameworks.detector import from_dict
from src.frameworks.pack import pack_meta
from src.frameworks.registry import major_minor, pack_dir, pack_id, pages_dir
from src.frameworks.snapshots import SnapshotStore
from src.providers.registry import ProviderRegistry, get_provider_registry
from src.providers.usage_tracker import usage_scope

CHUNK_LINES = 45


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _chunks(text: str) -> List[str]:
    lines = text.splitlines()
    out: List[str] = []
    for i in range(0, len(lines), CHUNK_LINES):
        piece = "\n".join(lines[i : i + CHUNK_LINES]).strip()
        if piece:
            out.append(piece)
    return out or [text.strip()]


def index_pack(
    framework: str,
    version: Optional[str],
    store: SnapshotStore,
    skip_embeddings: bool = False,
    settings: Optional[AppSettings] = None,
    registry: Optional[ProviderRegistry] = None,
) -> Dict[str, Any]:
    from src.ingestion.pipeline import _embed_units_with_cache, _fail_snapshot

    settings = settings or get_settings()
    registry = registry or get_provider_registry()
    init_database(settings.database_url)
    pid = pack_id(framework, version)
    pdir = pack_dir(framework, version, settings)
    meta = pack_meta(pdir) or {}
    ver = major_minor(version)
    repo = KnowledgeRepository(settings.database_url)

    with repo.connect() as conn, usage_scope(project_id=pid, database_url=settings.database_url):
        caps = detect_capabilities(conn)
        proj = repo.ensure_project(conn, pid, name=f"{framework} {ver} framework pack", wiki_path=str(pdir), caps=caps)
        prev = proj.get("active_snapshot_id")
        snapshot_id = repo.create_staging_snapshot(conn, pid, trigger_type="framework_pack")
        try:
            units: List[Dict[str, Any]] = []
            for snap in store.snapshots():
                text = store.text_of(snap.url) or ""
                repo.upsert_source(
                    conn,
                    {
                        "source_id": snap.source_id, "project_id": pid, "source_type": "tech_doc",
                        "display_name": snap.title, "uri": snap.url, "version_label": ver,
                        "content_sha256": snap.sha256, "parser_name": "framework-snapshot", "parser_version": "1",
                        "page_count": 0, "pages_passed_gates": 0, "quarantined_pages": [],
                        "trust_tier": "official_docs",
                        "metadata": {"url": snap.url, "fetched_at": snap.fetched_at, "framework": framework, "version": ver},
                    },
                )
                for n, piece in enumerate(_chunks(text), 1):
                    prefix = f"{framework} {ver} official docs | {snap.title} | {snap.url}"
                    units.append(
                        {
                            "unit_id": "u_fw_" + _sha(f"{snap.source_id}:{n}")[:20],
                            "project_id": pid, "snapshot_id": snapshot_id, "source_id": snap.source_id,
                            "unit_type": "brd_section", "symbol_or_path": snap.url, "heading_path": snap.title,
                            "content": piece, "context_prefix": prefix, "indexed_text": f"{prefix}\n{piece}",
                            "content_sha256": _sha(piece), "pdf_page_start": n, "pdf_page_end": n,
                            "printed_page_label": str(n), "parser_version": "framework-snapshot:1",
                            "is_generated": False, "trust_tier": "official_docs",
                            "metadata": {"url": snap.url, "fetched_at": snap.fetched_at},
                        }
                    )

            pack_source = f"src_fwpack_{_sha(pid)[:12]}"
            repo.upsert_source(
                conn,
                {
                    "source_id": pack_source, "project_id": pid, "source_type": "tech_doc",
                    "display_name": f"{framework} {ver} pack articles", "uri": str(pdir), "version_label": ver,
                    "content_sha256": _sha(str(meta)), "parser_name": "framework-pack", "parser_version": "1",
                    "page_count": 0, "pages_passed_gates": 0, "quarantined_pages": [], "trust_tier": "generated",
                    "metadata": {"status": meta.get("status")},
                },
            )
            for md in sorted(pdir.rglob("*.md")):
                rel = md.relative_to(pdir).as_posix()
                if rel.startswith("sources/") or rel == "PACK.md":
                    continue
                body = md.read_text(encoding="utf-8")
                units.append(
                    {
                        "unit_id": "u_fwa_" + _sha(f"{pid}:{rel}")[:20], "project_id": pid, "snapshot_id": snapshot_id,
                        "source_id": pack_source, "unit_type": "wiki_chunk", "symbol_or_path": rel,
                        "heading_path": rel, "content": body, "context_prefix": f"{framework} {ver} pack | {rel}",
                        "indexed_text": f"{framework} {ver} pack | {rel}\n{body}", "content_sha256": _sha(body),
                        "parser_version": "framework-pack:1", "is_generated": True, "trust_tier": "generated",
                        "metadata": {"pack_status": meta.get("status")},
                    }
                )

            repo.insert_units(conn, units)
            model_id = None
            embedding_error = None
            skipped = 0
            skip_rep: Dict[str, Any] = {}
            if not skip_embeddings and units:
                # Single bulk pass through `_embed_units_with_cache`: uses the provider's parallel bulk batches,
                # content-hash cache, 400/422 binary bisection, and reduced-text retry ladder (instead of slow
                # 24-unit synchronous micro-loops). Falls back per-slice only on unexpected transport errors.
                try:
                    model_id, _n, _h = _embed_units_with_cache(
                        repo, conn, pid, units, registry, allow_offline_fallback=True, skip_report=skip_rep
                    )
                    skipped = int(skip_rep.get("missing", 0))
                except Exception as exc:
                    conn.rollback()
                    embedding_error = f"{type(exc).__name__}: {str(exc)[:160]}"
                    for i in range(0, len(units), 64):
                        batch = units[i : i + 64]
                        try:
                            b_rep: Dict[str, Any] = {}
                            model_id, _n, _h = _embed_units_with_cache(
                                repo, conn, pid, batch, registry, allow_offline_fallback=True, skip_report=b_rep
                            )
                            skipped += int(b_rep.get("missing", 0))
                        except Exception:
                            conn.rollback()
                            for u in batch:
                                try:
                                    u_rep: Dict[str, Any] = {}
                                    model_id, _n, _h = _embed_units_with_cache(
                                        repo, conn, pid, [u], registry, allow_offline_fallback=True, skip_report=u_rep
                                    )
                                    skipped += int(u_rep.get("missing", 0))
                                except Exception:
                                    conn.rollback()
                                    skipped += 1
            stats = {"framework": framework, "version": ver, "pages": len(store.snapshots()), "units": len(units), "pack_status": meta.get("status"),
                     "embeddings": "none" if model_id is None else ("partial" if skipped else "ready"), "units_without_vector": skipped}
            if embedding_error:
                stats["embedding_error"] = embedding_error
            repo.publish_snapshot(conn, pid, snapshot_id, model_id, None, stats, prev_snapshot_id=prev, replaced_source_type="tech_doc")
            return {"pack_project_id": pid, **stats}
        except Exception as exc:
            _fail_snapshot(repo, conn, pid, prev, snapshot_id, "tech_doc", exc)
            raise


def packs_for_project(project_id: str, settings: Optional[AppSettings] = None) -> List[Dict[str, Any]]:
    """Pack pseudo-project ids for every framework detected in a project (from its `framework` facts)."""
    settings = settings or get_settings()
    repo = KnowledgeRepository(settings.database_url)
    with repo.connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT active_snapshot_id FROM projects WHERE project_id = %s", (project_id,))
            row = cur.fetchone()
            if not row or not row["active_snapshot_id"]:
                return []
            cur.execute(
                "SELECT object_value FROM facts WHERE project_id = %s AND snapshot_id = %s AND fact_type = 'framework'",
                (project_id, row["active_snapshot_id"]),
            )
            facts = [from_dict(r["object_value"]) for r in cur.fetchall()]
            out: List[Dict[str, Any]] = []
            seen = set()
            for f in facts:
                pid = pack_id(f.framework, f.version)
                if pid in seen:
                    continue
                seen.add(pid)
                cur.execute("SELECT active_snapshot_id FROM projects WHERE project_id = %s", (pid,))
                pr = cur.fetchone()
                out.append(
                    {"framework": f.framework, "version": f.major_minor or "latest", "pack_project_id": pid, "indexed": bool(pr and pr["active_snapshot_id"])}
                )
            return out
