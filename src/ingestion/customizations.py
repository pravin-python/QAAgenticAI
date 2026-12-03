from __future__ import annotations

"""
`customizations/` wiki pages: the framework wiring of a project (overrides, plugins, observers,
routes and templates, frontend modules, and likely problems), written as tables straight from
the graph edges. No LLM is involved, and every row carries the file:line@commit it came from.
The pages are navigation aids; answers still cite the raw XML / PHP / JS lines.
"""

import hashlib
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

MAX_ROWS = 400
PLUGIN_KINDS = {"plugin_before": "before", "plugin_after": "after", "plugin_around": "around"}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _cell(value: Any) -> str:
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\n", " ")


def _name(nodes: Dict[str, Dict[str, Any]], nid: str) -> str:
    node = nodes.get(nid)
    return node["name"] if node else nid.split(":", 1)[-1]


def _table(headers: List[str], rows: List[List[Any]]) -> List[str]:
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join(":---" for _ in headers) + " |"]
    for row in rows[:MAX_ROWS]:
        lines.append("| " + " | ".join(_cell(c) for c in row) + " |")
    if len(rows) > MAX_ROWS:
        lines.append(f"\n_Showing {MAX_ROWS} of {len(rows)} rows; use the `graph` tool for the rest._")
    return lines


def _props(edge: Dict[str, Any]) -> Dict[str, Any]:
    return edge.get("properties") or {}


def _page(page_id: str, project_id: str, snapshot_id: int, commit_sha: str, title: str, intro: str, body: List[str]) -> str:
    return (
        f"---\nid: {page_id}\nproject_id: {project_id}\nsnapshot_id: {snapshot_id}\ntype: customization\n"
        f"status: verified\ncommit: {commit_sha}\n---\n\n# {title}\n\n{intro}\n\n" + "\n".join(body) + "\n"
    )


