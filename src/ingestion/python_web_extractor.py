from __future__ import annotations

"""
Deterministic Python Web wiring extractor (FastAPI + Django middleware & DRF serializer links).

Complements `framework_wiring.extract_django`:
  * FastAPI: `APIRouter(prefix=...)`, `@app`/`@router` HTTP decorators, `include_router(...)`, `Depends(...)`
  * Django: `settings.py` `MIDDLEWARE` chain (`uses_middleware`) & DRF `ModelSerializer` / `ViewSet` links
"""

import ast
import hashlib
from typing import Dict, List, Optional, Set

from src.ingestion.wiring_common import WiringContext

_HTTP_METHODS = {"get", "post", "put", "patch", "delete", "options", "head", "websocket"}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _read(ctx: WiringContext, rel: str) -> str:
    try:
        return (ctx.repo_dir / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _const_str(node: Optional[ast.AST]) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _sym_or_node(ctx: WiringContext, node_ids: Set[str], rel: str, name: str, kind: str, line: int) -> str:
    candidate = f"sym:{rel}::{name}"
    if candidate in node_ids:
        return candidate
    return ctx.node(candidate, kind, name, rel, line)


def extract_fastapi(ctx: WiringContext, node_ids: Set[str]) -> None:
    router_prefixes: Dict[str, str] = {}

    for rel in ctx.files:
        if not rel.endswith(".py"):
            continue
        text = _read(ctx, rel)
        if "FastAPI" not in text and "APIRouter" not in text and "Depends" not in text:
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue

        local_prefixes: Dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                fn_name = ast.unparse(node.value.func).rsplit(".", 1)[-1]
                if fn_name == "APIRouter":
                    prefix = ""
                    for kw in node.value.keywords:
                        if kw.arg == "prefix":
                            prefix = _const_str(kw.value) or ""
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            local_prefixes[target.id] = prefix
                            router_prefixes[f"{rel}::{target.id}"] = prefix

        for node in ast.walk(tree):
            # @router.get("/items") / @app.post("/orders")
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                handler_id = _sym_or_node(ctx, node_ids, rel, node.name, "function", node.lineno)
                for dec in node.decorator_list:
                    if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute):
                        continue
                    method = dec.func.attr.lower()
                    if method not in _HTTP_METHODS:
                        continue
                    owner = ast.unparse(dec.func.value)
                    raw_path = _const_str(dec.args[0]) if dec.args else ""
                    if raw_path is None:
                        continue
                    prefix = local_prefixes.get(owner, "")
                    full_path = "/" + "/".join(p.strip("/") for p in (prefix, raw_path) if p.strip("/"))
                    rnode = ctx.node(f"fastapi:route:{method.upper()} {full_path}", "fastapi_route", f"{method.upper()} {full_path}", rel, dec.lineno)
                    ctx.edge(rnode, handler_id, "routes_to", "api", "EXTRACTED", rel, dec.lineno, method=method.upper())
                    ctx.facts.append({
                        "fact_id": "fact_fw_" + _sha(f"fastapi:{method}:{full_path}:{rel}:{dec.lineno}")[:18],
                        "fact_type": "endpoint",
                        "subject_key": f"{method.upper()} {full_path}",
                        "predicate": "handled_by",
                        "object_value": {"method": method.upper(), "path": full_path, "handler": f"{rel}::{node.name}", "framework": "fastapi"},
                        "evidence_unit_id": None,
                        "evidence_span": ctx.span(rel, dec.lineno),
                        "confidence_tag": "EXTRACTED",
                        "scope": "api",
                    })
                # Depends(get_db) injection edges
                for default in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                    if isinstance(default, ast.Call) and ast.unparse(default.func).rsplit(".", 1)[-1] == "Depends" and default.args:
                        dep_name = ast.unparse(default.args[0])
                        dep_node = ctx.node(f"fastapi:dep:{dep_name}", "fastapi_dependency", dep_name)
                        ctx.edge(handler_id, dep_node, "injects", "api", "EXTRACTED", rel, default.lineno, via="Depends")

            # app.include_router(orders_router, prefix="/api/v1")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "include_router" and node.args:
                router_expr = ast.unparse(node.args[0])
                mount_prefix = ""
                for kw in node.keywords:
                    if kw.arg == "prefix":
                        mount_prefix = _const_str(kw.value) or ""
                app_node = ctx.node(f"fastapi:app:{rel}", "fastapi_app", rel, rel, node.lineno)
                rtr_node = ctx.node(f"fastapi:router:{router_expr}", "fastapi_router", router_expr, rel, node.lineno, prefix=mount_prefix)
                ctx.edge(app_node, rtr_node, "mounts_router", "api", "EXTRACTED", rel, node.lineno, prefix=mount_prefix)


def extract_django_extras(ctx: WiringContext, node_ids: Set[str]) -> None:
    """Extract Django MIDDLEWARE chain from settings.py and DRF Serializer/ViewSet model links."""
    for rel in ctx.files:
        if not rel.endswith(".py"):
            continue
        text = _read(ctx, rel)
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue

        # 1. MIDDLEWARE in settings files
        if "MIDDLEWARE" in text:
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign):
                    for t in node.targets:
                        if isinstance(t, ast.Name) and t.id == "MIDDLEWARE" and isinstance(node.value, (ast.List, ast.Tuple)):
                            settings_node = ctx.node(f"dj:settings:{rel}", "dj_settings", rel, rel, node.lineno)
                            for order, elt in enumerate(node.value.elts, start=1):
                                mw = _const_str(elt)
                                if not mw:
                                    continue
                                mw_node = ctx.node(f"dj:middleware:{mw}", "dj_middleware", mw)
                                ctx.edge(settings_node, mw_node, "uses_middleware", "global", "EXTRACTED", rel, elt.lineno, order=order)

        # 2. DRF ModelSerializer (Meta.model) & ViewSet (serializer_class)
        if "Serializer" in text or "ViewSet" in text or "APIView" in text:
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                bases = [ast.unparse(b) for b in node.bases]
                cls_id = _sym_or_node(ctx, node_ids, rel, node.name, "class", node.lineno)
                if any("Serializer" in b for b in bases):
                    for item in node.body:
                        if isinstance(item, ast.ClassDef) and item.name == "Meta":
                            for stmt in item.body:
                                if isinstance(stmt, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "model" for t in stmt.targets):
                                    model_name = ast.unparse(stmt.value).rsplit(".", 1)[-1]
                                    model_node = ctx.node(f"dj:model_ref:{model_name}", "dj_model", model_name)
                                    ctx.edge(cls_id, model_node, "serializes", "api", "EXTRACTED", rel, stmt.lineno)
                if any("ViewSet" in b or "APIView" in b or "GenericAPIView" in b for b in bases):
                    for stmt in node.body:
                        if isinstance(stmt, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "serializer_class" for t in stmt.targets):
                            ser_name = ast.unparse(stmt.value).rsplit(".", 1)[-1]
                            ser_node = ctx.node(f"dj:serializer_ref:{ser_name}", "drf_serializer", ser_name)
                            ctx.edge(cls_id, ser_node, "uses_serializer", "api", "EXTRACTED", rel, stmt.lineno)
