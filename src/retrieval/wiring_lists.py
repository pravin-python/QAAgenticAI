from __future__ import annotations

"""
Exact enumeration of Magento wiring for `query_facts` (observers, events, di_plugins, preferences, cron jobs, routes, module_state).

Why this exists: "how many observers / plugins / cron jobs / disabled modules" and "list all of X" were answered from the 8 passages
`search` returns, so the model counted by hand and got totals wrong (40-60% accuracy on count and list questions). The wiring
graph already holds every declaration with its file and line, so these lists are computed by SQL: the count is exact, and every
row carries a citation the answer can copy.

Rules built into every result (they were the causes of the wrong answers we measured):
  * the count is a declaration count (one `<plugin>` / `<observer>` / `<job>` element = one), never a method-edge count;
  * disabled modules are named in `disabled_modules`: the wiring of a disabled module is not in the graph, so it is not counted;
  * `by_tier` separates project code (custom_module) from vendor code, so "custom" and "all" are never mixed silently;
  * a list longer than LIST_LIMIT is truncated, `truncated` says so, and `by_module` still carries the exact totals.

Filter syntax (`filter_value`): space-separated tokens. `tier:custom_module`, `module:Amasty_Conditions`, `scope:frontend`,
`prefix:checkout_` (row name, event, plugin, class, module or target starts with it) narrow the rows; any other token must appear (case-insensitive) in the row text.
"""

import contextvars
import re
from typing import Any, Dict, List, Optional, Tuple

from src.retrieval.evidence import code_citation, get_ledger
from src.retrieval.path_state import disabled_module_for, is_inactive_path, module_roots

LIST_LIMIT = 120
WIRING_LIST_KINDS = (
    "observers", "events", "di_plugins", "preferences", "cron_jobs", "routes", "webapi_routes", "module_state", "disabled_modules",
)
_CONFIG_LINE = re.compile(r"""['"]([A-Za-z0-9]+_[A-Za-z0-9_]+)['"]\s*=>\s*([01])""")
_PLUGIN_EDGES = ("plugin_before", "plugin_after", "plugin_around", "plugin_of")
_KEYED = {"tier", "module", "scope", "vendor", "prefix"}
_PREFIX_FIELDS = ("event", "name", "plugin", "class", "module", "edge", "observer")
# Per-call context for `_finish`: module roots and the names config.php disables (set in `wiring_list`).
_LIVE_CTX: "contextvars.ContextVar[Optional[Dict[str, Any]]]" = contextvars.ContextVar("wiring_live_ctx", default=None)


def _row_path(row: Dict[str, Any]) -> str:
    path = row.get("path")
    if path:
        return str(path)
    cit = row.get("citation") or ""
    return cit.split(":", 1)[0] if cit else ""


