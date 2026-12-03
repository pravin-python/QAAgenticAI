from __future__ import annotations

"""
Magento 2 storefront and admin wiring: layout XML, .phtml templates, x-magento-init, RequireJS
config and mixins, AMD dependencies, Knockout templates, UI components and LESS imports.

Hyva-based themes do not use RequireJS, Knockout or LESS, so those extractors skip any file
inside a Hyva theme directory. Layout XML, blocks, view models and templates are still read.
"""

import html
import json
import re
from typing import Any, Dict, List, Optional, Set, Tuple

from src.ingestion import php_analyzer
from src.ingestion.wiring_common import (
    AREAS,
    XSI_TYPE,
    WiringContext,
    elements,
    local,
    parse_xml,
)

LAYOUT_RE = re.compile(r"(?:^|/)view/(?P<area>[a-z_]+)/layout/(?:override/(?:base|theme)/[^/]+/[^/]+/)?(?P<handle>[^/]+)\.xml$")
THEME_LAYOUT_RE = re.compile(r"^(?P<mod>[A-Za-z0-9]+_[A-Za-z0-9]+)/layout/(?:override/(?:base|theme)/[^/]+/[^/]+/)?(?P<handle>[^/]+)\.xml$")
MODULE_TEMPLATE_RE = re.compile(r"(?:^|/)view/(?P<area>[a-z_]+)/templates/(?P<tail>.+\.phtml)$")
THEME_TEMPLATE_RE = re.compile(r"^(?P<mod>[A-Za-z0-9]+_[A-Za-z0-9]+)/templates/(?P<tail>.+\.phtml)$")
MODULE_WEB_RE = re.compile(r"(?:^|/)view/(?P<area>[a-z_]+)/web/(?P<kind>js|template)/(?P<tail>.+)$")
THEME_WEB_RE = re.compile(r"^(?P<mod>[A-Za-z0-9]+_[A-Za-z0-9]+)/web/(?P<kind>js|template)/(?P<tail>.+)$")
MAGE_INIT_SCRIPT = re.compile(r"<script\b[^>]*type=[\"']text/x-magento-init[\"'][^>]*>(.*?)</script>", re.DOTALL | re.IGNORECASE)
DATA_MAGE_INIT = re.compile(r"data-mage-init\s*=\s*(['\"])(.*?)\1", re.DOTALL)
INLINE_REQUIRE = re.compile(r"\brequire\(\s*\[([^\]]*)\]")
MODULE_ID_KEY = re.compile(r"[\"']([A-Za-z0-9]+_[A-Za-z0-9]+/[^\"']+|[a-z][\w\-]*(?:/[\w\-.]+)+)[\"']\s*:")
STRING = re.compile(r"[\"']([^\"']+)[\"']")


