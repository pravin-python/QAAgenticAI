from __future__ import annotations

"""Which template file a storefront theme really renders (Magento theme fallback).

A template is named by its module and path (`Magento_Newsletter::subscribe.phtml`). Magento looks for it in the live
theme, then in each parent theme, then in the module. Seen live (car): the researcher cited
`Mgs/mgsblank/Magento_Newsletter/templates/subscribe.phtml`, but the live theme `Mgs/unero` has its own copy. A value is
only right when the file the live theme renders holds it.

The live theme is site configuration (database), not code: set it per project in `testgen.yaml` (`theme: Vendor/name`)
or with `--theme`. When it is not set, every theme in `app/design/frontend` is a candidate and a value must hold in the
file each of them renders.
"""

import os
import re
import xml.etree.ElementTree as ET
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_THEME_REG = re.compile(r"ComponentRegistrar::THEME\s*,\s*['\"]frontend/([A-Za-z0-9_]+/[A-Za-z0-9_]+)['\"]")
_MODULE_NAME = re.compile(r"^[A-Z][A-Za-z0-9]*_[A-Z][A-Za-z0-9]*$")


# ----------------------------------------------------------------------------------------------------------------------
# project setting
# ----------------------------------------------------------------------------------------------------------------------
def config_path() -> Path:
    return Path(os.getenv("QA_TESTGEN_CONFIG") or Path(__file__).resolve().parents[3] / "testgen.yaml")


def configured_theme(project_id: str) -> Optional[str]:
    """`projects.<id>.theme` from testgen.yaml, e.g. `Mgs/unero`; None when the file or the key is missing."""
    path = config_path()
    if not path.is_file():
        return None
    try:
        import yaml

        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return None
    theme = (((data.get("projects") or {}).get(project_id) or {}).get("theme") or "").strip()
    return theme or None


