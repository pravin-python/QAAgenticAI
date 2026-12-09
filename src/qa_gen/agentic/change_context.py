from __future__ import annotations

"""Stage 1 (Context), change mode: plain code, no AI. A diff becomes requirements, each tied to the pages that reach the change.

1. The diff (two commits of the git mirror, or a patch file) is parsed into changed line ranges per file.
2. Each range is mapped to what the KB knows at that place:
   - PHP: the code_symbol units (methods, classes) whose lines overlap the change, and their graph nodes;
   - templates, layout XML and JS: their graph node (template id `Vendor_Module::path`, layout handle, JS module);
   - any file: the graph edges declared on the changed lines (a changed `di.xml` line gives its plugin / preference, a changed
     layout line gives its block and template).
3. From those nodes a bounded walk over the code graph goes towards the pages that use them: callers, injectors, the
   interface a class is preferred for, the method a plugin wraps, the block that renders a template, the layout handle that
   declares the block, the controller that dispatches an observed event.
4. A storefront layout handle or controller is a page: its URL is resolved with the repository's routes and controllers.
   Changed code that reaches no page within the walk is listed as "not UI-testable", with the reason.
"""

import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from src.qa_gen.agentic.context_checks import RepoAtCommit, _module_dirs, classify_url, repo_key, route_table
from src.qa_gen.agentic.models import NotUiTestable, PageShould, Requirement
from src.retrieval.evidence import code_citation
from src.retrieval.path_state import is_inactive_path

MAX_DEPTH = 5
MAX_NODES = 400
MAX_PAGES_PER_CHANGE = 8

# Edges walked BACKWARDS (from the changed node X to Y where Y -edge-> X): Y uses X.
_USED_BY = ("calls", "injects", "instantiates", "contains", "uses_template", "declares_block", "references_block",
            "includes_handle", "initializes_js", "amd_requires", "prefers", "block_class", "rendered_by", "view_model",
            "inherits", "implements", "dispatches", "calls_block_method", "uses_trait", "virtual_of")
# Edges walked FORWARDS (X -edge-> Y): the behaviour of X shows where Y is used.
_SHOWS_IN = ("plugin_before", "plugin_after", "plugin_around", "plugin_of", "mixin_of", "uses_handle", "observes")

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_PHRASE = re.compile(r"__\(\s*['\"]([^'\"]{3,200})['\"]")

_SPECIAL_HANDLES = {
    "default": "/",
    "cms_index_index": "/",
    "cms_page_view": "{cms_page_url}",
    "catalog_product_view": "{product_url}",
    "catalog_category_view": "{category_url}",
    "checkout_index_index": "/checkout/",
    "checkout_cart_index": "/checkout/cart/",
    "catalogsearch_result_index": "/catalogsearch/result/?q={search_term}",
}


# Magento core code is usually not in the KB graph (vendor/magento is not indexed), so a walk that reaches a core class
# stops there. These are the storefront pages where each core service shows its behaviour; first match wins. Pages found
# this way are labelled `framework_map` (weaker than a page reached through the graph).
FRAMEWORK_PAGES: List[Tuple[str, str]] = [
    (r"^Magento\\Customer\\.*AccountManagement::(createAccount|createAccountWithPasswordHash)", "/customer/account/create/"),
    (r"^Magento\\Customer\\.*AccountManagement::(authenticate|isEmailAvailable)", "/customer/account/login/"),
    (r"^Magento\\Customer\\.*AccountManagement::(initiatePasswordReset|resetPassword|validateResetPasswordLinkToken)", "/customer/account/forgotpassword/"),
    (r"^Magento\\Customer\\Model\\(Address|ResourceModel\\Address)", "/customer/address/"),
    (r"^Magento\\Customer\\", "/customer/account/"),
    (r"^Magento\\Checkout\\(Model|Controller)\\Cart|^Magento\\Checkout\\Block\\Cart|^Magento\\Quote\\Model\\Quote\\Item", "/checkout/cart/"),
    (r"^Magento\\(Quote|Checkout|Payment|OfflinePayments|OfflineShipping|Shipping|SalesRule|Tax)\\", "/checkout/"),
    (r"^Magento\\Sales\\Model\\(Order|Service\\OrderService)", "/checkout/"),
    (r"^Magento\\Sales\\", "/sales/order/history/"),
    (r"^Magento\\(CatalogSearch|Search|Elasticsearch|OpenSearch)\\", "/catalogsearch/result/?q={search_term}"),
    (r"^Magento\\Catalog\\.*(Category|Layer|ListProduct|Toolbar)", "{category_url}"),
    (r"^Magento\\(Catalog|ConfigurableProduct|Bundle|GroupedProduct|Review|CatalogInventory|Swatches)\\", "{product_url}"),
    (r"^Magento\\Contact\\", "/contact/"),
    (r"^Magento\\Newsletter\\", "/"),
    (r"^Magento\\Wishlist\\", "/wishlist/"),
    (r"^Magento\\Cms\\", "{cms_page_url}"),
]


