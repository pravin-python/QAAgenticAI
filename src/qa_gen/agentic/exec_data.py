"""Stage 5 data side: test data, secrets, login profiles, redaction and the execute settings of `testgen.yaml`.

Secrets are the one thing that must never leak. The rules this module enforces:
- the test-data file holds `data:` (plain values, written into specs as literals), `secrets:` (a literal, or `${ENV_NAME}`
  read from the environment and the project's `.env`; the value is never printed or logged) and `auth_profiles:`;
- the designer reads only the NAMES of the secrets (`design_checks.load_test_data`); an `auth_profiles:` key is ignored there;
- a spec reads a secret only as `process.env.TESTGEN_SECRET_<NAME>` (see `secret_env_name`); the executor passes it in the
  child process environment (`runner_env`); no generated file holds a value;
- everything that comes back from a run (stdout, reports, evidence) goes through `redact` / `redact_file`.

Short secrets: a secret value of at least 4 characters is replaced wherever it appears (also in its encoded forms). A shorter
value would also hit ordinary text, so it is replaced only as a whole word (not inside a longer word or number), and a value
that is just a common short token (`0`, `1`, `true`, `no`, `on` ...) is not redacted at all: it is no secret, and replacing it
would wreck the output.
"""

from __future__ import annotations

import base64
import html
import json
import os
import re
import shlex
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import quote, quote_plus, urljoin, urlsplit

# The click-text denylist (case-insensitive, matched on the accessible name or text of the click target at run time).
# One constant: spec_gen (fixture guard) and execute_stage import it.
DEFAULT_DENY_CLICK_TEXT: Tuple[str, ...] = (
    "place order", "pay now", "pay", "delete", "remove account", "cancel order", "confirm purchase", "submit order",
)
DEFAULT_TIMEOUTS_MS: Dict[str, int] = {"action_ms": 10000, "expect_ms": 5000, "test_ms": 60000, "login_ms": 15000}
SECRET_ENV_PREFIX = "TESTGEN_SECRET_"
MIN_SECRET_LEN = 4  # shorter values are redacted as whole words only
COMMON_SHORT_TOKENS = frozenset({"0", "1", "true", "false", "yes", "no", "on", "off", "null", "none", "nil", "y", "n"})

_PLACEHOLDER = re.compile(r"\{\{\s*(?:(data|secret)\.([\w.\-]+)|(unique|run_id))\s*\}\}")
_ANY_PLACEHOLDER = r"\{\{\s*(?:(?:data|secret)\.[\w.\-]+|unique|run_id)\s*\}\}"
_WHOLE_PLACEHOLDER = re.compile(r"^\{\{\s*(data|secret)\.([\w.\-]+)\s*\}\}$")
_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_NAME = re.compile(r"^[\w.\-]+$")


# ======================================================================================================================
# data model
# ======================================================================================================================
@dataclass(frozen=True)
class AuthProfile:
    """A login the executor performs once (a Playwright setup test) and reuses as `storageState`. `user` and `password` are
    placeholders (`{{secret.x}}` or `{{data.x}}`), never literals. A field given as Playwright locator code
    (`page.getByLabel('Email')`) is pasted as it is; any other text is a CSS selector."""

    name: str
    login_url: str
    user: str
    password: str
    user_field: Optional[str] = None
    password_field: Optional[str] = None
    submit: Optional[str] = None
    success_url_contains: Optional[str] = None
    success_visible: Optional[str] = None
    failure_visible: Optional[str] = None


@dataclass
class ExecData:
    data: Dict[str, str] = field(default_factory=dict)
    secrets: Dict[str, str] = field(default_factory=dict, repr=False)  # VALUES: never print this field
    auth_profiles: Dict[str, AuthProfile] = field(default_factory=dict)
    source: Optional[str] = None
    missing_secrets: List[str] = field(default_factory=list)  # `${ENV}` references that were unset (not an error)

    def public(self) -> Dict[str, Any]:
        """The safe view (names only) for execution.json and logs."""
        return {"source": self.source, "data": dict(sorted(self.data.items())), "secrets": sorted(self.secrets),
                "missing_secrets": sorted(self.missing_secrets), "auth_profiles": sorted(self.auth_profiles)}


@dataclass
class ExecSettings:
    base_url: Optional[str] = None
    allowed_hosts: List[str] = field(default_factory=list)
    destructive_actions: str = "deny"  # deny | allow
    deny_click_text: List[str] = field(default_factory=lambda: list(DEFAULT_DENY_CLICK_TEXT))
    allow_writes: bool = False
    auth: Optional[str] = None  # name of an auth profile of the test data
    timeouts: Dict[str, int] = field(default_factory=lambda: dict(DEFAULT_TIMEOUTS_MS))  # keys of DEFAULT_TIMEOUTS_MS


