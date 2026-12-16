from __future__ import annotations

"""Stage 2 (Explorer): the evidence pack, computed by code before the model runs. No LLM.

Why: the explorer used most of its rate-limited turns to rediscover facts that code can compute exactly (which file the
live theme renders, where a form goes under the default configuration, which templates a page's layout places, which JS
widget really draws a popup, which button opens a hidden form), and two runs found different subsets of them. The pack
gives every run the same facts with citations, so the model only chooses and explains.

Per requirement (`build_pack`):
* templates: the live copies of the templates it cites and of the templates its pages' layout places (`page_templates`);
* elements, each with a stable `eid` (`<file>:<line>`, `#n` added for a second element on the same line), locators,
  constraints, label, `shown_when`, form and citation;
* forms with their action branches (`form_actions`): condition, URL, page, layout handle, and whether the default
  configuration takes the branch (admin settings resolved through config.xml);
* JS widgets bound to its fields (`widget_bindings`): data-mage-init aliases through requirejs-config, layout hooks on
  the block that add components selecting the field, the Knockout template a component draws and its root elements;
* toggles (`toggles_for`): inline functions that show a hidden ancestor of an element, and the elements that call them.

Everything is derived from the code mirror at the KB commit (Magento layout XML, theme fallback, requirejs-config,
config.xml); nothing is specific to one page or feature. Output order is deterministic (sorted), and results are
cached per repository key.
"""

import json
import re
from functools import lru_cache
from typing import Any, Dict, Iterable, List, Optional, Tuple

from src.qa_gen.agentic.context_checks import _CITE_PARTS, RepoAtCommit, _module_dirs, _repo_from_key, repo_key
from src.qa_gen.agentic.explore_checks import (_CONFIG_COND, _element_conditions, _live_copy, branch_taken_by_default,
                                               code_added_handles, code_handle_applies, config_defaults, is_template,
                                               page_handle)
from src.qa_gen.agentic.models import ContextBrief
from src.qa_gen.agentic.ui_scan import (_parse_compound, compound_matches, conditions_at_line, locators_for, match_locator,
                                        php_expression, scan_text)

MAX_TEMPLATES_PER_PAGE = 400
MAX_HOPS = 3
_HANDLE = re.compile(r"^[a-z0-9]+(?:_[a-z0-9]+)+$")
_KO_REF = re.compile(r"^[A-Z][A-Za-z0-9]*_[A-Z][A-Za-z0-9]*/[\w./-]+$")
_MODULE_REF = re.compile(r"^([A-Z][A-Za-z0-9]*_[A-Z][A-Za-z0-9]*)::(.+)$")
_TOGGLE_OPS = ("toggleClass", "addClass", "removeClass", "show", "hide", "toggle", "slideToggle", "slideDown", "slideUp",
               "fadeIn", "fadeOut", "fadeToggle", "css")
_ELEMENT_KEEP = ("tag", "id", "name", "type", "role", "classes", "text", "title", "placeholder", "aria_label", "label", "form",
                 "href", "method", "action", "onclick", "mage_init", "constraints", "aria", "disabled", "hidden_initially",
                 "inside_hidden", "ancestors", "data_bind", "testid", "testid_attr", "value", "text_computed", "depth")


# ----------------------------------------------------------------------------------------------------------------------
# repository access (one RepoAtCommit per key, so file reads are cached across calls)
# ----------------------------------------------------------------------------------------------------------------------
@lru_cache(maxsize=8)
def _repo(key: Tuple[str, ...]) -> RepoAtCommit:
    return _repo_from_key(key)


def _key(repo: RepoAtCommit) -> Tuple[str, ...]:
    return repo_key(repo)


def _text(repo: RepoAtCommit, path: str) -> Optional[str]:
    lines = repo.lines(path)
    return None if lines is None else "\n".join(lines) + "\n"


@lru_cache(maxsize=4096)
def _scan_cached(key: Tuple[str, ...], path: str) -> Tuple[Dict[str, Any], ...]:
    raw = _text(_repo(key), path)
    return tuple(scan_text(raw, path)) if raw is not None else ()


def _scan(repo: RepoAtCommit, path: str) -> List[Dict[str, Any]]:
    if repo.repo_dir is None:
        raw = _text(repo, path)
        return scan_text(raw, path) if raw is not None else []
    return list(_scan_cached(_key(repo), path))


def clear_caches() -> None:
    """Forget cached scans and indexes (tests that change files between calls)."""
    for f in (_repo, _scan_cached, _layout_index, _requirejs_map, _live_templates, _dynamic_handles, _created_blocks_cached):
        f.cache_clear()


def _cite(path: str, a: int, b: int, commit: str) -> str:
    return f"{path}:{a}-{b}@{(commit or '')[:10]}"


# ----------------------------------------------------------------------------------------------------------------------
# elements with stable ids
# ----------------------------------------------------------------------------------------------------------------------
def element_ids(path: str, elements: List[Dict[str, Any]]) -> List[str]:
    """`<path>:<line>` per element; the second and later elements starting on the same line get `#2`, `#3` ..."""
    seen: Dict[int, int] = {}
    out = []
    for e in elements:
        n = seen.get(e["line"], 0) + 1
        seen[e["line"]] = n
        out.append(f"{path}:{e['line']}" + (f"#{n}" if n > 1 else ""))
    return out


def eid_parts(eid: str) -> Tuple[str, int, int]:
    """(path, line, n) of an eid."""
    base, _, n = eid.partition("#")
    path, _, line = base.rpartition(":")
    return path, int(line or 0), int(n or 1)


def element_record(path: str, el: Dict[str, Any], eid: str, commit: str) -> Dict[str, Any]:
    """The pack's view of one scanned element: what a target needs, plus its locators (best first) and citation."""
    rec: Dict[str, Any] = {"eid": eid, "file": path, "line": el["line"]}
    for k in _ELEMENT_KEEP:
        v = el.get(k)
        if v not in (None, [], {}, "", False):
            rec[k] = v
    conds = _element_conditions(el)
    if conds:
        rec["shown_when"] = conds
    rec["locators"] = [o["playwright"] for o in (el.get("locators") or locators_for(el))][:4]
    rec["citation"] = _cite(path, el["line"], el["line"], commit)
    return rec


def _records(repo: RepoAtCommit, path: str) -> List[Dict[str, Any]]:
    els = _scan(repo, path)
    return [element_record(path, e, eid, repo.commit) for e, eid in zip(els, element_ids(path, els))]


def _find_element(repo: RepoAtCommit, path: str, element: Any) -> Optional[Dict[str, Any]]:
    """A scanned element of `path` given as a scan dict, an eid or a line number."""
    els = _scan(repo, path)
    if isinstance(element, dict):
        line, n = element.get("line"), 1
        if element.get("eid"):
            _, line, n = eid_parts(element["eid"])
    elif isinstance(element, str):
        _, line, n = eid_parts(element)
    else:
        line, n = int(element), 1
    same = [e for e in els if e["line"] == line]
    if isinstance(element, dict) and element.get("tag"):
        tagged = [e for e in same if e["tag"] == element["tag"]]
        same = tagged or same
    return same[n - 1] if len(same) >= n else (same[0] if same else None)


def _eid_of(repo: RepoAtCommit, path: str, el: Dict[str, Any]) -> str:
    els = _scan(repo, path)
    for e, eid in zip(els, element_ids(path, els)):
        if e["line"] == el["line"] and e["tag"] == el["tag"] and e.get("id") == el.get("id"):
            return eid
    return f"{path}:{el['line']}"


# ----------------------------------------------------------------------------------------------------------------------
# live files
# ----------------------------------------------------------------------------------------------------------------------
def live_file(path: str, repo: RepoAtCommit, themes: List[str]) -> str:
    """The file the live theme renders for a template path (the path itself when it is already live, not a template, or
    when the candidate themes do not all render the same other file: see `explore_checks._live_copy`)."""
    return (_live_copy(path, repo, themes) if themes else None) or path


def _tid_files(tid: Tuple[str, str], repo: RepoAtCommit, themes: List[str]) -> List[str]:
    """Every distinct file the candidate themes render for a template id, in candidate order: one file when a theme is
    configured or when all candidates agree; with no theme configured, each store's own copy (none is picked)."""
    from src.qa_gen.agentic.themes import rendered_file

    out: List[str] = []
    for t in themes or [""]:
        f = rendered_file(tid, t, repo)
        if f and f not in out:
            out.append(f)
    return out


def _template_ref_tid(ref: str, module: str) -> Optional[Tuple[str, str]]:
    """`Vendor_Module::path.phtml`, `path.phtml` (of the layout file's module) or a KO `Vendor_Module/path` -> id."""
    from src.qa_gen.agentic.themes import ko_template_id

    ref = (ref or "").strip()
    m = _MODULE_REF.match(ref)
    if m:
        return m.group(1), m.group(2)
    if _KO_REF.match(ref):
        return ko_template_id(ref)
    if ref.endswith((".phtml", ".html")) and "/" not in ref.split("::")[0][:1] and module:
        return module, ref
    return None


# ----------------------------------------------------------------------------------------------------------------------
# layout: handle -> templates
# ----------------------------------------------------------------------------------------------------------------------
class _LayoutWalk:
    """Expat walk of one layout file: templates (block / referenceBlock / argument / KO item), jsLayout components,
    <update handle>, removed blocks."""

    def __init__(self, path: str, module: str) -> None:
        self.path, self.module = path, module
        self.templates: List[Dict[str, Any]] = []
        self.components: List[Dict[str, Any]] = []
        self.updates: List[str] = []
        self.removed: List[str] = []
        self._stack: List[Tuple[str, Dict[str, str], int]] = []
        self._text: List[str] = []

    def _block(self) -> Optional[str]:
        for t, a, _ in reversed(self._stack):
            if t in ("block", "referenceBlock") and a.get("name"):
                return a["name"]
        return None

    def start(self, tag: str, attrs: Dict[str, str], line: int) -> None:
        self._text = []
        if tag in ("block", "referenceBlock") and attrs.get("template"):
            self.templates.append({"ref": attrs["template"], "block": attrs.get("name"), "line": line})
        if tag in ("referenceBlock", "referenceContainer") and (attrs.get("remove") == "true"):
            self.removed.append(attrs.get("name") or "")
        if tag == "remove" and attrs.get("name"):
            self.removed.append(attrs["name"])
        if tag == "update" and attrs.get("handle"):
            self.updates.append(attrs["handle"])
        self._stack.append((tag, attrs, line))

    def end(self, tag: str) -> None:
        _, attrs, line = self._stack.pop()
        text = "".join(self._text).strip()
        self._text = []
        if not text:
            return
        if tag == "argument" and attrs.get("name") == "template":
            self.templates.append({"ref": text, "block": self._block(), "line": line})
        elif tag == "item" and attrs.get("name") == "template" and _KO_REF.match(text):
            self.templates.append({"ref": text, "block": self._block(), "line": line, "ko": True})
        elif tag == "item" and attrs.get("name") == "component" and text != "uiComponent":
            self.components.append({"component": text, "block": self._block(), "line": line})

    def text(self, data: str) -> None:
        self._text.append(data)


