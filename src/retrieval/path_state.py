from __future__ import annotations

"""
Which indexed code is actually live?

Two things made search answers wrong about "what the project does":
  1. Leftover copies are indexed like live code: dot-prefixed folders (`app/code/Klaviyo/.Reclaim`), `old/`, `*_Backup*`, `view---/`.
     Magento never loads them, but they outrank or sit next to the real module in search results.
  2. Modules switched off in app/etc/config.php (Amasty_Promo => 0) are described as live behaviour.

This module classifies a path (pure function, no I/O) and maps a path to its module and enabled state (one cached graph query
per snapshot). `hybrid_search` uses it to push leftover copies down and to label results; the wiring lists use it for tiers.
Both are annotations only: nothing is deleted from the index, so a question about a backup folder can still find it.
"""

import re
from typing import Any, Dict, Optional, Tuple

# dot-folders that are tooling, not a disabled copy of a module
_TOOLING_DOT_DIRS = {".github", ".githooks", ".circleci", ".vscode", ".idea", ".husky", ".well-known", ".storybook", ".devcontainer", ".gitlab"}
_INACTIVE_SEGMENT = re.compile(r"^(old|backups?|_old|old[_-].*|.*[_-]backup.*|.*backup[_-]?\d.*|.*[_-]bak|.*---.*|\.{1,}.+)$", re.IGNORECASE)
# only application code can be a "disabled leftover": framework test fixtures and libraries legitimately have folders named Backup / Copy
_APP_ROOTS = ("app/code/", "app/design/")
# Magento runtime-generated / preprocessed static copies: never the authored source the site loads from app/
_GENERATED_ROOTS = ("var/view_preprocessed/", "pub/static/", "generated/")

_CACHE: Dict[Tuple[str, int], Dict[str, Dict[str, Any]]] = {}


def is_inactive_path(path: Optional[str]) -> bool:
    """True when the file sits in a folder Magento never loads as source: generated/preprocessed copies (`var/view_preprocessed/`,
    `pub/static/`, `generated/`), or dot-prefixed, `old`, `backup`, `view---` folders in application code."""
    p = (path or "").replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    if p.startswith(_GENERATED_ROOTS):
        return True
    segments = p.split("/")[:-1]  # folders only: `.htaccess` as a file name is fine
    if p.startswith("vendor/"):  # vendor: only renamed copies (`vendor/tric---/`); dot folders there are package tooling
        return any("---" in seg for seg in segments)
    if not p.startswith(_APP_ROOTS):
        return False
    for seg in segments:
        if seg in _TOOLING_DOT_DIRS:
            continue
        if _INACTIVE_SEGMENT.match(seg):
            return True
    return False


def module_root(path: Optional[str]) -> Optional[str]:
    p = (path or "").replace("\\", "/").split("/")
    if len(p) > 3 and p[0] == "app" and p[1] == "code":
        return "/".join(p[:4])
    if len(p) > 3 and p[0] == "vendor":
        return "/".join(p[:3])
    return None


def module_roots(cur: Any, project_id: str, snapshot_id: int) -> Dict[str, Dict[str, Any]]:
    """{module root path: {module, enabled}} from the wiring graph, cached per snapshot."""
    key = (project_id, int(snapshot_id))
    if key in _CACHE:
        return _CACHE[key]
    roots: Dict[str, Dict[str, Any]] = {}
    try:
        cur.execute(
            "SELECT name, source_path, properties FROM kg_nodes WHERE project_id = %s AND snapshot_id = %s AND node_kind = 'mg_module'",
            (project_id, int(snapshot_id)),
        )
        rows = list(cur.fetchall())
        # Two passes so a live module always wins over a leftover copy of itself. Each module is registered under its stored
        # `root` AND under the module root of its module.xml path: an ingest that read a leftover copy's module.xml last stored
        # `root = .../old` (wpro: Bss_CustomOptionAbsolutePriceQuantity), and then none of the live module's files matched.
        for live_pass in (False, True):
            for r in rows:
                props = r["properties"] or {}
                info = {"module": r["name"], "enabled": props.get("enabled")}
                for cand in (props.get("root"), module_root(r.get("source_path"))):
                    if not cand:
                        continue
                    cand = str(cand)
                    if is_inactive_path(cand + "/x") != (not live_pass):
                        continue
                    roots[cand] = info
    except Exception:
        roots = {}
    if len(_CACHE) > 16:
        _CACHE.clear()
    _CACHE[key] = roots
    return roots


def disabled_module_for(path: Optional[str], roots: Dict[str, Dict[str, Any]]) -> Optional[str]:
    """The module name when `path` belongs to a module that app/etc/config.php disables, else None."""
    root = module_root(path)
    info = roots.get(root) if root else None
    if info and info.get("enabled") is False:
        return info["module"]
    return None


def clear_cache() -> None:
    _CACHE.clear()


def path_of(symbol_or_path: Optional[str]) -> str:
    """`path/File.php::Class::method` -> `path/File.php`; also accepts `path:line@commit` evidence spans."""
    p = (symbol_or_path or "").split("::")[0]
    if "@" in p and ":" in p:
        p = p.rsplit(":", 1)[0] if p.rsplit(":", 1)[-1].split("@")[0].replace("-", "").isdigit() else p
    return p


def unit_state(path: Optional[str], roots: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """The metadata flags for one indexed file: {} for live code, else inactive_path and/or module_enabled=false + disabled_module."""
    flags: Dict[str, Any] = {}
    if is_inactive_path(path):
        flags["inactive_path"] = True
    mod = disabled_module_for(path, roots)
    if mod:
        flags["module_enabled"] = False
        flags["disabled_module"] = mod
    return flags


def mark_unit_states(conn: Any, project_id: str, snapshot_id: int, batch: int = 2000) -> Dict[str, int]:
    """Write `inactive_path` / `module_enabled=false` into knowledge_units.metadata for one snapshot (ingest step and backfill).

    Idempotent: flags are recomputed from the path and the graph's module states, stale flags are removed. Nothing is deleted:
    search excludes or labels flagged units, and a question that names a leftover folder can still find it."""
    import json

    clear_cache()
    with conn.cursor() as cur:
        roots = module_roots(cur, project_id, snapshot_id)
        cur.execute(
            """
            SELECT unit_id, symbol_or_path, metadata FROM knowledge_units
            WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL AND unit_type IN ('code_symbol', 'code_file')
            """,
            (project_id, int(snapshot_id)),
        )
        changes = []
        counts = {"units": 0, "inactive_path": 0, "module_disabled": 0, "updated": 0}
        for r in cur.fetchall():
            counts["units"] += 1
            meta = dict(r["metadata"] or {})
            flags = unit_state(path_of(r["symbol_or_path"]), roots)
            counts["inactive_path"] += 1 if flags.get("inactive_path") else 0
            counts["module_disabled"] += 1 if flags.get("module_enabled") is False else 0
            new = {k: v for k, v in meta.items() if k not in ("inactive_path", "module_enabled", "disabled_module")}
            new.update(flags)
            if new != meta:
                changes.append((json.dumps(new), r["unit_id"]))
        for i in range(0, len(changes), batch):
            cur.executemany(
                "UPDATE knowledge_units SET metadata = %s::jsonb WHERE project_id = %s AND snapshot_id = %s AND unit_id = %s",
                [(m, project_id, int(snapshot_id), uid) for m, uid in changes[i : i + batch]],
            )
        counts["updated"] = len(changes)
    conn.commit()
    return counts