# ======================================================================================================================
# env names
# ======================================================================================================================
def secret_env_name(name: str) -> str:
    """`pw-1` -> `TESTGEN_SECRET_PW_1`: the environment variable a spec reads a secret from."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("a secret needs a non-empty name")
    return SECRET_ENV_PREFIX + re.sub(r"[^A-Za-z0-9_]", "_", name.strip()).upper()


def _check_env_collisions(names: Iterable[str]) -> None:
    seen: Dict[str, str] = {}
    for n in sorted(names):
        env = secret_env_name(n)
        if env in seen and seen[env] != n:
            raise ValueError(f"test data: secrets '{seen[env]}' and '{n}' would share the environment variable {env}; "
                             "rename one of them")
        seen[env] = n


# ======================================================================================================================
# loading
# ======================================================================================================================
def _project_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _default_env(dotenv_path: Optional[Path] = None) -> Dict[str, str]:
    """os.environ plus the project's `.env` (the process environment wins). Read in memory, never printed."""
    merged: Dict[str, str] = {}
    try:
        from dotenv import dotenv_values

        for k, v in dotenv_values(dotenv_path or (_project_root() / ".env")).items():
            if v is not None:
                merged[k] = v
    except Exception:
        pass
    merged.update(os.environ)
    return merged


def _scalar(v: Any, what: str) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (str, int, float)):
        return str(v)
    raise ValueError(f"test data: {what} must be a text or number value")


def _secret_entries(raw: Any) -> List[Tuple[str, Optional[str]]]:
    """(name, value-or-None) of `secrets:`. A map `name: value`; a list of names (value from the env var of that name), of
    `{name: x, value: v}` or of one-key maps. Anything else is refused (never guess a value from a name)."""
    if raw in (None, ""):
        return []
    out: List[Tuple[str, Optional[str]]] = []
    if isinstance(raw, dict):
        for k, v in raw.items():
            out.append((str(k), None if v is None else _scalar(v, f"secret '{k}'")))
        return out
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                out.append((item, "${" + item + "}"))
            elif isinstance(item, dict) and isinstance(item.get("name"), str):
                v = item.get("value")
                out.append((item["name"], None if v is None else _scalar(v, f"secret '{item['name']}'")))
            elif isinstance(item, dict):
                for k, v in item.items():
                    out.append((str(k), None if v is None else _scalar(v, f"secret '{k}'")))
            else:
                raise ValueError("test data: each entry of `secrets:` must be a name or a `name: value` map")
        return out
    raise ValueError("test data: `secrets:` must be a map of name: value (or a list of names)")


def _parse_profile(name: str, raw: Any, data: Mapping[str, str], secrets_defined: Sequence[str]) -> AuthProfile:
    where = f"test data: auth_profiles.{name}"
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be a map (login_url, user, password ...)")
    fields = set(AuthProfile.__dataclass_fields__) - {"name"}
    unknown = sorted(str(k) for k in raw if str(k) not in fields)
    if unknown:
        raise ValueError(f"{where}: unknown field(s) {', '.join(unknown)} (allowed: {', '.join(sorted(fields))})")
    for req in ("login_url", "user", "password"):
        if not isinstance(raw.get(req), str) or not raw[req].strip():
            raise ValueError(f"{where}: missing required field '{req}'")
    for k, v in raw.items():
        if v is not None and not isinstance(v, str):
            raise ValueError(f"{where}.{k} must be text")
    for who in ("user", "password"):
        m = _WHOLE_PLACEHOLDER.match(raw[who].strip())
        if not m:
            # the literal is not echoed: it may be the password itself
            raise ValueError(f"{where}.{who} must be a placeholder like {{{{secret.{who}}}}} or {{{{data.{who}}}}}, "
                             "never a literal value")
        kind, ref = m.group(1), m.group(2)
        if kind == "secret" and ref not in secrets_defined:
            raise ValueError(f"{where}.{who} refers to {{{{secret.{ref}}}}}, which `secrets:` does not define")
        if kind == "data" and ref not in data:
            raise ValueError(f"{where}.{who} refers to {{{{data.{ref}}}}}, which `data:` does not define")
    values = {k: (v.strip() if isinstance(v, str) and v.strip() else None) for k, v in raw.items()}
    return AuthProfile(name=name, **{k: values.get(k) for k in sorted(fields)})  # type: ignore[arg-type]