def _walk_layout(repo: RepoAtCommit, path: str, module: str) -> Optional[_LayoutWalk]:
    import xml.parsers.expat

    lines = repo.lines(path)
    if not lines:
        return None
    w = _LayoutWalk(path, module)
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
def _layout_index(key: Tuple[str, ...], themes: Tuple[str, ...]) -> Dict[str, Any]:
    """handle -> {templates: [{tid, block, cite, origin}], components: [...], updates: [...], removed: [...]} over the
    storefront layout of enabled modules and the live theme chain."""
    from src.qa_gen.agentic.layout_blocks import _layout_files

    repo = _repo(key)
    out: Dict[str, Dict[str, Any]] = {}
    for path, module, origin in sorted(_layout_files(repo, themes)):
        w = _walk_layout(repo, path, module)
        if w is None:
            continue
        h = out.setdefault(path.rsplit("/", 1)[-1][:-4], {"templates": [], "components": [], "updates": [], "removed": []})
        for t in w.templates:
            tid = _template_ref_tid(t["ref"], module)
            if tid:
                h["templates"].append({"tid": tid, "block": t["block"], "cite": _cite(path, t["line"], t["line"], repo.commit),
                                       "origin": origin})
        for c in w.components:
            h["components"].append({**c, "cite": _cite(path, c["line"], c["line"], repo.commit)})
        h["updates"] += [u for u in w.updates if u not in h["updates"]]
        h["removed"] += [r for r in w.removed if r and r not in h["removed"]]
    return out


def _dynamic_handles(key: Tuple[str, ...]) -> Dict[str, Dict[str, Any]]:
    """Layout handles that PHP code adds at run time, each {cite, only_for} (`explore_checks.code_added_handles`:
    commented-out calls left out; `only_for` the full action names the adding file gates on). Such a handle can apply to
    any page it is not gated away from (seen: an observer adding a search handle on every page)."""
    return code_added_handles(key)


_dynamic_handles.cache_clear = code_added_handles.cache_clear  # type: ignore[attr-defined]


def resolve_handle(page_or_handle: str, repo: RepoAtCommit, base_url: Optional[str] = None) -> Tuple[Optional[str], str]:
    """(layout handle, how it was found) for a URL path or a handle name. The home page `/` uses the front name of the
    `web/default/front` default (config.xml)."""
    x = (page_or_handle or "").strip()
    if not x:
        return None, ""
    if "/" not in x and _HANDLE.match(x):
        return x, "given"
    path = x.split("?")[0]
    if path.strip("/") == "":
        front = [d for d in config_defaults(["getValue('web/default/front')"], repo) if d.get("default")]
        if len(front) == 1:
            h = page_handle(f"/{front[0]['default']}/", base_url, repo)
            if h:
                return h, f"home page: web/default/front = {front[0]['default']!r} ({front[0].get('code')})"
        return None, "home page: no web/default/front default"
    h = page_handle(path, base_url, repo)
    return (h, "route") if h else (None, "")


def _handle_closure(handle: str, idx: Dict[str, Any]) -> List[Tuple[str, bool]]:
    """(handle, page_wide) in order: the page handle and its <update> includes, then `default` and its includes."""
    out: List[Tuple[str, bool]] = []

    def add(h: str, wide: bool) -> None:
        if any(h == x for x, _ in out):
            return
        out.append((h, wide))
        for u in (idx.get(h) or {}).get("updates", []):
            add(u, wide)

    add(handle, False)
    add("default", True)
    return out


def page_template_entries(page_or_handle: str, repo: RepoAtCommit, themes: List[str],
                          base_url: Optional[str] = None) -> List[Dict[str, Any]]:
    """Templates placed on a page, with where they come from: {file (live), tid, handle, page_wide, via, cite}.
    `via`: layout (block template), jsLayout (KO template item), component (a jsLayout component's defaults.template),
    added_by_code (a handle PHP adds at run time, unless its file gates it to other full action names). With several
    candidate themes (none configured) each distinct copy of a template is listed. Blocks removed by the page's own
    handles are left out; blocks a code-added handle removes stay, with `maybe_removed_by` (that handle may not be added:
    a setting or the request decides)."""
    if repo.repo_dir is None or not repo.head_matches:
        return []
    handle, _ = resolve_handle(page_or_handle, repo, base_url)
    if not handle:
        return []
    key = _key(repo)
    idx = _layout_index(key, tuple(themes))
    closure = _handle_closure(handle, idx)
    dyn = _dynamic_handles(key)
    code_added: set = set()
    for h in sorted(dyn):
        if h in idx and not any(h == x for x, _ in closure) and code_handle_applies(dyn[h], handle):
            for x, _ in _handle_closure(h, idx):  # the handle and its <update> includes
                if x != "default" and not any(x == y for y, _ in closure):
                    code_added.add(x)
                    closure.append((x, True))
    # removals of the page's own layout are certain; a code-added handle may not be added at all (settings, request), so
    # the blocks it removes stay, marked `maybe_removed_by`
    removed = {r for h, _ in closure if h not in code_added for r in (idx.get(h) or {}).get("removed", [])}
    maybe_removed = {}
    for h in sorted(code_added):
        for r in (idx.get(h) or {}).get("removed", []):
            maybe_removed.setdefault(r, h)
    out: List[Dict[str, Any]] = []
    seen: set = set()
    for h, wide in closure:
        entry = idx.get(h) or {}
        via_code = h in code_added
        for t in entry.get("templates", []):
            if t["block"] and t["block"] in removed:
                continue
            for f in _tid_files(t["tid"], repo, themes):
                if f in seen:
                    continue
                seen.add(f)
                row = {"file": f, "tid": list(t["tid"]), "handle": h, "page_wide": wide, "cite": t["cite"],
                       "via": "added_by_code" if via_code else ("jsLayout" if t["tid"][1].startswith("web/template/") else "layout")}
                if t["block"] and t["block"] in maybe_removed:
                    row["maybe_removed_by"] = maybe_removed[t["block"]]
                out.append(row)
        for c in entry.get("components", []):
            kos = [_component_template(repo, js, themes) for js in js_files(c["component"], repo, themes)]
            for f in [f for ko in kos if ko for f in ko[0]]:
                if f in seen:
                    continue
                seen.add(f)
                out.append({"file": f, "tid": None, "handle": h, "page_wide": wide, "cite": c["cite"],
                            "via": "component", "component": c["component"]})
        if len(out) >= MAX_TEMPLATES_PER_PAGE:
            break
    # templates the placed templates render through blocks they create in PHP (one level down)
    for row in list(out):
        if len(out) >= MAX_TEMPLATES_PER_PAGE:
            break
        for tid, line in created_block_templates(row["file"], repo):
            for f in _tid_files(tid, repo, themes):
                if f in seen:
                    continue
                seen.add(f)
                out.append({"file": f, "tid": list(tid), "handle": row["handle"], "page_wide": row["page_wide"],
                            "cite": _cite(row["file"], line, line, repo.commit), "via": "created_by_code",
                            "created_in": row["file"]})
    return out


_CREATE_BLOCK = re.compile(r"""createBlock\(\s*(?:['"]\\?([A-Za-z_][\w\\]*)['"]|\\?([A-Za-z_][\w\\]*)::class)""")
_SET_TEMPLATE = re.compile(r"""setTemplate\(\s*['"]([^'"]+\.p?html)['"]\s*\)""")
_CLASS_TEMPLATE = re.compile(r"""(?:\$_template\s*=\s*|setTemplate\(\s*)['"]([^'"]+\.phtml)['"]""")


def _class_template(cls: str, repo: RepoAtCommit) -> Optional[Tuple[str, str]]:
    """(template ref, module) a block class sets for itself (`protected $_template = '...'` or `$this->setTemplate(...)`
    in its file), for a class of a module of the code (`Vendor\\Module\\Block\\X` -> <module dir>/Block/X.php)."""
    parts = [p for p in cls.strip("\\").split("\\") if p]
    if len(parts) < 3:
        return None
    module = f"{parts[0]}_{parts[1]}"
    d = _module_dirs(repo_key(repo)).get(module)
    if not d:
        return None
    m = _CLASS_TEMPLATE.search("\n".join(repo.lines(f"{d}/{'/'.join(parts[2:])}.php") or []))
    return (m.group(1), module) if m else None


@lru_cache(maxsize=2048)
def _created_blocks_cached(key: Tuple[str, ...], path: str) -> Tuple[Tuple[Tuple[str, str], int], ...]:
    repo = _repo(key)
    from src.qa_gen.agentic.themes import template_id

    own = template_id(path, repo)
    out: List[Tuple[Tuple[str, str], int]] = []
    for n, line in enumerate(repo.lines(path) or [], 1):
        for m in _CREATE_BLOCK.finditer(line):
            cls = m.group(1) or m.group(2)
            chained = _SET_TEMPLATE.search(line[m.end():])
            got = (chained.group(1), (own or ("", ""))[0]) if chained else _class_template(cls, repo)
            tid = _template_ref_tid(got[0], got[1] or cls.replace("\\", "_")) if got else None
            if tid and (tid, n) not in out:
                out.append((tid, n))
    return tuple(out)


def created_block_templates(path: str, repo: RepoAtCommit) -> List[Tuple[Tuple[str, str], int]]:
    """Templates a template renders through blocks it creates in PHP (`$block->getLayout()->createBlock('...\\Name')`,
    optionally `->setTemplate('X::y.phtml')`): (template id, line of the createBlock call). Layout XML never names them, so
    without this the fields they draw (a register form's first and last name, date of birth, gender) are on no page (seen
    live: the registration form mapped without its name fields)."""
    if repo.repo_dir is None or not is_template(path):
        return []
    return list(_created_blocks_cached(_key(repo), path))


