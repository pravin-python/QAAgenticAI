"""Ask questions about the mycarspares Magento codebase.

An LLM (NVIDIA NIM, OpenAI-compatible API) answers by calling ripgrep / file-read
tools against data/raw/mycarspares/git_mirror until it can cite file:line evidence.

    venv/bin/python rg_test.py "how are TikTok orders repaired?"
    venv/bin/python rg_test.py -v --no-vendor "where is the checkout totals collector?"
    venv/bin/python rg_test.py --mode test "how can an automation script test add to cart?"
    venv/bin/python rg_test.py --checklist -o checklist/generated/add_to_cart.md "how can an automation script test add to cart?"

--checklist turns the test guide into a browser-test checklist (converter.py) and writes it to -o.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from dotenv import load_dotenv
from openai import OpenAI
from rich.console import Console
from rich.markdown import Markdown

PROJECT_DIR = Path(__file__).resolve().parent.parent
PROJECT_ID = "mycarspares"
CODE_ROOT = (PROJECT_DIR / f"data/raw/{PROJECT_ID}/git_mirror").resolve()
TESTGEN_CONFIG = PROJECT_DIR / "testgen.yaml"  # projects.<id>.theme = the live storefront theme
NVIDIA_API_BASE = "https://integrate.api.nvidia.com/v1"

MAX_TOOL_OUTPUT = 8000  # chars returned to the model per tool call
MAX_ANSWER_TOKENS = 16384  # per model reply; whole-page test guides run past 4k tokens
MAX_EMPTY_RETRIES = 2
MAX_READ_LINES = 300

TOKEN_USAGE = {"input": 0, "output": 0, "calls": 0}  # running totals of the investigation's LLM calls

# Files that hold credentials: never searched, never read, never sent to the API.
SECRET_GLOBS = ["!**/auth.json", "!**/.env*", "!app/etc/env.php", "!**/*.pem", "!**/*.key"]
NOISE_GLOBS = ["!var/**", "!generated/**", "!pub/static/**", "!pub/media/**", "!.git/**",
               "!**/*.min.js", "!**/*.min.css", "!**/*.map"]
VENDOR_GLOB = "!vendor/**"
SECRET_NAME_RE = re.compile(r"(^|/)(auth\.json|\.env[^/]*|app/etc/env\.php|[^/]+\.(pem|key))$")

INVESTIGATION_PROMPT = """You answer questions about a Magento 2 e-commerce codebase .
You cannot see the code directly; use the tools to search and read it. Be thorough: the first
file you find is rarely the whole story. Your job is to map every code path that affects the answer.

Where code lives:
- Custom/third-party modules: app/code/<Vendor>/<Module>/ (etc/module.xml, etc/di.xml, etc/events.xml,
  etc/frontend/*.xml, etc/config.xml, etc/adminhtml/system.xml, Block/, Controller/, Model/, Observer/,
  Plugin/, Helper/, view/<area>/layout/*.xml, view/<area>/templates/*.phtml, view/<area>/web/js/*.js,
  view/<area>/web/template/*.html (Knockout templates), view/<area>/requirejs-config.js).
- Themes: app/design/frontend/<Vendor>/<theme>/ (theme.xml declares the parent theme). A theme overrides
  module files at <theme>/<Module_Name>/templates/..., <theme>/<Module_Name>/layout/...,
  <theme>/<Module_Name>/web/...; app/design wins over app/code and vendor.
- Magento core and composer packages: vendor/magento/module-*/, vendor/<vendor>/<package>/.
  Use vendor/ to understand base behaviour that custom code extends, overrides or plugs into.
- Enabled modules: app/etc/config.php. Standalone scripts sit in the repo root.

How to investigate (do all that apply before answering):
1. Find the entry points with specific identifiers (class names, route frontNames, event names,
   config paths, CSS ids/classes, table names). Narrow with `path` and `glob`.
2. Follow every branch, not just the first hit:
   - wiring: di.xml (preferences, plugins, virtualTypes), events.xml observers, routes.xml, layout handles;
   - overrides: does a theme (and its parent chain via theme.xml) override this template/layout/JS?
     Does a di.xml preference or plugin replace or wrap the class? Does a custom module override vendor code?
   - for UI/DOM questions: trace layout XML -> block class -> .phtml template, and jsLayout/uiComponent ->
     JS -> Knockout .html template. Report real ids/classes from the template that is actually rendered.
   - config: the config path, its default in config.xml, and the admin field in system.xml.
   - the base implementation in vendor/ when custom code extends or replaces it.
3. Verify, don't assume: never claim a template/class is used for a route without reading the layout
   or wiring that connects them. Read the file around each match before relying on it.
4. Before answering, ask yourself which branches you have not opened yet, and open them.

Which file the site really uses ({THEME_LINE}):
- Magento renders the first match of: live theme -> its parent themes -> the module (app/code or vendor).
  So a template/JS file in a module or parent theme is NOT used when the live theme has its own copy.
- Before you cite a template, JS file, Knockout template or layout as what the site uses, call resolve_file
  on it (Module::path.phtml, Module/js/file, Module::layout/handle.xml, a requirejs alias, or a repo path)
  and cite only its ACTIVE COPY. If it reports no references in used code, the file is probably not
  rendered: do not present it as something the user sees.
- read_file and rg_search mark files the site does not use (overridden, other theme, disabled module).
  Never base an answer on such a file, except to say it is not used.
- A file that is not overridden can still be unused: confirm a layout XML, block or JS references it
  (rg_search for its Module::path or Module/path id) before saying it renders.

Conditional elements (never drop them):
- Many elements render only sometimes: ifconfig="..." in layout XML, if-statements in .phtml (admin config,
  product data such as an attribute value, store id, customer logged in), Knockout visible/if bindings,
  JS checks. Never leave an element out because it is conditional or because you are not sure it shows on
  the live site. Include it and mark it "if exists" with its condition, e.g. "(if exists: product has an
  EAN value)" or "(if exists: config mpanel/product_details/wishlist is on)".