def framework_page(name: str) -> Optional[str]:
    n = (name or "").replace("\\Interceptor", "").lstrip("\\")
    for pat, url in FRAMEWORK_PAGES:
        if re.search(pat, n):
            return url
    return None


# ----------------------------------------------------------------------------------------------------------------------
# 1. diff
# ----------------------------------------------------------------------------------------------------------------------
@dataclass
class Hunk:
    old_start: int
    old_len: int
    new_start: int
    new_len: int
    added: List[Tuple[int, str]] = field(default_factory=list)  # (new line no, text)
    removed: List[Tuple[int, str]] = field(default_factory=list)  # (old line no, text)


@dataclass
class FileChange:
    path: str  # new path (old path for a deletion)
    old_path: Optional[str]
    status: str  # added | deleted | modified | renamed
    hunks: List[Hunk] = field(default_factory=list)

    def ranges(self, side: str) -> List[Tuple[int, int]]:
        """Changed line ranges on one side ('new' or 'old'). A pure deletion on the new side is the line it happened at."""
        out: List[Tuple[int, int]] = []
        for h in self.hunks:
            nums = [n for n, _ in (h.added if side == "new" else h.removed)]
            if nums:
                out.append((min(nums), max(nums)))
            else:
                at = h.new_start if side == "new" else h.old_start
                out.append((max(1, at), max(1, at)))
        return out


def parse_unified_diff(text: str) -> List[FileChange]:
    files: List[FileChange] = []
    cur: Optional[FileChange] = None
    hunk: Optional[Hunk] = None
    old_no = new_no = 0
    old_name: Optional[str] = None
    for line in (text or "").splitlines():
        if line.startswith("diff --git "):
            cur, hunk, old_name = None, None, None
            continue
        if line.startswith("--- "):
            name = line[4:].split("\t")[0].strip()
            old_name = None if name == "/dev/null" else re.sub(r"^a/", "", name)
            continue
        if line.startswith("+++ "):
            name = line[4:].split("\t")[0].strip()
            new_name = None if name == "/dev/null" else re.sub(r"^b/", "", name)
            if new_name is None:
                status, path = "deleted", old_name or ""
            elif old_name is None:
                status, path = "added", new_name
            elif old_name != new_name:
                status, path = "renamed", new_name
            else:
                status, path = "modified", new_name
            cur = FileChange(path=path, old_path=old_name, status=status)
            files.append(cur)
            hunk = None
            continue
        m = _HUNK.match(line)
        if m and cur is not None:
            hunk = Hunk(int(m.group(1)), int(m.group(2) or 1), int(m.group(3)), int(m.group(4) or 1))
            cur.hunks.append(hunk)
            old_no, new_no = hunk.old_start, hunk.new_start
            continue
        if hunk is None or cur is None:
            continue
        if line.startswith("+"):
            hunk.added.append((new_no, line[1:]))
            new_no += 1
        elif line.startswith("-"):
            hunk.removed.append((old_no, line[1:]))
            old_no += 1
        elif line.startswith("\\"):
            continue
        else:
            old_no += 1
            new_no += 1
    return files


# ----------------------------------------------------------------------------------------------------------------------
# 2. changed ranges -> KB units and graph nodes
# ----------------------------------------------------------------------------------------------------------------------
def _module_of_path(path: str, repo: RepoAtCommit) -> Optional[str]:
    m = re.match(r"app/code/([^/]+)/([^/]+)/", path)
    if m:
        return f"{m.group(1)}_{m.group(2)}"
    m = re.match(r"app/design/[^/]+/[^/]+/[^/]+/([A-Z][A-Za-z0-9]+_[A-Za-z0-9]+)/", path)
    if m:
        return m.group(1)
    if path.startswith("vendor/") and repo.repo_dir is not None:
        dirs = _module_dirs(repo_key(repo))
        for name, d in dirs.items():
            if path.startswith(d + "/"):
                return name
    return None


