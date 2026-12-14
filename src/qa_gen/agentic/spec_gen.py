from __future__ import annotations

"""Stage 6 of the agentic test-generation pipeline: deterministic Playwright spec generation. No LLM, no network.

Every case of `cases.json` becomes one `specs/<case id>.spec.ts` that is executed unchanged by the pinned runner
(`tools/testgen_runner`). The spec is plain TypeScript with web-first, auto-waiting Playwright code (no fixed waits). The
locator code of the cases is UNTRUSTED text (an LLM wrote it): it is pasted only after a tokenizer proved it is ONE
locator expression (`page.locator(..).getByRole(..)`), and every value embedded in the spec is a JSON-escaped string.

Written next to the specs (all deterministic, no timestamps):
  playwright.config.ts   projects, timeouts, reporters (JSON report at `report/results.json`)
  specs/_fixtures.ts     `test` / `expect` with the host guard, the evidence collectors, `step()` / `check()` helpers
  specs/<id>.spec.ts     one per case
  node_modules           symlink to `tools/testgen_runner/node_modules` (so the specs resolve `@playwright/test`)

Evidence attachments (names and JSON bodies are a contract with the executor / report):
  steps.json   [{i, action, target, ok, ms, error?}]
  asserts.json [{id, kind, ok, found, expected, actual?, error?, url?, elsewhere?}]   found = elements the locator matched
               (1 = page level); on failure url = the page it was checked on, elsewhere = visible elements of the whole page
               that hold the expected text (text checks)
  console.json [{type, text, url}]                                       console errors / warnings, page errors
  network.json [{method, url, status | failure}]                         status >= 400, failed and blocked requests
  page.json    {final_url, title, first_goto_status}
Failure markers (the first line of a thrown error message):
  [testgen:step i=<n> action=<a> found=<k>] <message>      a step failed (found = matches of its locator after the failure)
  [testgen:assert id=<A> kind=<k> found=<n>] <message>     one line per failed assertion, ALL of a case's assertions run
  [testgen:blocked destructive] <name>                     a click on a control the deny list names was refused
"""

import ast
import json
import math
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import quote, urljoin, urlsplit

from src.qa_gen.agentic.models import ASSERTION_KINDS, EACH_MATCH_MODES, STEP_ACTIONS, Assertion, DerivedValue, Step, TestCase

COUNT_OPS = ("eq", "gte", "lte", "gt", "lt")
# same syntax as design_checks.PLACEHOLDER (kept here so this module stays light and importable without the KB stack)
PLACEHOLDER = re.compile(r"\{\{\s*(?:(data|secret)\.([\w-]+)|(unique|run_id))\s*\}\}")
_HALF_PLACEHOLDER = re.compile(r"\{\{\s*(?:data|secret|unique|run_id)\b")
NO_TARGET_KINDS = ("url_contains", "response_status")
# negated content / focus checks that hold when the element is absent (nothing shows the text, nothing has the focus)
ABSENT_OK_KINDS = ("text_contains", "text_equals", "attribute", "value", "focused")
WAIT_STATES = ("visible", "hidden", "attached", "detached")
MAX_LOCATOR_CHARS = 1500
MAX_COMMENT_CHARS = 240
SECRET_ENV_PREFIX = "TESTGEN_SECRET_"


class SpecUnsupported(Exception):
    """A case (or one of its steps / assertions) that cannot be turned into a spec; the message is the reason."""


@dataclass
class SpecContext:
    base_url: str
    allowed_hosts: Sequence[str] = ()
    data: Mapping[str, str] = field(default_factory=dict)
    secret_names: Sequence[str] = ()
    storage_state: Optional[str] = None  # path (relative to the run folder) of a Playwright storage state
    auth_setup_file: Optional[str] = None  # path (relative to the run folder) of the login setup spec
    action_timeout_ms: int = 10000
    expect_timeout_ms: int = 5000
    test_timeout_ms: int = 60000
    retries: int = 1
    deny_click_text: Sequence[str] = ()
    capture_trace: bool = False
    workers: int = 1
    headed: bool = False


@dataclass
class SpecPlan:
    specs: Dict[str, str] = field(default_factory=dict)  # case id -> spec path relative to the run folder
    unsupported: Dict[str, str] = field(default_factory=dict)  # case id -> reason
    files: List[str] = field(default_factory=list)  # every file written, relative to the run folder


# ======================================================================================================================
# runner location and readiness
# ======================================================================================================================
def runner_dir() -> Path:
    return Path(__file__).resolve().parents[3] / "tools" / "testgen_runner"


def _browsers_cache() -> Path:
    env = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if env:
        if env == "0":
            return runner_dir() / "node_modules" / "playwright-core" / ".local-browsers"
        return Path(env).expanduser()
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "ms-playwright"
    if os.uname().sysname == "Darwin":
        return Path.home() / "Library" / "Caches" / "ms-playwright"
    return Path.home() / ".cache" / "ms-playwright"


def runner_ready() -> Tuple[bool, str]:
    """(True, "") when node, npx, the pinned @playwright/test and the matching Chromium build are all present. Never raises."""
    try:
        for tool in ("node", "npx"):
            if not shutil.which(tool):
                return False, f"`{tool}` is not on PATH (install Node.js)"
        rd = runner_dir()
        if not (rd / "node_modules" / "@playwright" / "test").is_dir():
            return False, f"@playwright/test is not installed: run `npm install` in {rd}"
        browsers_json = rd / "node_modules" / "playwright-core" / "browsers.json"
        if not browsers_json.is_file():
            return False, f"{browsers_json} is missing: run `npm install` in {rd}"
        entries = json.loads(browsers_json.read_text(encoding="utf-8")).get("browsers") or []
        cache = _browsers_cache()
        for e in entries:
            name = str(e.get("name") or "")
            if name not in ("chromium", "chromium-headless-shell"):
                continue
            rev = str(e.get("revision") or "")
            folder = cache / f"{name.replace('-', '_')}-{rev}"
            if not folder.is_dir():
                return False, f"{name} revision {rev} is not installed in {cache}: run `npx playwright install chromium` in {rd}"
        return True, ""
    except Exception as exc:  # never raise: the caller reports the reason
        return False, f"runner check failed: {exc}"


# ======================================================================================================================
# untrusted text: locator code is validated, values are escaped
# ======================================================================================================================
_FORBIDDEN_WORDS = {"await", "import", "require", "process", "eval", "Function", "fetch", "constructor", "prototype", "__proto__",
                    "globalThis", "window", "document", "this", "new", "export", "async", "yield", "function", "var", "let",
                    "const", "class", "delete", "with", "while", "for", "if", "else", "return", "throw", "typeof", "void"}
_ALLOWED_METHODS = {"locator", "getByRole", "getByText", "getByLabel", "getByPlaceholder", "getByAltText", "getByTitle",
                    "getByTestId", "filter", "first", "last", "nth", "and", "or", "frameLocator"}
