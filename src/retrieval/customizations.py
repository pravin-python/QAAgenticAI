from __future__ import annotations

"""
customizations(project_id, topic): EVERYTHING in a project that touches one area (checkout, product page, cart ...).

Why it exists: "what is customized on the checkout page, all of it" is an enumeration question. `search` returns the best few
passages, so an answer built from it names eight files out of hundreds (in wpro: 24 theme overrides of Magento_Checkout, 148
files of a one-step-checkout module, 50 plugins/observers/preferences on checkout classes). This tool lists them
deterministically from the code graph and the wiring facts; the agent then reads the important ones with `read_source` and cites
those. Nothing here is a guess: a row is in the result because a file path, a wiring target or a config line matched a keyword.
"""

import re
from typing import Any, Dict, List, Optional, Tuple

from src.config import get_settings
from src.db.connection import get_connection
from src.retrieval.evidence import get_ledger
from src.retrieval.sandbox import sandboxed

# plain-language area -> substrings of file paths, class names, handles and event names that belong to it
AREA_ALIASES: Dict[str, List[str]] = {
    "product page": ["catalog_product_view", "product/view", "Catalog\\Block\\Product", "Catalog\\Model\\Product", "Catalog\\Pricing", "ProductRepository"],
    "category page": ["catalog_category_view", "category/view", "Catalog\\Block\\Category", "Catalog\\Model\\Layer", "Catalog\\Model\\Category"],
    "checkout": ["checkout"],
    "cart": ["checkout_cart", "Checkout\\Cart", "Checkout\\Block\\Cart", "Quote\\Model\\Quote", "Checkout\\Model\\Cart", "minicart"],
    "home page": ["cms_index_index", "cms/index", "Cms\\Block", "Cms\\Controller\\Index"],
    "login": ["customer_account_login", "customer_account_create", "Customer\\Controller\\Account", "Customer\\Block\\Account", "customer/account"],
    "search": ["catalogsearch", "CatalogSearch", "Search\\Model"],
    "order": ["sales_order", "Sales\\Model\\Order", "Sales\\Block\\Order", "sales/order"],
}

IN_PROJECT_PREFIXES = ("app/code/", "app/design/")
_SKIP_PATH = re.compile(r"/(Test|Tests|_files)/|^(dev|generated|lib|setup|pub|var)/")
_EXT_ORDER = {".xml": 0, ".phtml": 1, ".php": 2, ".js": 3, ".html": 4, ".less": 5, ".css": 6}
MAX_FILES_PER_GROUP = 14
MAX_GROUPS = 40
MAX_WIRING = 150


def expand_topic(topic: str) -> Tuple[List[str], List[str]]:
    """`topic` -> (keywords, recognised areas). Comma separates alternatives; a known area name expands to its keywords,
    anything else is used as a literal substring (a layout handle, a module, a class fragment)."""
    keywords: List[str] = []
    areas: List[str] = []
    for part in re.split(r"[,;\n]+", topic or ""):
        p = part.strip()
        if not p:
            continue
        hit = next((a for a in AREA_ALIASES if a in p.lower()), None)
        if hit:
            areas.append(hit)
            keywords += AREA_ALIASES[hit]
        else:
            keywords.append(p)
    seen: set = set()
    return [k for k in keywords if not (k.lower() in seen or seen.add(k.lower()))], areas


def _like(keyword: str) -> str:
    return "%" + re.sub(r"([\\%_])", r"\\\1", keyword) + "%"


def _origin(path: str) -> str:
    p = path or ""
    if p.startswith("app/design/"):
        return "theme"
    if p.startswith("app/code/"):
        return "app/code module"
    if p.startswith("vendor/"):
        return "vendor package (third party)"
    if p.startswith("app/etc/"):
        return "app/etc config"
    return "other"


def _group_key(path: str) -> str:
    parts = path.split("/")
    if path.startswith("app/design/") and len(parts) >= 5:
        return "/".join(parts[:5])  # app/design/<area>/<Vendor>/<theme>
    if path.startswith("app/code/") and len(parts) >= 4:
        return "/".join(parts[:4])  # app/code/<Vendor>/<Module>
    return "/".join(parts[:2])


def _file_rank(path: str) -> Tuple[int, int, str]:
    ext = "." + path.rsplit(".", 1)[-1] if "." in path.rsplit("/", 1)[-1] else ""
    return (_EXT_ORDER.get(ext, 9), path.count("/"), path)


