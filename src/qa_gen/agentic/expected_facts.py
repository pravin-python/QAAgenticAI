from __future__ import annotations

"""Deterministic expected-result facts for the Stage 3 designer (no LLM, no database).

Why: the designer used to spend most of its rate-limited tool calls hunting message literals, limits, config defaults and
the exact line that holds them, and still cited lines a few off. Here code reads the KB code mirror once, before the model
runs, and hands it a short list of facts, each with an exact single-line citation that is seeded into the evidence ledger.
The same commit, brief and map always give the same facts with the same ids, so runs vary less.

What is harvested, per requirement (generic: nothing about a feature or a page is written in this module):

1. Seed files: the stage 1 citations of the requirement, the citations of its stage 2 targets and of its pages. A template
   is always read in the copy the LIVE theme renders (theme fallback), never in an overridden copy; a cited range is
   mapped to the live copy by content (every cited line votes), and a range the live copy no longer holds is not cited
   there (never the whole file). Targets and requirements are matched against facts through the same mapping.
2. One deterministic expansion hop: a cited layout XML -> its blocks' templates (live copy) and block classes; a template ->
   the block class that renders it (layout index, `@var`), restricted to the methods the template calls plus the block
   life-cycle methods; a page path -> its controller (and a DI preference that replaces it) plus the top-level blocks of
   the route owner's layout handle; a PHP range -> the bodies of the `$this->method()` calls inside it; a template's JS
   component -> the numeric options of its `defaults`.
3. Extraction: translated literals (`__()`, `$t()`, `$.mage.__()`, Knockout `i18n:`, `translate=`, and the common i18n
   forms of other stacks: gettext `_()`, `t()`, `trans()`, `translate()`, `{{ 'x'|trans }}`, `{% trans "x" %}`),
   literals passed to a message / error function (`setError('...')`, `flash('...', 'error')`, `toast.error('...')`, a
   validation error; never a logger or an internal throw) or stored under an error / message key, plain element text of a
   template shown for an error or an empty state (under an error / empty / negated-count condition of any template syntax,
   or inside an error / alert element), controller flash messages (literal or returned by a method), exceptions, page
   titles, `%n` placeholders bound to their own getter argument and its config setting by a one-hop method resolution,
   config reads with their etc/config.xml default (own line; caller's module for a relative path; the module loaded
   last wins), cited config.xml lines, HTML constraints and `data-validate` rules (messages through
   form_rules.lookup_rules), GET form parameters, URL parameters built in links, collection filters on request parameters
   (contains / starts with), redirects, numeric JS options, and the accessible name of each mapped input/button target
   (or its absence). Commented-out markup is never read.
4. Precision: line windows on big files, no page-handle explosion (route owner only, top-level blocks only), lib/web never
   harvested, config facts kept only when a target condition or a cited range uses them, a score with a floor and a cap per
   requirement, and a stable sort (score, path, line).

Fact ids are `F` + the first 7 hex digits of sha1(kind|cite|text): stable across runs for the same inputs and independent
of the other facts (adding a fact never renames the others).
"""

import bisect
import hashlib
import os
import re
import subprocess
import xml.parsers.expat
from functools import lru_cache
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from pydantic import BaseModel, ConfigDict, Field

from src.retrieval.evidence import code_citation, parse_citation

FACT_KINDS = ("message", "limit", "setting", "validation", "url_param", "redirect", "js_const", "title", "label")
TEXT_KINDS = ("message", "title", "label", "validation", "url_param", "redirect")
# markup templates of common web stacks (server-side and component templates); `.blade.php` before the generic `.php`
TEMPLATE_EXT = (".phtml", ".html", ".htm", ".twig", ".jinja", ".jinja2", ".j2", ".njk", ".hbs", ".handlebars",
                ".mustache", ".liquid", ".erb", ".ejs", ".vue", ".svelte", ".tpl", ".blade.php", ".cshtml", ".razor",
                ".jsp", ".gsp")
SCRIPT_EXT = (".js", ".mjs", ".cjs", ".ts", ".jsx", ".tsx")
MARKUP_EXT = TEMPLATE_EXT + (".jsx", ".tsx")  # files whose element text is read (JSX included)

MAX_PER_REQUIREMENT = 8       # facts per requirement (label facts of mapped targets are capped separately)
MAX_LABELS_PER_REQUIREMENT = 4
MIN_SCORE = 8
BIG_FILE = 120                # lines: above this only windows around the cited lines are read
BIG_TEMPLATE = 200            # a template reached by expansion is read whole only up to this size
WIDE_PAGE_CITE = 60           # a page citation wider than this in a big file says nothing about where to look
MAX_ALSO_AT = 6

_ORIGIN_WEIGHT = {"req": 6, "req_method": 5, "target": 5, "req_file": 4, "target_file": 4, "page": 3, "page_file": 3,
                  "controller": 3, "preference": 3, "block_method": 3, "js_defaults": 3, "layout_template": 2,
                  "layout_block": 2}
_KIND_WEIGHT = {"message": 2, "title": 2, "validation": 3, "limit": 3, "js_const": 3, "url_param": 2, "redirect": 2,
                "setting": 1, "label": 0}

_STOP = set("a an the of to in on for and or with by is are be it its that this shows show when while their each page "
            "user customer clicking click opens open".split())
_GENERIC_TEXT = {"home", "go to home page", "grid", "list", "relevance", "close", "submit", "view", "more", "next",
                 "previous", "prev", "page", "items", "item", "loading...", "please wait...", "menu", "login", "logout",
                 "register", "products", "product", "sort by", "show", "per page", "position", "name", "price"}

# ----------------------------------------------------------------------------------------------------------------------
# patterns (generic PHP / Magento / Knockout / HTML)
# ----------------------------------------------------------------------------------------------------------------------
_STR = r"""(['"])((?:\\.|(?!\1).){1,200}?)\1"""
_TRANSL = re.compile(r"""(?<![\w$])(?:__|\$t|\$\.mage\.__)\s*\(\s*""" + _STR)
_KO_I18N = re.compile(r"""(?:\bi18n\s*:\s*|<translate\s+args\s*=\s*"|\btranslate\s*=\s*")""" + _STR)
_FLASH = re.compile(r"->add(Error|Success|Notice|Warning|Exception|ComplexError|ComplexSuccess|ComplexNotice|"
                    r"ComplexWarning)(?:Message)?\s*\(")
_THROW = re.compile(r"throw\s+new\s+\\?[\w\\]*Exception\s*\(")
_CFG_CALL = re.compile(r"""(?:getStoreConfig|getConfig|getConfigValue|isSetFlag|getValue|getConfigFlag|getConfigData)"""
                       r"""\s*\(\s*(['"])([A-Za-z_]\w*(?:/\w+){1,3})\1""")
_CFG_CONST = re.compile(r"""(?:getStoreConfig|getConfig|getConfigValue|isSetFlag|getValue|getConfigFlag)\s*\(\s*"""
                        r"""(self|static|\\?[A-Za-z_][\w\\]*)::([A-Z_][A-Z0-9_]*)""")
_CONST_DEF = re.compile(r"""const\s+([A-Z_][A-Z0-9_]*)\s*=\s*(['"])([^'"]{1,120})\2""")
_IFCONFIG = re.compile(r"""\bifconfig\s*=\s*["']([\w]+/[\w]+/[\w]+)["']""")
_REDIRECT = re.compile(r"""(?:->setPath|->_redirect|->setRedirect)\s*\(\s*(['"])([\w*/.-]+)\1""")
_QPARAM = re.compile(r"""[?&]([A-Za-z_][\w\[\]]*)=""")
_LINKISH = re.compile(r"href|getUrl|location|action\s*=|\.\s*['\"][?&]")
_FILTER = re.compile(r"""add(?:Field|Attribute)ToFilter\s*\(\s*(['"])(\w+)\1\s*,\s*(.+)$""")
_REQ_PARAM = re.compile(r"""\$params\[\s*['"](\w+)['"]\s*\]|getParam\(\s*['"](\w+)['"]|getQuery\(\s*['"](\w+)['"]""")
_JS_NUM = re.compile(r"""(?<![\w.$])['"]?([A-Za-z_]\w*)['"]?\s*:\s*(-?\d+(?:\.\d+)?)(?![\w.])""")
_LAYOUT_NUM = re.compile(r"""<item\s+name=["'](\w+)["']\s+xsi:type=["']number["']\s*>\s*(-?\d+(?:\.\d+)?)\s*<""")
_LIMIT_TOKENS = {"min", "max", "minimum", "maximum", "limit", "length", "size", "chars", "count", "qty", "minlength",
                 "maxlength"}
_FLAG_WORDS = {"show", "enable", "enabled", "is", "use", "display", "allow", "can", "has"}
_FUNC = re.compile(r"function\s+&?(\w+)\s*\(")
_THIS_CALL = re.compile(r"\$this->(\w+)\s*\(")
_TPL_CALL = re.compile(r"\$(?:block|this)->(\w+)\s*\(")
_HELPER_VAR = re.compile(r"""\$(\w+)\s*=\s*\$(?:this|block)->helper\(\s*['"]?\\?([\w\\]+?)(?:::class)?['"]?\s*\)""")
_DOC_VAR = re.compile(r"""@var\s+(?:\\?([\w\\]+)\s+\$(\w+)|\$(\w+)\s+\\?([\w\\]+))""")
_USE = re.compile(r"""^\s*use\s+\\?([\w\\]+)(?:\s+as\s+(\w+))?\s*;""", re.M)
_NAMESPACE = re.compile(r"""^\s*namespace\s+([\w\\]+)\s*;""", re.M)
_CLASS = re.compile(r"""^\s*(?:abstract\s+|final\s+)*class\s+(\w+)""", re.M)
_RETURN_CONST = re.compile(r"""return\s+(self|static|\\?[A-Za-z_][\w\\]*)::([A-Z_][A-Z0-9_]*)\s*;""")
_RETURN_LIT = re.compile(r"""return\s+(['"])([\w-]{1,60})\1\s*;""")
# template text written at run time (PHP, Blade/Twig/Jinja/Handlebars/Vue braces, ERB/EJS, JS template literals,
# Knockout/Vue/Angular text bindings): the literal shown is not in the code
_COMPUTED_TEXT = re.compile(r"""<\?|\{\{|\{%|<%|\$\{|@\{|\bdata-bind\s*=|\bv-(?:text|html)\s*=|\bng-bind\b|\[(?:textContent|innerHTML)\]""")
_COMPUTED_ATTR = re.compile(r"""=\s*["']\s*<\?(?:php|=)?\s*(?:/\*.*?\*/\s*)?(?:echo\s+)?(?:\(int\)\s*)?\$(\w+)->(\w+)\(\s*\)""")
_FIXED_TRANSLATED = re.compile(
    r"<\?(?:php|=)?\s*(?:/\*(?:(?!\*/|\?>).)*\*/\s*)?(?:echo\s+)?(?:\$(?:block|this|escaper)->escape\w*\(\s*)?"
    r"__\(\s*(['\"])((?:(?!\1).){1,160}?)\1\s*\)\s*\)?\s*;?\s*\?>", re.S)
_ATTR_CONTEXT = re.compile(r"""\b(placeholder|title|aria-label|alt|label|value)\s*=\s*["'][^"']*$""", re.I)
_LIFECYCLE = ("_prepareLayout", "_construct", "_beforeToHtml", "execute")
_TEST_PATH = re.compile(r"(^|/)(dev/tests/|Test/|tests?/|Mftf/)", re.I)
_WORD = re.compile(r"[a-z0-9]+")

# ---- framework-neutral message sources (any stack; the Magento / Knockout forms above are one source among these)
# common i18n call forms: gettext family, t() / trans() / translate(), WordPress-style __/_e variants, i18n objects
_GEN_TRANSL = re.compile(
    r"""(?<![\w$.])(?:_|_e|_x|_n|esc_html__|esc_attr__|esc_html_e|esc_attr_e|gettext|ngettext|pgettext|ugettext|"""
    r"""gettext_lazy|ugettext_lazy|gettext_noop|t|tc|trans|trans_choice|translate|i18n\.t|i18next\.t|I18n\.t|"""
    r"""Lang::get|@lang)\s*\(\s*""" + _STR)
# template i18n: `{{ 'text'|trans }}` (Twig / Liquid / Jinja filters) and `{% trans "text" %}` (Django / Jinja tags)
_FILTER_TRANSL = re.compile(_STR + r"""\s*\|\s*(?:trans|t|translate|i18n)\b""")
_TAG_TRANSL = re.compile(r"""\{%-?\s*(?:trans|translate|blocktrans|blocktranslate)\s+""" + _STR)
# a call that shows or returns a user-facing message: setError('...'), flash('...', 'error'), toast.error('...'),
# messages.warning(request, '...'), addError('...'), raise ValidationError('...')
_CALL = re.compile(r"""(?<![\w$])((?:new|raise|throw)\s+(?:new\s+)?)?((?:[\w$]+\s*(?:\.|->|::|\?\.)\s*)*)([A-Za-z_$][\w$]*)"""
                   r"""\s*\(""")
_MSG_NAME = re.compile(r"error|warn|notice|alert|message|msg|flash|toast|notif|invalid|fail|reject|feedback|success|"
                       r"validation", re.I)
_MSG_NAME_SKIP = re.compile(r"^(get|has|is|log|assert|expect|clear|remove|reset|hide|dismiss|on[A-Z_]|handle|trigger_error|"
                            r"error_log|set_error_handler|console)", re.I)
_LOG_RECEIVER = re.compile(r"(^|[^a-z])(log|logs|logger|logging|console|debug|monolog|sentry)([^a-z]|$)", re.I)
# a message stored under an error / message key: {error: '...'}, ['message' => '...'], error = "..."
_MSG_KEY = re.compile(r"""(?<![\w])\$?['"]?(errors?|error_?message|errorMessage|message|msg|notice|warning|"""
                      r"""empty_?(?:text|message)|emptyText|emptyMessage|no_?results?_?(?:text|message))['"]?\s*"""
                      r"""(?::|=>|=(?!=))\s*(?P<q>['"])(?P<s>(?:\\.|(?!(?P=q)).){1,200}?)(?P=q)""")
_SUCCESS_TEXT = re.compile(r"\bsuccess(?:ful(?:ly)?)?\b|\bthank(?:s| you)\b", re.I)
_ERROR_WORDS = re.compile(r"error|danger|invalid|fail|reject|denied|forbidden|wrong|incorrect", re.I)
# a short text that still reads as an empty state or an error (kept as a message, not a label)
_EMPTY_OR_ERROR_TEXT = re.compile(
    r"^\s*(?:no|nothing|none|empty)\b|\b(?:not\s+found|no\s+results?|unable|failed|failure|error|invalid|required|"
    r"not\s+(?:a\s+)?valid|not\s+available|unavailable|denied|forbidden|too\s+(?:short|long|many|few))\b", re.I)
# a condition that guards an error or an empty state
_ERROR_CONDITION = re.compile(r"error|invalid|fail|exception|warning|\bno_?results?\b|(?<![a-z])empty|is_?empty", re.I)
# `!empty($x)` / `!$c->isEmpty()` / `not empty`: a check that data IS there (a double negation, not an empty state)
_NOT_EMPTY = re.compile(r"!\s*(?:empty\s*\(|[$\w>.:-]*?is_?empty\s*\()|\bnot\s+(?:empty|[\w.]*is_?empty)\b", re.I)
_DATA_CONDITION = re.compile(r"count\s*\(|->count\(|getSize\(|\.length\b|\bsize\b|\blen\s*\(|\bany\??\b|\bitems\b|"
                             r"\bresults?\b|getItems\(|getCollection\(", re.I)
_ERROR_ELEMENT = re.compile(r"""(?:class|className)\s*=\s*["'{][^"'}]*\b[\w-]*(?:error|alert|warning|danger|invalid|"""
                            r"""empty|notice|message|feedback)[\w-]*|role\s*=\s*["']alert["']|aria-live\s*=""", re.I)


