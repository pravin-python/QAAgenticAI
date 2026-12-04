from __future__ import annotations

"""
Phase 5E: Composer and paid / third-party plugin intelligence (deterministic, no LLM, no network).

Reads the root `composer.json`, `composer.lock`, `vendor/composer/installed.json` and (Magento) `app/etc/config.php`, and
classifies every package into four tiers (plus `library` for ordinary PHP libraries that are not plugins):

  1. core_framework  `magento/*`, `laravel/framework`, `illuminate/*`, `symfony/*`, `shopware/*`, `wordpress/core`...
                     -> version recorded, never deep-indexed (no `vendor/magento/*` rows in PostgreSQL)
  2. custom_module   `app/code/<Vendor>/<Module>`, `app/design/*` themes, composer `path` repositories, the root package's own vendor
  3. paid_plugin     a package whose dist/source URL is on a commercial or private composer host (declared in `composer.json` or
                     on the known list), a `proprietary` license, or a vendor on the known commercial list (heuristic, flagged)
  4. free_plugin     a plugin-type package (`magento2-module`, `wordpress-plugin`, ...) that is not paid

Paid and free plugins that are present under `vendor/` are indexed *selectively*: `etc/` configuration (`di.xml`, `events.xml`,
`routes.xml`, `system.xml`, `db_schema.xml`, `module.xml`, `config.xml`, `acl.xml`, `webapi.xml`, `crontab.xml`) and the PHP
under `Plugin/`, `Observer/`, `Api/` and `Controller/`. Everything else in the package, and all of `vendor/magento/*`, is skipped.

Honest limits: classification of paid versus free is by declared source URL, license and a short vendor list; it is a heuristic,
every row says which rule fired. Many repositories do not commit `vendor/`; then only the manifest-level facts exist (no hooks).
Deep indexing is implemented for Magento 2 modules only. Nothing here was checked against a real Magento install.
"""

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from lxml import etree

CORE_NAMES = (
    re.compile(r"^magento/"), re.compile(r"^laravel/framework$"), re.compile(r"^illuminate/"), re.compile(r"^symfony/"),
    re.compile(r"^shopware/"), re.compile(r"^wordpress/"), re.compile(r"^johnpbloch/wordpress"), re.compile(r"^roots/wordpress"),
)
PLUGIN_TYPES = {"magento2-module", "magento2-theme", "magento2-component", "magento2-language", "wordpress-plugin", "wordpress-muplugin",
                "wordpress-theme", "shopware-platform-plugin", "shopware-theme", "shopware-app", "laravel-plugin", "drupal-module", "drupal-theme"}
PAID_HOSTS = ("composer.amasty.com", "repo.mageplaza.com", "mirror.mirasvit.com", "aheadworks.com", "bsscommerce.com", "packages.mageworx.com",
              "composer.mirasvit.com", "satis.", "repo.firebearstudio.com", "composer.weltpixel.com")
MARKETPLACE_HOSTS = ("repo.magento.com",)
FREE_HOSTS = ("packagist.org", "repo.packagist.org", "github.com", "api.github.com", "codeload.github.com", "gitlab.com", "bitbucket.org")
KNOWN_PAID_VENDORS = {"amasty", "mageplaza", "mirasvit", "aheadworks", "bsscommerce", "mageworx", "stripe", "razorpay", "klarna", "paypal", "adyen"}
OSS_LICENSE = re.compile(r"\b(MIT|BSD|GPL|LGPL|Apache|OSL|AFL|ISC|MPL)\b", re.I)
SELECTED_ETC = {"di.xml", "events.xml", "routes.xml", "system.xml", "db_schema.xml", "module.xml", "config.xml", "acl.xml", "webapi.xml", "crontab.xml",
                "schema.graphqls", "widget.xml", "mview.xml", "indexer.xml"}
SELECTED_PHP_DIRS = ("Plugin", "Observer", "Api", "Controller")
MAX_FILES_PER_PACKAGE = 400
MAX_SELECTED_FILES = 6000
MAX_BYTES = 6_000_000


@dataclass
class Package:
    name: str
    version: str = ""
    type: str = ""
    license: List[str] = field(default_factory=list)
    tier: str = "library"
    basis: str = ""
    confidence: str = "declared"  # declared (a manifest says so) | heuristic (name or vendor list)
    source_host: str = ""
    vendor: str = ""
    module: Optional[str] = None
    enabled: Optional[bool] = None
    in_lock: bool = False
    in_installed: bool = False
    required_by_root: bool = False
    dev: bool = False
    vendor_dir: Optional[str] = None
    selected_files: int = 0
    evidence: str = "composer.lock"
    psr4: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d.pop("psr4", None)
        return d