def file_nodes(path: str, repo: RepoAtCommit) -> List[str]:
    """Graph node names a non-PHP file stands for: template id, layout handle, JS module."""
    module = _module_of_path(path, repo)
    out: List[str] = []
    m = re.search(r"(?:view/(\w+)/|/)templates/(.+\.phtml)$", path)
    if m and module:
        out.append(f"{module}::{m.group(2)}")
    m = re.search(r"(?:view/(\w+)/|app/design/(\w+)/.*/)layout/(?:override/(?:base|theme/[^/]+/[^/]+)/)?([A-Za-z0-9_]+)\.xml$", path)
    if m:
        area = m.group(1) or m.group(2) or "frontend"
        out.append(f"{area}:{m.group(3)}")
    m = re.search(r"web/(js/.+)\.js$", path)
    if m and module:
        out.append(f"{module}/{m.group(1)}")
    return out


@dataclass
class ChangedUnit:
    path: str
    lines: Tuple[int, int]  # changed lines on the KB side
    symbol: Optional[str]
    kind: str  # php_method | php_class | file
    unit_span: Optional[Tuple[int, int]]
    node_ids: List[str]
    added_text: List[str]
    removed_text: List[str]


def _units_overlapping(cur: Any, project_id: str, snap_id: int, path: str, a: int, b: int) -> List[Dict[str, Any]]:
    cur.execute(
        """
        SELECT unit_type, symbol_or_path, line_start, line_end, metadata FROM knowledge_units
        WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL
          AND (symbol_or_path = %s OR symbol_or_path LIKE %s)
          AND line_start <= %s AND line_end >= %s
        ORDER BY (line_end - line_start)
        """,
        (project_id, snap_id, path, path.replace("_", r"\_").replace("%", r"\%") + "::%", b, a),
    )
    return list(cur.fetchall())


def _edges_declared_at(cur: Any, project_id: str, snap_id: int, path: str, a: int, b: int) -> List[str]:
    """Node ids of both ends of every graph edge whose evidence is a line of [a, b] in `path`."""
    cur.execute(
        """
        SELECT src_node_id, dst_node_id, evidence_span FROM kg_edges
        WHERE project_id = %s AND snapshot_id = %s AND evidence_span LIKE %s
        """,
        (project_id, snap_id, path.replace("_", r"\_").replace("%", r"\%") + ":%"),
    )
    out: List[str] = []
    for r in cur.fetchall():
        m = re.match(r".+:(\d+)(?:-(\d+))?@", r["evidence_span"] or "")
        if not m:
            continue
        s = int(m.group(1))
        e = int(m.group(2) or s)
        if s <= b and e >= a:
            for nid in (r["src_node_id"], r["dst_node_id"]):
                if nid not in out:
                    out.append(nid)
    return out


def _node_ids_by_name(cur: Any, project_id: str, snap_id: int, names: Iterable[str]) -> List[str]:
    names = [n for n in names if n]
    if not names:
        return []
    cur.execute("SELECT node_id FROM kg_nodes WHERE project_id = %s AND snapshot_id = %s AND name = ANY(%s)",
                (project_id, snap_id, names))
    return [r["node_id"] for r in cur.fetchall()]


def changed_units(cur: Any, project_id: str, snap_id: int, changes: List[FileChange], kb_side: str,
                  repo: RepoAtCommit) -> List[ChangedUnit]:
    out: List[ChangedUnit] = []
    for fc in changes:
        path = fc.path if kb_side == "new" else (fc.old_path or fc.path)
        for hunk, (a, b) in zip(fc.hunks, fc.ranges(kb_side)):
            added = [t for _, t in hunk.added]
            removed = [t for _, t in hunk.removed]
            units = _units_overlapping(cur, project_id, snap_id, path, a, b)
            symbols = [u for u in units if u["unit_type"] == "code_symbol"]
            declared = _edges_declared_at(cur, project_id, snap_id, path, a, b)
            if symbols:
                u = symbols[0]  # the smallest symbol around the change (a method before its class)
                meta = u["metadata"] or {}
                nid = meta.get("graph_node_id")
                kind = meta.get("symbol_kind") or "symbol"
                symbol = u["symbol_or_path"].split("::", 1)[1] if "::" in u["symbol_or_path"] else u["symbol_or_path"]
                nodes = ([nid] if nid else []) + [n for n in declared if n != nid]
                out.append(ChangedUnit(path, (a, b), symbol, kind, (u["line_start"], u["line_end"]), nodes, added, removed))
            else:
                nodes = _node_ids_by_name(cur, project_id, snap_id, file_nodes(path, repo)) + declared
                span = (units[0]["line_start"], units[0]["line_end"]) if units else None
                out.append(ChangedUnit(path, (a, b), None, "file", span, list(dict.fromkeys(nodes)), added, removed))
    return _merge_same_symbol(out)