class Fact(BaseModel):
    """One expected-result fact found by code. `cite` holds the exact line of `text` (or of the value), at the KB commit."""

    model_config = ConfigDict(extra="ignore")

    id: str = ""
    requirement_ids: List[str] = Field(default_factory=list)
    kind: str  # one of FACT_KINDS
    text: str = ""  # the literal as written in code ("Minimum length is %1"); '' for a missing label
    value: Optional[Any] = None  # limits / settings / js_const: the number or default; label: the name source
    placeholders: Optional[Dict[str, str]] = None  # {"%1": "min_length (setting a/b/min_length, default 3)"} when bound
    setting_path: Optional[str] = None
    default: Optional[str] = None  # the etc/config.xml default of `setting_path`
    default_cite: Optional[str] = None
    cite: str
    also_at: List[str] = Field(default_factory=list)  # the same literal elsewhere (core copy, other branch, rule source)
    source_file_role: str = "other"  # template | block | controller | config | js | layout | other
    note: Optional[str] = None
    # extensions used by the obligation planner and the prompt
    subtype: Optional[str] = None  # message: text|flash_error|flash_success|flash_notice|flash_warning|exception;
    #                                setting: read|config_xml|url_from_setting; url_param: form_get|link|filter
    param: Optional[str] = None  # url_param: the request parameter
    match: Optional[str] = None  # url_param filters: contains | starts_with | ends_with | equals | in | like
    target_ids: List[str] = Field(default_factory=list)  # map targets whose cited code holds the fact
    conditions: List[str] = Field(default_factory=list)  # template conditions around the line
    shown_at: Optional[str] = None  # a block message: the template line that prints it
    element: Optional[str] = None  # ... and the element around that line (css)
    scores: Dict[str, int] = Field(default_factory=dict)  # requirement id -> relevance score (ranking only)
    # requirements whose own citation (mapped to the live theme copy) holds the fact's line: the planner compares this,
    # not the raw paths (a requirement may cite the module copy of a template whose live copy the fact was read from)
    cited_by: List[str] = Field(default_factory=list)


# ----------------------------------------------------------------------------------------------------------------------
# small pure helpers
# ----------------------------------------------------------------------------------------------------------------------
def _words(text: Optional[str]) -> set:
    return {w for w in _WORD.findall((text or "").lower()) if w not in _STOP and len(w) > 1}


def fact_id(kind: str, cite: str, text: str) -> str:
    return "F" + hashlib.sha1(f"{kind}|{cite}|{text}".encode("utf-8")).hexdigest()[:7]


def file_role(path: str) -> str:
    p = path.lower()
    if p.endswith(TEMPLATE_EXT):
        return "template"
    if p.endswith(SCRIPT_EXT):
        return "js"
    if "/layout/" in p and p.endswith(".xml"):
        return "layout"
    if p.endswith(".xml"):
        return "config"
    if "/controller/" in p:
        return "controller"
    if "/block/" in p or "/viewmodel/" in p:
        return "block"
    return "other"


def _placeholders_in(text: str) -> List[str]:
    return re.findall(r"%\d+|%s|%d", text)


_PLACEHOLDER = re.compile(r"%\d+|%s|%d|\{\{.*?\}\}|\{\{")


def visible_text(text: str) -> str:
    """A literal as the page shows it: HTML / template tags dropped (a placeholder inside a tag goes with it), runs of
    white space collapsed."""
    t = re.sub(r"<\?.*?\?>|<%.*?%>", " ", text or "", flags=re.S)
    t = re.sub(r"</?[A-Za-z][^<>]*>", "", t)
    return re.sub(r"\s+", " ", t).strip()


def _distinctive(segment: str) -> bool:
    """A fixed part of a message that identifies it: at least 8 characters or two words (not `of`, `items`)."""
    seg = segment.strip()
    return len(seg) >= 8 or len(seg.split()) >= 2


def cut_at_placeholder(text: str) -> str:
    """The fixed part of a format string that is certainly on the page: the visible text (tags dropped) before its first
    placeholder; when that prefix is too short to identify the message (`%1 has been added.`), the longest fixed part
    between placeholders instead. Only a distinctive part is returned (8+ characters or 2+ words): `%1 of %2` and
    `<b>%1</b> items` give '' (the caller then has no literal to assert and asks for the values to be bound)."""
    t = visible_text(text) if re.search(r"<[A-Za-z/?%]", text or "") else (text or "")
    parts = _PLACEHOLDER.split(t)
    first = parts[0].rstrip()
    if len(parts) == 1 or _distinctive(first):
        return first
    longest = max((p.strip() for p in parts), key=len)
    return longest if _distinctive(longest) else ""


def _norm_literal(s: str) -> str:
    return s.replace("\\'", "'").replace('\\"', '"')


def _function_span(lines: Sequence[str], start: int, max_len: int = 80) -> Tuple[int, int]:
    """(first, last) line of the function declared at line `start` (1-based), by brace balance."""
    depth, opened = 0, False
    for k in range(start - 1, min(len(lines), start - 1 + max_len)):
        depth += lines[k].count("{") - lines[k].count("}")
        opened = opened or "{" in lines[k]
        if opened and depth <= 0:
            return start, k + 1
    return start, min(len(lines), start + max_len - 1)


def _functions(lines: Sequence[str]) -> Dict[str, Tuple[int, int]]:
    out: Dict[str, Tuple[int, int]] = {}
    for n, line in enumerate(lines, 1):
        m = _FUNC.search(line)
        if m and m.group(1) not in out:
            out[m.group(1)] = _function_span(lines, n)
    return out


def _enclosing_function(lines: Sequence[str], n: int) -> Optional[str]:
    for k in range(n, max(0, n - 80), -1):
        m = _FUNC.search(lines[k - 1])
        if m:
            a, b = _function_span(lines, k)
            return m.group(1) if a <= n <= b else None
    return None


def _module_name_of_class(fqcn: str) -> Optional[str]:
    parts = fqcn.strip("\\").split("\\")
    return f"{parts[0]}_{parts[1]}" if len(parts) >= 3 else None


# ----------------------------------------------------------------------------------------------------------------------
# repository indexes (cached per repository key)
# ----------------------------------------------------------------------------------------------------------------------
@lru_cache(maxsize=8)
def _module_order(key: Tuple[str, ...]) -> Tuple[Tuple[str, str], ...]:
    """(module, dir) of the enabled modules in load order: the order of app/etc/config.php (the order the platform
    resolved), else a topological order of module.xml <sequence> (name order among equals). A disabled module is left
    out; a module loaded later overrides the config defaults and DI preferences of an earlier one."""
    import heapq

    from src.qa_gen.agentic.context_checks import _module_dirs, _repo_from_key
    from src.qa_gen.agentic.layout_blocks import enabled_modules

    repo = _repo_from_key(key)
    dirs = _module_dirs(key)
    enabled = enabled_modules(repo)
    if enabled is not None:
        listed = [m for m, on in enabled.items() if on and m in dirs]
        return tuple((m, dirs[m]) for m in listed)
    after: Dict[str, set] = {m: set() for m in dirs}
    for m, d in dirs.items():
        text = "\n".join(repo.lines(f"{d}/etc/module.xml") or [])
        seq = re.search(r"<sequence>(.*?)</sequence>", text, re.S)
        for dep in re.findall(r"""<module\s+name=["']([\w]+)["']""", seq.group(1) if seq else ""):
            if dep in dirs and dep != m:
                after[m].add(dep)
    users: Dict[str, set] = {m: set() for m in dirs}
    for m, deps in after.items():
        for dep in deps:
            users[dep].add(m)
    left = {m: len(deps) for m, deps in after.items()}
    ready = [m for m, n in left.items() if n == 0]
    heapq.heapify(ready)
    out: List[str] = []
    while ready:
        m = heapq.heappop(ready)
        out.append(m)
        for u in sorted(users[m]):
            left[u] -= 1
            if left[u] == 0:
                heapq.heappush(ready, u)
    out += sorted(m for m in dirs if m not in out)  # a sequence cycle: the rest in name order
    return tuple((m, dirs[m]) for m in out)


@lru_cache(maxsize=8)
def _config_table(key: Tuple[str, ...]) -> Tuple[Dict[str, List[Tuple[str, str, int]]], Dict[str, Dict[int, str]]]:
    """(setting -> [(default, config.xml path, line)] in module load order, config.xml path -> {line: setting}). Every
    leaf under <default> of each enabled module's etc/config.xml, keyed by its full path and cited on its own line
    (expat line numbers). The last entry of a setting is the effective default (a later module overrides)."""
    from src.qa_gen.agentic.context_checks import _repo_from_key

    repo = _repo_from_key(key)
    table: Dict[str, List[Tuple[str, str, int]]] = {}
    by_line: Dict[str, Dict[int, str]] = {}
    for _name, d in _module_order(key):
        path = f"{d}/etc/config.xml"
        for setting, value, line in _parse_config_xml(repo.lines(path)):
            table.setdefault(setting, []).append((value, path, line))
            by_line.setdefault(path, {})[line] = setting
    return table, by_line


def _parse_config_xml(lines: Optional[List[str]]) -> List[Tuple[str, str, int]]:
    if not lines:
        return []
    out: List[Tuple[str, str, int]] = []
    stack: List[List[Any]] = []  # [tag, line, text, has_child]
    p = xml.parsers.expat.ParserCreate()

    def start(tag: str, _attrs: Dict[str, str]) -> None:
        if stack:
            stack[-1][3] = True
        stack.append([tag, p.CurrentLineNumber, "", False])

    def end(_tag: str) -> None:
        tag, line, text, has_child = stack.pop()
        names = [s[0] for s in stack] + [tag]
        if "default" in names and not has_child:
            rel = names[names.index("default") + 1:]
            if len(rel) >= 3:
                out.append(("/".join(rel), text.strip(), line))

    def chars(data: str) -> None:
        if stack:
            stack[-1][2] += data

    p.StartElementHandler, p.EndElementHandler, p.CharacterDataHandler = start, end, chars
    try:
        p.Parse("\n".join(lines), True)
    except xml.parsers.expat.ExpatError:
        return out
    return out


@lru_cache(maxsize=8)
def _layout_index(key: Tuple[str, ...], theme_list: Tuple[str, ...]) -> Dict[str, Any]:
    """Blocks of every live storefront layout file: template -> [(class, file, line)], file -> [block], where a block is
    (class, template, line, top_level)."""
    from src.qa_gen.agentic.context_checks import _repo_from_key
    from src.qa_gen.agentic.layout_blocks import _layout_files

    repo = _repo_from_key(key)
    by_template: Dict[str, List[Tuple[Optional[str], str, int]]] = {}
    by_file: Dict[str, List[Tuple[Optional[str], Optional[str], int, bool]]] = {}
    by_handle: Dict[str, List[Tuple[str, str, str]]] = {}
    for path, module, origin in _layout_files(repo, theme_list):
        by_handle.setdefault(path.rsplit("/", 1)[-1][:-4], []).append((path, module, origin))
        blocks = _layout_blocks(repo.lines(path), module)
        by_file[path] = blocks
        for cls, tpl, line, _top in blocks:
            if tpl:
                by_template.setdefault(tpl, []).append((cls, path, line))
    return {"by_template": by_template, "by_file": by_file, "by_handle": by_handle}


def _layout_blocks(lines: Optional[List[str]], module: str) -> List[Tuple[Optional[str], Optional[str], int, bool]]:
    """(class, Module::template, line, top_level) of each <block> and template-setting <referenceBlock>."""
    if not lines:
        return []
    out: List[Tuple[Optional[str], Optional[str], int, bool]] = []
    stack: List[str] = []
    classes: Dict[str, str] = {}
    p = xml.parsers.expat.ParserCreate()

    def full(t: Optional[str]) -> Optional[str]:
        return None if not t else (t if "::" in t else f"{module}::{t}")

    def start(tag: str, attrs: Dict[str, str]) -> None:
        if tag == "block":
            if attrs.get("name") and attrs.get("class"):
                classes[attrs["name"]] = attrs["class"]
            out.append((attrs.get("class"), full(attrs.get("template")), p.CurrentLineNumber, "block" not in stack))
        elif tag == "referenceBlock" and attrs.get("template"):
            out.append((classes.get(attrs.get("name") or ""), full(attrs["template"]), p.CurrentLineNumber, True))
        stack.append(tag)

    def end(_tag: str) -> None:
        stack.pop()

    p.StartElementHandler, p.EndElementHandler = start, end
    try:
        p.Parse("\n".join(lines), True)
    except xml.parsers.expat.ExpatError:
        pass
    return out


@lru_cache(maxsize=8)
def _preferences(key: Tuple[str, ...]) -> Dict[str, str]:
    """DI preferences (interface/class -> replacing class) of the enabled modules, global and frontend area; a module
    loaded later wins (module load order)."""
    from src.qa_gen.agentic.context_checks import _repo_from_key

    repo = _repo_from_key(key)
    out: Dict[str, str] = {}
    for _name, d in _module_order(key):
        for f in (f"{d}/etc/di.xml", f"{d}/etc/frontend/di.xml"):
            lines = repo.lines(f)
            if not lines:
                continue
            p = xml.parsers.expat.ParserCreate()

            def start(tag: str, attrs: Dict[str, str]) -> None:
                if tag == "preference" and attrs.get("for") and attrs.get("type"):
                    out[attrs["for"].strip("\\")] = attrs["type"].strip("\\")

            p.StartElementHandler = start
            try:
                p.Parse("\n".join(lines), True)
            except xml.parsers.expat.ExpatError:
                continue
    return out


_DEF_LINE = re.compile(r"function\s+&?(\w+)\s*\(")


@lru_cache(maxsize=4)
def _method_index(root: str, commit: str, head_matches: bool) -> Dict[str, Tuple[Tuple[str, int], ...]]:
    """Method name -> sorted ((php file, line), ...) of every non-test `function name(` under app/code and vendor. One
    `git grep` at the commit (or of the work tree when it is the commit); an exported tree without .git is walked once,
    reading files directly (not through the shared line cache). {} when the tree cannot be read."""
    base = os.path.abspath(root)
    found: Dict[str, set] = {}

    def add(path: str, line: int, text: str) -> None:
        if not path.endswith(".php") or _TEST_PATH.search(path):
            return
        for m in _DEF_LINE.finditer(text):
            found.setdefault(m.group(1), set()).add((path, line))

    if os.path.isdir(os.path.join(base, ".git")):
        args = ["git", "grep", "-n", "-I", "-E", r"function\s+&?\w+\s*\("]
        if not head_matches and commit:
            args.append(commit)
        args += ["--", "app/code", "vendor"]
        try:
            r = subprocess.run(args, cwd=base, capture_output=True, text=True, timeout=120, errors="replace")
        except (OSError, subprocess.SubprocessError):
            return {}
        for row in r.stdout.splitlines():
            parts = row.split(":", 3 if (not head_matches and commit) else 2)
            if not head_matches and commit:
                parts = parts[1:]
            if len(parts) >= 3 and parts[1].isdigit():
                add(parts[0], int(parts[1]), parts[2])
    elif head_matches:
        for sub in ("app/code", "vendor"):
            for dirpath, dirs, files in os.walk(os.path.join(base, sub)):
                dirs.sort()
                for fn in sorted(files):
                    if not fn.endswith(".php"):
                        continue
                    full = os.path.join(dirpath, fn)
                    rel = os.path.relpath(full, base).replace("\\", "/")
                    try:
                        with open(full, encoding="utf-8", errors="replace") as fh:
                            for n, line in enumerate(fh, 1):
                                if "function" in line:
                                    add(rel, n, line)
                    except OSError:
                        continue
    return {k: tuple(sorted(v)) for k, v in found.items()}