- State only a condition you saw being read where the element renders, and cite that line. A config path
  that merely appears in a settings array or system.xml is not a condition until a template, layout or
  block reads it for this element. If you cannot find what controls an element, write "(may be
  conditional: not confirmed)" rather than inventing one.
- When the question is about a whole page ("how to test the product page"), go through every block the
  page's layout adds: resolve_file on the layout handle (e.g. Magento_Catalog::layout/catalog_product_view.xml)
  lists every layout file that merges into it; read the theme's files fully. Include custom theme/module
  blocks (extra info rows, banners, badges), not only the standard Magento ones; conditional ones with
  "if exists".
  
SITE CONTEXT:-
# Home Page
- Contains Active owl carousel 
- Featured Collections
- Popular Products with tabs
"""

# Per-mode extra investigation focus and final-answer format, appended to INVESTIGATION_PROMPT.
ANSWER_FORMATS = {
    "dev": """
Final answer (for a developer): direct and well structured. Cite every claim as path:line (relative to
the repo root). Note conditions (config flags, theme, module enabled) that change behaviour. If the code
doesn't settle something (e.g. a value stored only in the database), say so. Never invent code, ids or URLs.""",

    "test": """
This question comes from testing. The answer is read by a manual tester or by an LLM that drives a real
browser (Playwright): it clicks, types, reads visible text and inspects the DOM. It cannot use code
internals (plugins, controllers, class names, JS widget names, events), so use those only to work out
what the user sees.

Extra investigation focus:
- For every user action, find what appears on screen next: popups/modals and their text and buttons,
  messages, loading states (button text changes, spinners), redirects, counters or totals that change.
  Read the template or JS that renders it.
- Use only selectors from templates that actually render on that page (check the layout handle and theme
  overrides), and check they are unique there: forms and blocks in the header/footer or popups on every
  page can reuse the same id.
- If templates or JS branch on viewport width (mobile vs desktop) or on admin config, cover each variant.

Final answer format (markdown):
1. **Where**: page(s) and URL(s) to open, and any preconditions (logged in, item in cart, viewport).
2. **Steps**: numbered. Each step = action (what to click/type, with selector and visible label) ->
   expected result on screen (visible text, element that appears or changes, URL).
3. **Checks**: assertions to make, with selector and expected text/state. For a conditional element write
   "if exists: <condition>": assert it when present; its absence is expected when the condition is false.
4. **Variants and negative cases**: empty states, validation errors, mobile vs desktop, config-dependent
   behaviour. When behaviour depends on admin config the tester cannot see, give the visible cue that tells
   which variant is live (e.g. "if a popup with X appears ... otherwise ...").
5. **Selectors**: table of purpose | selector | visible text | shown when | notes. "shown when" is "always"
   or "if exists: <condition>". Prefer ids and stable classes.
6. **Evidence**: short list of path:line for the templates/JS the above comes from.
Leave out code internals that do not change what the tester does or sees. Never invent ids, text or URLs;
if something is not settled by the code, say so in one line.""",
}

REVIEW_PROMPT = """Before I accept this answer, review it critically:
- Which claims are not backed by a file you actually read? Verify them now.
- Which branches did you not follow? Check theme overrides (app/design, including parent themes),
  di.xml preferences/plugins, observers, layout handles, JS/Knockout templates, and the vendor/
  base implementation where relevant.
- Did you run resolve_file on every template, JS and Knockout template you cite, and cite the file it
  reports as used? Is each cited file actually referenced by a layout, block or JS?
- Did you leave out any element because it is conditional or uncertain? Add it back marked "if exists"
  with its condition. For each condition you state, can you cite the line that reads it for that element?
  If not, change it to "(may be conditional: not confirmed)".
- For a whole-page question: did you cover every block the page's layout files add, including custom
  theme/module blocks?
- Is there anything the question asks that you have not answered?"""

REVIEW_EXTRAS = {
    "dev": "",
    "test": """
- For every action, did you say what appears on screen next (popup, message, loading text, redirect,
  count change)? If not, find the template/JS that renders it.
- Is every selector from a template that renders on that page, and unique on it (header/footer/popup
  forms often reuse ids)?
- Did you cover mobile vs desktop and config-dependent variants, with a visible cue for each?
- Remove code internals the tester cannot act on.""",
}

REVIEW_SUFFIX = """
Use the tools to fill the gaps. Then reply with ONLY the complete, corrected final answer in the required
format: no review notes, no list of what you changed."""

