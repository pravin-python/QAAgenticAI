from __future__ import annotations

"""
Phase 5C, signal 1: UI selector and form-constraint extractor (deterministic, no LLM).

Reads the templates and components of a repository (Magento `.phtml` and Knockout `.html`, Shopify `.liquid`,
WordPress theme `.php`, Laravel `.blade.php`, Django/Angular `.html`, Twig, React `.jsx`/`.tsx`, Vue `.vue`) and stores, in
`kg_nodes` properties and edge properties:

  * the locators a test can use: `data-testid` (also `data-test`, `data-cy`, `data-qa`), `id`, `name`, `aria-label`, `role`;
  * each form's `action` URL (resolved against the extracted routes when possible) and method;
  * each field's validation constraints (`required`, `type`, `minlength`, `maxlength`, `min`, `max`, `step`, `pattern`,
    Magento `data-validate` / `validate-*` classes, react-hook-form `register()` rules, vee-validate pipes).

Graph shape (so `graph("wiring", <form>)` returns inputs, rules and submit endpoint together):

    template/file --renders_form--> ui_form --has_field--> ui_field      (edge properties carry the constraints)
                                    ui_form --submits_to--> ui_endpoint   (the action URL, EXTRACTED)
                                    ui_form --submits_to--> <controller>  (only when a route in the graph matches, INFERRED)

Everything here is static. A value that contains template code (`<?= ... ?>`, `{{ ... }}`) is never used as a locator.
"""

import html
import json
import re
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from src.ingestion.wiring_common import WiringContext

MAX_FIELDS_PER_FORM = 60
MAX_ELEMENTS_PER_FILE = 60
MAX_TAG_CHARS = 4000
TESTID_ATTRS = ("data-testid", "data-test-id", "data-test", "data-cy", "data-qa", "data-automation-id")
FIELD_TAGS = {"input", "select", "textarea"}
COMPONENT_FIELDS = {"input", "textfield", "select", "textarea", "checkbox", "radio", "field", "form.item", "formcontrol", "inputtext",
                    "inputnumber", "datepicker", "switch", "autocomplete", "combobox", "formfield", "inputfield"}
DYNAMIC = "{{"

TAG_OPEN = re.compile(r"<(/?)([A-Za-z][\w:.\-]*)")
PHP_CHUNK = re.compile(r"<\?(?:php|=)?.*?\?>", re.S)
BLADE_RAW = re.compile(r"\{!!.*?!!\}", re.S)
CURLY = re.compile(r"\{\{(?!url:|route:|liquid:|csrf\}\}|dyn\}\}).*?\}\}", re.S)
PERCENT = re.compile(r"\{%.*?%\}", re.S)
BLADE_DIRECTIVE = re.compile(r"@(csrf|method\(\s*['\"](\w+)['\"]\s*\))")
FETCH_CALL = re.compile(
    r"""\b(?:fetch|axios(?:\.(?P<ax>get|post|put|patch|delete))?|(?:api|apiClient|http|client|\$http|\$axios)\.(?P<verb>get|post|put|patch|delete))\s*(?:<[^>]*>)?\(\s*(?P<q>[`'"])(?P<url>/[^`'"\s?]*)(?P=q)(?P<rest>[^;]{0,200})""")
REGISTER_CALL = re.compile(r"register\(\s*['\"]([\w.\-\[\]]+)['\"]\s*(?:,\s*\{(.*?)\})?\s*\)", re.S)
CONSTRAINT_KEYS = {"required": "required", "minlength": "minlength", "maxlength": "maxlength", "min": "min", "max": "max",
                   "pattern": "pattern", "step": "step"}
LIQUID_FORMS = {  # documented Shopify form tag conventions: type -> (path, method)
    "product": ("/cart/add", "POST"), "cart": ("/cart", "POST"), "contact": ("/contact", "POST"),
    "customer_login": ("/account/login", "POST"), "create_customer": ("/account", "POST"),
    "recover_customer_password": ("/account/recover", "POST"), "reset_customer_password": ("/account/reset", "POST"),
    "activate_customer_password": ("/account/activate", "POST"), "customer_address": ("/account/addresses", "POST"),
    "storefront_password": ("/password", "POST"), "localization": ("/localization", "POST"),
}
SAMPLE_BY_TYPE = {"email": "qa.user@example.com", "tel": "5551234567", "number": "1", "url": "https://example.com", "password": "Test#12345",
                  "date": "2030-01-15", "time": "10:30", "checkbox": "on", "month": "2030-01", "week": "2030-W03", "color": "#336699"}


# ----------------------------------------------------------------------
# pre-processing: template code becomes opaque tokens, newlines are kept so line numbers stay exact
# ----------------------------------------------------------------------
def _keep_lines(token: str, original: str) -> str:
    return token + "\n" * original.count("\n")


def _php_token(match: "re.Match[str]") -> str:
    chunk = match.group(0)
    if re.search(r"wp_nonce_field|csrf_field|csrf_token|getBlockHtml\(\s*['\"]formkey|form_key|formKey", chunk):
        return _keep_lines("{{csrf}}", chunk)
    url = re.search(r"getUrl\(\s*['\"]([^'\"]+)['\"]|getBaseUrl\(\)\s*\.\s*['\"]([^'\"]+)['\"]", chunk)
    if url:
        return _keep_lines("{{url:" + (url.group(1) or url.group(2)) + "}}", chunk)
    admin = re.search(r"admin_url\(\s*['\"]([^'\"]+)['\"]", chunk)
    if admin:
        return _keep_lines("{{url:/wp-admin/" + admin.group(1) + "}}", chunk)
    rest = re.search(r"rest_url\(\s*['\"]([^'\"]+)['\"]", chunk)
    if rest:
        return _keep_lines("{{url:/wp-json/" + rest.group(1).lstrip("/") + "}}", chunk)
    route = re.search(r"\broute\(\s*['\"]([^'\"]+)['\"]", chunk)
    if route:
        return _keep_lines("{{route:" + route.group(1) + "}}", chunk)
    plain = re.search(r"(?:site_url|home_url|url|action)\(\s*['\"]([^'\"]+)['\"]", chunk)
    if plain:
        return _keep_lines("{{url:" + plain.group(1) + "}}", chunk)
    return _keep_lines("{{dyn}}", chunk)