# ----------------------------------------------------------------------------------------------------------------------
# resolution of classes, constants, settings and methods (one hop, deterministic)
# ----------------------------------------------------------------------------------------------------------------------
class _Resolver:
    def __init__(self, repo: Any, theme_list: List[str]) -> None:
        from src.qa_gen.agentic.context_checks import _module_dirs, repo_key

        self.repo, self.themes = repo, list(theme_list)
        self.key = repo_key(repo)
        self.commit = (repo.commit or "")[:10]
        self.mods = _module_dirs(self.key) if repo.repo_dir is not None else {}
        self._defs: Dict[str, List[Tuple[str, int]]] = {}
        self._extract: Dict[str, List[Dict[str, Any]]] = {}
        self._tags: Dict[str, List[Dict[str, Any]]] = {}
        self._conds: Dict[Tuple[str, int, int], List[str]] = {}
        self._events: Dict[str, List[Tuple[int, Tuple[str, ...]]]] = {}
        self._line_starts: Dict[str, List[int]] = {}
        self._live: Dict[Tuple[str, int, int], Optional[Tuple[str, int, int]]] = {}

    # ---- files and classes
    def cite(self, path: str, a: int, b: Optional[int] = None) -> str:
        return code_citation(path, a, b or a, self.commit)

    def lines(self, path: str) -> List[str]:
        return self.repo.lines(path) or []

    def class_file(self, fqcn: Optional[str]) -> Optional[str]:
        if not fqcn:
            return None
        parts = fqcn.strip("\\").split("\\")
        d = self.mods.get(_module_name_of_class(fqcn) or "")
        if not d:
            return None
        f = f"{d}/{'/'.join(parts[2:])}.php"
        return f if self.repo.exists(f) else None

    def class_of_file(self, path: str) -> Optional[str]:
        text = "\n".join(self.lines(path)[:80])
        ns, cls = _NAMESPACE.search(text), _CLASS.search(text)
        return f"{ns.group(1)}\\{cls.group(1)}" if ns and cls else None

    def module_root(self, path: str) -> Optional[str]:
        for d in sorted(self.mods.values(), key=len, reverse=True):
            if path.startswith(d + "/"):
                return d
        m = re.match(r"app/design/frontend/[^/]+/[^/]+/([A-Z]\w*_[A-Z]\w*)/", path)
        return self.mods.get(m.group(1)) if m else None

    def uses(self, path: str) -> Dict[str, str]:
        text = "\n".join(self.lines(path))
        out = {}
        for m in _USE.finditer(text):
            out[m.group(2) or m.group(1).rsplit("\\", 1)[-1]] = m.group(1)
        ns = _NAMESPACE.search(text)
        out["__ns__"] = ns.group(1) if ns else ""
        return out

    def qualify(self, path: str, name: str) -> Optional[str]:
        """A class name as written in a PHP file -> fully qualified (use aliases, then the file's namespace)."""
        name = name.strip()
        if name.startswith("\\"):
            return name.strip("\\")
        if name in ("self", "static"):
            return self.class_of_file(path)
        uses = self.uses(path)
        head, _, rest = name.partition("\\")
        if head in uses:
            return uses[head] + ("\\" + rest if rest else "")
        return f"{uses['__ns__']}\\{name}" if uses.get("__ns__") else name

    def live_template(self, path: str) -> str:
        """The file the live theme renders for a template path (the path itself when it is not a template)."""
        from src.qa_gen.agentic.themes import rendered_file, template_id

        if not path.endswith((".phtml", ".html")) or self.repo.repo_dir is None:
            return path
        tid = template_id(path, self.repo)
        if not tid:
            return path
        for t in self.themes:
            f = rendered_file(tid, t, self.repo)
            if f:
                return f
        return path

    def template_file(self, full: str) -> Optional[str]:
        from src.qa_gen.agentic.themes import rendered_file

        module, _, rel = full.partition("::")
        for t in self.themes:
            f = rendered_file((module, rel), t, self.repo)
            if f:
                return f
        d = self.mods.get(module)
        for area in ("frontend", "base"):
            if d and self.repo.exists(f"{d}/view/{area}/templates/{rel}"):
                return f"{d}/view/{area}/templates/{rel}"
        return None

    def layout(self) -> Dict[str, Any]:
        if self.repo.repo_dir is None:
            return {"by_template": {}, "by_file": {}, "by_handle": {}}
        return _layout_index(self.key, tuple(self.themes))

    def template_classes(self, path: str) -> List[str]:
        """Block classes that render a template: layout declarations of its id, then `@var` of `$block`."""
        from src.qa_gen.agentic.themes import template_id

        out: List[str] = []
        tid = template_id(path, self.repo) if self.repo.repo_dir is not None else None
        if tid:
            for cls, _f, _l in self.layout()["by_template"].get(f"{tid[0]}::{tid[1]}", []):
                if cls and cls.strip("\\") not in out:
                    out.append(cls.strip("\\"))
        for var, cls in self.template_vars(path).items():
            if var in ("block", "this") and cls not in out:
                out.append(cls)
        return out

    def template_vars(self, path: str) -> Dict[str, str]:
        text = "\n".join(self.lines(path))
        out: Dict[str, str] = {}
        for m in _DOC_VAR.finditer(text):
            cls, var = (m.group(1), m.group(2)) if m.group(1) else (m.group(4), m.group(3))
            if cls and "\\" in cls:
                out.setdefault(var, cls.strip("\\"))
        for m in _HELPER_VAR.finditer(text):
            out[m.group(1)] = m.group(2).strip("\\")
        return out

    # ---- settings
    def setting(self, raw: str, caller: str) -> Tuple[Optional[str], Optional[str], Optional[str], bool]:
        """(setting path, default, default citation, ambiguous) for a config path read in `caller`. A helper may read a
        path relative to its section: matched by suffix, preferring the caller's own module."""
        if self.repo.repo_dir is None:
            return raw, None, None, False
        table, _ = _config_table(self.key)
        keys = [raw] if raw in table else sorted(k for k in table if k.endswith("/" + raw))
        if len(keys) > 1:  # a path relative to its section: the caller's own module's setting
            root = self.module_root(caller)
            same = [k for k in keys if root and any(v[1].startswith(root + "/") for v in table[k])]
            keys = same or keys
        if not keys:
            return raw, None, None, False
        if len(keys) > 1:
            return raw, None, None, True
        val, f, line = table[keys[0]][-1]  # the module loaded last sets the effective default
        return keys[0], val, self.cite(f, line), False

    def consts(self, path: str) -> Dict[str, str]:
        return {m.group(1): m.group(3) for m in _CONST_DEF.finditer("\n".join(self.lines(path)))}

    def const_value(self, path: str, cls_expr: str, const: str) -> Optional[Tuple[str, str]]:
        """(value, citation) of `Class::CONST` used in `path`."""
        fqcn = self.qualify(path, cls_expr)
        f = path if cls_expr in ("self", "static") else self.class_file(fqcn)
        for cand in [f] if f else []:
            for n, line in enumerate(self.lines(cand), 1):
                m = _CONST_DEF.search(line)
                if m and m.group(1) == const:
                    return m.group(3), self.cite(cand, n)
        return None

    # ---- methods
    def defs(self, name: str) -> List[Tuple[str, int]]:
        """Non-test definitions of `function name(` in app/code and vendor, from one index of every method definition
        of the tree (built once per tree and commit: one git grep, or one walk of an exported tree)."""
        if name in self._defs:
            return self._defs[name]
        root = self.repo.repo_dir
        if root is None:
            return []
        index = _method_index(str(root), self.repo.commit if not self.repo.head_matches else "", self.repo.head_matches)
        out = list(index.get(name, ()))
        self._defs[name] = out
        return out

    def method_defs(self, name: str, classes: Iterable[str]) -> List[Tuple[str, int]]:
        """Where `name` is defined: in the receiver's class file when known, else every definition (at most 3)."""
        for cls in classes:
            f = self.class_file(cls)
            if f:
                span = _functions(self.lines(f)).get(name)
                if span:
                    return [(f, span[0])]
        found = self.defs(name)
        return found if len(found) <= 3 else []

    def method_setting(self, name: str, classes: Iterable[str] = ()) -> Optional[Dict[str, Any]]:
        """The config setting a getter returns (`getMinLength()` -> a/b/min_length, default 3).
        Accepted only when every resolving definition agrees."""
        found: List[Dict[str, Any]] = []
        for f, line in self.method_defs(name, classes):
            lines = self.lines(f)
            a, b = _function_span(lines, line, 40)
            body = "\n".join(lines[a - 1:b])
            for m in _CFG_CALL.finditer(body):
                found.append(self._setting_info(m.group(2), f, f"{f}:{line}"))
            for m in _CFG_CONST.finditer(body):
                cv = self.const_value(f, m.group(1), m.group(2))
                if cv:
                    found.append(self._setting_info(cv[0], f, f"{f}:{line}"))
        found = [x for x in found if x["setting"]]
        if not found or len({x["setting"] for x in found}) > 1:
            return None
        return sorted(found, key=lambda x: (x["default"] is None, x["via"]))[0]

    def _setting_info(self, raw: str, caller: str, via: str) -> Dict[str, Any]:
        setting, default, dcite, ambiguous = self.setting(raw, caller)
        return {"setting": None if ambiguous else setting, "default": default, "default_cite": dcite, "via": via}

    def method_constant(self, name: str, classes: Iterable[str] = ()) -> Optional[Tuple[str, str]]:
        """(literal, citation) a method returns: `return Factory::PARAM_NAME;` -> ('q', Factory.php:25)."""
        found: List[Tuple[str, str]] = []
        for f, line in self.method_defs(name, classes):
            lines = self.lines(f)
            a, b = _function_span(lines, line, 20)
            for n in range(a, b + 1):
                m = _RETURN_CONST.search(lines[n - 1])
                if m:
                    cv = self.const_value(f, m.group(1), m.group(2))
                    if cv:
                        found.append(cv)
                    break
                m2 = _RETURN_LIT.search(lines[n - 1])
                if m2:
                    found.append((m2.group(2), self.cite(f, n)))
                    break
        if not found or len({v for v, _ in found}) > 1:
            return None
        return sorted(found)[0]


# ----------------------------------------------------------------------------------------------------------------------
# extraction from one file (whole file, cached); windows are applied per requirement afterwards
# ----------------------------------------------------------------------------------------------------------------------
def _cand(kind: str, path: str, line: int, text: str, **kw: Any) -> Dict[str, Any]:
    d = {"kind": kind, "path": path, "line": line, "end": kw.pop("end", line), "text": text}
    d.update({k: v for k, v in kw.items() if v not in (None, [], {}, "")})
    return d


def _extract(rs: _Resolver, path: str) -> List[Dict[str, Any]]:
    if path in rs._extract:
        return rs._extract[path]
    lines = rs.lines(path)
    out: List[Dict[str, Any]] = []
    if lines and not path.startswith("lib/web/"):
        role = file_role(path)
        out += _messages(rs, path, lines, role)
        out += _settings(rs, path, lines, role)
        out += _urls(rs, path, lines, role)
        out += _numbers(rs, path, lines, role)
        if role == "template":
            out += _fields(rs, path, lines)
    rs._extract[path] = out
    return out


def _subtype(lines: List[str], n: int, role: str) -> str:
    if role in ("template", "js"):
        return "text"
    ctx = " ".join(lines[max(0, n - 3):n])
    fm = _FLASH.search(lines[n - 1]) or _FLASH.search(ctx)
    if fm:
        kind = fm.group(1).replace("Complex", "")
        return {"Error": "flash_error", "Exception": "flash_error", "Success": "flash_success", "Notice": "flash_notice",
                "Warning": "flash_warning"}.get(kind, "flash_notice")
    if _THROW.search(ctx + " " + lines[n - 1]):
        return "exception"
    return "text"


def _title_methods(lines: List[str]) -> set:
    """Methods whose result a block or controller sets as the page title (`getTitle()->set($this->m())`)."""
    out = set()
    for n, line in enumerate(lines, 1):
        if not re.search(r"getTitle\(\)\s*->\s*set\(|setPageTitle\(", line):
            continue
        out |= set(_THIS_CALL.findall(line))
        for var in re.findall(r"set\(\s*\$(\w+)", line):
            for k in range(max(1, n - 6), n):
                m = re.search(rf"\${var}\s*=\s*\$this->(\w+)\s*\(", lines[k - 1])
                if m:
                    out.add(m.group(1))
    return out


def _human_text(text: str) -> bool:
    """A literal that reads as text for a person (not a translation key, a CSS class or a code token)."""
    t = text.strip()
    if not re.search(r"[A-Za-z]{2}", t) or len(t) > 200 or re.search(r"[{};=<>$`\\]|\w\(|=>", t):
        return False
    if " " not in t:  # one word: only a capitalised word with final punctuation ('Required.')
        return re.fullmatch(r"[A-Z][a-z]+[.!?]", t) is not None
    return not re.fullmatch(r"[\w.:/-]+", t)


_COND_STOP = {"if", "not", "and", "the", "this", "block", "get", "has", "is", "are", "count", "items", "item", "status",
              "enabled", "config", "value", "data", "php", "then", "else", "elseif", "endif", "null", "true", "false",
              "field", "fields", "these", "your", "you", "please", "with", "for", "can", "will"}


def _cond_words(text: str) -> set:
    """Words of a condition or a text (camelCase split) for 'the condition is about what the text says'."""
    t = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text or "")
    return {w for w in re.findall(r"[a-z]{3,}", t.lower()) if w not in _COND_STOP}


_ERR_WORD = re.compile(r"error|invalid|fail|exception|warning", re.I)
_TERM_CHARS = r"[\w$>.\-:\[\]]"
_EMPTY_FUNC = re.compile(r"(?:empty|is_?empty|is_?blank|blank|is_?null|is_?none|nil)$", re.I)
_EMPTY_TERM = re.compile(r"(?:^|[.>:])(?:is_?)?(?:empty|blank|none|null|nil)$", re.I)
_ZERO_AFTER = re.compile(r"^[)\s]*(?:===?|<=?|\bis\b)\s*(?:0\b|false\b|null\b|none\b|nil\b)|^[)\s]*<\s*1\b", re.I)


def _toggles_before(prefix: str) -> int:
    """How many negations (`!`, `not`, `empty(`, `isNull(` ...) apply to the term that ends `prefix`, mod 2."""
    n, p = 0, prefix.rstrip()
    while True:
        if p.endswith("("):
            q = p[:-1].rstrip()
            m = _EMPTY_FUNC.search(q)
            if m and not re.search(r"[\w$]$", q[:m.start()]):
                n += 1
                q = q[:m.start()].rstrip()
            elif re.search(r"\w$", q):
                q = re.sub(r"[\w$>.\-:]*$", "", q).rstrip()  # another function: `count(`
            p = q
        elif p.endswith("!"):
            n, p = n + 1, p[:-1].rstrip()
        elif re.search(r"(?<![\w$])not$", p, re.I):
            n, p = n + 1, re.sub(r"not$", "", p, flags=re.I).rstrip()
        else:
            return n % 2


def _expression_error_polarity(expr: str) -> int:
    """+1 / -1 / 0 for a bare condition expression: an error word the expression holds (`hasError()`, `form.errors`,
    `errors.length`) is asserted (+1) or negated (-1: `!hasError()`, `not errors`, `empty($errors)`, `errors.length === 0`,
    `$errors|length == 0`); 0 when it names no error word. Any asserted occurrence wins."""
    seen = False
    for m in _ERR_WORD.finditer(expr):
        seen = True
        start = m.start()
        run = re.search(rf"{_TERM_CHARS}*$", expr[:start])
        prefix = expr[:run.start()] if run else expr[:start]
        neg = _toggles_before(prefix)
        tail = re.match(rf"{_TERM_CHARS}*", expr[m.end():])
        end = m.end() + (tail.end() if tail else 0)
        term = (run.group(0) if run else "") + expr[start:end]
        if _EMPTY_TERM.search(term):
            neg ^= 1
        rest = expr[end:]
        rest = re.sub(r"^\s*\(\s*\)", "", rest)  # a call's `()`
        rest = re.sub(r"^\s*\|\s*(?:length|count|size)\b", "", rest)  # `errors|length`
        if re.match(r"^\s*\?", rest) and _EMPTY_TERM.search(term):
            rest = rest[1:]
        if _ZERO_AFTER.search(rest) or re.match(r"^\s*\.(?:empty|blank|nil)\?", rest, re.I) \
                or re.match(r"^\s*\.length\s*(?:===?|<=?)\s*0\b", rest):
            neg ^= 1
        if not neg:
            return 1
    return -1 if seen else 0