def load_exec_data(path: Optional[Path], env: Optional[Mapping[str, str]] = None, *,
                   dotenv_path: Optional[Path] = None) -> ExecData:
    """Read the test-data file. `env` is the mapping `${NAME}` references resolve against; None = os.environ plus the
    project's `.env`. An unset (or empty) reference is not an exception: the name goes to `missing_secrets`."""
    if not path:
        return ExecData()
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"test data file not found: {p}")
    import yaml

    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise ValueError(f"test data {p.name} is not valid YAML: {str(e).splitlines()[0] if str(e) else 'parse error'}")
    if not isinstance(raw, dict):
        raise ValueError(f"test data {p.name}: the top level must be a map (data:, secrets:, auth_profiles:)")

    raw_data = raw.get("data") or {}
    if not isinstance(raw_data, dict):
        raise ValueError("test data: `data:` must be a map of name: value")
    data: Dict[str, str] = {}
    for k, v in raw_data.items():
        text = _scalar(v, f"data '{k}'")
        if re.search(r"\{\{\s*secret\.", text):
            raise ValueError(f"test data: data '{k}' refers to a secret; put it under `secrets:` instead")
        data[str(k)] = text

    entries = _secret_entries(raw.get("secrets"))
    _check_env_collisions(n for n, _ in entries)
    environment = _default_env(dotenv_path) if env is None else env
    secrets: Dict[str, str] = {}
    missing: List[str] = []
    for name, value in entries:
        if value is None or value == "":
            missing.append(name)
            continue
        unset = False

        def sub(m: "re.Match[str]") -> str:
            nonlocal unset
            got = environment.get(m.group(1))
            if got is None or got == "":
                unset = True
                return ""
            return got

        resolved = _ENV_REF.sub(sub, value)
        if unset or resolved == "":
            missing.append(name)
        else:
            secrets[name] = resolved

    profiles_raw = raw.get("auth_profiles") or {}
    if not isinstance(profiles_raw, dict):
        raise ValueError("test data: `auth_profiles:` must be a map of profile name: settings")
    defined = [n for n, _ in entries]
    profiles = {str(k): _parse_profile(str(k), v, data, defined) for k, v in profiles_raw.items()}
    return ExecData(data=data, secrets=secrets, auth_profiles=profiles, source=str(p),
                    missing_secrets=sorted(set(missing)))


# ======================================================================================================================
# settings (testgen.yaml projects.<id>.execute)
# ======================================================================================================================
def _host_of(value: str) -> str:
    v = value.strip()
    if "://" in v:
        return (urlsplit(v).hostname or "").lower()
    return v.split("/")[0].split(":")[0].lower()


def _strict_bool(v: Any, what: str) -> bool:
    if not isinstance(v, bool):
        raise ValueError(f"testgen.yaml execute.{what} must be true or false")
    return v


def _text_list(v: Any, what: str) -> List[str]:
    if v is None:
        return []
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise ValueError(f"testgen.yaml execute.{what} must be a list of text values")
    return [x.strip() for x in v if x.strip()]


def load_exec_settings(project_id: str, path: Optional[Path] = None) -> ExecSettings:
    """`projects.<id>.execute` of testgen.yaml; every key is optional and the defaults are the safe ones (destructive
    clicks denied, no writes, only localhost). `deny_click_text` ADDS to the default list: to click such a control anyway set
    `destructive_actions: allow`."""
    s = ExecSettings()
    if path is None:
        from .themes import config_path

        path = config_path()
    p = Path(path)
    if not p.is_file():
        return s
    import yaml

    try:
        doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise ValueError(f"{p.name} is not valid YAML: {str(e).splitlines()[0] if str(e) else 'parse error'}")
    block = (((doc.get("projects") or {}) if isinstance(doc, dict) else {}).get(project_id) or {})
    block = block.get("execute") if isinstance(block, dict) else None
    if block is None:
        return s
    if not isinstance(block, dict):
        raise ValueError(f"testgen.yaml projects.{project_id}.execute must be a map")
    known = {"base_url", "allowed_hosts", "destructive_actions", "deny_click_text", "allow_writes", "auth", "timeouts"}
    unknown = sorted(str(k) for k in block if k not in known)
    if unknown:
        raise ValueError(f"testgen.yaml execute: unknown key(s) {', '.join(unknown)} (allowed: {', '.join(sorted(known))})")
    if block.get("base_url") is not None:
        if not isinstance(block["base_url"], str) or not re.match(r"^https?://[^/\s]+", block["base_url"].strip()):
            raise ValueError("testgen.yaml execute.base_url must be an http(s) URL")
        s.base_url = block["base_url"].strip().rstrip("/")
    s.allowed_hosts = sorted({h for h in (_host_of(x) for x in _text_list(block.get("allowed_hosts"), "allowed_hosts")) if h})
    da = block.get("destructive_actions", "deny")
    if not isinstance(da, str) or da.strip().lower() not in {"deny", "allow"}:
        raise ValueError("testgen.yaml execute.destructive_actions must be `deny` or `allow`")
    s.destructive_actions = da.strip().lower()
    extra = _text_list(block.get("deny_click_text"), "deny_click_text")
    seen = {x.lower() for x in DEFAULT_DENY_CLICK_TEXT}
    s.deny_click_text = list(DEFAULT_DENY_CLICK_TEXT) + [x for x in extra if not (x.lower() in seen or seen.add(x.lower()))]
    if "allow_writes" in block:
        s.allow_writes = _strict_bool(block["allow_writes"], "allow_writes")
    if block.get("auth") is not None:
        if not isinstance(block["auth"], str) or not block["auth"].strip():
            raise ValueError("testgen.yaml execute.auth must be the name of an auth profile")
        s.auth = block["auth"].strip()
    t = block.get("timeouts")
    if t is not None:
        if not isinstance(t, dict):
            raise ValueError("testgen.yaml execute.timeouts must be a map")
        for k, v in t.items():
            if k not in DEFAULT_TIMEOUTS_MS:
                raise ValueError(f"testgen.yaml execute.timeouts: unknown key '{k}' (allowed: "
                                 f"{', '.join(sorted(DEFAULT_TIMEOUTS_MS))})")
            if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
                raise ValueError(f"testgen.yaml execute.timeouts.{k} must be a positive number of milliseconds")
            s.timeouts[k] = v
    return s


