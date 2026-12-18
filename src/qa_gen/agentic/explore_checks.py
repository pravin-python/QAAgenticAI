from __future__ import annotations

"""Stage 2 (Explorer): code checks of the UI map. Nothing the explorer wrote is trusted as it is.

Per target:
1. citations are real, at the KB commit and read in this run (run ledger); a target left with none is rejected;
2. a template citation in a parent theme or module, when the live theme renders its own copy, moves to the live file
   when the locator is found there (otherwise it is reported);
3. the locator must reach an element of the cited template lines (`ui_scan.match_locator`). A locator found elsewhere in
   the same file moves the citation to that line; one found nowhere is reported for revision;
4. `locator_basis` is set from the locator (test id / id / name / aria-label = `kb_selector`; role, placeholder, label,
   text = `semantic`; class or structure = `css`), never taken from the model;
5. a better locator of the same element (plan order: test id -> id / name -> aria-label -> role + name -> placeholder /
   text -> CSS) replaces the chosen one, which is kept as an alternative;
6. a button or field inside a form with an id, reached by role, text, name or class, is scoped to that form (seen live:
   /brands has two "Search" buttons, the header's and the brand form's);
7. the template conditions the element is rendered under are added to `shown_when`; admin settings among them are
   listed (`config_dependent`), since the live store may have them off (seen live: the brand product count).
For the whole map: every requirement that stage 1 cited has a target or an `unmapped` reason; target pages are pages of the
brief or known routes; requirement ids exist.
"""

import re
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple

from src.qa_gen.agentic.context_checks import _CITE_PARTS, WIDEN_LINES, RepoAtCommit, _cite, check_citation, classify_url
from src.qa_gen.agentic.models import ContextBrief, UiMap, UiTarget
from src.qa_gen.agentic.ui_scan import conditions_at_line, locators_for, match_locator, parse_locator
from src.retrieval.evidence import EvidenceLedger

_TEMPLATE = re.compile(r"\.(phtml|html|liquid|twig|blade\.php|vue|jsx|tsx)$")
_CONFIG_COND = re.compile(r"getConfig|getStoreConfig|isSetFlag|isEnabled|getConfigValue|scopeConfig|config\(", re.I)
_KIND_RANK = {"testid": 0, "id": 1, "name": 2, "aria-label": 3, "role": 4, "placeholder": 5, "label": 5, "text": 6, "css": 7}


def is_template(path: str) -> bool:
    return bool(_TEMPLATE.search(path)) and "/web/js/" not in path


def locator_kind(pw: str) -> Tuple[str, str]:
    """(kind of the final step, basis) of a Playwright locator string."""
    steps = [s for s in parse_locator(pw) if s["call"] not in {"first", "last", "nth", "filter"}]
    if not steps:
        return "unknown", "unknown"
    last = steps[-1]
    call, arg = last["call"], last.get("arg") or ""
    if call == "getByTestId":
        return "testid", "kb_selector"
    if call == "getByLabel":
        return "aria-label", "kb_selector"
    if call == "getByRole":
        return "role", "semantic"
    if call == "getByPlaceholder":
        return "placeholder", "semantic"
    if call in {"getByText", "getByTitle"}:
        return "text", "semantic"
    final = re.split(r"\s*>\s*|\s+", arg.strip())[-1] if arg.strip() else ""
    if re.search(r"\[data-(?:testid|test-id|test|cy|qa|automation-id)=", final):
        return "testid", "kb_selector"
    if "#" in final:
        return "id", "kb_selector"
    if re.search(r"\[name=", final):
        return "name", "kb_selector"
    if re.search(r"\[aria-label=", final):
        return "aria-label", "kb_selector"
    return "css", "css"


def scope_to(form: str, pw: str) -> str:
    """`page.getByRole('button', ...)` -> `page.locator('#form').getByRole('button', ...)`."""
    rest = re.sub(r"^(?:await\s+)?page", "", pw.strip())
    if not rest.startswith("."):
        rest = f".locator('{rest}')"
    return f"page.locator('{form}'){rest}"


def _cites(target: UiTarget) -> List[Tuple[int, str, int, int, str]]:
    out = []
    for i, c in enumerate(target.code):
        m = _CITE_PARTS.match(c.strip().strip("[]`"))
        if m:
            a = int(m.group("a"))
            out.append((i, m.group("path"), a, int(m.group("b") or a), m.group("commit")))
    return out


def _scanned(repo: RepoAtCommit, path: str) -> Optional[List[Dict[str, Any]]]:
    """The scanned elements of a file (None when it does not exist), from the evidence pack's process-wide scan cache."""
    from src.qa_gen.agentic.explore_pack import _scan  # explore_pack imports this module: import it late

    return _scan(repo, path) if repo.exists(path) else None


class _Scans:
    def __init__(self, repo: RepoAtCommit) -> None:
        self.repo = repo
        self._c: Dict[str, Optional[List[Dict[str, Any]]]] = {}

    def get(self, path: str) -> Optional[List[Dict[str, Any]]]:
        """The scanned elements of a file (None when it does not exist). Shares the process-wide scan cache of the evidence
        pack, so a file the pack already scanned is not scanned again by every validation round."""
        if path not in self._c:
            self._c[path] = _scanned(self.repo, path)
        return self._c[path]


def _live_copy(path: str, repo: RepoAtCommit, theme_list: List[str]) -> Optional[str]:
    """The file the live theme renders instead of `path`, or None when `path` is live or the answer is not certain.

    With several candidate themes (no theme configured: each store may use another one) a template that any candidate
    renders is live for that store, and a redirect happens only when every candidate renders the same other file: a
    template cited in one store's theme is never moved to another store's copy or to the core copy."""
    from src.qa_gen.agentic.themes import rendered_file, template_id

    tid = template_id(path, repo)
    if tid is None or not theme_list:
        return None
    rendered = [rendered_file(tid, theme, repo) for theme in theme_list]
    if path in rendered or len(set(rendered)) != 1 or not rendered[0]:
        return None
    return rendered[0]


MAX_SIBLINGS = 40

_RAW_COND = re.compile(r"\s*(if\b|not \(|elseif\b|ko (if|ifnot|visible)\b|one of: )")


def _element_conditions(el: Dict[str, Any]) -> List[str]:
    conds = list(el.get("shown_when") or [])
    if el.get("hidden_initially"):
        conds.append("hidden at first (style display:none): shown by script")
    if el.get("inside_hidden"):
        conds.append("inside an element hidden at first (style display:none)")
    return conds


def _merge(existing: List[str], extra: List[str]) -> List[str]:
    out = list(existing)
    for e in extra:
        if e and e not in out:
            out.append(e)
    return out


def _sibling_templates(path: str, repo: RepoAtCommit, configured: Optional[str]) -> List[str]:
    """The other templates of the same module, as the live theme renders them: blocks that can sit on the same page
    with the same markup (a featured-brands carousel next to the brand list)."""
    from src.qa_gen.agentic.context_checks import _module_dirs, repo_key
    from src.qa_gen.agentic.themes import chain, rendered_file, template_id, themes

    tid = template_id(path, repo)
    if tid is None or repo.repo_dir is None:
        return []
    module = tid[0]
    rels: set = set()
    roots = [f"{themes(repo)[t]['dir']}/{module}/templates" for t in (chain(configured, repo) if configured else [])
             if t in themes(repo)]
    d = _module_dirs(repo_key(repo)).get(module)
    if d:
        roots += [f"{d}/view/frontend/templates", f"{d}/view/base/templates"]
    for root in roots:
        for f in repo.glob(f"{root}/**/*.phtml"):
            rels.add(f[len(root) + 1:])
    out: List[str] = []
    here = tid[1].rsplit("/", 1)[0] if "/" in tid[1] else ""
    # the same folder first: a big module (Magento_Theme) has more templates than MAX_SIBLINGS
    for rel in sorted(rels, key=lambda r: ((r.rsplit("/", 1)[0] if "/" in r else "") != here, r)):
        if rel == tid[1]:
            continue
        f = rendered_file((module, rel), configured, repo) if configured else None
        if f and f != path and f not in out:
            out.append(f)
    return out[:MAX_SIBLINGS]


def _placed_on_page(path: str, handle: Optional[str], repo: RepoAtCommit) -> bool:
    """Can layout put template `path` on the page whose layout handle is `handle`? True whenever that is not known (no
    handle, no layout placement found for the template: a block may render it from code)."""
    from src.qa_gen.agentic.context_checks import repo_key
    from src.qa_gen.agentic.themes import template_id

    if handle is None or repo.repo_dir is None or not is_template(path):
        return True
    tid = template_id(path, repo)
    handles = _template_handles(repo_key(repo)).get(tid) if tid else None
    if not handles:
        return True
    added = code_added_handles(repo_key(repo))
    return handle in handles or any(_PAGE_WIDE_HANDLES.match(h) or (h in added and code_handle_applies(added[h], handle))
                                    for h in handles)


def _unique_among_siblings(t: UiTarget, element: Dict[str, Any], file_elements: List[Dict[str, Any]], path: str,
                           repo: RepoAtCommit, scans: _Scans, configured: Optional[str], v: Dict[str, List[Any]],
                           page_handle_: Optional[str] = None) -> None:
    """A locator that also matches in another template of the module is not unique on the page: scope it to the nearest
    ancestor of the element that the other templates do not have. Id locators are checked too (seen live: one id
    written in two templates of the page), but only against the same id. Only templates that layout can place on the
    target's own page count: the same id in the register and the forgot-password forms is no clash (seen live: that
    warning came back unchanged in every revision round, since no locator can fix it, and scoped locators needlessly)."""
    by_id = t.locator.strip().startswith("page.locator('#")
    others = [(p, match_locator(t.locator, scans.get(p) or [])["matches"]) for p in _sibling_templates(path, repo, configured)
              if _placed_on_page(p, page_handle_, repo)]
    if by_id:
        others = [(p, [e for e in hit if e.get("id") and e.get("id") == element.get("id")]) for p, hit in others]
    others = [(p, hit) for p, hit in others if hit]
    if not others:
        return
    shared = [f"{p}:{hit[0]['line']}" for p, hit in others]
    for anc in element.get("ancestors", []):
        cand = scope_to(anc, t.locator)
        if element in match_locator(cand, file_elements)["matches"] and not any(
                match_locator(cand, scans.get(p) or [])["matches"] for p, _ in others):
            v["locators_scoped"].append({"target": t.id, "from": t.locator, "to": cand, "because_also_in": shared})
            t.alternatives = _merge([t.locator], t.alternatives)
            t.locator = cand
            return
    # no ancestor tells them apart: another locator of the same element may (its id or name where the other copy has none)
    for o in locators_for(element):
        cand = o["playwright"]
        if cand == t.locator or match_locator(cand, file_elements)["matches"] != [element]:
            continue
        if not any(match_locator(cand, scans.get(p) or [])["matches"] for p, _ in others):
            v["locators_scoped"].append({"target": t.id, "from": t.locator, "to": cand, "because_also_in": shared})
            t.alternatives = _merge([t.locator], t.alternatives)
            t.locator = cand
            return
    # code found no locator that only this copy has, and the model has the same evidence: a doubt the live probe settles
    # (it counts the matches on the real page), not a revision issue (seen live: sent back unchanged in every round)
    v["locators_shared_with_other_templates"].append({"target": t.id, "locator": t.locator, "also_in": shared})


_CONFIG_PATH = re.compile(r"(?:getStoreConfig|getConfig|getConfigValue|isSetFlag|getValue)\(\s*['\"]([\w]+(?:/[\w]+)+)['\"]")


_CONFIG_ENTRIES: Dict[Tuple[str, ...], Dict[str, List[Dict[str, Any]]]] = {}


def _config_xml_entries(lines: List[str], path: str, module: str, commit: str) -> List[Dict[str, Any]]:
    """Every leaf under <default> of one etc/config.xml: {setting: full path below <default>, default, code (the leaf's
    own line), module}. Parsed with expat so a leaf name used twice (`<template>` in two groups) gets its own line."""
    import xml.parsers.expat

    out: List[Dict[str, Any]] = []
    stack: List[List[Any]] = []  # [tag, line, has_children, text parts]
    p = xml.parsers.expat.ParserCreate()

    def start(tag: str, attrs: Dict[str, str]) -> None:
        if stack:
            stack[-1][2] = True
        stack.append([tag, p.CurrentLineNumber, False, []])

    def end(tag: str) -> None:
        tag_, line, has_children, text = stack.pop()
        names = [x[0] for x in stack]
        if has_children or "default" not in names:
            return
        below = names[names.index("default") + 1:] + [tag_]
        if len(below) < 2:
            return
        out.append({"setting": "/".join(below), "default": "".join(text).strip(),
                    "code": f"{path}:{line}@{commit[:10]}", "module": module, "file": path, "line": line})

    def chars(data: str) -> None:
        if stack:
            stack[-1][3].append(data)

    p.StartElementHandler, p.EndElementHandler, p.CharacterDataHandler = start, end, chars
    try:
        p.Parse("\n".join(lines), True)
    except xml.parsers.expat.ExpatError:
        return []
    return out


@lru_cache(maxsize=8)
def _config_defaults(repo_key_: Tuple[str, ...]) -> Dict[str, Tuple[str, str]]:
    """`section/group/field` -> (default value, citation path:line) from the <default> of every enabled module's
    etc/config.xml (the first module in registration order when several define it). The full table, with every module
    that defines a path, is kept in `_CONFIG_ENTRIES` for `config_defaults`."""
    from src.qa_gen.agentic.context_checks import _module_dirs, _repo_from_key
    from src.qa_gen.agentic.layout_blocks import enabled_modules

    repo = _repo_from_key(repo_key_)
    enabled = enabled_modules(repo)
    rich: Dict[str, List[Dict[str, Any]]] = {}
    out: Dict[str, Tuple[str, str]] = {}
    for name, d in _module_dirs(repo_key_).items():
        if enabled is not None and not enabled.get(name, False):
            continue
        f = f"{d}/etc/config.xml"
        lines = repo.lines(f)
        if not lines:
            continue
        for e in _config_xml_entries(lines, f, name, repo.commit):
            rich.setdefault(e["setting"], []).append(e)
            out.setdefault(e["setting"], (e["default"], e["code"]))
    _CONFIG_ENTRIES[repo_key_] = rich
    return out