def condition_error_polarity(c: str) -> int:
    """Whether a template condition (`if X`, `not (if X)`, `unless X`, `ifnot X`, `empty X`, `error X`,
    `elseif X (after if Y)`, a bare PHP / Twig / Jinja / Vue / JSX / Knockout expression) holds when an error exists
    (+1), holds when it does NOT (-1: the else branch of an error condition, `unless form.errors`, `!hasError()`), or
    names no error at all (0). Text under a -1 condition is the no-error state, never an error message."""
    c = (c or "").strip()
    m = re.match(r"not\s*\((.*)\)$", c, re.S)
    if m:
        return -condition_error_polarity(m.group(1))
    m = re.match(r"elseif\s+(.*?)\s*\(after\s+(.*)\)$", c, re.S)
    if m:
        return condition_error_polarity("if " + m.group(1)) or -condition_error_polarity(m.group(2))
    m = re.match(r"(unless|ifnot|if\s+not)\b\s*(.*)$", c, re.S)
    if m:
        return -condition_error_polarity(m.group(2))
    if re.match(r"error\b", c):  # blade @error('field')
        return 1
    m = re.match(r"empty\s+(.*)$", c, re.S)  # the empty branch of a loop
    if m:
        return -1 if _ERR_WORD.search(m.group(1)) else 0
    c = re.sub(r"^(?:if|elif|elsif|else\s*if|while|case|when|visible|show)\b\s*", "", c)
    return _expression_error_polarity(c)


def _error_condition(conds: Sequence[str]) -> bool:
    """A condition that guards an error or an empty state: names an error (not the branch where there is none), or
    negates a data / count check."""
    for c in conds or []:
        pol = condition_error_polarity(c)
        if pol == 1:
            return True
        if pol == -1:
            continue  # the no-error branch of an error condition
        c = _NOT_EMPTY.sub("nonempty(", c)
        if _ERROR_CONDITION.search(c):
            return True
        negated = c.startswith(("not (", "unless", "ifnot", "empty")) or re.search(r"!\s*[\w$(]|\bnot\s+\w", c)
        if negated and _DATA_CONDITION.search(c):
            return True
        if re.search(r"(?:===?|<=?)\s*0\b|<\s*1\b|\.length\s*===?\s*0|\bis\s+None\b|\bnil\?|\bempty\?|blank\?", c):
            return True
    return False


def _line_conditions(rs: _Resolver, path: str, n: int, col: int = -1) -> List[str]:
    """Template conditions around line `n` (PHP alternative syntax / braces, and the generic block syntaxes of
    `generic_conditions_at`); cached per file and line."""
    key = (path, n, col)
    cache = rs._conds
    if key not in cache:
        cache[key] = _conditions_for(rs, path, n, col)
    return cache[key]


def _conditions_for(rs: _Resolver, path: str, n: int, col: int = -1) -> List[str]:
    from src.qa_gen.agentic.ui_scan import conditions_at_line

    if not path.lower().endswith(MARKUP_EXT) and file_role(path) != "js":
        return []
    lines = rs.lines(path)
    if not lines or n < 1 or n > len(lines):
        return []
    raw = "\n".join(lines) + "\n"
    out = conditions_at_line(raw, n) if path.lower().endswith((".phtml", ".php")) else []
    starts = rs._line_starts.get(path)
    if starts is None:
        starts = rs._line_starts[path] = [0] + [m.end() for m in re.finditer(r"\n", raw)]
    line = lines[n - 1]
    pos = starts[n - 1] + (col if 0 <= col < len(line) else len(line) - len(line.lstrip()))
    events = rs._events.get(path)
    if events is None:
        events = rs._events[path] = generic_condition_events(raw, path)
    i = bisect.bisect_right([e[0] for e in events], pos) - 1
    for c in events[max(i, 0)][1]:
        if c not in out and not c.startswith("loop"):
            out.append(c)
    return out


# ---- generic template conditions (Jinja / Twig / Django / Liquid / Nunjucks, Handlebars / Mustache, Svelte, ERB / EJS,
#      Blade, Knockout comments, element attributes v-if / v-show / *ngIf / ng-if / x-show / Knockout `if=` `ifnot=`
#      `visible=` / data-bind if, JSX `cond &&` and
#      `cond ? a : b`): (offset, stack of enclosing conditions) events in offset order
_BLOCK_TOKENS = re.compile(
    r"\{%-?\s*(if|elif|elsif|else|endif|unless|endunless|for|empty|endfor|case|endcase)\b(.*?)-?%\}"  # jinja/twig/liquid
    r"|\{\{\s*([#^/])\s*(if|unless|each|with)?\s*([^}]*)\}\}|\{\{\s*(else)(?:\s+if\s+([^}]*))?\s*\}\}"  # handlebars
    r"|\{([#:/])(if|else|each|await)\b([^}]*)\}"  # svelte
    r"|<%-?\s*(if|unless|elsif|else|end|for|while)\b(.*?)-?%>|<%-?\s*\}\s*(else)?\s*(if\s*\((.*?)\))?\s*\{?\s*-?%>"  # erb/ejs
    r"|<%-?\s*[^%]*\bdo\b[^%]*%>"  # erb blocks (`items.each do |x|`)
    r"|@(if|elseif|else|endif|unless|endunless|isset|endisset|empty|endempty|error|enderror|forelse|endforelse|foreach|"
    r"endforeach|for|endfor)\b(\s*\((?:[^()]|\([^()]*\))*\))?"  # blade
    r"|<!--\s*(/?)ko\b\s*([^>]*?)\s*-->",  # knockout
    re.S)
_TAG_BODY = r"""(?:[^<>"']|"[^"]*"|'[^']*')"""
_ATTR_COND = re.compile(rf"""<([A-Za-z][\w.-]*)\b{_TAG_BODY}*?\s(v-if|v-else-if|v-else|v-show|\*ngIf|ng-if|ng-show|ng-hide|"""
                        rf"""x-show|x-if|data-bind|ifnot|if|visible)(?![\w-])(?:\s*=\s*(["'])(.*?)\3)?{_TAG_BODY}*>""", re.S)
# attribute bindings that hold the element when the expression is false
_NEGATED_ATTRS = {"ifnot", "ng-hide"}


def generic_condition_events(raw: str, path: str = "") -> List[Tuple[int, Tuple[str, ...]]]:
    """Template branches of the common non-PHP template syntaxes, as (offset, enclosing conditions) events. A branch
    reads `if X`, `not (if X)` (else of X), `unless X`, `empty X` (the empty branch of a loop over X) or `error X`."""
    events: List[Tuple[int, Tuple[str, ...]]] = [(0, ())]
    stack: List[str] = []
    ranges: List[Tuple[int, int, str]] = []  # element / expression scoped conditions: (start, end, condition)

    def push(c: str, pos: int) -> None:
        stack.append(c)
        events.append((pos, tuple(stack)))

    def pop(pos: int) -> None:
        if stack:
            stack.pop()
        events.append((pos, tuple(stack)))

    def other(pos: int) -> None:  # else / elif: the branch after the previous one
        if stack:
            top = stack[-1]
            if top.startswith("loop "):
                stack[-1] = "empty " + top[5:]
            elif not top.startswith("not ("):
                stack[-1] = f"not ({top})"
        events.append((pos, tuple(stack)))

    for m in _BLOCK_TOKENS.finditer(raw):
        g = m.groups()
        end = m.end()
        if g[0]:  # jinja / twig / liquid
            kw, arg = g[0], (g[1] or "").strip()
            if kw in ("if", "unless", "case"):
                push(f"{'unless' if kw == 'unless' else 'if'} {arg}", end)
            elif kw == "for":
                push(f"loop {arg}", end)
            elif kw in ("elif", "elsif", "else", "empty"):
                other(end)
            else:
                pop(end)
        elif g[2]:  # handlebars block
            sign, kw, arg = g[2], g[3] or "", (g[4] or "").strip()
            if sign == "#":
                push(f"loop {arg}" if kw == "each" else f"{'unless' if kw == 'unless' else 'if'} {arg}", end)
            elif sign == "^":
                push(f"not (if {kw} {arg})".replace("  ", " "), end)
            else:
                pop(end)
        elif g[5]:  # handlebars else
            other(end)
        elif g[7]:  # svelte
            sign, kw, arg = g[7], g[8], (g[9] or "").strip()
            if sign == "#":
                push(f"loop {arg}" if kw == "each" else f"if {arg}", end)
            elif sign == ":":
                other(end)
            else:
                pop(end)
        elif g[10]:  # erb / ejs keyword
            kw, arg = g[10], (g[11] or "").strip()
            if kw in ("if", "unless"):
                push(f"{kw} {arg.strip('(){ ')}", end)
            elif kw in ("for", "while"):
                push(f"loop {arg}", end)
            elif kw in ("elsif", "else"):
                other(end)
            else:
                pop(end)
        elif g[12] or g[13] or m.group(0).lstrip("<%- ").startswith("}"):  # ejs `} else {` / `}`
            if g[12] or g[13]:
                other(end)
            else:
                pop(end)
        elif m.group(0).startswith("<%"):  # erb `do` block
            push("loop do", end)
        elif g[15]:  # blade
            kw, arg = g[15], (g[16] or "").strip()[1:-1].strip() if g[16] else ""
            if kw in ("if", "unless", "isset", "error"):
                push(f"{kw if kw in ('unless', 'error') else 'if'} {arg}".strip(), end)
            elif kw == "empty" and arg:
                push(f"empty {arg}", end)
            elif kw in ("forelse", "foreach", "for"):
                push(f"loop {arg}", end)
            elif kw in ("elseif", "else", "empty"):
                other(end)
            else:
                pop(end)
        elif g[17] is not None and m.group(0).startswith("<!--"):  # knockout
            if g[17]:
                pop(end)
            else:
                body = (g[18] or "").strip()
                if body.startswith(("if:", "ifnot:", "visible:")):
                    kw, _, arg = body.partition(":")
                    push(f"not (if {arg.strip()})" if kw == "ifnot" else f"if {arg.strip()}", end)
                else:
                    push("loop ko", end)
    # element attributes: the condition holds inside the element
    for m in _ATTR_COND.finditer(raw):
        tag, attr, val = m.group(1), m.group(2), (m.group(4) or "").strip()
        if attr == "data-bind":
            bm = re.search(r"\b(if|ifnot|visible)\s*:\s*([^,]+)", val)
            if not bm:
                continue
            cond = f"not (if {bm.group(2).strip()})" if bm.group(1) == "ifnot" else f"if {bm.group(2).strip()}"
        elif attr == "v-else":
            prev = next((r[2] for r in reversed(ranges) if r[1] <= m.start()), "")
            cond = f"not ({prev})" if prev else "else"
        elif not val:
            continue
        elif attr in _NEGATED_ATTRS:
            cond = f"not (if {val})"
        else:
            cond = f"if {val}"
        close = _element_end(raw, m.end(), tag)
        ranges.append((m.start(), close, cond))
    # JSX: `{cond && <el>...}` and `{cond ? <a/> : <b/>}`
    if path.lower().endswith((".jsx", ".tsx", ".js", ".ts", ".vue", ".svelte")):
        ranges += _jsx_ranges(raw)
    if not ranges:
        return events
    # merge the scoped ranges into the block events
    points = sorted({e[0] for e in events} | {r[0] for r in ranges} | {r[1] for r in ranges})
    offsets = [e[0] for e in events]
    merged: List[Tuple[int, Tuple[str, ...]]] = []
    for p in points:
        base = events[bisect.bisect_right(offsets, p) - 1][1]
        extra = tuple(r[2] for r in sorted(ranges) if r[0] <= p < r[1])
        merged.append((p, base + extra))
    return merged


def _element_end(raw: str, pos: int, tag: str) -> int:
    """Offset of the close tag of the element opened just before `pos` (nested same tags balanced)."""
    if raw[max(0, pos - 2):pos].endswith("/>"):
        return pos
    depth = 1
    for m in re.finditer(rf"<(/?){re.escape(tag)}\b[^>]*?(/?)>", raw[pos:pos + 20000], re.I):
        if m.group(1):
            depth -= 1
            if depth == 0:
                return pos + m.end()
        elif not m.group(2):
            depth += 1
    return min(len(raw), pos + 2000)


def _jsx_ranges(raw: str) -> List[Tuple[int, int, str]]:
    out: List[Tuple[int, int, str]] = []
    for m in re.finditer(r"\{\s*([^{}<>]{1,160}?)\s*(&&|\?)\s*\(?\s*<[A-Za-z]", raw):
        start = m.start()
        depth, end = 0, None
        for j in range(start, min(len(raw), start + 20000)):
            if raw[j] == "{":
                depth += 1
            elif raw[j] == "}":
                depth -= 1
                if depth == 0:
                    end = j
                    break
        if end is None:
            continue
        cond = re.sub(r"\s+", " ", m.group(1)).strip()
        if m.group(2) == "&&":
            out.append((m.end(), end, f"if {cond}"))
            continue
        # ternary: the then-branch up to the top-level ':' that is outside tags and nested braces
        colon, d, in_tag = None, 0, False
        for j in range(m.end() - 1, end):
            ch = raw[j]
            if ch == "<":
                in_tag = True
            elif ch == ">":
                in_tag = False
            elif ch in "({[":
                d += 1
            elif ch in ")}]":
                d -= 1
            elif ch == ":" and d <= 0 and not in_tag:
                colon = j
                break
        if colon is None:
            out.append((m.end(), end, f"if {cond}"))
        else:
            out.append((m.end(), colon, f"if {cond}"))
            out.append((colon, end, f"not (if {cond})"))
    return out


def _template_texts(rs: _Resolver, path: str, lines: List[str]) -> List[Dict[str, Any]]:
    """Plain element text of a markup template (no i18n call) shown for an error or an empty state: under an error /
    empty condition, or error-like text under any condition, or text inside an error / alert element."""
    raw = "\n".join(lines) + "\n"
    masked = raw
    for rx in (r"<script\b.*?</script\s*>", r"<style\b.*?</style\s*>", r"<!--.*?-->", r"<\?.*?\?>", r"<%.*?%>",
               r"\{\{.*?\}\}", r"\{%.*?%\}", r"\{#.*?#\}", r"\{[#:/@][^{}]*\}", r"@\w+\s*\((?:[^()]|\([^()]*\))*\)",
               r"@(?:else|endif|endunless|endisset|endempty|enderror|endforelse|endforeach|endfor)\b",
               r"\{[^{}<>]*\}"):
        masked = re.sub(rx, lambda mm: re.sub(r"[^\n]", "\x00", mm.group(0)), masked, flags=re.S)
    out: List[Dict[str, Any]] = []
    starts = [0] + [m.end() for m in re.finditer(r"\n", raw)]
    for tm in re.finditer(r"(?:^|>)([^<>]+)", masked):
        node_start = tm.start(1)
        for seg in re.finditer(r"[^\n\x00]+", tm.group(1)):
            text = re.sub(r"\s+", " ", seg.group(0)).strip()
            if not text or not _human_text(text) or text.lower() in _GENERIC_TEXT:
                continue
            pos = node_start + seg.start() + (len(seg.group(0)) - len(seg.group(0).lstrip()))
            n = bisect.bisect_right(starts, pos) - 1 + 1
            col = pos - starts[n - 1]
            conds = _line_conditions(rs, path, n, col)
            parent = _parent_tag(masked, raw, node_start)
            err_el = bool(_ERROR_ELEMENT.search(parent))
            err_text = _EMPTY_OR_ERROR_TEXT.search(text) is not None or _ERROR_WORDS.search(text) is not None
            about = any(_cond_words(c) & _cond_words(text) for c in conds)
            if not (_error_condition(conds) or (err_text and about) or err_el):
                continue
            el = None
            pm = re.match(r"<([A-Za-z][\w-]*)", parent)
            cm = re.search(r"""\b(?:class|className)\s*=\s*["']([^"']*)["']""", parent)
            if pm and err_el:
                classes = [k for k in (cm.group(1).split() if cm else []) if re.fullmatch(r"[A-Za-z_][\w-]*", k)]
                el = pm.group(1).lower() + "".join("." + k for k in classes[:3])
            out.append(_cand("message", path, n, text, subtype="text", element=el,
                             note="element text of the template (no i18n call)"))
    return out