_ALLOWED_KEYS = {"name", "exact", "hasText", "hasNotText", "has", "hasNot", "checked", "disabled", "expanded", "includeHidden",
                 "level", "pressed", "selected", "visible"}
_ALLOWED_CONSTANTS = {"page", "true", "false", "null", "undefined"}
_PUNCT = set(".(){}[],:-")
_REGEX_FLAGS = set("dgimsuvy")


def _tokenize(code: str) -> List[Tuple[str, str]]:
    """Tokens (kind, text) of a locator expression: id, str, num, re, p. Raises SpecUnsupported on anything that is not part
    of a plain call chain: statements, comments, template literals, operators, line breaks."""
    toks: List[Tuple[str, str]] = []
    i, n = 0, len(code)
    while i < n:
        ch = code[i]
        if ch in "\n\r\u2028\u2029":
            raise SpecUnsupported("a locator must be one line (line break found)")
        if ch in " \t":
            i += 1
            continue
        if ch in "'\"":
            j = i + 1
            while j < n and code[j] != ch:
                if code[j] in "\n\r\u2028\u2029":
                    raise SpecUnsupported("a locator must be one line (line break in a string)")
                j += 2 if code[j] == "\\" else 1
            if j >= n:
                raise SpecUnsupported("unterminated string in the locator")
            toks.append(("str", code[i:j + 1]))
            i = j + 1
            continue
        if ch == "`":
            raise SpecUnsupported("backticks (template literals) are not allowed in a locator")
        if ch == "/":
            if code[i + 1:i + 2] in ("/", "*"):
                raise SpecUnsupported("comments ('//' or '/*') are not allowed in a locator")
            prev = toks[-1] if toks else None
            if not (prev and prev[0] == "p" and prev[1] in "(,:[{"):
                raise SpecUnsupported("an operator ('/') is not allowed in a locator")
            j, in_class = i + 1, False
            while j < n:
                c = code[j]
                if c in "\n\r\u2028\u2029":
                    raise SpecUnsupported("a locator must be one line (line break in a regex)")
                if c == "\\":
                    j += 2
                    continue
                if c == "[":
                    in_class = True
                elif c == "]":
                    in_class = False
                elif c == "/" and not in_class:
                    break
                j += 1
            if j >= n:
                raise SpecUnsupported("unterminated regular expression in the locator")
            k = j + 1
            while k < n and code[k].isalpha():
                if code[k] not in _REGEX_FLAGS:
                    raise SpecUnsupported(f"unknown regex flag {code[k]!r} in the locator")
                k += 1
            toks.append(("re", code[i:k]))
            i = k
            continue
        m = re.compile(r"[A-Za-z_$][\w$]*").match(code, i)
        if m:
            toks.append(("id", m.group(0)))
            i = m.end()
            continue
        m = re.compile(r"\d+(?:\.\d+)?").match(code, i)
        if m:
            toks.append(("num", m.group(0)))
            i = m.end()
            continue
        if ch == ";":
            raise SpecUnsupported("';' is not allowed (a locator must be ONE expression)")
        if ch in _PUNCT:
            toks.append(("p", ch))
            i += 1
            continue
        raise SpecUnsupported(f"character {ch!r} is not allowed in a locator")
    return toks


def validate_locator(code: Any) -> str:
    """Return the locator code unchanged (stripped) when it is one `page.<call chain>` expression, else raise
    SpecUnsupported with the reason. Allowed: `page`, the Playwright locator methods (locator, getBy*, filter, first, last, nth,
    and, or, frameLocator), string / number / regex / boolean arguments and `{ key: value }` option objects."""
    if not isinstance(code, str) or not code.strip():
        raise SpecUnsupported("no locator")
    code = code.strip()
    try:
        code.encode("utf-8")
    except UnicodeEncodeError:
        raise SpecUnsupported("the locator holds invalid characters") from None
    if len(code) > MAX_LOCATOR_CHARS:
        raise SpecUnsupported(f"locator is longer than {MAX_LOCATOR_CHARS} characters")
    if not code.startswith("page."):
        raise SpecUnsupported(f"locator {_short(code)!r} does not start with 'page.'")
    if "{{" in code:
        raise SpecUnsupported("placeholders ({{...}}) are not supported inside a locator")
    toks = _tokenize(code)
    stack: List[str] = []
    pairs = {")": "(", "]": "[", "}": "{"}
    for idx, (kind, text) in enumerate(toks):
        prev = toks[idx - 1] if idx else None
        nxt = toks[idx + 1] if idx + 1 < len(toks) else None
        if kind == "id":
            if text in _FORBIDDEN_WORDS:
                raise SpecUnsupported(f"'{text}' is not allowed in a locator")
            if prev and prev == ("p", "."):
                if text not in _ALLOWED_METHODS:
                    raise SpecUnsupported(f"method '.{text}' is not a locator method that specs may use")
                if nxt != ("p", "("):
                    raise SpecUnsupported(f"'.{text}' must be called")
            elif nxt == ("p", ":"):
                if text not in _ALLOWED_KEYS:
                    raise SpecUnsupported(f"option '{text}' is not allowed in a locator")
            elif text not in _ALLOWED_CONSTANTS:
                raise SpecUnsupported(f"identifier '{text}' is not allowed in a locator")
        elif kind == "p":
            if text in "([{":
                stack.append(text)
            elif text in ")]}":
                if not stack or stack.pop() != pairs[text]:
                    raise SpecUnsupported("unbalanced brackets in the locator")
            elif text == "-" and not (nxt and nxt[0] == "num"):
                raise SpecUnsupported("'-' is allowed only in front of a number")
            elif text == "." and not (nxt and nxt[0] == "id"):
                raise SpecUnsupported("'.' must be followed by a method name")
    if stack:
        raise SpecUnsupported("unbalanced brackets in the locator")
    if toks[-1] != ("p", ")"):
        raise SpecUnsupported("a locator must end with a call such as .locator(...) or .getByRole(...)")
    if toks[0] != ("id", "page") or toks[1] != ("p", "."):
        raise SpecUnsupported("a locator must start with 'page.'")
    return code


def ts_str(s: Any) -> str:
    """A TypeScript string literal for any text: JSON escaping (quotes, backslashes, control characters, line separators)."""
    text = str(s)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:  # lone surrogates: keep the file writable
        return json.dumps(text, ensure_ascii=True)
    return json.dumps(text, ensure_ascii=False).replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _short(text: str, n: int = 80) -> str:
    text = re.sub(r"\s+", " ", str(text)).strip()
    return text if len(text) <= n else text[: n - 3] + "..."


def _comment(text: Any, n: int = MAX_COMMENT_CHARS) -> str:
    """Text for a `//` comment: one line, no control characters, no secret placeholders turned into values."""
    t = re.sub(r"[\x00-\x1f\x7f\u2028\u2029\u0085]+", " ", str(text or ""))
    t = re.sub(r"\s+", " ", t).strip().encode("utf-8", "replace").decode("utf-8")
    return t if len(t) <= n else t[: n - 3] + "..."