def _by_kind(edges: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for e in edges:
        grouped[e["edge_kind"]].append(e)
    return grouped


def build_pages(
    project_id: str,
    snapshot_id: int,
    commit_sha: str,
    nodes: List[Dict[str, Any]],
    edges: List[Dict[str, Any]],
    notes: List[Dict[str, Any]],
) -> Dict[str, str]:
    """Relative path -> markdown for every customizations page that has content."""
    by_id = {n["node_id"]: n for n in nodes}
    kinds = _by_kind(edges)
    pages: Dict[str, str] = {}
    tag = lambda e: e.get("provenance_tag", "")  # noqa: E731

    # overrides: preferences and virtual types
    pref_rows = [
        [e["scope"], _name(by_id, e["src_node_id"]), _name(by_id, e["dst_node_id"]), _props(e).get("module"),
         "yes" if _props(e).get("effective_guess") else "no", "CONFLICT" if _props(e).get("conflict") else "", tag(e), e["evidence_span"]]
        for e in sorted(kinds.get("prefers", []), key=lambda x: (x["scope"], x["src_node_id"]))
    ]
    vt_rows = [
        [e["scope"], _name(by_id, e["src_node_id"]), _name(by_id, e["dst_node_id"]), _props(e).get("module"), tag(e), e["evidence_span"]]
        for e in sorted(kinds.get("virtual_of", []), key=lambda x: x["src_node_id"])
    ]
    if pref_rows or vt_rows:
        body = ["## Preferences", *(_table(["Area", "For", "Preferred type", "Module", "Wins (assumed)", "Conflict", "Tag", "Evidence"], pref_rows) if pref_rows else ["_None declared._"]),
                "", "## Virtual types", *(_table(["Area", "Virtual type", "Based on", "Module", "Tag", "Evidence"], vt_rows) if vt_rows else ["_None declared._"])]
        pages["customizations/overrides.md"] = _page(
            "cust-overrides", project_id, snapshot_id, commit_sha, "Overrides: preferences and virtual types [EXTRACTED]",
            "What each `di.xml` replaces. \"Wins (assumed)\" marks the declaration from the module loaded last; Adobe's documentation does not state this rule, so treat it as a guess.", body)

    # plugins
    plugin_rows: List[List[Any]] = []
    for kind, label in PLUGIN_KINDS.items():
        for e in kinds.get(kind, []):
            p = _props(e)
            plugin_rows.append([
                _name(by_id, e["dst_node_id"]), label, _name(by_id, e["src_node_id"]), p.get("plugin"), p.get("sortOrder"),
                "DISABLED" if p.get("disabled") else "", e["scope"], p.get("module"),
                f"inherited from {p['inherited_from']}" if p.get("inherited_from") else "", tag(e), e["evidence_span"],
            ])
    plugin_rows.sort(key=lambda r: (str(r[0]), str(r[6]), str(r[4] or "")))
    class_level = [
        [_name(by_id, e["dst_node_id"]), _name(by_id, e["src_node_id"]), _props(e).get("plugin"), _props(e).get("sortOrder"),
         "DISABLED" if _props(e).get("disabled") else "", e["scope"], e["evidence_span"]]
        for e in sorted(kinds.get("plugin_of", []), key=lambda x: (x["dst_node_id"], x["scope"]))
    ]
    if plugin_rows or class_level:
        body = ["## Intercepted methods", *(_table(["Target method", "Kind", "Plugin method", "Plugin name", "sortOrder", "State", "Area", "Module", "Note", "Tag", "Evidence"], plugin_rows) if plugin_rows else ["_No before/after/around pairs resolved._"]),
                "", "## Plugin declarations", *_table(["Target", "Plugin class", "Plugin name", "sortOrder", "State", "Area", "Evidence"], class_level)]
        pages["customizations/plugins.md"] = _page(
            "cust-plugins", project_id, snapshot_id, commit_sha, "Plugins (interceptors) [EXTRACTED / INFERRED]",
            "Declared in `di.xml` and paired by method name. A plugin on an interface or parent class also reaches implementations; those rows are `INFERRED`. Order of execution depends on `sortOrder` and module load order, which are not resolved here.", body)

    # observers
    obs_rows = [
        [_name(by_id, e["dst_node_id"]), _name(by_id, e["src_node_id"]), _props(e).get("observer"), e["scope"],
         "DISABLED" if _props(e).get("disabled") else "", _props(e).get("module"), e["evidence_span"]]
        for e in sorted(kinds.get("observes", []), key=lambda x: (x["dst_node_id"], x["scope"], x["src_node_id"]))
    ]
    disp_rows = [
        [_name(by_id, e["dst_node_id"]), _name(by_id, e["src_node_id"]), _props(e).get("via"), tag(e), e["evidence_span"]]
        for e in sorted(kinds.get("dispatches", []), key=lambda x: (x["dst_node_id"], x["src_node_id"]))
    ]
    if obs_rows or disp_rows:
        body = ["## Observers", *(_table(["Event", "Observer class", "Observer name", "Area", "State", "Module", "Evidence"], obs_rows) if obs_rows else ["_None._"]),
                "", "## Where events are dispatched", *(_table(["Event", "Dispatched by", "How", "Tag", "Evidence"], disp_rows) if disp_rows else ["_No dispatch sites found._"])]
        pages["customizations/observers.md"] = _page(
            "cust-observers", project_id, snapshot_id, commit_sha, "Observers and events [EXTRACTED / INFERRED]",
            "Event names are lower-cased the way Magento's event manager does. Events built at run time (model `_eventPrefix`, controller action names) are linked only when an observer for them exists, and are `INFERRED`.", body)

    # routes -> controller -> handle -> blocks -> templates -> JS
    route_rows: List[List[Any]] = []
    handles_of: Dict[str, List[str]] = defaultdict(list)
    for e in kinds.get("uses_handle", []):
        handles_of[e["src_node_id"]].append(e["dst_node_id"])
    blocks_of: Dict[str, List[str]] = defaultdict(list)
    for e in kinds.get("declares_block", []):
        blocks_of[e["src_node_id"]].append(e["dst_node_id"])
    templates_of: Dict[str, List[str]] = defaultdict(list)
    for e in kinds.get("uses_template", []):
        templates_of[e["src_node_id"]].append(e["dst_node_id"])
    js_of: Dict[str, List[str]] = defaultdict(list)
    for e in kinds.get("initializes_js", []):
        js_of[e["src_node_id"]].append(e["dst_node_id"])
    for e in sorted(kinds.get("routes_to", []), key=lambda x: (x["scope"], x["src_node_id"], x["dst_node_id"])):
        controller = e["dst_node_id"]
        url = _props(e).get("url") or "(admin URL)"
        for handle in handles_of.get(controller, []) or [None]:
            for block in blocks_of.get(handle, []) or [None]:
                for tpl in templates_of.get(block, []) or [None]:
                    route_rows.append([
                        e["scope"], url, _name(by_id, controller), _name(by_id, handle) if handle else "", _name(by_id, block) if block else "",
                        _name(by_id, tpl) if tpl else "", ", ".join(_name(by_id, j) for j in js_of.get(tpl, [])[:3]) if tpl else "", e["evidence_span"],
                    ])
    if route_rows:
        pages["customizations/routes_and_layout.md"] = _page(
            "cust-routes", project_id, snapshot_id, commit_sha, "Routes, layout and templates [EXTRACTED / INFERRED]",
            "URL to controller follows Magento's `frontName/controller/action` convention (`INFERRED`); handle names are `routeId_controller_action`. Layout, block and template links are read from layout XML. The evidence column is the route declaration.",
            _table(["Area", "URL", "Controller", "Layout handle", "Block", "Template", "JS initialised", "Evidence"], route_rows))

    # frontend
    mixin_rows = [
        [e["scope"], _name(by_id, e["src_node_id"]), _name(by_id, e["dst_node_id"]), "enabled" if _props(e).get("enabled", True) else "disabled", e["evidence_span"]]
        for e in sorted(kinds.get("mixin_of", []), key=lambda x: (x["dst_node_id"], x["src_node_id"]))
    ]
    alias_rows = [[e["scope"], _name(by_id, e["src_node_id"]), _name(by_id, e["dst_node_id"]), _props(e).get("via"), e["evidence_span"]] for e in kinds.get("alias_of", [])]
    init_rows = [
        [_name(by_id, e["src_node_id"]), _name(by_id, e["dst_node_id"]), _props(e).get("via"), _props(e).get("selector"), tag(e), e["evidence_span"]]
        for e in sorted(kinds.get("initializes_js", []), key=lambda x: (x["src_node_id"], x["dst_node_id"]))
    ]
    if mixin_rows or alias_rows or init_rows:
        body = ["## RequireJS mixins", *(_table(["Area", "Mixin", "Extends", "State", "Evidence"], mixin_rows) if mixin_rows else ["_None._"]),
                "", "## RequireJS aliases", *(_table(["Area", "Alias", "Resolves to", "Declared in", "Evidence"], alias_rows) if alias_rows else ["_None._"]),
                "", "## JavaScript initialised from templates and layout", *(_table(["From", "JS module", "How", "Selector", "Tag", "Evidence"], init_rows) if init_rows else ["_None._"])]
        pages["customizations/frontend.md"] = _page(
            "cust-frontend", project_id, snapshot_id, commit_sha, "Frontend: RequireJS, mixins and initialised components [EXTRACTED / INFERRED]",
            "Hyva-based themes do not use RequireJS or Knockout, so files inside them are not read for this page.", body)

    # problems
    if notes:
        grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for n in notes:
            grouped[n["kind"]].append(n)
        body: List[str] = []
        for kind in sorted(grouped):
            body.append(f"## {kind.replace('_', ' ').capitalize()} ({len(grouped[kind])})")
            for n in grouped[kind][:100]:
                where = f"`{n['path']}:{n['line'] or 1}@{commit_sha[:10]}`" if n.get("path") else "(no file)"
                body.append(f"- {where}: {n['detail']}")
            body.append("")
        pages["customizations/problems.md"] = _page(
            "cust-problems", project_id, snapshot_id, commit_sha, "Likely wiring problems [EXTRACTED]",
            "Each finding is a static observation about a declaration, not a runtime failure. Check the cited lines before acting.", body)
    return pages


def compile_customizations(
    compiler: Any,
    project_id: str,
    snapshot_id: int,
    commit_sha: str,
    nodes: List[Dict[str, Any]],
    edges: List[Dict[str, Any]],
    notes: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Write the pages through `compiler` and return `wiki_chunk` units so they are searchable."""
    pages = build_pages(project_id, snapshot_id, commit_sha, nodes, edges, notes or [])
    chunks: List[Dict[str, Any]] = []
    for rel, content in sorted(pages.items()):
        compiler._write_file(rel, content)
        prefix = f"Wiki Article: {rel} (status: verified)"
        chunks.append(
            {
                "unit_id": f"u_wiki_{_sha(f'{project_id}:{rel}')[:18]}",
                "project_id": project_id,
                "snapshot_id": snapshot_id,
                "source_id": f"wiki:{project_id}",
                "unit_type": "wiki_chunk",
                "symbol_or_path": rel,
                "heading_path": rel[:-3],
                "content": content[:8000],
                "context_prefix": prefix,
                "indexed_text": f"{prefix}\n{content[:8000]}",
                "content_sha256": _sha(content),
                "commit_sha": commit_sha,
                "parser_version": "customizations:1.0",
                "is_generated": True,
                "trust_tier": "derived_verified",
                "metadata": {"wiki_file": rel},
            }
        )
    return chunks