def page_templates(page_or_handle: str, repo: RepoAtCommit, themes: List[str]) -> List[str]:
    """Live template files placed on a page (URL path or layout handle): its handle and <update> includes first, then
    `default`, then handles PHP adds at run time; disabled modules left out; each through the live theme fallback;
    jsLayout / component Knockout templates included."""
    return [e["file"] for e in page_template_entries(page_or_handle, repo, themes)]


def handles_placing(path: str, repo: RepoAtCommit, themes: List[str]) -> List[str]:
    """Layout handles that place a template (by its template id), sorted."""
    from src.qa_gen.agentic.themes import template_id

    tid = template_id(path, repo)
    if tid is None or repo.repo_dir is None:
        return []
    idx = _layout_index(_key(repo), tuple(themes))
    return sorted(h for h, e in idx.items() if any(tuple(t["tid"]) == tid for t in e["templates"]))


# ----------------------------------------------------------------------------------------------------------------------
# JS: requirejs aliases, component files, Knockout templates
# ----------------------------------------------------------------------------------------------------------------------
def _object_body(text: str, key: str) -> List[str]:
    """Bodies of `key: { ... }` objects in a JS text (brace balanced)."""
    out = []
    for m in re.finditer(rf"""['"]?\b{re.escape(key)}\b['"]?\s*:\s*\{{""", text):
        depth, i = 0, m.end() - 1
        for j in range(i, len(text)):
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
                if depth == 0:
                    out.append(text[i + 1:j])
                    break
    return out


@lru_cache(maxsize=8)
def _requirejs_map(key: Tuple[str, ...], themes: Tuple[str, ...]) -> Dict[str, Tuple[str, str]]:
    """alias -> (module path, citation) from the `map` and `paths` of every requirejs-config.js (enabled modules, then
    the theme chain from the root parent down, so the live theme wins). With several candidate themes each one gets its
    own table; an alias that the candidates map differently (or that only some map) is left out, since which module it
    loads depends on the store: it stays unresolved instead of following the last theme."""
    from src.qa_gen.agentic.layout_blocks import enabled_modules
    from src.qa_gen.agentic.themes import chain
    from src.qa_gen.agentic.themes import themes as known_themes

    repo = _repo(key)
    base: List[str] = []
    enabled = enabled_modules(repo)
    for name, d in sorted(_module_dirs(key).items()):
        if enabled is not None and not enabled.get(name, False):
            continue
        base += [f for f in (f"{d}/view/base/requirejs-config.js", f"{d}/view/frontend/requirejs-config.js") if repo.exists(f)]
    known = known_themes(repo)
    pair = re.compile(r"""['"]?([\w.$/-]+)['"]?\s*:\s*['"]([^'"]+)['"]""")
    parsed: Dict[str, List[Tuple[str, str, str]]] = {}

    def entries(f: str) -> List[Tuple[str, str, str]]:
        if f not in parsed:
            text = _text(repo, f) or ""
            rows = []
            for body in _object_body(text, "map") + _object_body(text, "paths"):
                for m in pair.finditer(body):
                    line = text.count("\n", 0, text.find(m.group(0))) + 1
                    rows.append((m.group(1), m.group(2), _cite(f, line, line, repo.commit)))
            parsed[f] = rows
        return parsed[f]

    tables: List[Dict[str, Tuple[str, str]]] = []
    for live in themes or ("",):
        files = list(base)
        if live:
            for t in reversed(chain(live, repo)):
                d = known[t]["dir"]
                files += repo.glob(f"{d}/*_*/requirejs-config.js") + [f for f in (f"{d}/requirejs-config.js",) if repo.exists(f)]
        table: Dict[str, Tuple[str, str]] = {}
        for f in files:
            for alias, target, cite in entries(f):
                table[alias] = (target, cite)
        tables.append(table)
    out: Dict[str, Tuple[str, str]] = {}
    for alias in sorted({a for tb in tables for a in tb}):
        got = [tb.get(alias) for tb in tables]
        if all(g is not None and g[0] == got[0][0] for g in got):  # every candidate maps it to the same module
            out[alias] = got[0]
    return out


def js_files(ref: str, repo: RepoAtCommit, themes: List[str]) -> List[str]:
    """Every file a RequireJS module path loads in the candidate themes, in candidate order (distinct): per theme the
    theme chain's `<Module>/web/js/x.js` override, else the module's `view/frontend|base/web/js/x.js`; a library path
    (`mage/x`) -> the theme's `web/x.js`, else `lib/web/mage/x.js`. One file means every store loads that file."""
    from src.qa_gen.agentic.themes import chain
    from src.qa_gen.agentic.themes import themes as known_themes

    ref = re.sub(r"\.js$", "", (ref or "").strip())
    m = re.match(r"^([A-Z][A-Za-z0-9]*_[A-Z][A-Za-z0-9]*)/(.+)$", ref)
    known = known_themes(repo) if repo.repo_dir is not None else {}
    fallback: Optional[str] = None
    if m:
        module, rel = m.group(1), m.group(2)
        d = _module_dirs(_key(repo)).get(module) if repo.repo_dir is not None else None
        for area in ("frontend", "base"):
            if d and repo.exists(f"{d}/view/{area}/web/{rel}.js"):
                fallback = f"{d}/view/{area}/web/{rel}.js"
                break
        rels = [f"{module}/web/{rel}.js"]
    else:
        fallback = f"lib/web/{ref}.js" if repo.exists(f"lib/web/{ref}.js") else None
        rels = [f"web/{ref}.js"]
    out: List[str] = []
    for live in themes or [""]:
        found = None
        for t in chain(live, repo) if live else []:
            f = f"{known[t]['dir']}/{rels[0]}"
            if repo.exists(f):
                found = f
                break
        found = found or fallback
        if found and found not in out:
            out.append(found)
    return out


def js_file(ref: str, repo: RepoAtCommit, themes: List[str]) -> Optional[str]:
    """The file a RequireJS module path loads, when it is the same in every candidate theme (`js_files`); None when it
    is not found, or when the candidate themes load different files (which one a store loads is not certain)."""
    files = js_files(ref, repo, themes)
    return files[0] if len(files) == 1 else None


def resolve_alias(alias: str, repo: RepoAtCommit, themes: List[str]) -> Tuple[str, Optional[str]]:
    """(RequireJS module path, citation of the mapping) for a data-mage-init / x-magento-init alias."""
    if repo.repo_dir is None or not repo.head_matches:
        return alias, None
    table = _requirejs_map(_key(repo), tuple(themes))
    target, cite, hops = alias, None, 0
    while target in table and hops < MAX_HOPS:
        target, cite = table[target][0], cite or table[target][1]
        hops += 1
    return target, cite


def _component_template(repo: RepoAtCommit, js: str, themes: List[str]) -> Optional[Tuple[List[str], str]]:
    """(KO template files the candidate themes render (`_tid_files`), citation of the `template:` line) a JS component
    declares in its defaults."""
    from src.qa_gen.agentic.themes import ko_template_id

    text = _text(repo, js) or ""
    m = re.search(r"""\btemplate\s*:\s*['"]([A-Z][A-Za-z0-9]*_[A-Z][A-Za-z0-9]*/[\w./-]+)['"]""", text)
    if not m:
        return None
    tid = ko_template_id(m.group(1))
    files = _tid_files(tid, repo, themes) if tid else []
    if not files:
        return None
    line = text.count("\n", 0, m.start()) + 1
    return files, _cite(js, line, line, repo.commit)


def _one(files: List[str]) -> Optional[str]:
    """The live file when there is exactly one (a configured theme, or every candidate theme agrees); else None."""
    return files[0] if len(files) == 1 else None


def _roots_of(repo: RepoAtCommit, files: List[str]) -> List[str]:
    return [eid for f in files for eid in _roots(repo, f)]


def _roots(repo: RepoAtCommit, path: str) -> List[str]:
    """eids of the top-level elements of a template (Knockout templates are usually one wrapper)."""
    els = _scan(repo, path)
    if not els:
        return []
    top = min(e.get("depth", 0) for e in els)
    return [eid for e, eid in zip(els, element_ids(path, els)) if e.get("depth", 0) == top]


# ----------------------------------------------------------------------------------------------------------------------
# selectors against scanned elements
# ----------------------------------------------------------------------------------------------------------------------
def selector_matches(selector: str, el: Dict[str, Any]) -> bool:
    """Does one CSS selector (or a comma list) reach this scanned element (last compound on the element, earlier
    compounds on its ancestors)?"""
    for part in (selector or "").split(","):
        part = part.strip()
        if not part or part in ("*", "body", "html", "document"):
            continue
        q = part.replace("'", '"')
        if match_locator(f"page.locator('{q}')", [el])["matches"]:
            return True
    return False


def _selector_on_ancestor(selector: str, el: Dict[str, Any]) -> Optional[str]:
    """The ancestor (or the element itself, 'self') a selector names, by id or classes."""
    if selector_matches(selector, el):
        return "self"
    for part in (selector or "").split(","):
        comps = [c for c in re.split(r"\s*>\s*|\s+", part.strip()) if c]
        if not comps:
            continue
        c = _parse_compound(comps[-1])
        if not c or not (c["id"] or c["classes"]):
            continue
        for a in el.get("ancestors", []) + ([el["form"]] if el.get("form") else []):
            ac = _parse_compound(a)
            if not ac:
                continue
            if c["id"] and c["id"] == ac["id"]:
                return a
            if not c["id"] and c["classes"] and all(x in ac["classes"] for x in c["classes"]):
                return a
    return None


def _is_ancestor(a: Dict[str, Any], el: Dict[str, Any]) -> bool:
    """Is scanned element `a` the form or an ancestor of `el` (by id, or by its distinctive classes)?"""
    if a.get("id") and ("#" + a["id"] == el.get("form") or "#" + a["id"] in el.get("ancestors", [])):
        return True
    if a.get("depth", 0) >= el.get("depth", 0) or a["line"] > el["line"]:
        return False
    cls = [c for c in a.get("classes", [])]
    return bool(cls) and any((_parse_compound(x) or {}).get("classes") and set((_parse_compound(x) or {})["classes"]) <= set(cls)
                             for x in el.get("ancestors", []))


# ----------------------------------------------------------------------------------------------------------------------
# widgets bound to an element
# ----------------------------------------------------------------------------------------------------------------------
_UNBIND = re.compile(r"""\$\(\s*(?:(?:this|self)\.(\w+)|(['"])(.+?)\2)\s*\)\s*\.\s*(?:unbind|off)\s*\(""")