def _secret_env(name: str) -> str:
    try:
        from src.qa_gen.agentic.exec_data import secret_env_name

        return secret_env_name(name)
    except ImportError:  # exec_data.py is not there (yet): the documented naming
        return SECRET_ENV_PREFIX + re.sub(r"[^A-Za-z0-9_]", "_", name.strip()).upper()


# ======================================================================================================================
# values: literals and placeholders
# ======================================================================================================================
def _split_template(text: str, ctx: SpecContext, *, secrets: bool, quote_from: Optional[int] = None) -> List[Tuple[str, str]]:
    """Parts of a value as [("lit", text) | ("expr", ts)], adjacent literals merged. `{{data.x}}` becomes the literal value of
    the test data; `{{secret.x}}` an environment read (never a value); `{{unique}}` / `{{run_id}}` an environment read.
    `quote_from`: URL-encode the data values placed at or after this character offset (query part of a URL)."""
    parts: List[Tuple[str, str]] = []

    def lit(t: str) -> None:
        if not t:
            return
        if parts and parts[-1][0] == "lit":
            parts[-1] = ("lit", parts[-1][1] + t)
        else:
            parts.append(("lit", t))

    pos = 0
    for m in PLACEHOLDER.finditer(text):
        tail = text[pos:m.start()]
        if _HALF_PLACEHOLDER.search(tail):
            raise SpecUnsupported(f"malformed placeholder in {_short(text)!r}")
        lit(tail)
        kind, name, special = m.group(1), m.group(2), m.group(3)
        if kind == "data":
            if name not in ctx.data:
                raise SpecUnsupported(f"needs test data {name}")
            value = str(ctx.data[name])
            if quote_from is not None:
                value = quote(value, safe="" if m.start() >= quote_from else "/")
            lit(value)
        elif kind == "secret":
            if not secrets:
                raise SpecUnsupported("a secret may only be typed into a field, not used in an assertion, URL or key press")
            if name not in set(ctx.secret_names):
                raise SpecUnsupported(f"needs test data {name}")
            parts.append(("expr", f"process.env.{_secret_env(name)}!"))
        else:
            var = "TESTGEN_UNIQUE" if special == "unique" else "TESTGEN_RUN_ID"
            parts.append(("expr", f'(process.env.{var} ?? "")'))
        pos = m.end()
    tail = text[pos:]
    if _HALF_PLACEHOLDER.search(tail):
        raise SpecUnsupported(f"malformed placeholder in {_short(text)!r}")
    lit(tail)
    return parts


def _parts_ts(parts: List[Tuple[str, str]]) -> str:
    if not parts:
        return '""'
    out = [ts_str(t) if k == "lit" else t for k, t in parts]
    if parts[0][0] != "lit" and len(parts) > 1:
        out.insert(0, '""')  # keep string concatenation even when the first part is an environment read
    return " + ".join(out)


def value_expr(text: Any, ctx: SpecContext, *, secrets: bool = False) -> str:
    """TypeScript string expression of a step / assertion value."""
    return _parts_ts(_split_template(str(text if text is not None else ""), ctx, secrets=secrets))


def _literal_text(text: Any, ctx: SpecContext) -> str:
    """The value as plain text when it holds only literals / data (used for numbers and labels), else SpecUnsupported."""
    parts = _split_template(str(text), ctx, secrets=False)
    if any(k == "expr" for k, _ in parts):
        raise SpecUnsupported(f"a value computed at run time is not supported here ({_short(text)!r})")
    return "".join(t for _, t in parts)


def _uses_secret(text: Any) -> bool:
    return any(m.group(1) == "secret" for m in PLACEHOLDER.finditer(str(text or "")))


def _expected_text(v: Any) -> str:
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


# ======================================================================================================================
# derived values: formula over inputs -> TypeScript number expression
# ======================================================================================================================
_FORMULA_FUNCS = {"min": "Math.min", "max": "Math.max", "abs": "Math.abs", "round": "tg.round"}


def _number(raw: Any, name: str) -> float:
    if isinstance(raw, bool):
        raise SpecUnsupported(f"derived input {name} is not a number")
    if isinstance(raw, (int, float)):
        value = float(raw)
    else:
        text = re.sub(r"[\s,$£€%]", "", str(raw))
        try:
            value = float(text)
        except ValueError:
            raise SpecUnsupported(f"derived input {name} is not a number ({_short(raw, 30)!r})") from None
    if not math.isfinite(value):
        raise SpecUnsupported(f"derived input {name} is not a finite number")
    return value


def _num_ts(v: float) -> str:
    return str(int(v)) if v.is_integer() and abs(v) < 1e15 else repr(v)


def derived_expr(d: DerivedValue, ctx: SpecContext) -> str:
    """The TypeScript number expression of a derived value. Every input must be a data literal or a number; otherwise
    SpecUnsupported (the executor reports the case `blocked`)."""
    values: Dict[str, float] = {}
    for inp in d.inputs:
        name = str(inp.get("name") or "")
        if not name:
            raise SpecUnsupported("a derived input has no name")
        if inp.get("data"):
            key = str(inp["data"])
            if key not in ctx.data:
                raise SpecUnsupported(f"needs test data {key}")
            values[name] = _number(ctx.data[key], name)
        elif inp.get("value") not in (None, ""):
            values[name] = _number(inp["value"], name)
        else:
            raise SpecUnsupported(f"derived input {name} has no value")
    try:
        tree = ast.parse(d.formula or "", mode="eval")
    except SyntaxError:
        raise SpecUnsupported(f"the derived formula does not parse ({_short(d.formula)!r})") from None

    ops = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/", ast.Mod: "%", ast.Pow: "**"}

    def conv(n: ast.AST) -> str:
        if isinstance(n, ast.Expression):
            return conv(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)) and not isinstance(n.value, bool):
            return _num_ts(float(n.value))
        if isinstance(n, ast.Name):
            if n.id not in values:
                raise SpecUnsupported(f"the derived formula uses {n.id!r}, which is not a resolvable input")
            return _num_ts(values[n.id])
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, (ast.USub, ast.UAdd)):
            return f"({'-' if isinstance(n.op, ast.USub) else '+'}{conv(n.operand)})"
        if isinstance(n, ast.BinOp):
            if isinstance(n.op, ast.FloorDiv):
                return f"Math.floor({conv(n.left)} / {conv(n.right)})"
            if type(n.op) in ops:
                return f"({conv(n.left)} {ops[type(n.op)]} {conv(n.right)})"
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in _FORMULA_FUNCS and not n.keywords:
            return f"{_FORMULA_FUNCS[n.func.id]}({', '.join(conv(a) for a in n.args)})"
        raise SpecUnsupported(f"the derived formula {_short(d.formula)!r} uses something specs cannot compute")

    return conv(tree)


