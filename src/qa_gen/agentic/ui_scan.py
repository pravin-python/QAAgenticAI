from __future__ import annotations

"""Stage 2 (Explorer) helper: read one template at the KB commit and list the elements a test can target, with ranked locators.

No LLM. Built on the Phase 5C extractor's tag scanner (`ui_selector_extractor`), with what that extractor leaves out:

* buttons and links: their accessible name from the visible text, `title` or `aria-label`; translated text
  (`<?= __('Search') ?>`, `$block->escapeHtml(__('Reset'))`) counts as the English text;
* any element with a static `id` or `class` (messages, lists, popups), not only those with a test id, aria-label or role;
* the conditions an element is rendered under (`<?php if (...): ?>`, `if (...) {`, Knockout `visible:` / `if:`),
  and `style="display: none"`;
* its ancestors (form id, nearest id, distinctive classes), so a locator can be scoped to its form or list.

Locator order (plan, stage 2): test id -> id / name -> aria-label -> role + accessible name -> placeholder / label / text
-> CSS class. `basis`: `kb_selector` (a test id, id, name or aria-label written in the template), `semantic` (role and
name, placeholder, label or text), `css` (class or structure only).
"""

import bisect
import json
import re
from typing import Any, Dict, List, Optional, Tuple

from src.ingestion.ui_selector_extractor import (TAG_OPEN, TESTID_ATTRS, _implicit_role, _read_tag, normalise_template,
                                                 parse_attrs)

MAX_ELEMENTS = 400
VOID = {"input", "img", "br", "hr", "meta", "link", "source", "area", "col", "embed", "wbr", "param", "track", "base"}
SKIP_TAGS = {"script", "style", "svg", "path", "g", "head", "html", "body", "meta", "link", "br", "hr", "i", "b", "strong",
             "em", "small", "img", "option", "label", "tbody", "thead", "tr", "td", "th"}
TARGET_TAGS = {"form", "input", "select", "textarea", "button", "a"}

# `<?= __('Text') ?>`, `<?php echo __('Text') ?>`, `<?php /* @escapeNotVerified */ echo $block->escapeHtml(__('Text')) ?>`
# The comment group must not run past its own `*/` or out of the PHP chunk (`?>`): with a lazy `.*?` under re.S, a
# failed match backtracked across `?>` and replaced whole spans of markup (forms and inputs) by one string.
_TRANSLATED = re.compile(
    r"<\?(?:php|=)?\s*(?:/\*(?:(?!\*/|\?>).)*\*/\s*)?(?:echo\s+)?(?:\$(?:block|this|escaper)->escape\w*\(\s*)?"
    r"__\(\s*(['\"])((?:(?!\1).){1,160}?)\1\s*\)\s*\)?\s*;?\s*\?>", re.S)
_PHP_CHUNK = re.compile(r"<\?(?:php|=)?(.*?)\?>", re.S)
_KO_COMMENT = re.compile(r"<!--\s*(/?)ko\b\s*([^>]*?)\s*-->")
_STYLE_HIDDEN = re.compile(r"display\s*:\s*none", re.I)
_CLASS_OK = re.compile(r"^[A-Za-z_][\w-]*$")
_GENERIC_CLASSES = {"row", "col", "clearfix", "clear", "content", "item", "wrapper", "container", "control", "field",
                    "actions", "active", "first", "last", "left", "right", "pull-left", "pull-right", "text-center",
                    "hidden", "visible", "block", "inner", "box", "title"}

# layout and spacing utilities (Bootstrap and theme grids): they say where a box sits, not what it is, and change with
# the design
_UTILITY_CLASS = re.compile(r"^(col(-[a-z]+)*-\w+|(margin|padding|m[tblrxy]?|p[tblrxy]?)-?\w*\d+\w*|(hidden|visible)-\w+|"
                            r"(text|pull|float|offset|d|flex|align|justify)-[\w-]+|first-[\w-]+|last-[\w-]+|[a-z]+\d+)$", re.I)


def _plain_class(c: str) -> bool:
    return c.lower() not in _GENERIC_CLASSES and not _UTILITY_CLASS.match(c)


def _q(v: str) -> str:
    return "'" + v.replace("\\", "\\\\").replace("'", "\\'").replace("\n", " ") + "'"