def _curly_token(match: "re.Match[str]") -> str:
    chunk = match.group(0)
    route = re.search(r"\broute\(\s*['\"]([^'\"]+)['\"]", chunk)
    if route:
        return _keep_lines("{{route:" + route.group(1) + "}}", chunk)
    url = re.search(r"\b(?:url|action|path)\(\s*['\"]([^'\"]+)['\"]", chunk)
    if url:
        return _keep_lines("{{url:" + url.group(1) + "}}", chunk)
    return _keep_lines("{{dyn}}", chunk)


def _percent_token(match: "re.Match[str]") -> str:
    chunk = match.group(0)
    if "csrf_token" in chunk:
        return _keep_lines("{{csrf}}", chunk)
    form = re.match(r"\{%-?\s*form\s+['\"](\w+)['\"]", chunk)
    if form:
        return _keep_lines(f'<form data-liquid-form="{form.group(1)}" action="{{{{liquid:{form.group(1)}}}}}" method="post">', chunk)
    if re.match(r"\{%-?\s*endform\b", chunk):
        return _keep_lines("</form>", chunk)
    url = re.match(r"\{%-?\s*url\s+['\"]([^'\"]+)['\"]", chunk)
    if url:
        return _keep_lines("{{route:" + url.group(1) + "}}", chunk)
    return _keep_lines("", chunk)


def normalise_template(text: str, suffix: str) -> str:
    """Replace server-side template code by opaque tokens. JSX / Vue keep their braces (attribute expressions are read later)."""
    if suffix in {".jsx", ".tsx", ".vue", ".js", ".ts"}:
        return text
    out = text
    if suffix in {".phtml", ".php"}:
        out = PHP_CHUNK.sub(_php_token, out)
    if suffix.endswith(".blade.php"):
        out = BLADE_RAW.sub(_curly_token, out)
        out = BLADE_DIRECTIVE.sub(lambda m: _keep_lines("{{csrf}}" if m.group(1) == "csrf" else f'<input type="hidden" name="_method" value="{m.group(2)}">', m.group(0)), out)
    if suffix in {".liquid", ".html", ".twig"} or suffix.endswith(".blade.php"):
        out = PERCENT.sub(_percent_token, out)
    out = CURLY.sub(_curly_token, out)
    return out


# ----------------------------------------------------------------------
# tag scanner (tolerates JSX braces, quotes holding '>' and template tokens)
# ----------------------------------------------------------------------
def _read_tag(text: str, pos: int) -> Optional[Tuple[str, int, bool]]:
    """From just after `<name`, return (attribute text, index after '>', self_closing) or None."""
    i, n, depth, quote = pos, len(text), 0, ""
    limit = min(n, pos + MAX_TAG_CHARS)
    while i < limit:
        c = text[i]
        if quote:
            if c == quote and text[i - 1] != "\\":
                quote = ""
        elif c in "\"'`":
            quote = c
        elif c == "{":
            depth += 1
        elif c == "}":
            depth = max(0, depth - 1)
        elif c == ">" and depth == 0:
            body = text[pos:i]
            return body, i + 1, body.rstrip().endswith("/")
        elif c == "<" and depth == 0 and i > pos and text[i : i + 2] != "<?":
            return None  # a new tag starts before this one closed: not a real tag
        i += 1
    return None


def _balanced_braces(s: str, i: int) -> int:
    depth, quote = 0, ""
    while i < len(s):
        c = s[i]
        if quote:
            if c == quote and s[i - 1] != "\\":
                quote = ""
        elif c in "\"'`":
            quote = c
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return len(s) - 1


def parse_attrs(body: str) -> Tuple[Dict[str, str], List[str]]:
    """Attributes of a start tag as {lower-case name: value} plus raw `{...spread}` expressions (JSX)."""
    attrs: Dict[str, str] = {}
    spreads: List[str] = []
    i, n = 0, len(body)
    while i < n:
        while i < n and (body[i].isspace() or body[i] == "/"):
            i += 1
        if i >= n:
            break
        if body[i] == "{":  # {...spread}
            end = _balanced_braces(body, i)
            spreads.append(body[i + 1 : end])
            i = end + 1
            continue
        m = re.match(r"[^\s=/>\"'{}]+", body[i:])
        if not m:
            i += 1
            continue
        name = m.group(0)
        i += m.end()
        j = i
        while j < n and body[j].isspace():
            j += 1
        value = ""
        if j < n and body[j] == "=":
            j += 1
            while j < n and body[j].isspace():
                j += 1
            if j < n and body[j] in "\"'":
                q = body[j]
                end = body.find(q, j + 1)
                end = n if end == -1 else end
                value, i = body[j + 1 : end], end + 1
            elif j < n and body[j] == "{":
                end = _balanced_braces(body, j)
                value, i = "{" + body[j + 1 : end] + "}", end + 1
            else:
                m2 = re.match(r"[^\s>]+", body[j:])
                value = m2.group(0) if m2 else ""
                i = j + (m2.end() if m2 else 0)
        key = name.lower()
        key = re.sub(r"^(?:v-bind:|:)", "", key)
        key = {"classname": "class", "htmlfor": "for", "maxlength": "maxlength", "minlength": "minlength"}.get(key, key)
        if key.startswith(("@", "v-on:", "x-on:")):
            if "submit" in key:
                attrs["@submit"] = value
            continue
        attrs[key] = html.unescape(value.strip())
    return attrs, spreads