# ======================================================================================================================
# case -> spec
# ======================================================================================================================
def _step_locator(s: Step) -> str:
    code = s.locator
    if not code and s.target and s.target.strip().startswith("page."):
        code = s.target
    if not code:
        raise SpecUnsupported(f"{s.action} has no locator (target {s.target!r} was not resolved to locator code)")
    return validate_locator(code)


def _resolve_url(raw: str, ctx: SpecContext) -> str:
    """Absolute URL template of a goto: relative paths resolve against the base URL (origin-relative like a browser)."""
    raw = raw.strip()
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", raw):
        return raw
    if not ctx.base_url:
        raise SpecUnsupported(f"relative URL {_short(raw)!r} but no base URL is set")
    return urljoin(ctx.base_url, raw)


def _url_expr(raw: str, ctx: SpecContext) -> Tuple[str, str]:
    """(TS expression, human label) of a goto URL. A secret in a URL is refused (URLs are logged)."""
    url = _resolve_url(raw, ctx)
    cut = len(url.split("?", 1)[0].split("#", 1)[0])
    parts = _split_template(url, ctx, secrets=False, quote_from=cut if len(url) > cut else None)
    label = "".join(t for k, t in parts if k == "lit") if all(k == "lit" for k, _ in parts) else _short(url)
    return _parts_ts(parts), label


def _render_step(n: int, s: Step, ctx: SpecContext) -> List[str]:
    action = (s.action or "").strip().lower()
    if action not in STEP_ACTIONS:
        raise SpecUnsupported(f"unknown step action {s.action!r}")
    note = f"  // {_comment(s.note)}" if s.note else ""
    head = f"  // step {n}: {action}"
    if action == "goto":
        raw = s.url or s.data or s.target
        if not raw:
            raise SpecUnsupported("goto has no url")
        expr, label = _url_expr(str(raw), ctx)
        return [f"{head} {_comment(label)}", f"  await tg.step({n}, 'goto', null, () => tg.goto({expr}), {ts_str(label)});"]
    if action in ("go_back", "reload"):
        call = "tg.goBack()" if action == "go_back" else "tg.reload()"
        return [head, f"  await tg.step({n}, {ts_str(action)}, null, () => {call});"]
    if action == "wait_for":
        if not (s.locator or s.target) and s.url:
            expr = value_expr(s.url, ctx)
            return [f"{head} url contains {_comment(s.url)}",
                    f"  await tg.step({n}, 'wait_for', null, () => page.waitForURL((u) => tg.urlHas(u, {expr})), "
                    f"{ts_str('url contains ' + _short(s.url))});"]
        loc = _step_locator(s)
        state = str(s.data or "visible").strip().lower()
        if state not in WAIT_STATES:
            raise SpecUnsupported(f"wait_for state {s.data!r}: use one of {list(WAIT_STATES)}")
        return [f"{head} {_comment(loc)} is {state}",
                f"  await tg.step({n}, 'wait_for', {loc}, (el) => el.waitFor({{ state: {ts_str(state)} }}));"]
    if action == "press" and not (s.locator or s.target):
        if not s.data:
            raise SpecUnsupported("press has no key (data)")
        key = value_expr(s.data, ctx)
        return [f"{head} {_comment(s.data)} on the page", f"  await tg.step({n}, 'press', null, () => page.keyboard.press({key}));"]
    loc = _step_locator(s)
    lines = [f"{head} {_comment(loc)}{note}"]
    if action == "click":
        lines.append(f"  await tg.step({n}, 'click', {loc}, (el) => tg.click(el));")
    elif action in ("fill", "select", "press"):
        if s.data is None or str(s.data) == "":
            raise SpecUnsupported(f"{action} has no data")
        secret = action == "fill"  # a secret may be typed into a field, nowhere else
        val = value_expr(s.data, ctx, secrets=secret)
        call = {"fill": "fill", "select": "selectOption", "press": "press"}[action]
        lines.append(f"  await tg.step({n}, {ts_str(action)}, {loc}, (el) => el.{call}({val}));")
    elif action in ("check", "uncheck", "hover"):
        lines.append(f"  await tg.step({n}, {ts_str(action)}, {loc}, (el) => el.{action}());")
    return lines


def _int_expected(a: Assertion, ctx: SpecContext) -> str:
    if a.expected is None or a.expected == "":
        raise SpecUnsupported(f"{a.kind} needs a whole-number expected value")
    text = _literal_text(_expected_text(a.expected), ctx)
    if not re.fullmatch(r"\d+", text.strip()):
        raise SpecUnsupported(f"{a.kind} expected {_short(text, 30)!r} is not a whole number")
    return str(int(text.strip()))


def _says(a: Assertion) -> str:
    if a.says.strip():
        return _comment(a.says, 300)
    val = _expected_text(a.expected) if a.expected is not None else (a.derived.formula if a.derived else "")
    neg = "not " if a.negate else ""
    return _comment(f"{a.kind} {neg}{val}".strip(), 300)


