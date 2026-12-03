from __future__ import annotations

"""
Deterministic WordPress / WooCommerce hook wiring extractor + Laravel Blade template extractor.

Extracts:
  * WordPress / WooCommerce: `add_action()`, `add_filter()`, `do_action()`, `apply_filters()`,
    `add_shortcode()`, `register_rest_route()` (with exact file:line citations and endpoint facts)
  * Laravel Blade templates (`*.blade.php`): `@extends`, `@include`, `@includeIf`, `@component`, `<x-*>`
"""

import hashlib
import re

from src.ingestion.wiring_common import WiringContext

_WP_HOOK_SUB = re.compile(
    r"\b(add_action|add_filter)\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*(?:['\"]([^'\"]+)['\"]|\[\s*([^,\]]+)\s*,\s*['\"]([^'\"]+)['\"]\s*\])(?:\s*,\s*(\d+))?"
)
_WP_HOOK_DISPATCH = re.compile(r"\b(do_action|apply_filters)\s*\(\s*['\"]([^'\"]+)['\"]")
_WP_SHORTCODE = re.compile(r"\badd_shortcode\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*(?:['\"]([^'\"]+)['\"]|\[\s*([^,\]]+)\s*,\s*['\"]([^'\"]+)['\"]\s*\])")
_WP_REST = re.compile(r"\bregister_rest_route\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]")

_BLADE_DIRECTIVE = re.compile(r"@(extends|include|includeIf|includeWhen|component)\s*\(\s*['\"]([^'\"]+)['\"]")
_BLADE_X_COMP = re.compile(r"<x-([a-zA-Z0-9_.\-:]+)")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _read(ctx: WiringContext, rel: str) -> str:
    try:
        return (ctx.repo_dir / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def extract_wordpress(ctx: WiringContext) -> None:
    for rel in ctx.files:
        if not rel.endswith(".php"):
            continue
        text = _read(ctx, rel)
        if not any(k in text for k in ("add_action", "add_filter", "do_action", "apply_filters", "add_shortcode", "register_rest_route")):
            continue
        file_node = ctx.node(f"file:{rel}", "file", rel.rsplit("/", 1)[-1], rel, 1)

        for m in _WP_HOOK_SUB.finditer(text):
            fn, hook, str_cb, cls_expr, method_cb, prio = m.groups()
            line = _line_of(text, m.start())
            cb_name = str_cb or f"{(cls_expr or '').strip()}::{method_cb}"
            hook_node = ctx.node(f"wp:hook:{hook}", "wp_hook", hook)
            cb_node = ctx.node(f"wp:callback:{rel}::{cb_name}", "wp_callback", cb_name, rel, line)
            edge_kind = "observes" if fn == "add_action" else "filters"
            scope = "woocommerce" if hook.startswith("woocommerce_") else "wordpress"
            ctx.edge(cb_node, hook_node, edge_kind, scope, "EXTRACTED", rel, line, priority=int(prio) if prio else 10, via=fn)

        for m in _WP_HOOK_DISPATCH.finditer(text):
            fn, hook = m.groups()
            line = _line_of(text, m.start())
            hook_node = ctx.node(f"wp:hook:{hook}", "wp_hook", hook)
            scope = "woocommerce" if hook.startswith("woocommerce_") else "wordpress"
            ctx.edge(file_node, hook_node, "dispatches", scope, "EXTRACTED", rel, line, via=fn)

        for m in _WP_SHORTCODE.finditer(text):
            tag, str_cb, cls_expr, method_cb = m.groups()
            line = _line_of(text, m.start())
            cb_name = str_cb or f"{(cls_expr or '').strip()}::{method_cb}"
            sc_node = ctx.node(f"wp:shortcode:{tag}", "wp_shortcode", f"[{tag}]", rel, line)
            cb_node = ctx.node(f"wp:callback:{rel}::{cb_name}", "wp_callback", cb_name, rel, line)
            ctx.edge(sc_node, cb_node, "routes_to", "wordpress", "EXTRACTED", rel, line, via="add_shortcode")

        for m in _WP_REST.finditer(text):
            ns, route = m.group(1).strip("/"), m.group(2).strip()
            full_path = f"/wp-json/{ns}/{route.lstrip('/')}"
            line = _line_of(text, m.start())
            rnode = ctx.node(f"wp:rest:{full_path}", "wp_rest_route", full_path, rel, line)
            ctx.edge(rnode, file_node, "routes_to", "rest", "EXTRACTED", rel, line, via="register_rest_route")
            ctx.facts.append({
                "fact_id": "fact_fw_" + _sha(f"wp_rest:{full_path}:{rel}:{line}")[:18],
                "fact_type": "endpoint",
                "subject_key": f"REST {full_path}",
                "predicate": "handled_by",
                "object_value": {"method": "REST", "path": full_path, "handler": rel, "framework": "wordpress"},
                "evidence_unit_id": None,
                "evidence_span": ctx.span(rel, line),
                "confidence_tag": "EXTRACTED",
                "scope": "rest",
            })


def extract_laravel_blade(ctx: WiringContext) -> None:
    """Extract Laravel Blade template inheritance (`@extends`), includes (`@include`), and components (`@component`, `<x-*>`)."""
    for rel in ctx.files:
        if not rel.endswith(".blade.php"):
            continue
        text = _read(ctx, rel)
        src_node = ctx.node(f"laravel:blade:{rel}", "laravel_blade", rel, rel, 1)
        for m in _BLADE_DIRECTIVE.finditer(text):
            directive, view_name = m.group(1), m.group(2).strip()
            line = _line_of(text, m.start())
            dst_node = ctx.node(f"laravel:blade_view:{view_name}", "laravel_blade", view_name)
            edge_kind = "extends_template" if directive == "extends" else "renders"
            ctx.edge(src_node, dst_node, edge_kind, "web", "EXTRACTED", rel, line, directive=f"@{directive}")
        for m in _BLADE_X_COMP.finditer(text):
            comp = m.group(1).strip()
            line = _line_of(text, m.start())
            dst_node = ctx.node(f"laravel:blade_component:{comp}", "laravel_blade_component", f"x-{comp}")
            ctx.edge(src_node, dst_node, "renders", "web", "EXTRACTED", rel, line, directive=f"<x-{comp}>")