def _host(url: str) -> str:
    from urllib.parse import urlsplit

    u = (url or "").strip()
    if u and "://" not in u:
        u = "https://" + u
    try:
        host = (urlsplit(u).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def project_for_url(url: str) -> Optional[str]:
    """The project whose `projects.<id>.sites` in testgen.yaml lists the URL's host (`www.` ignored); None when no project
    or more than one does."""
    path = config_path()
    host = _host(url)
    if not host or not path.is_file():
        return None
    try:
        import yaml

        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return None
    hits = [pid for pid, conf in (data.get("projects") or {}).items()
            if any(_host(s) == host for s in ((conf or {}).get("sites") or []))]
    return hits[0] if len(hits) == 1 else None


def config_issues(path: Optional[Path] = None) -> List[str]:
    """Plain-language problems in `testgen.yaml` that make `project_for_url` silently wrong instead of loudly wrong:
    right now, only "two projects list the same site host" (seen live: `car` and `mycarspares` both listing
    mycarspares.co.uk, which made `project_for_url` return None for that host with no sign of why). Empty when the
    file is missing, unreadable or clean -- call this once at CLI startup / `testgen-lint-config` to surface it."""
    p = path or config_path()
    if not p.is_file():
        return []
    try:
        import yaml

        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        return [f"{p}: could not be parsed as YAML ({type(exc).__name__}: {exc})"]
    by_host: Dict[str, List[str]] = {}
    for pid, conf in (data.get("projects") or {}).items():
        for s in (conf or {}).get("sites") or []:
            h = _host(s)
            if h:
                by_host.setdefault(h, []).append(pid)
    issues = []
    for host, pids in by_host.items():
        if len(set(pids)) > 1:
            issues.append(f"host {host!r} is listed under projects {', '.join(sorted(set(pids)))}: "
                          f"project_for_url('{host}') cannot tell them apart and returns None until the duplicate is "
                          f"removed from one project's `sites`")
    return issues


# ----------------------------------------------------------------------------------------------------------------------
# themes in the repository
# ----------------------------------------------------------------------------------------------------------------------
def _parent_of(repo: Any, theme_dir: str) -> Optional[str]:
    text = "\n".join(repo.lines(f"{theme_dir}/theme.xml") or [])
    if not text:
        return None
    try:
        node = ET.fromstring(text).find("parent")
    except ET.ParseError:
        m = re.search(r"<parent>\s*([^<\s]+)\s*</parent>", text)
        return m.group(1) if m else None
    if node is None:
        return None
    return (node.text or "").strip() or None


@lru_cache(maxsize=8)
def _themes(repo_key: Tuple[str, ...]) -> Dict[str, Dict[str, Any]]:
    from src.qa_gen.agentic.context_checks import _repo_from_key

    repo = _repo_from_key(repo_key)
    out: Dict[str, Dict[str, Any]] = {}
    for xml in repo.glob("app/design/frontend/*/*/theme.xml"):
        d = xml.rsplit("/", 1)[0]
        name = "/".join(d.split("/")[-2:])
        out[name] = {"dir": d, "parent": _parent_of(repo, d), "custom": True}
    for reg in repo.glob("vendor/*/*/registration.php"):
        m = _THEME_REG.search("\n".join(repo.lines(reg) or []))
        if m and m.group(1) not in out:
            d = reg.rsplit("/", 1)[0]
            out[m.group(1)] = {"dir": d, "parent": _parent_of(repo, d), "custom": False}
    return out


def themes(repo: Any) -> Dict[str, Dict[str, Any]]:
    from src.qa_gen.agentic.context_checks import repo_key

    return _themes(repo_key(repo)) if repo.repo_dir is not None else {}


def chain(theme: str, repo: Any) -> List[str]:
    """The theme, its parent, grandparent ... (stops on a loop or an unknown parent)."""
    known = themes(repo)
    out: List[str] = []
    t: Optional[str] = theme
    while t and t in known and t not in out:
        out.append(t)
        t = known[t]["parent"]
    return out


def candidate_themes(repo: Any, configured: Optional[str]) -> List[str]:
    """The configured live theme, else every custom storefront theme (each store may use another one)."""
    known = themes(repo)
    if configured:
        return [configured] if configured in known else []
    custom = sorted(t for t, v in known.items() if v["custom"])
    return custom or sorted(known)


# ----------------------------------------------------------------------------------------------------------------------
# template identity and fallback
# ----------------------------------------------------------------------------------------------------------------------
KO_PREFIX = "web/template/"
_KO_REF = re.compile(r"^([A-Z][A-Za-z0-9]*_[A-Z][A-Za-z0-9]*)/([\w./-]+?)(?:\.html)?$")


def ko_template_id(ref: str) -> Optional[Tuple[str, str]]:
    """A Knockout template reference as JS components and jsLayout write it (`Vendor_Module/path/name`) ->
    (Module, 'web/template/path/name.html'), the id `template_id` gives the file; None for anything else."""
    m = _KO_REF.match((ref or "").strip())
    if not m or m.group(2).startswith(("js/", "web/")):
        return None
    return m.group(1), f"{KO_PREFIX}{m.group(2)}.html"


def template_id(path: str, repo: Any) -> Optional[Tuple[str, str]]:
    """(Module_Name, path inside templates/) for a storefront template file in a theme or a module; else None.
    A Knockout template (`<Module>/web/template/x.html` in a theme, `view/<area>/web/template/x.html` in a module) gets
    (Module_Name, 'web/template/x.html'), so theme overrides of KO templates are found the same way."""
    from src.qa_gen.agentic.context_checks import _module_dirs, repo_key

    p = path.replace("\\", "/").lstrip("/")
    for info in themes(repo).values():
        prefix = info["dir"] + "/"
        if p.startswith(prefix):
            parts = p[len(prefix):].split("/")
            if len(parts) >= 3 and _MODULE_NAME.match(parts[0]) and parts[1] == "templates":
                return parts[0], "/".join(parts[2:])
            if len(parts) >= 4 and _MODULE_NAME.match(parts[0]) and parts[1:3] == ["web", "template"] and p.endswith(".html"):
                return parts[0], KO_PREFIX + "/".join(parts[3:])
            return None
    if repo.repo_dir is None:
        return None
    for name, d in _module_dirs(repo_key(repo)).items():
        for area in ("frontend", "base"):
            prefix = f"{d}/view/{area}/templates/"
            if p.startswith(prefix):
                return name, p[len(prefix):]
            ko = f"{d}/view/{area}/{KO_PREFIX}"
            if p.startswith(ko) and p.endswith(".html"):
                return name, KO_PREFIX + p[len(ko):]
    return None


def _in_theme(rel: str) -> str:
    """Where a template id's file sits inside `<theme>/<Module>/` and inside `<module>/view/<area>/`."""
    return rel if rel.startswith(KO_PREFIX) else f"templates/{rel}"


def rendered_file(tid: Tuple[str, str], theme: str, repo: Any) -> Optional[str]:
    """The file `theme` renders for the template: first hit in the theme chain, then the module's frontend, then base."""
    from src.qa_gen.agentic.context_checks import _module_dirs, repo_key

    module, rel = tid
    known = themes(repo)
    inner = _in_theme(rel)
    for t in chain(theme, repo):
        f = f"{known[t]['dir']}/{module}/{inner}"
        if repo.exists(f):
            return f
    d = _module_dirs(repo_key(repo)).get(module)
    for area in ("frontend", "base"):
        if d and repo.exists(f"{d}/view/{area}/{inner}"):
            return f"{d}/view/{area}/{inner}"
    return None