@sandboxed("customizations")
def customizations(project_id: str, topic: str) -> Dict[str, Any]:
    """
    List ALL customizations in the project that touch one area: theme overrides, custom or third-party module files, and the
    plugins / observers / preferences / template overrides declared on matching classes, events and handles. Use it for
    "what is customized on the <checkout / product page / cart / ...> page, show everything" instead of `search`, which only
    returns the best few passages. Then call `read_source` on the files you will describe and cite those spans.

    Args:
        project_id: Project slug.
        topic: An area in plain words (`checkout`, `product page`, `cart`, `category page`, `home page`, `login`, `search`, `order`)
            or comma-separated literal fragments of a layout handle, class, event or path (`catalog_product_view, Magento_Catalog`).
    """
    keywords, areas = expand_topic(topic)
    if not keywords:
        return {"error": "Give a topic, for example 'checkout' or 'product page' or 'catalog_product_view, Magento_Catalog'."}
    likes = [_like(k) for k in keywords]
    settings = get_settings()
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT active_snapshot_id FROM projects WHERE project_id = %s", (project_id,))
            proj = cur.fetchone()
            if not proj or not proj["active_snapshot_id"]:
                return {"error": f"No active snapshot for project '{project_id}'."}
            snap = int(proj["active_snapshot_id"])

            # 1. files of the project itself (theme overrides, module files) whose path matches
            cur.execute(
                """
                SELECT source_path FROM kg_nodes
                WHERE project_id = %s AND snapshot_id = %s AND node_kind = 'file'
                  AND (source_path LIKE 'app/design/%%' OR source_path LIKE 'app/code/%%')
                  AND source_path ILIKE ANY(%s)
                """,
                (project_id, snap, likes),
            )
            candidates = sorted({r["source_path"] for r in cur.fetchall() if r["source_path"] and not _SKIP_PATH.search(r["source_path"])})
            # `.Reclaim`, `..Reclaim`, `.Meetanshi_OrderUpload`: dot-prefixed folders are backup copies of a module or theme part
            backup_copies = [p for p in candidates if any(seg.startswith(".") for seg in p.split("/"))]
            paths = [p for p in candidates if p not in set(backup_copies)]
            groups: Dict[str, List[str]] = {}
            for p in paths:
                groups.setdefault(_group_key(p), []).append(p)

            # 2. wiring declared on matching targets: plugins, observers, preferences, template overrides
            cur.execute(
                """
                SELECT e.edge_kind, s.name AS handler, d.name AS target, e.evidence_span, e.properties
                FROM kg_edges e
                JOIN kg_nodes s ON s.project_id = e.project_id AND s.snapshot_id = e.snapshot_id AND s.node_id = e.src_node_id
                JOIN kg_nodes d ON d.project_id = e.project_id AND d.snapshot_id = e.snapshot_id AND d.node_id = e.dst_node_id
                WHERE e.project_id = %s AND e.snapshot_id = %s
                  AND e.edge_kind IN ('plugin_before', 'plugin_after', 'plugin_around', 'prefers', 'observes', 'uses_template')
                  AND (d.name ILIKE ANY(%s) OR s.name ILIKE ANY(%s) OR e.evidence_span ILIKE ANY(%s))
                  AND d.name NOT LIKE '%%\\Interceptor%%' AND s.name NOT LIKE '%%\\Interceptor%%'
                  AND COALESCE(e.evidence_span, '') NOT LIKE 'dev/%%' AND COALESCE(e.evidence_span, '') NOT LIKE 'generated/%%'
                ORDER BY e.edge_kind, d.name, e.evidence_span
                """,
                (project_id, snap, likes, likes, likes),
            )
            wiring_rows = cur.fetchall()

    ledger = get_ledger()
    wiring: List[Dict[str, Any]] = []
    seen: set = set()
    by_kind: Dict[str, int] = {}
    by_origin: Dict[str, int] = {}
    for r in wiring_rows:
        key = (r["edge_kind"], r["handler"], r["target"], r["evidence_span"])
        if key in seen:
            continue
        seen.add(key)
        props = r["properties"] if isinstance(r["properties"], dict) else {}
        origin = _origin((r["evidence_span"] or "").split(":", 1)[0])
        by_kind[r["edge_kind"]] = by_kind.get(r["edge_kind"], 0) + 1
        by_origin[origin] = by_origin.get(origin, 0) + 1
        if len(wiring) < MAX_WIRING:
            wiring.append({"kind": r["edge_kind"], "target": r["target"], "handler": r["handler"], "module": props.get("module"),
                           "tier": props.get("tier"), "disabled": props.get("disabled"), "origin": origin, "evidence_span": r["evidence_span"]})
            if ledger is not None:
                ledger.add_citation_string(r["evidence_span"], origin="facts")

    ordered = sorted(groups.items(), key=lambda kv: (not kv[0].startswith("app/design/"), -len(kv[1]), kv[0]))
    file_groups = [
        {
            "where": key,
            "type": "theme override" if key.startswith("app/design/") else "module",
            "file_count": len(files),
            "admin_panel_files": sum(1 for f in files if "/adminhtml/" in f),  # the rest is storefront / shared
            "files": sorted(files, key=lambda f: ("/adminhtml/" in f, *_file_rank(f)))[:MAX_FILES_PER_GROUP],
            "more_files": max(0, len(files) - MAX_FILES_PER_GROUP),
        }
        for key, files in ordered[:MAX_GROUPS]
    ]
    return {
        "project_id": project_id,
        "active_snapshot_id": snap,
        "topic": topic,
        "matched_areas": areas,
        "keywords": keywords,
        "totals": {
            "files": len(paths),
            "places_with_files": len(groups),
            "backup_copy_files_ignored": len(backup_copies),
            "wiring": len(seen),
            "wiring_by_kind": by_kind,
            "wiring_by_origin": by_origin,
        },
        "file_groups": file_groups,
        "groups_truncated": len(groups) > MAX_GROUPS,
        "wiring": wiring,
        "wiring_truncated": len(seen) > MAX_WIRING,
        "next_step": (
            "Report these as the complete inventory (counts are exact). Then read_source the key files of the theme overrides and of the "
            "largest modules (layout xml, templates, di.xml, events.xml) and cite those spans for what each one changes. Wiring rows "
            "already carry a citable `evidence_span`. Do not cite a path that this result or read_source did not return."
        ),
    }