def _merge_same_symbol(units: List[ChangedUnit]) -> List[ChangedUnit]:
    merged: Dict[Tuple[str, Optional[str]], ChangedUnit] = {}
    for u in units:
        key = (u.path, u.symbol)
        if key in merged and u.symbol is not None:
            m = merged[key]
            m.lines = (min(m.lines[0], u.lines[0]), max(m.lines[1], u.lines[1]))
            m.added_text += u.added_text
            m.removed_text += u.removed_text
            m.node_ids = list(dict.fromkeys(m.node_ids + u.node_ids))
        else:
            merged[(u.path, u.symbol if u.symbol is not None else f"@{u.lines[0]}")] = u
    return list(merged.values())


# ----------------------------------------------------------------------------------------------------------------------
# 3. graph walk to pages
# ----------------------------------------------------------------------------------------------------------------------
@dataclass
class PageHit:
    url: str
    area: str
    via: str  # layout handle, controller class, or the core class of the framework map
    trace: List[str]
    basis: str = "graph"  # graph | framework_map
    depth: int = 0


def _node_rows(cur: Any, project_id: str, snap_id: int, ids: List[str]) -> Dict[str, Dict[str, Any]]:
    if not ids:
        return {}
    cur.execute("SELECT node_id, node_kind, name, source_path FROM kg_nodes WHERE project_id = %s AND snapshot_id = %s AND node_id = ANY(%s)",
                (project_id, snap_id, ids))
    return {r["node_id"]: r for r in cur.fetchall()}


def _neighbours(cur: Any, project_id: str, snap_id: int, nid: str) -> List[Tuple[str, str]]:
    cur.execute(
        """
        SELECT src_node_id AS other, edge_kind FROM kg_edges
        WHERE project_id = %s AND snapshot_id = %s AND dst_node_id = %s AND edge_kind = ANY(%s)
        UNION ALL
        SELECT dst_node_id AS other, edge_kind FROM kg_edges
        WHERE project_id = %s AND snapshot_id = %s AND src_node_id = %s AND edge_kind = ANY(%s)
        """,
        (project_id, snap_id, nid, list(_USED_BY), project_id, snap_id, nid, list(_SHOWS_IN)),
    )
    return [(r["other"], r["edge_kind"]) for r in cur.fetchall()]


class PageResolver:
    """Layout handles and controller classes -> URL paths, from the repository's routes.xml and Controller folders."""

    def __init__(self, cur: Any, project_id: str, snap_id: int, repo: RepoAtCommit) -> None:
        self.cur, self.project_id, self.snap_id, self.repo = cur, project_id, snap_id, repo
        self.front_by_id: Dict[str, str] = {}
        self.front_by_module_dir: Dict[str, str] = {}
        if repo.repo_dir is not None and repo.head_matches:
            for front, r in route_table(repo_key(repo), "frontend").items():
                if r.get("route_id"):
                    self.front_by_id.setdefault(r["route_id"].lower(), front)
                for d in r["modules"]:
                    self.front_by_module_dir.setdefault(d, front)
        self._endpoints: Optional[Dict[str, str]] = None

    def handle_url(self, handle: str) -> Optional[str]:
        area, _, name = handle.partition(":")
        if area != "frontend" or not name:
            return None
        for special, url in _SPECIAL_HANDLES.items():
            if name == special or name.startswith(special + "_type_") or name.startswith(special + "_id_"):
                return url
        parts = name.split("_")
        for i in range(len(parts) - 2, 0, -1):  # longest route id first: route ids may contain "_"
            rid = "_".join(parts[:i])
            rest = parts[i:]
            if rid in self.front_by_id and len(rest) == 2:
                url = f"/{self.front_by_id[rid]}/{rest[0]}/{rest[1]}/"
                if classify_url(url, None, self.repo)["status"] == "controller":
                    return url
        return None

    def controller_url(self, cls: str) -> Optional[str]:
        if "\\Controller\\" not in cls or "\\Adminhtml\\" in cls:
            return None
        if self._endpoints is None:
            self.cur.execute(
                "SELECT object_value FROM facts WHERE project_id = %s AND snapshot_id = %s AND fact_type = 'endpoint' AND valid_until IS NULL",
                (self.project_id, self.snap_id),
            )
            self._endpoints = {}
            for r in self.cur.fetchall():
                v = r["object_value"] or {}
                h = str(v.get("handler") or "").split("::")[0]
                if h and v.get("path") and str(v.get("area") or "frontend") == "frontend":
                    self._endpoints.setdefault(h, v["path"])
        if cls in self._endpoints:
            return self._endpoints[cls].rstrip("/") + "/"
        vendor, module, _, *rest = cls.split("\\") + ["", ""]
        rest = [p for p in rest if p]
        if len(rest) < 2 or self.repo.repo_dir is None:
            return None
        mdir = _module_dirs(repo_key(self.repo)).get(f"{vendor}_{module}")
        front = self.front_by_module_dir.get(mdir or "")
        if not front:
            return None
        url = f"/{front}/{rest[0].lower()}/{rest[1].lower()}/"
        return url if classify_url(url, None, self.repo)["status"] == "controller" else None