def owner_module(path: str, repo: RepoAtCommit) -> Optional[str]:
    """The module a file belongs to: `<module dir>/...` or a theme's `<Module_Name>/...` folder."""
    from src.qa_gen.agentic.context_checks import _module_dirs, repo_key
    from src.qa_gen.agentic.themes import themes

    p = (path or "").replace("\\", "/").lstrip("/")
    if not p or repo.repo_dir is None:
        return None
    for info in themes(repo).values():
        if p.startswith(info["dir"] + "/"):
            first = p[len(info["dir"]) + 1:].split("/", 1)[0]
            return first if re.match(r"^[A-Z][A-Za-z0-9]*_[A-Z][A-Za-z0-9]*$", first) else None
    best = None
    for name, d in _module_dirs(repo_key(repo)).items():
        if p.startswith(d + "/") and (best is None or len(d) > len(best[1])):
            best = (name, d)
    return best[0] if best else None


def config_defaults(conditions: List[str], repo: RepoAtCommit, cited_file: Optional[str] = None) -> List[Dict[str, Any]]:
    """The default of each admin setting read in `conditions` (a helper may prefix the section: matched by suffix).
    Each hit: {setting, default, code (the setting's own config.xml line), module}. When several modules define a
    matching path, the module owning `cited_file` (the file the condition is in) wins; with no such module every
    candidate is listed with `ambiguous: True` (never a silent pick)."""
    from src.qa_gen.agentic.context_checks import repo_key

    if repo.repo_dir is None:
        return []
    key = repo_key(repo)
    _config_defaults(key)
    table = _CONFIG_ENTRIES.get(key) or {}
    owner = owner_module(cited_file, repo) if cited_file else None
    out: List[Dict[str, Any]] = []
    for c in conditions:
        for path in _CONFIG_PATH.findall(c):
            exact = table.get(path) or []
            hits = list(exact) or [e for k in sorted(table) if k.endswith("/" + path) for e in table[k]]
            if not hits:
                out.append({"setting": path, "default": None, "note": "no default in any config.xml: off unless set in the admin"})
                continue
            if len(hits) > 1 and owner:
                mine = [e for e in hits if e["module"] == owner]
                hits = mine or hits
            ambiguous = len({(e["setting"], e["module"]) for e in hits}) > 1
            for e in hits:
                row = {"setting": e["setting"], "default": e["default"], "code": e["code"], "module": e["module"]}
                if ambiguous:
                    row["ambiguous"] = True
                if row not in out:
                    out.append(row)
    return out


def _truthy(v: Optional[str]) -> bool:
    return v not in (None, "", "0", "false")


def _loose_eq(v: Optional[str], lit: str) -> bool:
    """PHP loose `==` of a config value (string or null) with a literal of the template."""
    if v is None:
        return lit in ("", "0", "null", "false") or (re.fullmatch(r"-?\d+(\.\d+)?", lit) is not None and float(lit) == 0)
    if re.fullmatch(r"-?\d+(\.\d+)?", lit) and re.fullmatch(r"-?\d+(\.\d+)?", v.strip() or "0"):
        return float(v.strip() or "0") == float(lit)
    return v == lit


def _expr_by_default(expr: str, defaults: Dict[str, Optional[str]]) -> Optional[bool]:
    parts = re.split(r"\s*(&&|\|\||\band\b|\bor\b)\s*", expr)
    vals, ops = parts[::2], parts[1::2]
    results: List[Optional[bool]] = []
    for part in vals:
        m = _CONFIG_PATH.search(part)
        if not m:
            return None
        value = defaults.get(m.group(1))
        call_end = part.find(")", m.end())
        rest = part[call_end + 1:] if call_end >= 0 else ""
        cmp_ = re.match(r"""\s*\)*\s*(===|!==|==|!=)\s*(['"]?)([^'"\s)]*)\2""", rest)
        before = part[:m.start()]
        rcmp = re.search(r"""(['"]?)([^'"\s(]*)\1\s*(===|!==|==|!=)\s*[^=]*$""", before)
        if cmp_:
            r = _loose_eq(value, cmp_.group(3))
            results.append(r if "=" == cmp_.group(1)[0] else not r)
        elif rcmp and rcmp.group(2):
            r = _loose_eq(value, rcmp.group(2))
            results.append(r if rcmp.group(3)[0] == "=" else not r)
        else:
            negated = before.rstrip().endswith("!") or re.search(r"!\s*\(?\s*[\w$>\-]*$", before.strip()) is not None
            results.append(not _truthy(value) if negated else _truthy(value))
    acc = results[0]
    for op, r in zip(ops, results[1:]):
        acc = (acc and r) if op in ("&&", "and") else (acc or r)
    return acc


def condition_holds_by_default(cond: str, defaults: Dict[str, Optional[str]]) -> Optional[bool]:
    """Whether a template condition (`if X`, `not (if X)`, `elseif X (after Y)`) holds with every admin setting at its
    config.xml default (`defaults`: setting path as written in the code -> default or None). None when the condition
    reads anything but admin settings."""
    c = cond.strip()
    if c.startswith("not (") and c.endswith(")"):
        r = condition_holds_by_default(c[5:-1], defaults)
        return None if r is None else not r
    m = re.match(r"^elseif (.*) \(after (.*)\)$", c, re.S)
    if m:
        a, b = _expr_by_default(m.group(1), defaults), condition_holds_by_default(m.group(2), defaults)
        if b is True:
            return False
        return None if (a is None or b is None) else a
    if c.startswith("if "):
        return _expr_by_default(c[3:], defaults)
    return None


def branch_taken_by_default(conditions: List[str], repo: RepoAtCommit, cited_file: Optional[str] = None
                            ) -> Tuple[Optional[bool], List[Dict[str, Any]]]:
    """(does the default configuration take a branch with these conditions, the settings read). Conditions that read no
    admin setting are left out; None when no condition reads one, or one cannot be decided."""
    cfg = [c for c in conditions if _CONFIG_COND.search(c)]
    if not cfg:
        return None, []
    found = config_defaults(cfg, repo, cited_file)
    values: Dict[str, Optional[str]] = {}
    for c in cfg:
        for path in _CONFIG_PATH.findall(c):
            rows = [d for d in found if d["setting"] == path or d["setting"].endswith("/" + path)]
            vals = {d.get("default") for d in rows}
            values[path] = next(iter(vals)) if len(vals) == 1 else (None if not rows else "__ambiguous__")
    if "__ambiguous__" in values.values():
        return None, found
    results = [condition_holds_by_default(c, values) for c in cfg]
    if any(r is None for r in results):
        return None, found
    return all(results), found


def _off(d: Dict[str, Any]) -> bool:
    return d.get("default") in (None, "", "0")


def _norm_page(p: str) -> str:
    return "/" + (p or "").split("?")[0].strip().strip("/") + "/"


def _form_branch_settings(m: UiMap, repo: RepoAtCommit, files: List[str], v: Dict[str, List[Any]]) -> None:
    """Pages the map uses that a cited form reaches only through a computed action under an admin setting (the action is
    `<?= $action ?>`, the page is in a helper method): the same finding as a page path written in the template."""
    from src.qa_gen.agentic.explore_pack import _scan, form_actions

    used = {_norm_page(p.path) for p in m.pages} | {_norm_page(t.page) for t in m.targets if t.page}
    have = {(x["page"], x["code"]) for x in v["pages_behind_a_setting"]}
    for f in files:
        els = _scan(repo, f)
        if not any(e["tag"] == "form" and e.get("action") for e in els):
            continue
        for br in form_actions(repo, f, els, []):
            cfg = [c for c in br["conditions"] if _CONFIG_COND.search(c)]
            if not br.get("page") or not cfg or _norm_page(br["page"]) not in used:
                continue
            code = br["via"][0] if br["via"] else br["cite"][0]
            page = next((p.path for p in m.pages if _norm_page(p.path) == _norm_page(br["page"])), br["page"])
            if any(page == hp or _norm_page(hp) == _norm_page(page) for hp, _ in have):
                continue
            v["pages_behind_a_setting"].append({"page": page, "code": code, "conditions": cfg,
                                                "defaults": config_defaults(cfg, repo, f),
                                                "default_takes_this_branch": bool(br["default_taken"]),
                                                "form": br["form_eid"]})
            have.add((page, code))


def _page_settings(m: UiMap, repo: RepoAtCommit, scans: _Scans, v: Dict[str, List[Any]]) -> None:
    """A page path written in a cited template under an admin setting: record it with the setting's default; when the
    default does not take that branch, the page is probably not the live one."""
    files = sorted({p for t in m.targets for _, p, _, _, _ in _cites(t) if is_template(p)})
    for page in m.pages:
        needle = page.path.strip().strip("/")
        if not needle or "{" in needle or "/" not in needle:
            continue
        for f in files:
            lines = repo.lines(f) or []
            raw = "\n".join(lines)
            for n, line in enumerate(lines, 1):
                if needle not in line:
                    continue
                conds = [c for c in conditions_at_line(raw, n) if _CONFIG_COND.search(c)]
                if not conds:
                    continue
                defaults = config_defaults(conds, repo)
                negated = all(c.startswith("not (") for c in conds)
                taken = (not negated and not any(_off(d) for d in defaults)) or (negated and all(_off(d) for d in defaults))
                v["pages_behind_a_setting"].append({"page": page.path, "code": f"{f}:{n}@{repo.commit[:10]}",
                                                    "conditions": conds, "defaults": defaults,
                                                    "default_takes_this_branch": bool(defaults) and taken})
    _form_branch_settings(m, repo, files, v)


def _declared_templates(module_root: str, repo: RepoAtCommit) -> List[str]:
    """KO template files the module's own JS components declare (`template: 'Vendor_Module/x'`), so the template a
    widget really draws is listed first."""
    from src.qa_gen.agentic.themes import ko_template_id

    out = []
    for js in repo.glob(f"{module_root}/view/frontend/web/js/**/*.js"):
        for ref in re.findall(r"""\btemplate\s*:\s*['"]([A-Z][A-Za-z0-9]*_[A-Z][A-Za-z0-9]*/[\w./-]+)['"]""",
                              "\n".join(repo.lines(js) or [])):
            tid = ko_template_id(ref)
            if tid:
                f = f"{module_root}/view/frontend/{tid[1]}"
                if f not in out:
                    out.append(f)
    return out


def _widget_templates(brief: ContextBrief, m: UiMap, repo: RepoAtCommit, v: Dict[str, List[Any]]) -> None:
    """A requirement citing a module's storefront JS whose targets cite none of that module's templates: the widget
    draws its own markup (a Knockout .html or a .phtml), which the map never looked at."""
    for r in brief.requirements:
        cited_by_targets = {p for t in m.targets if r.id in t.requirement_ids for _, p, _, _, _ in _cites(t)}
        for c in r.code:
            mm = _CITE_PARTS.match(c.strip().strip("[]`"))
            path = mm.group("path") if mm else ""
            if not (path.endswith(".js") and "/view/frontend/web/js/" in path):
                continue
            root = path.split("/view/frontend/web/js/")[0]
            if any(p.startswith(root + "/") for p in cited_by_targets):
                continue
            tpl = (repo.glob(f"{root}/view/frontend/web/template/**/*.html")
                   + repo.glob(f"{root}/view/frontend/templates/**/*.phtml"))
            declared = _declared_templates(root, repo)
            tpl = sorted(tpl, key=lambda f: f not in declared)  # stable: the templates the JS declares first
            if tpl:
                v["widget_templates_not_used"].append({"requirement": r.id, "js": path, "templates": tpl[:8]})


_LAYOUT_TEMPLATE = re.compile(r"""template\s*=\s*["']([A-Za-z0-9]+_[A-Za-z0-9]+::[^"']+)["']|"""
                              r"""name\s*=\s*["']template["'][^>]*>\s*([A-Za-z0-9]+_[A-Za-z0-9]+::[^<\s]+)\s*<""")
# jsLayout: <item name="template" xsi:type="string">Vendor_Module/path</item> (a Knockout template)
_LAYOUT_KO = re.compile(r"""<item\s+name\s*=\s*["']template["'][^>]*>\s*([A-Z][A-Za-z0-9]*_[A-Z][A-Za-z0-9]*/[\w./-]+)\s*<""")


@lru_cache(maxsize=8)
def _template_handles(repo_key_: Tuple[str, ...]) -> Dict[Tuple[str, str], frozenset]:
    """(Module_Name, path in templates/) -> the layout handles (layout file names) that place it, over every enabled
    module and every theme. Knockout templates set in jsLayout (`<item name="template">Vendor_Module/x</item>`) are
    indexed as (Module_Name, 'web/template/x.html'), the id `themes.template_id` gives their files."""
    from src.qa_gen.agentic.context_checks import _module_dirs, _repo_from_key
    from src.qa_gen.agentic.layout_blocks import enabled_modules
    from src.qa_gen.agentic.themes import ko_template_id, themes

    repo = _repo_from_key(repo_key_)
    enabled = enabled_modules(repo)
    files: List[str] = []
    for name, d in _module_dirs(repo_key_).items():
        if enabled is not None and not enabled.get(name, False):
            continue
        files += repo.glob(f"{d}/view/frontend/layout/*.xml") + repo.glob(f"{d}/view/base/layout/*.xml")
    for info in themes(repo).values():
        for f in repo.glob(f"{info['dir']}/*_*/layout/*.xml") + repo.glob(f"{info['dir']}/*_*/layout/override/**/*.xml"):
            module = f[len(info["dir"]) + 1:].split("/", 1)[0]
            if enabled is None or enabled.get(module, True):
                files.append(f)
    out: Dict[Tuple[str, str], set] = {}
    for f in files:
        handle = f.rsplit("/", 1)[-1][:-4]
        text = "\n".join(repo.lines(f) or [])
        for a, b in _LAYOUT_TEMPLATE.findall(text):
            mod, _, rel = (a or b).partition("::")
            out.setdefault((mod, rel), set()).add(handle)
        for ref in _LAYOUT_KO.findall(text):
            tid = ko_template_id(ref)
            if tid:
                out.setdefault(tid, set()).add(handle)
    return {k: frozenset(v) for k, v in out.items()}