def _static(value: Optional[str]) -> Optional[str]:
    """A literal attribute value, or None when it is empty or computed (template token, JSX expression)."""
    if value is None:
        return None
    v = value.strip()
    if not v or DYNAMIC in v or v.startswith("{") or "<?" in v:
        return None
    return v


def _number(value: Optional[str]) -> Optional[Any]:
    v = _static(value) if value is not None else None
    if v is None and value is not None:
        m = re.fullmatch(r"\{\s*(-?\d+(?:\.\d+)?)\s*\}", value.strip())
        v = m.group(1) if m else None
    if v is None:
        return None
    try:
        f = float(v)
    except ValueError:
        return None
    return int(f) if f.is_integer() else f


# ----------------------------------------------------------------------
# constraints and locators
# ----------------------------------------------------------------------
def _validators(attrs: Dict[str, str]) -> Dict[str, Any]:
    """Magento `data-validate`, `validate-*` / `required-entry` classes and vee-validate pipes."""
    found: Dict[str, Any] = {}
    raw = attrs.get("data-validate") or ""
    if raw and DYNAMIC not in raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                found.update({str(k): v for k, v in data.items()})
        except ValueError:
            for k, v in re.findall(r"""['"]?([\w\-]+)['"]?\s*:\s*([^,}]+)""", raw):
                v = v.strip().strip("'\"")
                found[k] = True if v == "true" else False if v == "false" else (int(v) if v.isdigit() else v)
    for token in (attrs.get("class") or "").split():
        if token == "required-entry" or token.startswith("validate-"):
            found.setdefault(token, True)
    pipe = attrs.get("v-validate") or attrs.get("rules") or ""
    pipe = pipe.strip().strip("'\"")
    if pipe and "|" in pipe or re.fullmatch(r"[\w:,\-]+", pipe or "") and pipe and not pipe.startswith("{"):
        for part in pipe.split("|"):
            key, _, arg = part.partition(":")
            if key:
                found.setdefault(key, arg or True)
    return found


def _rules_from_object(body: str) -> Dict[str, Any]:
    """react-hook-form / antd style rule objects: `required: true, maxLength: 20, pattern: /x/`."""
    rules: Dict[str, Any] = {}
    if re.search(r"\brequired\b\s*:\s*(?!false)", body):
        rules["required"] = True
    for key in ("minLength", "maxLength", "min", "max"):
        m = re.search(rf"\b{key}\b\s*:\s*(?:\{{\s*value\s*:\s*)?(-?\d+(?:\.\d+)?)", body)
        if m:
            rules[key.lower()] = float(m.group(1)) if "." in m.group(1) else int(m.group(1))
    m = re.search(r"\bpattern\b\s*:\s*(?:\{\s*value\s*:\s*)?/((?:\\/|[^/])+)/", body)
    if m:
        rules["pattern"] = m.group(1)
    return rules


def _constraints(tag: str, attrs: Dict[str, str], spreads: List[str]) -> Dict[str, Any]:
    c: Dict[str, Any] = {}
    typ = (_static(attrs.get("type")) or ("select" if tag == "select" else "textarea" if tag == "textarea" else "text")).lower()
    c["type"] = typ
    if "required" in attrs or (attrs.get("aria-required") or "").lower() == "true":
        c["required"] = True
    for key in ("minlength", "maxlength", "min", "max", "step"):
        if key in attrs:
            num = _number(attrs.get(key))
            if num is not None:
                c[key] = num
    pattern = _static(attrs.get("pattern"))
    if pattern:
        c["pattern"] = pattern
    for key in ("readonly", "disabled", "multiple"):
        if key in attrs:
            c[key] = True
    if attrs.get("autocomplete") and _static(attrs.get("autocomplete")):
        c["autocomplete"] = attrs["autocomplete"]
    props = attrs.get("inputprops") or ""
    if props:
        for k, v in _rules_from_object(props).items():
            c.setdefault(k, v)
    if attrs.get("rules", "").startswith("{"):
        for k, v in _rules_from_object(attrs["rules"]).items():
            c.setdefault(k, v)
    for spread in spreads:
        m = REGISTER_CALL.search(spread)
        if m and m.group(2):
            for k, v in _rules_from_object(m.group(2)).items():
                c.setdefault(k, v)
    v = _validators(attrs)
    if v:
        c["validators"] = v
        if v.get("required") is True or v.get("required-entry"):
            c["required"] = True
        for key in ("maxlength", "minlength", "max", "min"):
            raw_val = v.get(key)
            num_val: Optional[Any] = None
            if isinstance(raw_val, (int, float)):
                num_val = raw_val
            elif isinstance(raw_val, str) and re.fullmatch(r"-?\d+(?:\.\d+)?", raw_val.strip()):
                fval = float(raw_val.strip())
                num_val = int(fval) if fval.is_integer() else fval
            if num_val is not None:
                target_key = key
                if key in {"max", "min"} and typ in {"text", "email", "password", "textarea", "search"} and f"{key}length" not in c:
                    target_key = f"{key}length"
                c.setdefault(target_key, num_val)
        if ("validate-email" in v or "email" in v) and typ == "text":
            c["format"] = "email"
    return c


LABEL_FOR = re.compile(r"<label\b([^>]*?)>(.*?)</label\s*>", re.I | re.S)
INPUT_ROLES = {"text": "textbox", "email": "textbox", "tel": "textbox", "url": "textbox", "search": "searchbox", "number": "spinbutton",
               "checkbox": "checkbox", "radio": "radio", "range": "slider", "button": "button", "submit": "button", "reset": "button"}