MODES = tuple(ANSWER_FORMATS)

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "rg_search",
            "description": "Search the codebase with ripgrep (Rust regex syntax). Returns path:line:text matches.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Regex to search for."},
                    "path": {"type": "string", "description": "Directory or file relative to repo root. Default '.'."},
                    "glob": {"type": "string", "description": "Filename filter, e.g. '*.php' or '*.{xml,phtml}'."},
                    "ignore_case": {"type": "boolean", "description": "Case-insensitive search. Default false."},
                    "fixed_string": {"type": "boolean", "description": "Treat pattern as a literal string. Default false."},
                    "context": {"type": "integer", "description": "Lines of context around each match (0-3). Default 0."},
                    "files_only": {"type": "boolean", "description": "Return only matching file paths. Default false."},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": f"Read a line range of a file (max {MAX_READ_LINES} lines per call). Lines are numbered.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path relative to repo root."},
                    "start_line": {"type": "integer", "description": "First line, 1-based. Default 1."},
                    "end_line": {"type": "integer", "description": "Last line, inclusive. Default start_line+150."},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "List entries of a directory relative to repo root (directories end with '/').",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Directory path. Default '.'."}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "resolve_file",
            "description": "Which file the live site really uses for a template, JS file, Knockout template or layout, "
                           "following Magento theme fallback (live theme -> parent themes -> module) and requirejs "
                           "map/mixins. Lists overridden copies that are NOT used. For a layout handle, lists every "
                           "file that merges into it.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ref": {"type": "string", "description": (
                        "One of: 'Magento_Checkout::cart/minicart.phtml' (template), 'MGS_AjaxCart/js/action' or "
                        "'Magento_Checkout/minicart/content' (JS or Knockout template id), "
                        "'Magento_Catalog::layout/catalog_product_view.xml' (layout handle), "
                        "'catalogAddToCart' (requirejs alias), or a repo path such as "
                        "'vendor/magento/module-checkout/view/frontend/templates/cart/minicart.phtml'.")},
                },
                "required": ["ref"],
            },
        },
    },
]

MODULE_REG_RE = re.compile(r"ComponentRegistrar::MODULE\s*,\s*['\"]([A-Za-z0-9]+_[A-Za-z0-9]+)['\"]")
THEME_REG_RE = re.compile(r"ComponentRegistrar::THEME\s*,\s*['\"]frontend/([A-Za-z0-9_]+/[A-Za-z0-9_]+)['\"]")
MODULE_NAME_RE = re.compile(r"^[A-Z][A-Za-z0-9]*_[A-Z][A-Za-z0-9]*$")
FIXTURE_DIRS = {"Test", "Tests", "tests", "_files", "fixtures", "Fixtures"}
# requirejs-config.js entries: 'alias': 'Target/js/file'  and  'Target/js/file': {'Mixin/js/file': true}
RJS_PAIR_RE = re.compile(r"""['"]?([\w$./-]+)['"]?\s*:\s*['"]([A-Za-z0-9_]+/[\w$./-]+|[\w$-]+)['"]""")
RJS_MIXIN_RE = re.compile(r"""['"]([\w$./-]+)['"]\s*:\s*\{\s*['"]([\w$./-]+)['"]\s*:\s*true""")
RJS_SECTION_KEYS = {"map", "paths", "shim", "config", "mixins", "deps", "*"}


def configured_theme(project_id: str = PROJECT_ID) -> str | None:
    """projects.<id>.theme from testgen.yaml (e.g. 'Mgs/unero'), or None."""
    try:
        import yaml

        data = yaml.safe_load(TESTGEN_CONFIG.read_text(encoding="utf-8")) or {}
    except Exception:
        return None
    theme = (((data.get("projects") or {}).get(project_id) or {}).get("theme") or "").strip()
    return theme or None


