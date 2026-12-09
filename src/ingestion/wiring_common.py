from __future__ import annotations

"""Shared context and helpers for framework wiring extractors (Magento 2 today)."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from lxml import etree

from src.frameworks.detector import SKIP_DIRS
from src.ingestion.php_analyzer import PhpClass, PhpFile

XSI_TYPE = "{http://www.w3.org/2001/XMLSchema-instance}type"
AREAS = {"frontend", "adminhtml", "graphql", "webapi_rest", "webapi_soap", "crontab", "base"}
MAX_FILE_BYTES = 2_000_000
# directories that hold dependencies or build output and are never part of the project's own wiring
WIRING_SKIP_DIRS = SKIP_DIRS | {"lib", "dev", "setup", "pub"}


@dataclass
class ModuleInfo:
    name: str
    root: str  # repo-relative posix dir; "." when the repository is the module
    module_xml: str
    sequence: List[str] = field(default_factory=list)


class WiringContext:
    """Collects nodes, edges, facts and findings while the extractors run."""

    def __init__(
        self,
        repo_dir: Path,
        commit_sha: str,
        php_model: Dict[str, PhpClass],
        php_files: Dict[str, PhpFile],
        hyva_dirs: Optional[List[str]] = None,
    ) -> None:
        self.repo_dir = Path(repo_dir)
        self.commit_sha = commit_sha
        self.php_model = php_model
        self.php_files = php_files
        self.hyva_dirs = [d.rstrip("/") for d in (hyva_dirs or [])]
        self.files: List[str] = []
        self.modules: Dict[str, ModuleInfo] = {}
        self.module_order: List[str] = []
        self.config_modules: Dict[str, bool] = {}  # app/etc/config.php: module -> enabled (insertion order = load order)
        self.disabled_modules: Set[str] = set()
        self.themes: List[Tuple[str, str]] = []  # (repo-relative dir, area)
        self.vtypes: Dict[str, str] = {}  # virtual type name -> base class
        self.nodes: Dict[str, Dict[str, Any]] = {}
        self.edges: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
        self.facts: List[Dict[str, Any]] = []
        self.notes: List[Dict[str, Any]] = []
        self.children: Dict[str, List[str]] = {}
        # Phase 5C/5E: property updates for nodes owned by another pass (for example a PHP controller class), and
        # extra repo-relative files (selected vendor plugin files) that the directory walk skips
        self.annotations: Dict[str, Dict[str, Any]] = {}
        self.extra_files: List[str] = []
        self.inactive_files: List[str] = []  # leftover copies skipped by scan_files
        self._build_hierarchy()

    # -- discovery ------------------------------------------------------
    def scan_files(self) -> None:
        found: List[str] = []
        for dirpath, dirnames, filenames in os.walk(self.repo_dir):
            dirnames[:] = sorted(d for d in dirnames if d not in WIRING_SKIP_DIRS)
            for name in sorted(filenames):
                full = Path(dirpath) / name
                try:
                    if full.stat().st_size > MAX_FILE_BYTES:
                        continue
                except OSError:
                    continue
                found.append(full.relative_to(self.repo_dir).as_posix())
        found += self._scan_vendor_and_acceptance_mftf(set(found))
        have = set(found)
        for rel in self.extra_files:  # Phase 5E: files of classified paid / free vendor plugins (never vendor/magento/*)
            if rel not in have and (self.repo_dir / rel).is_file():
                found.append(rel)
                have.add(rel)
        # Leftover copies (dot-prefixed folders, old/, *_backup*, view---/ under app/code or app/design) are never loaded by Magento.
        # Reading them put a second copy of a module's events, plugins and routes in the graph, and could even replace the live
        # module's root (the last module.xml read won). They stay searchable as text, flagged `inactive_path`, never as wiring.
        from src.retrieval.path_state import is_inactive_path

        self.inactive_files = [f for f in found if is_inactive_path(f)]
        if self.inactive_files:
            skipped = set(self.inactive_files)
            found = [f for f in found if f not in skipped]
            self.note("inactive_leftover_skipped", None, None,
                      f"{len(skipped)} files under dot / old / backup folders were left out of the wiring graph (Magento never loads them)")
        self.files = found

    def _scan_vendor_and_acceptance_mftf(self, have: Set[str]) -> List[str]:
        """The walk above skips `vendor` and `dev`. Core and third-party MFTF tests live there, so those two places are read
        selectively: `vendor/<org>/<package>/Test/Mftf/**` (plus the package's `etc/module.xml`, so the test knows its module)
        and `dev/tests/acceptance/**/*.xml`. Nothing else under them is read."""
        extra: List[str] = []

        def add(full: Path) -> None:
            rel = full.relative_to(self.repo_dir).as_posix()
            try:
                if rel not in have and full.stat().st_size <= MAX_FILE_BYTES:
                    extra.append(rel)
                    have.add(rel)
            except OSError:
                pass

        vendor = self.repo_dir / "vendor"
        if vendor.is_dir():
            packages = 0
            for org in sorted(p for p in vendor.iterdir() if p.is_dir()):
                for pkg in sorted(p for p in org.iterdir() if p.is_dir()):
                    mftf = pkg / "Test" / "Mftf"
                    if not mftf.is_dir():
                        continue
                    packages += 1
                    if packages > 800:
                        break
                    for f in sorted(mftf.rglob("*.xml")):
                        add(f)
                    module_xml = pkg / "etc" / "module.xml"
                    if module_xml.is_file():
                        add(module_xml)
        acceptance = self.repo_dir / "dev" / "tests" / "acceptance"
        if acceptance.is_dir():
            for f in sorted(acceptance.rglob("*.xml")):
                add(f)
        return extra

    def _build_hierarchy(self) -> None:
        for fqcn, cls in self.php_model.items():
            for parent in cls.extends + cls.implements:
                self.children.setdefault(parent, []).append(fqcn)

    def descendants(self, fqcn: str) -> List[str]:
        seen: Set[str] = set()
        stack = list(self.children.get(fqcn, []))
        while stack:
            c = stack.pop()
            if c in seen:
                continue
            seen.add(c)
            stack.extend(self.children.get(c, []))
        return sorted(seen)

    def ancestors(self, fqcn: str) -> List[str]:
        seen: List[str] = []
        stack = [fqcn]
        while stack:
            c = stack.pop(0)
            cls = self.php_model.get(c)
            if cls is None:
                continue
            for parent in cls.extends + cls.implements + cls.traits:
                if parent not in seen:
                    seen.append(parent)
                    stack.append(parent)
        return seen

    def declaring_class(self, fqcn: str, method: str) -> Optional[str]:
        """The class in the repository (the class itself or an ancestor) that declares `method`."""
        for candidate in [fqcn] + self.ancestors(fqcn):
            cls = self.php_model.get(candidate)
            if cls and cls.method(method):
                return candidate
        return None

    def module_for_path(self, rel: str) -> Optional[str]:
        best: Optional[ModuleInfo] = None
        for info in self.modules.values():
            root = info.root
            inside = root == "." or rel == root or rel.startswith(root + "/")
            if inside and (best is None or len(info.root) > len(best.root) or best.root == "."):
                best = info
        return best.name if best else None

    def in_hyva_dir(self, rel: str) -> bool:
        return any(rel == d or rel.startswith(d + "/") for d in self.hyva_dirs)

    # -- output ---------------------------------------------------------
    def span(self, path: Optional[str], line: Optional[int]) -> str:
        return f"{path or 'unknown'}:{line or 1}@{self.commit_sha[:10]}"

    def node(
        self,
        node_id: str,
        kind: str,
        name: Optional[str] = None,
        path: Optional[str] = None,
        line: Optional[int] = None,
        **props: Any,
    ) -> str:
        existing = self.nodes.get(node_id)
        if existing is None:
            self.nodes[node_id] = {
                "node_id": node_id,
                "node_kind": kind,
                "name": name or node_id.split(":", 1)[-1],
                "source_path": path,
                "line_start": line,
                "line_end": line,
                "properties": dict(props),
            }
        else:
            if path and not existing.get("source_path"):
                existing["source_path"], existing["line_start"], existing["line_end"] = path, line, line
            existing["properties"].update({k: v for k, v in props.items() if v is not None})
        return node_id

    def edge(
        self,
        src: str,
        dst: str,
        kind: str,
        scope: str = "global",
        provenance: str = "EXTRACTED",
        path: Optional[str] = None,
        line: Optional[int] = None,
        **props: Any,
    ) -> None:
        key = (src, dst, kind, scope)
        existing = self.edges.get(key)
        decl = {"path": path, "line": line}
        if existing is None:
            self.edges[key] = {
                "src": src,
                "dst": dst,
                "kind": kind,
                "scope": scope,
                "provenance": provenance,
                "path": path,
                "line": line,
                "props": {**props, "declared_in": [decl] if path else []},
            }
            return
        if path and decl not in existing["props"]["declared_in"]:
            existing["props"]["declared_in"].append(decl)
        existing["props"].update({k: v for k, v in props.items() if v is not None})
        if provenance == "EXTRACTED":
            existing["provenance"] = "EXTRACTED"

    def annotate(self, node_id: str, **props: Any) -> None:
        """Add properties to a node that may be created by another pass (merged by the analyzer; lists are unioned)."""
        slot = self.annotations.setdefault(node_id, {})
        for k, v in props.items():
            if v is None:
                continue
            if isinstance(v, list) and isinstance(slot.get(k), list):
                slot[k] = list(dict.fromkeys(slot[k] + v))
            else:
                slot[k] = v
        if node_id in self.nodes:
            self.nodes[node_id]["properties"].update({k: slot[k] for k in props if k in slot})

    def note(self, kind: str, path: Optional[str], line: Optional[int], detail: str) -> None:
        self.notes.append({"kind": kind, "path": path, "line": line, "detail": detail})

    # -- classes --------------------------------------------------------
    def class_ref(self, name: str) -> str:
        n = (name or "").strip().lstrip("\\")
        return f"mg:vtype:{n}" if n in self.vtypes else f"php:{n}"

    def ensure_class(self, fqcn: str) -> str:
        nid = f"php:{fqcn.lstrip(chr(92))}"
        if nid not in self.nodes and fqcn.lstrip("\\") not in self.php_model:
            self.node(nid, "php_external", fqcn.lstrip("\\"), external=True)
        return nid

    def ensure_ref(self, name: str) -> str:
        ref = self.class_ref(name)
        if ref.startswith("php:"):
            self.ensure_class(ref[4:])
        return ref

    def ensure_method(self, fqcn: str, method: str) -> str:
        nid = f"php:{fqcn}::{method}"
        if nid not in self.nodes and not (self.php_model.get(fqcn) and self.php_model[fqcn].method(method)):
            self.ensure_class(fqcn)
            self.node(nid, "php_external_method", f"{fqcn}::{method}", fqcn=fqcn, method=method, external=True)
        return nid


# ----------------------------------------------------------------------
# XML helpers
# ----------------------------------------------------------------------
def parse_xml(path: Path) -> Optional[Any]:
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, remove_comments=True, huge_tree=False)
    try:
        return etree.parse(str(path), parser).getroot()
    except (etree.XMLSyntaxError, OSError, ValueError):
        return None


def elements(parent: Any) -> Iterator[Any]:
    for child in parent:
        if isinstance(child.tag, str):
            yield child


def local(el: Any) -> str:
    tag = el.tag
    return tag.split("}", 1)[1] if isinstance(tag, str) and "}" in tag else tag


def area_of_etc(rel: str) -> str:
    """etc/di.xml -> global; etc/frontend/di.xml -> frontend."""
    parts = rel.split("/")
    if "etc" in parts:
        idx = parts.index("etc")
        rest = parts[idx + 1 : -1]
        if rest and rest[0] in AREAS:
            return rest[0]
    return "global"


def as_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"true", "1", "yes"}