@dataclass
class ComposerReport:
    root_name: str = ""
    packages: List[Package] = field(default_factory=list)
    custom_modules: List[Dict[str, Any]] = field(default_factory=list)
    private_hosts: Dict[str, str] = field(default_factory=dict)
    sources: Dict[str, bool] = field(default_factory=dict)
    selected_files: List[str] = field(default_factory=list)
    config_modules: Dict[str, bool] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)

    def counts(self) -> Dict[str, int]:
        c = {"core_framework": 0, "custom_module": 0, "paid_plugin": 0, "free_plugin": 0, "library": 0}
        for p in self.packages:
            c[p.tier] += 1
        c["custom_module"] += len(self.custom_modules)
        c["total"] = sum(c.values())
        return c


def _load_json(path: Path) -> Optional[Any]:
    try:
        if path.stat().st_size > MAX_BYTES * 4:
            return None
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None


def _host(url: Optional[str]) -> str:
    if not url:
        return ""
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def _licenses(raw: Any) -> List[str]:
    if isinstance(raw, str):
        return [raw]
    return [str(x) for x in raw] if isinstance(raw, list) else []


def _repo_entries(composer: Dict[str, Any]) -> List[Dict[str, Any]]:
    repos = composer.get("repositories") or []
    if isinstance(repos, dict):
        repos = list(repos.values())
    return [r for r in repos if isinstance(r, dict)]


def _psr4_module(psr4: Dict[str, Any]) -> Optional[str]:
    for ns in psr4:
        parts = [p for p in ns.rstrip("\\").split("\\") if p]
        if len(parts) >= 2:
            return f"{parts[0]}_{parts[1]}"
    return None


def _package_from_entry(entry: Dict[str, Any], evidence: str, dev: bool = False) -> Package:
    name = str(entry.get("name") or "")
    dist, source = entry.get("dist") or {}, entry.get("source") or {}
    url = dist.get("url") or source.get("url") or ""
    pkg = Package(
        name=name, version=str(entry.get("version") or ""), type=str(entry.get("type") or "library"), license=_licenses(entry.get("license")),
        vendor=name.split("/", 1)[0], source_host=_host(url), dev=dev, evidence=evidence,
    )
    if dist.get("type") == "path" or source.get("type") == "path":
        pkg.source_host = "(path repository)"
    auto = (entry.get("autoload") or {}).get("psr-4") or {}
    pkg.psr4 = list(auto)
    pkg.module = _psr4_module(auto) if pkg.type.startswith("magento2-module") or "module" in name else None
    return pkg


def classify(pkg: Package, root_vendor: str, private_hosts: Dict[str, str], path_repo: bool) -> None:
    """Set `tier`, `basis` and `confidence`. The first rule that fires wins; the rule is recorded."""
    name, host = pkg.name, pkg.source_host
    if any(p.search(name) for p in CORE_NAMES):
        pkg.tier, pkg.basis, pkg.confidence = "core_framework", f"name matches the core framework pattern ({name.split('/')[0]}/*)", "declared"
        return
    if host == "(path repository)" or path_repo:
        pkg.tier, pkg.basis, pkg.confidence = "custom_module", "installed from a composer `path` repository", "declared"
        return
    if root_vendor and pkg.vendor == root_vendor:
        pkg.tier, pkg.basis, pkg.confidence = "custom_module", f"same vendor `{root_vendor}` as the root package", "heuristic"
        return
    lic = " ".join(pkg.license).lower()
    if host and host in private_hosts:
        pkg.tier, pkg.basis, pkg.confidence = "paid_plugin", f"installed from private composer repository {host} ({private_hosts[host]})", "declared"
        return
    if host and any(h in host for h in PAID_HOSTS):
        pkg.tier, pkg.basis, pkg.confidence = "paid_plugin", f"dist/source host {host} is a known commercial composer repository", "declared"
        return
    if host in MARKETPLACE_HOSTS and pkg.vendor != "magento":
        pkg.tier, pkg.basis, pkg.confidence = "paid_plugin", "installed from repo.magento.com (Commerce Marketplace purchase) and not a magento/* package", "declared"
        return
    if "proprietary" in lic or "commercial" in lic or "eula" in lic:
        pkg.tier, pkg.basis, pkg.confidence = "paid_plugin", f"license `{', '.join(pkg.license)}` is proprietary / commercial", "declared"
        return
    plugin_like = pkg.type in PLUGIN_TYPES or pkg.type.endswith("-module") or (
        pkg.evidence == "composer.json" and ("module-" in pkg.name or pkg.name.endswith("-module"))
    )
    if plugin_like and pkg.vendor in KNOWN_PAID_VENDORS:
        pkg.tier, pkg.basis, pkg.confidence = "paid_plugin", f"vendor `{pkg.vendor}` is on the known commercial-vendor list", "heuristic"
        return
    if plugin_like:
        oss = bool(OSS_LICENSE.search(lic)) and (not host or any(h in host for h in FREE_HOSTS))
        pkg.tier = "free_plugin"
        pkg.basis = f"plugin type `{pkg.type}`" + (f", open-source license {', '.join(pkg.license)}" if oss else ", no private source or proprietary license found")
        pkg.confidence = "declared" if oss else "heuristic"
        return
    pkg.tier, pkg.basis, pkg.confidence = "library", f"type `{pkg.type}` is not a framework plugin", "declared"