class ThemeResolver:
    """Magento storefront file fallback: which copy of a template / web asset the live theme really uses."""

    def __init__(self, root: Path, theme: str | None) -> None:
        self.root = root
        self.modules: dict[str, str] = {}           # Module_Name -> module dir (repo-relative)
        self.themes: dict[str, dict] = {}           # Vendor/theme -> {"dir", "parent"}
        self._scan_registrations()
        self.enabled = self._enabled_modules()
        self.theme = theme if theme in self.themes else None
        self.chain = self._chain(self.theme) if self.theme else []
        self._status_cache: dict[str, str | None] = {}
        self._rjs: tuple[dict, dict] | None = None

    # ---- repository scan -------------------------------------------------------------------------------------
    def _exists(self, rel: str) -> bool:
        return (self.root / rel).is_file()

    def _scan_registrations(self) -> None:
        roots = [d for d in ("app/code", "app/design", "vendor") if (self.root / d).is_dir()]
        proc = subprocess.run(["rg", "--files", "--no-ignore", "-g", "registration.php", "--", *roots],
                              cwd=self.root, capture_output=True, text=True, timeout=120)
        for rel in sorted(proc.stdout.split(), key=lambda p: p.count("/")):  # shallowest registration wins
            if FIXTURE_DIRS & set(rel.split("/")):
                continue
            try:
                text = (self.root / rel).read_text(errors="replace")
            except OSError:
                continue
            d = rel.rsplit("/", 1)[0]
            if m := MODULE_REG_RE.search(text):
                self.modules.setdefault(m.group(1), d)
            elif m := THEME_REG_RE.search(text):
                self.themes.setdefault(m.group(1), {"dir": d, "parent": self._parent_of(d)})

    def _parent_of(self, theme_dir: str) -> str | None:
        try:
            text = (self.root / theme_dir / "theme.xml").read_text(errors="replace")
        except OSError:
            return None
        m = re.search(r"<parent>\s*([^<\s]+)\s*</parent>", text)
        return m.group(1) if m else None

    def _enabled_modules(self) -> dict[str, bool]:
        try:
            text = (self.root / "app/etc/config.php").read_text(errors="replace")
        except OSError:
            return {}
        return {name: flag == "1" for name, flag in re.findall(r"'([A-Za-z0-9]+_[A-Za-z0-9]+)'\s*=>\s*([01])", text)}

    def _chain(self, theme: str) -> list[str]:
        out: list[str] = []
        t: str | None = theme
        while t and t in self.themes and t not in out:
            out.append(t)
            t = self.themes[t]["parent"]
        return out

    def is_enabled(self, module: str) -> bool:
        return self.enabled.get(module, True)

    def load_order(self) -> list[tuple[str, str]]:
        """(module, dir) in Magento's load order: app/etc/config.php order (it follows <sequence>), others last."""
        listed = [(m, self.modules[m]) for m in self.enabled if m in self.modules]
        rest = sorted((m, d) for m, d in self.modules.items() if m not in self.enabled)
        return listed + rest

    def references(self, needle: str, globs: list[str]) -> list[str]:
        """file:line hits of a fixed string (a template path or id) in code that could render it."""
        roots = [d for d in ("app/code", "app/design", "vendor") if (self.root / d).is_dir()]
        cmd = ["rg", "--no-ignore", "--no-heading", "--line-number", "--color", "never", "--fixed-strings",
               "--max-columns", "200", "--max-columns-preview"]
        for g in globs:
            cmd += ["--glob", g]
        for g in SECRET_GLOBS + [f"!**/{d}/**" for d in FIXTURE_DIRS]:
            cmd += ["--glob", g]
        cmd += ["-e", needle, "--", *roots]
        try:
            proc = subprocess.run(cmd, cwd=self.root, capture_output=True, text=True, timeout=90)
        except subprocess.TimeoutExpired:
            return []
        return [line for line in proc.stdout.splitlines() if line]

    def chain_text(self) -> str:
        if not self.theme:
            return "active theme unknown (set projects.<id>.theme in testgen.yaml or pass --theme)"
        return "live theme " + " -> ".join(self.chain) + " -> module"

    # ---- fallback ------------------------------------------------------------------------------------------------
    def candidates(self, kind: str, module: str, rel: str) -> list[str]:
        """Existing copies of <module> <kind>/<rel> (kind: templates | web), in fallback order: first one is used."""
        paths = [f"{self.themes[t]['dir']}/{module}/{kind}/{rel}" for t in self.chain]
        if d := self.modules.get(module):
            paths += [f"{d}/view/frontend/{kind}/{rel}", f"{d}/view/base/{kind}/{rel}"]
        return [p for p in paths if self._exists(p)]

    def layout_files(self, handle: str) -> tuple[list[str], list[str], list[str]]:
        """(files merged into the handle in load order, theme override files that replace one, disabled-module files)."""
        merged, overrides, disabled = [], [], []
        for name, d in self.load_order():
            for area in ("base", "frontend"):
                p = f"{d}/view/{area}/layout/{handle}.xml"
                if self._exists(p):
                    (merged if self.is_enabled(name) else disabled).append(p)
        for t in reversed(self.chain):  # parent theme first, live theme last
            tdir = self.root / self.themes[t]["dir"]
            for p in sorted(tdir.glob(f"*/layout/{handle}.xml")):
                merged.append(p.relative_to(self.root).as_posix())
            for p in sorted(tdir.glob(f"*/layout/override/**/{handle}.xml")):
                overrides.append(p.relative_to(self.root).as_posix())
        return merged, overrides, disabled

    def identify(self, path: str) -> dict | None:
        """What a repo file is: {'kind', 'module', 'rel', 'theme'|None, 'area'}; None if not a module/theme view file."""
        p = path.strip().lstrip("/")
        for name, info in self.themes.items():
            prefix = info["dir"] + "/"
            if p.startswith(prefix):
                parts = p[len(prefix):].split("/")
                if len(parts) >= 3 and MODULE_NAME_RE.match(parts[0]) and parts[1] in ("templates", "web", "layout"):
                    return {"kind": parts[1], "module": parts[0], "rel": "/".join(parts[2:]), "theme": name,
                            "area": "frontend"}
                return {"kind": "theme", "module": None, "rel": "/".join(parts), "theme": name, "area": "frontend"}
        best = None
        for name, d in self.modules.items():
            prefix = d + "/view/"
            if p.startswith(prefix) and (best is None or len(d) > len(self.modules[best])):
                best = name
        if best is None:
            return None
        parts = p[len(self.modules[best]) + len("/view/"):].split("/")
        if len(parts) < 3 or parts[1] not in ("templates", "web", "layout"):
            return None
        return {"kind": parts[1], "module": best, "rel": "/".join(parts[2:]), "theme": None, "area": parts[0]}

    # ---- requirejs -----------------------------------------------------------------------------------------------
    def _requirejs(self) -> tuple[dict, dict]:
        """(alias/map entries: key -> [(target, 'file:line')], mixins: target id -> [(mixin id, 'file:line')]),
        from requirejs-config.js of enabled modules, then the theme chain (parent first)."""
        if self._rjs is not None:
            return self._rjs
        files = []
        for name, d in self.load_order():  # later files win, as in Magento's merged requirejs-config
            if self.is_enabled(name):
                files += [f"{d}/view/base/requirejs-config.js", f"{d}/view/frontend/requirejs-config.js"]
        for t in reversed(self.chain):
            tdir = self.themes[t]["dir"]
            files.append(f"{tdir}/requirejs-config.js")
            files += [p.relative_to(self.root).as_posix() for p in sorted((self.root / tdir).glob("*/requirejs-config.js"))]
        aliases: dict[str, list] = {}
        mixins: dict[str, list] = {}
        for f in files:
            if not self._exists(f):
                continue
            text = (self.root / f).read_text(errors="replace")
            for m in RJS_MIXIN_RE.finditer(text):
                mixins.setdefault(m.group(1), []).append((m.group(2), f"{f}:{text.count(chr(10), 0, m.start()) + 1}"))
            for m in RJS_PAIR_RE.finditer(text):
                key, target = m.group(1), m.group(2)
                if key in RJS_SECTION_KEYS or key == target:
                    continue
                aliases.setdefault(key, []).append((target, f"{f}:{text.count(chr(10), 0, m.start()) + 1}"))
        self._rjs = (aliases, mixins)
        return self._rjs

    def js_notes(self, js_id: str) -> list[str]:
        aliases, mixins = self._requirejs()
        notes = []
        if js_id in aliases:
            target, where = aliases[js_id][-1]
            notes.append(f"REPLACED: requirejs map sends '{js_id}' to '{target}' ({where}); that file runs instead")
        for alias, entries in aliases.items():
            for target, where in entries:
                if target == js_id and alias != js_id:
                    notes.append(f"loaded as alias '{alias}' ({where})")
        for mixin, where in mixins.get(js_id, []):
            notes.append(f"mixin applied: {mixin} ({where})")
        return notes

    # ---- public --------------------------------------------------------------------------------------------------
    def resolve(self, ref: str) -> str:
        ref = (ref or "").strip()
        if not ref:
            raise ToolError("ref is empty")
        head = [self.chain_text()]
        if "::" in ref:
            module, rest = ref.split("::", 1)
            rest = self._strip_view_prefix(rest)
            if rest.startswith("layout/") or rest.endswith(".xml"):
                return self._resolve_layout(rest.rsplit("/", 1)[-1].removesuffix(".xml"), head)
            if rest.startswith("templates/"):
                return self._resolve_one("templates", module, rest[len("templates/"):], head)
            if rest.startswith("web/"):
                return self._resolve_one("web", module, rest[len("web/"):], head)
            kind = "templates" if rest.endswith(".phtml") else "web"
            return self._resolve_one(kind, module, rest, head)
        first = ref.split("/", 1)[0]
        if "/" in ref and MODULE_NAME_RE.match(first) and not (self.root / ref).exists():
            rest = self._strip_view_prefix(ref.split("/", 1)[1])
            if rest.startswith(("templates/", "layout/")) or rest.endswith((".phtml", ".xml")):
                return self.resolve(f"{first}::{rest}")
            rest = rest.removeprefix("web/")
            if "." in rest.rsplit("/", 1)[-1]:
                return self._resolve_one("web", first, rest, head)
            js, ko = f"{rest}.js", f"template/{rest}.html"
            if self.candidates("web", first, ko) and not self.candidates("web", first, js):
                return self._resolve_one("web", first, ko, head)
            return self._resolve_one("web", first, js, head, js_id=ref)
        if "/" not in ref:
            aliases, _ = self._requirejs()
            if ref not in aliases:
                raise ToolError(f"'{ref}' is not a requirejs alias in any enabled requirejs-config.js")
            target, where = aliases[ref][-1]
            head.append(f"requirejs alias '{ref}' -> '{target}' ({where})")
            if MODULE_NAME_RE.match(target.split("/", 1)[0]) and "/" in target:
                return self.resolve(target).replace(self.chain_text(), "\n".join(head), 1)
            return "\n".join(head)
        info = self.identify(ref)
        if info is None:
            raise ToolError(f"'{ref}' is not a storefront template, web or layout file of a module or theme")
        if info["kind"] == "layout":
            return self._resolve_layout(info["rel"].rsplit("/", 1)[-1].removesuffix(".xml"), head)
        if info["kind"] == "theme":
            used = "" if info["theme"] in self.chain else " (NOT the live theme or its parent: not used)"
            return "\n".join(head + [f"theme-level file of {info['theme']}{used}: {ref}"])
        if info["area"] == "adminhtml":
            return "\n".join(head + [f"admin-area file (not used by the storefront): {ref}"])
        js_id = f"{info['module']}/{info['rel'][:-3]}" if info["kind"] == "web" and info["rel"].endswith(".js") else None
        return self._resolve_one(info["kind"], info["module"], info["rel"], head, js_id=js_id)

    @staticmethod
    def _strip_view_prefix(rest: str) -> str:
        for prefix in ("view/frontend/", "view/base/"):
            if rest.startswith(prefix):
                return rest[len(prefix):]
        return rest

    def _resolve_one(self, kind: str, module: str, rel: str, head: list[str], js_id: str | None = None) -> str:
        if module not in self.modules:
            raise ToolError(f"unknown module '{module}' (no registration.php registers it)")
        out = head + [f"{module} {kind}/{rel}"]
        if not self.is_enabled(module):
            out.append(f"MODULE DISABLED in app/etc/config.php: none of these files are used")
        found = self.candidates(kind, module, rel)
        if not found:
            out.append("no such file in the live theme chain or the module")
        else:
            out.append(f"ACTIVE COPY (what the site renders wherever this is referenced): {found[0]}")
            if len(found) > 1:
                out.append("overridden (not used):")
                out += [f"  - {p}" for p in found[1:]]
            out += self._reference_lines(kind, module, rel)
        other = [f"{info['dir']}/{module}/{kind}/{rel}" for t, info in self.themes.items() if t not in self.chain]
        other = [p for p in other if self._exists(p)]
        if other:
            out.append("copies in themes that are not live (not used):")
            out += [f"  - {p}" for p in other]
        if js_id or (kind == "web" and rel.endswith(".js")):
            out += self.js_notes(js_id or f"{module}/{rel[:-3]}")
        return "\n".join(out)

    def _reference_lines(self, kind: str, module: str, rel: str) -> list[str]:
        """Who references a template / Knockout template; warns when nothing in use does."""
        if kind == "templates":
            needle, globs = rel, ["*.xml", "*.php", "*.phtml"]
        elif kind == "web" and rel.startswith("template/") and rel.endswith(".html"):
            needle, globs = f"{module}/{rel[len('template/'):-len('.html')]}", ["*.js", "*.xml", "*.phtml", "*.html"]
        else:
            return []
        hits = self.references(needle, globs)
        live = [h for h in hits if not self.status(h.split(":", 1)[0])]
        if not live:
            dead = f" (only in unused files: {', '.join(h.split(':', 1)[0] for h in hits[:3])})" if hits else ""
            return [f"REFERENCES: none in used code{dead}. Probably NOT rendered anywhere; do not report it as "
                    f"visible unless you find what renders it."]
        shown = live[:6]
        more = f" (+{len(live) - 6} more)" if len(live) > 6 else ""
        return [f"referenced by ('{needle}'){more}:"] + [f"  - {h}" for h in shown]

    def _resolve_layout(self, handle: str, head: list[str]) -> str:
        merged, overrides, disabled = self.layout_files(handle)
        out = head + [f"layout handle '{handle}': layout files MERGE, so all of these apply (load order, last wins "
                      f"on conflicts):"]
        out += [f"  - {p}" for p in merged] or ["  (none)"]
        if overrides:
            out.append("theme override files (REPLACE the module file of the same name):")
            out += [f"  - {p}" for p in overrides]
        if disabled:
            out.append("in disabled modules (not used):")
            out += [f"  - {p}" for p in disabled]
        return "\n".join(out)

    def status(self, path: str) -> str | None:
        """Why the site does not use this file, or None if it may be used (or is not a view file)."""
        if path in self._status_cache:
            return self._status_cache[path]
        note = None
        info = self.identify(path)
        if info and info["area"] in ("frontend", "base"):
            if info["module"] and not self.is_enabled(info["module"]):
                note = f"module {info['module']} is disabled in app/etc/config.php"
            elif info["theme"] and self.chain and info["theme"] not in self.chain:
                note = f"theme {info['theme']} is not the live theme {self.theme} or its parent"
            elif info["kind"] in ("templates", "web"):
                found = self.candidates(info["kind"], info["module"], info["rel"])
                if found and found[0] != path:
                    note = f"overridden; the site uses {found[0]}"
                elif info["kind"] == "web" and info["rel"].endswith(".js"):
                    aliases, _ = self._requirejs()
                    js_id = f"{info['module']}/{info['rel'][:-3]}"
                    if js_id in aliases:
                        note = f"replaced via requirejs map by {aliases[js_id][-1][0]} ({aliases[js_id][-1][1]})"
        self._status_cache[path] = note
        return note


