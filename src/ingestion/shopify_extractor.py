from __future__ import annotations

"""
Deterministic Shopify wiring extractor (Liquid themes, Shopify Apps / Hydrogen / Remix).

Extracts:
  * Liquid `{% render %}`, `{% include %}`, `{% section %}`, `{% sections %}` template graph
  * `config/settings_schema.json` theme settings groups
  * `shopify.app.toml` webhook subscriptions -> handler routes (`handles_webhook` + endpoint facts)
  * GraphQL Admin / Storefront queries and mutations (`*.graphql`, `*.gql`, inline `#graphql`)
"""

import hashlib
import json
import re
from typing import Any, Dict, List

from src.ingestion.wiring_common import WiringContext

_LIQUID_RENDER = re.compile(r"\{%-?\s*(render|include|section|sections)\s+['\"]([^'\"]+)['\"]")
_GQL_OP = re.compile(r"\b(query|mutation|subscription)\s+([A-Za-z_][A-Za-z0-9_]*)\s*[({]")
_TOML_SUB = re.compile(r"\[\[webhooks\.subscriptions\]\](.*?)(?=\n\[|\Z)", re.S)
_TOML_TOPICS = re.compile(r"topics\s*=\s*\[([^\]]+)\]")
_TOML_URI = re.compile(r'uri\s*=\s*["\']([^"\']+)["\']')


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _read(ctx: WiringContext, rel: str) -> str:
    try:
        return (ctx.repo_dir / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _liquid_target_path(tag: str, name: str) -> str:
    if tag in {"render", "include"}:
        return f"snippets/{name}.liquid"
    if tag == "sections":
        return f"sections/{name}.json"
    return f"sections/{name}.liquid"


def extract_shopify(ctx: WiringContext) -> None:
    file_set = set(ctx.files)

    # 1. Liquid templates (`layout/`, `templates/`, `sections/`, `snippets/`)
    for rel in ctx.files:
        if not rel.endswith(".liquid"):
            continue
        text = _read(ctx, rel)
        src_id = ctx.node(f"shopify:liquid:{rel}", "shopify_liquid", rel, rel, 1)
        for m in _LIQUID_RENDER.finditer(text):
            tag, target_name = m.group(1), m.group(2)
            line = _line_of(text, m.start())
            target_path = _liquid_target_path(tag, target_name)
            dst_id = ctx.node(
                f"shopify:liquid:{target_path}",
                "shopify_liquid",
                target_path,
                target_path if target_path in file_set else None,
                1 if target_path in file_set else None,
                tag=tag,
            )
            ctx.edge(src_id, dst_id, "renders", "storefront", "EXTRACTED", rel, line, tag=tag)

    # 2. Theme settings schema (`config/settings_schema.json`)
    for rel in ctx.files:
        if rel.endswith("config/settings_schema.json"):
            text = _read(ctx, rel)
            try:
                data = json.loads(text)
            except ValueError:
                continue
            if not isinstance(data, list):
                continue
            schema_node = ctx.node(f"shopify:schema:{rel}", "shopify_settings_schema", rel, rel, 1)
            for entry in data:
                if not isinstance(entry, dict) or not entry.get("name"):
                    continue
                sec_name = str(entry["name"])
                setting_ids = [s.get("id") for s in (entry.get("settings") or []) if isinstance(s, dict) and s.get("id")]
                sec_node = ctx.node(
                    f"shopify:setting_group:{sec_name}",
                    "shopify_setting_group",
                    sec_name,
                    rel,
                    1,
                    settings=setting_ids[:40],
                )
                ctx.edge(schema_node, sec_node, "declares_setting", "storefront", "EXTRACTED", rel, 1)

    # 3. App webhooks (`shopify.app.toml`)
    for rel in ctx.files:
        if rel == "shopify.app.toml" or rel.endswith("/shopify.app.toml"):
            text = _read(ctx, rel)
            for block in _TOML_SUB.finditer(text):
                body = block.group(1)
                line = _line_of(text, block.start())
                uri_m = _TOML_URI.search(body)
                topics_m = _TOML_TOPICS.search(body)
                if not (uri_m and topics_m):
                    continue
                uri = uri_m.group(1).strip()
                topics = [t.strip().strip("'\"") for t in topics_m.group(1).split(",") if t.strip().strip("'\"")]
                handler_node = ctx.node(f"shopify:webhook_handler:{uri}", "shopify_webhook_handler", uri, rel, line, uri=uri)
                for topic in topics:
                    topic_node = ctx.node(f"shopify:webhook:{topic}", "shopify_webhook", topic, rel, line)
                    ctx.edge(topic_node, handler_node, "handles_webhook", "app", "EXTRACTED", rel, line, uri=uri)
                    ctx.facts.append({
                        "fact_id": "fact_fw_" + _sha(f"shopify_webhook:{topic}:{uri}:{rel}:{line}")[:18],
                        "fact_type": "endpoint",
                        "subject_key": f"WEBHOOK {topic}",
                        "predicate": "handled_by",
                        "object_value": {"method": "WEBHOOK", "path": uri, "topic": topic, "handler": uri},
                        "evidence_unit_id": None,
                        "evidence_span": ctx.span(rel, line),
                        "confidence_tag": "EXTRACTED",
                        "scope": "app",
                    })

    # 4. GraphQL queries & mutations (`*.graphql`, `*.gql`, or `#graphql` tagged strings in JS/TS)
    for rel in ctx.files:
        is_gql_file = rel.endswith((".graphql", ".gql"))
        is_js = rel.endswith((".ts", ".tsx", ".js", ".jsx"))
        if not (is_gql_file or is_js):
            continue
        text = _read(ctx, rel)
        if is_js and "#graphql" not in text and "graphql(" not in text:
            continue
        src_node = f"file:{rel}"
        ctx.node(src_node, "file", rel.rsplit("/", 1)[-1], rel, 1)
        for m in _GQL_OP.finditer(text):
            op_kind, op_name = m.group(1), m.group(2)
            line = _line_of(text, m.start())
            op_node = ctx.node(f"shopify:gql:{op_kind}:{op_name}", "graphql_operation", f"{op_kind} {op_name}", rel, line, op_kind=op_kind)
            ctx.edge(src_node, op_node, "calls_graphql", "api", "EXTRACTED", rel, line, op_kind=op_kind)