# ======================================================================================================================
# placeholders
# ======================================================================================================================
def placeholders_in(text: Any) -> List[Tuple[str, str]]:
    """`[("data","x"), ("secret","pw"), ("unique","")]` in order of appearance, without repeats."""
    out: List[Tuple[str, str]] = []
    if not isinstance(text, str):
        return out
    for m in _PLACEHOLDER.finditer(text):
        item = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), "")
        if item not in out:
            out.append(item)
    return out


def _g(obj: Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _strings(v: Any) -> Iterable[str]:
    if isinstance(v, str):
        yield v
    elif isinstance(v, dict):
        for x in v.values():
            yield from _strings(x)
    elif isinstance(v, (list, tuple)):
        for x in v:
            yield from _strings(x)


def _case_texts(case: Any) -> Tuple[List[str], List[str]]:
    """(texts holding placeholders, data names referenced by derived inputs) of one case."""
    texts: List[str] = []
    refs: List[str] = []
    for st in _g(case, "steps", None) or []:
        texts += [x for x in (_g(st, "data"), _g(st, "url")) if isinstance(x, str)]
    for a in _g(case, "assertions", None) or []:
        texts += list(_strings(_g(a, "expected")))
        derived = _g(a, "derived")
        for inp in (_g(derived, "inputs", None) or []) if derived is not None else []:
            if isinstance(inp, dict):
                if isinstance(inp.get("data"), str) and inp["data"].strip():
                    refs.append(inp["data"].strip())
                texts += list(_strings(inp.get("value")))
    return texts, refs


def missing_for_cases(cases: Any, exec_data: ExecData, known_data: Optional[Mapping[str, Any]] = None) -> Dict[str, List[str]]:
    """Case id -> sorted `["data.x", "secret.y"]` the executor cannot resolve. Scans step `data` and `url`, assertion
    `expected` strings (and derived inputs); preconditions are prose and are ignored. `{{unique}}` and `{{run_id}}` always
    resolve. A `{{data.x}}` resolves from `exec_data.data` or the optional `known_data`; a secret only from
    `exec_data.secrets` (a `${ENV}` reference that was unset is missing). Cases with nothing missing are left out."""
    items = _g(cases, "cases", None) if not isinstance(cases, (list, tuple)) else cases
    known = set(exec_data.data) | set(known_data or {})
    out: Dict[str, List[str]] = {}
    for case in items or []:
        texts, refs = _case_texts(case)
        miss = {f"data.{r}" for r in refs if r not in known}
        for t in texts:
            for kind, name in placeholders_in(t):
                if kind == "data" and name not in known:
                    miss.add(f"data.{name}")
                elif kind == "secret" and name not in exec_data.secrets:
                    miss.add(f"secret.{name}")
        if miss:
            out[str(_g(case, "id"))] = sorted(miss)
    return dict(sorted(out.items()))


def profile_missing(profile: AuthProfile, exec_data: ExecData) -> List[str]:
    """`["secret.x"]` the login profile needs and cannot get (the login is then `blocked`)."""
    miss = []
    for text in (profile.user, profile.password):
        for kind, name in placeholders_in(text):
            if (kind == "secret" and name not in exec_data.secrets) or (kind == "data" and name not in exec_data.data):
                miss.append(f"{kind}.{name}")
    return sorted(set(miss))


def runner_env(exec_data: ExecData, *, unique: str, run_id: str) -> Dict[str, str]:
    """The child-process environment of the runner: only the secrets, the unique token and the run id (no data values, no
    other variable of this process)."""
    _check_env_collisions(exec_data.secrets)
    env = {secret_env_name(n): v for n, v in exec_data.secrets.items()}
    env["TESTGEN_UNIQUE"] = unique
    env["TESTGEN_RUN_ID"] = run_id
    return env


# ======================================================================================================================
# redaction
# ======================================================================================================================
def _b64_variants(raw: bytes) -> List[str]:
    """Standard and URL-safe base64 of the value alone and of the value inside a longer base64 text at each of the three
    alignments (only the characters that do not depend on the neighbouring bytes)."""
    out: List[str] = []
    for enc in (base64.b64encode, base64.urlsafe_b64encode):
        full = enc(raw).decode("ascii")
        out += [full, full.rstrip("=")]
        for k in (1, 2):
            s = enc(b"\x00" * k + raw).decode("ascii").rstrip("=")
            s = s[(2 if k == 1 else 3):]
            if (k + len(raw)) % 3:
                s = s[:-1]
            if len(s) >= 8:
                out.append(s)
    return out


def _lower_pct(s: str) -> str:
    return re.sub(r"%[0-9A-F]{2}", lambda m: m.group(0).lower(), s)


def _forms(v: str) -> List[str]:
    forms = [v]
    j = json.dumps(v)[1:-1]
    jn = json.dumps(v, ensure_ascii=False)[1:-1]
    forms += [j, jn, json.dumps(j)[1:-1], repr(v)[1:-1]]
    q = [quote(v, safe=""), quote(v), quote(v, safe="-_.!~*'()"), quote(v, safe=";/?:@&=+$,#-_.!~*'()"),
         quote_plus(v), quote_plus(v, safe="/"), quote(quote(v, safe=""), safe="")]
    forms += q + [_lower_pct(x) for x in q]
    forms += [shlex.quote(v), re.sub(r"([^A-Za-z0-9_@%+=:,./-])", r"\\\1", v),
              re.sub(r'(["\\$`])', r"\\\1", v)]
    h = [html.escape(v), html.escape(v, quote=False), html.escape(v).replace("&#x27;", "&#39;")]
    forms += h
    forms += _b64_variants(v.encode("utf-8"))
    return [f for f in dict.fromkeys(forms) if f and (f == v or len(f) >= MIN_SECRET_LEN)]


def _is_common_token(v: str) -> bool:
    return v.strip().lower() in COMMON_SHORT_TOKENS


@lru_cache(maxsize=32)
def _redactor(items: Tuple[Tuple[str, str], ...]) -> Optional[Tuple["re.Pattern[str]", Dict[str, str]]]:
    """(pattern, group name -> secret name) for the secrets, or None when nothing is to be redacted."""
    pairs: Dict[str, str] = {}  # text to find -> secret name (first name in sorted order wins)
    short: List[Tuple[str, str]] = []
    for name, value in items:
        if not value or not value.strip() or _is_common_token(value):
            continue
        if len(value) >= MIN_SECRET_LEN:
            for f in _forms(value):
                pairs.setdefault(f, name)
        else:
            short.append((value, name))
    parts: List[Tuple[int, str, str, str]] = []  # (length, group, regex, secret name)
    for text, name in pairs.items():
        g = f"s{len(parts)}"
        parts.append((len(text), g, re.escape(text), name))
    for value, name in short:
        g = f"s{len(parts)}"
        parts.append((len(value), g, f"(?<![A-Za-z0-9]){re.escape(value)}(?![A-Za-z0-9])", name))
    if not parts:
        return None
    parts.sort(key=lambda p: -p[0])  # longest first: a secret containing another is replaced whole
    # a placeholder already in the text is kept as it is (redacting twice gives the same text); it comes last, so a
    # secret that starts earlier still wins
    alternatives = [f"(?P<{g}>{rx})" for _, g, rx, _ in parts] + [f"(?P<keep>{_ANY_PLACEHOLDER})"]
    return re.compile("|".join(alternatives)), {g: name for _, g, _, name in parts}


def _items(exec_data: Any) -> Tuple[Tuple[str, str], ...]:
    secrets = getattr(exec_data, "secrets", None) or {}
    return tuple(sorted((str(k), str(v)) for k, v in secrets.items() if v is not None))


def redact(text: str, exec_data: ExecData) -> str:
    """Every secret value in `text` (raw, URL-encoded, JSON-escaped, shell-quoted, base64, HTML-escaped) becomes
    `{{secret.NAME}}`. One pass, longest match first, so a secret that contains another is replaced whole and the
    placeholders written are never scanned again. Values shorter than 4 characters: whole words only; common tokens
    (`1`, `true` ...) are not redacted. Not a str: returned unchanged."""
    if not isinstance(text, str) or not text:
        return text
    compiled = _redactor(_items(exec_data))
    if compiled is None:
        return text
    pat, names = compiled

    def repl(m: "re.Match[str]") -> str:
        if m.group("keep") is not None:
            return m.group(0)
        return "{{secret." + names[m.lastgroup or ""] + "}}"

    return pat.sub(repl, text)


def redact_tree(obj: Any, exec_data: ExecData) -> Any:
    """A new dict / list / tuple / set / str with every string (and dict key) redacted; other values are kept."""
    if isinstance(obj, str):
        return redact(obj, exec_data)
    if isinstance(obj, dict):
        return {(redact(k, exec_data) if isinstance(k, str) else k): redact_tree(v, exec_data) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_tree(x, exec_data) for x in obj]
    if isinstance(obj, tuple):
        return tuple(redact_tree(x, exec_data) for x in obj)
    if isinstance(obj, (set, frozenset)):
        return type(obj)(redact_tree(x, exec_data) for x in obj)
    return obj


BINARY_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".avif", ".zip", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".tar",
    ".webm", ".mp4", ".mov", ".avi", ".mkv", ".pdf", ".woff", ".woff2", ".ttf", ".otf", ".eot", ".wasm", ".bin", ".so",
    ".exe", ".dll", ".jar", ".pyc", ".sqlite", ".db", ".trace",
})