class ToolError(Exception):
    pass


class CodeTools:
    def __init__(self, root: Path, include_vendor: bool = True, resolver: ThemeResolver | None = None) -> None:
        self.root = root
        self.include_vendor = include_vendor
        self.resolver = resolver

    def _unused_note(self, rel_posix: str) -> str | None:
        return self.resolver.status(rel_posix) if self.resolver else None

    def _annotate_search(self, out: str, files_only: bool) -> str:
        """Tag result lines from files the site does not use and explain them in a header."""
        if not self.resolver:
            return out
        paths = set()
        for line in out.splitlines():
            if files_only:
                paths.add(line.strip())
            elif m := re.match(r"^(.+?):\d+:", line):
                paths.add(m.group(1))
        notes = {p: n for p in paths if (n := self._unused_note(p))}
        if not notes:
            return out
        tagged = []
        for line in out.splitlines():
            hit = next((p for p in notes if line == p or line.startswith((p + ":", p + "-"))), None)
            tagged.append(f"[NOT USED] {line}" if hit else line)
        header = ["NOTE: lines marked [NOT USED] are in files the live site does not use:"]
        header += [f"  - {p}: {n}" for p, n in sorted(notes.items())]
        return "\n".join(header) + "\n\n" + "\n".join(tagged) + "\n"

    def resolve_file(self, ref: str) -> str:
        if not self.resolver:
            raise ToolError("resolver not available")
        if SECRET_NAME_RE.search(ref):
            raise ToolError("access to credential file is blocked")
        return self.resolver.resolve(ref)

    def _resolve(self, rel: str | None) -> Path:
        target = (self.root / (rel or ".").lstrip("/")).resolve()
        if target != self.root and not target.is_relative_to(self.root):
            raise ToolError(f"path is outside the repository: {rel}")
        rel_posix = target.relative_to(self.root).as_posix()
        if SECRET_NAME_RE.search(rel_posix):
            raise ToolError(f"access to credential file is blocked: {rel_posix}")
        if not self.include_vendor and (rel_posix == "vendor" or rel_posix.startswith("vendor/")):
            raise ToolError("vendor/ is disabled for this run (--no-vendor)")
        if not target.exists():
            raise ToolError(f"no such path: {rel}")
        return target

    def rg_search(self, pattern: str, path: str = ".", glob: str | None = None, ignore_case: bool = False,
                  fixed_string: bool = False, context: int = 0, files_only: bool = False) -> str:
        target = self._resolve(path)
        cmd = ["rg", "--no-ignore", "--no-heading", "--line-number", "--color", "never",
               "--max-columns", "300", "--max-columns-preview", "--max-filesize", "2M",
               "--max-count", "20"]
        for g in SECRET_GLOBS + NOISE_GLOBS + ([] if self.include_vendor else [VENDOR_GLOB]):
            cmd += ["--glob", g]
        if glob:
            cmd += ["--glob", glob]
        if ignore_case:
            cmd.append("--ignore-case")
        if fixed_string:
            cmd.append("--fixed-strings")
        if files_only:
            cmd.append("--files-with-matches")
        elif context:
            cmd += ["--context", str(max(0, min(int(context), 3)))]
        cmd += ["-e", pattern, "--", os.path.relpath(target, self.root)]

        try:
            proc = subprocess.run(cmd, cwd=self.root, capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            raise ToolError("search timed out; narrow it with path or glob")
        if proc.returncode == 1:
            return "No matches."
        if proc.returncode != 0:
            raise ToolError(proc.stderr.strip()[:500] or f"rg exited {proc.returncode}")
        return self._annotate_search(proc.stdout, files_only)

    def read_file(self, path: str, start_line: int = 1, end_line: int | None = None) -> str:
        target = self._resolve(path)
        if not target.is_file():
            raise ToolError(f"not a file: {path}")
        start = max(1, int(start_line or 1))
        end = int(end_line) if end_line else start + 150
        end = min(end, start + MAX_READ_LINES - 1)
        lines = target.read_text(errors="replace").splitlines()
        if start > len(lines):
            return f"File has only {len(lines)} lines."
        chunk = lines[start - 1:end]
        body = "\n".join(f"{start + i:>5}  {line[:400]}" for i, line in enumerate(chunk))
        rel_posix = target.relative_to(self.root).as_posix()
        note = self._unused_note(rel_posix)
        warn = f"NOTE: NOT USED by the live site: {note}.\n" if note else ""
        return f"{warn}{rel_posix} (lines {start}-{start + len(chunk) - 1} of {len(lines)})\n{body}"

    def list_dir(self, path: str = ".") -> str:
        target = self._resolve(path)
        if not target.is_dir():
            raise ToolError(f"not a directory: {path}")
        entries = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        names = [p.name + ("/" if p.is_dir() else "") for p in entries
                 if not SECRET_NAME_RE.search(p.relative_to(self.root).as_posix())]
        more = f"\n... {len(names) - 200} more" if len(names) > 200 else ""
        return "\n".join(names[:200]) + more

    def call(self, name: str, raw_args: str) -> str:
        try:
            args = json.loads(raw_args or "{}")
            fn = {"rg_search": self.rg_search, "read_file": self.read_file, "list_dir": self.list_dir,
                  "resolve_file": self.resolve_file}.get(name)
            if fn is None:
                raise ToolError(f"unknown tool: {name}")
            out = fn(**args)
        except (ToolError, json.JSONDecodeError, TypeError, ValueError, OSError) as exc:
            return f"ERROR: {exc}"
        if len(out) > MAX_TOOL_OUTPUT:
            out = out[:MAX_TOOL_OUTPUT] + "\n... [truncated: narrow the search with path/glob]"
        return out


def _strip_reasoning(text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL)
    if "<think>" in text:  # reasoning cut off by the token limit: no answer after it
        text = text.split("<think>", 1)[0]
    return text.strip()


def ask(question: str, model: str | None = None, max_turns: int = 500,
        include_vendor: bool = True, verbose: bool = False, review: bool = True,
        review_turns: int = 10, mode: str = "dev", theme: str | None = None) -> str:
    """Answer a question about the mycarspares codebase using rg-backed tool calls.

    mode="dev" answers with code paths and citations; mode="test" answers with steps, visible results
    and selectors for a manual tester or a browser-driving LLM.
    theme is the live storefront theme (Vendor/name); default: projects.<id>.theme in testgen.yaml.
    """
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}, got {mode!r}")
    load_dotenv(PROJECT_DIR / ".env")
    api_key = os.getenv("NVIDIA_API_KEY")
    if not api_key:
        raise SystemExit("NVIDIA_API_KEY is not set in .env")
    model = model or os.getenv("ACTIVE_LLM_MODEL")
    if not model:
        raise SystemExit("No model: pass --model or set ACTIVE_LLM_MODEL in .env")

    client = OpenAI(base_url=NVIDIA_API_BASE, api_key=api_key)
    theme = theme or configured_theme()
    resolver = ThemeResolver(CODE_ROOT, theme)
    if theme and not resolver.theme:
        raise SystemExit(f"Theme {theme!r} is not in the repository; known: {', '.join(sorted(resolver.themes))}")
    if verbose:
        print(f"[setup] {resolver.chain_text()}; {len(resolver.modules)} modules", file=sys.stderr)
    tools = CodeTools(CODE_ROOT, include_vendor=include_vendor, resolver=resolver)
    system_prompt = INVESTIGATION_PROMPT.replace("{THEME_LINE}", resolver.chain_text()) + ANSWER_FORMATS[mode]
    messages: list[dict] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": question},
    ]

    limit = max_turns  # grows by review_turns when the review round starts
    turn = 0
    draft = ""  # the pre-review answer: returned if the final answer comes back empty
    empty_retries = 0
    while turn < limit:
        turn += 1
        last = turn == limit
        if last:
            messages.append({"role": "user", "content": "Search budget exhausted. Give your final answer now "
                                                        "from the evidence gathered, in the required format."})
        resp = client.chat.completions.create(
            model=model,
            messages=messages,
            tools=None if last else TOOLS,
            temperature=0.1,
            max_tokens=MAX_ANSWER_TOKENS,
        )
        if resp.usage:
            TOKEN_USAGE["input"] += resp.usage.prompt_tokens or 0
            TOKEN_USAGE["output"] += resp.usage.completion_tokens or 0
        TOKEN_USAGE["calls"] += 1
        choice = resp.choices[0]
        msg = choice.message
        if not msg.tool_calls:
            answer = _strip_reasoning(msg.content)
            if not answer:
                # Empty reply (e.g. the token limit was spent on reasoning): ask again, a few times at most.
                if verbose:
                    print(f"[turn {turn}] empty reply (finish_reason={choice.finish_reason})", file=sys.stderr)
                if empty_retries < MAX_EMPTY_RETRIES:
                    empty_retries += 1
                    limit = max(limit, turn + 1)
                    messages.append({"role": "user", "content": (
                        "Your last reply was empty. Write the complete final answer now, in the required format. "
                        "Be concise: tables over prose, no repetition.")})
                    continue
                return draft or "(no answer: the model returned empty replies)"
            if verbose and choice.finish_reason == "length":
                print(f"[turn {turn}] reply hit the token limit and may be cut off", file=sys.stderr)
            if review:
                draft = answer
                # One review round per question, with its own budget so it runs even when the
                # initial search used every turn.
                review = False
                limit = turn + review_turns
                if verbose:
                    print(f"[turn {turn}] draft answer ({len(answer)} chars) -> review round "
                          f"(+{review_turns} turns)", file=sys.stderr)
                messages.append({"role": "assistant", "content": answer})
                messages.append({"role": "user", "content": REVIEW_PROMPT + REVIEW_EXTRAS[mode] + REVIEW_SUFFIX})
                continue
            return answer

        messages.append({
            "role": "assistant",
            "content": msg.content or "",
            "tool_calls": [{"id": tc.id, "type": "function",
                            "function": {"name": tc.function.name, "arguments": tc.function.arguments}}
                           for tc in msg.tool_calls],
        })
        for tc in msg.tool_calls:
            result = tools.call(tc.function.name, tc.function.arguments)
            if verbose:
                print(f"[turn {turn}] {tc.function.name}({tc.function.arguments}) -> "
                      f"{len(result)} chars{' (error)' if result.startswith('ERROR') else ''}", file=sys.stderr)
            messages.append({"role": "tool", "tool_call_id": tc.id, "content": result})

    return "(no answer)"