def _unbinds(js_text: str, config: Dict[str, str], el: Dict[str, Any]) -> Optional[int]:
    """Line of an `.unbind(` / `.off(` call on a selector (literal or from the component's config) reaching `el`."""
    for m in _UNBIND.finditer(js_text):
        sel = config.get(m.group(1)) if m.group(1) else m.group(3)
        if sel and selector_matches(sel, el):
            return js_text.count("\n", 0, m.end()) + 1  # the line of the `.unbind(` / `.off(` call itself
    return None


def widget_bindings(repo: RepoAtCommit, file: str, element: Any, themes: List[str]) -> List[Dict[str, Any]]:
    """The JS widgets bound to one element of a template, each {alias, js, ko_template_live, root_elements, hooked_by,
    unbinds_core, replaces_eids, cite, via}:
    * `data-mage-init` / x-magento-init aliases on the element, through requirejs-config `map` / `paths`;
    * components that another module's layout hook adds to the block rendering this template (`block_hooks`), when one
      of the hook's components is configured with a selector reaching the element; all components of that hook are
      listed, with the Knockout template each draws (`template` in the layout, else the component's defaults.template)
      and that template's root elements;
    * `unbinds_core`: the hook's JS unbinds the element's events (`.unbind(` / `.off(` on a selector reaching it), so the
      widget of the element's own data-mage-init no longer runs; `replaces_eids`: the element's own widget containers
      (selectors in its data-mage-init config) that the hook leaves empty."""
    from src.qa_gen.agentic.layout_blocks import block_hooks

    el = _find_element(repo, file, element)
    if el is None:
        return []
    out: List[Dict[str, Any]] = []
    for alias in el.get("mage_init", []):
        target, map_cite = resolve_alias(alias, repo, themes)
        js = js_file(target, repo, themes)
        ko = _component_template(repo, js, themes) if js else None
        ko_files = ko[0] if ko else []
        out.append({"alias": alias, "module": target, "js": js, "ko_template_live": _one(ko_files),
                    "ko_templates": ko_files, "root_elements": _roots_of(repo, ko_files), "hooked_by": None,
                    "unbinds_core": False, "replaces_eids": [],
                    "cite": [c for c in (_cite(file, el["line"], el["line"], repo.commit), map_cite, ko[1] if ko else None) if c],
                    "via": "data-mage-init"})
    hooks = block_hooks(repo, file, themes) if repo.repo_dir is not None else []
    own_containers = [e for e in _scan(repo, file) if e is not el and any(selector_matches(s, e) for s in el.get("mage_init_selectors", []))
                      and not _is_ancestor(e, el)]
    for h in hooks:
        comps = [c for c in h.get("components", []) if c["component"] != "uiComponent"]
        bound = [c for c in comps if any(selector_matches(v, el) for v in c["config"].values())]
        if not bound:
            continue
        rows: List[Dict[str, Any]] = []
        unbind_any = False
        top = min((c.get("depth", 0) for c in comps), default=0)
        for c in comps:
            js_copies = js_files(c["component"], repo, themes)
            js = js_copies[0] if len(js_copies) == 1 else None  # several different copies: which one runs is not certain
            js_text = _text(repo, js) if js else ""
            cites = [h["hook"].rsplit(":", 1)[0] + f":{c['line']}-{c['line']}@{repo.commit[:10]}"]
            ko_files: List[str] = []
            ko_cite = None
            if c.get("template"):
                from src.qa_gen.agentic.themes import ko_template_id

                tid = ko_template_id(c["template"])
                ko_files = _tid_files(tid, repo, themes) if tid else []
            elif js:
                got = _component_template(repo, js, themes)
                ko_files, ko_cite = (got if got else ([], None))
            ko_live = _one(ko_files)
            line = _unbinds(js_text or "", c["config"], el)
            if line:
                unbind_any = True
                cites.append(_cite(js, line, line, repo.commit))
            if ko_cite:
                cites.append(ko_cite)
            rows.append({"alias": c["key"], "module": c["component"], "js": js, "js_copies": js_copies if len(js_copies) > 1 else [],
                         "ko_template_live": ko_live,
                         "ko_templates": ko_files, "root_elements": _roots_of(repo, ko_files), "hooked_by": h["hook"],
                         "hook_handle": h["handle"], "bound_by_selector": c in bound, "unbinds_core": False,
                         "nested": c.get("depth", 0) > top,
                         "replaces_eids": [], "cite": cites, "via": "layout hook"})
        for r in rows:
            r["unbinds_core"] = unbind_any
            if unbind_any:
                r["replaces_eids"] = sorted(_eid_of(repo, file, e) for e in own_containers)
        out += rows
    return sorted(out, key=lambda r: (r["via"], r.get("hooked_by") or "", r["alias"]))


# ----------------------------------------------------------------------------------------------------------------------
# toggles: inline functions that show a hidden ancestor, and what calls them
# ----------------------------------------------------------------------------------------------------------------------
_FUNC = re.compile(r"function\s+(\w+)\s*\([^)]*\)\s*\{|\b(\w+)\s*[:=]\s*function\s*\([^)]*\)\s*\{")
_JQ_OP = re.compile(r"""\$\(\s*(['"])(.+?)\1\s*\)((?:\s*\.\s*\w+\s*\([^()]*(?:\([^()]*\)[^()]*)*\))+)""")
_DOM_OP = re.compile(r"""querySelector(?:All)?\(\s*(['"])(.+?)\1\s*\)(?:\[\d+\])?\s*\.\s*(classList\s*\.\s*(?:toggle|add|remove)|style\s*\.\s*display)""")


def _functions(raw: str) -> List[Tuple[str, int, str]]:
    """(name, line, body) of functions in the <script> blocks of a template (not x-magento-init JSON)."""
    out = []
    for s in re.finditer(r"<script\b([^>]*)>(.*?)</script>", raw, re.S | re.I):
        if "x-magento-init" in s.group(1):
            continue
        body_start = s.start(2)
        js = s.group(2)
        for m in _FUNC.finditer(js):
            depth, i = 0, m.end() - 1
            for j in range(i, len(js)):
                if js[j] == "{":
                    depth += 1
                elif js[j] == "}":
                    depth -= 1
                    if depth == 0:
                        out.append((m.group(1) or m.group(2), raw.count("\n", 0, body_start + m.start()) + 1, js[i:j + 1]))
                        break
    return out


def _effects(body: str) -> List[Tuple[str, str]]:
    """(selector, operation) pairs a function body applies."""
    out = []
    for m in _JQ_OP.finditer(body):
        for op in re.findall(r"\.\s*(\w+)\s*\(", m.group(3)):
            if op in _TOGGLE_OPS:
                out.append((m.group(2), op))
    for m in _DOM_OP.finditer(body):
        out.append((m.group(2), re.sub(r"\s+", "", m.group(3))))
    return out


@lru_cache(maxsize=8)
def _live_templates(key: Tuple[str, ...], themes: Tuple[str, ...]) -> Tuple[str, ...]:
    """Every storefront template file the live theme(s) render: theme chain copies and module templates that no theme
    copy overrides, enabled modules only."""
    from src.qa_gen.agentic.layout_blocks import enabled_modules
    from src.qa_gen.agentic.themes import chain, rendered_file, template_id
    from src.qa_gen.agentic.themes import themes as known_themes

    repo = _repo(key)
    known = known_themes(repo)
    enabled = enabled_modules(repo)
    cands: List[str] = []
    for live in themes:
        for t in chain(live, repo):
            cands += repo.glob(f"{known[t]['dir']}/*_*/templates/**/*.phtml")
    for name, d in sorted(_module_dirs(key).items()):
        if enabled is not None and not enabled.get(name, False):
            continue
        for area in ("frontend", "base"):
            cands += repo.glob(f"{d}/view/{area}/templates/**/*.phtml")
    out = set()
    for f in cands:
        tid = template_id(f, repo)
        if tid is None:
            continue
        live = next((x for x in (rendered_file(tid, t, repo) for t in (themes or ("",))) if x), None)
        if live == f:
            out.add(f)
    return tuple(sorted(out))


