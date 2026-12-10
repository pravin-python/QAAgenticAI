"""Which other code changes the layout block that renders a cited template (Magento).

A requirement may cite the template of a block (for example the header search form, block `top.search`) while the
behaviour the task asks about comes from another module that hooks into that block in its layout XML: it adds a JS
widget as a child (MGS InstantSearch adds its own suggestion dropdown), replaces the template (Wyomind's autocomplete
sets its own form.mini.phtml), or removes the block. This module finds those hooks, without the LLM, so the checker can
send the researcher to read them.

Scope: storefront layout XML of enabled modules (app/etc/config.php) and of the live theme chain. Plain children added by
Magento core modules (for example the "Advanced Search" link) are kept as information only; a hook counts as a change of
behaviour when it replaces or removes the block, or adds a child that runs a JS component.
"""
from __future__ import annotations

import re
import xml.parsers.expat
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple

_ENABLED = re.compile(r"['\"]([A-Za-z0-9]+_[A-Za-z0-9]+)['\"]\s*=>\s*([01])")
_JS_IN_TEMPLATE = re.compile(r"x-magento-init|data-mage-init|data-bind=\"scope:|jsLayout")


def enabled_modules(repo: Any) -> Optional[Dict[str, bool]]:
    """Module name -> enabled, from app/etc/config.php; None when the file is not there (then every module counts)."""
    lines = repo.lines("app/etc/config.php")
    if lines is None:
        return None
    return {m: v == "1" for m, v in _ENABLED.findall("\n".join(lines))}


def _layout_files(repo: Any, theme_list: Tuple[str, ...]) -> List[Tuple[str, str, str]]:
    """(path, owner module, origin) of every storefront layout file that can apply. origin: 'module' or 'theme:<name>'."""
    from src.qa_gen.agentic.context_checks import _module_dirs, repo_key
    from src.qa_gen.agentic.themes import chain, themes
    from src.retrieval.path_state import is_inactive_path

    out: List[Tuple[str, str, str]] = []
    enabled = enabled_modules(repo)
    for name, d in sorted(_module_dirs(repo_key(repo)).items()):
        if enabled is not None and not enabled.get(name, False):
            continue
        for area in ("frontend", "base"):
            for f in repo.glob(f"{d}/view/{area}/layout/*.xml"):
                if not is_inactive_path(f):
                    out.append((f, name, "module"))
    known = themes(repo)
    seen: set = set()
    for live in theme_list:
        for t in chain(live, repo):
            if t in seen or t not in known:
                continue
            seen.add(t)
            for f in repo.glob(f"{known[t]['dir']}/*_*/layout/*.xml"):
                module = f[len(known[t]["dir"]) + 1:].split("/", 1)[0]
                if enabled is not None and not enabled.get(module, True):
                    continue
                if not is_inactive_path(f):
                    out.append((f, module, f"theme:{t}"))
    return out


def _full_template(template: str, module: str) -> str:
    return template if "::" in template else f"{module}::{template}"