def redact_file(path: Path, exec_data: ExecData) -> bool:
    """Redact a text file in place; True when something was replaced. Binary files (by suffix, or a NUL byte) are left alone:
    a Playwright trace or a screenshot is not scanned (the executor turns tracing off when a secret is used)."""
    p = Path(path)
    if p.suffix.lower() in BINARY_SUFFIXES or p.is_symlink() or not p.is_file():
        return False
    if _redactor(_items(exec_data)) is None:
        return False
    try:
        raw = p.read_bytes()
    except OSError:
        return False
    if b"\x00" in raw:
        return False
    text = raw.decode("utf-8", errors="surrogateescape")
    new = redact(text, exec_data)
    if new == text:
        return False
    tmp = p.with_name(p.name + ".redact.tmp")
    tmp.write_bytes(new.encode("utf-8", errors="surrogateescape"))
    try:
        os.chmod(tmp, p.stat().st_mode & 0o7777)
    except OSError:
        pass
    os.replace(tmp, p)
    return True


def redact_dir(root: Path, exec_data: ExecData) -> List[str]:
    """`redact_file` on every regular file under `root` (symlinks, such as `node_modules`, are not followed); the
    relative paths that changed, sorted."""
    changed: List[str] = []
    base = Path(root)
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not (Path(dirpath) / d).is_symlink())
        for fn in sorted(filenames):
            fp = Path(dirpath) / fn
            if redact_file(fp, exec_data):
                changed.append(fp.relative_to(base).as_posix())
    return sorted(changed)