def strip_php_comments(text: str) -> str:
    """PHP source with `//`, `#` and `/* */` comments blanked out (strings kept; same length and line breaks, so offsets
    and line numbers still point into the original text)."""
    out = list(text)
    i, n, quote = 0, len(text), None
    while i < n:
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
        elif text.startswith("//", i) or (ch == "#" and not text.startswith("#[", i)):
            j = text.find("\n", i)
            j = n if j < 0 else j
        else:
            i += 1
            continue
        for k in range(i, j):
            if out[k] != "\n":
                out[k] = " "
        i = j
    return "".join(out)


_ADD_HANDLE = re.compile(r"addHandle\(\s*(?:(['\"])(\w+)\1|\$this->(\w+))")
_FULL_ACTION_VAR = re.compile(r"\$(\w+)\s*=\s*[^;]*(?:['\"]full_action_name['\"]|getFullActionName\s*\()")


_EXITS = re.compile(r"\b(?:return|continue|break|throw|exit|die)\b")
_CMP_OP = r"(!==?|===?|<>)"


def _if_body_exits(code: str, pos: int) -> Optional[bool]:
    """For a comparison at `pos` inside the condition of an `if (...)`: True when that if's body leaves (return, continue,
    break, throw, exit) without adding a handle - a guard, so the handle is added when the condition is FALSE; False when
    the body does something else; None when `pos` is not inside an if condition."""
    starts = [m for m in re.finditer(r"\b(?:else\s*)?if\s*\(", code[:pos])]
    for m in reversed(starts[-6:]):
        depth, i = 1, m.end()
        while i < len(code) and depth:
            depth += {"(": 1, ")": -1}.get(code[i], 0)
            i += 1
        if depth or i <= pos:  # unbalanced, or the condition ended before the comparison
            continue
        rest = code[i:].lstrip()
        if rest.startswith("{"):
            d, j = 0, 0
            for j, ch in enumerate(rest):
                d += {"{": 1, "}": -1}.get(ch, 0)
                if d == 0:
                    break
            body = rest[1:j]
        else:
            body = rest.split(";", 1)[0]
        return bool(_EXITS.search(body)) and "addHandle" not in body
    return None


def _full_action_gate(code: str) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """(only_for, except_for): full action names (layout handles) a PHP file compares the request's full action name with,
    split by what the comparison means for the handles it adds. `$name == 'x'` / `in_array($name, [...])` around the work,
    or a guard `if ($name != 'x') { return; }`, means the handles apply to those pages only (only_for); `$name != 'x'`
    around the work, or a guard `if ($name == 'x') { return; }`, means every page except those (except_for). `==`, `!=`,
    `===`, `!==`, `<>`, either operand order, `!in_array` and early return / continue / break guards are read the same way.
    Both empty when the file has no such comparison."""
    only: set = set()
    skip: set = set()
    subjects = [rf"\${re.escape(v)}\b" for v in sorted(set(_FULL_ACTION_VAR.findall(code)))]
    subjects.append(r"(?:[\w$]+(?:\(\s*\))?\s*->\s*)*getFullActionName\s*\(\s*\)")

    def record(pos: int, names: Any, equal: bool) -> None:
        guard = _if_body_exits(code, pos)
        applies_only_to_names = equal != bool(guard)  # `==` around the work, or `!=` as a guard that leaves
        (only if applies_only_to_names else skip).update(names)

    for s in subjects:
        for m in re.finditer(rf"{s}\s*{_CMP_OP}\s*['\"](\w+)['\"]", code):
            record(m.start(), [m.group(2)], m.group(1) in ("==", "==="))
        for m in re.finditer(rf"['\"](\w+)['\"]\s*{_CMP_OP}\s*{s}", code):
            record(m.start(), [m.group(1)], m.group(2) in ("==", "==="))
        for m in re.finditer(rf"(!\s*)?in_array\(\s*{s}\s*,\s*(?:\[|array\()([^\])]*)", code):
            record(m.start(), re.findall(r"['\"](\w+)['\"]", m.group(2)), not m.group(1))
    return tuple(sorted(only)), tuple(sorted(skip - only))


@lru_cache(maxsize=8)
def code_added_handles(repo_key_: Tuple[str, ...]) -> Dict[str, Dict[str, Any]]:
    """Layout handles that PHP adds at run time (`->addHandle('x')` or a property holding 'x', in observers and plugins of
    enabled modules), each {cite: the addHandle line, only_for: the full action names the file's handles are limited
    to (empty: any page), except_for: full action names the file leaves out}.
    Commented-out calls do not count. Whether the call runs at all can also depend on settings, so such a handle's
    templates are 'maybe' on a page, and its block removals are not certain."""
    from src.qa_gen.agentic.context_checks import _module_dirs, _repo_from_key
    from src.qa_gen.agentic.layout_blocks import enabled_modules

    repo = _repo_from_key(repo_key_)
    enabled = enabled_modules(repo) if repo.repo_dir is not None else None
    out: Dict[str, Dict[str, Any]] = {}
    for name, d in sorted(_module_dirs(repo_key_).items()):
        if enabled is not None and not enabled.get(name, False):
            continue
        for f in sorted(repo.glob(f"{d}/Observer/**/*.php") + repo.glob(f"{d}/Plugin/**/*.php")):
            code = strip_php_comments("\n".join(repo.lines(f) or []) + "\n")
            gate, gate_except = _full_action_gate(code)
            for m in _ADD_HANDLE.finditer(code):
                h = m.group(2)
                if h is None:
                    prop = re.search(rf"\${m.group(3)}\s*=\s*['\"](\w+)['\"]", code)
                    h = prop.group(1) if prop else None
                if h and h not in out:
                    line = code.count("\n", 0, m.start()) + 1
                    out[h] = {"cite": _cite(f, line, line, (repo.commit or "")[:10]), "only_for": gate, "except_for": gate_except}
    return out


def code_handle_applies(info: Dict[str, Any], page_handle_: Optional[str]) -> bool:
    """Can a code-added handle be on the page of this layout handle (its file's full action gate allows it)?"""
    gate = info.get("only_for") or ()
    if gate and (page_handle_ is None or page_handle_ not in gate):
        return False
    return page_handle_ is None or page_handle_ not in (info.get("except_for") or ())


def _code_added_handles(repo_key_: Tuple[str, ...]) -> frozenset:
    """Code-added handles that can apply to any page (no full action gate, none left out): they count as page-wide."""
    return frozenset(h for h, info in code_added_handles(repo_key_).items()
                     if not info["only_for"] and not info.get("except_for"))


_code_added_handles.cache_clear = code_added_handles.cache_clear  # type: ignore[attr-defined]


def page_handle(page: str, base_url: Optional[str], repo: RepoAtCommit) -> Optional[str]:
    """`/catalogsearch/result/` -> `catalogsearch_result_index`, from the route id in routes.xml; None for the home page,
    CMS pages, rewrites and placeholders."""
    path = (page or "").split("?")[0].strip()
    if not path or "{" in path:
        return None
    cls = classify_url(path, base_url, repo)
    if cls.get("status") != "controller" or not cls.get("routes_xml"):
        return None
    parts = [x for x in path.strip("/").split("/") if x]
    xml = "\n".join(repo.lines(cls["routes_xml"]) or [])
    route_id = None
    for r in re.finditer(r"""<route\b([^>]*)>""", xml):
        attrs = r.group(1)
        fn = re.search(r"""frontName=["']([\w-]+)["']""", attrs)
        rid = re.search(r"""\bid=["']([\w]+)["']""", attrs)
        if fn and rid and fn.group(1).lower() == parts[0].lower():
            route_id = rid.group(1)
            break
    if route_id is None:
        return None
    controller = parts[1] if len(parts) > 1 else "index"
    action = parts[2] if len(parts) > 2 else "index"
    return f"{route_id}_{controller}_{action}".lower()


_PAGE_WIDE_HANDLES = re.compile(r"^(default|default_head_blocks|page_calendar_config|.*_default|[\w]+_layout|"
                                r"customer_account|checkout_cart_item_renderers|catalog_product_prices)$")


def _templates_on_page(t: UiTarget, brief: ContextBrief, repo: RepoAtCommit, v: Dict[str, List[Any]]) -> None:
    """A target citing a template that layout places only on other pages: the element is not on this page."""
    from src.qa_gen.agentic.context_checks import repo_key
    from src.qa_gen.agentic.themes import template_id

    if repo.repo_dir is None:
        return
    handle = page_handle(t.page, brief.url, repo)
    if handle is None:
        return
    table = _template_handles(repo_key(repo))
    for _, path, _, _, _ in _cites(t):
        tid = template_id(path, repo) if is_template(path) else None
        handles = table.get(tid) if tid else None
        added = code_added_handles(repo_key(repo))
        if not handles or handle in handles or any(
                _PAGE_WIDE_HANDLES.match(h) or (h in added and code_handle_applies(added[h], handle)) for h in handles):
            continue
        v["templates_not_on_page"].append({"target": t.id, "template": path, "page": t.page, "page_handle": handle,
                                           "placed_by": sorted(handles)[:6]})


def _recover_locator_from_citation(t: UiTarget, scans: _Scans) -> Optional[Dict[str, Any]]:
    """Last resort for a target the model left with no locator and no eid that resolved to an element (seen live: a
    details-accordion toggle whose template line was cited correctly but never got a locator; the live page renders
    it as plain clickable text, so it was never even live-probed, and a requirement the task/expected behaviour named
    silently ended up with no case for it). Scans the target's own cited template lines (the same file the explorer
    already named) for the nearest element, and returns the best `locators_for` option for it -- which already prefers
    a stronger selector but falls back to visible text, exactly like a model-supplied locator would. None if no
    element is found nearby, or it has nothing `locators_for` can build a locator from (unchanged in that case: the
    target still ends up `locator_basis: "unknown"`, as before)."""
    best: Optional[Dict[str, Any]] = None
    best_dist: Optional[int] = None
    for _, path, a, b, _commit in _cites(t):
        if not is_template(path):
            continue
        for el in scans.get(path) or []:
            if a - WIDEN_LINES <= el["line"] <= b + WIDEN_LINES:
                dist = min(abs(el["line"] - a), abs(el["line"] - b))
                if best_dist is None or dist < best_dist:
                    best, best_dist = el, dist
    if best is None:
        return None
    options = locators_for(best)
    return options[0] if options else None