def _parse_config_php(text: str) -> Dict[str, bool]:
    from src.ingestion.magento_wiring import parse_config_php

    return parse_config_php(text)


def _module_name_from_xml(path: Path) -> Optional[str]:
    try:
        root = etree.parse(str(path), etree.XMLParser(resolve_entities=False, no_network=True)).getroot()
    except (etree.XMLSyntaxError, OSError):
        return None
    for el in root.iter():
        if isinstance(el.tag, str) and el.tag.split("}")[-1] == "module" and el.get("name") and el.getparent() is root:
            return el.get("name")
    return None


def _scan_custom_modules(repo: Path, config: Dict[str, bool]) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    code = repo / "app" / "code"
    if code.is_dir():
        for module_xml in sorted(code.glob("*/*/etc/module.xml")):
            name = _module_name_from_xml(module_xml)
            root = module_xml.parent.parent
            vendor, module = root.parent.name, root.name
            name = name or f"{vendor}_{module}"
            found.append({"name": name, "kind": "module", "path": root.relative_to(repo).as_posix(), "enabled": config.get(name), "evidence": module_xml.relative_to(repo).as_posix()})
    design = repo / "app" / "design"
    if design.is_dir():
        for theme in sorted(design.glob("*/*/*/theme.xml")):
            root = theme.parent
            found.append({"name": "/".join(root.relative_to(design).parts), "kind": "theme", "path": root.relative_to(repo).as_posix(), "enabled": None,
                          "evidence": theme.relative_to(repo).as_posix()})
    return _dedupe_by_name(found)


