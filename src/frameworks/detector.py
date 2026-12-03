from __future__ import annotations

"""
Deterministic framework detection. No LLM: manifests, lock files and marker files already say
which framework a repository uses. Every fact carries its evidence (file:line) and says how
the version was obtained (lock file, constraint, or not at all).
"""

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

SKIP_DIRS = {
    ".git", "node_modules", "vendor", "generated", "var", "pub", "dist", "build",
    ".venv", "venv", "__pycache__", ".idea", ".tox", "target", "bower_components",
}
MAX_DEPTH = 3
MAX_MANIFEST_BYTES = 6_000_000  # composer.lock / package-lock.json can be large

# Packages whose presence in composer require identifies Magento.
MAGENTO_PACKAGES = (
    "magento/product-community-edition",
    "magento/product-enterprise-edition",
    "magento/magento-cloud-metapackage",
    "magento/magento2-base",
    "magento/framework",
)
MAGENTO_VERSION_PACKAGES = (
    "magento/product-community-edition",
    "magento/product-enterprise-edition",
    "magento/magento2-base",
    "magento/framework",
)
MAGENTO_COMPOSER_TYPES = {"magento2-module", "magento2-theme", "magento2-component", "magento2-language"}


@dataclass
class FrameworkFact:
    framework: str  # machine name, e.g. "magento2"
    display: str
    sub_root: str = "."
    role: str = "project"  # project | module | theme | library
    version: Optional[str] = None
    version_source: str = "none"  # lockfile | constraint | marker | none
    edition: Optional[str] = None
    language: Optional[str] = None
    evidence: List[str] = field(default_factory=list)
    secondary: Dict[str, str] = field(default_factory=dict)

    @property
    def major_minor(self) -> Optional[str]:
        if not self.version:
            return None
        m = re.search(r"(\d+)\.(\d+)", self.version)
        return f"{m.group(1)}.{m.group(2)}" if m else None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "framework": self.framework,
            "display": self.display,
            "sub_root": self.sub_root,
            "role": self.role,
            "version": self.version,
            "major_minor": self.major_minor,
            "version_source": self.version_source,
            "edition": self.edition,
            "language": self.language,
            "evidence": list(self.evidence),
            "secondary": dict(self.secondary),
        }


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------
def _read(path: Path) -> Optional[str]:
    try:
        if path.stat().st_size > MAX_MANIFEST_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _find_line(text: str, needle: str) -> Optional[int]:
    for idx, line in enumerate(text.splitlines(), start=1):
        if needle in line:
            return idx
    return None