def live_twin(path: str, repo: RepoAtCommit) -> Optional[str]:
    """The live file a leftover-copy path stands for (`app/code/V/.M/x` -> `app/code/V/M/x`, `.../old/x` -> `.../x`), when it
    exists. Older snapshots recorded some edges against the leftover copy of a file the live module also has (same layout
    line), so such a node is still live code."""
    parts = path.replace("\\", "/").split("/")
    live = [p.lstrip(".") if p.startswith(".") and len(p) > 1 else p for p in parts[:-1] if p.lower() not in {"old", "backup", "bak"}]
    cand = "/".join(live + parts[-1:])
    if cand != path and not is_inactive_path(cand) and repo.exists(cand):
        return cand
    return None


def pages_for(cur: Any, project_id: str, snap_id: int, seeds: List[str], resolver: PageResolver) -> Tuple[List[PageHit], List[str], int]:
    """Bounded BFS from the changed nodes. Returns (storefront pages, admin pages seen, nodes visited)."""
    rows = _node_rows(cur, project_id, snap_id, seeds)
    queue = deque((s, [rows[s]["name"] if s in rows else s], 0) for s in seeds)
    seen: Set[str] = set(seeds)
    pages: Dict[str, PageHit] = {}
    admin: List[str] = []
    closest: Optional[int] = None  # depth of the first page found: pages much further away are noise

    def hit(url: str, via: str, trace: List[str], depth: int, basis: str = "graph") -> None:
        nonlocal closest
        pages.setdefault(url, PageHit(url, "frontend", via, trace, basis, depth))
        closest = depth if closest is None else min(closest, depth)

    while queue and len(seen) < MAX_NODES and len(pages) < MAX_PAGES_PER_CHANGE:
        nid, trace, depth = queue.popleft()
        if closest is not None and depth > closest + 1:
            break  # BFS: every later node is at least this deep
        row = rows.get(nid) or _node_rows(cur, project_id, snap_id, [nid]).get(nid)
        if row is None:
            continue
        rows[nid] = row
        kind, name = row["node_kind"], row["name"] or ""
        if row.get("source_path") and is_inactive_path(row["source_path"]) and not live_twin(row["source_path"], resolver.repo):
            continue  # code only a hidden / old copy declares: Magento never loads it
        if kind == "mg_layout_handle":
            url = resolver.handle_url(name)
            if url:
                hit(url, name, trace, depth)
                continue
            if name.startswith("adminhtml:"):
                admin.append(name)
                continue
        if kind == "php_class":
            url = resolver.controller_url(name)
            if url:
                hit(url, name, trace, depth)
                continue
            if "\\Controller\\Adminhtml\\" in name:
                admin.append(name)
                continue
        if kind in ("php_external", "php_external_method"):
            url = framework_page(name)
            if url:
                hit(url, name, trace + ["=> framework map"], depth, "framework_map")
                continue
        if depth >= MAX_DEPTH:
            continue
        for other, edge in _neighbours(cur, project_id, snap_id, nid):
            if other in seen:
                continue
            seen.add(other)
            queue.append((other, trace + [f"-{edge}-> {other.split(':', 1)[-1]}"], depth + 1))
    return list(pages.values()), sorted(set(admin)), len(seen)