class _Walker:
    """Expat walk of one layout file: block declarations by template, and every referenceBlock with what it does."""

    def __init__(self, path: str, module: str, origin: str) -> None:
        self.path, self.module, self.origin = path, module, origin
        self.handle = path.rsplit("/", 1)[-1][:-4]
        self.declared: List[Dict[str, Any]] = []      # {name, template, line}
        self.hooks: List[Dict[str, Any]] = []         # {block, line, kind, ...}
        self._stack: List[Tuple[str, Dict[str, str], int]] = []
        self._text: List[str] = []
        self._refs: List[Tuple[Dict[str, Any], int]] = []  # open referenceBlock hooks (innermost last) and their depth

    @property
    def _ref(self) -> Optional[Dict[str, Any]]:
        return self._refs[-1][0] if self._refs else None

    def start(self, tag: str, attrs: Dict[str, str], line: int) -> None:
        self._text = []
        depth = len(self._stack)
        if tag == "block" and attrs.get("name") and attrs.get("template") and self._ref is None:
            self.declared.append({"name": attrs["name"], "template": _full_template(attrs["template"], self.module), "line": line,
                                  "class": attrs.get("class")})
        if tag == "referenceBlock" and attrs.get("name"):
            hook = {"block": attrs["name"], "file": self.path, "line": line, "module": self.module, "origin": self.origin,
                    "handle": self.handle, "replaces_template": None, "removes": attrs.get("remove") == "true"
                    or attrs.get("display") == "false", "children": [], "js_components": [], "ifconfig": [], "js_items": []}
            if attrs.get("template"):
                hook["replaces_template"] = _full_template(attrs["template"], self.module)
            self.hooks.append(hook)
            self._refs.append((hook, depth))
        elif self._ref is not None:
            if attrs.get("ifconfig"):
                self._ref["ifconfig"].append(attrs["ifconfig"])
            if tag == "block":
                self._ref["children"].append({"name": attrs.get("name"), "class": attrs.get("class"), "line": line,
                                              "template": _full_template(attrs["template"], self.module) if attrs.get("template") else None})
        self._stack.append((tag, attrs, line))

    def end(self, tag: str) -> None:
        tag_open, attrs, line = self._stack.pop()
        text = "".join(self._text).strip()
        self._text = []
        if self._ref is not None:
            in_set_template = any(t == "action" and a.get("method") == "setTemplate" for t, a, _ in self._stack)
            if tag == "argument" and attrs.get("name") == "template" and text and (
                    in_set_template or any(t == "arguments" for t, _, _ in self._stack)):
                self._ref["replaces_template"] = _full_template(text, self.module)
            if tag == "item" and attrs.get("name") == "component" and text:
                self._ref["js_components"].append(text)
            if tag == "item" and attrs.get("name") and text:  # jsLayout leaf: component, template, config strings
                path = tuple(a.get("name", "") for t, a, _ in self._stack if t == "item")
                self._ref["js_items"].append({"path": path, "name": attrs["name"], "value": text, "line": line})
        if self._refs and len(self._stack) == self._refs[-1][1]:
            self._refs.pop()

    def text(self, data: str) -> None:
        self._text.append(data)


def _walk(repo: Any, path: str, module: str, origin: str) -> Optional[_Walker]:
    lines = repo.lines(path)
    if not lines:
        return None
    w = _Walker(path, module, origin)
    p = xml.parsers.expat.ParserCreate()
    p.StartElementHandler = lambda tag, attrs: w.start(tag, attrs, p.CurrentLineNumber)
    p.EndElementHandler = w.end
    p.CharacterDataHandler = w.text
    try:
        p.Parse("\n".join(lines), True)
    except xml.parsers.expat.ExpatError:
        return None
    return w


@lru_cache(maxsize=8)
def _index(key: Tuple[str, ...], theme_list: Tuple[str, ...]) -> Dict[str, Any]:
    from src.qa_gen.agentic.context_checks import _repo_from_key

    repo = _repo_from_key(key)
    by_template: Dict[str, List[Dict[str, Any]]] = {}
    hooks: Dict[str, List[Dict[str, Any]]] = {}
    for path, module, origin in _layout_files(repo, theme_list):
        w = _walk(repo, path, module, origin)
        if w is None:
            continue
        for d in w.declared:
            by_template.setdefault(d["template"], []).append({**d, "file": path, "module": module})
        for h in w.hooks:
            hooks.setdefault(h["block"], []).append(h)
    return {"by_template": by_template, "hooks": hooks}


def _child_has_js(repo: Any, child: Dict[str, Any]) -> bool:
    from src.qa_gen.agentic.context_checks import _module_dirs, repo_key

    tpl = child.get("template")
    if not tpl or "::" not in tpl:
        return False
    module, rel = tpl.split("::", 1)
    d = _module_dirs(repo_key(repo)).get(module)
    for area in ("frontend", "base"):
        lines = repo.lines(f"{d}/view/{area}/templates/{rel}") if d else None
        if lines and _JS_IN_TEMPLATE.search("\n".join(lines)):
            return True
    return False