def _render_assertion(a: Assertion, ctx: SpecContext) -> List[str]:
    kind = (a.kind or "").strip().lower()
    if kind not in ASSERTION_KINDS:
        raise SpecUnsupported(f"unknown assertion kind {a.kind!r}")
    aid = a.id or "A?"
    if kind not in NO_TARGET_KINDS:
        code = a.locator or (a.target if (a.target or "").strip().startswith("page.") else None)
        if not code:
            raise SpecUnsupported(f"assertion {aid} ({kind}) has no locator (target {a.target!r} was not resolved)")
        loc: Optional[str] = validate_locator(code)
    else:
        loc = None
    for text in (a.expected, a.attribute, a.match):
        if _uses_secret(text):
            raise SpecUnsupported(f"assertion {aid}: a secret may not be used in an assertion")
    neg = bool(a.negate)
    nt = ".not" if neg else ""
    tmo = "{ timeout: tg.expectTimeout }"
    has_expected = a.expected is not None and str(a.expected) != ""
    derived = derived_expr(a.derived, ctx) if a.derived is not None else None
    if derived is None and kind in ("text_contains", "text_equals", "url_contains", "attribute", "value", "each_text_matches",
                                    "role") and not has_expected and not (kind == "attribute"):
        raise SpecUnsupported(f"assertion {aid}: {kind} needs an expected value")

    def sx() -> str:  # the expected value as a TS string expression
        if derived is not None:
            return f"tg.fmt({derived})"
        return value_expr(_expected_text(a.expected), ctx)

    actual = "null"
    probe = "null"  # text a failed check looks for on the whole page (a wrong locator vs a message the site never showed)
    if kind in ("visible", "hidden"):
        shown = (kind == "visible") != neg
        fn = ("(el) => expect(el.first()).toBeVisible()" if shown else "(el) => expect(el.filter({ visible: true })).toHaveCount(0)")
    elif kind in ("text_contains", "text_equals"):
        matcher = "toContainText" if kind == "text_contains" else "toHaveText"
        if derived is not None:
            exact = "true" if kind == "text_equals" else "false"
            fn = (f"(el) => expect.poll(async () => tg.hasNumber(await el.textContent(), {derived}, {exact}), {tmo})"
                  f".toBe({'false' if neg else 'true'})")
        else:
            fn = f"(el) => expect(el){nt}.{matcher}({sx()})"
            if not neg:
                probe = sx()
        actual = "(el) => el.first().textContent({ timeout: 1000 })"
    elif kind == "url_contains":
        fn = f"() => expect(page){nt}.toHaveURL((u) => tg.urlHas(u, {sx()}))"
        actual = "() => page.url()"
    elif kind == "count":
        op = (a.count_op or "eq").strip().lower()
        if op not in COUNT_OPS:
            raise SpecUnsupported(f"assertion {aid}: count_op {a.count_op!r}: use one of {list(COUNT_OPS)}")
        n = derived if derived is not None else _int_expected(a, ctx)
        if neg:
            op = {"gte": "lt", "gt": "lte", "lte": "gt", "lt": "gte"}.get(op, "eq-not")
        if op == "eq":
            fn = f"(el) => expect(el).toHaveCount({n})"
        elif op == "eq-not":
            fn = f"(el) => expect(el).not.toHaveCount({n})"
        else:
            m = {"gte": "toBeGreaterThanOrEqual", "gt": "toBeGreaterThan", "lte": "toBeLessThanOrEqual", "lt": "toBeLessThan"}[op]
            fn = f"(el) => expect.poll(() => el.count(), {tmo}).{m}({n})"
        actual = "(el) => el.count()"
    elif kind in ("enabled", "disabled"):
        fn = f"(el) => expect(el){nt}.{'toBeEnabled' if kind == 'enabled' else 'toBeDisabled'}()"
    elif kind == "attribute":
        if not a.attribute or not re.fullmatch(r"[A-Za-z_:][\w:.-]*", a.attribute.strip()):
            raise SpecUnsupported(f"assertion {aid}: attribute name {_short(a.attribute or '', 30)!r} is not valid")
        name = ts_str(a.attribute.strip())
        if derived is not None:
            fn = (f"(el) => expect.poll(async () => tg.hasNumber((await el.getAttribute({name})) ?? '', {derived}, true), {tmo})"
                  f".toBe({'false' if neg else 'true'})")
        elif has_expected:
            fn = f"(el) => expect(el){nt}.toHaveAttribute({name}, {sx()})"
        else:
            fn = f"(el) => expect(el){nt}.toHaveAttribute({name})"
        actual = f"(el) => el.first().getAttribute({name}, {{ timeout: 1000 }})"
    elif kind == "value":
        if derived is not None:
            fn = (f"(el) => expect.poll(async () => tg.hasNumber(await el.inputValue(), {derived}, true), {tmo})"
                  f".toBe({'false' if neg else 'true'})")
        else:
            fn = f"(el) => expect(el){nt}.toHaveValue({sx()})"
        actual = "(el) => el.first().inputValue({ timeout: 1000 })"
    elif kind == "response_status":
        n = derived if derived is not None else _int_expected(a, ctx)
        fn = f"() => expect.poll(() => tg.status(), {tmo}){nt}.toBe({n})"
        actual = "() => tg.status()"
    elif kind == "each_text_matches":
        mode = (a.match or "contains").strip().lower().replace(" ", "_")
        if mode not in EACH_MATCH_MODES:
            raise SpecUnsupported(f"assertion {aid}: match {a.match!r}: use one of {list(EACH_MATCH_MODES)}")
        fn = (f"(el) => expect.poll(async () => tg.eachProblem(await el.allTextContents(), {ts_str(mode)}, {sx()}, "
              f"{'true' if neg else 'false'}), {tmo}).toBe('')")
        actual = "(el) => el.allTextContents()"
    elif kind == "accessible_name":
        if derived is not None:
            raise SpecUnsupported(f"assertion {aid}: a derived value is not supported for accessible_name")
        arg = sx() if has_expected else "/\\S/"
        fn = f"(el) => expect(el){nt}.toHaveAccessibleName({arg})"
        actual = ARIA_ACTUAL
    elif kind == "focused":
        fn = f"(el) => expect(el){nt}.toBeFocused()"
        actual = FOCUSED_ACTUAL
    else:  # role
        if derived is not None:
            raise SpecUnsupported(f"assertion {aid}: a derived value is not supported for role")
        fn = f"(el) => expect(el){nt}.toHaveRole({sx()})"
        actual = ARIA_ACTUAL
    if neg and kind in ABSENT_OK_KINDS:  # "does not contain / is not" holds when there is nothing to read it from
        fn = f"(el) => tg.whenPresent(el, () => {fn[len('(el) => '):]})"
    ref = f" ({_comment(a.ref, 160)})" if a.ref else ""
    src = f" [{_comment(a.source, 20)}]" if a.source else ""
    return [f"  // {_comment(aid, 30)}{src}: {_says(a)}{ref}",
            f"  await tg.check({ts_str(aid)}, {ts_str(kind)}, {loc if loc else 'null'}, {fn}, {ts_str(_says(a))}, {actual}"
            + (f", {probe});" if probe != "null" else ");")]


# what a failed accessible_name / role / focused assertion actually met: the element's role and accessible name as
# the browser computes them (`- checkbox "I agree"`), and the element that holds the focus
ARIA_ACTUAL = "(el) => el.first().ariaSnapshot({ timeout: 1000 })"
FOCUSED_ACTUAL = ("() => page.evaluate(() => { const a = document.activeElement; return a && a !== document.body ? "
                  "a.outerHTML.slice(0, 200) : '(nothing focused)'; })")


def _as_case(case: Any) -> TestCase:
    if isinstance(case, TestCase):
        return case
    if isinstance(case, Mapping):
        return TestCase.model_validate(dict(case))
    return case