def check_target(t: UiTarget, repo: RepoAtCommit, ledger: Optional[EvidenceLedger], scans: _Scans,
                 theme_list: List[str], configured: Optional[str], v: Dict[str, List[Any]],
                 page_handle_: Optional[str] = None) -> bool:
    """Check and repair one target in place; append findings to `v`. False = reject the target."""
    # 1. citations
    kept: List[str] = []
    for c in t.code:
        problem, _ = check_citation(c, repo, ledger)
        if problem:
            v["citations_dropped"].append({"target": t.id, "citation": c, "problem": problem})
        else:
            kept.append(c)
    t.code = kept
    if not t.code:
        v["targets_rejected"].append({"target": t.id, "reason": "no valid KB citation"})
        return False
    if not t.locator and t.kind not in {"page", "widget"}:
        recovered = _recover_locator_from_citation(t, scans)
        if recovered:
            t.locator = recovered["playwright"]
            v["locators_recovered"].append({"target": t.id, "locator": t.locator, "basis": recovered["basis"]})
            # falls through to the normal checks below, exactly as if the model had written this locator itself --
            # including the "must reach an element of the cited lines" re-check, which it trivially passes since the
            # locator came from an element found in those very lines
    if t.kind == "page" and not t.locator:
        t.locator_basis = "unknown"
        return True

    # 2. live theme
    for i, path, a, b, commit in _cites(t):
        live = _live_copy(path, repo, theme_list) if configured else None
        if not live or not t.locator:
            continue
        hit = match_locator(t.locator, scans.get(live) or [])["matches"]
        if hit:
            new = _cite(live, hit[0]["line"], hit[0]["line"], commit)
            if check_citation(new, repo, None)[0] is None:
                t.code[i] = new
                v["citations_moved_to_live_theme"].append({"target": t.id, "from": f"{path}:{a}-{b}", "to": new})
        else:
            v["not_in_live_theme"].append({"target": t.id, "cited": f"{path}:{a}-{b}", "theme_renders": live,
                                           "locator": t.locator})

    if not t.locator:
        t.locator_basis = "unknown"
        if t.kind not in {"page", "widget"}:
            v["no_locator"].append({"target": t.id})
        return True

    # 3. the locator must reach an element of the cited template lines
    kind, basis = locator_kind(t.locator)
    t.locator_basis = basis  # type: ignore[assignment]
    templates = [(i, p, a, b, c) for i, p, a, b, c in _cites(t) if is_template(p)]
    if not parse_locator(t.locator):
        v["locators_unparsed"].append({"target": t.id, "locator": t.locator})
        t.locator_basis = "unknown"
        return True
    if not templates:
        v["no_template_cited"].append({"target": t.id, "locator": t.locator})
        return True
    element: Optional[Dict[str, Any]] = None
    file_elements: List[Dict[str, Any]] = []
    element_path = ""
    for widen in (0, WIDEN_LINES):  # the cited lines first; a few lines around them only when nothing is inside
        for i, path, a, b, commit in templates:
            els = scans.get(path) or []
            in_range = [e for e in els if a - widen <= e["line"] <= b + widen]
            hit = match_locator(t.locator, in_range)["matches"]
            if hit:
                element, file_elements, element_path = hit[0], els, path
                break
        if element is not None:
            break
    if element is None:  # elsewhere in a cited file: move the citation to the element
        for i, path, a, b, commit in templates:
            els = scans.get(path) or []
            hit = match_locator(t.locator, els)["matches"]
            if hit:
                element, file_elements, element_path = hit[0], els, path
                new = _cite(path, hit[0]["line"], hit[0]["line"], commit)
                t.code[i] = new
                v["citations_moved_to_element"].append({"target": t.id, "from": f"{path}:{a}-{b}", "to": new})
                break
    if element is None:
        v["locators_not_in_code"].append({"target": t.id, "locator": t.locator,
                                          "cited": [f"{p}:{a}-{b}" for _, p, a, b, _ in templates]})
        t.locator_basis = "unknown"
        return True

    # 4. the element must be able to be what the target says (a 'button' that is a <div> wrapper is the wrong element); a
    # script-bound element (onclick, data-mage-init, data-bind, data-role) is a real click target whatever its tag
    if kind_fits(t.kind, element) is False and not (
            t.kind in {"button", "link"} and any(element.get(k) for k in ("onclick", "mage_init", "data_bind"))):
        hidden = str(element.get("type") or "").lower() == "hidden"
        v["targets_kind_mismatch"].append({"target": t.id, "kind": t.kind, "tag": element.get("tag"), "locator": t.locator,
                                           **({"hidden_input": True} if hidden else {})})

    # 5. a better locator of the same element
    # only to a written selector (test id, id, name, aria-label), or from a bare CSS class to role + name: a text or
    # placeholder is not steadier than what the model chose
    promotable = {"testid", "id", "name", "aria-label"} | ({"role"} if kind == "css" else set())
    options = [o for o in locators_for(element) if o["kind"] in promotable]
    best = min(options, key=lambda o: _KIND_RANK.get(o["kind"], 9)) if options else None
    if best and _KIND_RANK.get(best["kind"], 9) < _KIND_RANK.get(kind, 9) and best["playwright"] != t.locator:
        scoped_before = match_locator(t.locator, file_elements)["scoped"]
        if not (scoped_before and best["kind"] not in {"testid", "id"}):
            v["locators_promoted"].append({"target": t.id, "from": t.locator, "to": best["playwright"], "kind": best["kind"]})
            t.alternatives = _merge([t.locator], t.alternatives)
            t.locator = best["playwright"]
            kind, basis = best["kind"], best["basis"]
            t.locator_basis = basis  # type: ignore[assignment]

    # 6. scope to the form
    res = match_locator(t.locator, file_elements)
    base = t.locator
    if element.get("form") and kind not in {"testid", "id"} and not res["scoped"] and t.locator.strip().startswith("page."):
        scoped = scope_to(element["form"], t.locator)
        if match_locator(scoped, file_elements)["matches"]:
            v["locators_scoped"].append({"target": t.id, "from": t.locator, "to": scoped})
            t.alternatives = _merge([t.locator], t.alternatives)
            t.locator = scoped
    if kind not in {"testid", "id"}:
        # elements in other branches of an if / else are never on the page together: only the same conditions count
        # an element whose text is computed matches any name: it is a duplicate only of another computed one
        def same_lines(loc: str) -> List[int]:
            return sorted({e["line"] for e in match_locator(loc, file_elements)["matches"]
                           if e.get("shown_when") == element.get("shown_when")
                           and (not e.get("text_computed") or element.get("text_computed"))})

        same = same_lines(t.locator)
        if len(same) > 1:
            # several elements of the template match (two inputs of one form, both `input.input-text`, their ids
            # computed): the nearest ancestor that only this one is inside (`div.field-name-firstname`)
            for anc in element.get("ancestors", []):
                cand = scope_to(anc, base)
                if element in match_locator(cand, file_elements)["matches"] and same_lines(cand) == [element["line"]]:
                    v["locators_scoped"].append({"target": t.id, "from": t.locator, "to": cand,
                                                 "because": f"several elements of its template match (lines {same[:10]})"})
                    t.alternatives = _merge([t.locator], t.alternatives)
                    t.locator = cand
                    break
            else:
                v["locators_ambiguous_in_file"].append({"target": t.id, "locator": t.locator, "lines": same[:10]})

    # 6b. the same markup in another template of the module (a block that can be on the same page); an id too, since
    # an id is not always unique on a live page
    if kind != "testid":
        _unique_among_siblings(t, element, file_elements, element_path, repo, scans, configured, v, page_handle_)

    # 7. conditions: from every cited element the locator reaches. Two citations in the two branches of an if / else
    # are alternatives, not a conjunction: keep what all branches share and list the rest as "one of"
    branches: List[List[str]] = []
    for _, path, a, b, _ in _cites(t):
        if not is_template(path):
            continue
        els = scans.get(path) or []
        for widen in (0, WIDEN_LINES):
            hit = match_locator(t.locator, [e for e in els if a - widen <= e["line"] <= b + widen])["matches"]
            if hit:
                for h in hit:
                    c = _element_conditions(h)
                    if c not in branches:
                        branches.append(c)
                break
    if not branches:
        branches = [_element_conditions(element)]
    conds = [c for c in branches[0] if all(c in br for br in branches[1:])]
    rest = [[c for c in br if c not in conds] for br in branches]
    if len(rest) == 2 and sorted(map(len, rest)) == [1, 1] and (
            rest[0][0] == f"not ({rest[1][0]})" or rest[1][0] == f"not ({rest[0][0]})"):
        rest = [[], []]  # (X) or (not X): no condition
    if len(branches) > 1 and any(rest):
        conds.append("one of: " + " | ".join("(" + (" and ".join(r) if r else "no further condition") + ")" for r in rest))
    # the code's conditions replace raw template conditions the model copied (often from one branch only);
    # the model's own words stay
    model_words = [c for c in t.shown_when if not _RAW_COND.match(c)]
    t.shown_when = _merge(conds, model_words)
    cfg = sorted({c for br in branches for c in br if _CONFIG_COND.search(c)}, key=lambda c: c)
    if cfg:
        v["config_dependent"].append({"target": t.id, "conditions": cfg, "defaults": config_defaults(cfg, repo),
                                      "note": "admin settings: the live store may have them off"})
    return True


def _has_routes(repo: RepoAtCommit) -> bool:
    from src.qa_gen.agentic.context_checks import repo_key, route_table

    return repo.repo_dir is not None and repo.head_matches and bool(route_table(repo_key(repo)))


def _merge_same_element(targets: List[UiTarget], v: Dict[str, List[Any]]) -> List[UiTarget]:
    """Targets on the same page with the same locator name one element. Of the same kind they are one target (requirement
    ids, steps, conditions, citations and notes merged into the first). Of different kinds one of them names the wrong
    element: reported (blocking), since a test would act on the wrong thing (seen live: a 'Back link' target holding the
    'Create an Account' button's locator, so the case clicked submit and the URL check failed as an 'app bug')."""
    groups: Dict[Tuple[str, str], List[UiTarget]] = {}
    for t in targets:
        if t.locator:
            groups.setdefault((_norm_page(t.page), re.sub(r"\s+", "", t.locator)), []).append(t)
    drop: set = set()
    for ts in groups.values():
        if len(ts) < 2:
            continue
        if len({t.kind for t in ts}) == 1:
            keep = ts[0]
            for o in ts[1:]:
                keep.requirement_ids = list(dict.fromkeys([*keep.requirement_ids, *o.requirement_ids]))
                keep.navigation = _merge(keep.navigation, o.navigation)
                keep.state = _merge(keep.state, o.state)
                keep.shown_when = _merge(keep.shown_when, o.shown_when)
                keep.code = _merge(keep.code, o.code)
                keep.alternatives = _merge(keep.alternatives, [a for a in o.alternatives if a != keep.locator])
                if o.note and o.note not in (keep.note or ""):
                    keep.note = f"{keep.note} | {o.note}" if keep.note else o.note
                drop.add(id(o))
            v["targets_merged"].append({"target": keep.id, "merged": [o.id for o in ts[1:]], "locator": keep.locator})
        else:
            ids = [t.id for t in ts]
            for t in ts:
                v["targets_share_locator"].append({"target": t.id, "group": ids, "locator": t.locator,
                                                   "names": [f"{x.id} ({x.kind} '{x.name}')" for x in ts]})
    return [t for t in targets if id(t) not in drop]


# a requirement about what the user is told: only then is a field's validation message a target
_MESSAGE_WORDS = re.compile(r"\b(error|message|valid|invalid|required|reject|warn|mismatch|match|same value|minimum|maximum)",
                            re.I)
_ERROR_ID = re.compile(r"""idOrName\(\s*\w+\s*\)\s*\+\s*['"](-[\w-]+)['"]""")
_PLAIN_ID = re.compile(r"^[A-Za-z_][\w-]*$")
_CHECKABLE = {"checkbox", "radio"}