# ======================================================================================================================
# login (Playwright setup test)
# ======================================================================================================================
def storage_state_fresh(path: Path, *, max_age_s: int = 6 * 3600) -> bool:
    """True when the saved session exists, is valid storage-state JSON and is younger than `max_age_s`."""
    p = Path(path)
    try:
        if not p.is_file() or time.time() - p.stat().st_mtime > max_age_s:
            return False
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(doc, dict) and isinstance(doc.get("cookies"), list)


def _ts(value: str) -> str:
    """A TypeScript string literal (JSON, ASCII only): no template literal, no `${` surprise, no line separator."""
    return json.dumps(value, ensure_ascii=True)


def _safe_relative(path: str) -> str:
    if not isinstance(path, str) or not path.strip():
        raise ValueError("storage_state must be a relative path inside the run folder")
    p = path.strip()
    if p.startswith(("/", "~")) or ".." in p.split("/") or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./\-]*", p) \
            or p.endswith("/") or "//" in p or re.match(r"^[A-Za-z]:", p):
        raise ValueError(f"storage_state '{path}' must be a plain relative path inside the run folder (no '..', no absolute path)")
    return p


def _origin(url: str) -> Tuple[str, str, int]:
    u = urlsplit(url)
    port = u.port or (443 if u.scheme == "https" else 80)
    return u.scheme, (u.hostname or "").lower(), port


def resolve_login_url(login_url: str, base_url: str) -> str:
    """The absolute login URL. A path starting with `/` is relative to the origin of `base_url`, other relative text to
    `base_url` as a folder. Only the host of `base_url` is accepted (ValueError otherwise)."""
    base = (base_url or "").strip()
    bu = urlsplit(base)
    if bu.scheme not in ("http", "https") or not bu.hostname:
        raise ValueError(f"base_url '{base_url}' must be an http(s) URL")
    raw = (login_url or "").strip()
    if not raw or any(c in raw for c in "\n\r\t\\") or raw.startswith("//"):
        raise ValueError(f"login_url '{login_url}' is not a valid URL or path")
    if "://" in raw:
        absolute = raw
    elif raw.startswith("/"):
        absolute = f"{bu.scheme}://{bu.netloc}{raw}"
    else:
        absolute = urljoin(base.rstrip("/") + "/", raw)
    au = urlsplit(absolute)
    if au.scheme not in ("http", "https") or not au.hostname:
        raise ValueError(f"login_url '{login_url}' is not an http(s) URL")
    if _origin(absolute) != _origin(base):
        raise ValueError(f"login_url host '{au.hostname}' is not the host of base_url '{bu.hostname}'; "
                         "the login page must be on the tested site")
    return absolute