def _static(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    s = v.strip()
    if not s or "{{" in s or "<?" in s or s.startswith("{"):
        return None
    return s


def _static_classes(v: Optional[str]) -> List[str]:
    """Class names written literally (computed parts such as `{{dyn}}` are dropped, the rest kept)."""
    if not v:
        return []
    # a class glued to template code (`{{dyn}}active{{dyn}}`, from `<?php if (...): ?>active<?php endif ?>`) is conditional
    return [c for c in v.split() if "{{" not in c and _CLASS_OK.match(c)]


def translate_texts(raw: str) -> str:
    """Replace translated-text PHP chunks by their English text, keeping line numbers."""
    return _TRANSLATED.sub(lambda m: m.group(2) + "\n" * m.group(0).count("\n"), raw)


# ----------------------------------------------------------------------------------------------------------------------
# raw attribute values (with the template code a value is computed by) and form-field constraints
# ----------------------------------------------------------------------------------------------------------------------
_MASK = re.compile(r"<\?(?:php|=)?.*?\?>", re.S)
_MASK_TOKEN = re.compile(r"\x01(\d+)\x01")
_COMMENT = re.compile(r"/\*.*?\*/|(?<![:\w])//[^\n]*", re.S)
_NUMERIC = re.compile(r"-?\d+(?:\.\d+)?")
_SELECTOR_VALUE = re.compile(r"^[#.][A-Za-z_][\w-]*(?:[\s>]*[#.]?[\w-]+)*$")
CONSTRAINT_NUMBERS = ("minlength", "maxlength", "min", "max", "step")


def _masked(raw: str) -> Tuple[str, List[str]]:
    """The template with each PHP chunk replaced by a short token (newlines kept), so a tag holding PHP can be parsed
    like plain HTML and its raw attribute values restored afterwards."""
    chunks: List[str] = []

    def keep(m: "re.Match[str]") -> str:
        chunks.append(m.group(0))
        return f"\x01{len(chunks) - 1}\x01" + "\n" * m.group(0).count("\n")

    return _MASK.sub(keep, raw), chunks


def php_expression(value: str) -> str:
    """`<?php /* @escapeNotVerified */ echo $helper->getMaxQueryLength();?>` -> `$helper->getMaxQueryLength()`."""
    def one(chunk: str) -> str:
        body = re.sub(r"^<\?(?:php|=)?|\?>$", "", chunk.strip())
        body = _COMMENT.sub(" ", body).strip()
        body = re.sub(r"^echo\s+", "", body).strip().rstrip(";").strip()
        return re.sub(r"\s+", " ", body)

    parts = [one(m.group(0)) if m.group(0).startswith("<?") else m.group(0) for m in re.finditer(r"<\?.*?\?>|[^<]+|<", value, re.S)]
    return "".join(parts).strip()


def _unmask(value: str, chunks: List[str]) -> str:
    return _MASK_TOKEN.sub(lambda m: chunks[int(m.group(1))], value)


def object_keys(text: str) -> List[Tuple[int, str, Optional[str]]]:
    """(depth, key, parent key) of every quoted key of a JSON / JS object literal, tolerant of template code inside it
    (`data-mage-init='{"quickSearch":{"url":"<?= ... ?>"}}'`). Depth 1 = the top level."""
    out: List[Tuple[int, str, Optional[str]]] = []
    depth, i, n = 0, 0, len(text)
    parents: List[Optional[str]] = [None]
    last_key: Optional[str] = None
    while i < n:
        c = text[i]
        if c in "\"'":
            j = i + 1
            while j < n and text[j] != c:
                j += 2 if text[j] == "\\" else 1
            lit = text[i + 1:j]
            k = j + 1
            while k < n and text[k].isspace():
                k += 1
            if k < n and text[k] == ":" and depth >= 1:
                out.append((depth, lit, parents[-1]))
                last_key = lit
            i = j + 1
            continue
        if c == "{":
            depth += 1
            parents.append(last_key if depth > 1 else None)
        elif c == "}":
            depth = max(0, depth - 1)
            if len(parents) > 1:
                parents.pop()
        i += 1
    return out


def string_values(text: str) -> List[str]:
    """Quoted string values (not keys) of an object literal."""
    vals = []
    for m in re.finditer(r"""(["'])((?:(?!\1).)*)\1\s*(?=[,}\]]|$)""", text):
        before = text[:m.start()].rstrip()
        if before.endswith((":", ",", "[")):
            vals.append(m.group(2))
    return vals


def _rule_names(raw_value: str) -> List[str]:
    """Validation rules of a `data-validate` value: JSON or a JS object literal; rules set to false are left out."""
    try:
        data = json.loads(raw_value)
        if isinstance(data, dict):
            return sorted(str(k) for k, v in data.items() if v is not False)
    except ValueError:
        pass
    out = []
    for k, v in re.findall(r"""['"]?([\w-]+)['"]?\s*:\s*([^,}]+)""", raw_value):
        if v.strip().strip("'\"") != "false":
            out.append(k)
    return sorted(set(out))


def _number_or_computed(raw_value: Optional[str]) -> Optional[Any]:
    if raw_value is None:
        return None
    v = raw_value.strip()
    if "<?" in v:
        return {"computed": php_expression(v)}
    if _NUMERIC.fullmatch(v):
        f = float(v)
        return int(f) if f.is_integer() else f
    if "{{" in v or v.startswith("{"):
        return {"computed": v}
    return None


def field_constraints(tag: str, raw: Dict[str, str]) -> Dict[str, Any]:
    """What a negative or boundary test needs from a field: required, min/max length and value, step, pattern, type,
    validation rules (`data-validate`, `validate-*` / `required-entry` classes) and autocomplete. Only keys present in
    the template are returned; a value the template computes is `{"computed": "<php expression>"}`."""
    c: Dict[str, Any] = {}
    if tag in {"input", "select", "textarea"}:
        typ = raw.get("type")
        c["type"] = (typ.strip().lower() if typ and "<?" not in typ else ("computed" if typ else
                     "select" if tag == "select" else "textarea" if tag == "textarea" else "text"))
    rules: List[str] = []
    dv = raw.get("data-validate")
    if dv is not None and dv.strip():
        if "<?" in dv:
            c["validators_computed"] = php_expression(dv)
            rules += _rule_names(_MASK.sub("0", dv))
        else:
            rules += _rule_names(dv)
    for token in (raw.get("class") or "").split():
        if (token == "required-entry" or token.startswith("validate-")) and "<?" not in token:
            rules.append(token)
    if rules:
        c["validators"] = sorted(set(rules))
    if "required" in raw or (raw.get("aria-required") or "").strip().lower() == "true" or {
            "required", "required-entry"} & set(rules):
        c["required"] = True
    for key in CONSTRAINT_NUMBERS:
        val = _number_or_computed(raw.get(key))
        if val is not None:
            c[key] = val
    pat = raw.get("pattern")
    if pat and "<?" not in pat:
        c["pattern"] = pat
    ac = raw.get("autocomplete")
    if ac and "<?" not in ac:
        c["autocomplete"] = ac.strip()
    return c if (tag in {"input", "select", "textarea"} or rules) else {}


def _x_magento_init(raw: str, masked: str, chunks: List[str]) -> List[Tuple[str, str]]:
    """(selector, component alias) pairs of the `<script type="text/x-magento-init">` blocks of a template."""
    out: List[Tuple[str, str]] = []
    for m in re.finditer(r"<script\b[^>]*text/x-magento-init[^>]*>(.*?)</script>", masked, re.S | re.I):
        body = _unmask(m.group(1), chunks)
        for depth, key, parent in object_keys(body):
            if depth == 2 and parent:
                out.append((parent, key))
    return out


# ----------------------------------------------------------------------------------------------------------------------
# conditions: which template branches an offset sits in
# ----------------------------------------------------------------------------------------------------------------------
def _php_condition_events(raw: str) -> List[Tuple[int, Tuple[str, ...]]]:
    """(offset after a control statement, the stack of enclosing conditions there), in offset order."""
    stack: List[str] = []
    events: List[Tuple[int, Tuple[str, ...]]] = [(0, ())]

    def cond_of(body: str, kw: str) -> Optional[str]:
        m = re.search(rf"\b{kw}\s*\(", body)
        if not m:
            return None
        i, depth = m.end() - 1, 0
        for j in range(i, len(body)):
            if body[j] == "(":
                depth += 1
            elif body[j] == ")":
                depth -= 1
                if depth == 0:
                    return re.sub(r"\s+", " ", body[i + 1:j]).strip()
        return None

    for m in _PHP_CHUNK.finditer(raw):
        body = m.group(1)
        changed = False
        # alternative syntax (`if (...):` ... `endif;`), the template style
        for tok in re.finditer(r"\b(elseif|else\s*if|if|else|endif|foreach|endforeach|for|endfor|while|endwhile)\b", body):
            kw = re.sub(r"\s+", "", tok.group(1))
            rest = body[tok.end():]
            if kw in ("if", "elseif", "elseif"):
                c = cond_of(body[tok.start():], "if") or ""
                after = rest[rest.find(")") + 1:] if ")" in rest else rest
                colon = re.match(r"[^;{]*?\)\s*:", rest) is not None or after.lstrip().startswith(":")
                brace = re.match(r"(?:[^;{}]*?)\)\s*\{", rest) is not None
                if kw == "if" and (colon or brace):
                    if brace and "}" in rest[rest.find("{"):]:  # `if (...) { ... }` closed in the same chunk
                        continue
                    stack.append(f"if {c}")
                    changed = True
                elif kw == "elseif" and stack:
                    stack[-1] = f"elseif {c} (after {stack[-1]})"
                    changed = True
            elif kw == "else" and stack:
                if re.match(r"\s*[:{]", rest) or re.search(r"\}\s*$", body[:tok.start()]):
                    if not stack[-1].startswith("not "):
                        stack[-1] = f"not ({stack[-1]})"
                    changed = True
            elif kw in ("endif",) and stack:
                stack.pop()
                changed = True
            elif kw in ("foreach", "for", "while"):
                if re.search(r"\)\s*:\s*$", body.strip()) or re.search(r"\)\s*:", rest[:400]):
                    stack.append(f"loop {kw}")
                    changed = True
                elif re.search(r"\)\s*\{\s*$", body.strip()):
                    stack.append(f"loop {kw}")
                    changed = True
            elif kw in ("endforeach", "endfor", "endwhile") and stack:
                stack.pop()
                changed = True
        # a chunk that only closes a brace block: `<?php } ?>`
        if not changed and re.fullmatch(r"\s*\}\s*;?\s*", body) and stack:
            stack.pop()
            changed = True
        if changed:
            events.append((m.end(), tuple(stack)))
    return events


def _balanced(text: str, i: int) -> Optional[int]:
    """Index of the `)` closing the `(` at `i`."""
    depth = 0
    for j in range(i, len(text)):
        if text[j] == "(":
            depth += 1
        elif text[j] == ")":
            depth -= 1
            if depth == 0:
                return j
    return None


def conditions_at_line(raw: str, line: int) -> List[str]:
    """The conditions around a line of a template, including `if (...) { ... }` blocks inside one `<?php ... ?>` chunk
    (where a template assigns `$action = ...` under an admin setting)."""
    starts = [0] + [m.end() for m in re.finditer(r"\n", raw)]
    if line < 1 or line > len(starts):
        return []
    pos = starts[line - 1]
    events = _php_condition_events(raw)
    out = _conditions_at(events, [e[0] for e in events], pos)
    for m in _PHP_CHUNK.finditer(raw):
        if not (m.start(1) <= pos < m.end(1)):
            continue
        body, stack, i = raw[m.start(1):pos], [], 0
        tok = re.compile(r"\}\s*else\s*if\s*\(|\}\s*elseif\s*\(|\}\s*else\s*\{|\bif\s*\(|\{|\}")
        while True:
            t = tok.search(body, i)
            if not t:
                break
            word = t.group(0)
            if word.endswith("("):
                close = _balanced(body, t.end() - 1)
                if close is None:
                    break
                cond = re.sub(r"\s+", " ", body[t.end():close]).strip()
                brace = re.match(r"\s*\{", body[close + 1:])
                i = close + 1 + (brace.end() if brace else 0)
                if not brace:
                    continue
                if word.startswith("}"):
                    if stack:
                        stack[-1] = f"elseif {cond} (after {stack[-1]})"
                else:
                    stack.append(f"if {cond}")
                continue
            if word.startswith("}") and "else" in word:
                if stack and not stack[-1].startswith("not "):
                    stack[-1] = f"not ({stack[-1]})"
            elif word == "{":
                stack.append("")
            elif word == "}" and stack:
                stack.pop()
            i = t.end()
        out = out + [c for c in stack if c]
        break
    return out


def _conditions_at(events: List[Tuple[int, Tuple[str, ...]]], offsets: List[int], pos: int) -> List[str]:
    i = bisect.bisect_right(offsets, pos) - 1
    return [c for c in events[max(i, 0)][1] if not c.startswith("loop ")]


def _ko_events(raw: str) -> List[Tuple[int, Tuple[str, ...]]]:
    stack: List[str] = []
    events: List[Tuple[int, Tuple[str, ...]]] = [(0, ())]
    for m in _KO_COMMENT.finditer(raw):
        if m.group(1):
            if stack:
                stack.pop()
        else:
            body = m.group(2)
            stack.append(f"ko {body}" if body.startswith(("if", "ifnot", "visible")) else "loop ko")
        events.append((m.end(), tuple(stack)))
    return events


# ----------------------------------------------------------------------------------------------------------------------
# elements
# ----------------------------------------------------------------------------------------------------------------------
def _inner_text(text: str, pos: int, tag: str) -> Optional[str]:
    """Visible static text inside the element (child tags stripped), or None when it is computed."""
    if tag in VOID:
        return None
    window = text[pos:pos + 3000]
    depth, close_at = 1, None
    for m in re.finditer(rf"<(/?){tag}\b[^>]*?(/?)>", window, re.I):  # balanced: nested elements of the same tag
        if m.group(1):
            depth -= 1
            if depth == 0:
                close_at = m.start()
                break
        elif not m.group(2):
            depth += 1
    if close_at is None:
        return None
    inner = window[:close_at]
    if len(re.findall(r"<[A-Za-z]", inner)) > 3 and tag not in {"a", "button"}:  # a container: its text is its children's
        return None
    inner = re.sub(r"<!--.*?-->", " ", inner, flags=re.S)
    inner = re.sub(r"<[^>]+>", " ", inner)
    inner = re.sub(r"\s+", " ", inner).strip()
    if not inner:
        return None
    if "{{" in inner:
        return "{{computed}}"
    return inner[:160]


def accessible_name(el: Dict[str, Any]) -> Optional[str]:
    """What Playwright's getByRole(name) matches: aria-label, else visible text, else title (buttons and links)."""
    return el.get("aria_label") or el.get("text") or el.get("title") or (el.get("value") if el.get("tag") == "input" else None)


def _role(el: Dict[str, Any]) -> Optional[str]:
    if el.get("role"):
        return el["role"]
    tag = el["tag"]
    if tag == "a" and el.get("href") is not None:
        return "link"
    if tag == "input" and (el.get("type") or "").lower() in {"submit", "button", "reset", "image"}:
        return "button"
    return _implicit_role(tag, {"type": el.get("type") or ""})


def _css_compound(el: Dict[str, Any]) -> Optional[str]:
    cls = [c for c in el.get("classes", []) if _plain_class(c)][:3]
    if not cls:
        return None
    return el["tag"] + "".join("." + c for c in cls)


def locators_for(el: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Ranked locator options for one element (first = preferred)."""
    out: List[Dict[str, Any]] = []
    tag = el["tag"]
    if el.get("testid"):
        attr, v = el["testid_attr"], el["testid"]
        pw = f"page.getByTestId({_q(v)})" if attr == "data-testid" else f"page.locator({_q(f'[{attr}=\"{v}\"]')})"
        out.append({"kind": "testid", "basis": "kb_selector", "playwright": pw})
    if el.get("id"):
        out.append({"kind": "id", "basis": "kb_selector", "playwright": f"page.locator({_q('#' + el['id'])})"})
    if el.get("name") and tag in {"input", "select", "textarea", "button", "form"}:
        out.append({"kind": "name", "basis": "kb_selector", "playwright": f"page.locator({_q(f'{tag}[name=\"{el['name']}\"]')})"})
    role, name = _role(el), accessible_name(el)
    if el.get("aria_label"):
        out.append({"kind": "aria-label", "basis": "kb_selector", "playwright": f"page.getByLabel({_q(el['aria_label'])})"})
    if role and name:
        out.append({"kind": "role", "basis": "semantic", "playwright": f"page.getByRole({_q(role)}, {{ name: {_q(name)} }})"})
    if el.get("placeholder") and tag in {"input", "textarea"}:
        out.append({"kind": "placeholder", "basis": "semantic", "playwright": f"page.getByPlaceholder({_q(el['placeholder'])})"})
    if el.get("label") and not el.get("aria_label") and tag in {"input", "select", "textarea"} and "%" not in el["label"]:
        out.append({"kind": "label", "basis": "semantic", "playwright": f"page.getByLabel({_q(el['label'])})"})
    if el.get("text") and tag not in {"a", "button"} and len(el["text"]) <= 80 and "%" not in el["text"]:
        out.append({"kind": "text", "basis": "semantic", "playwright": f"page.getByText({_q(el['text'])})"})
    css = _css_compound(el)
    if css:
        out.append({"kind": "css", "basis": "css", "playwright": f"page.locator({_q(css)})"})
    if tag == "button" and (el.get("type") or "submit") == "submit" and el.get("form"):
        out.append({"kind": "css", "basis": "css", "playwright": f"page.locator({_q(el['form'] + ' button[type=\"submit\"]')})"})
    return out


def scan_text(raw: str, path: str) -> List[Dict[str, Any]]:
    """Elements of one template text (see module doc)."""
    suffix = "." + path.rsplit(".", 1)[-1] if "." in path else ""
    translated = translate_texts(raw)
    text = normalise_template(translated, suffix if suffix in {".phtml", ".php", ".html", ".liquid", ".twig"} else ".html")
    php_events = _php_condition_events(raw) if suffix in {".phtml", ".php"} else [(0, ())]
    php_offsets = [e[0] for e in php_events]
    ko_events = _ko_events(raw) if suffix == ".html" else [(0, ())]
    ko_offsets = [e[0] for e in ko_events]
    raw_line_starts = [0] + [m.end() for m in re.finditer(r"\n", raw)]
    text_line_starts = [0] + [m.end() for m in re.finditer(r"\n", text)]

    def raw_offset(pos_in_text: int) -> int:
        """Offsets differ between raw and normalised text; lines do not. Map via the line start."""
        line = bisect.bisect_right(text_line_starts, pos_in_text) - 1
        col = pos_in_text - text_line_starts[line]
        start = raw_line_starts[line] if line < len(raw_line_starts) else len(raw)
        return start + min(col, 400)

    masked, chunks = _masked(translated)
    masked_line_starts = [0] + [m.end() for m in re.finditer(r"\n", masked)]

    def raw_attrs(name: str, line: int, pos_in_text: int) -> Dict[str, str]:
        """The tag's attributes with the template code of computed values restored (same tag, found by its position
        among the tags of that name on the line)."""
        line_start = text_line_starts[line - 1]
        tag_re = re.compile(rf"<{re.escape(name)}(?![\w:.\-])", re.I)
        k = len(tag_re.findall(text, line_start, pos_in_text))
        if line - 1 >= len(masked_line_starts):
            return {}
        line_end = masked_line_starts[line] if line < len(masked_line_starts) else len(masked)
        hits = list(tag_re.finditer(masked, masked_line_starts[line - 1], line_end))
        if k >= len(hits):
            return {}
        got = _read_tag(masked, hits[k].end())
        if got is None:
            return {}
        attrs_m, _ = parse_attrs(got[0])
        return {key: _unmask(v, chunks) for key, v in attrs_m.items()}

    init_pairs = _x_magento_init(translated, masked, chunks) if "x-magento-init" in raw else []
    label_for: Dict[str, str] = {}
    elements: List[Dict[str, Any]] = []
    stack: List[Dict[str, Any]] = []  # open elements: tag, id, classes, form
    for m in TAG_OPEN.finditer(text):
        closing, name = m.group(1), m.group(2).lower()
        if closing:
            for k in range(len(stack) - 1, -1, -1):
                if stack[k]["tag"] == name:
                    del stack[k:]
                    break
            continue
        tag = _read_tag(text, m.end())
        if tag is None:
            continue
        body, end, self_closing = tag
        attrs, _spreads = parse_attrs(body)
        line = bisect.bisect_right(text_line_starts, m.start())  # 1-based: line starts at or before the tag
        el: Dict[str, Any] = {"line": line, "tag": name}
        for key in TESTID_ATTRS:
            v = _static(attrs.get(key))
            if v:
                el["testid"], el["testid_attr"] = v, key
                break
        for key, out in (("id", "id"), ("name", "name"), ("aria-label", "aria_label"), ("role", "role"), ("type", "type"),
                         ("title", "title"), ("placeholder", "placeholder"), ("value", "value"), ("for", "for")):
            v = _static(attrs.get(key))
            if v:
                el[out] = v
        if "href" in attrs:
            el["href"] = attrs["href"] if _static(attrs["href"]) else "(computed)"
        if attrs.get("method"):
            el["method"] = attrs["method"].upper()
        el["classes"] = _static_classes(attrs.get("class"))
        bind = attrs.get("data-bind") or ""
        if bind:
            el["data_bind"] = bind[:160]
        txt = _inner_text(text, end, name) if not self_closing else None
        if txt == "{{computed}}":
            el["text_computed"] = True
        elif txt:
            el["text"] = txt
        hidden = bool(_STYLE_HIDDEN.search(attrs.get("style") or ""))
        if hidden:
            el["hidden_initially"] = True
        conds = _conditions_at(php_events, php_offsets, raw_offset(m.start()))
        conds += [c for c in _conditions_at(ko_events, ko_offsets, raw_offset(m.start()))]
        for b in re.findall(r"\b(visible|if|ifnot)\s*:\s*([^,]+)", bind):
            conds.append(f"ko {b[0]}: {b[1].strip()}")
        if conds:
            el["shown_when"] = conds
        forms = [s for s in stack if s["tag"] == "form"]
        if forms and forms[-1].get("id"):
            el["form"] = "#" + forms[-1]["id"]
        anc: List[str] = []
        for s in reversed(stack):
            if s.get("id"):
                anc.append("#" + s["id"])
            else:
                css = _css_compound(s)
                if css:
                    anc.append(css)
            if len(anc) >= 5:
                break
        if anc:
            el["ancestors"] = anc
        if any(s.get("hidden_initially") for s in stack):
            el["inside_hidden"] = True
        el["depth"] = len(stack)
        label_text = None
        if name == "label" and txt and txt != "{{computed}}":
            label_text = txt
            if el.get("for"):
                label_for.setdefault(el["for"], txt)
        wrapping = [s["label_text"] for s in stack if s.get("label_text")]
        if wrapping and name in {"input", "select", "textarea"}:
            el["label"] = wrapping[-1]
        wanted = (name in TARGET_TAGS or el.get("id") or el.get("testid") or el.get("role") or el.get("aria_label")
                  or (el["classes"] and name not in SKIP_TAGS))
        if wanted and name not in {"script", "style"} and len(elements) < MAX_ELEMENTS:
            if name in {"input", "select", "textarea"} or any(k in attrs for k in _RAW_KEYS) or any(
                    k.startswith("aria-") for k in attrs):
                _enrich(el, name, attrs, raw_attrs(name, line, m.start()))
            elements.append(el)
        if name not in VOID and not self_closing:
            stack.append({"tag": name, "id": el.get("id"), "classes": el["classes"], "hidden_initially": hidden,
                          "label_text": label_text})
    for el in elements:
        if not el.get("label") and el.get("id") in label_for and el["tag"] in {"input", "select", "textarea"}:
            el["label"] = label_for[el["id"]]
        aliases = sorted({a for sel, a in init_pairs if _selector_hits(sel, el)})
        if aliases:
            el["mage_init"] = sorted(set(el.get("mage_init", [])) | set(aliases))
        el["locators"] = locators_for(el)
    return elements


_RAW_KEYS = ("action", "onclick", "data-mage-init", "data-validate", "required", "minlength", "maxlength", "min", "max",
             "step", "pattern", "autocomplete", "disabled")


def _selector_hits(selector: str, el: Dict[str, Any]) -> bool:
    """Does an x-magento-init selector (`#id`, `.class`, `tag.class`, `[data-role=x]`) name this element?"""
    sel = selector.strip()
    if not sel or sel == "*" or " " in sel or ">" in sel:
        return False
    c = _parse_compound(sel)
    return bool(c and (c["id"] or c["classes"] or c["attrs"]) and compound_matches(c, el))


def _enrich(el: Dict[str, Any], tag: str, attrs: Dict[str, str], raw: Dict[str, str]) -> None:
    """Attributes test design needs that are not locators: constraints, form action, click handler, JS widgets bound
    by `data-mage-init`, other aria-* states, disabled."""
    raw = raw or {}
    cons = field_constraints(tag, {**{k: v for k, v in attrs.items() if "{{" not in v}, **raw})
    if cons:
        el["constraints"] = cons
    if tag == "form" and "action" in attrs:
        el["action"] = re.sub(r"\s+", " ", raw.get("action", attrs.get("action", ""))).strip()
    if raw.get("onclick") or attrs.get("onclick"):
        el["onclick"] = re.sub(r"\s+", " ", raw.get("onclick") or attrs.get("onclick") or "").strip()[:200]
    init = raw.get("data-mage-init") or ""
    if init:
        keys = object_keys(init)
        aliases = sorted({k for d, k, _ in keys if d == 1})
        if aliases:
            el["mage_init"] = aliases
        sels = sorted({v for v in string_values(_MASK.sub("", init)) if _SELECTOR_VALUE.match(v.strip())})
        if sels:
            el["mage_init_selectors"] = sels
    aria = {}
    for k, v in sorted(attrs.items()):
        if k.startswith("aria-") and k != "aria-label":
            aria[k[5:]] = v if _static(v) else "(computed)"
    if aria:
        el["aria"] = aria
    if "disabled" in attrs:
        el["disabled"] = True


def scan_file(repo: Any, path: str) -> Optional[List[Dict[str, Any]]]:
    lines = repo.lines(path)
    if lines is None:
        return None
    return scan_text("\n".join(lines) + "\n", path)


# ----------------------------------------------------------------------------------------------------------------------
# matching a Playwright locator string against scanned elements (used by the code checks)
# ----------------------------------------------------------------------------------------------------------------------
_CALL = re.compile(r"\.?(locator|getByRole|getByText|getByPlaceholder|getByLabel|getByTestId|getByTitle|first|last|nth|filter)"
                   r"\(\s*((?:'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|`[^`]*`)?)\s*(?:,\s*\{([^}]*)\})?\s*\)")
_NAME_OPT = re.compile(r"name\s*:\s*(['\"`])(.*?)\1")
_COMPOUND = re.compile(r"([a-zA-Z][\w-]*)?((?:#[\w-]+|\.[\w-]+|\[[^\]]+\]|:[\w-]+(?:\([^)]*\))?)*)")


def _unq(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] in "'\"`" and s[-1] == s[0]:
        s = s[1:-1]
    return s.replace("\\'", "'").replace('\\"', '"')


def parse_locator(pw: str) -> List[Dict[str, Any]]:
    """`page.locator('#f').getByRole('button', { name: 'Go' })` -> [{call: locator, arg: '#f'}, {call: getByRole, ...}]."""
    s = (pw or "").strip()
    s = re.sub(r"^(?:await\s+)?page", "", s)
    out: List[Dict[str, Any]] = []
    pos = 0
    while pos < len(s):
        m = _CALL.match(s, pos)
        if not m:
            break
        step: Dict[str, Any] = {"call": m.group(1), "arg": _unq(m.group(2) or "")}
        if m.group(3):
            nm = _NAME_OPT.search(m.group(3))
            if nm:
                step["name"] = nm.group(2)
            step["exact"] = "exact: true" in m.group(3).replace(" ", " ")
        out.append(step)
        pos = m.end()
    if not out and s and not s.startswith("."):  # a bare CSS selector
        out.append({"call": "locator", "arg": _unq(s)})
    return out


def _parse_compound(sel: str) -> Optional[Dict[str, Any]]:
    m = _COMPOUND.fullmatch(sel.strip())
    if not m:
        return None
    parts = m.group(2) or ""
    out: Dict[str, Any] = {"tag": (m.group(1) or "").lower() or None, "id": None, "classes": [], "attrs": {}}
    for a in re.findall(r"#[\w-]+|\.[\w-]+|\[[^\]]+\]|:[\w-]+(?:\([^)]*\))?", parts):
        if a.startswith("#"):
            out["id"] = a[1:]
        elif a.startswith("."):
            out["classes"].append(a[1:])
        elif a.startswith("["):
            am = re.match(r"\[\s*([\w:-]+)\s*(?:[~|^$*]?=\s*(['\"]?)(.*?)\2)?\s*\]", a)
            if am:
                out["attrs"][am.group(1).lower()] = am.group(3) if am.group(3) is not None else True
        else:
            out.setdefault("pseudo", []).append(a)
    return out


def _el_attr(el: Dict[str, Any], key: str) -> Optional[str]:
    mapping = {"aria-label": "aria_label", "data-testid": "testid"}
    if key in TESTID_ATTRS:
        return el.get("testid") if el.get("testid_attr") == key else None
    return el.get(mapping.get(key, key))


def compound_matches(c: Dict[str, Any], el: Dict[str, Any]) -> bool:
    if c["tag"] and c["tag"] != el["tag"]:
        return False
    if c["id"] and c["id"] != el.get("id"):
        return False
    if any(cl not in el.get("classes", []) for cl in c["classes"]):
        return False
    for k, v in c["attrs"].items():
        have = _el_attr(el, k)
        if k == "type" and have is None and el["tag"] == "button":
            have = "submit"
        if have is None:
            return False
        if v is not True and have != v:
            return False
    return True


def _ancestor_ok(c: Dict[str, Any], el: Dict[str, Any], elements: List[Dict[str, Any]]) -> bool:
    """Is some ancestor of `el` described by compound `c`? Ancestors are known by id or class only."""
    for a in el.get("ancestors", []) + ([el["form"]] if el.get("form") else []):
        ac = _parse_compound(a)
        if ac is None:
            continue
        if c["id"] and c["id"] == ac["id"]:
            return True
        if not c["id"] and c["classes"] and all(cl in ac["classes"] for cl in c["classes"]):
            return True
    if c["id"]:  # a wrapper outside this file (a parent template): only when no element here has that id and the
        # element is not inside a form of this file (forms do not nest, so another form id cannot be its ancestor)
        return not el.get("form") and not any(e.get("id") == c["id"] for e in elements)
    return False


def _name_match(want: str, have: Optional[str], exact: bool) -> bool:
    if not have:
        return False
    w, h = re.sub(r"\s+", " ", want).strip().lower(), re.sub(r"\s+", " ", have).strip().lower()
    if "%1" in h:  # a pattern such as "%1 Products"
        return re.fullmatch(re.escape(h).replace("%1", ".+"), w) is not None
    return w == h if exact else w in h


def _matches_step(step: Dict[str, Any], el: Dict[str, Any]) -> bool:
    call, arg = step["call"], step.get("arg") or ""
    if call == "locator":
        comps = [x for x in re.split(r"\s*>\s*|\s+", arg.strip()) if x]
        if not comps:
            return False
        last = _parse_compound(comps[-1])
        return last is not None and compound_matches(last, el)
    if call == "getByRole":
        if _role(el) != arg:
            return False
        if "name" not in step:
            return True
        name = accessible_name(el)
        if name is None and el.get("text_computed"):  # e.g. a link per letter, `<?= $char ?>`: any name can match
            return True
        return _name_match(step["name"], name, step.get("exact", False))
    if call == "getByText":
        return _name_match(arg, el.get("text"), step.get("exact", False))
    if call == "getByPlaceholder":
        return _name_match(arg, el.get("placeholder"), step.get("exact", False))
    if call == "getByLabel":  # Playwright: aria-label, or the text of the field's <label>
        return (_name_match(arg, el.get("aria_label"), step.get("exact", False))
                or _name_match(arg, el.get("label"), step.get("exact", False)))
    if call == "getByTestId":
        return el.get("testid") == arg
    if call == "getByTitle":
        return _name_match(arg, el.get("title"), step.get("exact", False))
    return False


def match_locator(pw: str, elements: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Which scanned elements a locator string reaches. The last real step picks the element; earlier `locator(...)` steps
    must be its ancestors (by id or class). Returns {"matches": [elements], "parsed": bool, "scoped": bool}."""
    steps = [s for s in parse_locator(pw) if s["call"] not in {"first", "last", "nth", "filter"}]
    if not steps:
        return {"matches": [], "parsed": False, "scoped": False}
    last = steps[-1]
    scopes: List[Dict[str, Any]] = []
    for s in steps[:-1]:
        if s["call"] == "locator":
            for comp in [x for x in re.split(r"\s*>\s*|\s+", s["arg"].strip()) if x]:
                pc = _parse_compound(comp)
                if pc:
                    scopes.append(pc)
    if last["call"] == "locator":  # descendant combinators inside one CSS string are scopes too
        comps = [x for x in re.split(r"\s*>\s*|\s+", last["arg"].strip()) if x]
        for comp in comps[:-1]:
            pc = _parse_compound(comp)
            if pc:
                scopes.append(pc)
    hits = [el for el in elements if _matches_step(last, el) and all(_ancestor_ok(sc, el, elements) for sc in scopes)]
    return {"matches": hits, "parsed": True, "scoped": bool(scopes)}
