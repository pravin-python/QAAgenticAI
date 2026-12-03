from __future__ import annotations

"""
Deterministic Shopware 6 wiring extractor.

Extracts:
  * `Resources/config/services.xml` DI service definitions, constructor service injections (`injects`),
    `kernel.event_subscriber` tags (`observes`), and `shopware.entity.definition` tags (`defines_entity`)
  * `.html.twig` template inheritance (`{% sw_extends %}`) and includes (`{% sw_include %}` / `{% include %}`)
  * DAL `EntityDefinition` subclasses and `#[Route(...)]` Storefront/Admin API routes
"""

import hashlib
import re
from typing import Dict

from src.ingestion.php_analyzer import PhpClass
from src.ingestion.wiring_common import WiringContext, elements, local, parse_xml

_TWIG_EXTENDS = re.compile(r"\{%-?\s*(?:sw_extends|extends)\s+['\"]([^'\"]+)['\"]")
_TWIG_INCLUDE = re.compile(r"\{%-?\s*(?:sw_include|include)\s+['\"]([^'\"]+)['\"]")
_ENTITY_NAME = re.compile(r"ENTITY_NAME\s*=\s*['\"]([^'\"]+)['\"]")
_SW_ROUTE = re.compile(r"#\[Route\(\s*path\s*:\s*['\"]([^'\"]+)['\"]([^)]*)\)")
_SW_ROUTE_POS = re.compile(r"#\[Route\(\s*['\"]([^'\"]+)['\"]([^)]*)\)")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _read(ctx: WiringContext, rel: str) -> str:
    try:
        return (ctx.repo_dir / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def extract_shopware(ctx: WiringContext, php_model: Dict[str, PhpClass]) -> None:
    # 1. `services.xml` (Symfony DI / Shopware plugins & bundles)
    for rel in ctx.files:
        if not rel.endswith("services.xml"):
            continue
        root = parse_xml(ctx.repo_dir / rel)
        if root is None:
            continue
        for container in elements(root):
            if local(container) != "services":
                continue
            for el in elements(container):
                if local(el) != "service":
                    continue
                svc_id = (el.get("id") or "").strip()
                cls_name = (el.get("class") or svc_id).strip().lstrip("\\")
                if not svc_id:
                    continue
                line = getattr(el, "sourceline", None) or 1
                svc_node = ctx.ensure_class(cls_name) if "\\" in cls_name else ctx.node(f"sw:service:{svc_id}", "sw_service", svc_id, rel, line)

                for child in elements(el):
                    tag = local(child)
                    cline = getattr(child, "sourceline", None) or line
                    if tag == "argument" and child.get("type") == "service" and child.get("id"):
                        dep_id = child.get("id").strip().lstrip("\\")
                        dep_node = ctx.ensure_class(dep_id) if "\\" in dep_id else ctx.node(f"sw:service:{dep_id}", "sw_service", dep_id)
                        ctx.edge(svc_node, dep_node, "injects", "global", "EXTRACTED", rel, cline, via="services.xml")
                    elif tag == "tag":
                        tname = (child.get("name") or "").strip()
                        if tname == "kernel.event_subscriber":
                            ev_node = ctx.node("sw:event:kernel.event_subscriber", "sw_event_bus", "kernel.event_subscriber")
                            ctx.edge(svc_node, ev_node, "observes", "global", "EXTRACTED", rel, cline, via="services.xml")
                        elif tname == "shopware.entity.definition":
                            ent = child.get("entity") or cls_name.rsplit("\\", 1)[-1]
                            ent_node = ctx.node(f"sw:entity:{ent}", "sw_dal_entity", ent, rel, cline)
                            ctx.edge(svc_node, ent_node, "defines_entity", "global", "EXTRACTED", rel, cline)

    # 2. Twig templates (`*.html.twig`)
    for rel in ctx.files:
        if not rel.endswith(".html.twig"):
            continue
        text = _read(ctx, rel)
        src_node = ctx.node(f"sw:twig:{rel}", "sw_twig", rel, rel, 1)
        for m in _TWIG_EXTENDS.finditer(text):
            parent_tpl = m.group(1).strip()
            line = _line_of(text, m.start())
            dst_node = ctx.node(f"sw:twig:{parent_tpl}", "sw_twig", parent_tpl)
            ctx.edge(src_node, dst_node, "extends_template", "storefront", "EXTRACTED", rel, line)
        for m in _TWIG_INCLUDE.finditer(text):
            inc_tpl = m.group(1).strip()
            line = _line_of(text, m.start())
            dst_node = ctx.node(f"sw:twig:{inc_tpl}", "sw_twig", inc_tpl)
            ctx.edge(src_node, dst_node, "renders", "storefront", "EXTRACTED", rel, line)

    # 3. DAL EntityDefinition classes & Storefront/Admin routes in PHP
    for fqcn, cls in php_model.items():
        body_lines = _read(ctx, cls.path).splitlines()[max(0, cls.line_start - 1) : cls.line_end]
        body = "\n".join(body_lines)
        if any(p.endswith("EntityDefinition") for p in cls.extends):
            em = _ENTITY_NAME.search(body)
            ent_name = em.group(1) if em else cls.name
            ent_node = ctx.node(f"sw:entity:{ent_name}", "sw_dal_entity", ent_name, cls.path, cls.line_start)
            ctx.edge(f"php:{fqcn}", ent_node, "defines_entity", "global", "EXTRACTED", cls.path, cls.line_start)
        for pat in (_SW_ROUTE, _SW_ROUTE_POS):
            for rm in pat.finditer(body):
                route_path = rm.group(1).strip()
                rline = cls.line_start + _line_of(body, rm.start()) - 1
                scope = "admin" if "/api/" in route_path else "storefront"
                rnode = ctx.node(f"sw:route:{route_path}", "sw_route", route_path, cls.path, rline)
                ctx.edge(rnode, f"php:{fqcn}", "routes_to", scope, "EXTRACTED", cls.path, rline)
                ctx.facts.append({
                    "fact_id": "fact_fw_" + _sha(f"sw_route:{route_path}:{cls.path}:{rline}")[:18],
                    "fact_type": "endpoint",
                    "subject_key": f"ROUTE {route_path}",
                    "predicate": "handled_by",
                    "object_value": {"method": "ROUTE", "path": route_path, "handler": fqcn, "framework": "shopware6"},
                    "evidence_unit_id": None,
                    "evidence_span": ctx.span(cls.path, rline),
                    "confidence_tag": "EXTRACTED",
                    "scope": scope,
                })