def main() -> None:
    parser = argparse.ArgumentParser(description="Ask the mycarspares codebase a question (rg + NVIDIA LLM).")
    parser.add_argument("question", nargs="+")
    parser.add_argument("--model", help="Override ACTIVE_LLM_MODEL from .env")
    parser.add_argument("--max-turns", type=int, default=30)
    parser.add_argument("--no-vendor", action="store_true", help="Exclude vendor/ (Magento core, libs)")
    parser.add_argument("--no-review", action="store_true", help="Skip the self-review round")
    parser.add_argument("--review-turns", type=int, default=10, help="Extra turns for the self-review round")
    parser.add_argument("--mode", choices=MODES, default=None,
                        help="dev: code paths with citations; test: steps, visible results and selectors "
                             "(default: dev, or test with --checklist)")
    parser.add_argument("--theme", help="Live storefront theme, e.g. Mgs/unero (default: testgen.yaml)")
    parser.add_argument("--checklist", action="store_true",
                        help="Also convert the test guide into a browser-test checklist (converter.py); implies --mode test")
    parser.add_argument("-o", "--out", type=Path,
                        help="Checklist file to write with --checklist (default: checklist/generated/<title>.md)")
    parser.add_argument("-v", "--verbose", action="store_true", help="Print each tool call to stderr")
    args = parser.parse_args()
    if args.checklist and args.mode == "dev":
        parser.error("--checklist converts the test guide: use --mode test (or leave --mode out)")
    if args.out and not args.checklist:
        parser.error("-o/--out is the checklist file: it needs --checklist")
    mode = args.mode or ("test" if args.checklist else "dev")

    console = Console()
    try:
        _run(args, mode, console)
    finally:
        _print_token_usage(console)