def _parent_tag(masked: str, raw: str, pos: int) -> str:
    """The nearest opening tag before `pos` (closing tags skipped): the element a text node sits in."""
    i = pos
    for _ in range(20):
        i = masked.rfind("<", 0, i)
        if i < 0:
            return ""
        if masked[i + 1:i + 2] not in ("/", "!", "\x00"):
            end = masked.find(">", i)
            return raw[i:end + 1 if end >= 0 else pos]
    return ""


def _generic_literals(line: str, role: str) -> List[Tuple[int, int, str, str, Optional[str]]]:
    """(start, end, literal, source, subtype) of the framework-neutral message forms on one line: i18n calls, template
    i18n filters / tags, literals passed to a message / error function, literals under an error / message key."""
    out: List[Tuple[int, int, str, str, Optional[str]]] = []
    for rx in (_GEN_TRANSL, _FILTER_TRANSL, _TAG_TRANSL):
        for m in rx.finditer(line):
            lit = _norm_literal(m.group(2))
            if _human_text(lit):
                out.append((m.start(), m.end(), lit, "i18n", None))
    if role in ("config", "layout"):
        return out
    for m in _CALL.finditer(line):
        kw, chain, name = (m.group(1) or "").strip(), m.group(2) or "", m.group(3)
        if not _MSG_NAME.search(name) or _MSG_NAME_SKIP.search(name) or _LOG_RECEIVER.search(chain):
            continue
        if (kw or re.search(r"(Error|Exception)$", name)) and not re.search(r"validation", name, re.I):
            continue  # a thrown error / exception is internal unless it is a validation error
        close = _close_paren(line, m.end() - 1)
        args = line[m.end():close if close is not None else len(line)]
        call = " ".join([name, chain] + [x[1] for x in re.findall(_STR, args)])
        for lm in re.finditer(_STR, args):
            lit = _norm_literal(lm.group(2))
            if _human_text(lit):
                sub = ("error_call" if _ERROR_WORDS.search(call) or re.search(r"validation", name, re.I) else
                       "flash_success" if re.search(r"success", call, re.I) or _SUCCESS_TEXT.search(lit) else
                       "flash_warning" if re.search(r"warn", call, re.I) else "message_call")
                out.append((m.end() + lm.start(), m.end() + lm.end(), lit, "call", sub))
                break
    for m in _MSG_KEY.finditer(line):
        lit = _norm_literal(m.group("s"))
        if _human_text(lit):
            out.append((m.start(), m.end(), lit, "key", "error_call" if _ERROR_WORDS.search(m.group(1)) else
                        "flash_success" if _SUCCESS_TEXT.search(lit) else "message_call"))
    return sorted(out)


def _close_paren(text: str, i: int) -> Optional[int]:
    """Index of the `)` that closes the `(` at `i` (string literals skipped), or None on this line."""
    depth, quote = 0, None
    j = i
    while j < len(text):
        ch = text[j]
        if quote:
            if ch == "\\":
                j += 2
                continue
            if ch == quote:
                quote = None
        elif ch in "'\"`":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return j
        j += 1
    return None


def _top_level_args(text: str) -> List[str]:
    """`, a, f(b, c), d)` -> ['a', 'f(b, c)', 'd']: the arguments after a literal up to the call's closing paren."""
    args: List[str] = []
    depth, quote, cur = 0, None, ""
    j = 0
    while j < len(text):
        ch = text[j]
        if quote:
            cur += ch
            if ch == "\\" and j + 1 < len(text):
                cur += text[j + 1]
                j += 2
                continue
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
            cur += ch
        elif ch in "([{":
            depth += 1
            cur += ch
        elif ch in ")]}":
            if depth == 0:
                args.append(cur)
                break
            depth -= 1
            cur += ch
        elif ch == "," and depth == 0:
            args.append(cur)
            cur = ""
        else:
            cur += ch
        j += 1
    else:
        args.append(cur)
    args = [a.strip() for a in args]
    return args[1:] if args and args[0] == "" else args


