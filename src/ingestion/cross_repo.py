from __future__ import annotations

"""
Cross-Repo API Contract Linker (`cross_repo_edges`).

Connects separate frontend repositories (React / Next.js / Angular / Hydrogen) to backend
repositories (Node / Express / NestJS / Laravel / Django / FastAPI / Magento) and optionally
to BRD `REQ-*` requirements using normalized `api_contract_link` edges.
"""

import hashlib
import json
import re
from typing import Any, Dict, List, Optional

from src.config import AppSettings, get_settings
from src.db.connection import get_connection

_PARAM_SEG = re.compile(r"\{[^}]+\}|:[A-Za-z_][A-Za-z0-9_]*|\$\{[^}]+\}|\[[^\]]+\]|<[^>]+>")


def normalize_api_path(path: str) -> str:
    cleaned = "/" + (path or "").strip().split("?", 1)[0].strip("/")
    return _PARAM_SEG.sub(":param", cleaned).lower()


def _edge_id(workspace_id: str, src_proj: str, src_node: str, dst_proj: str, dst_node: str, kind: str) -> str:
    raw = f"{workspace_id}:{src_proj}:{src_node}:{dst_proj}:{dst_node}:{kind}"
    return "xedge_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def link_cross_repo_contracts(
    frontend_project_id: str,
    backend_project_id: str,
    *,
    workspace_id: str = "default",
    settings: Optional[AppSettings] = None,
) -> Dict[str, Any]:
    """
    Match `calls_api` edges in `frontend_project_id` against `endpoint` facts in `backend_project_id`
    and persist deterministic `api_contract_link` edges into `cross_repo_edges`.
    """
    settings = settings or get_settings()
    created: List[Dict[str, Any]] = []

    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT project_id, active_snapshot_id FROM projects WHERE project_id = ANY(%s)", ([frontend_project_id, backend_project_id],))
            snaps = {r["project_id"]: r["active_snapshot_id"] for r in cur.fetchall()}
            fe_snap, be_snap = snaps.get(frontend_project_id), snaps.get(backend_project_id)
            if not fe_snap or not be_snap:
                return {"linked": 0, "error": "Both frontend and backend projects must have an active snapshot."}

            cur.execute(
                """
                SELECT src_node_id, dst_node_id, evidence_span, properties
                FROM kg_edges
                WHERE project_id = %s AND snapshot_id = %s AND edge_kind = 'calls_api'
                """,
                (frontend_project_id, fe_snap),
            )
            fe_calls = list(cur.fetchall())

            cur.execute(
                """
                SELECT fact_id, subject_key, object_value, evidence_span
                FROM facts
                WHERE project_id = %s AND snapshot_id = %s AND fact_type = 'endpoint' AND valid_until IS NULL
                """,
                (backend_project_id, be_snap),
            )
            be_endpoints = list(cur.fetchall())

            by_norm: Dict[str, List[Dict[str, Any]]] = {}
            for ep in be_endpoints:
                val = ep["object_value"] if isinstance(ep["object_value"], dict) else {}
                path = val.get("path") or (ep["subject_key"] or "").partition(" ")[2]
                method = (val.get("method") or (ep["subject_key"] or "").partition(" ")[0]).upper()
                norm = normalize_api_path(path)
                by_norm.setdefault(norm, []).append({"fact": ep, "method": method, "path": path, "handler": val.get("handler", "")})

            for call in fe_calls:
                props = call["properties"] if isinstance(call["properties"], dict) else {}
                raw_path = props.get("api_path") or props.get("path") or ""
                method = (props.get("method") or "FETCH").upper()
                norm = normalize_api_path(raw_path)
                matches = by_norm.get(norm) or []
                for m in matches:
                    if method not in {"FETCH", "ANY", "ROUTE"} and m["method"] not in {"ANY", "ROUTE"} and method != m["method"]:
                        continue
                    dst_node = m["handler"] or m["fact"]["fact_id"]
                    eid = _edge_id(workspace_id, frontend_project_id, call["src_node_id"], backend_project_id, dst_node, "api_contract_link")
                    edge_props = {
                        "frontend_span": call["evidence_span"],
                        "backend_span": m["fact"]["evidence_span"],
                        "frontend_path": raw_path,
                        "backend_path": m["path"],
                    }
                    cur.execute(
                        """
                        INSERT INTO cross_repo_edges (
                            edge_id, workspace_id, src_project_id, src_node_id,
                            dst_project_id, dst_node_id, edge_kind, api_path, method,
                            evidence_span, provenance_tag, properties
                        ) VALUES (%s,%s,%s,%s,%s,%s,'api_contract_link',%s,%s,%s,'EXTRACTED',%s::jsonb)
                        ON CONFLICT (edge_id) DO UPDATE SET
                            api_path = EXCLUDED.api_path,
                            method = EXCLUDED.method,
                            evidence_span = EXCLUDED.evidence_span,
                            properties = EXCLUDED.properties
                        """,
                        (
                            eid, workspace_id, frontend_project_id, call["src_node_id"],
                            backend_project_id, dst_node, norm, m["method"],
                            call["evidence_span"], json.dumps(edge_props),
                        ),
                    )
                    created.append({
                        "edge_id": eid,
                        "src_project": frontend_project_id,
                        "src_node": call["src_node_id"],
                        "dst_project": backend_project_id,
                        "dst_node": dst_node,
                        "method": m["method"],
                        "api_path": norm,
                        "frontend_span": call["evidence_span"],
                        "backend_span": m["fact"]["evidence_span"],
                    })
        conn.commit()
    return {"workspace_id": workspace_id, "linked": len(created), "edges": created}


def get_cross_repo_links(
    project_id: str,
    *,
    api_path: str = "",
    settings: Optional[AppSettings] = None,
) -> List[Dict[str, Any]]:
    settings = settings or get_settings()
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            if api_path:
                norm = normalize_api_path(api_path)
                cur.execute(
                    """
                    SELECT edge_id, workspace_id, src_project_id, src_node_id,
                           dst_project_id, dst_node_id, edge_kind, api_path, method,
                           evidence_span, provenance_tag, properties
                    FROM cross_repo_edges
                    WHERE (src_project_id = %s OR dst_project_id = %s) AND api_path = %s
                    ORDER BY created_at DESC
                    """,
                    (project_id, project_id, norm),
                )
            else:
                cur.execute(
                    """
                    SELECT edge_id, workspace_id, src_project_id, src_node_id,
                           dst_project_id, dst_node_id, edge_kind, api_path, method,
                           evidence_span, provenance_tag, properties
                    FROM cross_repo_edges
                    WHERE src_project_id = %s OR dst_project_id = %s
                    ORDER BY created_at DESC
                    LIMIT 100
                    """,
                    (project_id, project_id),
                )
            return [dict(r) for r in cur.fetchall()]
