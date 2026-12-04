from __future__ import annotations

"""
Deterministic extractor for Magento 2 / Adobe Commerce framework wiring that lives outside PHP
class bodies: di.xml, events.xml, routes.xml, webapi.xml, crontab.xml, acl.xml, queue consumers,
GraphQL resolvers, and the plugin/event/route resolution that follows from them.
Layout, templates, RequireJS and Knockout are handled in magento_frontend.py.

Rules come from Adobe's documentation and the magento/magento2 source (see
docs/architecture/archive/05_MAGENTO2_WIRING_EXTRACTOR.md). Everything here is static: it reports what
files declare, tags convention-based links as INFERRED, and never claims the effective runtime
configuration. No LLM is used.
"""

import hashlib
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from src.frameworks.detector import hyva_theme_dirs
from src.ingestion.php_analyzer import PhpClass, PhpFile
from src.ingestion.wiring_common import (
    AREAS,
    XSI_TYPE,
    ModuleInfo,
    WiringContext,
    area_of_etc,
    as_bool,
    elements,
    local,
    parse_xml,
)

PLUGIN_PREFIXES = ("before", "after", "around")
NOT_INTERCEPTABLE_METHODS = {"__construct", "__destruct"}
MODEL_EVENT_SUFFIXES = (
    "_load_before", "_load_after", "_save_before", "_save_after", "_save_commit_after",
    "_delete_before", "_delete_after", "_delete_commit_after", "_clear",
)
FRAMEWORK_DISPATCHED_PREFIXES = (
    "controller_action_predispatch", "controller_action_postdispatch", "layout_render_before",
    "layout_generate_blocks_after", "controller_front_send_response_before",
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def plugin_target_method(plugin_method: str) -> Optional[Tuple[str, str]]:
    """
    beforeGetName -> ("before", "getName"); around_construct -> ("around", "_construct").
    A name such as `afterwards` is not a plugin method: the character after the prefix must be
    upper case or an underscore.
    """
    for prefix in PLUGIN_PREFIXES:
        if plugin_method.startswith(prefix) and len(plugin_method) > len(prefix):
            rest = plugin_method[len(prefix):]
            if rest[0].isupper():
                return prefix, rest[0].lower() + rest[1:]
            if rest[0] == "_":
                return prefix, rest
    return None


# ----------------------------------------------------------------------
# Discovery
# ----------------------------------------------------------------------
def discover_modules(ctx: WiringContext) -> None:
    for rel in ctx.files:
        if not rel.endswith("etc/module.xml"):
            continue
        root = parse_xml(ctx.repo_dir / rel)
        if root is None:
            ctx.note("xml_parse_error", rel, 1, "module.xml could not be parsed")
            continue
        mod = next((e for e in elements(root) if local(e) == "module"), None)
        if mod is None or not mod.get("name"):
            continue
        sequence = []
        for seq in (e for e in elements(mod) if local(e) == "sequence"):
            sequence += [m.get("name") for m in elements(seq) if local(m) == "module" and m.get("name")]
        base = rel[: -len("etc/module.xml")].rstrip("/") or "."
        info = ModuleInfo(name=mod.get("name"), root=base, module_xml=rel, sequence=sequence)
        ctx.modules[info.name] = info
        ctx.node(f"mg:module:{info.name}", "mg_module", info.name, rel, getattr(mod, "sourceline", 1), root=base)
        for dep in sequence:
            ctx.node(f"mg:module:{dep}", "mg_module", dep)
            ctx.edge(
                f"mg:module:{info.name}", f"mg:module:{dep}", "depends_on", "global", "EXTRACTED",
                rel, getattr(mod, "sourceline", 1), via="module.xml sequence",
            )
    ctx.module_order = module_load_order(ctx.modules)
    _apply_config_php(ctx)
    for rel in ctx.files:
        if rel.endswith("theme.xml"):
            parts = rel.split("/")
            area = "frontend"
            if "design" in parts:
                idx = parts.index("design")
                if idx + 1 < len(parts) and parts[idx + 1] in AREAS:
                    area = parts[idx + 1]
            ctx.themes.append((rel[: -len("/theme.xml")] if "/" in rel else ".", area))


CONFIG_MODULE = re.compile(r"['\"]([A-Z][A-Za-z0-9]*_[A-Za-z0-9]+)['\"]\s*=>\s*([01])")


def parse_config_php(text: str) -> Dict[str, bool]:
    """`app/etc/config.php`: the 'modules' array lists every module with 1 (enabled) or 0 (disabled), in load order."""
    start = text.find("'modules'")
    if start == -1:
        start = text.find('"modules"')
    section = text[start:] if start != -1 else ""
    depth, end = 0, len(section)
    for i, ch in enumerate(section):
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0 and i > 0:
                end = i
                break
    return {m.group(1): m.group(2) == "1" for m in CONFIG_MODULE.finditer(section[:end])}


def _apply_config_php(ctx: WiringContext) -> None:
    """When the repository holds app/etc/config.php it is the authority: its module list is the real load order and
    a module set to 0 is disabled, so none of its declarations take part in the effective wiring."""
    rel = next((f for f in ctx.files if f == "app/etc/config.php" or f.endswith("/app/etc/config.php")), None)
    if not rel:
        return
    try:
        enabled = parse_config_php((ctx.repo_dir / rel).read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return
    if not enabled:
        return
    ctx.config_modules = enabled
    ctx.disabled_modules = {m for m, on in enabled.items() if not on}
    listed = [m for m in enabled if m in ctx.modules]
    rest = [m for m in ctx.module_order if m not in enabled]
    ctx.module_order = listed + rest  # modules missing from config.php keep the approximated order, after the listed ones
    if ctx.disabled_modules:  # every extractor reads ctx.files, so a disabled module's files simply do not take part
        ctx.files = [f for f in ctx.files if ctx.module_for_path(f) not in ctx.disabled_modules or f.endswith("etc/module.xml")]
    for name, info in ctx.modules.items():
        node = ctx.nodes.get(f"mg:module:{name}")
        if node is not None:
            node["properties"]["enabled"] = enabled.get(name, None)
            node["properties"]["load_index"] = ctx.module_order.index(name) if name in ctx.module_order else None
        if name in ctx.disabled_modules:
            ctx.note("module_disabled", rel, 1, f"{name} is disabled in config.php; its di.xml, events.xml, routes and layout are ignored")
        elif name not in enabled:
            ctx.note("module_not_in_config_php", rel, 1, f"{name} exists in the repository but is not listed in config.php (run setup:upgrade); its order is approximated")


def module_load_order(modules: Dict[str, ModuleInfo]) -> List[str]:
    """
    Approximates Magento's module order: Magento_* first, then alphabetical, then every module
    after the modules in its <sequence>. Only the modules present in the repository are ordered.
    """
    names = sorted(modules, key=lambda n: (0 if n.startswith("Magento_") else 1, n))
    ordered: List[str] = []
    visiting: Set[str] = set()

    def visit(name: str) -> None:
        if name in ordered or name in visiting:
            return
        visiting.add(name)
        for dep in modules[name].sequence:
            if dep in modules:
                visit(dep)
        visiting.discard(name)
        ordered.append(name)

    for n in names:
        visit(n)
    return ordered


def _module_index(ctx: WiringContext, rel: str) -> int:
    name = ctx.module_for_path(rel)
    return ctx.module_order.index(name) if name in ctx.module_order else len(ctx.module_order)


def _files(ctx: WiringContext, suffix: str) -> List[str]:
    """Files ending in `suffix`, ordered by module load order so later declarations win. Files of disabled modules are left out."""
    return sorted(
        (f for f in ctx.files if f.endswith(suffix) and ctx.module_for_path(f) not in ctx.disabled_modules),
        key=lambda f: (_module_index(ctx, f), f),
    )


# ----------------------------------------------------------------------
# di.xml
# ----------------------------------------------------------------------
def _collect_vtypes(ctx: WiringContext) -> None:
    for rel in [f for f in _files(ctx, "di.xml") if f == "di.xml" or f.endswith("/di.xml")]:
        root = parse_xml(ctx.repo_dir / rel)
        if root is None:
            continue
        for vt in root.iter("virtualType"):
            if vt.get("name") and vt.get("type"):
                ctx.vtypes[vt.get("name")] = vt.get("type").lstrip("\\")


def extract_di(ctx: WiringContext) -> None:
    _collect_vtypes(ctx)
    plugins: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    preferences: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}

    for rel in _files(ctx, "etc/di.xml") + _files(ctx, "etc/frontend/di.xml") + _files(ctx, "etc/adminhtml/di.xml") \
            + _files(ctx, "etc/graphql/di.xml") + _files(ctx, "etc/webapi_rest/di.xml") \
            + _files(ctx, "etc/webapi_soap/di.xml") + _files(ctx, "etc/crontab/di.xml"):
        root = parse_xml(ctx.repo_dir / rel)
        if root is None:
            ctx.note("xml_parse_error", rel, 1, "di.xml could not be parsed")
            continue
        area = area_of_etc(rel)
        module = ctx.module_for_path(rel)

        for el in elements(root):
            tag = local(el)
            line = getattr(el, "sourceline", 1)
            if tag == "preference" and el.get("for") and el.get("type"):
                preferences.setdefault((area, el.get("for").lstrip("\\")), []).append(
                    {"type": el.get("type").lstrip("\\"), "path": rel, "line": line, "module": module}
                )
            elif tag in {"type", "virtualType"} and el.get("name"):
                owner_name = el.get("name").lstrip("\\")
                if tag == "virtualType":
                    ctx.node(f"mg:vtype:{owner_name}", "mg_virtual_type", owner_name, rel, line, base=el.get("type"))
                    if el.get("type"):
                        base = ctx.ensure_class(el.get("type"))
                        ctx.edge(f"mg:vtype:{owner_name}", base, "virtual_of", area, "EXTRACTED", rel, line, module=module)
                owner = ctx.ensure_ref(owner_name)
                for child in elements(el):
                    ctag = local(child)
                    if ctag == "plugin" and child.get("name"):
                        key = (area, owner_name, child.get("name"))
                        decl = plugins.setdefault(
                            key,
                            {"area": area, "target": owner_name, "name": child.get("name"), "class": None, "sortOrder": None,
                             "disabled": None, "decls": [], "module": module},
                        )
                        if child.get("type"):
                            decl["class"] = child.get("type").lstrip("\\")
                        if child.get("sortOrder") is not None:
                            decl["sortOrder"] = child.get("sortOrder")
                        if child.get("disabled") is not None:
                            decl["disabled"] = as_bool(child.get("disabled"))
                        decl["decls"].append({"path": rel, "line": getattr(child, "sourceline", line), "module": module})
                    elif ctag == "arguments":
                        _extract_arguments(ctx, child, owner, area, rel, module)

    _emit_preferences(ctx, preferences)
    _emit_plugins(ctx, plugins)


def _extract_arguments(ctx: WiringContext, args_el: Any, owner: str, area: str, rel: str, module: Optional[str]) -> None:
    for arg in elements(args_el):
        if local(arg) != "argument":
            continue
        arg_name = arg.get("name")
        _walk_argument(ctx, arg, arg_name, arg_name, owner, area, rel, module)


def _walk_argument(
    ctx: WiringContext, el: Any, argument: Optional[str], path: Optional[str],
    owner: str, area: str, rel: str, module: Optional[str],
) -> None:
    kind = el.get(XSI_TYPE)
    line = getattr(el, "sourceline", 1)
    if kind == "object" and (el.text or "").strip():
        target = ctx.ensure_ref(el.text.strip())
        ctx.edge(owner, target, "injects", area, "EXTRACTED", rel, line, argument=argument, item_path=path, via="di.xml", module=module)
    for child in elements(el):
        if local(child) == "item":
            _walk_argument(ctx, child, argument, f"{path}/{child.get('name')}", owner, area, rel, module)


def _emit_preferences(ctx: WiringContext, preferences: Dict[Tuple[str, str], List[Dict[str, Any]]]) -> None:
    for (area, iface), decls in sorted(preferences.items()):
        distinct = list(dict.fromkeys(d["type"] for d in decls))
        winner = decls[-1]["type"]  # later in module load order wins (assumption, not documented by Adobe)
        for typ in distinct:
            first = next(d for d in decls if d["type"] == typ)
            ctx.edge(
                ctx.ensure_ref(iface), ctx.ensure_ref(typ), "prefers", area, "EXTRACTED", first["path"], first["line"],
                module=first["module"], effective_guess=(typ == winner), conflict=len(distinct) > 1,
            )
        if len(distinct) > 1:
            ctx.note(
                "preference_conflict", decls[-1]["path"], decls[-1]["line"],
                f"{iface} has {len(distinct)} different preferences in area {area}: {', '.join(distinct)}. "
                f"Assuming the module loaded last wins ({winner}); Adobe's documentation does not state the rule.",
            )
    _resolve_preference_chains(ctx, preferences)


def _resolve_preference_chains(ctx: WiringContext, preferences: Dict[Tuple[str, str], List[Dict[str, Any]]]) -> None:
    """A preference target can itself have a preference (A -> B, B -> C). The effective class is the end of the chain.
    An area's preference overrides the global one for that area; otherwise the global one applies. Cycles are reported."""
    winners: Dict[Tuple[str, str], Dict[str, Any]] = {key: decls[-1] for key, decls in preferences.items()}
    areas = sorted({area for area, _ in winners})
    for area in areas:
        scoped = {iface: d for (a, iface), d in winners.items() if a == area}
        merged = {iface: d for (a, iface), d in winners.items() if a == "global"}
        merged.update(scoped)  # the area wins over global for the same interface
        for iface in sorted(scoped):
            chain, cur = [iface], scoped[iface]["type"]
            seen = {iface}
            while True:
                chain.append(cur)
                nxt = merged.get(cur)
                if nxt is None or nxt["type"] == cur:
                    break
                if nxt["type"] in seen:
                    ctx.note("preference_cycle", scoped[iface]["path"], scoped[iface]["line"], f"Preference chain in area {area} loops: {' -> '.join(chain + [nxt['type']])}")
                    break
                seen.add(cur)
                cur = nxt["type"]
            if len(chain) > 2:
                d = scoped[iface]
                ctx.edge(ctx.ensure_ref(iface), ctx.ensure_ref(chain[-1]), "resolves_to", area, "INFERRED", d["path"], d["line"],
                         chain=chain, via="preference chain", module=d["module"])


def _emit_plugins(ctx: WiringContext, plugins: Dict[Tuple[str, str, str], Dict[str, Any]]) -> None:
    for (area, target, name), decl in sorted(plugins.items()):
        first = decl["decls"][0]
        plugin_class = decl["class"]
        if not plugin_class and area != "global":
            # An area di.xml may only adjust a plugin declared globally (typically disabled="true").
            base = plugins.get(("global", target, name))
            if base and base["class"]:
                plugin_class = base["class"]
                if decl["sortOrder"] is None:
                    decl = {**decl, "sortOrder": base["sortOrder"]}
        if not plugin_class:
            ctx.note("plugin_without_class", first["path"], first["line"], f"plugin '{name}' on {target} has no type in any di.xml (may be added elsewhere)")
            continue
        disabled = bool(decl["disabled"])
        base_props = {
            "plugin": name, "sortOrder": decl["sortOrder"], "disabled": disabled,
            "module": first["module"], "declared_by": [d["module"] for d in decl["decls"]],
        }
        target_ref = ctx.ensure_ref(target)
        plugin_ref = ctx.ensure_ref(plugin_class)
        ctx.edge(plugin_ref, target_ref, "plugin_of", area, "EXTRACTED", first["path"], first["line"], **base_props)

        # virtual-type plugin classes resolve to their base class for method pairing
        resolved_class = ctx.vtypes.get(plugin_class, plugin_class)
        cls = ctx.php_model.get(resolved_class)
        if cls is None:
            continue
        paired = 0
        for m in cls.methods:
            parsed = plugin_target_method(m.name)
            if parsed is None or m.visibility != "public" or m.is_static:
                continue
            prefix, target_method = parsed
            paired += 1
            _pair_plugin_method(ctx, area, target, cls, m.name, prefix, target_method, decl, base_props, first)
        if paired == 0:
            ctx.note(
                "plugin_has_no_interceptor_methods", first["path"], first["line"],
                f"plugin class {resolved_class} declared on {target} has no public before*/after*/around* method",
            )


def _pair_plugin_method(
    ctx: WiringContext, area: str, target: str, plugin_cls: PhpClass, plugin_method: str,
    prefix: str, target_method: str, decl: Dict[str, Any], base_props: Dict[str, Any], first: Dict[str, Any],
) -> None:
    if target in ctx.vtypes:
        ctx.note("plugin_on_virtual_type", first["path"], first["line"], f"plugin on virtual type {target} cannot be intercepted")
        return
    target_cls = ctx.php_model.get(target)
    reason = _uninterceptable(target_cls, target_method)
    if reason:
        ctx.note(
            "plugin_on_uninterceptable", first["path"], first["line"],
            f"{plugin_cls.fqcn}::{plugin_method} targets {target}::{target_method}, which cannot be intercepted ({reason})",
        )
        return
    src = f"php:{plugin_cls.fqcn}::{plugin_method}"
    dst = ctx.ensure_method(target, target_method)
    ctx.edge(src, dst, f"plugin_{prefix}", area, "EXTRACTED", first["path"], first["line"], target_class=target, **base_props)
    # a plugin declared on an interface or parent class also applies to descendants that define the method
    for child in ctx.descendants(target):
        child_cls = ctx.php_model.get(child)
        if child_cls is None or _uninterceptable(child_cls, target_method) or not child_cls.method(target_method):
            continue
        ctx.edge(
            src, f"php:{child}::{target_method}", f"plugin_{prefix}", area, "INFERRED", first["path"], first["line"],
            target_class=child, inherited_from=target, **base_props,
        )


def _uninterceptable(cls: Optional[PhpClass], method: str) -> Optional[str]:
    if method in NOT_INTERCEPTABLE_METHODS:
        return f"{method} is never intercepted"
    if cls is None:
        return None
    if cls.is_final:
        return "final class"
    m = cls.method(method)
    if m is None:
        return None
    if m.is_final:
        return "final method"
    if m.is_static:
        return "static method"
    if m.visibility != "public":
        return f"{m.visibility} method"
    return None


# ----------------------------------------------------------------------
# events.xml
# ----------------------------------------------------------------------
def extract_events(ctx: WiringContext) -> Set[str]:
    observers: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for rel in _files(ctx, "etc/events.xml") + [f for area in sorted(AREAS) for f in _files(ctx, f"etc/{area}/events.xml")]:
        root = parse_xml(ctx.repo_dir / rel)
        if root is None:
            ctx.note("xml_parse_error", rel, 1, "events.xml could not be parsed")
            continue
        area = area_of_etc(rel)
        module = ctx.module_for_path(rel)
        for ev in elements(root):
            if local(ev) != "event" or not ev.get("name"):
                continue
            event = ev.get("name").lower()
            for ob in elements(ev):
                if local(ob) != "observer" or not ob.get("name"):
                    continue
                key = (area, event, ob.get("name"))
                d = observers.setdefault(key, {"instance": None, "disabled": None, "shared": None, "decls": [], "module": module})
                if ob.get("instance"):
                    d["instance"] = ob.get("instance").lstrip("\\")
                if ob.get("disabled") is not None:
                    d["disabled"] = as_bool(ob.get("disabled"))
                if ob.get("shared") is not None:
                    d["shared"] = as_bool(ob.get("shared"), True)
                d["decls"].append({"path": rel, "line": getattr(ob, "sourceline", 1), "module": module})

    observed_events: Set[str] = set()
    for (area, event, name), d in sorted(observers.items()):
        if not d["instance"]:
            continue
        first = d["decls"][0]
        event_id = ctx.node(
            f"mg:event:{event}", "mg_event", event, first["path"], first["line"],
            dispatched_by_framework=event.startswith(FRAMEWORK_DISPATCHED_PREFIXES) or None,
        )
        observed_events.add(event)
        obs_cls = ctx.php_model.get(d["instance"])
        if obs_cls is not None and not obs_cls.method("execute"):
            ctx.note("observer_without_execute", first["path"], first["line"], f"observer {d['instance']} for {event} has no execute() method")
        ctx.edge(
            ctx.ensure_class(d["instance"]), event_id, "observes", area, "EXTRACTED", first["path"], first["line"],
            observer=name, disabled=bool(d["disabled"]), shared=d["shared"], module=first["module"],
            declared_by=[x["module"] for x in d["decls"]],
        )
    return observed_events


def link_event_dispatches(ctx: WiringContext, observed_events: Set[str]) -> None:
    """Literal dispatch('x') calls always; model _eventPrefix patterns only for events somebody observes."""
    for cls in ctx.php_model.values():
        for m in cls.methods:
            for event, line in m.dispatches:
                name = event.lower()
                ctx.node(f"mg:event:{name}", "mg_event", name)
                ctx.edge(f"php:{cls.fqcn}::{m.name}", f"mg:event:{name}", "dispatches", "global", "EXTRACTED", cls.path, line, via="literal")
        if cls.event_prefix:
            for suffix in MODEL_EVENT_SUFFIXES:
                name = (cls.event_prefix + suffix).lower()
                if name in observed_events:
                    ctx.edge(
                        f"php:{cls.fqcn}", f"mg:event:{name}", "dispatches", "global", "INFERRED", cls.path, cls.line_start,
                        via="model _eventPrefix", pattern=f"{cls.event_prefix}{suffix}",
                    )


# ----------------------------------------------------------------------
# routes.xml and controllers
# ----------------------------------------------------------------------
def extract_routes(ctx: WiringContext, facts_sink: List[Dict[str, Any]]) -> None:
    for rel in _files(ctx, "etc/frontend/routes.xml") + _files(ctx, "etc/adminhtml/routes.xml"):
        root = parse_xml(ctx.repo_dir / rel)
        if root is None:
            ctx.note("xml_parse_error", rel, 1, "routes.xml could not be parsed")
            continue
        area = area_of_etc(rel)
        for router in elements(root):
            if local(router) != "router":
                continue
            for route in elements(router):
                if local(route) != "route" or not route.get("id"):
                    continue
                route_id, front = route.get("id"), route.get("frontName")
                line = getattr(route, "sourceline", 1)
                rid = ctx.node(f"mg:route:{area}:{route_id}", "mg_route", f"{area}:{route_id}", rel, line, front_name=front, router=router.get("id"))
                for mod in elements(route):
                    if local(mod) != "module" or not mod.get("name"):
                        continue
                    mname = mod.get("name")
                    ctx.node(f"mg:module:{mname}", "mg_module", mname)
                    ctx.edge(f"mg:module:{mname}", rid, "declares_route", area, "EXTRACTED", rel, getattr(mod, "sourceline", line),
                             front_name=front, before=mod.get("before"), after=mod.get("after"))
                    _link_controllers(ctx, mname, area, route_id, front, rid, facts_sink)


def _link_controllers(
    ctx: WiringContext, module: str, area: str, route_id: str, front: Optional[str], route_node: str,
    facts_sink: List[Dict[str, Any]],
) -> None:
    info = ctx.modules.get(module)
    if info is None:
        return
    base = ("" if info.root == "." else info.root + "/") + ("Controller/Adminhtml/" if area == "adminhtml" else "Controller/")
    for rel, php in sorted(ctx.php_files.items()):
        if not rel.startswith(base):
            continue
        if area == "frontend" and rel.startswith(base + "Adminhtml/"):
            continue
        parts = rel[len(base):-len(".php")].split("/")
        for cls in php.classes:
            if cls.kind != "class" or cls.is_abstract or not cls.method("execute"):
                continue
            controller = parts[0].lower()
            action = "_".join(p.lower() for p in parts[1:]) if len(parts) > 1 else ""
            if not action:
                continue
            url = f"/{front}/{controller}/{action.replace('_', '/')}" if front else None
            handle = f"{route_id}_{controller}_{action}".lower()
            cid = f"php:{cls.fqcn}"
            ctx.edge(route_node, cid, "routes_to", area, "INFERRED", rel, cls.line_start, rule="frontName/controller/action from the Controller/ directory", url=url, path_url=url)
            hid = ctx.node(f"mg:handle:{area}:{handle}", "mg_layout_handle", f"{area}:{handle}")
            ctx.edge(cid, hid, "uses_handle", area, "INFERRED", rel, cls.line_start, rule="routeId_controller_action")
            if cls.admin_resource:
                ctx.node(f"mg:acl:{cls.admin_resource}", "mg_acl_resource", cls.admin_resource)
                ctx.edge(cid, f"mg:acl:{cls.admin_resource}", "requires_acl", area, "EXTRACTED", rel, cls.line_start, via="ADMIN_RESOURCE")
            facts_sink.append(_fact(ctx, "endpoint", f"ANY {url or '(admin)/' + controller + '/' + action}", "handled_by",
                                    {"method": "ANY", "path": url, "handler": f"{cls.fqcn}::execute", "area": area, "route_id": route_id,
                                     "line": cls.line_start, "file": rel}, rel, cls.line_start, "INFERRED"))
            if cls.fqcn.endswith("Action"):
                ctx.note("controller_reserved_word_suffix", rel, cls.line_start,
                         f"{cls.fqcn} ends with 'Action'; Magento adds that suffix for reserved words, so the URL action may differ from '{action}'")


# ----------------------------------------------------------------------
# webapi.xml, crontab.xml, acl.xml, queues, GraphQL
# ----------------------------------------------------------------------
def extract_webapi(ctx: WiringContext, facts_sink: List[Dict[str, Any]]) -> None:
    for rel in _files(ctx, "etc/webapi.xml"):
        root = parse_xml(ctx.repo_dir / rel)
        if root is None:
            ctx.note("xml_parse_error", rel, 1, "webapi.xml could not be parsed")
            continue
        for route in elements(root):
            if local(route) != "route" or not route.get("url"):
                continue
            method = (route.get("method") or "GET").upper()
            url = route.get("url")
            line = getattr(route, "sourceline", 1)
            rid = ctx.node(f"mg:webapi:{method} {url}", "mg_webapi_route", f"{method} {url}", rel, line)
            service = next((e for e in elements(route) if local(e) == "service"), None)
            resources: List[str] = []
            for res_parent in (e for e in elements(route) if local(e) == "resources"):
                resources += [r.get("ref") for r in elements(res_parent) if local(r) == "resource" and r.get("ref")]
            if service is not None and service.get("class") and service.get("method"):
                target = ctx.ensure_method(service.get("class").lstrip("\\"), service.get("method"))
                ctx.edge(rid, target, "exposes", "global", "EXTRACTED", rel, getattr(service, "sourceline", line), resources=resources)
                facts_sink.append(_fact(ctx, "endpoint", f"{method} {url}", "handled_by",
                                        {"method": method, "path": url, "handler": f"{service.get('class').lstrip(chr(92))}::{service.get('method')}",
                                         "resources": resources, "line": line, "file": rel}, rel, line, "EXTRACTED"))
            for ref in resources:
                if ref in {"anonymous", "self"}:
                    continue
                ctx.node(f"mg:acl:{ref}", "mg_acl_resource", ref)
                ctx.edge(rid, f"mg:acl:{ref}", "requires_acl", "global", "EXTRACTED", rel, line)


def extract_cron_acl_queue(ctx: WiringContext) -> None:
    for rel in _files(ctx, "etc/crontab.xml"):
        root = parse_xml(ctx.repo_dir / rel)
        if root is None:
            continue
        for job in root.iter("job"):
            if not job.get("name") or not job.get("instance"):
                continue
            line = getattr(job, "sourceline", 1)
            schedule = next((e.text for e in elements(job) if local(e) == "schedule"), None)
            cid = ctx.node(f"mg:cron:{job.get('name')}", "mg_cron_job", job.get("name"), rel, line, schedule=(schedule or "").strip() or None)
            ctx.edge(cid, ctx.ensure_method(job.get("instance").lstrip("\\"), job.get("method") or "execute"), "runs", "crontab", "EXTRACTED", rel, line)

    for rel in _files(ctx, "etc/acl.xml"):
        root = parse_xml(ctx.repo_dir / rel)
        if root is None:
            continue
        def walk(el: Any, parent: Optional[str]) -> None:
            for child in elements(el):
                if local(child) == "resource" and child.get("id"):
                    nid = ctx.node(f"mg:acl:{child.get('id')}", "mg_acl_resource", child.get("id"), rel, getattr(child, "sourceline", 1), title=child.get("title"))
                    if parent:
                        ctx.edge(nid, f"mg:acl:{parent}", "child_of", "adminhtml", "EXTRACTED", rel, getattr(child, "sourceline", 1))
                    walk(child, child.get("id"))
                else:
                    walk(child, parent)
        walk(root, None)

    for rel in _files(ctx, "etc/queue_consumer.xml"):
        root = parse_xml(ctx.repo_dir / rel)
        if root is None:
            continue
        for consumer in root.iter("consumer"):
            handler = consumer.get("handler") or ""
            if "::" in handler and consumer.get("name"):
                klass, _, method = handler.partition("::")
                line = getattr(consumer, "sourceline", 1)
                qid = ctx.node(f"mg:queue:{consumer.get('name')}", "mg_queue_consumer", consumer.get("name"), rel, line, queue=consumer.get("queue"))
                ctx.edge(qid, ctx.ensure_method(klass.lstrip("\\"), method), "handles", "global", "EXTRACTED", rel, line)


def extract_data_layer(ctx: WiringContext) -> None:
    """indexer.xml, mview.xml, widget.xml and db_schema.xml: which class builds an index, which table change feeds it,
    which block renders a widget, and how tables reference each other."""
    for rel in _files(ctx, "etc/db_schema.xml"):
        root = parse_xml(ctx.repo_dir / rel)
        if root is None:
            continue
        for table in root.iter("table"):
            name = table.get("name")
            if not name:
                continue
            cols = [c.get("name") for c in elements(table) if local(c) == "column" and c.get("name")]
            tid = ctx.node(f"mg:table:{name}", "mg_db_table", name, rel, getattr(table, "sourceline", 1), columns=cols, engine=table.get("engine"), resource=table.get("resource"))
            for c in elements(table):
                if local(c) == "constraint" and c.get("{http://www.w3.org/2001/XMLSchema-instance}type") == "foreign" and c.get("referenceTable"):
                    line = getattr(c, "sourceline", 1)
                    ctx.node(f"mg:table:{c.get('referenceTable')}", "mg_db_table", c.get("referenceTable"))
                    ctx.edge(tid, f"mg:table:{c.get('referenceTable')}", "references", "global", "EXTRACTED", rel, line,
                             column=c.get("column"), referenceColumn=c.get("referenceColumn"), onDelete=c.get("onDelete"))

    for rel in _files(ctx, "etc/mview.xml"):
        root = parse_xml(ctx.repo_dir / rel)
        if root is None:
            continue
        for view in root.iter("view"):
            vid = view.get("id")
            if not vid:
                continue
            line = getattr(view, "sourceline", 1)
            vnode = ctx.node(f"mg:mview:{vid}", "mg_mview", vid, rel, line, group=view.get("group"))
            if view.get("class"):
                ctx.edge(vnode, ctx.ensure_class(view.get("class").lstrip("\\")), "implemented_by", "global", "EXTRACTED", rel, line)
            for sub in view.iter("table"):
                if sub.get("name"):
                    ctx.node(f"mg:table:{sub.get('name')}", "mg_db_table", sub.get("name"))
                    ctx.edge(vnode, f"mg:table:{sub.get('name')}", "subscribes_to", "global", "EXTRACTED", rel, getattr(sub, "sourceline", line),
                             entity_column=sub.get("entity_column"))

    for rel in _files(ctx, "etc/indexer.xml"):
        root = parse_xml(ctx.repo_dir / rel)
        if root is None:
            continue
        for ix in root.iter("indexer"):
            iid = ix.get("id")
            if not iid or ix.getparent() is not None and local(ix.getparent()) == "dependencies":
                continue
            line = getattr(ix, "sourceline", 1)
            inode = ctx.node(f"mg:indexer:{iid}", "mg_indexer", iid, rel, line, primary=ix.get("primary"))
            if ix.get("class"):
                ctx.edge(inode, ctx.ensure_class(ix.get("class").lstrip("\\")), "implemented_by", "global", "EXTRACTED", rel, line)
            if ix.get("view_id"):
                ctx.node(f"mg:mview:{ix.get('view_id')}", "mg_mview", ix.get("view_id"))
                ctx.edge(inode, f"mg:mview:{ix.get('view_id')}", "uses_view", "global", "EXTRACTED", rel, line)
            for dep in ix.iter("indexer"):
                if dep is not ix and dep.get("id"):
                    ctx.node(f"mg:indexer:{dep.get('id')}", "mg_indexer", dep.get("id"))
                    ctx.edge(inode, f"mg:indexer:{dep.get('id')}", "depends_on", "global", "EXTRACTED", rel, getattr(dep, "sourceline", line))

    for rel in _files(ctx, "etc/widget.xml"):
        root = parse_xml(ctx.repo_dir / rel)
        if root is None:
            continue
        for w in root.iter("widget"):
            if w.get("id") and w.get("class"):
                line = getattr(w, "sourceline", 1)
                wnode = ctx.node(f"mg:widget:{w.get('id')}", "mg_widget", w.get("id"), rel, line)
                ctx.edge(wnode, ctx.ensure_class(w.get("class").lstrip("\\")), "rendered_by", "adminhtml", "EXTRACTED", rel, line)


def extract_system_config(ctx: WiringContext) -> None:
    """Admin configuration and feature flags: `etc/adminhtml/system.xml` (section/group/field) and the defaults in `etc/config.xml`.
    Each field becomes a `mg_config_path` node named like the config path (`payment/stripe_payments/active`)."""
    defaults: Dict[str, Tuple[str, str, int]] = {}
    for rel in _files(ctx, "etc/config.xml"):
        root = parse_xml(ctx.repo_dir / rel)
        if root is None:
            continue
        for default in (e for e in elements(root) if local(e) == "default"):
            def walk(el: Any, path: List[str]) -> None:
                kids = list(elements(el))
                if not kids:
                    if path and (el.text or "").strip() != "":
                        defaults["/".join(path)] = ((el.text or "").strip(), rel, getattr(el, "sourceline", 1))
                    return
                for k in kids:
                    walk(k, path + [local(k)])
            for child in elements(default):
                walk(child, [local(child)])
    for rel in _files(ctx, "etc/adminhtml/system.xml"):
        root = parse_xml(ctx.repo_dir / rel)
        if root is None:
            ctx.note("xml_parse_error", rel, 1, "system.xml could not be parsed")
            continue
        module = ctx.module_for_path(rel)
        for section in root.iter("section"):
            sid = section.get("id")
            if not sid:
                continue
            for group in (g for g in elements(section) if local(g) == "group"):
                gid = group.get("id")
                if not gid:
                    continue
                for fld in (f for f in elements(group) if local(f) == "field"):
                    fid = fld.get("id")
                    if not fid:
                        continue
                    path = f"{sid}/{gid}/{fid}"
                    line = getattr(fld, "sourceline", 1)
                    label = next((c.text for c in elements(fld) if local(c) == "label"), None)
                    source_model = next((c.text for c in elements(fld) if local(c) == "source_model"), None)
                    default = defaults.get(path)
                    nid = ctx.node(f"mg:config:{path}", "mg_config_path", path, rel, line, label=(label or "").strip() or None, field_type=fld.get("type"),
                                   source_model=(source_model or "").strip() or None, module=module, default=default[0] if default else None,
                                   default_declared_in=ctx.span(default[1], default[2]) if default else None, area="adminhtml",
                                   scopes=[s for s in ("showInDefault", "showInWebsite", "showInStore") if fld.get(s) == "1"])
                    if module:
                        ctx.node(f"mg:module:{module}", "mg_module", module)
                        ctx.edge(f"mg:module:{module}", nid, "declares_config", "adminhtml", "EXTRACTED", rel, line, module=module)


GQL_FIELD = re.compile(r'^\s*(\w+)\s*(?:\([^)]*\))?\s*:\s*[^@]*@resolver\(\s*class\s*:\s*"([^"]+)"')
GQL_TYPE = re.compile(r"^\s*(?:type|extend\s+type)\s+(\w+)")


def extract_graphql(ctx: WiringContext) -> None:
    for rel in _files(ctx, "etc/schema.graphqls"):
        try:
            lines = (ctx.repo_dir / rel).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        current = "?"
        for idx, text in enumerate(lines, start=1):
            t = GQL_TYPE.match(text)
            if t:
                current = t.group(1)
            m = GQL_FIELD.match(text)
            if m:
                fid = ctx.node(f"mg:gql:{current}.{m.group(1)}", "mg_graphql_field", f"{current}.{m.group(1)}", rel, idx)
                ctx.edge(fid, ctx.ensure_class(m.group(2).replace("\\\\", "\\").lstrip("\\")), "resolves", "graphql", "EXTRACTED", rel, idx)


# ----------------------------------------------------------------------
# Facts and entry point
# ----------------------------------------------------------------------
def _fact(ctx: WiringContext, fact_type: str, subject: str, predicate: str, value: Dict[str, Any], path: str, line: int, tag: str) -> Dict[str, Any]:
    sig = f"{fact_type}:{subject}:{predicate}:{path}:{line}"
    return {
        "fact_id": f"fact_mg_{_sha(sig)[:18]}",
        "fact_type": fact_type,
        "subject_key": subject,
        "predicate": predicate,
        "object_value": value,
        "evidence_unit_id": None,
        "evidence_span": f"{path}:{line}@{ctx.commit_sha[:10]}",
        "confidence_tag": tag,
        "scope": "repo",
    }


def extract_magento_wiring(
    repo_dir: Path,
    commit_sha: str,
    php_model: Dict[str, PhpClass],
    php_files: Dict[str, PhpFile],
    hyva_dirs: Optional[List[str]] = None,
    vendor_files: Optional[List[str]] = None,
) -> WiringContext:
    """Run every Magento extractor and return the filled context (nodes, edges, facts, notes).

    `vendor_files` (Phase 5E) are the files of classified paid / free vendor plugins that deep indexing keeps; they take part like any module."""
    from src.ingestion import magento_frontend

    ctx = WiringContext(repo_dir, commit_sha, php_model, php_files, hyva_dirs if hyva_dirs is not None else hyva_theme_dirs(Path(repo_dir)))
    ctx.extra_files = list(vendor_files or [])
    ctx.scan_files()
    discover_modules(ctx)
    extract_di(ctx)
    observed = extract_events(ctx)
    link_event_dispatches(ctx, observed)
    extract_routes(ctx, ctx.facts)
    extract_webapi(ctx, ctx.facts)
    extract_cron_acl_queue(ctx)
    extract_data_layer(ctx)
    extract_system_config(ctx)
    extract_graphql(ctx)
    from src.ingestion import magento_mftf

    magento_mftf.extract_mftf(ctx)
    magento_frontend.extract_frontend(ctx)
    run_qa_signal_extractors(ctx)
    return ctx


def run_qa_signal_extractors(ctx: WiringContext) -> None:
    """Phase 5C: UI selectors / form constraints, ACL roles, DB schema and state machines. A failure never stops the ingest."""
    from src.ingestion import auth_guard_extractor, schema_extractor, ui_selector_extractor

    for label, fn in (
        ("UI selectors", lambda: ui_selector_extractor.extract_ui_selectors(ctx, {"magento2"})),
        ("ACL roles", lambda: auth_guard_extractor.extract_magento_roles(ctx)),
        ("schema", lambda: schema_extractor.extract_schema(ctx, {"magento2"})),
    ):
        try:
            fn()
        except Exception as exc:
            ctx.note("extractor_error", None, None, f"{label} extraction failed: {type(exc).__name__}: {exc}")