def _split_live(rows: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """(live, inactive_leftovers, disabled_module_rows). A leftover is a row under a dot / old / backup folder Magento never loads;
    a disabled-module row belongs to a module whose root (or name) config.php switches off."""
    ctx = _LIVE_CTX.get()
    if not ctx:
        return rows, [], []
    live: List[Dict[str, Any]] = []
    leftovers: List[Dict[str, Any]] = []
    off: List[Dict[str, Any]] = []
    for r in rows:
        path = _row_path(r)
        if is_inactive_path(path):
            leftovers.append(r)
        elif disabled_module_for(path, ctx["roots"]) or (r.get("module") in ctx["disabled_names"]):
            off.append(r)
        else:
            live.append(r)
    return live, leftovers, off


def parse_filter(flt: str) -> Tuple[Dict[str, str], List[str]]:
    keyed: Dict[str, str] = {}
    words: List[str] = []
    for tok in (flt or "").split():
        key, _, val = tok.partition(":")
        if val and key.lower() in _KEYED:
            keyed[key.lower()] = val.lower()
        else:
            words.append(tok.lower())
    return keyed, words


def module_from_path(path: Optional[str]) -> str:
    p = (path or "").split("/")
    if len(p) > 3 and p[0] == "app" and p[1] == "code":
        return f"{p[2]}_{p[3]}"
    if len(p) > 3 and p[0] == "vendor":
        return f"{p[1]}/{p[2]}"
    return ""


def tier_from_path(path: Optional[str]) -> str:
    p = path or ""
    if p.startswith("app/code/") or p.startswith("app/design/"):
        return "custom_module"
    if p.startswith("vendor/magento/"):
        return "core_framework"
    if p.startswith("vendor/"):
        return "paid_plugin"
    return ""


def _matches(row: Dict[str, Any], keyed: Dict[str, str], words: List[str]) -> bool:
    if keyed.get("tier") and (row.get("tier") or "").lower() != keyed["tier"]:
        return False
    if keyed.get("module") and keyed["module"] not in (row.get("module") or "").lower():
        return False
    if keyed.get("vendor") and not (row.get("module") or "").lower().startswith(keyed["vendor"]):
        return False
    if keyed.get("scope") and (row.get("scope") or "").lower() != keyed["scope"]:
        return False
    if keyed.get("prefix"):
        pre = keyed["prefix"].lstrip("\\")
        names = [str(row.get(f) or "") for f in _PREFIX_FIELDS] + [str(t) for t in (row.get("targets") or [])]
        if not any(n.lower().lstrip("\\").startswith(pre) for n in names):
            return False
    if words:
        text = " ".join(str(v) for v in row.values() if v is not None).lower()
        return all(w in text for w in words)
    return True


def _register(citation: Optional[str]) -> None:
    ledger = get_ledger()
    if ledger is not None and citation:
        ledger.add_citation_string(citation, origin="facts")


def config_php_modules(cur: Any, project_id: str, snap_id: int) -> Dict[str, Any]:
    """Parse app/etc/config.php from its stored code units: {name: {enabled, line}} plus the commit. Empty when the file is not indexed."""
    cur.execute(
        """
        SELECT content, line_start, commit_sha FROM knowledge_units
        WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL AND symbol_or_path = 'app/etc/config.php'
        ORDER BY line_start
        """,
        (project_id, snap_id),
    )
    mods: Dict[str, Dict[str, Any]] = {}
    commit = None
    for r in cur.fetchall():
        commit = commit or r["commit_sha"]
        start = int(r["line_start"] or 1)
        for i, line in enumerate((r["content"] or "").splitlines()):
            m = _CONFIG_LINE.search(line)
            if m and m.group(1) not in mods:
                mods[m.group(1)] = {"enabled": m.group(2) == "1", "line": start + i}
    return {"modules": mods, "commit": commit}


def disabled_modules(cur: Any, project_id: str, snap_id: int, cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Modules switched off in config.php (or flagged disabled in the graph), each with its config.php line as a citation."""
    cfg = cfg or config_php_modules(cur, project_id, snap_id)
    cur.execute(
        "SELECT name, source_path, properties FROM kg_nodes WHERE project_id = %s AND snapshot_id = %s AND node_kind = 'mg_module'",
        (project_id, snap_id),
    )
    nodes = {r["name"]: r for r in cur.fetchall()}
    names = {n for n, v in cfg["modules"].items() if not v["enabled"]}
    names |= {n for n, r in nodes.items() if (r["properties"] or {}).get("enabled") is False}
    out: List[Dict[str, Any]] = []
    for name in sorted(names):
        node = nodes.get(name)
        entry: Dict[str, Any] = {"module": name, "on_disk": bool(node and node["source_path"]), "path": node["source_path"] if node else None}
        c = cfg["modules"].get(name)
        if c and cfg.get("commit"):
            entry["config_php_line"] = c["line"]
            entry["citation"] = code_citation("app/etc/config.php", c["line"], c["line"], cfg["commit"])
            _register(entry["citation"])
        out.append(entry)
    return out


def _finish(kind: str, rows: List[Dict[str, Any]], keyed: Dict[str, str], words: List[str], disabled: List[Dict[str, Any]],
            extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    leftovers: List[Dict[str, Any]] = []
    off: List[Dict[str, Any]] = []
    indexed_tiers = sorted({r.get("tier") or "unknown" for r in rows})
    if kind != "module_state":
        rows, leftovers, off = _split_live(rows)
    rows = [r for r in rows if _matches(r, keyed, words)]
    by_tier: Dict[str, int] = {}
    by_module: Dict[str, int] = {}
    for r in rows:
        tier = r.get("tier") or "unknown"
        by_tier[tier] = by_tier.get(tier, 0) + 1
        mod = r.get("module") or "unknown"
        by_module[mod] = by_module.get(mod, 0) + 1
    shown = rows[:LIST_LIMIT]
    for r in shown:
        _register(r.get("citation"))
    out: Dict[str, Any] = {
        "kind": kind,
        "count": len(rows),
        "returned": len(shown),
        "truncated": len(rows) > len(shown),
        "by_tier": dict(sorted(by_tier.items(), key=lambda kv: -kv[1])),
        "by_module": dict(sorted(by_module.items(), key=lambda kv: -kv[1])),
        "items": shown,
        "disabled_modules": [d["module"] for d in disabled],
        "scope": scope_label(indexed_tiers, len(leftovers), len(off), len(disabled)),
        "scope_note": (
            "Copy `scope` into the answer. `by_tier` splits project code (custom_module) from vendor code (paid_plugin, "
            "core_framework): state which one you are counting. Disabled modules (see `disabled_modules`) are NOT in the count."
        ),
    }
    if leftovers or off:
        out["excluded"] = {
            "inactive_leftover_folders": len(leftovers),
            "disabled_module_rows": len(off),
            "note": "Not counted: rows under dot / old / backup folders (Magento never loads them) and rows of modules app/etc/config.php disables.",
        }
        if leftovers:
            out["excluded"]["leftover_examples"] = sorted({_row_path(r) for r in leftovers})[:5]
    if out["truncated"]:
        out["next_step"] = (
            f"Only the first {LIST_LIMIT} rows are listed. The count and by_module are exact. "
            "Narrow with filter_value (tier:custom_module, module:<Vendor_Module>, scope:frontend|adminhtml|global) to list the rest."
        )
    if extra:
        out.update(extra)
    return out


_TIER_TEXT = {
    "custom_module": "app/code + app/design (project code)",
    "paid_plugin": "third-party vendor packages",
    "core_framework": "vendor/magento core",
}


def scope_label(indexed_tiers: List[str], leftovers: int = 0, disabled_rows: int = 0, disabled_modules: int = 0) -> str:
    """One line that says what a count covers, computed from what is actually in the graph (it differs per project: one project's
    wiring is app/code only, another's also holds the vendor plugins kept for deep indexing; Magento core is usually not indexed)."""
    have = [t for t in ("custom_module", "paid_plugin", "core_framework") if t in indexed_tiers]
    parts = [" + ".join(_TIER_TEXT[t] for t in have) if have else "indexed code"]
    if "core_framework" not in have:
        parts.append("vendor/magento core NOT indexed")
    if "paid_plugin" not in have:
        parts.append("no third-party vendor/ packages")
    excl = ["hidden / old / backup copies" + (f" ({leftovers} rows)" if leftovers else "")]
    if disabled_modules:
        excl.append(f"{disabled_modules} disabled modules" + (f" ({disabled_rows} rows)" if disabled_rows else ""))
    return "scope: " + "; ".join(parts) + "; excluding " + " and ".join(excl)


def _edges(cur: Any, project_id: str, snap_id: int, kinds: Tuple[str, ...]) -> List[Dict[str, Any]]:
    cur.execute(
        """
        SELECT e.edge_kind, e.scope, e.evidence_span, e.properties, s.name AS src, d.name AS dst
        FROM kg_edges e
        JOIN kg_nodes s ON s.project_id = e.project_id AND s.snapshot_id = e.snapshot_id AND s.node_id = e.src_node_id
        JOIN kg_nodes d ON d.project_id = e.project_id AND d.snapshot_id = e.snapshot_id AND d.node_id = e.dst_node_id
        WHERE e.project_id = %s AND e.snapshot_id = %s AND e.edge_kind = ANY(%s)
        ORDER BY e.evidence_span
        """,
        (project_id, snap_id, list(kinds)),
    )
    return list(cur.fetchall())


def _live_module_path(node: Dict[str, Any]) -> Optional[str]:
    """The node's module.xml path, or the same file under its live root when the stored path is a hidden / old copy."""
    path = node.get("source_path")
    if path and not is_inactive_path(path):
        return path
    root = ((node.get("properties") or {}).get("root") or "").rstrip("/")
    if root and not is_inactive_path(f"{root}/etc/module.xml"):  # is_inactive_path tests the folders of a file path
        return f"{root}/etc/module.xml"
    return None


def _modules_list(cur: Any, project_id: str, snap_id: int, cfg: Dict[str, Any], keyed: Dict[str, str], words: List[str],
                  disabled: List[Dict[str, Any]]) -> Dict[str, Any]:
    """One row per installed module. When app/etc/config.php is indexed it is the install list (Magento loads only the modules
    it names), so every config.php module is a row, even when its vendor code is not indexed, and graph-only names are reported
    apart: hidden / old copies, names only mentioned as a dependency, and module.xml files config.php never registered."""
    cur.execute(
        "SELECT name, source_path, line_start, properties FROM kg_nodes WHERE project_id = %s AND snapshot_id = %s AND node_kind = 'mg_module' ORDER BY name",
        (project_id, snap_id),
    )
    nodes = {n["name"]: n for n in cur.fetchall()}
    commit = cfg.get("commit")
    listed = cfg["modules"]
    rows: List[Dict[str, Any]] = []
    not_installed: List[Dict[str, Any]] = []
    with_code = 0
    for name in sorted(set(nodes) | set(listed)):
        node = nodes.get(name) or {}
        props = node.get("properties") or {}
        path = _live_module_path(node) if node else None
        conf = listed.get(name)
        if listed and conf is None:
            if node.get("source_path") and not path:
                why = "hidden / old / backup copy (Magento never loads it)"
            elif not node.get("source_path"):
                why = "no code: only named as a dependency (<sequence>) or reference"
            else:
                why = "module.xml present but app/etc/config.php does not register it, so Magento does not load it"
            not_installed.append({"module": name, "path": node.get("source_path"), "reason": why})
            continue
        if path:
            with_code += 1
        if conf is not None:
            state = "enabled" if conf["enabled"] else "disabled"
            citation = code_citation("app/etc/config.php", conf["line"], conf["line"], commit) if commit else None
        else:
            if props.get("enabled") is True:
                state = "enabled"
            elif props.get("enabled") is False or props.get("enabled_in_config") is False:
                state = "disabled"
            else:
                state = "listed_not_on_disk"
            citation = (code_citation(node["source_path"], node["line_start"], node["line_start"], commit)
                        if path and path == node.get("source_path") and node.get("line_start") and commit else None)
        tier = props.get("tier") or tier_from_path(path) or ("core_framework" if name.startswith("Magento_") else "not_indexed")
        rows.append({"module": name, "state": state, "tier": tier, "path": path, "code_indexed": bool(path),
                     "package_version": props.get("package_version"), "citation": citation})
    extra: Dict[str, Any] = {"modules_with_module_xml_in_repo": with_code, "disabled": disabled}
    if listed:
        extra["config_php"] = {
            "listed": len(listed),
            "enabled": sum(1 for v in listed.values() if v["enabled"]),
            "disabled": sum(1 for v in listed.values() if not v["enabled"]),
            "source": code_citation("app/etc/config.php", 1, 1, commit) if commit else None,
            "definition": "config.php `modules` array: the modules Magento is told to load (1) or skip (0). It is the install list: "
                          "`count` and `items` follow it. tier `not_indexed` = listed and installed, but its vendor code is not in the KB.",
        }
        _register(extra["config_php"]["source"])
        if not_installed:
            extra["not_installed"] = {
                "count": len(not_installed),
                "items": not_installed[:LIST_LIMIT],
                "note": "Module names seen in the code but NOT installed (absent from config.php). Never list them as installed extensions.",
            }
    return _finish("module_state", rows, keyed, words, disabled, extra)


def wiring_list(cur: Any, project_id: str, snap_id: int, kind: str, flt: str = "") -> Dict[str, Any]:
    kind = (kind or "").lower().strip()
    keyed, words = parse_filter(flt)
    cfg = config_php_modules(cur, project_id, snap_id)
    disabled = disabled_modules(cur, project_id, snap_id, cfg)
    _LIVE_CTX.set({"roots": module_roots(cur, project_id, snap_id), "disabled_names": {d["module"] for d in disabled}})

    if kind == "disabled_modules":
        return {
            "kind": kind, "count": len(disabled), "items": disabled,
            "config_php": {"listed": len(cfg["modules"]), "enabled": sum(1 for v in cfg["modules"].values() if v["enabled"])},
            "note": "A module is disabled when app/etc/config.php sets it to 0. Its wiring (events, plugins, routes) is not active and not in the counts.",
        }

    if kind == "module_state":
        return _modules_list(cur, project_id, snap_id, cfg, keyed, words, disabled)

    if kind in {"observers", "events"}:
        rows: List[Dict[str, Any]] = []
        seen: set = set()
        for r in _edges(cur, project_id, snap_id, ("observes",)):
            p = r["properties"] or {}
            span = r["evidence_span"] or ""
            key = (span, p.get("observer"), r["dst"])
            if key in seen:
                continue
            seen.add(key)
            rows.append({"event": r["dst"], "observer": p.get("observer"), "class": r["src"],
                         "module": p.get("module") or module_from_path(span.rpartition(":")[0]),
                         "tier": p.get("tier") or tier_from_path(span), "scope": r["scope"], "citation": span or None})
        if kind == "events":
            ev: Dict[str, Dict[str, Any]] = {}
            for r in rows:
                if not _matches(r, keyed, words):
                    continue
                e = ev.setdefault(r["event"], {"event": r["event"], "observers": 0, "modules": set(), "tier": r["tier"], "scope": r["scope"], "citation": r["citation"]})
                e["observers"] += 1
                e["modules"].add(r["module"])
            ev_rows = [{**e, "modules": sorted(e["modules"])} for e in ev.values()]
            ev_rows.sort(key=lambda x: (-x["observers"], x["event"]))
            out = _finish(kind, ev_rows, {}, [], disabled, {"definition": "Distinct event names that have at least one active observer; `observers` is how many."})
            out["total_observers"] = sum(e["observers"] for e in ev_rows)
            return out
        return _finish(kind, rows, keyed, words, disabled, {"definition": "One row per <observer> element in an active module's events.xml."})

    if kind == "di_plugins":
        decl: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for r in _edges(cur, project_id, snap_id, _PLUGIN_EDGES):
            p = r["properties"] or {}
            span = r["evidence_span"] or ""
            d = decl.setdefault((span, p.get("plugin") or ""), {
                "plugin": p.get("plugin"), "class": r["src"].split("::")[0], "targets": set(), "methods": set(),
                "module": p.get("module") or module_from_path(span.rpartition(":")[0]), "tier": p.get("tier") or tier_from_path(span),
                "scope": r["scope"], "sortOrder": p.get("sortOrder"), "citation": span or None})
            if p.get("target_class"):
                d["targets"].add(p["target_class"])
            if r["edge_kind"] != "plugin_of" and "::" in r["src"]:
                d["methods"].add(r["src"].split("::", 1)[1])
        rows = [{**d, "targets": sorted(d["targets"])[:3], "methods": sorted(d["methods"])[:8]} for d in decl.values()]
        rows.sort(key=lambda x: (x["module"], x["citation"] or ""))
        return _finish(kind, rows, keyed, words, disabled, {"definition": "One row per <plugin> element in di.xml (a plugin that intercepts several methods is still ONE plugin)."})

    if kind == "preferences":
        rows = []
        seen = set()
        for r in _edges(cur, project_id, snap_id, ("prefers",)):
            span = r["evidence_span"] or ""
            if (span, r["src"], r["dst"]) in seen:
                continue
            seen.add((span, r["src"], r["dst"]))
            p = r["properties"] or {}
            rows.append({"edge": f"{r['src']} -> {r['dst']}", "module": p.get("module") or module_from_path(span.rpartition(":")[0]),
                         "tier": p.get("tier") or tier_from_path(span), "scope": r["scope"], "citation": span or None})
        return _finish(kind, rows, keyed, words, disabled, {"definition": "One row per <preference> in di.xml (direction as stored: first class -> second class)."})

    if kind in {"cron_jobs", "routes", "webapi_routes"}:
        node_kind = {"cron_jobs": "mg_cron_job", "routes": "mg_route", "webapi_routes": "mg_webapi_route"}[kind]
        commit = cfg.get("commit")
        if not commit:
            cur.execute("SELECT commit_sha FROM knowledge_units WHERE project_id = %s AND snapshot_id = %s AND commit_sha IS NOT NULL LIMIT 1", (project_id, snap_id))
            got = cur.fetchone()
            commit = got["commit_sha"] if got else None
        cur.execute(
            "SELECT name, source_path, line_start, properties FROM kg_nodes WHERE project_id = %s AND snapshot_id = %s AND node_kind = %s ORDER BY source_path, line_start",
            (project_id, snap_id, node_kind),
        )
        rows = []
        for n in cur.fetchall():
            p = n["properties"] or {}
            path = n["source_path"] or ""
            cit = code_citation(path, n["line_start"], n["line_start"], commit) if path and n["line_start"] and commit else None
            row: Dict[str, Any] = {"name": n["name"], "module": module_from_path(path), "tier": tier_from_path(path), "path": path, "citation": cit}
            if kind == "cron_jobs":
                row["schedule"] = p.get("schedule")
                row["has_schedule"] = bool(p.get("schedule"))
            if kind == "routes":
                row["scope"] = n["name"].split(":")[0] if ":" in n["name"] else None
                row["front_name"] = p.get("front_name")
                row["router"] = p.get("router")
            if kind == "webapi_routes":
                row["required_roles"] = p.get("required_roles")
            rows.append(row)
        defs = {
            "cron_jobs": "One row per <job> in an active module's crontab.xml; `has_schedule=false` means no <schedule> element, so it runs only if scheduled elsewhere (config path) or manually.",
            "routes": "One row per <route> in routes.xml (scope = frontend or adminhtml).",
            "webapi_routes": "One row per <route> in webapi.xml.",
        }
        return _finish(kind, rows, keyed, words, disabled, {"definition": defs[kind]})

    return {"error": f"Unknown wiring list '{kind}'. Use one of: {', '.join(WIRING_LIST_KINDS)}."}