def toggles_for(repo: RepoAtCommit, file: str, element: Any, themes: List[str],
                candidates: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """Inline functions that toggle a class or the display of the element or one of its ancestors, each with an element
    that calls it: {function, effect, applies_to, defined_at, trigger_eid, trigger_locator, trigger_shown_when, cite}.
    Functions are read from the <script> blocks of `file` and `candidates`; callers (`onclick="fn(..."`, Knockout
    `click: fn`) are searched in `file`, `candidates` and every live template."""
    el = _find_element(repo, file, element)
    if el is None:
        return []
    defs: List[Tuple[str, str, str, str, str]] = []  # name, defined_at, selector, op, applies_to
    for f in [file] + sorted(set(candidates or []) - {file}):
        raw = _text(repo, f) or ""
        for name, line, body in _functions(raw):
            for sel, op in _effects(body):
                on = _selector_on_ancestor(sel, el)
                if on:
                    defs.append((name, _cite(f, line, line, repo.commit), sel, op, on))
    if not defs:
        return []
    names = sorted({d[0] for d in defs})
    pool = [file] + sorted(set(candidates or []) - {file})
    if repo.repo_dir is not None and repo.head_matches:
        pool += [f for f in _live_templates(_key(repo), tuple(themes)) if f not in pool]
    alt = "|".join(map(re.escape, names))
    on_click = re.compile(rf"(?<![\w.$])({alt})\s*\(")
    ko_click = re.compile(rf"\bclick\s*:\s*(?:\$\w+\.)?({alt})\b")
    out: List[Dict[str, Any]] = []
    for f in pool:
        raw = _text(repo, f) or ""
        if not any(n in raw for n in names):
            continue
        els = _scan(repo, f)
        for e, eid in zip(els, element_ids(f, els)):
            m = on_click.search(e.get("onclick") or "") or ko_click.search(e.get("data_bind") or "")
            if not m:
                continue
            fn = m.group(1)
            for name, defined_at, sel, op, on in defs:
                if name != fn:
                    continue
                loc = (e.get("locators") or locators_for(e))
                out.append({"function": name, "effect": f"{op} on {sel}", "applies_to": on, "defined_at": defined_at,
                            "trigger_eid": eid, "trigger_locator": loc[0]["playwright"] if loc else None,
                            "trigger_shown_when": _element_conditions(e),
                            "cite": [defined_at, _cite(f, e["line"], e["line"], repo.commit)]})
    uniq = {(o["function"], o["effect"], o["trigger_eid"]): o for o in out}
    return [uniq[k] for k in sorted(uniq, key=lambda k: (k[0], k[1], eid_parts(k[2])))]


# ----------------------------------------------------------------------------------------------------------------------
# form actions
# ----------------------------------------------------------------------------------------------------------------------
_STRING = re.compile(r"""^\s*(['"])(.*)\1\s*$""", re.S)
_GET_URL = re.compile(r"""\b_?getUrl\(\s*(['"])([^'"]*)\1""")
_BASE_CONCAT = re.compile(r"""getBaseUrl\(\s*\)\s*\.\s*(['"])([^'"]*)\1""")
_HELPER_ASSIGN = r"""\${var}\s*=\s*\$(?:this|block)->helper\(\s*(?:['"]\\?([\w\\]+)['"]|\\?([\w\\]+)::class)\s*\)"""
_VAR_HINT = r"""@var\s+(?:\${var}\s+\\?([\w\\]+)|\\?([\w\\]+)\s+\${var})\b"""


def _route_url(route: str) -> Optional[str]:
    r = route.strip().strip("/")
    if not r or "*" in r:
        return None
    return "/" + r + "/"


def _class_file(fqcn: str, repo: RepoAtCommit) -> Optional[str]:
    """PHP class -> file: `Vendor\\Module\\Rest` -> `<module dir>/Rest.php` (registered modules); framework classes
    under lib/internal or vendor/magento/framework."""
    parts = [p for p in fqcn.strip("\\").split("\\") if p]
    if len(parts) < 3:
        return None
    d = _module_dirs(_key(repo)).get(f"{parts[0]}_{parts[1]}") if repo.repo_dir is not None else None
    cands = []
    if d:
        cands.append(f"{d}/{'/'.join(parts[2:])}.php")
    cands += [f"lib/internal/{'/'.join(parts)}.php", f"vendor/{parts[0].lower()}/{parts[1].lower()}/{'/'.join(parts[2:])}.php"]
    return next((c for c in cands if repo.exists(c)), None)


def _method(text: str, name: str) -> Optional[Tuple[int, int, str]]:
    """(first line, last line, body) of a PHP method."""
    m = re.search(rf"function\s+{re.escape(name)}\s*\([^)]*\)[^{{;]*\{{", text)
    if not m:
        return None
    depth, i = 0, m.end() - 1
    for j in range(i, len(text)):
        if text[j] == "{":
            depth += 1
        elif text[j] == "}":
            depth -= 1
            if depth == 0:
                return text.count("\n", 0, m.start()) + 1, text.count("\n", 0, j) + 1, text[i + 1:j]
    return None


def _parent_class(text: str) -> Optional[str]:
    m = re.search(r"\bclass\s+\w+\s+extends\s+\\?([\w\\]+)", text)
    if not m:
        return None
    name = m.group(1)
    if "\\" in name:
        return name
    use = re.search(rf"^use\s+\\?([\w\\]+\\{re.escape(name)})\s*;", text, re.M) or re.search(
        rf"^use\s+\\?([\w\\]+)\s+as\s+{re.escape(name)}\s*;", text, re.M)
    if use:
        return use.group(1)
    ns = re.search(r"^namespace\s+([\w\\]+)\s*;", text, re.M)
    return f"{ns.group(1)}\\{name}" if ns else None


def _url_in_method(repo: RepoAtCommit, fqcn: str, method: str, depth: int) -> List[Dict[str, Any]]:
    """URLs a method returns: getUrl / _getUrl literals, getBaseUrl() . 'x', or another method of the same class (one
    hop per level, at most MAX_HOPS), then the parent class."""
    if depth > MAX_HOPS:
        return []
    f = _class_file(fqcn, repo)
    text = _text(repo, f) if f else None
    if not text:
        return []
    got = _method(text, method)
    if got is None:
        parent = _parent_class(text)
        return _url_in_method(repo, parent, method, depth + 1) if parent else []
    a, b, body = got
    cite = _cite(f, a, b, repo.commit)
    out = []
    for m in _GET_URL.finditer(body):
        url = _route_url(m.group(2))
        if url:
            out.append({"url": url, "via": [cite], "expr": m.group(0)})
    for m in _BASE_CONCAT.finditer(body):
        out.append({"url": "/" + m.group(2).strip("/") + ("/" if m.group(2).endswith("/") else ""), "via": [cite],
                    "expr": m.group(0)})
    if not out:
        for m in re.finditer(r"return\s+\$this->(\w+)\s*\(", body):
            for r in _url_in_method(repo, fqcn, m.group(1), depth + 1):
                out.append({**r, "via": [cite] + r["via"]})
    if not out:
        cfg = re.search(r"""(?:getValue|getStoreConfig|getConfig)\(\s*(['"])([\w/]+)\1""", body)
        if cfg:
            out.append({"url": None, "via": [cite], "expr": f"admin setting {cfg.group(2)}", "setting": cfg.group(2)})
    return out


def _var_class(var: str, raw: str, path: str, repo: RepoAtCommit, themes: List[str]) -> Optional[str]:
    """The class of a template variable: `$x = $this->helper('A\\B\\C')`, an `@var` hint, or (for $block / $this) the
    class of the layout block that renders the template."""
    m = re.search(_HELPER_ASSIGN.replace("{var}", re.escape(var)), raw)
    if m:
        return m.group(1) or m.group(2)
    m = re.search(_VAR_HINT.replace("{var}", re.escape(var)), raw)
    if m:
        return m.group(1) or m.group(2)
    if var in ("block", "this") and repo.repo_dir is not None and repo.head_matches:
        from src.qa_gen.agentic.layout_blocks import _index
        from src.qa_gen.agentic.themes import template_id

        tid = template_id(path, repo)
        if tid:
            declared = _index(_key(repo), tuple(themes))["by_template"].get(f"{tid[0]}::{tid[1]}", [])
            classes = sorted({d.get("class") for d in declared if d.get("class")})
            if len(classes) == 1:
                return classes[0]
    return None


def _resolve_url_expr(expr: str, raw: str, path: str, at_line: int, repo: RepoAtCommit, themes: List[str],
                      depth: int = 0) -> List[Dict[str, Any]]:
    """Branches {url, conditions, cite, via, expr} of a URL expression written in a template."""
    e = re.sub(r"^\$(?:block|this|escaper)->escape\w*\(\s*(.*)\)$", r"\1", (expr or "").strip()).strip()
    if depth > MAX_HOPS or not e:
        return []
    s = _STRING.match(e)
    if s:
        return [{"url": s.group(2) or None, "conditions": [], "via": [], "expr": e}]
    m = re.fullmatch(r"\$(\w+)", e)
    if m:
        out = []
        for a in re.finditer(rf"\${m.group(1)}\s*=(?![=>])\s*(.+?);", raw, re.S):
            line = raw.count("\n", 0, a.start()) + 1
            if line > at_line:
                continue
            conds = conditions_at_line(raw, line)
            for r in _resolve_url_expr(a.group(1), raw, path, line, repo, themes, depth + 1) or [
                    {"url": None, "conditions": [], "via": [], "expr": a.group(1).strip()}]:
                out.append({**r, "conditions": conds + r["conditions"],
                            "via": [_cite(path, line, line, repo.commit)] + r["via"]})
        return out
    b = _BASE_CONCAT.search(e)
    if b:
        tail = b.group(2)
        return [{"url": "/" + re.sub(r"/+", "/", tail.strip("/")) + ("/" if tail.endswith("/") else ""), "conditions": [],
                 "via": [], "expr": e}]
    g = _GET_URL.search(e)
    if g:
        url = _route_url(g.group(2))
        return [{"url": url, "conditions": [], "via": [], "expr": e}] if url else []
    c = re.match(r"\$(\w+)->(\w+)\s*\(", e)
    if c:
        cls = _var_class(c.group(1), raw, path, repo, themes)
        if cls:
            return [{"url": r["url"], "conditions": [], "via": r["via"], "expr": e, **({"setting": r["setting"]} if r.get("setting") else {})}
                    for r in _url_in_method(repo, cls, c.group(2), depth + 1)]
    return []


def form_actions(repo: RepoAtCommit, path: str, elements: List[Dict[str, Any]], themes: List[str],
                 base_url: Optional[str] = None) -> List[Dict[str, Any]]:
    """Where each form of a template submits, per branch: {form_eid, condition, conditions, url, page, page_handle,
    default_taken, setting, setting_default, cite, via}. The action is read as written (`<?= $action ?>`), `$var`
    assignments are followed with the template conditions around them, helper / block methods one hop into the class
    (getUrl / _getUrl / getBaseUrl() . 'x'). `default_taken`: the branch the store takes with admin settings at their
    config.xml defaults (a setting with no default is off). A form without an action submits to its own page."""
    raw = _text(repo, path) or ""
    out: List[Dict[str, Any]] = []
    ids = element_ids(path, elements)
    for el, eid in zip(elements, ids):
        if el["tag"] != "form":
            continue
        action = el.get("action")
        if action is None or not action.strip():
            out.append({"form_eid": eid, "condition": "", "conditions": [], "url": None, "page": None, "page_handle": None,
                        "default_taken": True, "setting": None, "setting_default": None,
                        "cite": [_cite(path, el["line"], el["line"], repo.commit)], "via": [],
                        "note": "no action: the form submits to the page it is on"})
            continue
        expr = php_expression(action) if "<?" in action else action
        branches = (_resolve_url_expr(expr, raw, path, el["line"], repo, themes) if "<?" in action else
                    [{"url": action, "conditions": [], "via": [], "expr": action}])
        if not branches:
            branches = [{"url": None, "conditions": [], "via": [], "expr": expr}]
        rows = []
        for br in branches:
            url = br.get("url")
            page = _page_of(url)
            handle = resolve_handle(page, repo, base_url)[0] if page else None
            taken, found = branch_taken_by_default(br["conditions"], repo, path)
            cfg_conds = [c for c in br["conditions"] if _CONFIG_COND.search(c)]
            if br.get("setting"):
                found = config_defaults([f"getValue('{br['setting']}')"], repo, path)
            row = {"form_eid": eid, "condition": " and ".join(br["conditions"]), "conditions": br["conditions"], "url": url,
                   "page": page, "page_handle": handle,
                   "default_taken": bool(taken) if cfg_conds else (taken is not False),
                   "setting": ", ".join(sorted({d["setting"] for d in found})) or None,
                   "setting_default": (found[0].get("default") if len({d.get('default') for d in found}) == 1 else
                                       {d["setting"]: d.get("default") for d in found}) if found else None,
                   "cite": [_cite(path, el["line"], el["line"], repo.commit)] + br["via"]
                   + [d["code"] for d in found if d.get("code")],
                   "via": br["via"], "expr": br.get("expr")}
            if br["conditions"] and not cfg_conds:
                row["note"] = "conditions read no admin setting: taken depending on the request"
            if url is None:
                row["note"] = f"action computed by {br.get('expr')}: not resolved by code"
            rows.append(row)
        # an if / else on settings: exactly one branch is the default one; with nothing decided, say so
        if len(rows) > 1 and not any(r["default_taken"] for r in rows):
            for r in rows:
                r["note"] = (r.get("note", "") + " no branch is taken by default: check the admin setting").strip()
        out += rows
    return sorted(out, key=lambda r: (eid_parts(r["form_eid"])[1], not r["default_taken"], r["page"] or ""))


def _page_of(url: Optional[str]) -> Optional[str]:
    """The path of a URL (host and query dropped), with a trailing slash for route paths."""
    if not url:
        return None
    from urllib.parse import urlparse

    p = urlparse(url).path if "://" in url else url.split("?")[0]
    p = "/" + re.sub(r"/+", "/", p.strip("/")) + ("/" if p.strip("/") and not re.search(r"\.\w+$", p) else "")
    return p if p != "//" else "/"


# ----------------------------------------------------------------------------------------------------------------------
# the pack
# ----------------------------------------------------------------------------------------------------------------------
_CMS_DIRECTIVE = re.compile(r"\{\{(?:block|widget)\b([^}]*)\}\}")
_CMS_ATTR = re.compile(r"""(\w+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")


def cms_block_templates(path: str, a: int, b: int, repo: RepoAtCommit) -> List[Tuple[str, str]]:
    """Template ids (module, template) of the `{{block class="Vendor\\Module\\Block\\X" template="dir/x.phtml"}}` and
    `{{widget ...}}` directives on lines a..b of a CMS content file (e.g. a theme's `data/.../homes/home_classic.xml`). Such a
    file holds the page's content, not a template: what the page draws from it is the template a directive names, which the
    module of the directive's class owns (`MGS\\Mpanel\\Block\\Products\\Attributes` -> `MGS_Mpanel`). A template ref
    written `Vendor_Module::dir/x.phtml` names its module itself."""
    lines = repo.lines(path) or []
    text = "\n".join(lines[max(a - 1, 0):max(b, a)])
    out: List[Tuple[str, str]] = []
    for m in _CMS_DIRECTIVE.finditer(text):
        attrs = {k: (v1 or v2) for k, v1, v2 in _CMS_ATTR.findall(m.group(1))}
        tpl = (attrs.get("template") or "").strip()
        if not tpl.endswith(".phtml"):
            continue
        tid = _MODULE_REF.match(tpl)
        if tid:
            tid = (tid.group(1), tid.group(2))
        else:
            parts = [x for x in (attrs.get("class") or "").replace("\\\\", "\\").strip("\\").split("\\") if x]
            if len(parts) < 2:
                continue
            tid = (f"{parts[0]}_{parts[1]}", tpl)
        if tid not in out:
            out.append(tid)
    return out


def _cited(r: Any) -> List[Tuple[str, int, int]]:
    out = []
    for c in r.code:
        m = _CITE_PARTS.match(c.strip().strip("[]`"))
        if m:
            a = int(m.group("a"))
            out.append((m.group("path"), a, int(m.group("b") or a)))
    return out


def _route_module_dirs(handle: str, repo: RepoAtCommit) -> List[str]:
    """Module folders of the route a layout handle belongs to (`<route id>_<controller>_<action>`): their layout files
    place the page's main templates."""
    from src.qa_gen.agentic.context_checks import route_table

    if repo.repo_dir is None or not repo.head_matches or not handle:
        return []
    dirs: List[str] = []
    for entry in route_table(_key(repo)).values():
        rid = (entry.get("route_id") or "").lower()
        if rid and handle.startswith(rid + "_") and handle.count("_") - rid.count("_") == 2:
            dirs += [d for d in entry["modules"] if d not in dirs]
    return sorted(dirs)


def _controller_handle(path: str, repo: RepoAtCommit) -> Optional[Tuple[str, str]]:
    """(page, handle) for a cited storefront controller `Controller/<C>/<A>.php` of a module with a frontName."""
    from src.qa_gen.agentic.context_checks import route_table

    m = re.search(r"/Controller/(\w+)/(\w+?)(?:Action)?\.php$", path)
    if not m or repo.repo_dir is None or not repo.head_matches:
        return None
    for front, entry in sorted(route_table(_key(repo)).items()):
        for d in entry["modules"]:
            if path.startswith(d + "/") and entry.get("route_id"):
                c, a = m.group(1).lower(), m.group(2).lower()
                return f"/{front}/{c}/{a}/", f"{entry['route_id']}_{c}_{a}".lower()
    return None


class _PackBuilder:
    def __init__(self, brief: ContextBrief, repo: RepoAtCommit, themes: List[str]) -> None:
        self.brief, self.repo, self.themes = brief, repo, list(themes or [])
        self.elements: Dict[str, Dict[str, Any]] = {}
        self.files: Dict[str, int] = {}
        self.pages: Dict[str, Dict[str, Any]] = {}
        self.forms: Dict[str, List[Dict[str, Any]]] = {}
        self._form_cache: Dict[str, List[Dict[str, Any]]] = {}

    def add_file(self, path: Optional[str]) -> None:
        if path and path not in self.files:
            lines = self.repo.lines(path)
            if lines is not None:
                self.files[path] = len(lines)

    def add_cite_files(self, cites: Iterable[str]) -> None:
        for c in cites:
            m = _CITE_PARTS.match(c or "")
            if m:
                self.add_file(m.group("path"))

    def template_elements(self, path: str) -> List[str]:
        self.add_file(path)
        recs = _records(self.repo, path)
        for r in recs:
            self.elements.setdefault(r["eid"], r)
        return [r["eid"] for r in recs]

    def forms_of(self, path: str) -> List[Dict[str, Any]]:
        if path not in self._form_cache:
            els = _scan(self.repo, path)
            rows = form_actions(self.repo, path, els, self.themes, self.brief.url) if any(e["tag"] == "form" for e in els) else []
            self._form_cache[path] = rows
            for r in rows:
                self.forms.setdefault(r["form_eid"], [])
                if r not in self.forms[r["form_eid"]]:
                    self.forms[r["form_eid"]].append(r)
                self.add_file(path)
                self.add_cite_files(r["cite"])
        return self._form_cache[path]

    def page(self, page: str, inferred_from: Optional[List[str]] = None) -> Dict[str, Any]:
        if page in self.pages:
            return self.pages[page]
        handle, how = resolve_handle(page, self.repo, self.brief.url)
        if handle is None and inferred_from:
            placing = sorted({h for f in inferred_from for h in handles_placing(f, self.repo, self.themes)} - {"default"})
            if len(placing) == 1:
                handle, how = placing[0], "inferred: the only layout handle placing the cited templates"
        entries = page_template_entries(handle, self.repo, self.themes, self.brief.url) if handle else []
        owners = _route_module_dirs(handle, self.repo) if handle else []
        own = [e for e in entries if not e["page_wide"] and any(e["cite"].startswith(d + "/") for d in owners)]
        rest = [e for e in entries if not e["page_wide"] and e not in own]
        info = {"path": page, "handle": handle, "handle_basis": how,
                "templates": [e["file"] for e in own + rest], "route_owner_templates": [e["file"] for e in own],
                "page_wide_templates": [e["file"] for e in entries if e["page_wide"]],
                "placed_by": {e["file"]: e["cite"] for e in entries}}
        self.pages[page] = info
        for e in entries:
            self.add_file(e["file"])
            self.add_cite_files([e["cite"]])
        return info

    def requirement(self, r: Any) -> Dict[str, Any]:
        repo, themes = self.repo, self.themes
        cited = _cited(r)
        out: Dict[str, Any] = {"id": r.id, "status": r.status, "pages": [], "handles": [], "templates": [], "cited_eids": [],
                               "eids": [], "forms": [], "widgets": [], "toggles": [], "notes": [],
                               "words": sorted(requirement_words(f"{r.text or ''} {getattr(r, 'task_quote', '') or ''}")),
                               "kind_words": sorted({w.lower() for w in re.findall(r"[A-Za-z]+", r.text or "")} & set(_TAG_WORDS))}
        templates: List[Tuple[str, str]] = []  # (live file, why)
        handles: List[str] = []
        live_cited: List[str] = []
        cited_handles: Dict[str, List[str]] = {}  # handle -> cited files that point to it
        for path, a, b in cited:
            if is_template(path):
                live = live_file(path, repo, themes)
                if live != path:
                    out["notes"].append({"kind": "cited_not_live", "cited": path, "live": live})
                live_cited.append(live)
                templates.append((live, "cited"))
                self.add_file(live)
                if live == path:
                    els = _scan(repo, live)
                    out["cited_eids"] += [eid for e, eid in zip(els, element_ids(live, els)) if a <= e["line"] <= b]
                placed = handles_placing(live, repo, themes)
                handles += placed
                for h in placed:
                    cited_handles.setdefault(h, []).append(live)
            elif path.endswith(".xml") and "/layout/" in path:
                h = path.rsplit("/", 1)[-1][:-4]
                handles.append(h)
                cited_handles.setdefault(h, []).append(path)
                self.add_file(path)
            elif path.endswith(".xml") and "/data/" in path:
                # CMS content (a theme's demo pages): the templates its {{block}} / {{widget}} directives draw are what
                # the page renders from it, so their elements go in the pack (seen live: a pack of unrelated popups, no
                # element of the cited product grid, and a model that invented the file paths)
                self.add_file(path)
                for tid in cms_block_templates(path, a, b, repo):
                    for f in _tid_files(tid, repo, themes):
                        templates.append((f, "cited"))
                        self.add_file(f)
            elif path.endswith(".php"):
                ch = _controller_handle(path, repo)
                if ch:
                    handles.append(ch[1])
                    cited_handles.setdefault(ch[1], []).append(path)
                self.add_file(path)
            else:
                self.add_file(path)
        pages = [p.strip() for p in (r.pages or []) if p.strip()] or [p for p in self.brief.candidate_urls if p.strip()][:1]
        page_wide: List[str] = []
        for p in pages:
            if "{" in p:
                out["pages"].append({"path": p, "handle": None, "note": "placeholder: needs test data"})
                continue
            info = self.page(p, live_cited)
            out["pages"].append({"path": p, "handle": info["handle"], "handle_basis": info["handle_basis"]})
            if info["handle"]:
                handles.append(info["handle"])
            templates += [(f, f"on {p}") for f in info["templates"]]
            page_wide += info["page_wide_templates"]
        handles = sorted(set(handles))
        out["handles"] = handles

        # forms: those of the cited templates, and forms on the pages whose action reaches a handle of this requirement
        form_rows: List[Dict[str, Any]] = []
        for f, _ in templates:
            form_rows += self.forms_of(f)
        for f in page_wide:
            rows = self.forms_of(f)
            linked = {r["form_eid"] for r in rows if r.get("page_handle") in handles}
            form_rows += [r for r in rows if r["form_eid"] in linked]
            if linked:
                templates.append((f, "form reaching this requirement's pages"))
        form_eids = sorted({r["form_eid"] for r in form_rows}, key=lambda e: (eid_parts(e)[0], eid_parts(e)[1]))
        out["forms"] = form_eids

        # default-branch pages of those forms, and cited templates that only a non-default branch reaches
        for fe in form_eids:
            rows = self.forms[fe]
            default = [x for x in rows if x["default_taken"] and x.get("page")]
            for x in rows:
                if x.get("page") and x.get("page_handle"):
                    info = self.page(x["page"])
                    if x["default_taken"]:
                        templates += [(f, f"on {x['page']}, where {fe} submits by default") for f in info["templates"]]
                    if not x["default_taken"] and default and x["page_handle"] in cited_handles:
                        for t in sorted(set(cited_handles[x["page_handle"]])):
                            placed = handles_placing(t, repo, themes) if is_template(t) else [x["page_handle"]]
                            if not (placed and set(placed) <= {x["page_handle"]} | {"default"}):
                                continue
                            what = "is placed only on" if is_template(t) else "serves or lays out"
                            out["notes"].append({
                                "kind": "cited_template_off_default_page", "template": t, "page": x["page"],
                                "setting": x["setting"], "setting_default": x["setting_default"], "form": fe,
                                "default_page": default[0]["page"], "default_handle": default[0]["page_handle"],
                                "say": f"cited {t} {what} {x['page']} ({x['page_handle']}); form {fe} goes there only "
                                       f"when {x['condition']}; with settings at their defaults it goes to "
                                       f"{default[0]['page']} ({default[0]['page_handle']})"})

        # widgets and toggles of the forms' fields (and any element with data-mage-init) in the templates read
        seen_w: set = set()
        seen_t: set = set()
        for f, why in list(templates):
            if not (why == "cited" or why.startswith("form reaching")):
                continue
            els = _scan(repo, f)
            for e, eid in zip(els, element_ids(f, els)):
                if e.get("mage_init") or (e["tag"] in ("input", "select", "textarea") and e.get("form")):
                    for w in widget_bindings(repo, f, {**e, "eid": eid}, themes):
                        k = (eid, w["alias"], w.get("hooked_by"))
                        if k in seen_w:
                            continue
                        seen_w.add(k)
                        out["widgets"].append({"element": eid, **w})
                        self.add_file(w.get("js"))
                        self.add_cite_files(w["cite"])
                        kind = "nested widget" if w.get("nested") else "widget"
                        for ko_file in w.get("ko_templates") or []:
                            templates.append((ko_file, f"{kind} {w['alias']} of {eid}"))
                if e["tag"] == "form":
                    for t in toggles_for(repo, f, {**e, "eid": eid}, themes):
                        k = (t["function"], t["trigger_eid"])
                        if k in seen_t:
                            continue
                        seen_t.add(k)
                        out["toggles"].append({"element": eid, **t})
                        self.add_cite_files(t["cite"])
                        tf = eid_parts(t["trigger_eid"])[0]
                        self.template_elements(tf)
                        templates.append((tf, f"toggle {t['function']} of {eid}"))

        # templates and their elements
        seen_f: Dict[str, str] = {}
        for f, why in templates:
            seen_f.setdefault(f, why)
        own = {f for info in self.pages.values() for f in info.get("route_owner_templates", [])}

        default_pages = {n["default_page"] for n in out["notes"] if n.get("kind") == "cited_template_off_default_page"}
        default_main = {f for p in default_pages for f in self.pages.get(p, {}).get("route_owner_templates", [])}

        def rank(f: str, why: str) -> int:
            """0 cited; 1 the form that reaches this requirement's pages, and the main templates of the page that form
            reaches by default when the requirement cites the other branch; 2 widget templates and the main templates of
            its pages; 3 other templates of its pages; 4 nested widget templates and toggle-trigger templates (their
            tables already say what matters)."""
            if why == "cited":
                return 0
            if why.startswith("form reaching") or f in default_main:
                return 1
            if why.startswith(("nested widget", "toggle ")):
                return 4
            if why.startswith("widget ") or f in own:
                return 2
            return 3

        out["templates"] = [{"file": f, "why": seen_f[f], "rank": rank(f, seen_f[f])} for f in seen_f]
        eids: List[str] = []
        for f in seen_f:
            if seen_f[f].startswith("toggle "):  # a whole header for one trigger: only the trigger counts
                self.template_elements(f)
                continue
            eids += self.template_elements(f)
        eids += [t["trigger_eid"] for t in out["toggles"]]
        out["eids"] = list(dict.fromkeys(eids))
        out["cited_eids"] = list(dict.fromkeys(out["cited_eids"]))
        return out


def build_pack(brief: ContextBrief, repo: RepoAtCommit, themes: List[str], configured: Optional[str]) -> Dict[str, Any]:
    """The explorer's evidence, per requirement, computed by code from the mirror at the KB commit (see module doc).

    Returns {commit, themes, configured, requirements: [{id, status, pages: [{path, handle, handle_basis}], handles,
    templates: [{file, why}], cited_eids, eids, forms: [form eids], widgets, toggles, notes}], elements: {eid: record},
    forms: {form eid: [branches]}, pages: {path: {handle, handle_basis, templates, page_wide_templates, placed_by}},
    files: {path: line count}}. `notes` kinds: cited_not_live, cited_template_off_default_page."""
    themes = list(themes or [])
    b = _PackBuilder(brief, repo, themes)
    reqs = [b.requirement(r) for r in brief.requirements]
    return {"commit": (repo.commit or "")[:10], "themes": themes, "configured": configured, "requirements": reqs,
            "elements": {k: b.elements[k] for k in sorted(b.elements, key=lambda e: (eid_parts(e)[0], eid_parts(e)[1], eid_parts(e)[2]))},
            "forms": {k: b.forms[k] for k in sorted(b.forms)}, "pages": {k: b.pages[k] for k in sorted(b.pages)},
            "files": {k: b.files[k] for k in sorted(b.files)}}


# ----------------------------------------------------------------------------------------------------------------------
# prompt view and ledger
# ----------------------------------------------------------------------------------------------------------------------
_ROW_KEYS = ("tag", "id", "name", "type", "role", "classes", "text", "placeholder", "label", "title", "aria_label", "form",
             "action", "method", "onclick", "mage_init", "constraints", "shown_when")


def _row(rec: Dict[str, Any]) -> Dict[str, Any]:
    row: Dict[str, Any] = {}
    for k in _ROW_KEYS:
        v = rec.get(k)
        if v in (None, [], {}, ""):
            continue
        if k == "classes":
            v = v[:3]
        if k == "text" and isinstance(v, str):
            v = v[:60]
        row[k] = v
    if rec.get("locators"):
        row["locator"] = rec["locators"][0]
    return row


# words of a requirement that say nothing about WHICH element (actions, page words, kinds of things)
_RELEVANCE_STOP = {"the", "and", "for", "with", "when", "then", "that", "this", "into", "from", "under", "over", "after",
                   "before", "shows", "show", "shown", "displays", "display", "click", "clicking", "clicks", "enter",
                   "entering", "submit", "submitting", "submits", "type", "typing", "opens", "open", "goes", "navigates",
                   "navigate", "returns", "page", "pages", "form", "field", "fields", "box", "value", "values", "message",
                   "messages", "error", "errors", "button", "link", "blocks", "client", "side", "valid", "invalid", "empty",
                   "test", "user", "users", "should", "must", "will", "are", "not", "non", "same", "again", "please", "its",
                   "into", "only", "any", "all", "each", "every", "one", "has", "have", "was", "were", "been", "but",
                   "able", "can", "via", "using", "there", "their", "your", "you", "required", "requires", "enabled"}
_TAG_WORDS = {"link": {"a"}, "button": {"button", "a", "input"}, "checkbox": {"input"}, "dropdown": {"select"},
              "select": {"select"}, "textarea": {"textarea"}, "field": {"input", "select", "textarea"},
              "box": {"input", "textarea", "select"}, "form": {"form"}, "tab": {"a", "li", "div"}, "image": {"img"}}


def requirement_words(text: str) -> set:
    """The words of a requirement that can name an element ('Back', 'Confirm', 'Password', 'GDPR', 'First', 'Name'). A
    quoted message ("Please enter a valid email address (Ex: johndoe@domain.com).") is what the site says, not a name
    of an element: its words are left out. A quoted short label ('Go back', "Add to Cart") names one and is kept."""
    def drop_message(mt: "re.Match[str]") -> str:
        inner = mt.group(0)[1:-1].strip()
        sentence = bool(re.search(r"[.!?]\)?$", inner)) or len(inner.split()) > 4
        return " " if sentence else f" {inner} "
    bare = re.sub(r"\"[^\"]*\"|“[^”]*”|(?<![A-Za-z])'[^']+'(?![A-Za-z])", drop_message, text or "")
    return {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9]{2,}", bare)} - _RELEVANCE_STOP


def _element_words(rec: Dict[str, Any]) -> set:
    parts = [rec.get(k) for k in ("text", "label", "placeholder", "title", "aria_label", "id", "name", "testid")]
    parts += list(rec.get("classes") or [])
    text = " ".join(str(p) for p in parts if p)
    return {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9]{2,}", re.sub(r"[-_\[\]]", " ", text))}


def _same_word(a: str, b: str) -> bool:
    """'confirm' ~ 'confirmation', 'qty' ~ 'quantity', 'pass' ~ 'password': equal, a prefix of 4+ letters, or an
    abbreviation (a short word with no vowel, its letters in order: 'qty', 'pwd', 'btn'; not 'com', not 'add')."""
    if a == b:
        return True
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) >= 4 and long_.startswith(short):
        return True
    if len(short) <= 4 and short[0] == long_[0] and not re.search(r"[aeiou]", short):
        it = iter(long_)
        return all(ch in it for ch in short)
    return False


_CONTROL_TAGS = ("input", "select", "textarea", "button")
_WRAPPERS_READ = 3


def relevance(words: Any, req_text_kinds: Any, rec: Dict[str, Any]) -> float:
    """How strongly an element's own words (text, label, placeholder, title, id, name, classes) match a requirement's
    words; a kind the requirement names ('link', 'checkbox') that the element's tag can be adds a little."""
    have = _element_words(rec)
    score = float(sum(1 for w in words if any(_same_word(w, h) for h in have)))
    if not score and rec.get("tag") in _CONTROL_TAGS:
        # a control whose id/name the template computes (`id="<?= $block->getFieldId('firstname') ?>"`) has no words
        # of its own: it takes those of its nearest wrappers (`div.field.field-name-firstname`), and a little more so
        # it ranks above the wrapper itself
        for anc in (rec.get("ancestors") or [])[:_WRAPPERS_READ]:
            near = {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9]{2,}", re.sub(r"[-_.#\[\]]", " ", anc))}
            got = float(sum(1 for w in words if any(_same_word(w, h) for h in near)))
            if got:
                score = got + 0.25
                break
    if score and any(rec.get("tag") in tags for k, tags in _TAG_WORDS.items() if k in req_text_kinds):
        score += 0.5
    return score


def _relevant(req: Dict[str, Any], pack: Dict[str, Any], eids: List[str]) -> Dict[str, float]:
    els = pack.get("elements", {})
    words = set(req.get("words") or [])
    kinds = {w for w in _TAG_WORDS if w in words or w in (req.get("kind_words") or [])}
    if not words:
        return {}
    out = {}
    for e in eids:
        sc = relevance(words, kinds, els.get(e, {}))
        if sc >= 1:
            out[e] = sc
    return out


def _rank(req: Dict[str, Any], pack: Dict[str, Any]) -> List[str]:
    """Element order for one requirement: cited lines, then root elements of the widgets bound to its fields and its
    linked forms; then by template rank (see `_PackBuilder.requirement`), taking templates of the same rank in turn
    (first element of each, then the second ...) so one large template cannot fill the budget. Inside a template:
    form controls, elements with an id, elements with a class, the rest; then line order."""
    cited = set(req.get("cited_eids", []))
    linked = {t["file"] for t in req.get("templates", []) if t.get("rank", 3) <= 1}
    first = {e for w in req.get("widgets", []) if not w.get("nested") for e in w.get("root_elements", [])} | {
        f for f in req.get("forms", []) if eid_parts(f)[0] in linked}
    torder = {t["file"]: (t.get("rank", 3), i) for i, t in enumerate(req.get("templates", []))}
    els = pack.get("elements", {})

    def group(eid: str) -> Tuple[int, int, int]:
        r = els.get(eid, {})
        tag = r.get("tag", "")
        _, line, n = eid_parts(eid)
        g = (0 if tag in ("form", "input", "select", "textarea", "button") else 1 if r.get("id") else
             2 if r.get("classes") and tag != "a" else 3)
        return g, line, n

    all_eids = list(dict.fromkeys(req.get("eids", []) + sorted(cited) + sorted(first)))
    by_file: Dict[str, List[str]] = {}
    for e in all_eids:
        by_file.setdefault(eid_parts(e)[0], []).append(e)
    pos: Dict[str, int] = {}
    for f, lst in by_file.items():
        for i, e in enumerate(sorted(lst, key=group)):
            pos[e] = i

    # elements whose own words match the requirement's ('Back' for "Clicking the Back link", 'First Name' for "required
    # fields (First Name, ...)") come next: without this a link or a field drawn by a child template ranked after
    # every form control and was cut from the prompt (seen live: the explorer never saw the Back link it was asked for)
    rel = _relevant(req, pack, all_eids)

    def key(eid: str) -> Tuple[int, float, int, int, int, str]:
        p = eid_parts(eid)[0]
        top = 0 if eid in cited else 1 if eid in first else 2 if eid in rel else 3
        rank, order = torder.get(p, (3, 10 ** 6))
        return top, -rel.get(eid, 0.0), rank, pos.get(eid, 0), order, eid

    return sorted(all_eids, key=key)


def _compact_branch(x: Dict[str, Any]) -> Dict[str, Any]:
    return {k: x.get(k) for k in ("condition", "page", "page_handle", "default_taken", "setting", "setting_default", "note")
            if x.get(k) not in (None, "")}


def pack_for_prompt(pack: Dict[str, Any], max_chars: int = 24000) -> Dict[str, Any]:
    """A compact, JSON-able view of the pack for the explorer prompt. Shared tables (pages, forms with their branches,
    widgets, toggles, elements) appear once; each requirement points into them and lists its element ids, best first.
    Elements are dropped from the end of each requirement's ranking, round robin, until the JSON fits `max_chars`
    (deterministic order and cut); `dropped` counts what was left out (ui_scan can still list it)."""
    forms = pack.get("forms", {})
    els = pack.get("elements", {})
    pages, widgets, toggles, reqs = {}, [], [], []
    ranked: Dict[str, List[str]] = {}
    for r in pack.get("requirements", []):
        ranked[r["id"]] = _rank(r, pack)
        for p in r.get("pages", []):
            pages.setdefault(p["path"], {k: v for k, v in p.items() if k != "path" and v})
        for fe in r.get("forms", []):
            for x in forms.get(fe, []):
                if x.get("page") and x["page"] not in pages:
                    info = pack.get("pages", {}).get(x["page"], {})
                    pages[x["page"]] = {k: v for k, v in (("handle", info.get("handle")), ("reached_by", fe)) if v}
        for w in r.get("widgets", []):
            group = {k: w.get(k) for k in ("element", "hooked_by", "unbinds_core", "replaces_eids") if w.get(k) not in (None, [], "", False)}
            row = next((g for g in widgets if {k: g.get(k) for k in group} == group and set(g) - {"components"} == set(group)), None)
            if row is None:
                row = {**group, "components": []}
                widgets.append(row)
            comp = {k: w.get(k) for k in ("alias", "module", "ko_template_live", "root_elements") if w.get(k) not in (None, [], "")}
            if len(w.get("ko_templates") or []) > 1:  # several store themes, each with its own copy
                comp["ko_templates"] = w["ko_templates"]
            if comp not in row["components"]:
                row["components"].append(comp)
        for t in r.get("toggles", []):
            row = next((g for g in toggles if (g["element"], g["function"], g["effect"]) == (t["element"], t["function"], t["effect"])), None)
            if row is None:
                row = {"element": t["element"], "function": t["function"], "effect": t["effect"], "triggers": []}
                toggles.append(row)
            trig = {k: t.get(k) for k in ("trigger_eid", "trigger_locator", "trigger_shown_when") if t.get(k) not in (None, [], "")}
            if trig not in row["triggers"]:
                row["triggers"].append(trig)
        reqs.append({
            "id": r["id"], "pages": [p["path"] for p in r.get("pages", [])],
            "cited_templates": [t["file"] for t in r.get("templates", []) if t.get("why") == "cited"],
            "forms": r.get("forms", []),
            "widgets_of": sorted({w["element"] for w in r.get("widgets", [])}),
            "toggles_of": sorted({t["element"] for t in r.get("toggles", [])}),
            "notes": [n.get("say") or {k: v for k, v in n.items() if k != "kind"} for n in r.get("notes", [])],
            "cited_eids": r.get("cited_eids", []),
        })
    used_forms = sorted({fe for q in reqs for fe in q["forms"]})
    keep = {rid: list(v) for rid, v in ranked.items()}
    # never trimmed: the elements of the lines stage 1 cited and the roots of the widgets bound to its fields. The
    # elements the requirement names come next in the ranking, so the trim (which cuts from the end) reaches them last.
    must: Dict[str, set] = {}
    for r in pack.get("requirements", []):
        must[r["id"]] = set(r.get("cited_eids", [])) | {e for w in r.get("widgets", []) if not w.get("nested")
                                                       for e in w.get("root_elements", [])}

    def trimmable(rid: str) -> int:
        return sum(1 for e in keep[rid] if e not in must.get(rid, set()))

    def render() -> Dict[str, Any]:
        used = sorted({e for v in keep.values() for e in v if e in els}, key=lambda e: eid_parts(e))
        return {"pages": pages, "forms": {fe: [_compact_branch(x) for x in forms.get(fe, [])] for fe in used_forms},
                "widgets": widgets, "toggles": toggles,
                "requirements": [{**q, "elements": keep[q["id"]]} for q in reqs],
                "elements": {e: _row(els[e]) for e in used},
                "dropped": sum(len(ranked[k]) - len(keep[k]) for k in ranked)}

    out = render()
    while len(json.dumps(out, ensure_ascii=False)) > max_chars and any(trimmable(k) for k in keep):
        longest = max(trimmable(k) for k in keep)
        step = max(1, longest // 10)
        for rid in sorted(keep):
            cut = max(0, longest - step)
            if trimmable(rid) > cut:
                fixed = must.get(rid, set())
                rest = set([e for e in keep[rid] if e not in fixed][:cut])
                keep[rid] = [e for e in keep[rid] if e in fixed or e in rest]
        out = render()
    if len(json.dumps(out, ensure_ascii=False)) > max_chars:
        out["over_budget"] = ("the cited elements and widget roots alone exceed the prompt budget; they are all kept "
                              "(QA_EXPLORER_PACK_CHARS raises the budget)")
    return out


def pack_citations(pack: Dict[str, Any]) -> List[str]:
    """Whole-file citations of every file in the pack (sorted)."""
    commit = pack.get("commit") or ""
    return [_cite(p, 1, max(n, 1), commit) for p, n in sorted(pack.get("files", {}).items()) if n > 0]


def seed_pack(ledger: Any, pack: Dict[str, Any], commit: Optional[str] = None) -> int:
    """Record every file of the pack as read in this run's evidence ledger (origin `pack`), so the explorer can cite any
    line of them without a read call. Returns the number of files seeded."""
    if ledger is None:
        return 0
    c = (commit or pack.get("commit") or "")[:10]
    n = 0
    for p, lines in sorted(pack.get("files", {}).items()):
        if lines > 0:
            ledger.add_citation_string(_cite(p, 1, lines, c), origin="pack")
            n += 1
    return n