def _messages(rs: _Resolver, path: str, lines: List[str], role: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    titles = _title_methods(lines) if role in ("block", "controller", "other") else set()
    tvars = rs.template_vars(path) if role == "template" else {}
    hidden = _commented_out(lines) if path.lower().endswith(MARKUP_EXT) else []
    for n, line in enumerate(lines, 1):
        seen = set()
        found = [(m.start(), m.end(), _norm_literal(m.group(2)), "magento", None)
                 for m in list(_TRANSL.finditer(line)) + list(_KO_I18N.finditer(line))]
        found += [g for g in _generic_literals(line, role) if not any(f[0] <= g[0] < f[1] for f in found)]
        for start, end, text, source, sub in found:
            if text in seen or not re.search(r"[A-Za-z]", re.sub(r"%\d+|%s", "", text)):
                continue
            if hidden and any((n, start) >= h0 and (n, start) < h1 for h0, h1 in hidden):
                continue  # inside commented-out markup: never rendered
            seen.add(text)
            kind = "message"
            if source in ("magento", "i18n") and role in ("template", "js"):
                short = len(text.split()) <= 4 and not re.search(r"[.!?:]$", text) and "%" not in text
                if _ATTR_CONTEXT.search(line[:start]):
                    kind = "label"
                elif short and not _short_message(rs, path, n, start, text):
                    kind = "label"
            elif source in ("magento", "i18n") and (re.search(r"getTitle\(\)\s*->\s*set\(|setPageTitle\(", line)
                                                    or _enclosing_function(lines, n) in titles):
                kind = "title"
            c = _cand(kind, path, n, text, subtype=sub or _subtype(lines, n, role))
            if _placeholders_in(text):
                _bind_placeholder(rs, c, line[end:], tvars)
            out.append(c)
        if role in ("controller", "block", "other") and _FLASH.search(line) and not _TRANSL.search(line):
            out += _dynamic_flash(rs, path, lines, n)
    if path.lower().endswith(MARKUP_EXT):
        known = {(c["line"], c["text"]) for c in out}
        out += [c for c in _template_texts(rs, path, lines) if (c["line"], c["text"]) not in known]
    return out


def _commented_out(lines: List[str]) -> List[Tuple[Tuple[int, int], Tuple[int, int]]]:
    """((line, col) start, (line, col) end) of the HTML comments of a template that hide markup (Knockout's
    `<!-- ko ... -->` comments are live bindings, not hidden markup)."""
    raw = "\n".join(lines)
    starts = [0] + [m.end() for m in re.finditer(r"\n", raw)]

    def at(pos: int) -> Tuple[int, int]:
        n = bisect.bisect_right(starts, pos)
        return n, pos - starts[n - 1]

    return [(at(m.start()), at(m.end())) for m in re.finditer(r"<!--(?!\s*/?ko\b)(?!\s*\[if).*?-->", raw, re.S)]


def _short_message(rs: _Resolver, path: str, n: int, col: int, text: str) -> bool:
    """A short translated text that still is a message: it reads as an empty state / error, or it sits under an
    error / empty condition (`No files found`, a KO `ifnot: items().length` branch)."""
    if _EMPTY_OR_ERROR_TEXT.search(text):
        return True
    return _error_condition(_line_conditions(rs, path, n, col))


_GETTER_ARG = re.compile(r"\$(\w+)(?:\s*->\s*\w+(?:\([^()]*\))?)*?\s*->\s*(get\w+)\s*\(\s*\)")


def _bind_placeholder(rs: _Resolver, c: Dict[str, Any], rest: str, tvars: Dict[str, str]) -> None:
    """`__('... %1 ... %2', $x->getMin(), $x->getMax())`: placeholder %n is bound to argument n when that argument is a
    single zero-argument getter; each bound getter is resolved to its config setting and default (one hop)."""
    if not re.match(r"\s*,", rest):
        return
    args = _top_level_args(rest[rest.index(",") + 1:])
    order: List[str] = []
    for p in _placeholders_in(c["text"]):
        if p not in order:
            order.append(p)
    bound: Dict[str, str] = {}
    notes: List[str] = []
    settings: List[Dict[str, Any]] = []
    plain = [p for p in order if p in ("%s", "%d")]
    for p in order:
        idx = int(p[1:]) - 1 if p[1:].isdigit() else plain.index(p) if p in plain else -1
        if not (0 <= idx < len(args)):
            continue
        m = _GETTER_ARG.fullmatch(args[idx])
        if not m:
            continue
        classes = [tvars[m.group(1)]] if m.group(1) in tvars else []
        info = rs.method_setting(m.group(2), classes)
        if not info:
            notes.append(f"{p} is {m.group(2)}() (not resolved to a setting)")
            continue
        leaf = info["setting"].rsplit("/", 1)[-1]
        dflt = f", default {info['default']}" if info["default"] is not None else ", no default"
        bound[p] = f"{leaf} (setting {info['setting']}{dflt})"
        settings.append(info)
    if notes:
        c["note"] = "; ".join(notes)
    if bound:
        c["placeholders"] = bound
    if len(settings) == 1:  # one setting behind the message: it is the message's limit
        info = settings[0]
        c.update(setting_path=info["setting"], default=info["default"], default_cite=info["default_cite"])


def _dynamic_flash(rs: _Resolver, path: str, lines: List[str], n: int) -> List[Dict[str, Any]]:
    """`addSuccessMessage($message)` with `$message = $this->getSuccessMessage()`: the literals that method returns."""
    vm = re.search(r"->add\w*\(\s*\$(\w+)\s*\)", lines[n - 1])
    if not vm:
        return []
    method = None
    for k in range(n - 1, max(0, n - 12), -1):
        am = re.search(rf"\${vm.group(1)}\s*=\s*\$this->(\w+)\s*\(", lines[k - 1])
        if am:
            method = am.group(1)
            break
    span = _functions(lines).get(method or "")
    if not span:
        return []
    sub = _subtype(lines, n, "controller")
    out = []
    for j in range(span[0], span[1] + 1):
        for mm in _TRANSL.finditer(lines[j - 1]):
            out.append(_cand("message", path, j, _norm_literal(mm.group(2)), subtype=sub,
                             note=f"flash message built by {method}() for {rs.cite(path, n)}", flash_line=n))
    return out


def _settings(rs: _Resolver, path: str, lines: List[str], role: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    consts = rs.consts(path) if role != "template" else {}
    tvars = rs.template_vars(path) if role == "template" else {}
    _, by_line = _config_table(rs.key) if rs.repo.repo_dir is not None else ({}, {})
    xml_lines = by_line.get(path, {})
    for n, line in enumerate(lines, 1):
        reads: List[Tuple[str, str]] = [(m.group(2), m.group(2)) for m in _CFG_CALL.finditer(line)]
        for m in _CFG_CONST.finditer(line):
            raw = consts.get(m.group(2)) if m.group(1) in ("self", "static") else None
            if raw is None:
                cv = rs.const_value(path, m.group(1), m.group(2))
                raw = cv[0] if cv else None
            if raw:
                reads.append((m.group(2), raw))
        if role == "layout":
            reads += [(m.group(1), m.group(1)) for m in _IFCONFIG.finditer(line)]
        for literal, raw in reads:
            setting, default, dcite, ambiguous = rs.setting(raw, path)
            note = None
            if ambiguous:
                note = "config path matches several modules' settings"
            elif default is None:
                note = "no default in any config.xml: off/empty unless set in the admin"
            out.append(_cand("setting", path, n, literal, subtype="read", setting_path=setting, default=default,
                             default_cite=dcite, note=note))
        if role == "template" and re.search(r"href|onclick|action|location", line):
            for mm in re.finditer(r"\$(\w+)->(get\w*Url)\s*\(\s*\)", line):
                info = rs.method_setting(mm.group(2), [tvars[mm.group(1)]] if mm.group(1) in tvars else [])
                if info:
                    out.append(_cand("setting", path, n, mm.group(2), subtype="url_from_setting",
                                     setting_path=info["setting"], default=info["default"],
                                     default_cite=info["default_cite"],
                                     note="URL built from an admin setting: assert the parameter change, or name the "
                                          "setting as a precondition; never the default as a literal"))
        if n in xml_lines:
            setting = xml_lines[n]
            val = re.sub(r"<[^>]+>", "", line).strip()
            leaf = setting.rsplit("/", 1)[-1]
            numeric = re.fullmatch(r"-?\d+(?:\.\d+)?", val) is not None
            kind = "limit" if numeric and _is_limit_name(leaf) else "setting"
            out.append(_cand(kind, path, n, leaf, value=_num(val) if numeric else val, subtype="config_xml",
                             setting_path=setting, default=val, default_cite=rs.cite(path, n)))
    return out


def _is_limit_name(name: str) -> bool:
    """`min_text_length`, `maxLength`, `list_limit` are limits; `show_item_count` is an on/off flag."""
    tokens = [t.lower() for t in re.findall(r"[A-Za-z][a-z0-9]*", name.replace("_", " "))]
    return bool(tokens) and tokens[0] not in _FLAG_WORDS and any(t in _LIMIT_TOKENS for t in tokens)


def _num(v: Any) -> Any:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return v
    return int(f) if f.is_integer() else f


def _urls(rs: _Resolver, path: str, lines: List[str], role: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for n, line in enumerate(lines, 1):
        if role in ("template", "block", "controller", "other") and _LINKISH.search(line):
            for m in _QPARAM.finditer(line):
                out.append(_cand("url_param", path, n, f"{m.group(1)}=", param=m.group(1), subtype="link",
                                 note="the link adds this parameter to the URL"))
        if role != "template":
            fm = _FILTER.search(line)
            if fm:
                c = _filter(lines, n, fm)
                if c:
                    out.append(_cand("url_param", path, n, f"{c[0]}=", param=c[0], match=c[1], subtype="filter",
                                     note=f"the list is filtered on `{fm.group(2)}` ({c[1].replace('_', ' ')} the "
                                          f"`{c[0]}` request value)"))
        if role == "controller":
            for m in _REDIRECT.finditer(line):
                out.append(_cand("redirect", path, n, m.group(2), note="redirect target route"))
    return out


def _filter(lines: List[str], n: int, fm: "re.Match[str]") -> Optional[Tuple[str, str]]:
    """(request parameter, match) of a collection filter on a request value; None for filters on constants."""
    expr = fm.group(3)
    pm = _REQ_PARAM.search(expr)
    param = next((g for g in pm.groups() if g), None) if pm else None
    if param is None:
        vm = re.search(r"\$(\w+)", expr)
        for k in range(n - 1, max(0, n - 12), -1):
            if vm and re.search(rf"\${vm.group(1)}\s*=", lines[k - 1]):
                pm = _REQ_PARAM.search(lines[k - 1])
                param = next((g for g in pm.groups() if g), None) if pm else None
                break
    if param is None:
        return None
    pct = r"""['"]%['"]"""
    if re.search(r"""['"]like['"]""", expr):
        before = re.search(pct + r"\s*\.", expr) is not None
        after = re.search(r"\.\s*" + pct, expr) is not None
        match = "contains" if before and after else "starts_with" if after else "ends_with" if before else "like"
    elif re.search(r"""['"]in['"]""", expr):
        match = "in"
    else:
        match = "equals"
    return param, match


def _numbers(rs: _Resolver, path: str, lines: List[str], role: str) -> List[Dict[str, Any]]:
    """Numeric options: JS component defaults (`minTextLength: 2`), x-magento-init JSON in templates and layout items."""
    out: List[Dict[str, Any]] = []
    if role == "js":
        uses: Dict[str, List[int]] = {}
        for n, line in enumerate(lines, 1):
            for name in re.findall(r"\.(\w+)(?=\s*[<>])|[<>]=?\s*[\w.]*\.(\w+)", line):
                for x in name:
                    if x:
                        uses.setdefault(x, []).append(n)
        for a, b in _js_option_blocks(lines):
            for n in range(a, b + 1):
                for m in _JS_NUM.finditer(lines[n - 1]):
                    if _is_limit_name(m.group(1)):
                        rule = [rs.cite(path, k) for k in uses.get(m.group(1), [])[:2]]
                        out.append(_cand("js_const", path, n, m.group(1), value=_num(m.group(2)), rule_refs=rule,
                                         note="JS option default" + (f"; compared at {', '.join(rule)}" if rule else "")))
    elif role == "template":
        for n, line in enumerate(lines, 1):
            if re.search(r"x-magento-init|data-mage-init|\"component\"|jsLayout", "\n".join(lines[max(0, n - 15):n])):
                for m in _JS_NUM.finditer(line):
                    if _is_limit_name(m.group(1)) and not re.search(r"\b(min|max)length\s*=", line):
                        out.append(_cand("js_const", path, n, m.group(1), value=_num(m.group(2)),
                                         note="JS component option set in the template"))
    elif role == "layout":
        for n, line in enumerate(lines, 1):
            for m in _LAYOUT_NUM.finditer(line):
                if _is_limit_name(m.group(1)):
                    out.append(_cand("js_const", path, n, m.group(1), value=_num(m.group(2)),
                                     note="JS component option set in layout XML"))
    return out


def _js_option_blocks(lines: List[str]) -> List[Tuple[int, int]]:
    """Line ranges of `defaults: {...}` / `options: {...}` objects of a JS component or widget."""
    out = []
    for n, line in enumerate(lines, 1):
        if re.search(r"\b(defaults|options)\s*:\s*\{", line):
            depth = 0
            for k in range(n - 1, min(len(lines), n + 120)):
                depth += lines[k].count("{") - lines[k].count("}")
                if depth <= 0:
                    out.append((n, k + 1))
                    break
    return out


# ---- form fields (own tag pass: multi-line tags, PHP inside attributes, attribute lines)
def _tags(rs: _Resolver, path: str, lines: List[str]) -> List[Dict[str, Any]]:
    """Form, input, select and textarea tags: attributes, constraints, own lines and form membership."""
    if path in rs._tags:
        return rs._tags[path]
    from src.ingestion.ui_selector_extractor import TAG_OPEN, _constraints, _read_tag, normalise_template, parse_attrs

    raw = "\n".join(lines) + "\n"
    text = _FIXED_TRANSLATED.sub(lambda m: m.group(2) + "\n" * m.group(0).count("\n"), raw)
    norm = normalise_template(text, ".html" if path.endswith(".html") else ".phtml")
    out: List[Dict[str, Any]] = []
    forms: List[Dict[str, Any]] = []
    for tm in TAG_OPEN.finditer(norm):
        name = tm.group(2).lower()
        if tm.group(1):
            if name == "form" and forms and forms[-1].get("close") is None:
                forms[-1]["close"] = norm.count("\n", 0, tm.start()) + 1
            continue
        if name not in ("form", "input", "select", "textarea", "button"):
            continue
        t = _read_tag(norm, tm.end())
        if not t:
            continue
        attrs, spreads = parse_attrs(t[0])
        line = norm.count("\n", 0, tm.start()) + 1
        end = norm.count("\n", 0, t[1]) + 1
        tag = {"tag": name, "line": line, "end": end, "attrs": attrs, "raw": "\n".join(lines[line - 1:end])}
        if name == "form":
            tag["method"] = (attrs.get("method") or "get").strip().upper()
            forms.append(tag)
        else:
            tag["constraints"] = _constraints(name, attrs, spreads)
            open_forms = [f for f in forms if f.get("close") is None]
            tag["form"] = open_forms[-1] if open_forms else None
        out.append(tag)
    rs._tags[path] = out
    return out


def _attr_line(lines: List[str], a: int, b: int, attr: str) -> int:
    for k in range(a, b + 1):
        if re.search(rf"""(?<![\w-]){re.escape(attr)}\s*=""", lines[k - 1], re.I):
            return k
    return a


def _fields(rs: _Resolver, path: str, lines: List[str]) -> List[Dict[str, Any]]:
    from src.qa_gen.agentic.form_rules import lookup_rules

    out: List[Dict[str, Any]] = []
    tvars = rs.template_vars(path)
    for tag in _tags(rs, path, lines):
        if tag["tag"] in ("form", "button"):
            continue
        attrs, c, a, b = tag["attrs"], tag.get("constraints") or {}, tag["line"], tag["end"]
        if (attrs.get("type") or "").lower() in ("hidden", "submit", "button", "reset", "image"):
            continue
        name = attrs.get("name") if attrs.get("name") and "{{" not in attrs["name"] else None
        name_line = _attr_line(lines, a, b, "name")
        name_cite = None
        if not name:
            dyn = re.search(r"""\bname""" + _COMPUTED_ATTR.pattern, tag["raw"])
            const = rs.method_constant(dyn.group(2), [tvars[dyn.group(1)]] if dyn.group(1) in tvars else []) if dyn else None
            if const:
                name, name_cite = const
        label = attrs.get("id") or name or tag["tag"]
        form = tag.get("form")
        if name and form and form.get("method") == "GET":
            fa = form["line"]
            note = f"GET form{' #' + form['attrs']['id'] if form['attrs'].get('id') else ''} puts the field in the URL"
            if name_cite:
                note += f"; the form is at {rs.cite(path, fa, max(fa, name_line))}"
                # the name is written only in the constant: cite that line, so the literal is on the cited line
                pc = parse_citation(name_cite)
                out.append(_cand("url_param", pc.key, pc.start, f"{name}=", param=name, subtype="form_get", note=note,
                                 also=[rs.cite(path, fa, max(fa, name_line))], field_line=a, field_path=path))
            else:
                out.append(_cand("url_param", path, fa, f"{name}=", end=max(fa, name_line), param=name,
                                 subtype="form_get", note=note, field_line=a))
        rules = sorted(set((c.get("validators") or {}).keys()) | ({"required"} if c.get("required") else set()))
        if rules and rs.repo.repo_dir is not None:
            for e in lookup_rules(rs.repo, rules, rs.commit):
                if e.get("message_citation") and e.get("message"):
                    also = [rs.cite(path, a, b)] + ([e["definition"]] if e.get("definition") else [])
                    pc = parse_citation(e["message_citation"])
                    out.append(_cand("validation", pc.key if pc else e["file"], pc.start if pc else 1, e["message"],
                                     value=e["rule"], note=f"rule `{e['rule']}` on field `{label}` ({rs.cite(path, a, b)})",
                                     also=also, field_line=a, field_path=path))
        for key in ("minlength", "maxlength", "min", "max"):
            out += _constraint_limit(rs, path, lines, tag, key, label, tvars)
    return out


def _constraint_limit(rs: _Resolver, path: str, lines: List[str], tag: Dict[str, Any], key: str, label: str,
                      tvars: Dict[str, str]) -> List[Dict[str, Any]]:
    a, b, c = tag["line"], tag["end"], tag.get("constraints") or {}
    val = c.get(key)
    line = _attr_line(lines, a, b, key)
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return [_cand("limit", path, line, key, value=val, note=f"`{key}` of field `{label}`", field_line=a)]
    m = re.search(rf"""(?<![\w-]){key}""" + _COMPUTED_ATTR.pattern, tag["raw"])
    if not m and isinstance(val, dict) and val.get("computed"):
        m = re.search(r"\$(\w+)->(\w+)\(", str(val["computed"]))
    if not m:
        return []
    info = rs.method_setting(m.group(2), [tvars[m.group(1)]] if m.group(1) in tvars else [])
    if not info:
        return []
    return [_cand("limit", path, line, m.group(2), value=_num(info["default"]) if info["default"] is not None else None,
                  setting_path=info["setting"], default=info["default"], default_cite=info["default_cite"],
                  note=f"`{key}` of field `{label}` comes from admin setting {info['setting']}", field_line=a)]


# ----------------------------------------------------------------------------------------------------------------------
# windows per requirement
# ----------------------------------------------------------------------------------------------------------------------
Win = Tuple[str, int, int, bool]  # origin, first line, last line, inside a cited range


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _cites(codes: Iterable[str]) -> List[Tuple[str, int, int]]:
    out = []
    for c in codes or []:
        p = parse_citation(str(c).strip().strip("[]`"))
        if p and p.kind == "code" and p.key:
            out.append((p.key, p.start or 1, p.end or p.start or 1))
    return out


_ANCHOR_ATTR = re.compile(r"""(?<![\w-])[\w:@.-]+=(?:"[^"<>]{1,80}"|'[^'<>]{1,80}')""")


def _norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"\s*=\s*", "=", s)).strip()


def _anchors(line: str) -> set:
    """Content tokens of a template line that survive reformatting: the whole line, its static attributes
    (`name="email"`) and its quoted literals."""
    s = _norm_ws(line)
    out = set()
    if len(s) >= 8 and re.search(r"[A-Za-z]", s):
        out.add(s)
    for m in _ANCHOR_ATTR.finditer(s):
        if "<?" not in m.group(0) and "{{" not in m.group(0):
            out.add(m.group(0))
    for m in _TRANSL.finditer(line):
        out.add(m.group(1) + m.group(2) + m.group(1))
    return out


def _map_live(rs: _Resolver, path: str, a: int, b: int) -> Optional[Tuple[str, int, int]]:
    """A cited template range -> the same lines in the live theme's copy, or None when no line of the range can be found
    there. Every line of the range votes for the live lines holding its tokens (a rare token weighs more); the live
    range is the matched lines around the best voted one. Deterministic (ties: nearest the cited line, then first)."""
    live = rs.live_template(path)
    if live == path:
        return path, a, b
    key = (path, a, b)
    if key in rs._live:
        return rs._live[key]
    src, dst = rs.lines(path), rs.lines(live)
    norm = [_norm_ws(x) for x in dst]
    votes: Dict[int, float] = {}
    per_line: List[Dict[int, float]] = []  # each cited line's own votes
    for k in range(a, min(b, len(src)) + 1):
        mine: Dict[int, float] = {}
        for tok in sorted(_anchors(src[k - 1])):
            hits = [n for n, d in enumerate(norm, 1) if tok in d]
            for n in hits:
                mine[n] = mine.get(n, 0.0) + 1.0 / len(hits)
        for n, w in mine.items():
            votes[n] = votes.get(n, 0.0) + w
        if mine:
            per_line.append(mine)
    out: Optional[Tuple[str, int, int]] = None
    if votes:
        center = sorted(votes, key=lambda n: (-round(votes[n], 6), abs(n - a), n))[0]
        if votes[center] >= 0.5:
            reach = (b - a) + 5
            # each cited line lands on its best live line near the centre; weak (common) tokens do not widen the range
            near = [center]
            for mine in per_line:
                cand = [n for n in mine if abs(n - center) <= reach]
                if cand:
                    best = sorted(cand, key=lambda n: (-round(mine[n], 6), abs(n - center), n))[0]
                    if mine[best] >= 0.5:
                        near.append(best)
            out = (live, min(near), max(near))
    rs._live[key] = out
    return out


def _mapped_cites(rs: _Resolver, codes: Iterable[str]) -> List[Tuple[str, int, int]]:
    """Citations as written plus their live-theme copies (a fact found in the live copy then still matches a target or
    requirement that cites the module or parent-theme copy)."""
    out: List[Tuple[str, int, int]] = []
    for p, a, b in _cites(codes):
        out.append((p, a, b))
        if p.endswith((".phtml", ".html")) and rs.repo.repo_dir is not None:
            m = _map_live(rs, p, a, b)
            if m and m[0] != p and m not in out:
                out.append(m)
    return out


class _Seeds:
    def __init__(self) -> None:
        self.wins: Dict[str, List[Win]] = {}

    def add(self, path: Optional[str], origin: str, a: int, b: int, cited: bool = False) -> None:
        if path and a and b and b >= a:
            w = (origin, a, b, cited)
            if w not in self.wins.setdefault(path, []):
                self.wins[path].append(w)


def _seed_requirement(rs: _Resolver, r: Any, targets: List[Any], pages: List[Any]) -> _Seeds:
    s = _Seeds()
    for path, a, b in _cites(_get(r, "code")):
        _add_cited(rs, s, path, a, b, "req", 3)
    for t in targets:
        for path, a, b in _cites(_get(t, "code")):
            _add_cited(rs, s, path, a, b, "target", 15)
    for pg in pages:
        for path, a, b in _cites(_get(pg, "code")):
            n = len(rs.lines(path))
            if b - a > WIDE_PAGE_CITE and n > BIG_FILE:
                continue
            _add_cited(rs, s, path, a, b, "page", 15)
        _seed_page_route(rs, s, _get(pg, "path") or "")
    _expand(rs, s)
    return s


def _add_cited(rs: _Resolver, s: _Seeds, path: str, a: int, b: int, origin: str, margin: int) -> None:
    if not rs.repo.exists(path) or path.startswith("lib/web/"):
        return
    mapped = _map_live(rs, path, a, b)
    if mapped is None:  # the live copy is rewritten past recognition: read it, but nothing in it counts as cited
        live = rs.live_template(path)
        n = len(rs.lines(live))
        if n <= BIG_TEMPLATE:
            s.add(live, f"{origin}_file", 1, n)
        return
    path, a, b = mapped
    lines = rs.lines(path)
    n = len(lines)
    if path.endswith("etc/config.xml"):
        s.add(path, origin, a, min(b, n), True)
        return
    s.add(path, origin, max(1, a - margin), min(n, b + margin), False)
    s.add(path, origin, a, min(b, n), True)
    if n <= BIG_FILE and not path.endswith(".xml"):
        s.add(path, f"{origin}_file", 1, n)
    if origin == "req" and path.endswith(".php"):
        funcs = _functions(lines)
        for name in sorted({x for k in range(a, min(b, n) + 1) for x in _THIS_CALL.findall(lines[k - 1])}):
            if name in funcs:
                s.add(path, "req_method", *funcs[name])


def _seed_page_route(rs: _Resolver, s: _Seeds, page: str) -> None:
    """A page path -> its controller (and DI replacement) and the top-level blocks of the route owner's layout handle."""
    from src.qa_gen.agentic.context_checks import classify_url
    from src.qa_gen.agentic.explore_checks import page_handle

    if not page or "{" in page or rs.repo.repo_dir is None or not rs.repo.head_matches:
        return
    cu = classify_url(page.split("?")[0], None, rs.repo)
    ctrl = cu.get("controller_file")
    if not ctrl or cu.get("post_only"):
        return
    _add_class_file(rs, s, ctrl, "controller", ("execute",))
    handle = page_handle(page, None, rs.repo)
    owner = rs.module_root(ctrl)
    owner_name = next((k for k, v in rs.mods.items() if v == owner), None)
    for f, module, origin in rs.layout()["by_handle"].get(handle or "", []):
        if not (f.startswith((owner or "\0") + "/") or (origin.startswith("theme:") and module == owner_name)):
            continue
        for cls, tpl, _line, top in rs.layout()["by_file"].get(f, []):
            if top:
                _add_block(rs, s, cls, tpl, "layout")


def _add_class_file(rs: _Resolver, s: _Seeds, path: Optional[str], origin: str, methods: Iterable[str]) -> None:
    """Bodies of `methods` (plus the `$this->x()` they call) of a PHP class, and of the class that replaces it by DI."""
    if not path:
        return
    for f, o in ((path, origin), (rs.class_file(_preferences(rs.key).get(rs.class_of_file(path) or "", "")), "preference")):
        if not f:
            continue
        lines = rs.lines(f)
        funcs = _functions(lines)
        wanted = [m for m in list(methods) + list(_LIFECYCLE) if m in funcs]
        called = {x for m in wanted for k in range(funcs[m][0], funcs[m][1] + 1) for x in _THIS_CALL.findall(lines[k - 1])}
        for m in sorted(set(wanted) | (called & set(funcs))):
            s.add(f, o, *funcs[m])


def _add_block(rs: _Resolver, s: _Seeds, cls: Optional[str], tpl: Optional[str], why: str) -> None:
    tfile = rs.template_file(tpl) if tpl else None
    if tfile and len(rs.lines(tfile)) <= BIG_TEMPLATE:
        s.add(tfile, "layout_template", 1, len(rs.lines(tfile)))
    if cls:
        called = _template_calls(rs, tfile) if tfile else set()
        _add_class_file(rs, s, rs.class_file(cls), "layout_block", called)


def _template_calls(rs: _Resolver, tfile: str) -> set:
    return {x for line in rs.lines(tfile) for x in _TPL_CALL.findall(line)}


def _expand(rs: _Resolver, s: _Seeds) -> None:
    """The one expansion hop from the seeded files (layout XML, templates, JS components)."""
    for path in sorted(s.wins):
        wins = [w for w in s.wins[path] if not w[0].startswith(("layout_", "controller", "preference"))]
        if not wins:
            continue
        lines = rs.lines(path)
        if path.endswith(".xml") and "/layout/" in path:
            blocks = rs.layout()["by_file"].get(path) or _layout_blocks(lines, _layout_module(rs, path))
            for cls, tpl, line, _top in blocks:
                if any(w[3] and w[1] <= line <= w[2] for w in wins):
                    _add_block(rs, s, cls, tpl, "layout")
        elif path.endswith((".phtml", ".html")):
            calls = _template_calls(rs, path)
            for cls in rs.template_classes(path):
                f = rs.class_file(cls)
                if f:
                    funcs = _functions(rs.lines(f))
                    for m in sorted(calls & set(funcs)):
                        s.add(f, "block_method", *funcs[m])
            for comp in sorted({c for k in range(1, len(lines) + 1) for c in
                                re.findall(r"""['"]([A-Z]\w*_[A-Z]\w*/js/[\w/.-]+?)(?:\.js)?['"]""", lines[k - 1])}):
                js = _js_file(rs, comp)
                if js:
                    for a, b in _js_option_blocks(rs.lines(js)):
                        s.add(js, "js_defaults", a, b)
        elif path.endswith(".js"):
            for a, b in _js_option_blocks(lines):
                s.add(path, "js_defaults", a, b)


def _layout_module(rs: _Resolver, path: str) -> str:
    root = rs.module_root(path)
    name = next((k for k, v in rs.mods.items() if v == root), None)
    m = re.search(r"/([A-Z]\w*_[A-Z]\w*)/layout/", path)
    return name or (m.group(1) if m else "")


def _js_file(rs: _Resolver, comp: str) -> Optional[str]:
    from src.qa_gen.agentic.themes import chain, themes

    module, _, rel = comp.partition("/")
    known = themes(rs.repo) if rs.repo.repo_dir is not None else {}
    for t in rs.themes:
        for th in chain(t, rs.repo):
            f = f"{known[th]['dir']}/{module}/web/{rel}.js"
            if rs.repo.exists(f):
                return f
    d = rs.mods.get(module)
    for area in ("frontend", "base"):
        if d and rs.repo.exists(f"{d}/view/{area}/web/{rel}.js"):
            return f"{d}/view/{area}/web/{rel}.js"
    return None


# ----------------------------------------------------------------------------------------------------------------------
# scoring, labels of targets, merge
# ----------------------------------------------------------------------------------------------------------------------
def _best_window(wins: List[Win], line: int) -> Optional[Tuple[str, bool]]:
    hit = [w for w in wins if w[1] <= line <= w[2]]
    if not hit:
        return None
    origin = max(hit, key=lambda w: (_ORIGIN_WEIGHT.get(w[0], 1), not w[3]))[0]
    cited = any(w[3] and w[0] in ("req", "target") for w in hit)
    return origin, cited


def _target_ids(c: Dict[str, Any], targets: List[Any], rs: Optional[_Resolver] = None) -> List[str]:
    """Targets whose cited lines (or the live-theme copy of them) hold the fact's line (a field's facts: the field)."""
    out = []
    line = c.get("field_line") or c["line"]
    path = c.get("field_path") or c["path"]
    for t in targets:
        ranges = _mapped_cites(rs, _get(t, "code")) if rs is not None else _cites(_get(t, "code"))
        for p, a, b in ranges:
            if p == path and a - 2 <= line <= b + 2:
                out.append(_get(t, "id"))
                break
    return sorted(set(out), key=_id_key)


def _id_key(x: str) -> Tuple[str, int, str]:
    """T2 < T2-msg < T10. The rest of the id breaks ties: without it T2 and T2-msg sorted equal and their order came from
    set iteration, which changes with Python's per-process string hashing (target_ids differed between runs)."""
    m = re.match(r"([A-Za-z]*)(\d*)", x or "")
    return (m.group(1), int(m.group(2) or 0), x[m.end():]) if m else (x or "", 0, "")


def _setting_used(c: Dict[str, Any], targets: List[Any], cited: bool) -> bool:
    """Precision rule: a setting counts only when cited code reads it or a mapped target is shown under it."""
    if cited or c.get("subtype") == "config_xml":
        return True
    sp = c.get("setting_path") or c["text"]
    tails = {sp, c["text"], "/".join(sp.split("/")[1:])}
    blob = " ".join(" ".join(_get(t, "shown_when") or []) + " " + " ".join(_get(t, "state") or []) for t in targets)
    return any(x and x in blob for x in tails)


def _score(c: Dict[str, Any], origin: str, cited: bool, want: set) -> int:
    s = _ORIGIN_WEIGHT.get(origin, 1) + (4 if cited else 0) + _KIND_WEIGHT.get(c["kind"], 1)
    s += 3 * len(want & _words(c["text"] + " " + (c.get("setting_path") or "")))
    if c.get("subtype", "text") not in ("text", "read", "config_xml", "link", "form_get"):
        s += 2
    if c.get("placeholders"):
        s += 2
    if c["kind"] in ("limit", "js_const") and _is_limit_name(c["text"]):
        s += 2  # a limit is a boundary source
    if c["kind"] in ("message", "label") and (c["text"].lower().strip() in _GENERIC_TEXT or len(c["text"]) <= 2):
        s -= 6
    if c["kind"] == "setting" and c.get("default") is None:
        s -= 1
    return s


def _key(c: Dict[str, Any]) -> Tuple[Any, ...]:
    k = c["kind"]
    if k in ("setting", "limit") and c.get("setting_path"):
        return ("config", c["setting_path"])
    if k == "url_param":
        return (k, c.get("param"), c.get("match"), c.get("subtype"))
    if k == "label" and c.get("target_ids"):
        return (k, tuple(c["target_ids"]))
    return (k, c["text"], str(c.get("value")))


def _shown_at(rs: _Resolver, c: Dict[str, Any], seeds: _Seeds) -> None:
    """A message returned by a block method -> the seeded template line that prints it and the element around it."""
    from src.qa_gen.agentic.ui_scan import scan_file

    if c["kind"] != "message" or file_role(c["path"]) not in ("block", "other"):
        return
    fn = _enclosing_function(rs.lines(c["path"]), c["line"])
    if not fn:
        return
    for t in sorted(p for p in seeds.wins if p.endswith((".phtml", ".html"))):
        for n, line in enumerate(rs.lines(t), 1):
            if re.search(rf"->{re.escape(fn)}\s*\(", line):
                els = [e for e in (scan_file(rs.repo, t) or []) if e["line"] <= n and e.get("classes")]
                c["shown_at"] = rs.cite(t, n)
                if els:
                    c["element"] = els[-1]["tag"] + "".join("." + k for k in els[-1]["classes"][:3])
                return


def _conditions(rs: _Resolver, c: Dict[str, Any]) -> List[str]:
    """Template conditions around the fact's line: PHP template branches and the generic template syntaxes (block
    tags, Knockout comments, element attributes such as v-if / *ngIf, JSX `cond &&`)."""
    if file_role(c["path"]) not in ("template", "js") and not c["path"].lower().endswith(MARKUP_EXT):
        return []
    lines = rs.lines(c["path"])
    line = lines[c["line"] - 1] if 1 <= c["line"] <= len(lines) else ""
    col = line.find(c["text"]) if c.get("text") and c["kind"] in TEXT_KINDS else -1
    return _line_conditions(rs, c["path"], c["line"], col)[:4]


def _label_facts(rs: _Resolver, targets: List[Any]) -> List[Dict[str, Any]]:
    """The accessible name of each mapped field / button / link target, read from the live template; a target whose
    element has no name source at all gets a `label` fact with value 'missing' (an accessibility defect to report)."""
    from src.qa_gen.agentic.ui_scan import scan_file

    out = []
    for t in targets:
        if _get(t, "kind") not in ("field", "button", "link"):
            continue
        for path, a, b in _cites(_get(t, "code"))[:1]:
            if not path.endswith((".phtml", ".html")):
                continue
            mapped = _map_live(rs, path, a, b)
            if mapped is None:  # the target's lines are not in the live copy: no fact rather than a wrong one
                continue
            path, a, b = mapped
            els = [e for e in (scan_file(rs.repo, path) or [])
                   if a <= e["line"] <= max(b, a) and e["tag"] in ("input", "textarea", "select", "button", "a")]
            el = _target_element(t, els)
            if el is None:
                continue
            name, source = _accessible_name(rs, path, el)
            line = _name_line(rs.lines(path), el["line"], name, source)
            if source == "computed":
                out.append(_cand("label", path, el["line"], "", value="computed", target_ids=[_get(t, "id")],
                                 note=f"accessible name of {_get(t, 'id')} is computed (text from data)"))
            elif name:
                out.append(_cand("label", path, line, name, value=source, target_ids=[_get(t, "id")],
                                 note=f"accessible name of {_get(t, 'id')} ({source})"))
            else:
                out.append(_cand("label", path, el["line"], "", value="missing", target_ids=[_get(t, "id")],
                                 note=f"{_get(t, 'id')} has no accessible name in code (no label, aria-label, title, "
                                      "placeholder or text)"))
    return out


_BUTTON_TYPES = ("submit", "button", "reset", "image")


def _target_element(t: Any, els: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The element of a target among the elements of its cited lines: hidden inputs never; the kind's own tags (a field
    is an input / textarea / select, a button a button or a button-type input, a link an anchor); the one the
    target's locator reaches when it reaches exactly one; else the first."""
    from src.qa_gen.agentic.ui_scan import match_locator

    els = [e for e in els if (e.get("type") or "").lower() != "hidden"]
    kind = _get(t, "kind")
    if kind == "field":
        own = [e for e in els if e["tag"] in ("textarea", "select") or
               (e["tag"] == "input" and (e.get("type") or "").lower() not in _BUTTON_TYPES)]
    elif kind == "button":
        own = [e for e in els if e["tag"] == "button" or
               (e["tag"] == "input" and (e.get("type") or "").lower() in _BUTTON_TYPES)]
    else:
        own = [e for e in els if e["tag"] == "a"]
    els = own or els
    if not els:
        return None
    loc = _get(t, "locator")
    if loc and len(els) > 1:
        try:
            hits = match_locator(str(loc), els).get("matches") or []
        except Exception:  # noqa: BLE001 - an unparsable locator only loses the preference
            hits = []
        if len(hits) == 1:
            return hits[0]
    return els[0]


def _name_line(lines: List[str], start: int, name: Optional[str], source: str) -> int:
    """The line inside the element that holds its accessible name (the attribute, or the text literal)."""
    end = min(len(lines), start + 12)
    if source in ("aria-label", "title", "placeholder", "value"):
        return _attr_line(lines, start, end, source)
    if name:
        rx = re.compile(r"(?<![\w])" + re.escape(name) + r"(?![\w])")
        return next((k for k in range(start, end + 1) if rx.search(lines[k - 1])), start)
    return start


def _accessible_name(rs: _Resolver, path: str, el: Dict[str, Any]) -> Tuple[Optional[str], str]:
    if el.get("aria_label"):
        return el["aria_label"], "aria-label"
    if el.get("label"):
        return str(el["label"]), "label"
    if el.get("id"):
        for line in rs.lines(path):
            m = re.search(rf"""<label\b[^>]*\bfor=["']{re.escape(el['id'])}["'][^>]*>(.*?)</label>""", line)
            if m:
                for rx in (_TRANSL, _KO_I18N, _GEN_TRANSL, _FILTER_TRANSL, _TAG_TRANSL):  # a translated literal
                    tm = rx.search(m.group(1))
                    if tm:
                        return _norm_literal(tm.group(2)), "label"
                if _COMPUTED_TEXT.search(m.group(1)):  # the label's text comes from data (an admin setting, a
                    return None, "computed"            # variable): no literal to expect, only that a name exists
                txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", m.group(1))).strip()
                # an empty label in code may still be filled at run time: say nothing rather than claim a name
                return (txt, "label") if txt else (None, "computed")
    if (el.get("aria") or {}).get("labelledby"):
        return str(el["aria"]["labelledby"]), "aria-labelledby"
    if el.get("text") and el.get("tag") in ("a", "button"):
        return el["text"], "text"
    if el.get("title"):
        return el["title"], "title"
    if el.get("placeholder"):
        return el["placeholder"], "placeholder"
    if el.get("tag") == "input" and el.get("value") and (el.get("type") or "") in ("submit", "button", "reset"):
        return el["value"], "value"
    if el.get("text_computed"):
        return None, "computed"
    return None, ""


# ----------------------------------------------------------------------------------------------------------------------
# public API
# ----------------------------------------------------------------------------------------------------------------------
def harvest(brief: Any, m: Any, repo: Any, themes: Optional[Sequence[str]] = None) -> List[Fact]:
    """Expected-result facts for every requirement of `brief` (a ContextBrief or its dict) using the map `m` (a UiMap,
    its dict, or None) and the code mirror `repo` (RepoAtCommit). `themes`: live theme names; None = the brief's
    kb.theme, else every candidate theme. Deterministic: same inputs, same facts, same ids, same order."""
    from src.qa_gen.agentic.themes import candidate_themes

    if themes is None or isinstance(themes, str):
        configured = themes if isinstance(themes, str) else (_get(brief, "kb") or {}).get("theme")
        themes = candidate_themes(repo, configured) if repo.repo_dir is not None else []
    rs = _Resolver(repo, list(themes))
    reqs = list(_get(brief, "requirements") or [])
    all_targets = list(_get(m, "targets") or []) if m is not None else []
    all_pages = list(_get(m, "pages") or []) if m is not None else []
    merged: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    order = {_get(r, "id"): i for i, r in enumerate(reqs)}
    for r in reqs:
        rid = _get(r, "id")
        targets = [t for t in all_targets if rid in (_get(t, "requirement_ids") or [])]
        tpages = {_get(t, "page") for t in targets}
        pages = [p for p in all_pages if rid in (_get(p, "requirement_ids") or []) or _get(p, "path") in tpages]
        for c in _requirement_facts(rs, r, targets, pages):
            k = _key(c)
            cur = merged.get(k)
            if cur is None:
                merged[k] = c
            else:
                _merge(cur, c, rid)
    facts = _unique_ids([_to_fact(rs, c) for c in merged.values()], order)
    facts = link_live_rules(rs, facts, all_targets, reqs)
    facts.sort(key=lambda f: (min(order.get(r, 999) for r in f.requirement_ids),
                              -max(f.scores.values() or [0]), f.cite, f.kind, f.text))
    return facts


# rules that all mean "a value is needed" (the same message in every validator table)
_REQUIRED_RULES = {"required", "required-entry", "validate-required"}


def _rule_fits(fact_rule: Any, rules: Sequence[str]) -> bool:
    r = str(fact_rule or "")
    return r in rules or (r in _REQUIRED_RULES and bool(_REQUIRED_RULES & set(rules)))


def link_live_rules(rs: _Resolver, facts: List[Fact], targets: List[Any], reqs: Sequence[Any]) -> List[Fact]:
    """Tie the validator's rule messages to every field that carries the rule, including fields whose template computes
    their rules (`getAttributeValidationClass`), which code alone cannot see: the live probe read the rules on the page
    (`target.live.validation_rules`). A field's message target (`for_target`) is tied too. A rule no code field carried
    gets its fact from the rule table. A rule message shared by several fields gets a note naming them all (a note naming
    one field made the judge read the message as that field's only). Facts are otherwise unchanged."""
    from src.qa_gen.agentic.form_rules import lookup_rules

    fields = [t for t in targets if _get(t, "kind") == "field"]
    msgs: Dict[str, List[str]] = {}
    for t in targets:
        if _get(t, "for_target"):
            msgs.setdefault(_get(t, "for_target"), []).append(_get(t, "id"))
    live = {_get(t, "id"): list(((_get(t, "live") or {}).get("validation_rules")) or []) for t in fields}
    live = {k: v for k, v in live.items() if v}
    by_id = {_get(t, "id"): t for t in fields}
    order = {_get(r, "id"): i for i, r in enumerate(reqs)}
    missing: Dict[str, List[str]] = {}
    for tid, rules in live.items():
        hit = False
        for f in facts:
            if f.kind == "validation" and _rule_fits(f.value, rules):
                add = [x for x in [tid, *msgs.get(tid, [])] if x not in f.target_ids]
                if add:
                    f.target_ids = sorted(set(f.target_ids) | set(add), key=_id_key)
                    f.requirement_ids = sorted(set(f.requirement_ids) | set(_get(by_id[tid], "requirement_ids") or []),
                                               key=lambda r: order.get(r, 999))
                hit = True
        if not hit:
            for r in rules:
                missing.setdefault(r, []).append(tid)
    if missing and rs.repo.repo_dir is not None:
        for e in lookup_rules(rs.repo, sorted(missing), rs.commit):
            pc = parse_citation(e["message_citation"]) if e.get("message_citation") and e.get("message") else None
            if pc is None:
                continue
            tids = missing[e["rule"]]
            rids = sorted({r for t in tids for r in _get(by_id[t], "requirement_ids") or []}, key=lambda r: order.get(r, 999))
            if not rids:
                continue
            c = _cand("validation", pc.key, pc.start, e["message"], value=e["rule"],
                      also=[e["definition"]] if e.get("definition") else [])
            c.update(rids=rids, scores={r: MIN_SCORE for r in rids}, target_ids=sorted(
                {x for t in tids for x in [t, *msgs.get(t, [])]}, key=_id_key))
            if not any(f.id == fact_id("validation", rs.cite(c["path"], c["line"]), c["text"]) for f in facts):
                facts.append(_to_fact(rs, c))
    for f in facts:  # a rule message several fields share: name them all, and say where it comes from
        named = [t for t in f.target_ids if t in by_id]
        if f.kind == "validation" and (len(named) > 1 or any(t in live for t in named)):
            seen = [t for t in named if t in live and _rule_fits(f.value, live[t])]
            who = ", ".join("%s (%s)" % (t, _get(by_id[t], "name")) for t in named)
            f.note = (f"message of the validator's rule `{f.value}`, written next to each field that has the rule and "
                      f"fails it: {who}"
                      + (f"; the rule of {', '.join(seen)} was read on the live page (its template computes it)"
                         if seen else ""))
    return facts


def _unique_ids(facts: List[Fact], order: Dict[str, int]) -> List[Fact]:
    """Two facts with the same kind, citation and text are one fact (found through two keys): merge them."""
    by_id: Dict[str, Fact] = {}
    for f in facts:
        cur = by_id.get(f.id)
        if cur is None:
            by_id[f.id] = f
            continue
        cur.requirement_ids = sorted(set(cur.requirement_ids) | set(f.requirement_ids), key=lambda r: order.get(r, 999))
        cur.target_ids = sorted(set(cur.target_ids) | set(f.target_ids), key=_id_key)
        cur.cited_by = sorted(set(cur.cited_by) | set(f.cited_by), key=lambda r: order.get(r, 999))
        cur.also_at = (cur.also_at + [c for c in f.also_at if c not in cur.also_at])[:MAX_ALSO_AT]
        cur.scores = {**f.scores, **cur.scores}
        for k in ("value", "note", "placeholders", "setting_path", "default", "default_cite", "shown_at", "element"):
            if getattr(cur, k) in (None, "", {}) and getattr(f, k) not in (None, "", {}):
                setattr(cur, k, getattr(f, k))
    return list(by_id.values())


def _requirement_facts(rs: _Resolver, r: Any, targets: List[Any], pages: List[Any]) -> List[Dict[str, Any]]:
    rid = _get(r, "id")
    ps = _get(r, "page_should")
    want = _words(_get(r, "text")) | _words(_get(r, "task_quote")) | _words(" ".join(_get(ps, "contain") or []))
    want |= _words(" ".join(_get(t, "name") or "" for t in targets))
    seeds = _seed_requirement(rs, r, targets, pages)
    best: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    for path in sorted(seeds.wins):
        for c0 in _extract(rs, path):
            # a field's facts (GET parameter, rule messages from the rule library) count where the field is
            win = _best_window(seeds.wins[path], c0.get("field_line") or c0["line"])
            if win is None:
                continue
            origin, cited = win
            c = dict(c0)
            c["target_ids"] = _target_ids(c, targets, rs)
            c["req_cited"] = _req_cited(seeds, path, c0.get("field_line") or c0["line"])
            if c["kind"] == "setting" and not _setting_used(c, targets, cited):
                continue
            if c["kind"] == "url_param" and c.get("subtype") == "link" and not (cited or c["target_ids"]):
                continue
            c["score"] = _score(c, origin, cited, want)
            c["cited"] = cited
            _keep_best(best, c)
    labels = sorted(_label_facts(rs, targets), key=lambda c: (_id_key(c["target_ids"][0]), c["path"], c["line"]))
    named = {c["text"] for c in labels}
    pool = [c for c in best.values() if c["score"] >= MIN_SCORE and not _label_noise(c, named)]
    ranked = sorted(pool, key=lambda c: (-c["score"], c["path"], c["line"], c["kind"], c["text"]))[:MAX_PER_REQUIREMENT]
    for c in labels[:MAX_LABELS_PER_REQUIREMENT]:
        c["score"] = MIN_SCORE
        ranked.append(c)
    for c in ranked:
        _shown_at(rs, c, seeds)
        if c.get("shown_at"):
            sp = parse_citation(c["shown_at"])
            c["target_ids"] = sorted(set(c.get("target_ids") or []) | set(_target_ids(
                {"path": sp.key, "line": sp.start}, targets, rs)), key=_id_key) if sp else c.get("target_ids")
            if sp and _req_cited(seeds, sp.key, sp.start or 0):
                c["req_cited"] = True
        c["conditions"] = _conditions(rs, c)
        c["scores"] = {rid: c["score"]}
        c["rids"] = [rid]
        c["cited_by"] = [rid] if c.get("req_cited") else []
    return ranked


def _req_cited(seeds: _Seeds, path: str, line: int) -> bool:
    """The line lies inside the requirement's own citation (mapped to the live copy), not only near it."""
    return any(w[3] and w[0] == "req" and w[1] <= line <= w[2] for w in seeds.wins.get(path, []))


def _label_noise(c: Dict[str, Any], target_names: set) -> bool:
    """Precision rule: a short template text is kept only inside a requirement's cited lines, and never twice (the
    accessible-name fact of a mapped target already holds it)."""
    if c["kind"] != "label":
        return False
    return c["text"] in target_names or not c.get("cited")


def _keep_best(best: Dict[Tuple[Any, ...], Dict[str, Any]], c: Dict[str, Any]) -> None:
    k = _key(c)
    cur = best.get(k)
    if cur is None:
        best[k] = c
        return
    a, b = (c, cur) if _rank(c) < _rank(cur) else (cur, c)
    if (a["path"], a["line"]) != (b["path"], b["line"]):
        a["also"] = list(a.get("also") or []) + [_raw_cite(b)] + list(b.get("also") or [])
    a["target_ids"] = sorted(set(a.get("target_ids") or []) | set(b.get("target_ids") or []), key=_id_key)
    a["req_cited"] = bool(a.get("req_cited") or b.get("req_cited"))
    best[k] = a


def _rank(c: Dict[str, Any]) -> Tuple[Any, ...]:
    """Sort key of a candidate: higher score first, then path and line (deterministic tie break)."""
    return (-c["score"], c["path"], c["line"])


def _raw_cite(c: Dict[str, Any]) -> Tuple[str, str, int, int]:
    return ("@", c["path"], c["line"], c.get("end", c["line"]))


def _merge(cur: Dict[str, Any], c: Dict[str, Any], rid: str) -> None:
    """The same fact for another requirement: union of requirements, primary cite = the higher scoring one."""
    if c["score"] > max(cur["scores"].values()) and (c["path"], c["line"]) != (cur["path"], cur["line"]):
        keep = {k: cur.get(k) for k in ("scores", "rids", "also", "cited_by")}
        old = _raw_cite(cur)
        cur.clear()
        cur.update(c)
        cur["scores"], cur["rids"] = keep["scores"], keep["rids"]
        cur["cited_by"] = sorted(set(keep.get("cited_by") or []) | set(c.get("cited_by") or []))
        cur["also"] = list(keep.get("also") or []) + [old] + list(c.get("also") or [])
    elif (c["path"], c["line"]) != (cur["path"], cur["line"]):
        cur["also"] = list(cur.get("also") or []) + [_raw_cite(c)] + list(c.get("also") or [])
    else:
        cur["also"] = list(cur.get("also") or []) + list(c.get("also") or [])
    cur["scores"][rid] = c["score"]
    if rid not in cur["rids"]:
        cur["rids"].append(rid)
    cur["cited_by"] = sorted(set(cur.get("cited_by") or []) | set(c.get("cited_by") or []))
    cur["target_ids"] = sorted(set(cur.get("target_ids") or []) | set(c.get("target_ids") or []), key=_id_key)


def _to_fact(rs: _Resolver, c: Dict[str, Any]) -> Fact:
    cite = rs.cite(c["path"], c["line"], c.get("end", c["line"]))
    also: List[str] = []
    for x in c.get("also") or []:
        s = rs.cite(x[1], x[2], x[3]) if isinstance(x, tuple) else x
        if s and s != cite and s not in also:
            also.append(s)
    for x in c.get("rule_refs") or []:
        if x not in also:
            also.append(x)
    also = also[:MAX_ALSO_AT]
    text = c["text"]
    return Fact(
        id=fact_id(c["kind"], cite, text), requirement_ids=list(c["rids"]), kind=c["kind"], text=text,
        value=c.get("value"), placeholders=c.get("placeholders"), setting_path=c.get("setting_path"),
        default=c.get("default"), default_cite=c.get("default_cite"), cite=cite, also_at=also,
        source_file_role=file_role(c["path"]), note=c.get("note"), subtype=c.get("subtype"), param=c.get("param"),
        match=c.get("match"), target_ids=list(c.get("target_ids") or []), conditions=list(c.get("conditions") or []),
        shown_at=c.get("shown_at"), element=c.get("element"), scores=dict(c["scores"]),
        cited_by=sorted(set(c.get("cited_by") or []), key=_id_key))


def facts_for_prompt(facts: Sequence[Any], max_items: int = 40) -> List[Dict[str, Any]]:
    """Compact facts for the designer prompt (empty fields dropped, at most `max_items`, order kept)."""
    out: List[Dict[str, Any]] = []
    for f in list(facts)[:max_items]:
        f = f if isinstance(f, Fact) else Fact.model_validate(f)
        d: Dict[str, Any] = {"id": f.id, "kind": f.kind, "reqs": f.requirement_ids}
        if f.text or f.kind != "label":
            d["text"] = f.text
        elif f.value == "computed":  # the label exists, its text comes from data: a name exists, no literal to expect
            d["text"] = "(a name exists; its text is computed at run time, so no literal is in code)"
        else:
            d["text"] = "(no accessible name in code)"
        for k in ("value", "placeholders", "setting_path", "default", "param", "match", "shown_at", "element"):
            v = getattr(f, k)
            if v not in (None, "", {}, []):
                d[k] = v
        if f.subtype and f.subtype not in ("text", "read"):
            d["subtype"] = f.subtype
        if f.target_ids:
            d["targets"] = f.target_ids
        if f.conditions:
            d["when"] = f.conditions[:2]
        d["cite"] = f.cite
        if f.also_at:
            d["also_at"] = f.also_at[:2]
        if f.note:
            d["note"] = f.note
        out.append(d)
    return out


def fact_citations(f: Fact) -> List[str]:
    out = [f.cite] + list(f.also_at)
    for c in (f.default_cite, f.shown_at):
        if c:
            out.append(c)
    return [c for i, c in enumerate(out) if c and c not in out[:i]]


def seed_facts(ledger: Any, facts: Sequence[Any]) -> int:
    """Add every citation of every fact to the evidence ledger (origin 'facts'), so an assertion citing a fact is never
    rejected as not retrieved. Returns the number of citations added."""
    n = 0
    for f in facts:
        f = f if isinstance(f, Fact) else Fact.model_validate(f)
        for c in fact_citations(f):
            ledger.add_citation_string(c, origin="facts")
            n += 1
    return n


def _fact_pattern(text: str, wildcard: bool = False) -> "re.Pattern[str]":
    """The fact's visible text with its placeholders (and, for a route pattern, its `*` parts) as wildcards."""
    t = visible_text(_norm_literal(text)) if re.search(r"<[A-Za-z/?%]", text or "") else _norm_literal(text)
    t = t.rstrip("/") if wildcard else t
    parts = re.split(r"%\d+|%s|%d|\{\{.*?\}\}" + (r"|\*" if wildcard else ""), t)
    return re.compile((r"[^/]+?" if wildcard else ".+?").join(re.escape(p) for p in parts), re.I | re.S)


def fill_from_fact(assertion: Any, facts: Sequence[Any], values: Optional[Dict[str, str]] = None) -> Optional[str]:
    """When `assertion.fact` names a fact: source='kb', ref=the fact's citation and, for a text assertion with no
    expected value, the fact's visible literal cut at its placeholders (or with `values` bound in: {'%1': '3'} when the
    case makes the value exact). A cut literal turns text_equals into text_contains. A value is filled only when it is a
    literal of the code: never a route pattern with `*` parts, never an admin setting's default (a URL built from a
    setting, a configurable limit). Returns a problem string when the fact id is unknown, the fact gives no literal to
    fill, or the expected value the model wrote is not the fact's text; None when all is well."""
    fid = getattr(assertion, "fact", None)
    if not fid:
        return None
    by_id = {}
    for f in facts:
        f = f if isinstance(f, Fact) else Fact.model_validate(f)
        by_id[f.id] = f
    f = by_id.get(str(fid).strip())
    if f is None:
        return f"unknown_fact: {fid} is not one of the harvested facts"
    assertion.source, assertion.ref = "kb", f.cite
    kind = assertion.kind
    exp = assertion.expected
    empty = exp is None or (isinstance(exp, str) and not exp.strip())
    pattern = f.kind == "redirect" and "*" in f.text
    if f.kind in TEXT_KINDS and kind in ("text_contains", "text_equals", "attribute", "value", "url_contains"):
        if empty:
            if pattern:
                return (f"fact_without_literal: {f.id} is the route pattern {f.text!r} (`*` = the current route's part); "
                        "write the resolved path in expected")
            text = f.text
            for ph, v in (values or {}).items():
                text = text.replace(ph, str(v))
            cut = cut_at_placeholder(text)
            if cut != text and kind == "text_equals":
                assertion.kind = "text_contains"
            if not cut.strip():
                if _PLACEHOLDER.search(text):
                    return (f"fact_without_literal: {f.id} ({f.text!r}) has no distinctive fixed text around its "
                            "placeholders; bind the values (what each placeholder stands for) or write a literal of "
                            "the page in expected")
                return f"fact_without_literal: {f.id} has no fixed text to assert"
            assertion.expected = cut
            return None
        shown = visible_text(_norm_literal(str(exp))) if re.search(r"<[A-Za-z/?%]", str(exp)) else _norm_literal(str(exp))
        if (not _fact_pattern(f.text, wildcard=pattern).search(shown) and str(exp).strip().lower() not in f.text.lower()
                and shown.lower() not in visible_text(f.text).lower()):
            return f"fact_mismatch: expected {exp!r} is not the text of {f.id} ({f.text!r})"
        return None
    if f.kind in ("limit", "js_const", "setting") and kind in ("attribute", "value") and empty:
        if f.kind == "setting" or f.setting_path or f.subtype == "url_from_setting":
            what = (f"a URL built from admin setting {f.setting_path}" if f.subtype == "url_from_setting"
                    else f"admin setting {f.setting_path or f.text} (default {f.default if f.default is not None else f.value!r})")
            return (f"fact_admin_default: {f.id} is {what}; the store under test may differ: assert the behaviour, or "
                    "write expected only together with a precondition that sets the setting to that value")
        if f.value is not None:
            assertion.expected = f.value
    return None