def _check_locator_code(code: str, what: str) -> None:
    """Locator code is pasted into the spec, so it must be one expression: no newline, backtick, `;` or comment outside a
    string, balanced brackets."""
    if "\n" in code or "\r" in code or "`" in code:
        raise ValueError(f"{what}: locator code must be a single line without backticks")
    quote_ch: Optional[str] = None
    depth = 0
    i = 0
    while i < len(code):
        c = code[i]
        if quote_ch:
            if c == "\\":
                i += 1
            elif c == quote_ch:
                quote_ch = None
        elif c in "'\"":
            quote_ch = c
        elif c == ";":
            raise ValueError(f"{what}: locator code must be one expression (found ';')")
        elif c == "/" and code[i + 1:i + 2] in ("/", "*"):
            raise ValueError(f"{what}: locator code must not hold comments")
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            if depth < 0:
                break
        i += 1
    if quote_ch or depth != 0:
        raise ValueError(f"{what}: locator code has unbalanced quotes or brackets")


def _locator_expr(spec: str, what: str) -> str:
    s = spec.strip()
    if re.match(r"^page\s*\.", s):
        _check_locator_code(s, what)
        return s
    if not s or "\n" in s:
        raise ValueError(f"{what}: give a CSS selector or Playwright locator code (page.getByLabel(...))")
    return f"page.locator({_ts(s)})"


_USER_CANDIDATES = (
    "page.getByLabel(/e-?mail|user(name)?|login/i)",
    "page.locator('input[type=email]')",
    "page.locator('input[autocomplete=username]')",
    "page.locator('input[name*=user i]')",
    "page.locator('input[name*=email i]')",
    "page.locator('input[name*=login i]')",
    "page.locator('input[id*=user i]')",
    "page.locator('input[id*=email i]')",
    "page.getByPlaceholder(/e-?mail|user(name)?|login/i)",
)
_PASSWORD_CANDIDATES = ("page.locator('input[type=password]')", "page.getByLabel(/pass(word)?/i)")


def _value_expr(placeholder: str, who: str, data: Optional[Mapping[str, str]]) -> str:
    m = _WHOLE_PLACEHOLDER.match(placeholder.strip())
    if not m:
        raise ValueError(f"auth profile {who} must be a placeholder like {{{{secret.x}}}} or {{{{data.x}}}}")
    kind, name = m.group(1), m.group(2)
    if kind == "secret":
        return f"readSecret({_ts(secret_env_name(name))}, {_ts('secret.' + name)})"
    if data is None or name not in data:
        raise ValueError(f"auth profile {who} uses {{{{data.{name}}}}} but no value for it was given (pass data=...)")
    return _ts(str(data[name]))


_AUTH_TEMPLATE = r"""// Generated by testgen (qa_gen.agentic.exec_data.render_auth_setup): rewritten on every run, do not edit.
// Secrets are read from the environment only: this file never holds a secret value.
import { test } from '@playwright/test';
import type { Locator, Page } from '@playwright/test';

const LOGIN_URL = __LOGIN_URL__;
const EXPECTED_HOST = __HOST__;
const LOGIN_TIMEOUT_MS = __TIMEOUT__;
const SUCCESS_URL_CONTAINS: string | null = __SUCCESS_URL__;
const sensitive: string[] = [];

function scrub(text: string): string {
  let out = text;
  for (const value of sensitive) {
    if (value) out = out.split(value).join('***');
  }
  return out;
}

function fail(reason: string): never {
  throw new Error('[testgen:login] ' + scrub(reason));
}

function firstLine(error: unknown): string {
  const message = error instanceof Error ? error.message : String(error);
  return scrub(message.split('\n')[0]);
}

function readSecret(envName: string, label: string): string {
  const value = process.env[envName];
  if (!value) {
    return fail(label + ' is not available: environment variable ' + envName + ' is not set');
  }
  sensitive.push(value);
  return value;
}

async function attempt<T>(what: string, action: () => Promise<T>): Promise<T> {
  try {
    return await action();
  } catch (error) {
    if (error instanceof Error && error.message.startsWith('[testgen:login]')) throw error;
    return fail(what + ' failed: ' + firstLine(error));
  }
}

function pathOf(url: string): string {
  try {
    return new URL(url).pathname;
  } catch (error) {
    return '(unknown)';
  }
}

async function visible(locator: Locator): Promise<boolean> {
  return locator.first().isVisible().catch(() => false);
}

async function firstVisible(page: Page, what: string, candidates: Locator[]): Promise<Locator> {
  const deadline = Date.now() + LOGIN_TIMEOUT_MS;
  for (;;) {
    for (const candidate of candidates) {
      if (await visible(candidate)) return candidate.first();
    }
    if (Date.now() >= deadline) break;
    await page.waitForTimeout(250);
  }
  return fail(what + ' not found on the login page (' + pathOf(page.url()) + ')');
}

test('testgen login: __PROFILE_NAME__', async ({ page }) => {
  test.setTimeout(LOGIN_TIMEOUT_MS * 3 + 30000);
  const userValue = __USER_VALUE__;
  const passwordValue = __PASSWORD_VALUE__;
  sensitive.push(passwordValue);

  let status = 0;
  await attempt('opening the login page', async () => {
    const response = await page.goto(LOGIN_URL, { waitUntil: 'domcontentloaded', timeout: LOGIN_TIMEOUT_MS });
    status = response ? response.status() : 0;
  });
  if (status >= 400) fail('the login page answered HTTP ' + status);
  if (new URL(page.url()).host !== EXPECTED_HOST) fail('the login page redirected to another host');

  const userField = await firstVisible(page, 'user field', [
__USER_CANDIDATES__
  ]);
  const passwordField = await firstVisible(page, 'password field', [
__PASSWORD_CANDIDATES__
  ]);
  const submitButton: Locator | null = __SUBMIT__;
  const successLocator: Locator | null = __SUCCESS_VISIBLE__;
  const failureLocator: Locator | null = __FAILURE_VISIBLE__;

  await attempt('typing the user', () => userField.fill(userValue));
  await attempt('typing the password', () => passwordField.fill(passwordValue));
  if (submitButton) {
    await attempt('clicking the submit control', () => submitButton.first().click({ timeout: LOGIN_TIMEOUT_MS }));
  } else {
    await attempt('pressing Enter in the password field', () => passwordField.press('Enter'));
  }

  const deadline = Date.now() + LOGIN_TIMEOUT_MS;
  for (;;) {
    if (failureLocator && (await visible(failureLocator))) fail('the site rejected the login (the failure message is shown)');
    const unmet: string[] = [];
    if (SUCCESS_URL_CONTAINS !== null && !page.url().includes(SUCCESS_URL_CONTAINS)) {
      unmet.push('the URL does not contain ' + JSON.stringify(SUCCESS_URL_CONTAINS) + ' (now ' + pathOf(page.url()) + ')');
    }
    if (successLocator && !(await visible(successLocator))) unmet.push('the success element is not visible');
    if (__CHECK_FORM_GONE__ && (await visible(passwordField))) unmet.push('the login form is still shown');
    if (unmet.length === 0) break;
    if (Date.now() >= deadline) fail('login not confirmed within ' + LOGIN_TIMEOUT_MS + ' ms: ' + unmet.join('; '));
    await page.waitForTimeout(250);
  }

  await attempt('saving the session', async () => {
    await page.context().storageState({ path: __STORAGE_STATE__ });
  });
});
"""