# ----------------------------------------------------------------------------------------------------------------------
# 4. requirements
# ----------------------------------------------------------------------------------------------------------------------
def not_ui_reason(path: str) -> Optional[str]:
    p = path.lower()
    if "/cron/" in p or p.endswith("crontab.xml"):
        return "cron job: runs in the background, no page shows it"
    if "/console/" in p:
        return "command-line command"
    if "/setup/" in p or p.endswith("db_schema.xml") or p.endswith("db_schema_whitelist.json"):
        return "install / upgrade script or database schema"
    if "/test/" in p or p.startswith("dev/tests/"):
        return "test code"
    if p.endswith("webapi.xml") or "/api/" in p or p.endswith("schema.graphqls"):
        return "REST / GraphQL API: test it with API calls, not the UI"
    if p.endswith((".md", "composer.json", "composer.lock", "registration.php", "module.xml", ".gitignore")):
        return "package metadata or documentation"
    if p.endswith(("acl.xml", "system.xml", "menu.xml")) or "/adminhtml/" in p:
        return "admin panel only"
    return None


def _cite(path: str, a: int, b: int, commit: str) -> str:
    return code_citation(path, a, b, commit)


def build_change_requirements(units: List[ChangedUnit], commit: str, cur: Any, project_id: str, snap_id: int,
                              repo: RepoAtCommit, kb_side: str) -> Tuple[List[Requirement], List[NotUiTestable], Dict[str, Any]]:
    resolver = PageResolver(cur, project_id, snap_id, repo)
    reqs: List[Requirement] = []
    not_ui: List[NotUiTestable] = []
    walk: Dict[str, Any] = {}
    n = 0
    for u in units:
        where = f"{u.path}:{u.lines[0]}-{u.lines[1]}"
        label = f"`{u.symbol}`" if u.symbol else f"`{u.path}`"
        cites = [_cite(u.path, u.lines[0], u.lines[1], commit)] if repo.lines(u.path) else []
        if u.unit_span and repo.lines(u.path) and u.unit_span != u.lines:
            # The enclosing method gives context. A whole-file unit (a template is one unit) would be a 100+ line citation
            # a reviewer must search: cite the changed lines with a few lines around them instead.
            from src.qa_gen.agentic.context_checks import MAX_CITE_LINES

            span = u.unit_span
            if span[1] - span[0] + 1 > MAX_CITE_LINES:
                n_lines = len(repo.lines(u.path) or [])
                span = (max(1, u.lines[0] - 5), min(n_lines, u.lines[1] + 5))
            if span != u.lines:
                cites.append(_cite(u.path, span[0], span[1], commit))
        reason = not_ui_reason(u.path)
        pages: List[PageHit] = []
        admin: List[str] = []
        visited = 0
        if reason is None or u.node_ids:
            pages, admin, visited = pages_for(cur, project_id, snap_id, u.node_ids, resolver)
        walk[where] = {"seeds": u.node_ids, "visited": visited, "pages": [p.url for p in pages], "admin_pages": admin[:10]}
        if not pages:
            if admin and reason is None:
                reason = "admin panel only: " + ", ".join(admin[:3])
            not_ui.append(NotUiTestable(
                item=f"{label} ({where})",
                reason=reason or (f"no storefront page reaches this code within {MAX_DEPTH} graph steps; review by hand"
                                  if u.node_ids else "the KB has no graph node for this change (new or unindexed code); review by hand"),
                code=cites,
            ))
            continue
        n += 1
        new_phrases = [m for t in u.added_text for m in _PHRASE.findall(t)]
        gone_phrases = [m for t in u.removed_text for m in _PHRASE.findall(t) if m not in new_phrases]
        do = [f"the behaviour changed in {label} works on this page as the new code defines it (see `changed.diff`)"]
        if gone_phrases:
            do.append("no longer shows: " + "; ".join(f'"{g}"' for g in gone_phrases[:5]))
        reqs.append(Requirement(
            id=f"C{n}",
            text=f"Changed {u.kind.replace('php_', '')} {label} still behaves correctly where pages use it",
            source="change",
            status="cited" if cites else "unclear",
            unclear_reason=None if cites else "changed file is not in the KB snapshot",
            code=cites,
            page_should=PageShould(contain=[f'"{p}"' for p in new_phrases[:5]], do=do),
            pages=[p.url for p in pages],
            changed={"file": u.path, "symbol": u.symbol, "kind": u.kind, "lines": list(u.lines), "kb_side": kb_side,
                     "diff": {"added": u.added_text[:25], "removed": u.removed_text[:25]}},
            trace=[f"{p.url} [{p.basis}, {p.depth} steps] <= " + " ".join(p.trace[:7]) for p in pages],
        ))
    return reqs, not_ui, walk