def render_spec(case: Any, ctx: SpecContext) -> str:
    """One case -> the text of its `.spec.ts`. Raises SpecUnsupported(reason) when it cannot be rendered."""
    case = _as_case(case)
    if not str(case.id or "").strip():
        raise SpecUnsupported("the case has no id")
    if not case.assertions:
        raise SpecUnsupported("the case has no assertions")
    body: List[str] = []
    for n, s in enumerate(case.steps, 1):
        try:
            body.extend(_render_step(n, s, ctx))
        except SpecUnsupported as exc:
            raise SpecUnsupported(f"step {n} ({s.action}): {exc}") from None
    seen: set = set()
    for k, a in enumerate(case.assertions, 1):
        if not a.id or a.id in seen:
            a = a.model_copy(update={"id": f"A{k}" if f"A{k}" not in seen else f"A{k}-{len(seen)}"})
        seen.add(a.id)
        try:
            body.extend(_render_assertion(a, ctx))
        except SpecUnsupported as exc:
            raise SpecUnsupported(f"assertion {a.id}: {exc}" if not str(exc).startswith("assertion") else str(exc)) from None
    head = ["// Generated by testgen (stage 6). Regenerate from cases.json instead of editing by hand.",
            f"// Case {_comment(case.id, 60)}: {_comment(case.title)}",
            f"// Type: {_comment(case.type, 30)}  Priority: {_comment(case.priority, 30)}"]
    if case.requirement_ids:
        head.append(f"// Requirements: {_comment(', '.join(case.requirement_ids), 300)}")
    cites = list(dict.fromkeys(case.trace.kb_citations))
    if cites:
        head.append("// KB citations:")
        head.extend(f"//   - {_comment(c, 200)}" for c in cites)
    pre = [p for p in case.preconditions if str(p).strip()]
    if pre:
        head.append("// Preconditions:")
        head.extend(f"//   - {_comment(p, 300)}" for p in pre)
    head += ["", "import { test, expect } from './_fixtures';", ""]
    title = f"{case.id}: {case.title}"
    head.append(f"test({ts_str(title)}, {{ annotation: {{ type: 'case', description: {ts_str(case.id)} }} }}, "
                "async ({ page, tg }) => {")
    return "\n".join(head + body + ["  await tg.finish();", "});", ""])