def render_auth_setup(profile: AuthProfile, *, base_url: str, storage_state: str,
                      data: Optional[Mapping[str, str]] = None, timeout_ms: int = DEFAULT_TIMEOUTS_MS["login_ms"]) -> str:
    """The `auth.setup.ts` Playwright setup test for `profile`: opens the login page, types user and password (secrets from
    `process.env.TESTGEN_SECRET_*`, `{{data.x}}` as a literal taken from `data`), submits, checks the login worked, saves the
    session to `storage_state` (a relative path inside the run folder). A failure throws `[testgen:login] <reason>`; the
    reason never holds the password. ValueError for a login URL on another host, a bad path or bad locator code."""
    state = _safe_relative(storage_state)
    url = resolve_login_url(profile.login_url, base_url)
    if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or timeout_ms <= 0:
        raise ValueError("timeout_ms must be a positive integer")
    user_value = _value_expr(profile.user, "user", data)
    password_value = _value_expr(profile.password, "password", data)

    def candidates(given: Optional[str], default: Sequence[str], what: str) -> str:
        items = [_locator_expr(given, what)] if given else list(default)
        return ",\n".join("    " + c for c in items)

    def optional(spec: Optional[str], what: str) -> str:
        return _locator_expr(spec, what) if spec else "null"

    explicit = bool(profile.success_url_contains or profile.success_visible)
    repl = {
        "__LOGIN_URL__": _ts(url),
        "__HOST__": _ts(urlsplit(url).netloc.lower()),
        "__TIMEOUT__": str(timeout_ms),
        "__SUCCESS_URL__": _ts(profile.success_url_contains) if profile.success_url_contains else "null",
        "__PROFILE_NAME__": re.sub(r"[^\w .\-]", "_", profile.name),
        "__USER_VALUE__": user_value,
        "__PASSWORD_VALUE__": password_value,
        "__USER_CANDIDATES__": candidates(profile.user_field, _USER_CANDIDATES, "auth profile user_field"),
        "__PASSWORD_CANDIDATES__": candidates(profile.password_field, _PASSWORD_CANDIDATES, "auth profile password_field"),
        "__SUBMIT__": optional(profile.submit, "auth profile submit"),
        "__SUCCESS_VISIBLE__": optional(profile.success_visible, "auth profile success_visible"),
        "__FAILURE_VISIBLE__": optional(profile.failure_visible, "auth profile failure_visible"),
        "__CHECK_FORM_GONE__": "false" if explicit else "true",
        "__STORAGE_STATE__": _ts(state),
    }
    out = _AUTH_TEMPLATE
    # one pass so a value that looks like a marker is never expanded again
    out = re.sub("|".join(re.escape(k) for k in sorted(repl, key=len, reverse=True)), lambda m: repl[m.group(0)], out)
    return out