def _dedupe_by_name(found: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One entry per module name. Backup copies of a module in dot-prefixed folders (`app/code/Klaviyo/.Reclaim`, `..Reclaim`) declare
    the same name as the real one; counting them would inflate the number of modules and the facts table keys on the name anyway.
    The real folder (no leading dot) is kept, the others are listed under `duplicate_paths`."""
    by_name: Dict[tuple, List[Dict[str, Any]]] = {}
    for item in found:
        by_name.setdefault((item["kind"], item["name"]), []).append(item)
    out: List[Dict[str, Any]] = []
    for group in by_name.values():
        group.sort(key=lambda m: (Path(m["path"]).name.startswith("."), len(m["path"]), m["path"]))
        keep = dict(group[0])
        if len(group) > 1:
            keep["duplicate_paths"] = [m["path"] for m in group[1:]]
        out.append(keep)
    return sorted(out, key=lambda m: (m["kind"] != "module", m["path"]))


def _pkg_dir(repo: Path, pkg: Package, installed_paths: Dict[str, str]) -> Optional[Path]:
    rel = installed_paths.get(pkg.name) or f"vendor/{pkg.name}"
    d = (repo / rel).resolve()
    try:
        d.relative_to(repo.resolve())
    except ValueError:
        return None
    return d if d.is_dir() else None


def select_plugin_files(repo: Path, directory: Path) -> List[str]:
    """The files of one vendor plugin that deep indexing keeps (configuration and the plugin / observer / API / controller PHP)."""
    out: List[str] = []
    for f in sorted(directory.rglob("*")):
        if len(out) >= MAX_FILES_PER_PACKAGE:
            break
        if not f.is_file():
            continue
        rel_in = f.relative_to(directory).as_posix()
        parts = rel_in.split("/")
        keep = False
        if parts[0] == "etc" and f.name in SELECTED_ETC:
            keep = True
        elif parts[0] in SELECTED_PHP_DIRS and f.suffix == ".php":
            keep = True
        elif rel_in in {"registration.php", "composer.json"}:
            keep = True
        if keep:
            try:
                if f.stat().st_size <= 512_000:
                    out.append(f.relative_to(repo).as_posix())
            except OSError:
                pass
    return out


def analyze_composer(repo_dir: Path, deep_index: bool = True) -> Optional[ComposerReport]:
    """Classify the packages of a repository. Returns None when it has no composer manifest at all."""
    repo = Path(repo_dir)
    composer = _load_json(repo / "composer.json")
    lock = _load_json(repo / "composer.lock")
    installed_raw = _load_json(repo / "vendor" / "composer" / "installed.json")
    if composer is None and lock is None and installed_raw is None:
        return None
    report = ComposerReport(root_name=str((composer or {}).get("name") or ""))
    report.sources = {"composer.json": composer is not None, "composer.lock": lock is not None, "vendor/composer/installed.json": installed_raw is not None,
                      "app/etc/config.php": (repo / "app" / "etc" / "config.php").is_file()}
    root_vendor = report.root_name.split("/", 1)[0] if "/" in report.root_name else ""

    # private composer repositories declared by the project itself
    path_repos: List[str] = []
    for r in _repo_entries(composer or {}):
        url, rtype = r.get("url") or "", r.get("type") or ""
        host = _host(url)
        if rtype == "path":
            path_repos.append(url)
        elif rtype in {"composer", "vcs", "git", "artifact"} and host and not any(host.endswith(f) for f in FREE_HOSTS) and host not in MARKETPLACE_HOSTS:
            report.private_hosts[host] = f"declared in composer.json repositories ({rtype})"
        elif rtype == "artifact":
            report.private_hosts["(artifact)"] = "artifact repository"

    packages: Dict[str, Package] = {}
    for key, dev in (("packages", False), ("packages-dev", True)):
        for entry in (lock or {}).get(key) or []:
            if isinstance(entry, dict) and entry.get("name"):
                p = _package_from_entry(entry, "composer.lock", dev)
                p.in_lock = True
                packages[p.name] = p
    installed_paths: Dict[str, str] = {}
    entries = installed_raw.get("packages") if isinstance(installed_raw, dict) else installed_raw
    for entry in entries or []:
        if not (isinstance(entry, dict) and entry.get("name")):
            continue
        p = packages.get(entry["name"])
        if p is None:
            p = _package_from_entry(entry, "vendor/composer/installed.json")
            packages[p.name] = p
        p.in_installed = True
        if not p.version:
            p.version = str(entry.get("version") or "")
        install = entry.get("install-path")
        if install:
            installed_paths[p.name] = (Path("vendor/composer") / install).as_posix().replace("vendor/composer/../", "vendor/")
    for section in ("require", "require-dev"):
        for name in (composer or {}).get(section) or {}:
            if name in packages:
                packages[name].required_by_root = True
            elif "/" in name and not name.startswith(("php", "ext-", "lib-")) and section == "require":
                p = Package(name=name, vendor=name.split("/", 1)[0], version=str(composer[section][name]), evidence="composer.json", required_by_root=True)
                p.type = "metapackage" if name.endswith(("product-community-edition", "product-enterprise-edition")) else "library"
                packages[name] = p
                report.notes.append(f"{name} is required in composer.json but absent from composer.lock; its tier is a guess from the name")

    config_text = ""
    cfg = repo / "app" / "etc" / "config.php"
    if cfg.is_file():
        try:
            config_text = cfg.read_text(encoding="utf-8", errors="replace")
        except OSError:
            config_text = ""
    report.config_modules = _parse_config_php(config_text) if config_text else {}

    selected: List[str] = []
    for name in sorted(packages):
        p = packages[name]
        directory = _pkg_dir(repo, p, installed_paths)
        if directory is not None:
            p.vendor_dir = directory.relative_to(repo).as_posix()
            if p.evidence == "composer.json":
                pkg_meta = _load_json(directory / "composer.json")
                if isinstance(pkg_meta, dict):
                    if pkg_meta.get("type"):
                        p.type = str(pkg_meta["type"])
                    if pkg_meta.get("license") and not p.license:
                        p.license = _licenses(pkg_meta.get("license"))
                    auto = (pkg_meta.get("autoload") or {}).get("psr-4") or {}
                    if auto and not p.psr4:
                        p.psr4 = list(auto)
                        p.module = _psr4_module(auto) or p.module
            module_xml = directory / "etc" / "module.xml"
            if module_xml.is_file():
                p.module = _module_name_from_xml(module_xml) or p.module
        path_repo = any(name.split("/")[-1] in u for u in path_repos) if path_repos else False
        classify(p, root_vendor, report.private_hosts, path_repo)
        if p.module and report.config_modules:
            p.enabled = report.config_modules.get(p.module)
        if deep_index and p.tier in {"paid_plugin", "free_plugin"} and directory is not None and (directory / "etc" / "module.xml").is_file() \
                and not p.vendor == "magento" and p.enabled is not False and len(selected) < MAX_SELECTED_FILES:
            files = select_plugin_files(repo, directory)
            p.selected_files = len(files)
            selected += files
        report.packages.append(p)
    report.custom_modules = _scan_custom_modules(repo, report.config_modules)
    report.selected_files = sorted(set(selected))
    return report


# ----------------------------------------------------------------------
# facts (hooks are read from the wiring graph after the wiring extractors ran)
# ----------------------------------------------------------------------
def _sig(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:18]


HOOK_EDGE_KINDS = ("plugin_of", "plugin_before", "plugin_around", "plugin_after", "observes", "prefers", "declares_route", "references")


def annotate_wiring(ctx: Any, report: ComposerReport) -> Dict[str, Dict[str, Any]]:
    """Mark module nodes and the wiring edges a vendor plugin declares with its package, tier and enablement. Returns module -> package info."""
    by_module: Dict[str, Package] = {}
    for p in report.packages:
        if p.module:
            by_module[p.module] = p
    info: Dict[str, Dict[str, Any]] = {}
    for module, p in by_module.items():
        nid = f"mg:module:{module}"
        if nid in ctx.nodes:
            ctx.annotate(nid, package=p.name, tier=p.tier, paid=p.tier == "paid_plugin", package_version=p.version, enabled_in_config=p.enabled)
            info[module] = {"package": p.name, "tier": p.tier}
    custom = {m["name"]: m for m in report.custom_modules if m["kind"] == "module"}
    for module in custom:
        nid = f"mg:module:{module}"
        if nid in ctx.nodes and module not in info:
            ctx.annotate(nid, tier="custom_module", paid=False)
            info[module] = {"package": None, "tier": "custom_module"}
    for e in ctx.edges.values():
        module = e["props"].get("module")
        if module in info:
            e["props"].setdefault("tier", info[module]["tier"])
            if info[module]["package"]:
                e["props"].setdefault("package", info[module]["package"])
    return info


def _module_hooks(ctx: Any, module: str) -> Dict[str, Any]:
    hooks: Dict[str, List[Dict[str, Any]]] = {"plugins": [], "observers": [], "routes": [], "preferences": [], "config_paths": [], "db_tables": [], "webapi": []}
    nodes = ctx.nodes
    for e in ctx.edges.values():
        props = e["props"]
        if props.get("module") != module and module not in (props.get("declared_by") or []):
            if not (e["kind"] == "declares_route" and e["src"] == f"mg:module:{module}"):
                continue
        span = ctx.span(e.get("path"), e.get("line"))
        if e["kind"] == "plugin_of":
            hooks["plugins"].append({"target": e["dst"][4:] if e["dst"].startswith("php:") else e["dst"], "plugin_class": e["src"][4:], "area": e["scope"],
                                     "sortOrder": props.get("sortOrder"), "disabled": bool(props.get("disabled")), "name": props.get("plugin"), "span": span, "methods": []})
        elif e["kind"] in {"plugin_before", "plugin_around", "plugin_after"} and not props.get("inherited_from"):
            tgt = e["dst"][4:] if e["dst"].startswith("php:") else e["dst"]
            hooks["plugins"].append({"target": tgt.split("::")[0], "plugin_method": e["src"].split("::")[-1], "kind": e["kind"].replace("plugin_", ""),
                                     "target_method": tgt.split("::")[-1], "area": e["scope"], "span": span, "plugin_class": e["src"][4:].split("::")[0]})
        elif e["kind"] == "observes":
            ev = nodes.get(e["dst"], {}).get("name", e["dst"])
            hooks["observers"].append({"event": ev, "observer": e["src"][4:], "area": e["scope"], "disabled": bool(props.get("disabled")), "span": span})
        elif e["kind"] == "declares_route":
            hooks["routes"].append({"route": e["dst"].split(":", 2)[-1], "area": e["scope"], "front_name": props.get("front_name"), "span": span})
        elif e["kind"] == "prefers":
            hooks["preferences"].append({"interface": e["src"][4:], "type": e["dst"][4:], "area": e["scope"], "span": span})
    for nid, n in nodes.items():
        if n["node_kind"] == "mg_config_path" and n["properties"].get("module") == module:
            hooks["config_paths"].append({"path": n["name"], "label": n["properties"].get("label"), "type": n["properties"].get("field_type"),
                                          "default": n["properties"].get("default"), "span": ctx.span(n.get("source_path"), n.get("line_start"))})
        elif n["node_kind"] in {"mg_db_table", "db_table"} and ctx.module_for_path(n.get("source_path") or "") == module:
            hooks["db_tables"].append({"table": n["name"], "columns": [c["name"] for c in (n["properties"].get("column_details") or [])][:20],
                                       "not_null": n["properties"].get("not_null_columns") or [], "span": ctx.span(n.get("source_path"), n.get("line_start"))})
        elif n["node_kind"] == "mg_webapi_route" and ctx.module_for_path(n.get("source_path") or "") == module:
            hooks["webapi"].append({"route": n["name"], "roles": n["properties"].get("required_roles"), "span": ctx.span(n.get("source_path"), n.get("line_start"))})
    for k in hooks:
        hooks[k] = hooks[k][:60]
    return hooks


def qa_checklist(label: str, hooks: Dict[str, Any], enabled: Optional[bool], commit_sha: str = "") -> List[Dict[str, str]]:
    """Targeted QA cases from the extracted hooks, routes and admin flags (deterministic wording, each tied to a span)."""
    cases: List[Dict[str, str]] = []
    for c in hooks.get("config_paths", [])[:12]:
        if c.get("type") in {"select", "yesno", None} or str(c.get("path", "")).endswith(("/enabled", "/active")):
            cases.append({"case": f"Toggle `{c['path']}` (default `{c.get('default')}`) and confirm {label} behaviour switches on and off", "evidence": c["span"]})
    seen_targets = set()
    for h in hooks.get("plugins", []):
        if "target_method" in h:
            key = (h["target"], h["target_method"], h["kind"])
            if key in seen_targets:
                continue
            seen_targets.add(key)
            cases.append({"case": f"Exercise `{h['target']}::{h['target_method']}` ({h['kind']} plugin `{h['plugin_class'].split(chr(92))[-1]}::{h['plugin_method']}`, area {h['area']}); verify the core result with the plugin enabled and with it disabled", "evidence": h["span"]})
    for o in hooks.get("observers", [])[:8]:
        cases.append({"case": f"Trigger event `{o['event']}` and verify observer `{o['observer'].split(chr(92))[-1]}` side effects (area {o['area']})", "evidence": o["span"]})
    for r in hooks.get("routes", [])[:6]:
        cases.append({"case": f"Open route `{r.get('front_name') or r['route']}` in area {r['area']}; expect HTTP 200 for permitted users and a redirect or 403 otherwise", "evidence": r["span"]})
    for t in hooks.get("db_tables", [])[:6]:
        cases.append({"case": f"After the flow that writes `{t['table']}`, assert the row and that NOT NULL columns {', '.join(t['not_null'][:5]) or '(none declared)'} are filled", "evidence": t["span"]})
    for w in hooks.get("webapi", [])[:6]:
        cases.append({"case": f"Call `{w['route']}` with and without the required role ({', '.join(w.get('roles') or ['none declared'])})", "evidence": w["span"]})
    if enabled is False:
        cfg_span = f"app/etc/config.php:1@{commit_sha[:10]}" if commit_sha else "app/etc/config.php:1"
        cases.insert(0, {"case": f"{label} is DISABLED in app/etc/config.php: verify none of its behaviour is active", "evidence": cfg_span})
    return cases


def build_composer_facts(ctx: Optional[Any], report: ComposerReport, commit_sha: str) -> List[Dict[str, Any]]:
    """`composer_package` facts for every package and custom module; plugin and custom facts carry hooks and a QA checklist."""
    facts: List[Dict[str, Any]] = []

    def span(rel: str, line: int = 1) -> str:
        return f"{rel}:{line}@{commit_sha[:10]}"

    for p in report.packages:
        value: Dict[str, Any] = p.to_dict()
        value["kind"] = "package"
        if ctx is not None and p.module and p.tier in {"paid_plugin", "free_plugin"} and p.selected_files:
            hooks = _module_hooks(ctx, p.module)
            value["hooks"] = hooks
            value["qa_checklist"] = qa_checklist(p.name, hooks, p.enabled, commit_sha)
        elif p.tier in {"paid_plugin", "free_plugin"} and p.enabled is False:
            value["qa_checklist"] = qa_checklist(p.name, {}, p.enabled, commit_sha)
        facts.append({"fact_id": "fact_cp_" + _sig(f"pkg:{p.name}"), "fact_type": "composer_package", "subject_key": p.name, "predicate": p.tier,
                      "object_value": value, "evidence_unit_id": None, "evidence_span": span(p.evidence if p.evidence != "composer.lock" else "composer.lock"),
                      "confidence_tag": "EXTRACTED" if p.confidence == "declared" else "INFERRED", "scope": "repo"})
    for m in report.custom_modules:
        value = {**m, "kind": m["kind"], "tier": "custom_module"}
        if ctx is not None and m["kind"] == "module":
            hooks = _module_hooks(ctx, m["name"])
            value["hooks"] = hooks
            value["qa_checklist"] = qa_checklist(m["name"], hooks, m.get("enabled"), commit_sha)
        facts.append({"fact_id": "fact_cp_" + _sig(f"custom:{m['name']}"), "fact_type": "composer_package", "subject_key": m["name"], "predicate": "custom_module",
                      "object_value": value, "evidence_unit_id": None, "evidence_span": span(m["evidence"]), "confidence_tag": "EXTRACTED", "scope": "repo"})
    facts.append({"fact_id": "fact_cp_" + _sig("manifest"), "fact_type": "composer_manifest", "subject_key": report.root_name or "(root)", "predicate": "inventory",
                  "object_value": {"counts": report.counts(), "sources": report.sources, "private_hosts": report.private_hosts, "notes": report.notes[:20],
                                  "vendor_present": any(p.vendor_dir for p in report.packages), "selected_files": len(report.selected_files)},
                  "evidence_unit_id": None, "evidence_span": span("composer.lock" if report.sources.get("composer.lock") else "composer.json"),
                  "confidence_tag": "EXTRACTED", "scope": "repo"})
    return facts


# ----------------------------------------------------------------------
# wiki pages (from facts only)
# ----------------------------------------------------------------------
def _cell(v: Any) -> str:
    return "" if v is None else str(v).replace("|", "\\|").replace("\n", " ")


def _front(page_id: str, project_id: str, snapshot_id: int, commit_sha: str, kind: str) -> str:
    return f"---\nid: {page_id}\nproject_id: {project_id}\nsnapshot_id: {snapshot_id}\ntype: {kind}\nstatus: verified\ncommit: {commit_sha}\n---\n\n"


def _slug(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "_", text).strip("_").lower() or "x"


def render_composer_pages(project_id: str, snapshot_id: int, commit_sha: str, facts: List[Dict[str, Any]]) -> Dict[str, str]:
    """`sources/composer_manifest.md`, `customizations/PLUGIN_INVENTORY.md`, `customizations/custom_modules/*.md`, `customizations/third_party_plugins/*.md`."""
    manifest = next((f for f in facts if f.get("fact_type") == "composer_manifest"), None)
    pkgs = [f for f in facts if f.get("fact_type") == "composer_package"]
    if manifest is None:
        return {}
    pages: Dict[str, str] = {}
    mv = manifest["object_value"]
    counts = mv["counts"]
    lines = [_front("src-composer-manifest", project_id, snapshot_id, commit_sha, "source"), "# Composer Manifest & Package Classification [EXTRACTED]", "",
             "Packages are classified by declared source URL, license and a short vendor list. **Heuristic rows are marked.** Core framework packages are "
             "recorded (name, version) and never deep-indexed.", "",
             "## Counts", "", "| Tier | Packages |", "| :--- | ---: |",
             f"| Core framework | {counts['core_framework']} |", f"| Custom in-house (app/code, themes, path repos) | {counts['custom_module']} |",
             f"| Paid / commercial plugin | {counts['paid_plugin']} |", f"| Free / open-source plugin | {counts['free_plugin']} |",
             f"| Other libraries (not plugins) | {counts['library']} |", f"| **Total** | **{counts['total']}** |", "",
             "## Sources read", "", "| File | Present |", "| :--- | :--- |"]
    lines += [f"| `{k}` | {'yes' if v else 'no'} |" for k, v in sorted(mv["sources"].items())]
    lines += ["", f"- `vendor/` present in the repository: **{'yes' if mv['vendor_present'] else 'no'}**; files selected for deep indexing: **{mv['selected_files']}**"]
    if mv.get("private_hosts"):
        lines += ["", "## Private composer repositories (from composer.json)", ""] + [f"- `{h}`: {why}" for h, why in sorted(mv["private_hosts"].items())]
    lines += ["", "## Packages", "", "| Package | Version | Tier | Why | Confidence | Module | Enabled | Evidence |", "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |"]
    for f in sorted(pkgs, key=lambda x: (x["object_value"].get("tier", ""), x["subject_key"]))[:600]:
        v = f["object_value"]
        if v.get("kind") != "package":
            continue
        lines.append(f"| `{v['name']}` | {_cell(v.get('version'))} | {v['tier']} | {_cell(v.get('basis'))} | {v.get('confidence')} | {_cell(v.get('module') or '-')} | "
                     f"{_cell({True: 'yes', False: 'no'}.get(v.get('enabled'), 'unknown'))} | `{f['evidence_span']}` |")
    if mv.get("notes"):
        lines += ["", "## Notes", ""] + [f"- {n}" for n in mv["notes"]]
    pages["sources/composer_manifest.md"] = "\n".join(lines) + "\n"

    def hooked(v: Dict[str, Any]) -> str:
        h = v.get("hooks") or {}
        parts = [f"{len(h.get('plugins', []))} plugin(s)" if h.get("plugins") else "", f"{len(h.get('observers', []))} observer(s)" if h.get("observers") else "",
                 f"{len(h.get('routes', []))} route(s)" if h.get("routes") else "", f"{len(h.get('config_paths', []))} config path(s)" if h.get("config_paths") else ""]
        return ", ".join(p for p in parts if p) or "-"

    inv = [_front("cust-plugin-inventory", project_id, snapshot_id, commit_sha, "customization"), "# Plugin Inventory [EXTRACTED]", "",
           "One row per custom module and per paid / free plugin. Hooked flows come from the declared wiring (di.xml, events.xml, routes.xml, system.xml); "
           "a row without hooks means the package is not under `vendor/` in this repository.", "",
           "| Name | Vendor | Paid / Free | Enabled | Version | Hooked flows | Page |", "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |"]
    for f in sorted(pkgs, key=lambda x: (x["object_value"].get("tier", ""), x["subject_key"])):
        v = f["object_value"]
        tier = v.get("tier")
        if tier not in {"custom_module", "paid_plugin", "free_plugin"}:
            continue
        name = v.get("name")
        page = f"customizations/custom_modules/{_slug(name)}.md" if tier == "custom_module" else f"customizations/third_party_plugins/{_slug(name)}.md"
        label = {"custom_module": "custom", "paid_plugin": "paid", "free_plugin": "free"}[tier]
        has_page = bool(v.get("hooks")) or tier != "free_plugin"
        inv.append(f"| `{name}` | {_cell(v.get('vendor') or (name.split('_')[0] if '_' in name else '-'))} | {label} | "
                   f"{_cell({True: 'yes', False: 'no'}.get(v.get('enabled'), 'unknown'))} | {_cell(v.get('version') or '-')} | {hooked(v)} | {('`' + page + '`') if has_page else '-'} |")
    pages["customizations/PLUGIN_INVENTORY.md"] = "\n".join(inv) + "\n"

    for f in pkgs:
        v = f["object_value"]
        tier = v.get("tier")
        if tier == "custom_module" and v.get("kind") == "module":
            rel = f"customizations/custom_modules/{_slug(v['name'])}.md"
        elif tier in {"paid_plugin", "free_plugin"} and (v.get("hooks") or tier == "paid_plugin"):
            rel = f"customizations/third_party_plugins/{_slug(v['name'])}.md"
        else:
            continue
        pages[rel] = _render_package_page(project_id, snapshot_id, commit_sha, f, rel)
    return pages


def _render_package_page(project_id: str, snapshot_id: int, commit_sha: str, fact: Dict[str, Any], rel: str) -> str:
    v = fact["object_value"]
    hooks = v.get("hooks") or {}
    title = v.get("name")
    out = [_front(f"cust-{_slug(title)}", project_id, snapshot_id, commit_sha, "customization"), f"# {title} [{(v.get('tier') or '').replace('_', ' ')}] [EXTRACTED]", "",
           "## Purpose", f"- Tier: **{v.get('tier')}** ({_cell(v.get('basis') or 'app/code module')}; confidence: {v.get('confidence', 'declared')})",
           f"- Package: `{_cell(v.get('name'))}` version `{_cell(v.get('version') or 'n/a')}`; module `{_cell(v.get('module') or v.get('name'))}`; "
           f"enabled in app/etc/config.php: **{ {True: 'yes', False: 'no'}.get(v.get('enabled'), 'unknown') }**",
           f"- Evidence: `{fact['evidence_span']}`", ""]
    if not hooks:
        out += ["_No plugin files under `vendor/` in this repository: only manifest-level facts are known (no hooks, routes or admin config)._", ""]
    else:
        out += ["## Hooked Core Classes", ""]
        plugs = [h for h in hooks.get("plugins", []) if "target_method" in h]
        if plugs:
            out += ["| Core class | Method | Kind | Plugin | Area | Evidence |", "| :--- | :--- | :--- | :--- | :--- | :--- |"]
            out += [f"| `{h['target']}` | `{h['target_method']}` | {h['kind']} | `{h['plugin_class']}::{h['plugin_method']}` | {h['area']} | `{h['span']}` |" for h in plugs[:40]]
        else:
            declared = [h for h in hooks.get("plugins", []) if "target_method" not in h]
            out += [f"- `{h['target']}` plugin `{h.get('plugin_class')}` (area {h['area']}, sortOrder {h.get('sortOrder')}) `{h['span']}`" for h in declared[:20]] or ["- none"]
        if hooks.get("observers"):
            out += ["", "### Observers", ""] + [f"- event `{o['event']}` -> `{o['observer']}` (area {o['area']}{', disabled' if o['disabled'] else ''}) `{o['span']}`" for o in hooks["observers"][:20]]
        if hooks.get("routes"):
            out += ["", "### Routes", ""] + [f"- `{r.get('front_name') or r['route']}` (area {r['area']}) `{r['span']}`" for r in hooks["routes"][:20]]
        if hooks.get("webapi"):
            out += ["", "### Web API", ""] + [f"- `{w['route']}` roles {w.get('roles') or 'none declared'} `{w['span']}`" for w in hooks["webapi"][:20]]
        out += ["", "## Admin Configs", ""]
        out += [f"- `{c['path']}` ({_cell(c.get('label') or '')}; type {c.get('type')}; default `{c.get('default')}`) `{c['span']}`" for c in hooks.get("config_paths", [])[:30]] or ["- none found"]
        out += ["", "## DB Tables", ""]
        out += [f"- `{t['table']}` columns {', '.join(t['columns'][:8]) or '?'}; NOT NULL: {', '.join(t['not_null'][:6]) or '-'} `{t['span']}`" for t in hooks.get("db_tables", [])[:20]] or ["- none"]
    cases = v.get("qa_checklist") or []
    out += ["", "## QA Test Cases", ""]
    out += [f"{i}. {c['case']} (`{c['evidence']}`)" for i, c in enumerate(cases[:30], 1)] or ["- No hooks were extracted, so no plugin-specific case can be derived."]
    return "\n".join(out) + "\n"