def block_hooks(repo: Any, cited_path: str, theme_list: List[str]) -> List[Dict[str, Any]]:
    """Layout hooks from other modules on the block(s) that render the cited template. Each hook says what it does and
    whether it changes behaviour (`changes_behaviour`): it replaces or removes the block, or adds a child running JS."""
    from src.qa_gen.agentic.context_checks import repo_key
    from src.qa_gen.agentic.themes import template_id

    if repo.repo_dir is None or not repo.head_matches:
        return []
    tid = template_id(cited_path, repo)
    if tid is None:
        return []
    full = f"{tid[0]}::{tid[1]}"
    idx = _index(repo_key(repo), tuple(theme_list))
    declared = idx["by_template"].get(full, [])
    names = sorted({d["name"] for d in declared})
    out: List[Dict[str, Any]] = []
    for name in names:
        declaring_files = {d["file"] for d in declared if d["name"] == name}
        for h in idx["hooks"].get(name, []):
            if h["file"] in declaring_files or h["module"] == tid[0] and h["origin"] == "module":
                continue
            replaces = h["replaces_template"] if h["replaces_template"] and h["replaces_template"] != full else None
            js_children = [c for c in h["children"] if _child_has_js(repo, c)]
            changes = bool(replaces or h["removes"] or h["js_components"] or js_children)
            parts = []
            if replaces:
                parts.append(f"replaces the template with {replaces}")
            if h["removes"]:
                parts.append("removes the block")
            if h["js_components"]:
                parts.append("adds JS " + ", ".join(dict.fromkeys(c for c in h["js_components"] if c != "uiComponent")))
            plain = [c for c in h["children"] if c not in js_children]
            if js_children:
                parts.append("adds " + ", ".join(f"{c['class'] or c['name']} ({c['template']})" for c in js_children))
            if plain and not changes:
                parts.append("adds " + ", ".join(str(c["class"] or c["name"]) for c in plain))
            out.append({
                "block": name, "template": full, "hook": f"{h['file']}:{h['line']}", "file": h["file"], "module": h["module"],
                "origin": h["origin"], "handle": h["handle"], "ifconfig": sorted(set(h["ifconfig"])),
                "what": "; ".join(parts) or "references the block", "changes_behaviour": changes,
                "components": js_layout_components(h.get("js_items") or []),
                "child_templates": sorted({c["template"] for c in h["children"] if c.get("template")}),
            })
    return out


def js_layout_components(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """jsLayout components of a hook: {key, component, template, config: {name: string}, line}, in file order. `config`
    holds the strings under the component's `config` item (selectors such as `inputSelector`), `template` the KO
    template the layout sets for it (it wins over the component's own `defaults.template`)."""
    out: List[Dict[str, Any]] = []
    for it in items:
        if it["name"] != "component":
            continue
        base = tuple(it["path"])
        comp: Dict[str, Any] = {"key": base[-1] if base else "", "component": it["value"], "template": None, "config": {},
                                "line": it["line"], "depth": len(base)}
        for other in items:
            p = tuple(other["path"])
            if p == base and other["name"] == "template":
                comp["template"] = other["value"]
            elif p == base + ("config",):
                if other["name"] == "template":
                    comp["template"] = other["value"]
                else:
                    comp["config"][other["name"]] = other["value"]
        out.append(comp)
    return out


def module_dir_of(hook: Dict[str, Any], repo: Any) -> str:
    """The folder whose files count as 'this module' when deciding if a requirement already cites the hook's code."""
    from src.qa_gen.agentic.context_checks import _module_dirs, repo_key

    if hook["origin"].startswith("theme:"):
        return hook["file"].rsplit("/layout/", 1)[0]
    return _module_dirs(repo_key(repo)).get(hook["module"], hook["file"].rsplit("/view/", 1)[0])