def _rel(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def _evidence(root: Path, path: Path, text: Optional[str], needle: str) -> str:
    rel = _rel(root, path)
    if text is not None:
        line = _find_line(text, needle)
        if line:
            return f"{rel}:{line}"
    return f"{rel}:1"


def _sub_root_of(root: Path, manifest: Path) -> str:
    parent = manifest.parent.relative_to(root).as_posix()
    return parent if parent else "."


def _json_load(text: Optional[str]) -> Dict[str, Any]:
    if not text:
        return {}
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def walk_manifests(root: Path, names: Iterable[str]) -> List[Path]:
    """Find manifest files by name up to MAX_DEPTH, skipping dependency and build folders."""
    wanted = set(names)
    found: List[Path] = []

    def visit(directory: Path, depth: int) -> None:
        try:
            entries = sorted(directory.iterdir(), key=lambda p: p.name)
        except OSError:
            return
        for entry in entries:
            if entry.is_file() and entry.name in wanted:
                found.append(entry)
            elif entry.is_dir() and depth < MAX_DEPTH and entry.name not in SKIP_DIRS:
                visit(entry, depth + 1)

    visit(root, 0)
    return found


def _pin_from_constraint(constraint: str) -> Optional[str]:
    """Best version from a range such as '^2.4', '~2.4.6', '>=2.4,<2.5', '2.4.7-p1'. Returns the lower bound."""
    m = re.search(r"(\d+(?:\.\d+){0,3}(?:-p\d+)?)", constraint or "")
    return m.group(1) if m else None


def _composer_lock_version(lock: Dict[str, Any], names: Iterable[str]) -> Tuple[Optional[str], Optional[str]]:
    packages = list(lock.get("packages", [])) + list(lock.get("packages-dev", []))
    by_name = {p.get("name"): p for p in packages if isinstance(p, dict)}
    for name in names:
        pkg = by_name.get(name)
        if pkg and pkg.get("version"):
            return str(pkg["version"]).lstrip("vV"), name
    return None, None


# ----------------------------------------------------------------------
# PHP / composer
# ----------------------------------------------------------------------
def _detect_composer(root: Path, manifest: Path) -> List[FrameworkFact]:
    text = _read(manifest)
    data = _json_load(text)
    if not data:
        return []
    require: Dict[str, str] = {}
    require.update(data.get("require") or {})
    require.update(data.get("require-dev") or {})
    pkg_type = data.get("type") or ""
    sub_root = _sub_root_of(root, manifest)
    lock_path = manifest.parent / "composer.lock"
    lock_text = _read(lock_path) if lock_path.exists() else None
    lock = _json_load(lock_text)
    facts: List[FrameworkFact] = []

    # Magento 2 / Adobe Commerce
    has_magento_pkg = any(p in require for p in MAGENTO_PACKAGES) or any(p.startswith("magento/module-") for p in require)
    marker = (manifest.parent / "registration.php").exists() and (manifest.parent / "etc" / "module.xml").exists()
    if pkg_type in MAGENTO_COMPOSER_TYPES or has_magento_pkg or marker:
        role = {"magento2-module": "module", "magento2-theme": "theme", "magento2-language": "library"}.get(
            pkg_type, "module" if marker and not has_magento_pkg else "project"
        )
        fact = FrameworkFact("magento2", "Magento 2 / Adobe Commerce", sub_root, role, language="php")
        evidence_needle = next((p for p in MAGENTO_PACKAGES if p in require), None) or pkg_type or "registration"
        fact.evidence.append(_evidence(root, manifest, text, evidence_needle if evidence_needle != "registration" else '"name"'))
        if "magento/product-enterprise-edition" in require:
            fact.edition = "adobe-commerce"
        elif "magento/product-community-edition" in require:
            fact.edition = "community"
        elif "magento/magento-cloud-metapackage" in require:
            fact.edition = "cloud"
        version, pkg = _composer_lock_version(lock, MAGENTO_VERSION_PACKAGES)
        if version:
            fact.version, fact.version_source = version, "lockfile"
            fact.evidence.append(_evidence(root, lock_path, lock_text, f'"name": "{pkg}"'))
        else:
            for pkg_name in MAGENTO_VERSION_PACKAGES:
                if pkg_name in require:
                    pin = _pin_from_constraint(require[pkg_name])
                    if pin:
                        fact.version, fact.version_source = pin, "constraint"
                        break
        fact.secondary.update(_magento_frontend(root, manifest.parent, require))
        facts.append(fact)

    if "laravel/framework" in require:
        fact = FrameworkFact("laravel", "Laravel", sub_root, "project", language="php")
        fact.evidence.append(_evidence(root, manifest, text, "laravel/framework"))
        version, _ = _composer_lock_version(lock, ["laravel/framework"])
        if version:
            fact.version, fact.version_source = version, "lockfile"
            fact.evidence.append(_evidence(root, lock_path, lock_text, '"name": "laravel/framework"'))
        else:
            fact.version = _pin_from_constraint(require["laravel/framework"])
            fact.version_source = "constraint" if fact.version else "none"
        facts.append(fact)

    for pkg_name, key, display in (
        ("shopware/core", "shopware6", "Shopware 6"),
        ("shopware/platform", "shopware6", "Shopware 6"),
        ("shopware/storefront", "shopware6", "Shopware 6"),
        ("symfony/framework-bundle", "symfony", "Symfony"),
        ("drupal/core", "drupal", "Drupal"),
        ("johnpbloch/wordpress", "wordpress", "WordPress"),
    ):
        if pkg_name in require:
            fact = FrameworkFact(key, display, sub_root, "project", language="php")
            fact.evidence.append(_evidence(root, manifest, text, pkg_name))
            version, _ = _composer_lock_version(lock, [pkg_name])
            if version:
                fact.version, fact.version_source = version, "lockfile"
            else:
                fact.version = _pin_from_constraint(require[pkg_name])
                fact.version_source = "constraint" if fact.version else "none"
            facts.append(fact)
    return facts


def _magento_frontend(root: Path, base: Path, require: Dict[str, str]) -> Dict[str, str]:
    """Which storefront stack a Magento project or theme uses: hyva | luma | unknown."""
    stacks = set()
    if any(name.startswith("hyva-themes/") for name in require):
        stacks.add("hyva")
    for theme_xml in base.rglob("theme.xml"):
        if any(part in SKIP_DIRS for part in theme_xml.relative_to(base).parts):
            continue
        text = _read(theme_xml) or ""
        m = re.search(r"<parent>\s*([^<\s]+)\s*</parent>", text)
        parent = m.group(1).lower() if m else ""
        if parent.startswith("hyva/"):
            stacks.add("hyva")
        elif parent in {"magento/blank", "magento/luma"}:
            stacks.add("luma")
    if not stacks and (
        any((base / "app" / "design").glob("frontend/*/*")) or (base / "view" / "frontend" / "requirejs-config.js").exists()
    ):
        stacks.add("luma")
    if not stacks:
        return {}
    # Both stacks in one project is real (a migration in progress); do not pick one silently.
    return {"frontend": "mixed" if len(stacks) > 1 else next(iter(stacks))}


def hyva_theme_dirs(repo_dir: Path) -> List[str]:
    """Relative directories of themes that are Hyva-based (their RequireJS / Knockout / LESS are not used)."""
    result: List[str] = []
    for theme_xml in repo_dir.rglob("theme.xml"):
        rel_parts = theme_xml.relative_to(repo_dir).parts
        if any(part in SKIP_DIRS for part in rel_parts):
            continue
        text = _read(theme_xml) or ""
        m = re.search(r"<parent>\s*([^<\s]+)\s*</parent>", text)
        composer = _json_load(_read(theme_xml.parent / "composer.json"))
        requires_hyva = any(str(k).startswith("hyva-themes/") for k in (composer.get("require") or {}))
        if (m and m.group(1).lower().startswith("hyva/")) or requires_hyva:
            result.append(theme_xml.parent.relative_to(repo_dir).as_posix())
    return result


# ----------------------------------------------------------------------
# Node / JavaScript
# ----------------------------------------------------------------------
NODE_FRAMEWORKS = (
    ("@shopify/hydrogen", "shopify", "Shopify (Hydrogen)", "typescript"),
    ("@shopify/shopify-app-remix", "shopify", "Shopify App (Remix)", "typescript"),
    ("@shopify/shopify-api", "shopify", "Shopify App", "typescript"),
    ("next", "nextjs", "Next.js", "javascript"),
    ("@angular/core", "angular", "Angular", "typescript"),
    ("@nestjs/core", "nestjs", "NestJS", "typescript"),
    ("vue", "vue", "Vue", "javascript"),
    ("react", "react", "React", "javascript"),
    ("express", "express", "Express", "javascript"),
)


def _detect_node(root: Path, manifest: Path) -> List[FrameworkFact]:
    text = _read(manifest)
    data = _json_load(text)
    if not data:
        return []
    deps: Dict[str, str] = {}
    deps.update(data.get("devDependencies") or {})
    deps.update(data.get("dependencies") or {})
    sub_root = _sub_root_of(root, manifest)
    lock_path = manifest.parent / "package-lock.json"
    lock_text = _read(lock_path) if lock_path.exists() else None
    lock = _json_load(lock_text)
    lock_packages = lock.get("packages") if isinstance(lock.get("packages"), dict) else {}
    facts: List[FrameworkFact] = []
    for pkg, key, display, language in NODE_FRAMEWORKS:
        if pkg not in deps:
            continue
        # next implies react: report the meta-framework, and react only if it stands alone
        if key == "react" and "next" in deps:
            continue
        fact = FrameworkFact(key, display, sub_root, "project", language=language)
        fact.evidence.append(_evidence(root, manifest, text, f'"{pkg}"'))
        locked = (lock_packages.get(f"node_modules/{pkg}") or {}).get("version")
        if locked:
            fact.version, fact.version_source = str(locked), "lockfile"
            fact.evidence.append(_evidence(root, lock_path, lock_text, f'"node_modules/{pkg}"'))
        else:
            fact.version = _pin_from_constraint(deps[pkg])
            fact.version_source = "constraint" if fact.version else "none"
        facts.append(fact)
    return facts


# ----------------------------------------------------------------------
# Python
# ----------------------------------------------------------------------
PY_FRAMEWORKS = (("django", "django", "Django"), ("flask", "flask", "Flask"), ("fastapi", "fastapi", "FastAPI"))


def _py_pin(text: str, pkg: str) -> Tuple[Optional[str], str]:
    pattern = re.compile(rf"(?im)^\s*['\"]?{re.escape(pkg)}['\"]?\s*(?:\[[^\]]*\])?\s*(==|>=|~=|<=|>|<|=)?\s*([0-9][^\s,;'\"#]*)?")
    for m in pattern.finditer(text):
        op, ver = m.group(1), m.group(2)
        if ver:
            return ver, "lockfile" if op == "==" else "constraint"
    return None, "none"


def _detect_python(root: Path, manifest: Path) -> List[FrameworkFact]:
    text = _read(manifest) or ""
    sub_root = _sub_root_of(root, manifest)
    facts: List[FrameworkFact] = []
    lowered = text.lower()
    for pkg, key, display in PY_FRAMEWORKS:
        if not re.search(rf"(?im)(^|[\s'\"\[,]){pkg}(?![\w-])", lowered):
            continue
        # pyproject mentions can be in unrelated text; require a dependency-looking line
        if manifest.name == "pyproject.toml" and not re.search(rf"(?im)['\"]{pkg}\b|^\s*{pkg}\s*=", lowered):
            continue
        fact = FrameworkFact(key, display, sub_root, "project", language="python")
        fact.evidence.append(_evidence(root, manifest, text, pkg if pkg in text else pkg.capitalize()))
        ver, source = _py_pin(text, pkg)
        if ver:
            fact.version, fact.version_source = ver, source
        if key == "django" and (manifest.parent / "manage.py").exists():
            fact.evidence.append(_rel(root, manifest.parent / "manage.py") + ":1")
        facts.append(fact)
    return facts


# ----------------------------------------------------------------------
# Java, Ruby, WordPress
# ----------------------------------------------------------------------
def _detect_java(root: Path, manifest: Path) -> List[FrameworkFact]:
    text = _read(manifest) or ""
    sub_root = _sub_root_of(root, manifest)
    if manifest.name == "pom.xml" and "spring-boot" in text:
        fact = FrameworkFact("spring-boot", "Spring Boot", sub_root, "project", language="java")
        fact.evidence.append(_evidence(root, manifest, text, "spring-boot"))
        m = re.search(
            r"<artifactId>spring-boot-starter-parent</artifactId>\s*<version>([^<\s]+)</version>", text
        )
        if m:
            fact.version, fact.version_source = m.group(1), "constraint"
        return [fact]
    if manifest.name in {"build.gradle", "build.gradle.kts"} and "org.springframework.boot" in text:
        fact = FrameworkFact("spring-boot", "Spring Boot", sub_root, "project", language="java")
        fact.evidence.append(_evidence(root, manifest, text, "org.springframework.boot"))
        m = re.search(r"org\.springframework\.boot['\"]?\)?\s*(?:version)?\s*['\"]([0-9][^'\"]*)['\"]", text)
        if m:
            fact.version, fact.version_source = m.group(1), "constraint"
        return [fact]
    return []


def _detect_ruby(root: Path, manifest: Path) -> List[FrameworkFact]:
    text = _read(manifest) or ""
    if not re.search(r"(?m)^\s*gem\s+['\"]rails['\"]", text):
        return []
    fact = FrameworkFact("rails", "Ruby on Rails", _sub_root_of(root, manifest), "project", language="ruby")
    fact.evidence.append(_evidence(root, manifest, text, "rails"))
    lock = manifest.parent / "Gemfile.lock"
    lock_text = _read(lock) if lock.exists() else None
    m = re.search(r"(?m)^\s{4}rails \(([^)]+)\)", lock_text or "")
    if m:
        fact.version, fact.version_source = m.group(1), "lockfile"
        fact.evidence.append(_evidence(root, lock, lock_text, "    rails ("))
    else:
        m2 = re.search(r"(?m)^\s*gem\s+['\"]rails['\"]\s*,\s*['\"]([^'\"]+)['\"]", text)
        if m2:
            fact.version, fact.version_source = _pin_from_constraint(m2.group(1)), "constraint"
    return [fact]


def _detect_wordpress(root: Path) -> List[FrameworkFact]:
    facts: List[FrameworkFact] = []
    for marker in walk_manifests(root, ["wp-config.php", "wp-config-sample.php"]):
        base = marker.parent
        fact = FrameworkFact("wordpress", "WordPress", _sub_root_of(root, marker), "project", language="php")
        fact.evidence.append(_rel(root, marker) + ":1")
        version_file = base / "wp-includes" / "version.php"
        vtext = _read(version_file) if version_file.exists() else None
        m = re.search(r"\$wp_version\s*=\s*'([^']+)'", vtext or "")
        if m:
            fact.version, fact.version_source = m.group(1), "marker"
            fact.evidence.append(_evidence(root, version_file, vtext, "$wp_version"))
        facts.append(fact)
        break
    return facts


def _detect_shopify_markers(root: Path) -> List[FrameworkFact]:
    """Detect Shopify Liquid themes (`config/settings_schema.json` + Liquid) and Shopify apps (`shopify.app.toml`)."""
    facts: List[FrameworkFact] = []
    for toml in walk_manifests(root, ["shopify.app.toml"]):
        sub_root = _sub_root_of(root, toml)
        text = _read(toml) or ""
        fact = FrameworkFact("shopify", "Shopify App", sub_root, "project", language="javascript")
        fact.evidence.append(_rel(root, toml) + ":1")
        m = re.search(r'api_version\s*=\s*"([^"]+)"', text)
        if m:
            fact.version, fact.version_source = m.group(1), "marker"
        fact.secondary["kind"] = "app"
        facts.append(fact)
    for schema in walk_manifests(root, ["settings_schema.json"]):
        if schema.parent.name != "config":
            continue
        theme_root = schema.parent.parent
        has_liquid = (theme_root / "layout" / "theme.liquid").exists() or any(theme_root.glob("sections/*.liquid"))
        if not has_liquid:
            continue
        sub_root = theme_root.relative_to(root).as_posix() or "."
        fact = FrameworkFact("shopify", "Shopify Theme (Liquid)", sub_root, "theme", language="liquid")
        fact.evidence.append(_rel(root, schema) + ":1")
        if (theme_root / "layout" / "theme.liquid").exists():
            fact.evidence.append(_rel(root, theme_root / "layout" / "theme.liquid") + ":1")
        fact.secondary["kind"] = "theme"
        facts.append(fact)
    return facts


# ----------------------------------------------------------------------
# Entry points
# ----------------------------------------------------------------------
def detect_frameworks(repo_dir: Path) -> List[FrameworkFact]:
    """All frameworks found in the repository, one fact per (framework, sub_root)."""
    root = Path(repo_dir)
    found: List[FrameworkFact] = []

    for manifest in walk_manifests(root, ["composer.json"]):
        found.extend(_detect_composer(root, manifest))
    for manifest in walk_manifests(root, ["package.json"]):
        found.extend(_detect_node(root, manifest))
    for manifest in walk_manifests(root, ["requirements.txt", "pyproject.toml", "Pipfile"]):
        found.extend(_detect_python(root, manifest))
    for manifest in walk_manifests(root, ["pom.xml", "build.gradle", "build.gradle.kts"]):
        found.extend(_detect_java(root, manifest))
    for manifest in walk_manifests(root, ["Gemfile"]):
        found.extend(_detect_ruby(root, manifest))
    found.extend(_detect_wordpress(root))
    found.extend(_detect_shopify_markers(root))

    # A Magento module with no composer.json: marker files only
    if not any(f.framework == "magento2" for f in found):
        for reg in walk_manifests(root, ["registration.php"]):
            if (reg.parent / "etc" / "module.xml").exists():
                fact = FrameworkFact("magento2", "Magento 2 / Adobe Commerce", _sub_root_of(root, reg), "module", language="php")
                fact.evidence.append(_rel(root, reg) + ":1")
                fact.evidence.append(_rel(root, reg.parent / "etc" / "module.xml") + ":1")
                fact.version_source = "none"
                fact.secondary.update(_magento_frontend(root, reg.parent, {}))
                found.append(fact)
                break

    merged: Dict[Tuple[str, str], FrameworkFact] = {}
    for fact in found:
        key = (fact.framework, fact.sub_root)
        existing = merged.get(key)
        if existing is None:
            merged[key] = fact
        else:
            for ev in fact.evidence:
                if ev not in existing.evidence:
                    existing.evidence.append(ev)
            if not existing.version and fact.version:
                existing.version, existing.version_source = fact.version, fact.version_source
    return sorted(merged.values(), key=lambda f: (f.sub_root, f.framework))


def is_magento(facts: Iterable[FrameworkFact]) -> bool:
    return any(f.framework == "magento2" for f in facts)


def framework_facts(
    facts: Iterable[FrameworkFact],
    project_id: str,
    snapshot_id: int,
    commit_sha: str,
) -> List[Dict[str, Any]]:
    """Rows for the `facts` table (fact_type = 'framework')."""
    rows: List[Dict[str, Any]] = []
    for f in facts:
        fid = "fact_fw_" + hashlib.sha256(f"{f.framework}:{f.sub_root}".encode()).hexdigest()[:18]
        first = f.evidence[0] if f.evidence else "repository:1"
        rows.append(
            {
                "fact_id": fid,
                "project_id": project_id,
                "snapshot_id": snapshot_id,
                "fact_type": "framework",
                "subject_key": f.framework,
                "predicate": f"detected_in:{f.sub_root}",
                "object_value": f.to_dict(),
                "evidence_unit_id": None,
                "evidence_span": f"{first}@{commit_sha[:10]}",
                "confidence_tag": "EXTRACTED",
                "scope": f.sub_root,
            }
        )
    return rows


def describe(f: FrameworkFact) -> str:
    """One line for PROJECT_OVERVIEW.md."""
    version = f.version or "version unknown"
    suffix = {"lockfile": "", "constraint": " (from constraint, not locked)", "marker": "", "none": " (no version evidence)"}.get(
        f.version_source, ""
    )
    extra = f", edition {f.edition}" if f.edition else ""
    stack = f", storefront {f.secondary['frontend']}" if f.secondary.get("frontend") else ""
    where = "" if f.sub_root == "." else f" in `{f.sub_root}`"
    return f"- **{f.display}** {version}{suffix}{extra}{stack}, {f.role}{where} [{f.evidence[0] if f.evidence else 'n/a'}]"


def from_dict(value: Dict[str, Any]) -> FrameworkFact:
    """Rebuild a FrameworkFact from the `object_value` stored in the facts table."""
    return FrameworkFact(
        framework=value.get("framework", "unknown"),
        display=value.get("display") or value.get("framework", "unknown"),
        sub_root=value.get("sub_root", "."),
        role=value.get("role", "project"),
        version=value.get("version"),
        version_source=value.get("version_source", "none"),
        edition=value.get("edition"),
        language=value.get("language"),
        evidence=list(value.get("evidence") or []),
        secondary=dict(value.get("secondary") or {}),
    )


def describe_value(value: Dict[str, Any], evidence_span: Optional[str] = None) -> str:
    fact = from_dict(value)
    if not fact.evidence and evidence_span:
        fact.evidence.append(evidence_span)
    return describe(fact)