# Playwright's preferred order, user-facing first: role+name, label, test id, placeholder, `name` attribute, then CSS (id) and a bare role.
# A CSS class is never a locator here: themes rename classes, so a class-based test breaks on the next theme update.
LOCATOR_PRIORITY = ("role", "label", "testid", "placeholder", "name", "id", "role-only")


def _q(value: str) -> str:
    """A single-quoted JS string literal."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'").replace("\n", " ") + "'"


def collect_labels(text: str) -> Dict[str, str]:
    """`<label for="id">Visible text</label>` -> {id: text}. Only static text counts; nested tags are stripped."""
    out: Dict[str, str] = {}
    for m in LABEL_FOR.finditer(text):
        target = parse_attrs(m.group(1))[0].get("for")
        label = _static(html.unescape(re.sub(r"<[^>]+>", " ", m.group(2))))
        label = re.sub(r"\s+", " ", label).strip(" *:") if label else None
        if target and _static(target) and label:
            out.setdefault(target.strip(), label)
    return out


def element_text(text: str, pos: int, tag: str) -> Optional[str]:
    """Static visible text of `<tag ...>TEXT</tag>` starting just after the start tag (None when computed or nested markup)."""
    end = re.search(rf"</{tag}\s*>", text[pos : pos + 400], re.I)
    if not end:
        return None
    inner = text[pos : pos + end.start()]
    if "<" in inner:
        return None
    value = _static(html.unescape(inner))
    return re.sub(r"\s+", " ", value).strip() if value else None


def _implicit_role(tag: str, attrs: Dict[str, str]) -> Optional[str]:
    if tag == "button":
        return "button"
    if tag == "select":
        return "combobox"
    if tag == "textarea":
        return "textbox"
    if tag == "input":
        return INPUT_ROLES.get((_static(attrs.get("type")) or "text").lower())  # password and hidden have no ARIA role
    return None


def _locators(tag: str, attrs: Dict[str, str], spreads: List[str], label: Optional[str] = None, text: Optional[str] = None) -> Dict[str, Any]:
    """Every static locator an element offers and the preferred one. Computed values are skipped.

    `label` is the text of a `<label for=...>`, `text` the visible text of a button: both are accessible names."""
    loc: Dict[str, Any] = {}
    for key in TESTID_ATTRS:
        v = _static(attrs.get(key))
        if v:
            loc["testid"], loc["testid_attr"] = v, key
            break
    for key, out in (("id", "id"), ("name", "name"), ("aria-label", "aria_label"), ("role", "role"), ("placeholder", "placeholder")):
        v = _static(attrs.get(key))
        if v:
            loc[out] = v
    if "name" not in loc:
        for spread in spreads:
            m = REGISTER_CALL.search(spread)
            if m:
                loc["name"] = m.group(1)
    accessible = loc.get("aria_label") or _static(label) or _static(text)
    if label and _static(label):
        loc["label"] = label
    if text and _static(text):
        loc["text"] = text
    role = loc.get("role") or _implicit_role(tag, attrs)
    options: List[Dict[str, Any]] = []
    if role and accessible:  # tier 1: what a user (and a screen reader) sees
        options.append({"kind": "role", "css": f'[aria-label="{loc["aria_label"]}"]' if "aria_label" in loc else None,
                        "playwright": f"page.getByRole({_q(role)}, {{ name: {_q(accessible)} }})"})
    if "aria_label" in loc or "label" in loc:
        field_label = loc.get("aria_label") or loc["label"]
        if tag in FIELD_TAGS or "aria_label" in loc:
            options.append({"kind": "label", "css": f'[aria-label="{loc["aria_label"]}"]' if "aria_label" in loc else None,
                            "playwright": f"page.getByLabel({_q(field_label)})"})
    if "testid" in loc:  # tier 2
        css = f'[{loc["testid_attr"]}="{loc["testid"]}"]'
        pw = f"page.getByTestId({_q(loc['testid'])})" if loc["testid_attr"] == "data-testid" else f"page.locator({_q(css)})"
        options.append({"kind": "testid", "css": css, "playwright": pw})
    if "placeholder" in loc and tag in FIELD_TAGS:
        options.append({"kind": "placeholder", "css": f'{tag}[placeholder="{loc["placeholder"]}"]', "playwright": f"page.getByPlaceholder({_q(loc['placeholder'])})"})
    if "name" in loc:  # tier 3
        css = f'{tag}[name="{loc["name"]}"]' if tag in FIELD_TAGS else f'[name="{loc["name"]}"]'
        options.append({"kind": "name", "css": css, "playwright": f"page.locator({_q(css)})"})
    if "id" in loc:  # tier 4: CSS, only when nothing above exists
        options.append({"kind": "id", "css": f"#{loc['id']}", "playwright": f"page.locator({_q('#' + loc['id'])})"})
    if "role" in loc and not any(o["kind"] == "role" for o in options):  # a role without a name matches several elements
        options.append({"kind": "role-only", "css": f'[role="{loc["role"]}"]', "playwright": f"page.getByRole({_q(loc['role'])})"})
    if options:
        for rank, opt in enumerate(options):
            opt["tier"] = LOCATOR_PRIORITY.index(opt["kind"])
            opt["rank"] = rank
        loc["options"] = options
        loc["best_kind"] = options[0]["kind"]
        loc["best_playwright"] = options[0]["playwright"]
        loc["best"] = next((o["css"] for o in options if o["css"]), None)  # the CSS form is only for the wiki, never preferred over the Playwright one
    return loc


def sample_valid_value(field: Dict[str, Any]) -> str:
    """A value that satisfies the field's own constraints (used for generated happy-path steps)."""
    c = field.get("constraints", {})
    if c.get("options"):
        return str(c["options"][0])
    typ = c.get("type", "text")
    value = SAMPLE_BY_TYPE.get(typ)
    if value is None:
        value = "qa-sample"
        if c.get("format") == "email":
            value = SAMPLE_BY_TYPE["email"]
    numeric_rule = any(k in (c.get("validators") or {}) for k in ("validate-digits", "validate-number", "validate-zero-or-greater", "validate-greater-than-zero"))
    if typ == "number" or numeric_rule or isinstance(c.get("min"), (int, float)) and typ in {"range", "number"}:
        low, high = c.get("min"), c.get("max")
        value = str(low if low is not None else (high if high is not None else 1))
    minlen = c.get("minlength")
    if isinstance(minlen, int) and len(value) < minlen and typ in {"text", "textarea", "password", "search"}:
        value = (value * (minlen // len(value) + 1))[:minlen]
    maxlen = c.get("maxlength")
    if isinstance(maxlen, int) and len(value) > maxlen > 0:
        value = value[:maxlen]
    return value


def boundary_values(field: Dict[str, Any]) -> List[Dict[str, str]]:
    """Invalid / boundary inputs derived from the declared constraints only (nothing is guessed)."""
    c = field.get("constraints", {})
    cases: List[Dict[str, str]] = []
    if c.get("required"):
        cases.append({"input": "(empty)", "expect": "rejected: field is required"})
    if isinstance(c.get("maxlength"), int):
        n = c["maxlength"]
        cases += [{"input": f"{n} characters", "expect": "accepted (at maxlength)"}, {"input": f"{n + 1} characters", "expect": "rejected (beyond maxlength)"}]
    if isinstance(c.get("minlength"), int) and c["minlength"] > 0:
        n = c["minlength"]
        cases += [{"input": f"{n} characters", "expect": "accepted (at minlength)"}, {"input": f"{n - 1} characters", "expect": "rejected (below minlength)"}]
    if isinstance(c.get("min"), (int, float)):
        cases += [{"input": str(c["min"]), "expect": "accepted (at min)"}, {"input": str(c["min"] - 1), "expect": "rejected (below min)"}]
    if isinstance(c.get("max"), (int, float)):
        cases += [{"input": str(c["max"]), "expect": "accepted (at max)"}, {"input": str(c["max"] + 1), "expect": "rejected (beyond max)"}]
    if c.get("pattern"):
        cases.append({"input": "a value that does not match the pattern", "expect": f"rejected by pattern {c['pattern']}"})
    if c.get("type") == "email" or c.get("format") == "email":
        cases.append({"input": "not-an-email", "expect": "rejected: invalid email"})
    return cases


# ----------------------------------------------------------------------
# endpoint resolution against what the other extractors found
# ----------------------------------------------------------------------
def norm_path(raw: str) -> str:
    p = re.sub(r"^[a-z]+://[^/]+", "", (raw or "").strip(), flags=re.I)
    p = p.split("?", 1)[0].split("#", 1)[0]
    p = re.sub(r"\{[^}]*\}|<[^>]*>|:[A-Za-z_]\w*|\$\{[^}]*\}|\[[^\]]+\]", "*", p)
    return "/" + p.strip("/").lower()


class EndpointIndex:
    """Normalised path (and Laravel route name) -> (method, handler node id or None, handler text, declaring span)."""

    def __init__(self, ctx: WiringContext) -> None:
        self.by_path: Dict[str, List[Dict[str, Any]]] = {}
        self.by_name: Dict[str, Dict[str, Any]] = {}
        routes_to: Dict[str, str] = {}
        for e in ctx.edges.values():
            if e["kind"] == "routes_to":
                routes_to.setdefault(e["src"], e["dst"])
        for nid, n in ctx.nodes.items():
            props = n["properties"]
            url = props.get("uri") or props.get("url")
            if n["node_kind"] in {"lv_route", "dj_route", "sf_route", "sw_route"} and url:
                item = {"method": (props.get("method") or "ANY").upper(), "node": routes_to.get(nid), "route_node": nid,
                        "handler": routes_to.get(nid), "span": ctx.span(n.get("source_path"), n.get("line_start"))}
                self.by_path.setdefault(norm_path(url), []).append(item)
                if props.get("route_name"):
                    self.by_name[props["route_name"]] = item
        for e in ctx.edges.values():
            if e["kind"] == "routes_to" and (e["props"].get("url") or e["props"].get("path_url")):
                url = e["props"].get("url") or e["props"].get("path_url")
                item = {"method": "ANY", "node": e["dst"], "route_node": e["src"], "handler": e["dst"], "span": ctx.span(e.get("path"), e.get("line"))}
                self.by_path.setdefault(norm_path(url), []).append(item)
        for f in ctx.facts:
            if f.get("fact_type") != "endpoint":
                continue
            method, _, path = (f.get("subject_key") or "").partition(" ")
            if path:
                val = f.get("object_value") if isinstance(f.get("object_value"), dict) else {}
                handler = val.get("handler") or val.get("controller")
                item = {"method": method.upper(), "node": None, "route_node": None, "handler": handler, "span": f.get("evidence_span")}
                self.by_path.setdefault(norm_path(path), []).append(item)

    def lookup(self, path: str, method: str) -> Optional[Dict[str, Any]]:
        key = norm_path(path)
        candidates = self.by_path.get(key) or self.by_path.get(key.rstrip("/") + "/index") or []
        if not candidates and key.count("/") == 2:  # Magento `module/controller` means `module/controller/index`
            candidates = self.by_path.get(key + "/index", [])
        if not candidates:
            return None
        for c in candidates:
            if c["method"] in {method.upper(), "ANY"}:
                return c
        return candidates[0]


# ----------------------------------------------------------------------
# per-file extraction
# ----------------------------------------------------------------------
def _file_kind(rel: str) -> Optional[str]:
    low = rel.lower()
    if low.endswith(".blade.php"):
        return ".blade.php"
    for suffix in (".phtml", ".liquid", ".vue", ".jsx", ".tsx", ".twig", ".html", ".php"):
        if low.endswith(suffix):
            return suffix
    return None


def _wanted(rel: str, suffix: str, frameworks: Set[str]) -> bool:
    low = rel.lower()
    if suffix == ".phtml":
        return "magento2" in frameworks
    if suffix == ".blade.php":
        return "laravel" in frameworks
    if suffix == ".liquid":
        return "shopify" in frameworks
    if suffix == ".php":
        return "wordpress" in frameworks and "/vendor/" not in low and not low.startswith(("vendor/", "wp-admin/", "wp-includes/"))
    if suffix in {".vue", ".jsx", ".tsx"}:
        return bool(frameworks & {"react", "nextjs", "vue", "angular", "express", "nestjs"})
    if suffix == ".twig":
        return bool(frameworks & {"symfony", "shopware6"})
    if suffix == ".html":
        if "magento2" in frameworks:
            return "/web/template/" in low or "/templates/" in low
        return bool(frameworks & {"django", "flask", "angular", "vue", "react", "nextjs", "laravel"}) and "node_modules" not in low
    return False


def _hidden_method(fields: List[Dict[str, Any]]) -> Optional[str]:
    for f in fields:
        if f["locators"].get("name") in {"_method", "x-http-method-override"} and f.get("value"):
            return f["value"].upper()
    return None


def _api_calls(text: str) -> List[Dict[str, Any]]:
    calls = []
    for m in FETCH_CALL.finditer(text):
        method = (m.group("ax") or m.group("verb") or "").upper()
        if not method:
            mm = re.search(r"method\s*:\s*['\"](\w+)['\"]", m.group("rest") or "")
            method = mm.group(1).upper() if mm else ("GET" if m.group(0).startswith("fetch") else "GET")
        calls.append({"method": method, "url": m.group("url"), "line": text.count("\n", 0, m.start()) + 1})
    return calls


def extract_ui_selectors(ctx: WiringContext, frameworks: Iterable[str]) -> Dict[str, int]:
    """Scan the context's files and add ui_form / ui_field / ui_element nodes and their edges."""
    fw = {f.lower() for f in frameworks}
    stats = {"files": 0, "forms": 0, "fields": 0, "elements": 0}
    index: Optional[EndpointIndex] = None
    for rel in list(ctx.files):
        suffix = _file_kind(rel)
        if suffix is None or not _wanted(rel, suffix, fw):
            continue
        try:
            raw = (ctx.repo_dir / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not re.search(r"<\s*(form|input|select|textarea|button|[A-Za-z.]*(Input|Field|Form|Select)\b)|data-testid|aria-label|\{%-?\s*form", raw, re.I) \
                and not any(a in raw for a in TESTID_ATTRS):
            continue
        if index is None:
            index = EndpointIndex(ctx)
        added = _extract_file(ctx, rel, suffix, raw, fw, index)
        if added["forms"] or added["fields"] or added["elements"]:
            stats["files"] += 1
        for k in ("forms", "fields", "elements"):
            stats[k] += added[k]
    return stats


def _extract_file(ctx: WiringContext, rel: str, suffix: str, raw: str, fw: Set[str], index: EndpointIndex) -> Dict[str, int]:
    text = normalise_template(raw, suffix)
    is_js = suffix in {".jsx", ".tsx", ".vue"}
    api_calls = _api_calls(raw) if is_js else []
    register_rules: Dict[str, Dict[str, Any]] = {}
    if is_js:
        for m in REGISTER_CALL.finditer(raw):
            if m.group(2):
                register_rules.setdefault(m.group(1), {}).update(_rules_from_object(m.group(2)))
    owner = _owner_node(ctx, rel)

    forms: List[Dict[str, Any]] = []
    stack: List[Dict[str, Any]] = []
    implicit: Dict[str, Any] = {"attrs": {}, "line": 0, "fields": [], "submit": None, "implicit": True, "csrf": False}
    elements: List[Dict[str, Any]] = []
    current_select: Optional[Dict[str, Any]] = None
    labels = collect_labels(text)

    for m in TAG_OPEN.finditer(text):
        closing, name = m.group(1), m.group(2)
        low = name.lower()
        line = text.count("\n", 0, m.start()) + 1
        if closing:
            if low == "form" and stack:
                done = stack.pop()
                if "{{csrf}}" in text[done["start"] : m.start()]:
                    done["csrf"] = True
                forms.append(done)
            elif low == "select":
                current_select = None
            continue
        tag = _read_tag(text, m.end())
        if tag is None:
            continue
        body, _end, _self_closing = tag
        attrs, spreads = parse_attrs(body)
        if low == "form":
            stack.append({"attrs": attrs, "line": line, "fields": [], "submit": None, "implicit": False, "csrf": False, "tag": "form", "start": m.start()})
            continue
        if low == "option" and current_select is not None:
            val = _static(attrs.get("value"))
            if val is not None:
                current_select["constraints"].setdefault("options", []).append(val)
            continue
        group = stack[-1] if stack else implicit
        if attrs.get("name") in {"form_key", "_token", "csrfmiddlewaretoken"}:
            group["csrf"] = True
        is_component = (low in COMPONENT_FIELDS or low.startswith("x-")) and (attrs.get("name") or spreads or attrs.get("id") or attrs.get("v-model") or attrs.get("data-testid"))
        if low in FIELD_TAGS or (is_component and (is_js or low.startswith("x-") or low in COMPONENT_FIELDS)):
            input_type = (_static(attrs.get("type")) or "").lower()
            if low == "input" and input_type == "hidden":
                if attrs.get("name") in {"form_key", "_token", "csrfmiddlewaretoken"}:
                    group["csrf"] = True
                group["fields"].append({"hidden": True, "locators": _locators(low, attrs, spreads), "value": _static(attrs.get("value")), "line": line})
                continue
            if low == "input" and input_type in {"submit", "image"}:
                group["submit"] = group["submit"] or {"line": line, "locators": _locators(low, attrs, spreads, text=_static(attrs.get("value"))), "label": _static(attrs.get("value"))}
                continue
            constraints = _constraints(low if low in FIELD_TAGS else "input", attrs, spreads)
            locs = _locators(low if low in FIELD_TAGS else "input", attrs, spreads, label=labels.get((_static(attrs.get("id")) or "").strip()))
            if low not in FIELD_TAGS:
                constraints["type"] = _static(attrs.get("type")) or f"component:{name}"
            fname = locs.get("name") or _static(attrs.get("v-model")) or _static(attrs.get("wire:model"))
            if fname and fname in register_rules:
                for k, v in register_rules[fname].items():
                    constraints.setdefault(k, v)
            field = {"tag": name, "line": line, "constraints": constraints, "locators": locs, "model": _static(attrs.get("v-model")), "hidden": False}
            group["fields"].append(field)
            if low == "select":
                current_select = field
            continue
        if low == "button" or (low == "a" and attrs.get("role") == "button"):
            btn_type = (_static(attrs.get("type")) or "submit").lower()
            if low == "button" and btn_type == "submit" and stack:
                btn_text = element_text(text, _end, "button")
                locs = _locators(low, attrs, spreads, text=btn_text)
                stack[-1]["submit"] = stack[-1]["submit"] or {"line": line, "locators": locs, "label": btn_text}
        if len(elements) < MAX_ELEMENTS_PER_FILE and low not in FIELD_TAGS and low != "form":
            locs = _locators(low, attrs, spreads)
            if locs.get("testid") or locs.get("aria_label") or locs.get("role"):
                elements.append({"tag": name, "line": line, "locators": locs})
    for done in stack:  # unclosed forms (malformed markup) are still reported
        if "{{csrf}}" in text[done["start"] :]:
            done["csrf"] = True
    forms.extend(stack)
    if implicit["fields"] or implicit["submit"]:
        implicit["line"] = implicit["line"] or min([f["line"] for f in implicit["fields"]] or [1])
        forms.append(implicit)

    counts = {"forms": 0, "fields": 0, "elements": 0}
    framework = next(iter(sorted(fw)), None)
    for fidx, form in enumerate(forms):
        _emit_form(ctx, rel, owner, form, fidx, api_calls, index, fw, framework, counts)
    for el in elements:
        eid = ctx.node(f"ui:el:{rel}:{el['line']}:{el['tag']}", "ui_element", f"{el['tag']} {el['locators'].get('best') or ''}".strip(), rel, el["line"],
                       tag=el["tag"], locators=el["locators"], best_locator=el["locators"].get("best"), selector_source="template")
        ctx.edge(owner, eid, "has_element", _scope(ctx, rel), "EXTRACTED", rel, el["line"], best_locator=el["locators"].get("best"))
        counts["elements"] += 1
    return counts


def _owner_node(ctx: WiringContext, rel: str) -> str:
    """The node that renders the template: the Magento template node when there is one, else the file node."""
    for nid, n in ctx.nodes.items():
        if n["node_kind"] == "mg_template" and n.get("source_path") == rel:
            return nid
    return ctx.node(f"file:{rel}", "file", rel.rsplit("/", 1)[-1], rel, 1)


def _scope(ctx: WiringContext, rel: str) -> str:
    m = re.search(r"/view/(frontend|adminhtml|base)/", "/" + rel)
    return m.group(1) if m else "frontend"


def _resolve_action(form: Dict[str, Any], rel: str, fw: Set[str], api_calls: List[Dict[str, Any]]) -> Dict[str, Any]:
    attrs = form["attrs"]
    action_raw = attrs.get("action") or attrs.get("v-bind:action") or ""
    method = (attrs.get("method") or "").upper() or ("POST" if "data-liquid-form" in attrs else "GET")
    hidden = _hidden_method(form["fields"])
    if hidden in {"PUT", "PATCH", "DELETE"}:
        method = hidden
    out: Dict[str, Any] = {"raw": action_raw or None, "method": method, "path": None, "route_name": None, "basis": None, "candidates": []}
    m = re.fullmatch(r"\{\{(url|route|liquid):(.+)\}\}", action_raw.strip())
    if m:
        kind, value = m.groups()
        if kind == "url":
            out["path"], out["basis"] = value, "literal URL helper in the template"
        elif kind == "route":
            out["route_name"], out["basis"] = value, "named route"
        else:
            path_method = LIQUID_FORMS.get(value)
            if path_method:
                out["path"], out["method"], out["basis"] = path_method[0], path_method[1], f"Shopify {{% form '{value}' %}} convention"
                out["inferred"] = True
            out["liquid_form"] = value
    elif action_raw and not action_raw.startswith(("{", "#", "javascript:")) and DYNAMIC not in action_raw and "<?" not in action_raw:
        out["path"], out["basis"] = action_raw, "action attribute"
    if out["path"] is None and out["route_name"] is None and api_calls:
        writes = [c for c in api_calls if c["method"] in {"POST", "PUT", "PATCH", "DELETE"}] or []
        if writes:
            out["candidates"] = writes[:5]
            if len(writes) == 1:
                out["path"], out["method"], out["basis"], out["inferred"] = writes[0]["url"], writes[0]["method"], "the only write call in the component", True
    if out["path"] and re.match(r"https?://", out["path"]):
        out["external"] = True
    return out


def _emit_form(ctx: WiringContext, rel: str, owner: str, form: Dict[str, Any], fidx: int, api_calls: List[Dict[str, Any]],
               index: EndpointIndex, fw: Set[str], framework: Optional[str], counts: Dict[str, int]) -> None:
    attrs = form["attrs"]
    visible = [f for f in form["fields"] if not f.get("hidden")]
    if not visible and not form["submit"] and not form["attrs"].get("action"):
        return
    form_locs = _locators("form", attrs, [])
    action = _resolve_action(form, rel, fw, api_calls)
    scope = _scope(ctx, rel)
    line = form["line"] or 1
    form_id = f"ui:form:{rel}:{line}:{fidx}"
    rule_rows: List[Dict[str, Any]] = []
    field_summaries: List[Dict[str, Any]] = []
    for f in visible[:MAX_FIELDS_PER_FORM]:
        key = f["locators"].get("name") or f["locators"].get("id") or f["locators"].get("testid") or f["model"] or f["tag"]
        field_summaries.append({"name": key, "type": f["constraints"].get("type"), "required": bool(f["constraints"].get("required")),
                                "constraints": {k: v for k, v in f["constraints"].items() if k not in {"type"}},
                                "locator": f["locators"].get("best"), "playwright": f["locators"].get("best_playwright"), "line": f["line"]})
        rules = {k: v for k, v in f["constraints"].items() if k not in {"type"}}
        if rules:
            rule_rows.append({"field": key, **rules})
    selectors = [s["playwright"] for s in field_summaries if s["playwright"]]  # the preferred Playwright form (role / label first), not the CSS
    submit_loc = (form["submit"] or {}).get("locators", {}) if form["submit"] else {}
    if submit_loc.get("best_playwright"):
        selectors.append(submit_loc["best_playwright"])
    if form_locs.get("best_playwright"):
        selectors.insert(0, form_locs["best_playwright"])
    ctx.node(
        form_id, "ui_form", form_locs.get("testid") or form_locs.get("id") or form_locs.get("name") or f"form@{rel.rsplit('/', 1)[-1]}:{line}", rel, line,
        implicit=bool(form.get("implicit")), action=action["raw"], action_path=action["path"], action_route_name=action["route_name"], method=action["method"],
        form_locators=form_locs, submit_locator=submit_loc.get("best"), submit_playwright=submit_loc.get("best_playwright"), csrf_token=form["csrf"],
        fields=field_summaries, validation_rules=rule_rows, selectors=selectors[:80], template=rel, selector_source="template",
        submit_endpoint=action["path"] or action["route_name"], submit_basis=action["basis"], submit_candidates=action["candidates"] or None,
        liquid_form=action.get("liquid_form"),
    )
    ctx.edge(owner, form_id, "renders_form", scope, "EXTRACTED", rel, line, via="template")
    counts["forms"] += 1
    for fidx2, f in enumerate(visible[:MAX_FIELDS_PER_FORM]):
        key = f["locators"].get("name") or f["locators"].get("id") or f["locators"].get("testid") or f["model"] or f["tag"]
        fid = f"ui:field:{rel}:{f['line']}:{fidx}:{fidx2}"
        ctx.node(fid, "ui_field", str(key), rel, f["line"], tag=f["tag"], input_type=f["constraints"].get("type"), constraints=f["constraints"],
                 locators=f["locators"], best_locator=f["locators"].get("best"), required=bool(f["constraints"].get("required")), selector_source="template")
        ctx.edge(form_id, fid, "has_field", scope, "EXTRACTED", rel, f["line"], field=str(key), required=bool(f["constraints"].get("required")),
                 input_type=f["constraints"].get("type"), constraints=f["constraints"], locator=f["locators"].get("best"),
                 playwright=f["locators"].get("best_playwright"))
        counts["fields"] += 1
    _link_endpoint(ctx, form_id, rel, line, scope, action, index)


def _link_endpoint(ctx: WiringContext, form_id: str, rel: str, line: int, scope: str, action: Dict[str, Any], index: EndpointIndex) -> None:
    target_label = action["path"] or (f"route:{action['route_name']}" if action["route_name"] else None)
    if not target_label:
        return
    path = action["path"]
    hit = None
    if action["route_name"] and action["route_name"] in index.by_name:
        hit = index.by_name[action["route_name"]]
        path = hit.get("handler") and path or path
    elif path and not action.get("external"):
        hit = index.lookup(path, action["method"])
    url_label = norm_path(path) if path else f"route:{action['route_name']}"
    ep_id = ctx.node(f"ui:endpoint:{action['method']} {url_label}", "ui_endpoint", f"{action['method']} {url_label}", url=path, route_name=action["route_name"],
                     method=action["method"], resolved=bool(hit), handler=(hit or {}).get("handler"), external=action.get("external") or None)
    ctx.edge(form_id, ep_id, "submits_to", scope, "INFERRED" if action.get("inferred") else "EXTRACTED", rel, line, action=action["raw"], url=path,
             method=action["method"], route_name=action["route_name"], basis=action["basis"], resolved=bool(hit))
    if hit and hit.get("node"):
        target = hit["node"]
        if target.startswith("php:") and "::" not in target:
            ctx.ensure_class(target[4:])
        ctx.edge(form_id, target, "submits_to", scope, "INFERRED", rel, line, rule="the form's action URL equals a route extracted from the repository",
                 url=path, method=action["method"], route_span=hit.get("span"))