# ======================================================================================================================
# _fixtures.ts and playwright.config.ts
# ======================================================================================================================
_FIXTURES_TS = r"""// Generated by testgen (stage 6): fixtures shared by every spec. Deterministic; do not edit by hand.
//   - guards: requests to hosts outside the allowed list are aborted and recorded
//   - evidence: steps.json, asserts.json, console.json, network.json, page.json are attached to every test (also on failure)
//   - tg.step(): one step, tg.check(): one assertion (all assertions of a case run), tg.finish(): throws the failed ones
import { test as base, expect } from '@playwright/test';
import type { Locator, Page, Request } from '@playwright/test';

export { expect };

const ALLOWED_HOSTS: string[] = __ALLOWED_HOSTS__;
const DENY_CLICK_TEXT: string[] = __DENY_CLICK_TEXT__;
const EXPECT_TIMEOUT_MS = __EXPECT_TIMEOUT__;
const MAX_ERROR_CHARS = 2000;
const MAX_LIST = 200;
const SECRET_PREFIX = 'TESTGEN_SECRET_';

type StepRecord = { i: number; action: string; target: string | null; ok: boolean; ms: number; error?: string };
// on failure: `url` the page it was checked on; `elsewhere` how many visible elements of the whole page hold the expected
// text (text checks only): > 0 means the text is shown but not where the locator points
type AssertRecord = { id: string; kind: string; ok: boolean; found: number; expected: string; actual?: string; error?: string;
  url?: string; elsewhere?: number };

// Messages never carry a secret: any value of a TESTGEN_SECRET_* variable (4+ characters) is replaced by its name.
function scrub(text: unknown): string {
  let out = String(text ?? '').replace(/\u001b\[[0-9;]*m/g, '');
  for (const [key, value] of Object.entries(process.env)) {
    if (key.startsWith(SECRET_PREFIX) && value && value.length >= 4) {
      out = out.split(value).join('{{secret.' + key.slice(SECRET_PREFIX.length).toLowerCase() + '}}');
    }
  }
  return out;
}

function clip(text: string, max: number = MAX_ERROR_CHARS): string {
  return text.length > max ? text.slice(0, max - 3) + '...' : text;
}

function oneLine(text: string, max: number = 600): string {
  const noLog = text.split(/\n\s*Call log:/)[0];
  return clip(noLog.replace(/\s+/g, ' ').trim(), max);
}

function errorText(e: unknown): string {
  return scrub(e instanceof Error ? e.message : String(e));
}

function hostAllowed(raw: string): boolean {
  let u: URL;
  try {
    u = new URL(raw);
  } catch {
    return false;
  }
  if (u.protocol === 'data:' || u.protocol === 'about:' || u.protocol === 'blob:') return true;
  if (u.protocol !== 'http:' && u.protocol !== 'https:' && u.protocol !== 'ws:' && u.protocol !== 'wss:') return false;
  const strip = (h: string) => h.replace(/^\[|\]$/g, '').toLowerCase();
  const host = strip(u.hostname);
  const hostPort = u.port ? host + ':' + u.port : host;
  for (const rule of ALLOWED_HOSTS) {
    const r = strip(rule);
    if (r.startsWith('*.')) {
      if (host.endsWith(r.slice(1))) return true;
    } else if (/:\d+$/.test(r) && !r.includes('::')) {
      if (hostPort === r) return true;
    } else if (host === r) {
      return true;
    }
  }
  return false;
}

async function countOf(loc: Locator | null): Promise<number> {
  if (!loc) return 0;
  try {
    return await loc.count();
  } catch {
    return 0;
  }
}

const escapeRe = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
const DENY = DENY_CLICK_TEXT.map((w) => w.trim()).filter(Boolean).map(
  (w) => new RegExp('(?<![\\p{L}\\p{N}_])' + escapeRe(w).replace(/\s+/g, '\\s+') + '(?![\\p{L}\\p{N}_])', 'iu'),
);

const near = (a: number, b: number) => Math.abs(a - b) < 0.005;

export const test = base.extend<{ tg: TestGen }>({
  tg: async ({ page, context }, use, testInfo) => {
    const steps: StepRecord[] = [];
    const asserts: AssertRecord[] = [];
    const consoleLog: { type: string; text: string; url: string }[] = [];
    const network: { method: string; url: string; status?: number; failure?: string }[] = [];
    const blocked = new Set<Request>();
    let lastStatus: number | null = null;
    let firstGoto: number | null | undefined = undefined;

    await context.route('**/*', async (route) => {
      const req = route.request();
      if (!hostAllowed(req.url())) {
        blocked.add(req);
        if (network.length < MAX_LIST) {
          network.push({ method: req.method(), url: clip(scrub(req.url()), 300), failure: 'blocked: host not in the allowed hosts' });
        }
        await route.abort('blockedbyclient');
        return;
      }
      await route.fallback();
    });
    await context.routeWebSocket((u) => !hostAllowed(u.href), (ws) => ws.close());
    context.on('console', (m) => {
      if ((m.type() === 'error' || m.type() === 'warning') && consoleLog.length < MAX_LIST) {
        consoleLog.push({ type: m.type(), text: clip(scrub(m.text()), 500), url: scrub(m.location().url || '') });
      }
    });
    context.on('weberror', (w) => {
      if (consoleLog.length < MAX_LIST) {
        consoleLog.push({ type: 'pageerror', text: clip(scrub(w.error().message), 500), url: scrub(w.page()?.url() ?? '') });
      }
    });
    context.on('response', (r) => {
      if (r.status() >= 400 && network.length < MAX_LIST) {
        network.push({ method: r.request().method(), url: clip(scrub(r.url()), 300), status: r.status() });
      }
    });
    context.on('requestfailed', (r) => {
      if (!blocked.has(r) && network.length < MAX_LIST) {
        network.push({ method: r.method(), url: clip(scrub(r.url()), 300), failure: scrub(r.failure()?.errorText ?? 'failed') });
      }
    });
    page.on('response', (r) => {
      const req = r.request();
      if (req.isNavigationRequest() && req.frame() === page.mainFrame()) lastStatus = r.status();
    });

    const tg: TestGen = {
      expectTimeout: EXPECT_TIMEOUT_MS,

      async step(i, action, target, fn, label) {
        const t0 = Date.now();
        const name = label ?? (target ? scrub(String(target)) : null);
        try {
          await fn(target as Locator);
          steps.push({ i, action, target: name, ok: true, ms: Date.now() - t0 });
        } catch (e) {
          const msg = clip(errorText(e));
          steps.push({ i, action, target: name, ok: false, ms: Date.now() - t0, error: msg });
          if (msg.startsWith('[testgen:blocked')) throw new Error(msg);
          const found = await countOf(target);
          throw new Error(`[testgen:step i=${i} action=${action} found=${found}] ${msg}`);
        }
      },

      async check(id, kind, target, fn, expected, actualFn, probeText) {
        let ok = true;
        let error: string | undefined;
        try {
          await fn(target as Locator);
        } catch (e) {
          ok = false;
          error = clip(errorText(e));
        }
        const found = target ? await countOf(target) : 1;
        const rec: AssertRecord = { id, kind, ok, found, expected };
        if (!ok) {
          if (actualFn && found > 0) {
            try {
              const v = await actualFn(target as Locator);
              rec.actual = clip(scrub(typeof v === 'string' ? v : JSON.stringify(v)), 300);
            } catch {
              // the actual value is a courtesy: the failure above is what counts
            }
          }
          rec.error = error;
          try {
            rec.url = scrub(page.url());
          } catch {
            // the page may be gone
          }
          if (probeText) {
            try {
              rec.elsewhere = await page.getByText(probeText).filter({ visible: true }).count();
            } catch {
              // diagnostic only
            }
          }
        }
        asserts.push(rec);
      },

      async finish() {
        const failed = asserts.filter((a) => !a.ok);
        if (failed.length) {
          throw new Error(
            failed.map((a) => `[testgen:assert id=${a.id} kind=${a.kind} found=${a.found}] ${oneLine(a.error ?? '')}`).join('\n'),
          );
        }
      },

      async whenPresent(el, fn) {
        if ((await countOf(el)) === 0) return;
        await fn();
      },

      async goto(url) {
        const first = firstGoto === undefined;
        if (first) firstGoto = null;
        const r = await page.goto(url);
        if (r) lastStatus = r.status();
        if (first) firstGoto = r ? r.status() : lastStatus;
      },
      async goBack() {
        await page.goBack();
      },
      async reload() {
        await page.reload();
      },
      status: () => lastStatus,

      async click(el) {
        if (DENY.length) {
          const names: string[] = await el.evaluate((node: Element) => {
            const out: string[] = [];
            const push = (v: string | null | undefined) => {
              const t = (v ?? '').replace(/\s+/g, ' ').trim();
              if (t) out.push(t);
            };
            const e = node as HTMLElement;
            push(e.getAttribute('aria-label'));
            for (const id of (e.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean)) {
              push(document.getElementById(id)?.textContent);
            }
            push(e.innerText);
            push(e.textContent);
            if (e.tagName === 'INPUT') push((e as HTMLInputElement).value);
            for (const l of Array.from((e as HTMLInputElement).labels ?? [])) push(l.textContent);
            push(e.getAttribute('title'));
            push(e.getAttribute('alt'));
            return out;
          });
          for (const name of names) {
            if (DENY.some((re) => re.test(name))) throw new Error('[testgen:blocked destructive] ' + clip(scrub(name), 120));
          }
        }
        await el.click();
      },

      round(x, n = 0) {
        return Number(Math.round(Number(x + 'e' + n)) + 'e-' + n);
      },
      fmt(x) {
        return String(Number(x.toFixed(2)));
      },
      hasNumber(text, x, exact) {
        const nums = (String(text ?? '').match(/-?\d[\d,]*(?:\.\d+)?/g) ?? []).map((s) => Number(s.replace(/,/g, '')));
        return exact ? nums.length === 1 && near(nums[0], x) : nums.some((n) => near(n, x));
      },
      urlHas(u, part) {
        const href = u.href;
        if (href.includes(part)) return true;
        try {
          return decodeURIComponent(href.replace(/\+/g, ' ')).includes(part);
        } catch {
          return false;
        }
      },
      eachProblem(texts, mode, expected, negate) {
        if (!texts.length) return 'no element matched the locator';
        const norm = (s: string) => s.replace(/\s+/g, ' ').trim();
        const want = norm(expected);
        const bad: string[] = [];
        texts.forEach((raw, i) => {
          const t = norm(raw);
          const hit =
            mode === 'starts_with' ? t.startsWith(want) : mode === 'ends_with' ? t.endsWith(want) : mode === 'equals' ? t === want : t.includes(want);
          if (hit === negate) bad.push(`#${i + 1} ${JSON.stringify(t.slice(0, 80))}`);
        });
        if (!bad.length) return '';
        return `${bad.length} of ${texts.length} element(s) ${negate ? 'match' : 'do not match'} ${mode} ${JSON.stringify(want)}: ${bad.slice(0, 5).join(', ')}`;
      },
    };

    await use(tg);

    // Evidence: runs after the test body, also when it failed.
    let title = '';
    let finalUrl = '';
    try {
      finalUrl = scrub(page.url());
      title = scrub(await page.title());
    } catch {
      // the page may be closed (test timeout, crash)
    }
    const attach = async (name: string, body: unknown) => {
      await testInfo.attach(name, { body: JSON.stringify(body), contentType: 'application/json' });
    };
    await attach('steps.json', steps);
    await attach('asserts.json', asserts);
    await attach('console.json', consoleLog);
    await attach('network.json', network);
    await attach('page.json', { final_url: finalUrl, title, first_goto_status: firstGoto ?? null });
  },
});

export interface TestGen {
  expectTimeout: number;
  step(i: number, action: string, target: Locator | null, fn: (el: Locator) => Promise<unknown> | unknown, label?: string): Promise<void>;
  check(
    id: string,
    kind: string,
    target: Locator | null,
    fn: (el: Locator) => Promise<unknown> | unknown,
    expected: string,
    actualFn?: ((el: Locator) => Promise<unknown>) | null,
    probeText?: string | null,
  ): Promise<void>;
  finish(): Promise<void>;
  whenPresent(el: Locator, fn: () => Promise<unknown> | unknown): Promise<void>;
  goto(url: string): Promise<void>;
  goBack(): Promise<void>;
  reload(): Promise<void>;
  status(): number | null;
  click(el: Locator): Promise<void>;
  round(x: number, n?: number): number;
  fmt(x: number): string;
  hasNumber(text: string | null, x: number, exact: boolean): boolean;
  urlHas(u: URL, part: string): boolean;
  eachProblem(texts: string[], mode: string, expected: string, negate: boolean): string;
}
"""