def _line_at(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _read(ctx: WiringContext, rel: str) -> Optional[str]:
    try:
        return (ctx.repo_dir / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _theme_of(ctx: WiringContext, rel: str) -> Optional[Tuple[str, str, str]]:
    """(theme dir, area, remainder inside the theme) when `rel` lies in a theme directory."""
    for theme_dir, area in sorted(ctx.themes, key=lambda t: -len(t[0])):
        if theme_dir != "." and rel.startswith(theme_dir + "/"):
            return theme_dir, area, rel[len(theme_dir) + 1 :]
    return None


def ko_id(path: str) -> Optional[str]:
    """
    Knockout template id from a component's `template` value, following Magento's loader:
    'Vendor_Module/product/list' -> 'Vendor_Module/template/product/list.html'.
    """
    p = (path or "").strip()
    if not p or "://" in p:
        return None
    if p.startswith("text!"):
        p = p[5:]
    parts = [x for x in p.split("/") if x]
    if len(parts) < 2:
        return None
    if parts[0] == "ui" and parts[1] == "template":
        tail = "/".join(parts[2:])
        return f"Magento_Ui/templates/{tail}" + ("" if tail.endswith(".html") else ".html")
    rest = parts[1:]
    if rest[0] != "template":
        rest = ["template"] + rest
    tail = "/".join([parts[0]] + rest)
    return tail if tail.endswith(".html") else tail + ".html"


def _js_node(ctx: WiringContext, js_id: str) -> str:
    first = js_id.split("/", 1)[0]
    kind = "js_module" if first in ctx.modules else "js_external"
    return ctx.node(f"js:{js_id}", kind, js_id)


def _ko_node(ctx: WiringContext, kid: str) -> str:
    return ctx.node(f"ko:{kid}", "ko_template", kid)


# ----------------------------------------------------------------------
# Layout XML
# ----------------------------------------------------------------------
def _layout_info(ctx: WiringContext, rel: str) -> Optional[Tuple[str, str, str]]:
    """(area, handle, owner) for a layout file inside a module or a theme."""
    theme = _theme_of(ctx, rel)
    if theme:
        _dir, area, rest = theme
        m = THEME_LAYOUT_RE.match(rest)
        return (area, m.group("handle"), m.group("mod")) if m else None
    m = LAYOUT_RE.search(rel)
    if m and m.group("area") in AREAS:
        return m.group("area"), m.group("handle"), ctx.module_for_path(rel) or "?"
    return None


def extract_layouts(ctx: WiringContext, template_blocks: Dict[str, List[Tuple[str, Optional[str]]]]) -> None:
    for rel in [f for f in ctx.files if f.endswith(".xml") and "/layout/" in f]:
        info = _layout_info(ctx, rel)
        if info is None:
            continue
        area, handle, owner = info
        root = parse_xml(ctx.repo_dir / rel)
        if root is None:
            ctx.note("xml_parse_error", rel, 1, "layout XML could not be parsed")
            continue
        handle_id = ctx.node(f"mg:handle:{area}:{handle}", "mg_layout_handle", f"{area}:{handle}")
        skip_js = ctx.in_hyva_dir(rel)
        _walk_layout(ctx, root, handle_id, None, area, handle, rel, skip_js, template_blocks)


def _walk_layout(
    ctx: WiringContext, el: Any, handle_id: str, parent_block: Optional[str], area: str, handle: str,
    rel: str, skip_js: bool, template_blocks: Dict[str, List[Tuple[str, Optional[str]]]],
) -> None:
    for child in elements(el):
        tag = local(child)
        line = getattr(child, "sourceline", 1)
        block_id = parent_block
        if tag == "update" and child.get("handle"):
            target = ctx.node(f"mg:handle:{area}:{child.get('handle')}", "mg_layout_handle", f"{area}:{child.get('handle')}")
            ctx.edge(handle_id, target, "includes_handle", area, "EXTRACTED", rel, line)
        elif tag in {"block", "container", "referenceBlock", "referenceContainer"} and child.get("name"):
            name = child.get("name")
            block_id = f"mg:block:{area}:{name}"
            declaring = tag in {"block", "container"}
            ctx.node(block_id, "mg_block", name, rel if declaring else None, line if declaring else None, container=(tag in {"container", "referenceContainer"}) or None)
            ctx.edge(handle_id, block_id, "declares_block" if declaring else "references_block", area, "EXTRACTED", rel, line,
                     remove=True if child.get("remove") == "true" else None, display=child.get("display"))
            klass = child.get("class")
            if tag == "block" and klass:
                ctx.edge(block_id, ctx.ensure_class(klass.lstrip("\\")), "block_class", area, "EXTRACTED", rel, line)
                ctx.node(block_id, "mg_block", name, block_class=klass.lstrip("\\"))
            template = child.get("template")
            if template:
                tpl_id = ctx.node(f"mg:tpl:{template}", "mg_template", template)
                ctx.edge(block_id, tpl_id, "uses_template", area, "EXTRACTED", rel, line, handle=handle, override=(not declaring) or None)
                template_blocks.setdefault(template, []).append((area, klass.lstrip("\\") if klass else None))
        elif tag == "move" and child.get("element") and child.get("destination"):
            src = ctx.node(f"mg:block:{area}:{child.get('element')}", "mg_block", child.get("element"))
            dst = ctx.node(f"mg:block:{area}:{child.get('destination')}", "mg_block", child.get("destination"))
            ctx.edge(src, dst, "moves_to", area, "EXTRACTED", rel, line, handle=handle)
        elif tag == "uiComponent" and child.get("name"):
            ui = ctx.node(f"mg:ui:{child.get('name')}", "mg_ui_component", child.get("name"))
            ctx.edge(handle_id, ui, "declares_ui_component", area, "EXTRACTED", rel, line)
        elif tag == "argument" and parent_block:
            if child.get(XSI_TYPE) == "object" and (child.text or "").strip():
                ctx.edge(parent_block, ctx.ensure_class(child.text.strip().lstrip("\\")), "view_model", area, "EXTRACTED", rel, line, argument=child.get("name"))
            if child.get("name") == "jsLayout" and not skip_js:
                _walk_js_layout(ctx, child, parent_block, area, rel)
            continue
        _walk_layout(ctx, child, handle_id, block_id, area, handle, rel, skip_js, template_blocks)


def _walk_js_layout(ctx: WiringContext, arg: Any, block_id: str, area: str, rel: str) -> None:
    for item in arg.iter("item"):
        name, text = item.get("name"), (item.text or "").strip()
        line = getattr(item, "sourceline", 1)
        if name == "component" and text:
            ctx.edge(block_id, _js_node(ctx, text), "initializes_js", area, "EXTRACTED", rel, line, via="jsLayout")
        elif name == "template" and text:
            kid = ko_id(text)
            if kid:
                ctx.edge(block_id, _ko_node(ctx, kid), "renders_template", area, "EXTRACTED", rel, line, via="jsLayout")


# ----------------------------------------------------------------------
# UI component XML
# ----------------------------------------------------------------------
def extract_ui_components(ctx: WiringContext) -> None:
    for rel in [f for f in ctx.files if f.endswith(".xml") and "/ui_component/" in f]:
        m = re.search(r"(?:^|/)view/(?P<area>[a-z_]+)/ui_component/(?P<name>[^/]+)\.xml$", rel)
        if not m:
            continue
        area, name = m.group("area"), m.group("name")
        root = parse_xml(ctx.repo_dir / rel)
        if root is None:
            ctx.note("xml_parse_error", rel, 1, "ui_component XML could not be parsed")
            continue
        uid = ctx.node(f"mg:ui:{name}", "mg_ui_component", name, rel, 1)
        ctx.edge(uid, f"file:{rel}", "defined_in", area, "EXTRACTED", rel, 1)
        for el in root.iter():
            if not isinstance(el.tag, str):
                continue
            line = getattr(el, "sourceline", 1)
            if local(el) == "dataProvider" and el.get("class"):
                ctx.edge(uid, ctx.ensure_class(el.get("class").lstrip("\\")), "injects", area, "EXTRACTED", rel, line, via="dataProvider")
            comp = el.get("component")
            if comp and not ctx.in_hyva_dir(rel):
                ctx.edge(uid, _js_node(ctx, comp), "initializes_js", area, "EXTRACTED", rel, line)


# ----------------------------------------------------------------------
# Templates (.phtml)
# ----------------------------------------------------------------------
def _template_identity(ctx: WiringContext, rel: str) -> Optional[Tuple[str, str, str]]:
    """(template id, area, kind) for a .phtml file."""
    theme = _theme_of(ctx, rel)
    if theme:
        _dir, area, rest = theme
        m = THEME_TEMPLATE_RE.match(rest)
        return (f"{m.group('mod')}::{m.group('tail')}", area, "theme-override") if m else None
    m = MODULE_TEMPLATE_RE.search(rel)
    module = ctx.module_for_path(rel)
    if m and module:
        return f"{module}::{m.group('tail')}", m.group("area"), "module"
    return None


def extract_templates(ctx: WiringContext, template_blocks: Dict[str, List[Tuple[str, Optional[str]]]]) -> None:
    for rel in [f for f in ctx.files if f.endswith(".phtml")]:
        ident = _template_identity(ctx, rel)
        if ident is None:
            continue
        tpl_name, area, kind = ident
        tpl = ctx.node(f"mg:tpl:{tpl_name}", "mg_template", tpl_name, rel, 1)
        ctx.edge(tpl, f"file:{rel}", "defined_in", area, "EXTRACTED", rel, 1, placement=kind)
        text = _read(ctx, rel)
        if text is None:
            continue
        _template_php_calls(ctx, tpl, tpl_name, area, rel, text, template_blocks)
        if not ctx.in_hyva_dir(rel):
            _template_js_init(ctx, tpl, area, rel, text)
        else:
            _template_js_init(ctx, tpl, area, rel, text, hyva=True)

    # templates named by a layout but defined in no file we have
    for tpl_name in sorted(template_blocks):
        module = tpl_name.split("::", 1)[0]
        has_file = any(e["src"] == f"mg:tpl:{tpl_name}" and e["kind"] == "defined_in" for e in ctx.edges.values())
        if not has_file and module in ctx.modules:
            ctx.note("template_not_found", None, None, f"layout references template {tpl_name}, but no .phtml file for it was found in module {module}")


def _template_php_calls(
    ctx: WiringContext, tpl: str, tpl_name: str, area: str, rel: str, text: str,
    template_blocks: Dict[str, List[Tuple[str, Optional[str]]]],
) -> None:
    parsed = php_analyzer.template_calls(text)
    if parsed is None:
        return
    calls, docblock_types = parsed
    layout_classes = sorted({c for a, c in template_blocks.get(tpl_name, []) if c and (a == area or a == "base" or area == "base")})
    for var, method, line in calls:
        candidates: List[Tuple[str, str]] = []
        if var in docblock_types:
            candidates.append((docblock_types[var], "EXTRACTED"))
        elif var == "block":
            candidates += [(c, "INFERRED") for c in layout_classes]
        for klass, prov in candidates:
            declared = ctx.declaring_class(klass, method)
            if declared is None:
                continue
            ctx.edge(tpl, f"php:{declared}::{method}", "calls_block_method", area, prov, rel, line, block_class=klass, variable=var)


def _template_js_init(ctx: WiringContext, tpl: str, area: str, rel: str, text: str, hyva: bool = False) -> None:
    if hyva:
        return  # Hyva storefronts do not use RequireJS components
    for m in MAGE_INIT_SCRIPT.finditer(text):
        body, line = m.group(1), _line_at(text, m.start(1))
        ids, exact = _components_from_init(body, nested=True)
        for cid, selector in ids:
            ctx.edge(tpl, _js_node(ctx, cid), "initializes_js", area, "EXTRACTED" if exact else "INFERRED", rel, line, via="x-magento-init", selector=selector)
    for m in DATA_MAGE_INIT.finditer(text):
        body, line = html.unescape(m.group(2)), _line_at(text, m.start())
        ids, exact = _components_from_init(body, nested=False)
        for cid, selector in ids:
            ctx.edge(tpl, _js_node(ctx, cid), "initializes_js", area, "EXTRACTED" if exact else "INFERRED", rel, line, via="data-mage-init")
    for m in INLINE_REQUIRE.finditer(text):
        for dep in STRING.findall(m.group(1)):
            if "/" in dep:
                ctx.edge(tpl, _js_node(ctx, dep), "amd_requires", area, "INFERRED", rel, _line_at(text, m.start()), via="inline require()")


def _components_from_init(body: str, nested: bool) -> Tuple[List[Tuple[str, Optional[str]]], bool]:
    """(component ids, exact). `exact` is False when the JSON contained PHP and was read by pattern."""
    stripped = body.strip()
    if "<?" not in stripped:
        try:
            data = json.loads(stripped)
            found: List[Tuple[str, Optional[str]]] = []
            if nested and isinstance(data, dict):
                for selector, comps in data.items():
                    if isinstance(comps, dict):
                        found += [(c, selector) for c in comps]
            elif isinstance(data, dict):
                found = [(c, None) for c in data]
            return found, True
        except ValueError:
            pass
    return [(k, None) for k in dict.fromkeys(MODULE_ID_KEY.findall(stripped))], False


# ----------------------------------------------------------------------
# RequireJS config and JavaScript modules
# ----------------------------------------------------------------------
def _balanced(text: str, open_idx: int) -> Optional[str]:
    """Substring from the '{' at open_idx to its matching '}', skipping string literals."""
    depth, i, quote = 0, open_idx, None
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_idx : i + 1]
        i += 1
    return None


def _object_bodies(text: str, key: str) -> List[Tuple[int, str]]:
    out: List[Tuple[int, str]] = []
    for m in re.finditer(rf"\b{key}\s*:\s*\{{", text):
        body = _balanced(text, m.end() - 1)
        if body:
            out.append((m.end() - 1, body))
    return out


def extract_requirejs(ctx: WiringContext) -> None:
    for rel in [f for f in ctx.files if f.endswith("requirejs-config.js")]:
        if ctx.in_hyva_dir(rel):
            continue
        theme = _theme_of(ctx, rel)
        m = re.search(r"(?:^|/)view/(?P<area>[a-z_]+)/requirejs-config\.js$", rel)
        area = theme[1] if theme else (m.group("area") if m else "frontend")
        text = _read(ctx, rel)
        if text is None:
            continue
        for offset, body in _object_bodies(text, "mixins"):
            for target in re.finditer(r"[\"']([^\"']+)[\"']\s*:\s*\{", body):
                inner = _balanced(body, target.end() - 1) or ""
                for mixin, flag in re.findall(r"[\"']([^\"']+)[\"']\s*:\s*(true|false)", inner):
                    line = _line_at(text, offset + target.start())
                    ctx.edge(_js_node(ctx, mixin), _js_node(ctx, target.group(1)), "mixin_of", area, "EXTRACTED", rel, line, enabled=(flag == "true"))
        for key in ("map", "paths"):
            for offset, body in _object_bodies(text, key):
                scopes = [(None, body)]
                if key == "map":
                    scopes = [(s.group(1), _balanced(body, s.end() - 1) or "") for s in re.finditer(r"[\"']([^\"']+)[\"']\s*:\s*\{", body)]
                for scope, inner in scopes:
                    # keys are quoted ('Vendor_Module/js/x') or bare identifiers (acmeWidget)
                    for quoted, bare, target in re.findall(r"(?:[\"']([^\"']+)[\"']|([A-Za-z_$][\w$]*))\s*:\s*[\"']([^\"']+)[\"']", inner):
                        alias = quoted or bare
                        line = _line_at(text, offset)
                        ctx.edge(_js_node(ctx, alias), _js_node(ctx, target), "alias_of", area, "EXTRACTED", rel, line, via=key, requirejs_scope=scope)


def extract_js_modules(ctx: WiringContext) -> None:
    for rel in [f for f in ctx.files if "/web/" in f and (f.endswith(".js") or f.endswith(".html")) and not f.endswith(".min.js")]:
        if ctx.in_hyva_dir(rel):
            continue
        theme = _theme_of(ctx, rel)
        if theme:
            m = THEME_WEB_RE.match(theme[2])
            module, area = (m.group("mod"), theme[1]) if m else (None, theme[1])
        else:
            m = MODULE_WEB_RE.search(rel)
            module, area = ctx.module_for_path(rel), (m.group("area") if m else "frontend")
        if not m or not module:
            continue
        kind, tail = m.group("kind"), m.group("tail")
        if kind == "template" and rel.endswith(".html"):
            kid = f"{module}/template/{tail}"
            node = _ko_node(ctx, kid)
            ctx.node(node, "ko_template", kid, rel, 1)
            ctx.edge(node, f"file:{rel}", "defined_in", area, "EXTRACTED", rel, 1)
            continue
        if kind != "js" or not rel.endswith(".js"):
            continue
        js_id = f"{module}/js/{tail[:-3]}"
        node = _js_node(ctx, js_id)
        ctx.node(node, "js_module", js_id, rel, 1)
        ctx.edge(node, f"file:{rel}", "defined_in", area, "EXTRACTED", rel, 1)
        text = _read(ctx, rel)
        if text is None:
            continue
        dm = re.search(r"\bdefine\(\s*(?:[\"'][^\"']*[\"']\s*,\s*)?\[(.*?)\]", text, re.DOTALL)
        if dm:
            line = _line_at(text, dm.start())
            for dep in STRING.findall(dm.group(1)):
                if dep.startswith("text!"):
                    kid = ko_id(dep)
                    if kid:
                        ctx.edge(node, _ko_node(ctx, kid), "renders_template", area, "EXTRACTED", rel, line, via="text! dependency")
                elif dep not in {"jquery", "ko", "underscore", "mage/utils/wrapper"}:
                    ctx.edge(node, _js_node(ctx, dep), "amd_requires", area, "EXTRACTED", rel, line)
        for tm in re.finditer(r"\btemplate\s*:\s*[\"']([^\"']+)[\"']", text):
            kid = ko_id(tm.group(1))
            if kid:
                ctx.edge(node, _ko_node(ctx, kid), "renders_template", area, "INFERRED", rel, _line_at(text, tm.start()), via="component template property")


def extract_less(ctx: WiringContext) -> None:
    files = set(ctx.files)
    for rel in [f for f in ctx.files if f.endswith(".less")]:
        if ctx.in_hyva_dir(rel):
            continue
        text = _read(ctx, rel)
        if text is None:
            continue
        base = rel.rsplit("/", 1)[0] if "/" in rel else ""
        for m in re.finditer(r"@import\s+(?:\([^)]*\)\s*)?[\"']([^\"']+)[\"']\s*;", text):
            target = m.group(1)
            candidates = [target, target + ".less"]
            for cand in candidates:
                parts: List[str] = []
                for seg in (base.split("/") if base else []) + cand.split("/"):
                    if seg == "..":
                        if parts:
                            parts.pop()
                    elif seg not in {".", ""}:
                        parts.append(seg)
                resolved = "/".join(parts)
                if resolved in files and resolved != rel:
                    ctx.edge(f"file:{rel}", f"file:{resolved}", "imports_style", "frontend", "EXTRACTED", rel, _line_at(text, m.start()))
                    break


# ----------------------------------------------------------------------
# Resolution of JS and Knockout ids to files
# ----------------------------------------------------------------------
def resolve_ids_to_files(ctx: WiringContext) -> None:
    files = set(ctx.files)
    for node_id, node in list(ctx.nodes.items()):
        if node["node_kind"] not in {"js_module", "ko_template"}:
            continue
        ident = node_id.split(":", 1)[1]
        module, _, tail = ident.partition("/")
        info = ctx.modules.get(module)
        if info is None or not tail:
            continue
        sub = "js" if node["node_kind"] == "js_module" else "template"
        rest = tail[len(sub) + 1 :] if tail.startswith(sub + "/") else None
        if rest is None:
            continue
        ext = ".js" if sub == "js" else ""
        candidates: List[Tuple[str, str]] = []
        for area in ("frontend", "adminhtml", "base"):
            prefix = ("" if info.root == "." else info.root + "/") + f"view/{area}/web/{sub}/{rest}{ext}"
            candidates.append((prefix, area))
        for theme_dir, area in ctx.themes:
            candidates.append((f"{theme_dir}/{module}/web/{sub}/{rest}{ext}", area))
        for cand, area in candidates:
            if cand in files and not ctx.in_hyva_dir(cand):
                ctx.edge(node_id, f"file:{cand}", "defined_in", area, "EXTRACTED", cand, 1)


def resolve_templates_to_files(ctx: WiringContext) -> None:
    """Link each referenced template id to the module and theme files that provide it."""
    files = set(ctx.files)
    for node_id, node in list(ctx.nodes.items()):
        if node["node_kind"] != "mg_template" or "::" not in node_id:
            continue
        ident = node_id[len("mg:tpl:") :]
        module, tail = ident.split("::", 1)
        info = ctx.modules.get(module)
        candidates: List[Tuple[str, str, str]] = []
        if info:
            for area in ("frontend", "adminhtml", "base"):
                candidates.append((("" if info.root == "." else info.root + "/") + f"view/{area}/templates/{tail}", area, "module"))
        for theme_dir, area in ctx.themes:
            candidates.append((f"{theme_dir}/{module}/templates/{tail}", area, "theme-override"))
        for cand, area, kind in candidates:
            if cand in files:
                ctx.edge(node_id, f"file:{cand}", "defined_in", area, "EXTRACTED", cand, 1, placement=kind)


def extract_frontend(ctx: WiringContext) -> None:
    template_blocks: Dict[str, List[Tuple[str, Optional[str]]]] = {}
    extract_layouts(ctx, template_blocks)
    extract_ui_components(ctx)
    extract_templates(ctx, template_blocks)
    extract_requirejs(ctx)
    extract_js_modules(ctx)
    extract_less(ctx)
    resolve_templates_to_files(ctx)
    resolve_ids_to_files(ctx)