@lru_cache(maxsize=8)
def _validator_message_id(repo_key_: Tuple[str, ...]) -> Optional[Tuple[str, str]]:
    """(id suffix, citation) of the client-side validator in the code that writes each field's message in an element of
    its own, whose id is the field's id (a checkbox or radio: its name) plus a suffix: jQuery Validate's
    `idOrName(element) + '-error'`, used by Magento and many other sites. None when the code holds no such validator:
    then no message element is assumed (nothing is invented)."""
    import subprocess

    from src.qa_gen.agentic.context_checks import _repo_from_key

    repo = _repo_from_key(repo_key_)
    if repo.repo_dir is None:
        return None
    in_git = (repo.repo_dir / ".git").exists() and bool(repo.commit)
    args = ["git", "-C", str(repo.repo_dir), "grep", *([] if in_git else ["--no-index"]), "-n", "-E",
            r"idOrName\(\s*\w+\s*\)\s*\+\s*['\"]-", *([repo.commit] if in_git else [])]
    try:
        r = subprocess.run([*args, "--", "*.js"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    hits: List[Tuple[int, str, int, str]] = []
    for row in (r.stdout or "").splitlines():
        if repo.commit and row.startswith(f"{repo.commit}:"):
            row = row[len(repo.commit) + 1:]
        path, _, rest = row.partition(":")
        line, _, text = rest.partition(":")
        m = _ERROR_ID.search(text)
        if m and line.isdigit():
            generated = path.startswith(("var/", "pub/", "generated/", "dev/")) or ".min." in path
            hits.append((int(generated) * 2 + int(path.startswith("vendor/")), path, int(line), m.group(1)))
    if not hits:
        return None
    _, path, line, suffix = min(hits, key=lambda h: (h[0], len(h[1]), h[1]))
    return suffix, _cite(path, line, line, repo.commit)


def _field_identity(t: UiTarget, repo: RepoAtCommit) -> Tuple[Optional[str], Optional[str], str]:
    """(id, name, type) of a field target's element: from its eid (the scanned element), else from an id locator."""
    rec = _resolve_eid(t.eid, repo) if t.eid else None
    if rec is not None:
        return rec.get("id"), rec.get("name"), str(rec.get("type") or t.constraints.get("type") or "").lower()
    m = re.search(r"#([A-Za-z_][\w-]*)'\)\s*$", t.locator or "")
    return (m.group(1) if m else None), None, str(t.constraints.get("type") or "").lower()


def add_runtime_messages(m: UiMap, brief: ContextBrief, repo: RepoAtCommit, v: Dict[str, List[Any]]) -> None:
    """A client-side validation message is in no template: the validator script creates it when the check fails, so the
    explorer can never cite it and, without it, a test reads the field's own value instead of the message (seen live:
    'expected "Please enter a valid email address", actual "invalid-email"' reported as an app bug three times). For every
    field with validation rules that serves a requirement about what the user is told, add a `message` target (runtime)
    at the element the code's own validator writes, citing that code."""
    for x in _message_targets(m, brief, repo, None):
        v["runtime_messages_added"].append(x)


def live_message_targets(m: UiMap, brief: ContextBrief, repo: RepoAtCommit,
                         live_attrs: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """`add_runtime_messages` for the fields the live probe found validated, keyed by their live id / name (for a
    field whose id its template computes); adds the targets to `m` and returns one record each."""
    return _message_targets(m, brief, repo, live_attrs)


def _message_targets(m: UiMap, brief: ContextBrief, repo: RepoAtCommit,
                     live_attrs: Optional[Dict[str, Dict[str, Any]]]) -> List[Dict[str, Any]]:
    if repo.repo_dir is None:
        return []
    from src.qa_gen.agentic.context_checks import repo_key

    conv = _validator_message_id(repo_key(repo))
    if conv is None:
        return []
    suffix, lib_cite = conv
    req_text = {r.id: r.text or "" for r in brief.requirements}
    have = {re.sub(r"\s+", "", t.locator or "") for t in m.targets}
    served = {t.for_target for t in m.targets if t.runtime and t.for_target}
    added: List[UiTarget] = []
    records: List[Dict[str, Any]] = []
    for t in m.targets:
        if t.kind != "field" or t.runtime or t.id in served:
            continue
        live = (live_attrs or {}).get(t.id) if live_attrs is not None else None
        if live_attrs is not None and not live:
            continue
        if live is None and not (t.constraints.get("validators") or t.constraints.get("required")):
            continue
        reqs = [r for r in t.requirement_ids if _MESSAGE_WORDS.search(req_text.get(r, ""))]
        if not reqs:
            continue
        if live is not None:
            el_id, el_name, typ = live.get("id"), live.get("name"), str(live.get("type") or "").lower()
        else:
            el_id, el_name, typ = _field_identity(t, repo)
            if el_id and re.search(r"[<$]", el_id):
                el_id = None  # a computed id (`<?= $block->getFieldId(...) ?>`): the live probe reads it
        if typ == "hidden":
            continue
        key = el_name if typ in _CHECKABLE and el_name else (el_id or el_name)
        if not key or "'" in key or '"' in key or re.search(r"[<$]", key):
            continue
        mid = f"{key}{suffix}"
        loc = f"page.locator('#{mid}')" if _PLAIN_ID.match(mid) else f"page.locator('[id=\"{mid}\"]')"
        if re.sub(r"\s+", "", loc) in have:
            continue
        name = re.sub(r"\s*(field|input|box)\s*$", "", t.name or t.id, flags=re.I).strip() or t.id
        msg = UiTarget(
            id=f"{t.id}-msg", requirement_ids=reqs, page=t.page, kind="message", name=f"{name} validation message",
            locator=loc, navigation=[*t.navigation, f"fill {t.id} with an invalid value (or leave it empty) and submit its "
                                                    "form: the validator writes this message then"],
            shown_when=[f"after the client-side validation of {t.id} fails"], code=[lib_cite, *t.code[:1]],
            note=(f"Written at runtime by the site's validator (id = the field's {'name' if typ in _CHECKABLE else 'id'} + "
                  f"'{suffix}'), so it is in no template and absent when the page loads. Read the message text here, never "
                  f"the value of {t.id}." + (" The field's id was read from the live page (its template computes it)."
                                             if live is not None else "")),
            runtime=True, for_target=t.id)
        msg.locator_basis = locator_kind(loc)[1]  # type: ignore[assignment]
        added.append(msg)
        have.add(re.sub(r"\s+", "", loc))
        records.append({"target": msg.id, "field": t.id, "locator": loc, "rule": lib_cite,
                        **({"from": "live page"} if live is not None else {})})
    m.targets.extend(added)
    if live_attrs is not None:  # the map is final already: its coverage is not computed again
        for msg in added:
            for r in msg.requirement_ids:
                m.coverage.setdefault(r, [])
                if msg.id not in m.coverage[r]:
                    m.coverage[r].append(msg.id)
    return records


def validate_ui_map(m: UiMap, brief: ContextBrief, repo: RepoAtCommit, ledger: Optional[EvidenceLedger],
                    theme_list: Optional[List[str]] = None, pack: Optional[Dict[str, Any]] = None) -> UiMap:
    """Check and repair the map in place (see module doc). With an evidence `pack` (explore_pack.build_pack), the
    deterministic repairs of `autofix_map` run first and are listed in `validation.autofixed`."""
    from src.qa_gen.agentic.themes import candidate_themes

    configured = (brief.kb or {}).get("theme")
    themes_checked = theme_list if theme_list is not None else (candidate_themes(repo, configured) if repo.head_matches else [])
    autofixed = autofix_map(m, brief, pack, repo, themes_checked)
    v: Dict[str, List[Any]] = {k: [] for k in (
        "citations_dropped", "targets_rejected", "citations_moved_to_live_theme", "not_in_live_theme", "no_locator",
        "locators_recovered", "locators_unparsed", "no_template_cited", "citations_moved_to_element", "locators_not_in_code", "locators_promoted",
        "locators_scoped", "locators_shared_with_other_templates", "locators_ambiguous_in_file", "pages_behind_a_setting",
        "widget_templates_not_used", "templates_not_on_page", "config_dependent", "unknown_requirement_ids",
        "requirements_not_mapped", "pages_not_in_brief", "pages_unverified", "targets_merged", "targets_share_locator",
        "targets_kind_mismatch", "runtime_messages_added", "eid_locator_conflicts", "targets_name_mismatch")}
    v["autofixed"] = autofixed
    v["eid_locator_conflicts"] = [{"target": x["target"], "locator": x["from"], "eid": x["to"], "element": x.get("note")}
                                  for x in autofixed if x.get("fix") == "eid_locator_conflict"]
    v["targets_name_mismatch"] = [{"target": x["target"], "name": x["from"], "eid": x["to"], "element": x.get("note")}
                                  for x in autofixed if x.get("fix") == "name_element_mismatch"]
    scans = _Scans(repo)
    req_ids = {r.id for r in brief.requirements}
    kept: List[UiTarget] = []
    seen_ids: set = set()
    handles: Dict[str, Optional[str]] = {}
    for t in m.targets:
        if t.id in seen_ids:  # duplicate ids: number them so coverage stays exact
            t.id = f"{t.id}-{len(seen_ids)}"
        seen_ids.add(t.id)
        bad = [r for r in t.requirement_ids if r not in req_ids]
        if bad:
            v["unknown_requirement_ids"].append({"target": t.id, "ids": bad})
            t.requirement_ids = [r for r in t.requirement_ids if r in req_ids]
        if t.page not in handles:
            handles[t.page] = page_handle(t.page, brief.url, repo) if repo.repo_dir is not None else None
        if check_target(t, repo, ledger, scans, themes_checked, configured, v, handles[t.page]):
            kept.append(t)
            _templates_on_page(t, brief, repo, v)
    m.targets = _merge_same_element(kept, v)
    add_runtime_messages(m, brief, repo, v)

    # coverage
    cov: Dict[str, List[str]] = {r.id: [] for r in brief.requirements}
    for t in m.targets:
        for r in t.requirement_ids:
            cov.setdefault(r, []).append(t.id)
    unmapped = {u.requirement_id for u in m.unmapped}
    for r in brief.requirements:
        # a requirement seen on the live page (catalogue mode) may have no template to map: the agent finds it by its live name
        if r.status == "cited" and not r.live and not cov.get(r.id) and r.id not in unmapped:
            v["requirements_not_mapped"].append(r.id)
    m.coverage = cov

    # pages
    known = {p.strip() for r in brief.requirements for p in r.pages} | {p.strip() for p in brief.candidate_urls}
    known |= {p.path for p in m.pages}
    for t in m.targets:
        page = (t.page or "").split("?")[0].strip()
        if not page or page in known or (t.page or "").strip() in known:
            continue
        cls = classify_url(page, brief.url, repo)
        if cls.get("status") == "unknown" and not cls.get("post_only") and not _has_routes(repo):
            # no routes.xml in the project (not Magento): an unknown path is unverified, not wrong
            v["pages_unverified"].append({"target": t.id, "page": t.page, "status": "unknown",
                                          "note": "the project declares no routes the code can check this path against"})
        elif cls.get("status") in {"unknown", "front_name", "external"} or cls.get("post_only"):
            v["pages_not_in_brief"].append({"target": t.id, "page": t.page, "status": cls.get("status"),
                                            "note": cls.get("note")})
    _page_settings(m, repo, scans, v)
    _widget_templates(brief, m, repo, v)

    m.validation = {
        "targets_in": len(seen_ids), "targets_kept": len(m.targets),
        "theme": {"configured": configured, "checked": themes_checked},
        **v,
        "basis_counts": {b: sum(1 for t in m.targets if t.locator_basis == b) for b in ("kb_selector", "semantic", "css", "unknown")},
    }
    blocking = ("targets_rejected", "not_in_live_theme", "locators_unparsed", "locators_not_in_code", "no_template_cited",
                "templates_not_on_page", "targets_share_locator",
                "requirements_not_mapped", "unknown_requirement_ids", "pages_not_in_brief")
    m.done_when = {
        "every_cited_requirement_has_a_target_or_a_reason": not v["requirements_not_mapped"],
        "every_target_cites_code": not v["targets_rejected"],
        "every_locator_found_in_cited_template": not (v["locators_not_in_code"] or v["locators_unparsed"] or v["no_template_cited"]),
    }
    m.validation["ok"] = not any(v[k] for k in blocking)
    return m


def issues_for_revision(m: UiMap) -> List[str]:
    v = m.validation
    out: List[str] = []
    for x in v.get("targets_rejected", []):
        out.append(f"{x['target']}: {x['reason']}. Read the template or code that renders it and cite those lines.")
    for x in v.get("citations_dropped", []):
        out.append(f"{x['target']}: citation {x['citation']} is not valid ({x['problem']}). Copy citations from tool results only.")
    for x in v.get("not_in_live_theme", []):
        out.append(f"{x['target']}: you cite {x['cited']}, but the live theme renders {x['theme_renders']}, where the locator "
                   f"{x['locator']} was not found. Scan that file (ui_scan) and use its element.")
    for x in v.get("locators_unparsed", []):
        out.append(f"{x['target']}: locator {x['locator']!r} is not Playwright locator code (e.g. page.locator('#id'), "
                   "page.getByRole('button', { name: 'Search' })).")
    for x in v.get("no_template_cited", []):
        out.append(f"{x['target']}: locator {x['locator']} needs the template that renders the element in `code` "
                   "(a .phtml / .html line), not only PHP, XML or JS.")
    for x in v.get("locators_not_in_code", []):
        out.append(f"{x['target']}: locator {x['locator']} matches no element in {', '.join(x['cited'])}. Use an id, name, "
                   "class or text written in that template (ui_scan lists them), or cite the template that has it.")
    # `locators_shared_with_other_templates` is not sent back: code already tried every ancestor scope and every other
    # locator of the element; it stays in the map as a doubt and the live probe's match count settles it
    for x in v.get("targets_share_locator", []):
        if x["target"] == x["group"][0]:
            out.append(f"{' and '.join(x['names'])} have the same locator {x['locator']}, so one of them names the wrong "
                       "element. Give each the eid of its own element (the pack lists them), or drop the wrong one.")
    for x in v.get("eid_locator_conflicts", []):
        out.append(f"{x['target']}: its locator {x['locator']} does not reach its eid {x['eid']} ({x['element']}), so code "
                   "used the eid's element. If that is not the element you mean, give the eid of the right one (the pack "
                   "or ui_scan lists it); a locator alone must match an element written in the template.")
    for x in v.get("targets_name_mismatch", []):
        out.append(f"{x['target']}: it is named '{x['name']}' but its eid {x['eid']} is {x['element']}, which shares no "
                   "word with that name. Check the file as well as the line: give the eid of the element the name means "
                   "(the pack lists every template's elements under its own file), or rename the target.")
    for x in v.get("targets_kind_mismatch", []):
        if x.get("hidden_input"):
            out.append(f"{x['target']}: its element is a hidden input ({x['locator']}): no user types into or clicks it, "
                       f"so it cannot be a {x['kind']}. If the name means a visible control, give that control's eid "
                       "(check the file as well as the line: the pack lists each template's elements under its own "
                       "file); drop the target if no case needs it.")
            continue
        out.append(f"{x['target']}: it is a {x['kind']} but its element is a <{x['tag']}> ({x['locator']}). Use the eid "
                   f"of the {x['kind']} itself (the pack lists it), not of a wrapper or a neighbour.")
    for x in v.get("pages_behind_a_setting", []):
        if x["default_takes_this_branch"]:
            continue
        sets = ", ".join(f"{d['setting']} (default {d['default']!r})" if d.get("default") is not None
                         else f"{d['setting']} (no default: off unless set in the admin)" for d in x["defaults"]) or "an admin setting"
        out.append(f"page {x['page']} is used only when {' and '.join(x['conditions'])} ({x['code']}), and {sets} does not "
                   "take that branch by default. Make the page of the other branch the main page, keep this one in "
                   "how_to_reach as the page used when the setting is on, and say so in the target notes. Then check that every "
                   "target on the new page cites a template that page's layout renders.")
    for x in v.get("templates_not_on_page", []):
        out.append(f"{x['target']}: it cites {x['template']}, which layout places only on {', '.join(x['placed_by'])}, "
                   f"not on {x['page']} (layout handle {x['page_handle']}). Read the layout of {x['page_handle']} to find "
                   "the template that page renders, ui_scan it and use its element.")
    for x in v.get("widget_templates_not_used", []):
        out.append(f"{x['requirement']}: it cites {x['js']}, a script of a module that draws its own markup "
                   f"({', '.join(x['templates'])}), but no target of {x['requirement']} cites that module's templates. "
                   "ui_scan them and map the requirement to what the script renders (the script may replace the "
                   "core widget), or say in a target note why the core markup is the one shown.")
    for r in v.get("requirements_not_mapped", []):
        out.append(f"{r}: no target and no entry in `unmapped`. Map it, or say in `unmapped` why it has no UI.")
    for x in v.get("unknown_requirement_ids", []):
        out.append(f"{x['target']}: requirement ids {x['ids']} are not in the brief.")
    for x in v.get("pages_not_in_brief", []):
        out.append(f"{x['target']}: page {x['page']} is not a page of the brief and is not a known route "
                   f"({x.get('status')}: {x.get('note') or ''}).")
    return out


# ----------------------------------------------------------------------------------------------------------------------
# deterministic repairs from the evidence pack (explore_pack.build_pack), before any issue goes back to the model
# ----------------------------------------------------------------------------------------------------------------------
def _cite_file_line(c: str) -> Optional[Tuple[str, int, int]]:
    m = _CITE_PARTS.match(c.strip().strip("[]`"))
    if not m:
        return None
    a = int(m.group("a"))
    return m.group("path"), a, int(m.group("b") or a)


def _rec_matches(locator: Optional[str], rec: Dict[str, Any]) -> bool:
    return bool(locator) and bool(match_locator(locator, [rec])["matches"])


def _pack_element_for(t: UiTarget, els: Dict[str, Dict[str, Any]], repo: RepoAtCommit, themes: List[str]) -> Optional[str]:
    """The pack element a target means: on its cited template lines (live copy), reached by its locator, or the only
    element of a one-line citation; else the only element of the cited files its locator reaches."""
    files: Dict[str, List[Tuple[int, int]]] = {}
    for c in t.code:
        got = _cite_file_line(c)
        if got and is_template(got[0]):
            live = _live_copy(got[0], repo, themes) if themes else None
            files.setdefault(live or got[0], []).append((got[1], got[2]) if not live else (0, 10 ** 9))
    if not files:
        return None
    in_files = {eid: r for eid, r in els.items() if r["file"] in files}
    in_range = {eid: r for eid, r in in_files.items() if any(a <= r["line"] <= b for a, b in files[r["file"]])}
    if t.locator:
        for pool in (in_range, in_files):
            hits = sorted(eid for eid, r in pool.items() if _rec_matches(t.locator, r))
            if len(hits) == 1:
                return hits[0]
        return None
    one_line = [eid for eid, r in in_range.items() if any(a == b for a, b in files[r["file"]])]
    return one_line[0] if len(one_line) == 1 else None


_CONTAINER_TAGS = {"div", "ul", "ol", "section", "table", "nav", "aside", "header", "footer", "main", "article", "dl"}


def _best_locator(rec: Dict[str, Any]) -> Optional[str]:
    """The element's best locator, scoped to its form when it is not anchored on an id or a test id."""
    locs = rec.get("locators") or []
    if not locs:
        return None
    best = locs[0]
    if rec.get("tag") in _CONTAINER_TAGS and locator_kind(best)[0] == "text":
        # the text of a container is its children's text: a class locator names the container itself
        best = next((x for x in locs if locator_kind(x)[0] != "text"), best)
    kind, _ = locator_kind(best)
    if rec.get("form") and kind not in {"testid", "id"}:
        return scope_to(rec["form"], best)
    return best


def _branch_citations(t: UiTarget, rec: Dict[str, Any], repo: Optional[RepoAtCommit],
                      keep_files: Optional[set] = None) -> List[str]:
    """The target's other template citations whose lines hold an element its locator reaches (not `rec` itself): the
    same element written in another branch of an if / else, so check_target can say 'one of' instead of keeping one
    branch's conditions as hard ones. `keep_files`: only citations in these files count (a page move)."""
    if repo is None or not t.locator:
        return []
    out: List[str] = []
    for c in t.code:
        got = _cite_file_line(c)
        if not got or not is_template(got[0]) or c == rec["citation"] or c in out:
            continue
        path, a, b = got
        if keep_files is not None and path not in keep_files:
            continue
        els = [e for e in (_scanned(repo, path) or []) if a <= e["line"] <= b
               and not (path == rec["file"] and e["line"] == rec["line"] and e.get("tag") == rec.get("tag"))]
        if els and match_locator(t.locator, els)["matches"]:
            out.append(c)
    return out


def _cites_element(c: str, rec: Dict[str, Any]) -> bool:
    """The citation `c` covers the line of the pack element `rec`."""
    fl = _cite_file_line(c)
    return bool(fl) and fl[0] == rec.get("file") and fl[1] <= int(rec.get("line") or 0) <= fl[2]


def _set_element(t: UiTarget, rec: Dict[str, Any], keep_old_locator: bool = True, repo: Optional[RepoAtCommit] = None,
                 keep_files: Optional[set] = None) -> None:
    """Point a target at a pack element: eid, locator, its citation first, conditions, constraints. Other template
    citations stay when the (new) locator reaches an element on their lines (another branch of the same element); the
    rest of the template citations are replaced; non-template citations stay."""
    if keep_old_locator and t.locator and not _rec_matches(t.locator, rec):
        t.alternatives = _merge([t.locator], t.alternatives)
    if not t.locator or not _rec_matches(t.locator, rec):
        t.locator = _best_locator(rec)
    branches = _branch_citations(t, rec, repo, keep_files)
    others = [c for c in t.code if not ((_cite_file_line(c) or ("", 0, 0))[0] == rec["file"])
              and not (_cite_file_line(c) and is_template((_cite_file_line(c) or ("",))[0]))]
    t.code = [rec["citation"]] + branches + others
    t.eid = rec["eid"]
    if rec.get("constraints") and not t.constraints:
        t.constraints = dict(rec["constraints"])


def _off_default_pages(pack: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Normalised page -> {page, default (branch row), branch (row)} for every form branch the default configuration
    does not take while another branch of the same form is taken by default."""
    out: Dict[str, Dict[str, Any]] = {}
    for fe, rows in sorted((pack.get("forms") or {}).items()):
        default = [r for r in rows if r.get("default_taken") and r.get("page")]
        for r in rows:
            if r.get("page") and not r.get("default_taken") and default and default[0]["page"] != r["page"]:
                out.setdefault(_norm_page(r["page"]), {"page": r["page"], "default": default[0], "branch": r, "form": fe})
    return out


_COND_WORDS = re.compile(r"[A-Za-z_]\w{2,}")
_COND_SKIP = {"if", "not", "and", "elseif", "after", "block", "this", "true", "false", "null", "one", "of"}


def _cond_signature(conds: List[str]) -> set:
    """(negated, identifier) pairs of a list of template conditions: `not (if $block->getResultCount())` ->
    {(True, 'getResultCount')}."""
    out = set()
    for c in conds:
        neg = c.strip().startswith("not (")
        out |= {(neg, w) for w in _COND_WORDS.findall(c) if w.lower() not in _COND_SKIP}
    return out


def _condition_likeness(a: List[str], b: List[str]) -> int:
    """How alike two elements' rendering conditions are: shared (polarity, identifier) pairs minus the candidate's
    extra conditions (an element in the other branch of the same if is the less likely twin)."""
    sa, sb = _cond_signature(a), _cond_signature(b)
    return len(sa & sb) - len(sb - sa)


# classes that say what kind of thing an element is (any button, any message), not which one: one shared generic class
# is no evidence that two elements play the same role
_ROLE_GENERIC_CLASSES = {"action", "actions", "button", "buttons", "btn", "primary", "secondary", "default", "message",
                         "messages", "item", "items", "field", "fields", "block", "label", "link", "links", "list", "icon",
                         "input", "input-text", "form-control", "control", "form", "text", "small", "large", "toggle"}


def _distinctive_classes(classes: Any) -> set:
    from src.qa_gen.agentic.ui_scan import _plain_class

    return {c for c in (classes or []) if _plain_class(c) and c.lower() not in _ROLE_GENERIC_CLASSES}


_IDENTITY_ATTRS = {"name", "placeholder", "title", "alt", "for", "href", "src", "action", "aria-label", "aria-labelledby",
                   "aria-describedby", "aria-controls"}
_VALUELESS = {"", "true", "false", "0", "1", "none", "auto"}


def _identity_attr(name: str, value: Any) -> bool:
    """Does a CSS attribute selector tell one element from its siblings? An attribute that only states the element's
    kind or state (`type`, `role`, `value`, `disabled`, `checked`, `class`...), or one given without a specific value
    (`[name]`), does not; a name, label, placeholder, link target or a data-/aria- attribute with a value does."""
    if not isinstance(value, str) or value.strip().lower() in _VALUELESS:
        return False
    return name in _IDENTITY_ATTRS or name.startswith(("data-", "aria-"))


def _strong_locator(pw: Optional[str]) -> bool:
    """Does a locator name one element by identity (test id, id, name, aria-label, role with a name, placeholder, label,
    text, or a CSS step with an id, a specific identity attribute or a distinctive class), not only by its kind (`button`,
    `.action`, `input[type=text]`, `button[type=submit]`)?"""
    if not pw:
        return False
    kind, _ = locator_kind(pw)
    if kind in {"testid", "id", "name", "aria-label", "placeholder", "label", "text"}:
        return True
    steps = [s for s in parse_locator(pw) if s["call"] not in {"first", "last", "nth", "filter"}]
    if not steps:
        return False
    last = steps[-1]
    if kind == "role":
        return bool(last.get("name"))
    from src.qa_gen.agentic.ui_scan import _parse_compound

    comp = _parse_compound(re.split(r"\s*>\s*|\s+", (last.get("arg") or "").strip())[-1]) if last.get("arg") else None
    if not comp:
        return False
    return bool(comp.get("id") or _distinctive_classes(comp.get("classes"))
                or any(_identity_attr(k, v) for k, v in (comp.get("attrs") or {}).items()))


def _role_names(rec: Dict[str, Any]) -> set:
    """The element's role-with-name locators (`getByRole('button', { name: 'Search' })`): its role and accessible name."""
    return {x for x in rec.get("locators") or [] if locator_kind(x)[0] == "role" and "name:" in x}


def _equivalent_on(page: str, rec: Optional[Dict[str, Any]], locator: Optional[str], pack: Dict[str, Any]) -> Optional[str]:
    """The element of `page`'s own templates (pack) that plays the role of `rec` / `locator`, by a strong match only:
    the locator reaches it when the locator names an element by identity (`_strong_locator`); else the same tag and the
    same id, name, role + accessible name, or at least one shared distinctive class (generic kind classes such as
    `action`, `button`, `message` do not count). None when nothing matches that strongly."""
    info = (pack.get("pages") or {}).get(page) or {}
    files = info.get("templates") or []
    pool = [(files.index(r["file"]), r["line"], eid, r) for eid, r in (pack.get("elements") or {}).items() if r["file"] in files]
    pool.sort(key=lambda x: (x[0], x[1], x[2]))
    if locator and _strong_locator(locator):
        hits = [(o, ln, eid, r) for o, ln, eid, r in pool if _rec_matches(locator, r)]
        if hits:  # the locator decides the element kind; the rendering conditions pick among its matches
            src = (rec or {}).get("shown_when") or []
            return min(hits, key=lambda x: (-_condition_likeness(src, x[3].get("shown_when") or []), x[0], x[1], x[2]))[2]
    if rec is None and locator:
        last = [s for s in parse_locator(locator) if s["call"] == "locator"]
        from src.qa_gen.agentic.ui_scan import _parse_compound

        comp = _parse_compound(re.split(r"\s*>\s*|\s+", last[-1]["arg"].strip())[-1]) if last else None
        rec = {"tag": (comp or {}).get("tag") or "", "classes": (comp or {}).get("classes") or [], "id": (comp or {}).get("id"),
               "name": ((comp or {}).get("attrs") or {}).get("name")} if comp else None
    if rec is None:
        return None
    want = _distinctive_classes(rec.get("classes"))
    roles = _role_names(rec)
    best: Optional[Tuple[int, ...]] = None
    best_eid: Optional[str] = None
    for order, line, eid, r in pool:
        if rec.get("tag") and r.get("tag") != rec.get("tag"):
            continue
        overlap = len(want & _distinctive_classes(r.get("classes")))
        same_id = bool(rec.get("id")) and r.get("id") == rec.get("id")
        same_name = bool(rec.get("name")) and isinstance(rec.get("name"), str) and r.get("name") == rec.get("name")
        same_role = bool(roles & _role_names(r))
        if not (overlap or same_id or same_name or same_role):
            continue
        cand = (-int(same_id), -int(same_name), -int(same_role), -overlap,
                -_condition_likeness(rec.get("shown_when") or [], r.get("shown_when") or []),
                -int(bool(rec.get("text")) and r.get("text") == rec.get("text")), order * 100000 + line)
        if best is None or (cand, eid) < (best, best_eid or ""):
            best, best_eid = cand, eid
    return best_eid


def _widget_replacements(pack: Dict[str, Any]) -> Tuple[Dict[str, Tuple[str, Dict[str, Any]]], Dict[str, List[str]]]:
    """(core container eid -> (root eid, widget row), container eid -> what makes the replacement uncertain). Per hook
    that unbinds the field: the candidates are ALL top-level components that draw a Knockout template (in any theme's
    copy: counting only the components with a single live copy would hide a rival); the replacement is certain when there
    is one candidate, or, among several, exactly one bound to the field by a selector, and its template has a single
    copy (with several themes' copies and no configured theme the root element depends on the store). Otherwise nothing
    is replaced and the container is listed as ambiguous."""
    groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for r in pack.get("requirements") or []:
        for w in r.get("widgets") or []:
            if w.get("unbinds_core") and not w.get("nested") and w.get("root_elements"):
                rows = groups.setdefault((w.get("element") or "", w.get("hooked_by") or ""), [])
                if all(x.get("alias") != w.get("alias") for x in rows):
                    rows.append(w)
    replace: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    ambiguous: Dict[str, List[str]] = {}
    for key in sorted(groups):
        rows = sorted(groups[key], key=lambda w: str(w.get("alias")))
        if len(rows) > 1:
            bound = [w for w in rows if w.get("bound_by_selector")]
            rows = bound if len(bound) == 1 else rows
        olds = sorted({o for w in rows for o in w.get("replaces_eids") or []})
        for old in olds:
            if len(rows) != 1:
                ambiguous[old] = sorted({str(w.get("alias")) for w in rows} | set(ambiguous.get(old, [])))
                continue
            if not rows[0].get("ko_template_live"):  # one component, but a copy of its template in several themes
                ambiguous[old] = sorted({f"{rows[0].get('alias')} (templates: {', '.join(rows[0].get('ko_templates') or [])})"}
                                        | set(ambiguous.get(old, [])))
                continue
            got = (rows[0]["root_elements"][0], rows[0])
            if old in replace and replace[old][0] != got[0]:
                ambiguous[old] = sorted({str(replace[old][1].get("alias")), str(rows[0].get("alias"))})
                continue
            replace.setdefault(old, got)
    for old in ambiguous:
        replace.pop(old, None)
    return replace, ambiguous


_NOT_A_FIELD_TYPE = {"submit", "button", "image", "reset"}
_FIELD_ROLES = {"textbox", "searchbox", "combobox", "listbox", "checkbox", "radio", "spinbutton", "slider", "switch"}
_CLICKABLE_ROLES = {"button", "link", "tab", "menuitem", "option"}


def kind_fits(kind: str, el: Dict[str, Any]) -> Optional[bool]:
    """Can an element with this tag / type / role be a target of `kind`? None when the kind has no rule (element,
    message, list, widget, page: any element can be one)."""
    tag = str(el.get("tag") or "").lower()
    typ = str(el.get("type") or (el.get("constraints") or {}).get("type") or "").lower()
    role = str(el.get("role") or "").lower()
    if not tag:
        return None
    if tag == "input" and typ == "hidden" and kind in ("field", "button", "link"):
        return False  # nobody types into or clicks a hidden input (seen live: 'Last Name field' on default_billing)
    if kind == "field":
        return tag in {"select", "textarea"} or (tag == "input" and typ not in _NOT_A_FIELD_TYPE) or role in _FIELD_ROLES
    if kind == "button":
        return tag in {"button", "a"} or (tag == "input" and typ in _NOT_A_FIELD_TYPE) or role in _CLICKABLE_ROLES
    if kind == "link":
        return tag in {"a", "button"} or role in _CLICKABLE_ROLES
    if kind == "form":
        return tag == "form"
    return None


def _file_records(repo: RepoAtCommit, path: str) -> List[Dict[str, Any]]:
    from src.qa_gen.agentic.explore_pack import _records

    return _records(repo, path) if repo.exists(path) else []


def _requirement_pool(t: UiTarget, els: Dict[str, Dict[str, Any]], pack: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The pack elements of the target's requirements (every template the pack found for them, in rank order)."""
    pool: List[str] = []
    for r in (pack or {}).get("requirements") or []:
        if r.get("id") in t.requirement_ids:
            pool += list(r.get("cited_eids") or []) + list(r.get("eids") or [])
    return [els[e] for e in dict.fromkeys(pool) if e in els]


def _element_by_locator(t: UiTarget, rec: Dict[str, Any], els: Dict[str, Dict[str, Any]],
                        repo: RepoAtCommit, pack: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """The one element the target's own locator reaches when its eid names another one: in the eid's file first, then
    in the pack elements of its cited files, then in those of its requirements (an eid with the right line and the wrong
    file comes with a citation of that wrong file: seen live, `div.field-name-firstname input` with the eid and citation
    of the parent template). None when the locator reaches none or several (then the eid decides)."""
    if not t.locator:
        return None
    hits = [r for r in _file_records(repo, rec["file"]) if r["eid"] != rec["eid"] and _rec_matches(t.locator, r)]
    if not hits:
        files = {c[0] for c in (_cite_file_line(x) for x in t.code) if c} - {rec["file"]}
        hits = [r for r in els.values() if r["file"] in files and _rec_matches(t.locator, r)]
    if not hits:
        hits = [r for r in _requirement_pool(t, els, pack) if r["file"] != rec["file"] and _rec_matches(t.locator, r)]
    return hits[0] if len(hits) == 1 else _pick_branch_copy(hits, rec)


def _copy_key(r: Dict[str, Any]) -> Tuple[Any, ...]:
    """What tells two scanned elements apart for a locator: the same key is the same element written twice."""
    return (r.get("file"), str(r.get("tag") or "").lower(), r.get("text"), bool(r.get("text_computed")),
            tuple(r.get("locators") or []), tuple(sorted(r.get("classes") or [])), r.get("id"), r.get("name"),
            r.get("type"), r.get("title"), r.get("aria_label"))


def _pick_branch_copy(hits: List[Dict[str, Any]], rec: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Several elements the locator reaches that are one element written in each branch of an if / else (seen live: the
    A-Z links of a brand filter, once with a search keyword and once without; the locator `link 'A'` reached both, so
    the model's eid, off by two lines on the '0-9' link, replaced it). Which copy is the eid does not change what the
    locator finds: the one whose conditions are most like the eid's, then the nearest line. None when the hits differ."""
    if len(hits) < 2 or len({_copy_key(h) for h in hits}) != 1:
        return None
    conds = list(rec.get("shown_when") or [])

    def rank(h: Dict[str, Any]) -> Tuple[int, int]:
        near = -abs(int(h.get("line") or 0) - int(rec.get("line") or 0)) if h.get("file") == rec.get("file") else -10 ** 6
        return _condition_likeness(conds, list(h.get("shown_when") or [])), near

    return max(hits, key=rank)


def _branch_copy_citations(t: UiTarget, rec: Dict[str, Any], repo: RepoAtCommit) -> List[str]:
    """Citations of the other copies of `rec` (same element in another branch) that the target's locator reaches."""
    return [r["citation"] for r in _file_records(repo, rec["file"])
            if r["eid"] != rec["eid"] and r.get("citation") and _copy_key(r) == _copy_key(rec)
            and _rec_matches(t.locator, r)]


_NAME_STOP = {"field", "input", "button", "link", "form", "page", "box", "text", "element", "message", "area", "selection",
              "select", "the", "and", "for", "with", "div", "span", "group", "control", "required", "action", "primary",
              "secondary", "label", "list", "item", "items", "icon", "wrapper", "container", "block", "section", "main"}


def _words(*parts: Any) -> set:
    text = " ".join(str(p) for p in parts if p)
    return {w.lower() for w in re.findall(r"[A-Za-z]{3,}", text)} - _NAME_STOP


def _abbrev_of(short: str, long: str) -> bool:
    """'qty' of 'quantity', 'pwd' of 'password': the same first letter and the short word's letters in order."""
    if not short or not long or short[0] != long[0]:
        return False
    it = iter(long)
    return all(ch in it for ch in short)


def _eid_in_doubt(t: UiTarget, rec: Dict[str, Any], repo: RepoAtCommit) -> bool:
    """When the target's locator does not reach its eid's element and names no other single element: is the eid itself in
    doubt? Yes when the locator reaches several real elements (none the eid's), or when it reaches none and the target's
    name shares no word with the element (seen live: 'Rating selection field' with the eid of the nickname wrapper). A
    made-up locator on a target whose name fits the element is the usual slip: then the eid stands, silently."""
    hits = [r for r in _file_records(repo, rec["file"]) if _rec_matches(t.locator, r)]
    if hits:
        return True
    want = _words(t.name)
    have = _words(rec.get("id"), rec.get("name"), rec.get("text"), rec.get("label"), rec.get("placeholder"),
                  rec.get("title"), rec.get("aria_label"), *[c.replace("-", " ").replace("_", " ") for c in rec.get("classes") or []])
    if not want or not have:
        return False
    return not any(w == h or _abbrev_of(w, h) or _abbrev_of(h, w) for w in want for h in have)


# words of a target name that say what kind of thing it is, not which one ('GDPR check validation message')
_NAME_KIND_WORDS = {"validation", "error", "errors", "check", "indicator", "checkbox", "radio", "dropdown", "textarea",
                    "tab", "option", "toggle", "entry", "value", "values", "show", "shows", "hidden", "visible"}
_CONTROL_KINDS = ("field", "button", "link")


def _is_hidden_input(rec: Dict[str, Any]) -> bool:
    return str(rec.get("tag") or "").lower() == "input" and str(rec.get("type") or "").lower() == "hidden"

_WRAPPERS_NAMING = 3


def _name_words(name: Optional[str]) -> set:
    return _words(name) - _NAME_KIND_WORDS


def _element_name_words(rec: Dict[str, Any]) -> set:
    """The words an element is known by: its id, name, text, label, placeholder, title, aria label, test id, classes; for
    a control, also those of its nearest wrappers (`div.field.field-name-firstname` around an input whose id the
    template computes)."""
    parts = [rec.get(k) for k in ("id", "name", "text", "label", "placeholder", "title", "aria_label", "testid", "value")]
    parts += [c for c in rec.get("classes") or []]
    if str(rec.get("tag") or "").lower() in ("input", "select", "textarea", "button"):
        parts += list(rec.get("ancestors") or [])[:_WRAPPERS_NAMING]
    return _words(*[re.sub(r"[-_.#\[\]=\"']", " ", str(p)) for p in parts if p])


def _word_meets(w: str, h: str) -> bool:
    from src.qa_gen.agentic.explore_pack import _same_word

    return _same_word(w, h) or (len(w) >= 4 and len(h) >= 4 and (w in h or h in w))


def name_fits_element(name: Optional[str], rec: Dict[str, Any]) -> Optional[bool]:
    """Does a target's name share a word with its element ('Last Name field' ~ `div.field-name-lastname > input`,
    'Add to Cart button' ~ `#product-addtocart-button`)? None when either has no words to compare."""
    want, have = _name_words(name), _element_name_words(rec)
    if not want or not have:
        return None
    return any(_word_meets(w, h) for w in want for h in have)


def _element_named(t: UiTarget, rec: Dict[str, Any], els: Dict[str, Dict[str, Any]],
                   pack: Optional[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], int]:
    """The one element of the target's requirements (in the pack) that is of the target's kind and is known by every
    word of its name; (element, number of such elements)."""
    want = _name_words(t.name)
    if not want or not pack:
        return None, 0
    fits = []
    for c in _requirement_pool(t, els, pack):
        if c.get("eid") == rec.get("eid") or kind_fits(t.kind, c) is False or (
                t.kind in _CONTROL_KINDS and kind_fits(t.kind, c) is not True) or _is_hidden_input(c):
            continue
        have = _element_name_words(c)
        if all(any(_word_meets(w, h) for h in have) for w in want):
            fits.append(c)
    return (fits[0] if len(fits) == 1 else None), len(fits)


def _fitting_element_inside(rec: Dict[str, Any], kind: str, repo: RepoAtCommit) -> Optional[Dict[str, Any]]:
    """The one element inside `rec` (a wrapper the model chose: `div.primary` for the submit button, `div.email` for the
    email input) that can be a target of `kind`, from the elements after it in its file until the wrapper closes."""
    recs = _file_records(repo, rec["file"])
    i = next((n for n, r in enumerate(recs) if r["eid"] == rec["eid"]), None)
    if i is None or rec.get("depth") is None:
        return None
    inside = []
    for r in recs[i + 1:]:
        if r.get("depth") is None or r["depth"] <= rec["depth"]:
            break
        if kind_fits(kind, r):
            inside.append(r)
    return inside[0] if len(inside) == 1 else None


_PREPROCESSED = re.compile(r"^(?:var/view_preprocessed/pub/static/|var/view_preprocessed/)")
_EID_CITE = re.compile(r"^(?P<path>.+?):(?P<line>\d+)#(?P<n>\d+)(?:@(?P<commit>[0-9a-f]{7,40}))?$")


def _normalize_citations(t: UiTarget, repo: RepoAtCommit, changes: List[Dict[str, Any]]) -> None:
    """Citations a model copies in a form the checker rejects, though the file and line are real: a generated copy
    (`var/view_preprocessed/pub/static/<source path>`, seen live: every target of a run dropped for it, three rounds
    running) -> the source file; an element id with its `#n` (`<file>:<line>#2@commit`) -> that element's citation."""
    out: List[str] = []
    for c in t.code:
        new = c.strip().strip("[]`")
        p = _PREPROCESSED.match(new)
        if p and repo.repo_dir is not None:
            rest = new[p.end():]
            got = _CITE_PARTS.match(rest) or _EID_CITE.match(rest)
            if got and repo.exists(got.group("path")):
                new = rest
        e = _EID_CITE.match(new)
        if e and repo.repo_dir is not None:
            rec = _resolve_eid(f"{e.group('path')}:{e.group('line')}#{e.group('n')}", repo)
            if rec is not None:
                new = rec["citation"]
        if new != c:
            changes.append({"target": t.id, "fix": "citation_normalized", "from": c, "to": new})
        if new not in out:
            out.append(new)
    t.code = out


def _repair_missing_file(t: UiTarget, req_by_id: Dict[str, Any], repo: RepoAtCommit, changes: List[Dict[str, Any]]) -> None:
    """A citation whose file does not exist, but whose file NAME is that of one file the target's own requirements cite
    (the model kept the name and invented the folder: `app/design/.../Magento_Theme/templates/home_slider.xml` for the
    cited `app/code/MGS/Mpanel/data/themes/unero/homes/home_slider.xml`, seen live: both targets dropped, twice) -> the file
    the requirement cites, with the model's lines. Nothing changes when the name fits no file or several."""
    if repo.repo_dir is None:
        return
    out: List[str] = []
    for c in t.code:
        got = _CITE_PARTS.match(c.strip().strip("[]`"))
        new = c
        if got and not repo.exists(got.group("path")):
            name = got.group("path").rsplit("/", 1)[-1]
            known = sorted({m2.group("path") for rid in t.requirement_ids for x in getattr(req_by_id.get(rid), "code", None) or []
                            for m2 in [_CITE_PARTS.match(x.strip().strip("[]`"))] if m2 and m2.group("path").rsplit("/", 1)[-1] == name
                            and repo.exists(m2.group("path"))})
            if len(known) == 1:
                new = c.replace(got.group("path"), known[0], 1)
                changes.append({"target": t.id, "fix": "citation_file_repaired", "from": got.group("path"), "to": known[0]})
        if new not in out:
            out.append(new)
    t.code = out


def _resolve_eid(eid: str, repo: RepoAtCommit) -> Optional[Dict[str, Any]]:
    """The element record of an eid the pack does not hold (ui_scan of a template outside the pack, or no pack at all):
    that file is scanned the way ui_scan and the pack scan it, so the eid names the same element."""
    from src.qa_gen.agentic.explore_pack import eid_parts, element_ids, element_record

    try:
        path, _, _ = eid_parts(eid)
    except ValueError:
        return None
    if not path or not is_template(path):
        return None
    els = _scanned(repo, path) or []
    for e, x in zip(els, element_ids(path, els)):
        if x == eid:
            return element_record(path, e, x, repo.commit or "")
    return None


def _cited_branch_elements(t: UiTarget, rec: Optional[Dict[str, Any]], locator: Optional[str],
                           repo: RepoAtCommit) -> List[Dict[str, Any]]:
    """Elements other than `rec` that the target's template citations hold and its locator reaches (the same element in
    another branch), as element records."""
    from src.qa_gen.agentic.explore_pack import element_ids, element_record

    if not locator:
        return []
    out: List[Dict[str, Any]] = []
    for c in t.code:
        got = _cite_file_line(c)
        if not got or not is_template(got[0]):
            continue
        path, a, b = got
        els = _scanned(repo, path) or []
        ids = element_ids(path, els)
        in_range = [(e, x) for e, x in zip(els, ids) if a <= e["line"] <= b]
        hit = match_locator(locator, [e for e, _ in in_range])["matches"]
        for e, x in in_range:
            if any(h is e for h in hit) and not (rec and x == rec["eid"]) and all(o["eid"] != x for o in out):
                out.append(element_record(path, e, x, repo.commit or ""))
    return out


def autofix_map(m: UiMap, brief: ContextBrief, pack: Optional[Dict[str, Any]], repo: RepoAtCommit,
                themes: List[str]) -> List[Dict[str, Any]]:
    """Repairs the evidence pack makes certain, applied in place before the checks; returns one change record each
    ({target, fix, from, to, note}). Nothing here needs the model:
    1. a target with an `eid` (of the pack, or of any template ui_scan lists: that file is scanned; this works without a
       pack too), or whose cited template line holds exactly the element its locator reaches, gets the element's locator
       when its own does not reach it, the element's citation first (other branches of the same element kept), and its
       constraints;
    2. a target on a page that a form reaches only when an admin setting is on, while the default configuration takes
       another branch (and the requirement does not name that page itself): moved to the default branch's page. An
       element whose template the default page renders too (a header) keeps its element; otherwise it is swapped for
       the strongly matching element of the default page (`_equivalent_on`), and every other cited branch needs its own
       equivalent. The setting's page goes into the default page's how_to_reach with a note naming the setting, and is
       dropped from `pages` once no target uses it. Without an equivalent nothing moves (left for the revision);
    3. a target on a core widget container that a layout hook leaves empty (its JS unbinds the field's events): replaced
       by the root element of the Knockout template the hook's component draws, when it is certain which component."""
    els: Dict[str, Dict[str, Any]] = dict((pack or {}).get("elements") or {})
    changes: List[Dict[str, Any]] = []
    replace, ambiguous = _widget_replacements(pack) if pack else ({}, {})
    off = _off_default_pages(pack) if pack else {}
    off_templates = {n["template"]: n for r in (pack or {}).get("requirements") or [] for n in r.get("notes") or []
                     if n.get("kind") == "cited_template_off_default_page"}
    pages_by_norm = {_norm_page(p.path): p for p in m.pages}
    req_by_id = {r.id: r for r in brief.requirements}
    moved_from: set = set()

    for t in m.targets:
        _normalize_citations(t, repo, changes)
        _repair_missing_file(t, req_by_id, repo, changes)
        if t.eid:
            got = _PREPROCESSED.match(t.eid)
            if got:
                t.eid = t.eid[got.end():]
        # 1. which element the target means
        if t.eid and t.eid not in els:
            rec0 = _resolve_eid(t.eid, repo)
            if rec0 is not None:
                els[t.eid] = rec0
                changes.append({"target": t.id, "fix": "eid_from_scan", "from": t.eid, "to": rec0["citation"]})
            elif pack or repo.repo_dir is not None:
                changes.append({"target": t.id, "fix": "eid_unknown", "from": t.eid, "to": None})
                t.eid = None
        if not t.eid and els:
            found = _pack_element_for(t, els, repo, themes)
            if found:
                t.eid = found
                changes.append({"target": t.id, "fix": "eid_from_citation", "from": None, "to": found})
        # 3. a core widget container that a hook leaves empty -> the hook's popup root
        if t.eid in ambiguous:
            changes.append({"target": t.id, "fix": "widget_replace_ambiguous", "from": t.eid, "to": None,
                            "note": "which component's template replaces it is not certain (several components draw one, or the "
                                    "template has a copy in several themes): " + ", ".join(ambiguous[t.eid])})
        if t.eid in replace:
            root, w = replace[t.eid]
            old = t.eid
            if root in els:
                t.locator = None
                _set_element(t, els[root], keep_old_locator=False, repo=repo, keep_files={els[root]["file"]})
                t.kind = "widget"
                t.shown_when = list(els[root].get("shown_when") or [])
                why = (f"{old} is the container of the field's own widget, left empty: {w.get('hooked_by')} adds "
                       f"{w.get('module')}, whose script unbinds the field's events; the popup is {root}")
                t.note = f"{t.note} | {why}" if t.note else why
                changes.append({"target": t.id, "fix": "widget_replaced", "from": old, "to": root, "note": why})
        # 2. page behind a setting the default configuration does not take
        page_norm = _norm_page(t.page)
        rec = els.get(t.eid) if t.eid else None
        hit = off.get(page_norm)
        if hit is None and rec is not None and rec["file"] in off_templates:
            n = off_templates[rec["file"]]
            hit = off.get(_norm_page(n["page"]))
        if hit is not None and _move_page(t, rec, hit, els, pack or {}, repo, req_by_id, pages_by_norm, m, changes):
            if page_norm == _norm_page(hit["branch"]["page"]):
                moved_from.add(page_norm)
            continue
        # 1b. fill locator / citation / constraints from the element
        if t.eid in els:
            rec = els[t.eid]
            first = rec
            # the model's locator names another real element than its eid: an eid copied off by a line or two is the
            # usual slip, the locator (role + name, id) is what it meant (seen live: 'Back link' -> the submit button,
            # 'Submit Review button' -> a rating radio, both from the eid while the locator was right)
            conflict = False
            if t.locator and not _rec_matches(t.locator, rec):
                other = _element_by_locator(t, rec, els, repo, pack)
                if other is not None and kind_fits(t.kind, other) is not False:
                    els.setdefault(other["eid"], other)
                    changes.append({"target": t.id, "fix": "eid_follows_locator", "from": t.eid, "to": other["eid"],
                                    "note": f"the locator {t.locator} reaches {other['eid']}, not the eid's element"})
                    t.eid, rec = other["eid"], other
                    # the same element in the other branch stays cited, so its conditions read 'one of' the branches
                    t.code += [c for c in _branch_copy_citations(t, other, repo) if c not in t.code]
                elif _eid_in_doubt(t, rec, repo):  # the eid is used (as before); the model is asked which one it meant
                    conflict = True
                    changes.append({"target": t.id, "fix": "eid_locator_conflict", "from": t.locator, "to": t.eid,
                                    "note": f"<{rec.get('tag')}> {(rec.get('text') or rec.get('id') or '')[:40]}"})
            # a wrapper instead of the control (`div.primary` for the button): the one control of that kind inside it
            # (only when the model's locator agrees with its eid: on a conflict the eid itself is in doubt)
            if not conflict and kind_fits(t.kind, rec) is False:
                inner = _fitting_element_inside(rec, t.kind, repo)
                if inner is not None:
                    els.setdefault(inner["eid"], inner)
                    changes.append({"target": t.id, "fix": "kind_fit_inside", "from": t.eid, "to": inner["eid"],
                                    "note": f"a {t.kind} target on a <{rec.get('tag')}>: the {t.kind} inside it"})
                    t.eid, rec = inner["eid"], inner
            # the name names another element than the eid's (seen live: 'First Name field' on the email input and
            # 'Last Name field' on a hidden input of the parent template: the right line, the wrong file): the one
            # element of its kind in the requirement's templates known by every word of the name, else ask
            # (a target that names its element is never moved, even when the kind is wrong: 'product hidden field' on
            # the hidden `product` input is the element meant, and the kind check reports it; an 'element' target is
            # checked only on a hidden input: a list item or a container is often known by no word of its own)
            nf = name_fits_element(t.name, rec)
            if not t.runtime and nf is not True and (
                    (t.kind in _CONTROL_KINDS and (nf is False or kind_fits(t.kind, rec) is False))
                    or (t.kind == "element" and _is_hidden_input(rec))):
                alt, n_alt = _element_named(t, rec, els, pack)
                if alt is not None:
                    if conflict:  # the name settles which element the target means
                        changes[:] = [x for x in changes if not (x["target"] == t.id and x["fix"] == "eid_locator_conflict")]
                        conflict = False
                    changes.append({"target": t.id, "fix": "eid_follows_name", "from": t.eid, "to": alt["eid"],
                                    "note": f"'{t.name}' is not <{rec.get('tag')}> "
                                            f"{(rec.get('name') or rec.get('id') or rec.get('text') or '')[:30]}"})
                    keep = t.locator if t.locator and _rec_matches(t.locator, alt) else None
                    t.eid, rec, t.locator = alt["eid"], alt, keep
                elif not conflict and nf is False and (kind_fits(t.kind, rec) is not False or t.kind == "element"):
                    changes.append({"target": t.id, "fix": "name_element_mismatch", "from": t.name, "to": t.eid,
                                    "note": f"<{rec.get('tag')}> {(rec.get('name') or rec.get('id') or rec.get('text') or '')[:40]}"
                                            + (f"; {n_alt} elements fit the name" if n_alt else "")})
            before = (t.locator, list(t.code))
            if rec is not first:  # moved off an element: its citation is not another branch of the new one (a scoped
                # locator cannot be checked on one cited line, so it kept the old element's line: seen live, 'First Name'
                # kept the email input's line and got the email rule's facts)
                t.code = [c for c in t.code if not _cites_element(c, first) or _cites_element(c, rec)]
            _set_element(t, rec, repo=repo)
            if (t.locator, t.code) != before:
                changes.append({"target": t.id, "fix": "filled_from_element", "from": before[0], "to": t.locator})
    _drop_moved_from_pages(m, moved_from, changes)
    return changes


def _move_page(t: UiTarget, rec: Optional[Dict[str, Any]], hit: Dict[str, Any], els: Dict[str, Dict[str, Any]],
               pack: Dict[str, Any], repo: RepoAtCommit, req_by_id: Dict[str, Any], pages_by_norm: Dict[str, Any],
               m: UiMap, changes: List[Dict[str, Any]]) -> bool:
    """autofix_map step 2 for one target; True when it moved. A target whose locator reaches no element on its cited
    lines (`rec` is None) is never moved: nothing says which element it means, so the existing issue stands."""
    dpage = hit["default"]["page"]
    setting = hit["branch"].get("setting") or "an admin setting"
    sdef = hit["branch"].get("setting_default")
    branch_norm = _norm_page(hit["branch"]["page"])

    def skip(note: str) -> bool:
        changes.append({"target": t.id, "fix": "page_move_skipped", "from": t.page, "to": dpage, "note": note})
        return False

    if rec is None:
        return skip("its locator does not reach an element on the lines it cites, so which element to move is not known")
    for rid in t.requirement_ids:
        r = req_by_id.get(rid)
        if r is None:
            continue
        if any(_norm_page(p) == branch_norm for p in r.pages or []):
            return skip(f"requirement {rid} names {hit['branch']['page']} itself (the store with {setting} on)")
        if hit["branch"].get("setting") and setting in f"{r.text} {getattr(r, 'task_quote', '') or ''}":
            return skip(f"requirement {rid} names the setting {setting}")
    dinfo = (pack.get("pages") or {}).get(dpage) or {}
    on_dpage = set(dinfo.get("templates") or []) | set(dinfo.get("page_wide_templates") or [])
    old_page, old_loc = t.page, t.locator
    query = t.page.split("?", 1)[1] if "?" in t.page else ""
    if rec is not None and rec["file"] in on_dpage:
        # the default page renders the same template (a header, a footer): the element is there too
        eq, extra = rec["eid"], []
    else:
        eq = _equivalent_on(dpage, rec, t.locator, pack)
        if eq is None or eq not in els:
            return skip(f"no element like it is placed on {dpage}")
        extra = []
        new_loc = _best_locator(els[eq])
        for other in _cited_branch_elements(t, rec, old_loc, repo):
            if other["file"] in on_dpage:
                continue
            eq2 = _equivalent_on(dpage, other, old_loc, pack)
            if eq2 is None or eq2 not in els or not _rec_matches(new_loc, els[eq2]):
                return skip(f"no element like {other['eid']} (another branch it cites) is placed on {dpage}")
            if eq2 != eq and els[eq2]["citation"] not in extra:
                extra.append(els[eq2]["citation"])
    t.page = dpage + (f"?{query}" if query else "")
    if eq != (rec or {}).get("eid"):
        t.locator = None
        _set_element(t, els[eq], keep_old_locator=False, repo=repo, keep_files=on_dpage)
        t.code = [t.code[0]] + [c for c in extra if c not in t.code] + t.code[1:]
        if old_loc and old_loc != t.locator:
            t.alternatives = [a for a in t.alternatives if a != old_loc]
        t.shown_when = _merge(list(els[eq].get("shown_when") or []), [])
    else:
        _set_element(t, els[eq], repo=repo, keep_files=on_dpage)
    why = (f"{hit['branch']['page']} is used only when {setting} is on (default {sdef!r}); with the default "
           f"configuration {hit['form']} submits to {dpage}")
    t.note = f"{t.note} | {why}" if t.note else why
    page = pages_by_norm.get(_norm_page(dpage))
    if page is None:
        from src.qa_gen.agentic.models import UiPage

        page = UiPage(path=dpage, handle=hit["default"].get("page_handle"))
        m.pages.append(page)
        pages_by_norm[_norm_page(dpage)] = page
    line = f"{hit['branch']['page']} instead when {setting} is on (default {sdef!r})"
    page.how_to_reach = _merge(page.how_to_reach, [line])
    page.requirement_ids = _merge(page.requirement_ids, t.requirement_ids)
    page.note = page.note or why
    changes.append({"target": t.id, "fix": "page_moved_to_default_branch",
                    "from": f"{old_page} {rec['eid'] if rec else old_loc}", "to": f"{t.page} {eq}", "note": why})
    return True


def _drop_moved_from_pages(m: UiMap, moved_from: set, changes: List[Dict[str, Any]]) -> None:
    """After page moves: a page targets were moved off keeps only the requirement ids its remaining targets serve, and
    is dropped when no target uses it any more (the default page's how_to_reach names it)."""
    if not moved_from:
        return
    used: Dict[str, set] = {}
    for t in m.targets:
        used.setdefault(_norm_page(t.page), set()).update(t.requirement_ids)
    keep = []
    for p in m.pages:
        n = _norm_page(p.path)
        if n not in moved_from:
            keep.append(p)
        elif n in used:
            p.requirement_ids = [r for r in p.requirement_ids if r in used[n]]
            keep.append(p)
        else:
            changes.append({"target": "pages", "fix": "page_dropped_after_move", "from": p.path, "to": None,
                            "note": "every target moved to the page the default configuration uses"})
    m.pages = keep


def _natural(s: str) -> Tuple[Any, ...]:
    return tuple(int(x) if x.isdigit() else x for x in re.split(r"(\d+)", s or ""))


def normalize_target_ids(m: UiMap) -> Dict[str, str]:
    """Deterministic target order and ids: sorted by (first requirement, page, cited template file, line, locator) and
    renumbered T1..Tn. Coverage and the target ids in `validation` follow; findings about rejected targets get the
    prefix `rejected:` (their old ids may now name kept targets). Returns old id -> new id (the first target keeps a
    duplicated old id)."""
    def where(t: UiTarget) -> Tuple[str, int]:
        cites = [c for c in (_cite_file_line(x) for x in t.code) if c]
        tpl = [c for c in cites if is_template(c[0])] or cites
        return (tpl[0][0], tpl[0][1]) if tpl else ("", 0)

    def key(i: int) -> Tuple[Any, ...]:
        t = m.targets[i]
        reqs = sorted(t.requirement_ids, key=_natural)
        return (_natural(reqs[0]) if reqs else (chr(0x10FFFF),), (t.page or "").strip(), *where(t), t.locator or "", i)

    # findings about rejected targets keep the model's id under a prefix: the renumbering reuses those ids for kept targets
    kept_ids = {t.id for t in m.targets}
    rejected = {x.get("target") for x in m.validation.get("targets_rejected") or [] if isinstance(x, dict)
                and isinstance(x.get("target"), str) and not x["target"].startswith("rejected:")} - kept_ids
    for val in m.validation.values():
        for x in val if isinstance(val, list) else []:
            if isinstance(x, dict) and x.get("target") in rejected:
                x["target"] = f"rejected:{x['target']}"
    order = sorted(range(len(m.targets)), key=key)
    mapping: Dict[str, str] = {}
    targets = []
    for n, i in enumerate(order, 1):
        t = m.targets[i]
        mapping.setdefault(t.id, f"T{n}")
        t.id = f"T{n}"
        targets.append(t)
    m.targets = targets
    for t in m.targets:
        if t.for_target:
            t.for_target = mapping.get(t.for_target, t.for_target)
    m.coverage = {r: [mapping.get(x, x) for x in ids] for r, ids in m.coverage.items()}
    for k, val in list(m.validation.items()):
        if isinstance(val, list):
            for x in val:
                if isinstance(x, dict) and isinstance(x.get("target"), str):
                    x["target"] = mapping.get(x["target"], x["target"])
    return mapping