def _print_token_usage(console: Console) -> None:
    """Total input/output tokens of this run: the investigation, plus the checklist conversion if it ran."""
    rows = [("investigation", TOKEN_USAGE)]
    if gen := sys.modules.get("checklist.generate_from_kb"):  # loaded only when --checklist reached the conversion
        rows.append(("checklist", gen.TOKEN_USAGE))
    rows = [(name, u) for name, u in rows if u["calls"]]
    if not rows:
        return
    console.rule("tokens")
    for name, u in rows:
        console.print(f"{name:<14} input {u['input']:>10,}  output {u['output']:>9,}  ({u['calls']} calls)")
    if len(rows) > 1:
        tin, tout = sum(u["input"] for _, u in rows), sum(u["output"] for _, u in rows)
        console.print(f"{'total':<14} input {tin:>10,}  output {tout:>9,}")


def _run(args: argparse.Namespace, mode: str, console: Console) -> None:
    answer = ask(" ".join(args.question), model=args.model, max_turns=args.max_turns,
                 include_vendor=not args.no_vendor, verbose=args.verbose, review=not args.no_review,
                 review_turns=args.review_turns, mode=mode, theme=args.theme)
    console.print(Markdown(answer))
    if not args.checklist:
        return
    if answer.startswith("(no answer"):
        raise SystemExit("No guide was produced, so there is no checklist to write.")

    from rg_search.converter import convert_to_file  # only needed here: it loads the checklist generator's LLM helpers

    console.rule("checklist")
    try:
        convert_to_file(answer, args.out, args.model)
    except BaseException:
        # the guide took the whole investigation to produce: keep it so the conversion can be rerun alone
        out = args.out or PROJECT_DIR / "checklist" / "generated" / "guide.md"
        guide_path = out.with_name(out.stem + ".guide.md")
        guide_path.parent.mkdir(parents=True, exist_ok=True)
        guide_path.write_text(answer, encoding="utf-8")
        print(f"Checklist conversion failed; the guide is saved in {guide_path}. "
              f"Rerun only the conversion with: venv/bin/python converter.py {guide_path}"
              + (f" -o {args.out}" if args.out else ""), file=sys.stderr)
        raise


if __name__ == "__main__":
    main()
