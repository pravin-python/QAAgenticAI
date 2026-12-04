from __future__ import annotations

"""
Framework pack registry: which sites count as official for a framework, which topics a pack must
cover, and where a pack lives on disk.

The seed lists are a starting point that a person must review. The research agents never discover
"official" sites by web search; they only read hosts listed here (plus links on those same hosts).
Extra or corrected seeds can be added without code changes in `<DATA_DIR>/framework_seeds.yaml`.
"""

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import yaml

from src.config import AppSettings, get_settings


@dataclass(frozen=True)
class FrameworkSeed:
    framework: str
    display_name: str
    doc_roots: List[str]
    allow_domains: List[str]
    standards_urls: List[str] = field(default_factory=list)
    notes: str = ""
    # For shared hosts (github.com, raw.githubusercontent.com) only these path prefixes count as official,
    # for example {"github.com": ["/magento/"]}. A host listed here is never allowed as a whole.
    allow_paths: Dict[str, List[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class Topic:
    topic_id: str
    title: str
    feeds: List[str]
    key_questions: List[str]


# One researcher per topic, all in a single parallel batch (see docs/architecture/archive/04).
TOPICS: List[Topic] = [
    Topic("architecture", "Architecture, request lifecycle, areas/scopes, module anatomy", ["architecture/"], [
        "What is the folder and module structure of a project or module in this framework?",
        "How does a request travel from entry point to response (routing, middleware, controllers, views)?",
        "Which areas, scopes or environments change behaviour, and how?",
    ]),
    Topic("standards", "Coding standard, naming, official linter rule sets", ["standards/", "rules.yaml"], [
        "What is the official coding standard and where is it published?",
        "Which naming and structure conventions are mandatory?",
        "Which official linter or static-analysis rule sets exist and how are they run?",
    ]),
    Topic("wiring", "Declarative wiring: every config file that links code, exact syntax, merge/override order", ["wiring/", "wiring_spec.yaml"], [
        "Which files declare relationships between code (routes, dependency injection, events, templates, config)?",
        "What is the exact syntax of each, and in what order are they merged or overridden?",
    ]),
    Topic("customization", "Sanctioned customization mechanisms, and what counts as a wrong customization", ["customization/", "rules.yaml"], [
        "Which extension mechanisms does the framework officially support and when is each correct?",
        "Which practices does the documentation say to avoid (core edits, overrides that break upgrades)?",
    ]),
    Topic("data", "Data layer, schema and migrations", ["architecture/"], [
        "How are models, schema and migrations defined and applied?",
        "Which files or commands describe the database structure?",
    ]),
    Topic("frontend", "Frontend: templates, assets, client-side module system", ["wiring/"], [
        "How are templates resolved and overridden?",
        "How are JavaScript/CSS assets declared, built and loaded?",
    ]),
    Topic("testing", "Testing conventions and test tooling", ["testing/"], [
        "Which test types and tools does the framework document (unit, integration, functional)?",
        "How are tests run, and what fixtures or test utilities exist?",
    ]),
    Topic("security", "Security and performance guidance", ["security/", "rules.yaml"], [
        "Which security practices does the official documentation require (input handling, auth, CSRF, output escaping)?",
        "Which performance practices are documented (caching, indexing, query patterns)?",
    ]),
    Topic("oracles", "Generated code, CLI tools and runtime oracles", ["oracles.md"], [
        "Which CLI commands print the effective configuration, routes, plugins or modules of a running install?",
        "Which generated artifacts exist and where are they written?",
    ]),
    Topic("upgrade", "Changes and deprecations for the detected version", ["upgrade/"], [
        "What changed in this version compared with the previous one (breaking changes, deprecations)?",
        "What must be re-tested after upgrading to or from this version?",
    ]),
]


_SEEDS: Dict[str, FrameworkSeed] = {}


def register_seed(seed: FrameworkSeed) -> None:
    _SEEDS[seed.framework] = seed


def _builtin(framework: str, display: str, roots: List[str], domains: List[str], standards: Optional[List[str]] = None, notes: str = "",
             paths: Optional[Dict[str, List[str]]] = None) -> None:
    register_seed(FrameworkSeed(framework, display, roots, domains, standards or [], notes, paths or {}))


_builtin(
    "magento2", "Magento 2 / Adobe Commerce",
    ["https://developer.adobe.com/commerce/php/development/", "https://developer.adobe.com/commerce/frontend-core/", "https://developer.adobe.com/commerce/php/best-practices/"],
    ["developer.adobe.com", "experienceleague.adobe.com"],
    ["https://github.com/magento/magento-coding-standard"],
    "GitHub is limited to the magento, AdobeDocs and adobe-commerce organisations (allow_paths). Review before relying on it.",
    {
        "github.com": ["/magento/", "/adobedocs/", "/adobe-commerce/"],
        "raw.githubusercontent.com": ["/magento/", "/adobedocs/", "/adobe-commerce/"],
    },
)
_builtin("laravel", "Laravel", ["https://laravel.com/docs"], ["laravel.com"], [], "")
_builtin("symfony", "Symfony", ["https://symfony.com/doc/current/index.html"], ["symfony.com"], ["https://symfony.com/doc/current/contributing/code/standards.html"])
_builtin("drupal", "Drupal", ["https://www.drupal.org/docs/develop", "https://api.drupal.org"], ["www.drupal.org", "drupal.org", "api.drupal.org"], ["https://www.drupal.org/docs/develop/standards"])
_builtin("wordpress", "WordPress", ["https://developer.wordpress.org/"], ["developer.wordpress.org", "make.wordpress.org"], ["https://developer.wordpress.org/coding-standards/"])
_builtin("django", "Django", ["https://docs.djangoproject.com/en/stable/"], ["docs.djangoproject.com"], ["https://docs.djangoproject.com/en/stable/internals/contributing/writing-code/coding-style/"])
_builtin("flask", "Flask", ["https://flask.palletsprojects.com/"], ["flask.palletsprojects.com"])
_builtin("fastapi", "FastAPI", ["https://fastapi.tiangolo.com/"], ["fastapi.tiangolo.com"])
_builtin("nextjs", "Next.js", ["https://nextjs.org/docs"], ["nextjs.org"])
_builtin("react", "React", ["https://react.dev/learn"], ["react.dev"])
_builtin("vue", "Vue", ["https://vuejs.org/guide/introduction.html"], ["vuejs.org"], ["https://vuejs.org/style-guide/"])
_builtin("angular", "Angular", ["https://angular.dev/overview"], ["angular.dev"], ["https://angular.dev/style-guide"])
_builtin("nestjs", "NestJS", ["https://docs.nestjs.com/"], ["docs.nestjs.com"])
_builtin("express", "Express", ["https://expressjs.com/en/guide/routing.html"], ["expressjs.com"])
_builtin("spring-boot", "Spring Boot", ["https://docs.spring.io/spring-boot/"], ["docs.spring.io"])
_builtin("rails", "Ruby on Rails", ["https://guides.rubyonrails.org/"], ["guides.rubyonrails.org"])
_builtin(
    "shopify", "Shopify (Liquid / Hydrogen / Apps)",
    ["https://shopify.dev/docs/storefronts/themes", "https://shopify.dev/docs/apps", "https://shopify.dev/docs/api/liquid"],
    ["shopify.dev"],
    ["https://shopify.dev/docs/storefronts/themes/best-practices"],
)
_builtin(
    "shopware6", "Shopware 6",
    ["https://developer.shopware.com/docs/guides/", "https://developer.shopware.com/docs/concepts/"],
    ["developer.shopware.com"],
    ["https://developer.shopware.com/docs/guides/plugins/plugins/plugin-fundamentals/"],
)


def _merge_yaml_seeds(settings: AppSettings) -> None:
    path = settings.resolved_data_dir / "framework_seeds.yaml"
    if not path.exists():
        return
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return
    for name, entry in (data.get("frameworks") or {}).items():
        if not isinstance(entry, dict):
            continue
        register_seed(
            FrameworkSeed(
                framework=str(name),
                display_name=str(entry.get("display_name") or name),
                doc_roots=list(entry.get("doc_roots") or []),
                allow_domains=list(entry.get("allow_domains") or []),
                standards_urls=list(entry.get("standards_urls") or []),
                notes=str(entry.get("notes") or ""),
                allow_paths={str(h): [str(p).lower() for p in ps] for h, ps in (entry.get("allow_paths") or {}).items()},
            )
        )


def get_seed(framework: str, settings: Optional[AppSettings] = None) -> Optional[FrameworkSeed]:
    _merge_yaml_seeds(settings or get_settings())
    return _SEEDS.get(framework)


def known_frameworks() -> List[str]:
    return sorted(_SEEDS)


_VERSION = re.compile(r"(\d+)(?:\.(\d+))?")


def major_minor(version: Optional[str]) -> str:
    """'2.4.7-p3' -> '2.4', '11.x' -> '11', None -> 'latest'. Packs are shared per major.minor."""
    if not version:
        return "latest"
    m = _VERSION.search(str(version))
    if not m:
        return "latest"
    return f"{m.group(1)}.{m.group(2)}" if m.group(2) is not None else m.group(1)


def pack_id(framework: str, version: Optional[str]) -> str:
    """Pseudo-project id of a pack in PostgreSQL. `FRAMEWORK_PACK_PREFIX` (default `_fw_`) lets the tests use a different
    prefix, so running them inside the real database can never overwrite a real pack's index."""
    import os

    ver = major_minor(version).replace(".", "_")
    prefix = os.environ.get("FRAMEWORK_PACK_PREFIX") or getattr(get_settings(), "framework_pack_prefix", None) or "_fw_"
    return f"{prefix}{re.sub(r'[^a-z0-9]+', '_', framework.lower()).strip('_')}_{ver}"


def pack_dir(framework: str, version: Optional[str], settings: Optional[AppSettings] = None) -> Path:
    s = settings or get_settings()
    return s.wiki_dir / "_frameworks" / framework / major_minor(version)


def pages_dir(framework: str, version: Optional[str], settings: Optional[AppSettings] = None) -> Path:
    s = settings or get_settings()
    return s.raw_dir / "_frameworks" / framework / major_minor(version) / "pages"