def _host_rules(ctx: SpecContext) -> List[str]:
    """Allowed hosts as `host`, `host:port` or `*.suffix` rules, plus the host of the base URL (the site under test)."""
    rules = set()
    for raw in list(ctx.allowed_hosts or []) + [ctx.base_url or ""]:
        raw = str(raw or "").strip().lower()
        if not raw:
            continue
        if "://" in raw:
            raw = urlsplit(raw).hostname or ""
            if not raw:
                continue
        rules.add(raw.strip("[]") if raw.startswith("[") and raw.endswith("]") else raw)
    return sorted(rules)


def render_fixtures(ctx: SpecContext) -> str:
    deny = sorted({str(w).strip().lower() for w in (ctx.deny_click_text or ()) if str(w).strip()})
    return (_FIXTURES_TS.replace("__ALLOWED_HOSTS__", json.dumps(_host_rules(ctx)))
            .replace("__DENY_CLICK_TEXT__", json.dumps(deny))
            .replace("__EXPECT_TIMEOUT__", str(int(ctx.expect_timeout_ms))))


def render_config(ctx: SpecContext, *, json_report: str = "report/results.json") -> str:
    use = []
    if ctx.base_url:
        use.append(f"baseURL: {ts_str(ctx.base_url)}")
    use += ["screenshot: 'only-on-failure'", f"trace: {'retain-on-failure' if ctx.capture_trace else 'off'!r}", "video: 'off'",
            f"actionTimeout: {int(ctx.action_timeout_ms)}", f"navigationTimeout: {max(30000, 3 * int(ctx.action_timeout_ms))}",
            f"headless: {'false' if ctx.headed else 'true'}", "serviceWorkers: 'block'"]
    chromium = ["name: 'chromium'"]
    chrome_use = ["...devices['Desktop Chrome']"]
    if ctx.storage_state:
        chrome_use.append(f"storageState: {ts_str(ctx.storage_state)}")
    chromium.append(f"use: {{ {', '.join(chrome_use)} }}")
    projects = []
    if ctx.auth_setup_file:
        setup_re = re.escape(str(ctx.auth_setup_file).replace("\\", "/")).replace("/", "\\/")
        projects.append(f"    {{ name: 'setup', testDir: '.', testMatch: /{setup_re}$/ }},")
        chromium.append("dependencies: ['setup']")
    projects.append(f"    {{ {', '.join(chromium)} }},")
    lines = ["// Generated by testgen (stage 6). Deterministic; do not edit by hand.",
             "import { defineConfig, devices } from '@playwright/test';", "",
             "export default defineConfig({",
             "  testDir: './specs',",
             "  outputDir: 'artifacts/_pw',",
             f"  timeout: {int(ctx.test_timeout_ms)},",
             f"  expect: {{ timeout: {int(ctx.expect_timeout_ms)} }},",
             f"  retries: {int(ctx.retries)},",
             f"  workers: {max(1, int(ctx.workers))},",
             "  fullyParallel: false,",
             "  forbidOnly: true,",
             f"  reporter: [['json', {{ outputFile: {ts_str(json_report)} }}], ['list']],",
             "  use: {"]
    lines += [f"    {u}," for u in use]
    lines += ["  },", "  projects: ["] + projects + ["  ],", "});", ""]
    return "\n".join(lines)


# ======================================================================================================================
# writing
# ======================================================================================================================
def _spec_file_stem(case_id: str, taken: set) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", str(case_id).strip()).strip(".")
    if not stem or stem.startswith("_"):
        stem = "case" + stem
    base, k = stem, 2
    while stem.lower() in taken:
        stem, k = f"{base}-{k}", k + 1
    taken.add(stem.lower())
    return stem


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode("utf-8")
    if path.is_file() and path.read_bytes() == data:
        return
    path.write_bytes(data)


def _link_node_modules(run_dir: Path) -> None:
    target = runner_dir() / "node_modules"
    link = run_dir / "node_modules"
    if not target.is_dir():
        return
    if link.is_symlink():
        if Path(os.readlink(link)) == target:
            return
        link.unlink()
    elif link.exists():
        return  # a real directory: never overwritten
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pass  # e.g. no symlink right on Windows: the runner is still found through NODE_PATH by the executor


def write_specs(run_dir: Path, case_set: Any, ctx: SpecContext, *, only: Optional[Iterable[str]] = None) -> SpecPlan:
    """Write the config, the fixtures and one spec per case into `run_dir`. `only`: case ids to render (default: every
    automatable case without an open question). Cases that cannot be rendered are listed in `unsupported`, with no file.
    Stale `specs/*.spec.ts` of earlier runs are removed so the runner executes exactly the planned specs."""
    run_dir = Path(run_dir)
    cases = getattr(case_set, "cases", None)
    if cases is None and isinstance(case_set, Mapping):
        cases = case_set.get("cases")
    cases = [_as_case(c) for c in (cases if cases is not None else case_set)]
    wanted = None if only is None else {str(x) for x in only}
    plan = SpecPlan()
    specs_dir = run_dir / "specs"
    specs_dir.mkdir(parents=True, exist_ok=True)
    taken: set = set()
    keep: set = set()
    for case in sorted(cases, key=lambda c: str(c.id)):
        cid = str(case.id)
        if wanted is not None:
            if cid not in wanted:
                continue
        elif not case.automatable or case.needs_clarification:
            continue
        if cid in plan.specs or cid in plan.unsupported:
            plan.unsupported[cid] = "duplicate case id"
            plan.specs.pop(cid, None)
            continue
        try:
            text = render_spec(case, ctx)
        except SpecUnsupported as exc:
            plan.unsupported[cid] = str(exc)
            continue
        rel = f"specs/{_spec_file_stem(cid, taken)}.spec.ts"
        _write(run_dir / rel, text)
        plan.specs[cid] = rel
        keep.add(rel)
    for stale in sorted(specs_dir.glob("*.spec.ts")):
        if f"specs/{stale.name}" not in keep:
            stale.unlink()
    _write(specs_dir / "_fixtures.ts", render_fixtures(ctx))
    _write(run_dir / "playwright.config.ts", render_config(ctx))
    _link_node_modules(run_dir)
    plan.files = sorted(["playwright.config.ts", "specs/_fixtures.ts", *keep])
    return plan
