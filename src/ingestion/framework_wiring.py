from __future__ import annotations

"""
Wiring extractors for Django, Laravel and Symfony (the Magento 2 extractor lives in magento_wiring.py).

Like Magento's, these are static and deterministic: they read the files that *declare* how code is connected and turn them into
graph nodes and edges with the declaring `path:line`. Nothing is run, so everything is declared wiring, not runtime state.

  Django   urls.py (path / re_path / include chains to the view or class-based view), models (ForeignKey / OneToOne /
           ManyToMany), signal receivers, admin registration, INSTALLED_APPS, management commands
  Laravel  routes/*.php (verbs, resource / apiResource, prefix / controller groups, `Class@method`, `[Class::class, 'm']`),
           service-provider bindings, EventServiceProvider listeners, Eloquent relations
  Symfony  #[Route] attributes and @Route annotations, config/routes.yaml, services.yaml (arguments, aliases), event
           subscribers and #[AsEventListener], Doctrine relations

Edges use the same vocabulary as the Magento graph where the meaning is the same (`routes_to`, `observes`, `prefers`, `injects`,
`relates_to`, `registered_in`), so `graph(...)` and the conformance runner work across frameworks.
"""

import ast
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import yaml

from src.frameworks.detector import FrameworkFact
from src.ingestion.php_analyzer import PhpClass, PhpFile
from src.ingestion.wiring_common import WiringContext

PHP_RELATIONS = {"hasOne": "has_one", "hasMany": "has_many", "belongsTo": "belongs_to", "belongsToMany": "belongs_to_many", "morphTo": "morph_to",
                 "morphOne": "morph_one", "morphMany": "morph_many", "morphToMany": "morph_to_many", "hasOneThrough": "has_one_through", "hasManyThrough": "has_many_through"}
RESOURCE_ACTIONS = [("index", "GET", ""), ("create", "GET", "/create"), ("store", "POST", ""), ("show", "GET", "/{id}"), ("edit", "GET", "/{id}/edit"),
                    ("update", "PUT", "/{id}"), ("destroy", "DELETE", "/{id}")]
API_RESOURCE_SKIP = {"create", "edit"}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _read(ctx: WiringContext, rel: str) -> str:
    try:
        return (ctx.repo_dir / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _class_body(ctx: WiringContext, cls: PhpClass) -> str:
    """The source of a whole class (the parser's `content` holds only its header)."""
    lines = _read(ctx, cls.path).splitlines()
    return "\n".join(lines[max(0, cls.line_start - 1): cls.line_end])


def _fact(ctx: WiringContext, subject: str, predicate: str, value: Dict[str, Any], path: str, line: int) -> None:
    ctx.facts.append({
        "fact_id": "fact_fw_" + _sha(f"endpoint:{subject}:{path}:{line}")[:18], "fact_type": "endpoint", "subject_key": subject, "predicate": predicate,
        "object_value": value, "evidence_unit_id": None, "evidence_span": ctx.span(path, line), "confidence_tag": "EXTRACTED", "scope": "global",
    })


# ======================================================================
# PHP helpers (Laravel, Symfony)
# ======================================================================
_NS = re.compile(r"^\s*namespace\s+([^;{\s]+)", re.M)
_USE = re.compile(r"^\s*use\s+([^;{}\s]+?)(?:\s+as\s+(\w+))?\s*;", re.M)


def php_imports(text: str) -> Tuple[str, Dict[str, str]]:
    ns = _NS.search(text)
    imports: Dict[str, str] = {}
    for m in _USE.finditer(text):
        full = m.group(1).lstrip("\\")
        imports[m.group(2) or full.rsplit("\\", 1)[-1]] = full
    return (ns.group(1) if ns else ""), imports


def resolve_php_class(name: str, namespace: str, imports: Dict[str, str], default_ns: str = "") -> str:
    name = name.strip().strip("'\"")
    if name.startswith("\\"):
        return name.lstrip("\\")
    head, _, rest = name.partition("\\")
    if head in imports:
        return imports[head] + ("\\" + rest if rest else "")
    base = default_ns or namespace
    return f"{base}\\{name}" if base else name


def _string_arg(text: str) -> Optional[str]:
    m = re.match(r"""^\s*['"]([^'"]*)['"]\s*$""", text or "")
    return m.group(1) if m else None


def _split_args(text: str) -> List[str]:
    out, depth, cur, quote = [], 0, [], ""
    for ch in text:
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in "'\"":
            quote = ch
            cur.append(ch)
        elif ch in "([{":
            depth += 1
            cur.append(ch)
        elif ch in ")]}":
            depth -= 1
            cur.append(ch)
        elif ch == "," and depth == 0:
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip():
        out.append("".join(cur).strip())
    return out


def _balanced(text: str, open_pos: int, open_ch: str = "(", close_ch: str = ")") -> int:
    """Index of the bracket that closes the one at `open_pos`, ignoring quoted text; -1 when unbalanced."""
    depth, quote, i = 0, "", open_pos
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "/" and text[i:i + 2] == "//":
            i = text.find("\n", i)
            if i == -1:
                return -1
            continue
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


# ======================================================================
# Laravel
# ======================================================================
ROUTE_CALL = re.compile(r"Route::(get|post|put|patch|delete|options|any|match|resource|apiResource|view|redirect)\s*\(")
GROUP_CALL = re.compile(r"->group\s*\(|Route::group\s*\(")


def _controller_target(arg: str, ns: str, imports: Dict[str, str], group_controller: Optional[str]) -> Optional[Tuple[str, str]]:
    arg = arg.strip()
    m = re.match(r"^\[\s*([\\\w]+)::class\s*,\s*['\"](\w+)['\"]\s*\]$", arg)
    if m:
        return resolve_php_class(m.group(1), ns, imports, "App\\Http\\Controllers" if "\\" not in m.group(1) and m.group(1) not in imports else ""), m.group(2)
    m = re.match(r"^['\"]([\\\w]+)@(\w+)['\"]$", arg)
    if m:
        return resolve_php_class(m.group(1), ns, imports, "App\\Http\\Controllers"), m.group(2)
    m = re.match(r"^([\\\w]+)::class$", arg)
    if m:
        return resolve_php_class(m.group(1), ns, imports, "App\\Http\\Controllers" if m.group(1) not in imports else ""), "__invoke"
    m = re.match(r"^['\"](\w+)['\"]$", arg)
    if m and group_controller:
        return group_controller, m.group(1)
    return None


def _group_contexts(text: str) -> List[Dict[str, Any]]:
    contexts = []
    for m in GROUP_CALL.finditer(text):
        start = max(text.rfind(";", 0, m.start()), text.rfind("}", 0, m.start())) + 1
        chain = text[start:m.start()] if m.group(0).startswith("->") else text[m.start():m.end()]
        if m.group(0).startswith("Route::group"):
            close_paren = _balanced(text, m.end() - 1)
            args = _split_args(text[m.end():close_paren]) if close_paren != -1 else []
            chain = args[0] if args else ""
        brace = text.find("{", m.end() if m.group(0).startswith("->") else m.end())
        if brace == -1:
            continue
        close = _balanced(text, brace, "{", "}")
        if close == -1:
            continue
        prefix = "".join(f"/{p.strip('/')}" for p in re.findall(r"prefix\s*\(\s*['\"]([^'\"]*)['\"]", chain) + re.findall(r"['\"]prefix['\"]\s*=>\s*['\"]([^'\"]*)['\"]", chain))
        name = "".join(re.findall(r"(?:->name|['\"]as['\"]\s*=>)\s*\(?\s*['\"]([^'\"]*)['\"]", chain))
        ctrl = re.search(r"controller\s*\(\s*([\\\w]+)::class", chain)
        mw = re.findall(r"middleware\s*\(\s*(\[[^\]]*\]|['\"][^'\"]*['\"])", chain)
        contexts.append({"open": brace, "close": close, "prefix": prefix, "name": name, "controller": ctrl.group(1) if ctrl else None, "middleware": mw})
    return contexts


def extract_laravel(ctx: WiringContext, classes: Dict[str, PhpClass], files: Dict[str, PhpFile]) -> None:
    # ---- routes/*.php
    for rel in sorted(f for f in ctx.files if re.match(r"(^|.*/)routes/[^/]+\.php$", f)):
        text = _read(ctx, rel)
        ns, imports = php_imports(text)
        base_prefix = "/api" if rel.endswith("routes/api.php") else ""
        contexts = _group_contexts(text)
        for m in ROUTE_CALL.finditer(text):
            verb = m.group(1)
            close = _balanced(text, m.end() - 1)
            if close == -1:
                continue
            args = _split_args(text[m.end():close])
            enclosing = sorted((c for c in contexts if c["open"] < m.start() < c["close"]), key=lambda c: c["open"])
            prefix = base_prefix + "".join(c["prefix"] for c in enclosing)
            name_prefix = "".join(c["name"] for c in enclosing)
            group_ctrl = next((resolve_php_class(c["controller"], ns, imports, "App\\Http\\Controllers" if c["controller"] not in imports else "") for c in reversed(enclosing) if c["controller"]), None)
            line = _line_of(text, m.start())
            tail = text[close:close + 200]
            route_name = (re.search(r"->name\s*\(\s*['\"]([^'\"]+)['\"]", tail.split(";")[0]) or [None, None])[1]
            middleware = [x for c in enclosing for x in c["middleware"]]
            chain = tail.split(";")[0]  # Phase 5C: ->middleware('role:admin') and ->can('update', 'post') chained on this route
            for mw in re.findall(r"->middleware\s*\(\s*((?:\[[^\]]*\]|['\"][^'\"]*['\"])(?:\s*,\s*['\"][^'\"]*['\"])*)", chain):
                middleware += re.findall(r"['\"]([^'\"]+)['\"]", mw)
            for ability in re.findall(r"->can\s*\(\s*['\"]([^'\"]+)['\"](?:\s*,\s*['\"]([^'\"]+)['\"])?", chain):
                middleware.append("can:" + ",".join(a for a in ability if a))
            if verb in {"resource", "apiResource"}:
                res = _string_arg(args[0]) if args else None
                target = _controller_target(args[1], ns, imports, group_ctrl) if len(args) > 1 else None
                if not res or not target:
                    continue
                for action, http, suffix in RESOURCE_ACTIONS:
                    if verb == "apiResource" and action in API_RESOURCE_SKIP:
                        continue
                    uri = f"{prefix}/{res.strip('/')}{suffix.replace('{id}', '{' + res.strip('/').split('/')[-1].rstrip('s') + '}')}"
                    _laravel_route(ctx, rel, line, http, uri, target[0], action, f"{name_prefix}{res}.{action}", middleware)
                continue
            if verb in {"view", "redirect"}:
                continue
            uri_idx = 1 if verb == "match" else 0
            uri = _string_arg(args[uri_idx]) if len(args) > uri_idx else None
            if uri is None:
                continue
            http = "ANY" if verb == "any" else ("|".join(re.findall(r"['\"](\w+)['\"]", args[0])).upper() if verb == "match" else verb.upper())
            target = _controller_target(args[uri_idx + 1], ns, imports, group_ctrl) if len(args) > uri_idx + 1 else None
            full = f"{prefix}/{uri.strip('/')}" if uri.strip("/") else (prefix or "/")
            if target:
                _laravel_route(ctx, rel, line, http, full, target[0], target[1], (name_prefix + route_name) if route_name else None, middleware)
            else:
                ctx.node(f"lv:route:{http} {full}", "lv_route", f"{http} {full}", rel, line, uri=full, method=http, handler="closure")

    # ---- service providers, event listeners
    for fqcn, cls in sorted(classes.items()):
        if not cls.path.startswith(("app/", "src/")) and "Provider" not in fqcn:
            continue
        body = _class_body(ctx, cls)
        if any(e.endswith("ServiceProvider") for e in cls.extends):
            ns, imports = php_imports(_read(ctx, cls.path))
            for m in re.finditer(r"\$this->app->(bind|singleton|scoped|instance)\s*\(\s*([\\\w]+)::class\s*,\s*(?:function|fn)?[^;]*?([\\\w]+)::class", body, re.S):
                abstract = resolve_php_class(m.group(2), ns, imports)
                concrete = resolve_php_class(m.group(3), ns, imports)
                line = cls.line_start + body[:m.start()].count("\n")
                ctx.edge(ctx.ensure_class(abstract), ctx.ensure_class(concrete), "prefers", "global", "EXTRACTED", cls.path, line, via=f"service provider {m.group(1)}", provider=fqcn)
            for m in re.finditer(r"\$this->app->(bind|singleton|scoped)\s*\(\s*([\\\w]+)::class\s*,\s*([\\\w]+)::class\s*\)", body):
                abstract, concrete = resolve_php_class(m.group(2), ns, imports), resolve_php_class(m.group(3), ns, imports)
                line = cls.line_start + body[:m.start()].count("\n")
                ctx.edge(ctx.ensure_class(abstract), ctx.ensure_class(concrete), "prefers", "global", "EXTRACTED", cls.path, line, via=f"service provider {m.group(1)}", provider=fqcn)
        if any(e.endswith("EventServiceProvider") for e in cls.extends):
            ns, imports = php_imports(_read(ctx, cls.path))
            m = re.search(r"\$listen\s*=\s*\[", body)
            if m:
                open_pos = body.find("[", m.start())
                close = _balanced(body, open_pos, "[", "]")
                block = body[open_pos:close + 1] if close != -1 else ""
                for em in re.finditer(r"([\\\w]+)::class\s*=>\s*\[([^\]]*)\]", block):
                    event = ctx.ensure_class(resolve_php_class(em.group(1), ns, imports))
                    line = cls.line_start + body[:open_pos + em.start()].count("\n")
                    for lm in re.finditer(r"([\\\w]+)::class", em.group(2)):
                        listener = resolve_php_class(lm.group(1), ns, imports)
                        ctx.edge(ctx.ensure_method(listener, "handle"), event, "observes", "global", "EXTRACTED", cls.path, line, via="EventServiceProvider::$listen")
        # ---- Eloquent relations
        if any(e.endswith(("Model", "Authenticatable", "Pivot")) or e in {"Model"} for e in cls.extends):
            ns, imports = php_imports(_read(ctx, cls.path))
            for m in re.finditer(r"function\s+(\w+)\s*\([^)]*\)\s*(?::\s*[\\\w?|]+\s*)?\{[^{}]*?\$this->(" + "|".join(PHP_RELATIONS) + r")\s*\(\s*([\\\w]+)::class", body, re.S):
                related = resolve_php_class(m.group(3), ns, imports)
                line = cls.line_start + body[:m.start()].count("\n")
                ctx.edge(ctx.ensure_class(fqcn), ctx.ensure_class(related), "relates_to", "global", "EXTRACTED", cls.path, line, relation=PHP_RELATIONS[m.group(2)], method=m.group(1), via="Eloquent")


def _laravel_route(ctx: WiringContext, rel: str, line: int, http: str, uri: str, controller: str, method: str, name: Optional[str], middleware: List[str]) -> None:
    uri = re.sub(r"/{2,}", "/", uri) or "/"
    rid = ctx.node(f"lv:route:{http} {uri}", "lv_route", f"{http} {uri}", rel, line, uri=uri, method=http, route_name=name, middleware=middleware)
    ctx.edge(rid, ctx.ensure_method(controller, method), "routes_to", "global", "EXTRACTED", rel, line, via="routes file")
    _fact(ctx, f"{http} {uri}", "handled_by", {"controller": f"{controller}::{method}", "name": name, "framework": "laravel"}, rel, line)


# ======================================================================
# Symfony
# ======================================================================
ROUTE_ATTR = re.compile(r"#\[\s*(?:\\?Symfony\\Component\\Routing\\Attribute\\|\\?Symfony\\Component\\Routing\\Annotation\\)?Route\s*\(")
ROUTE_DOC = re.compile(r"@Route\s*\(")


def _attr_args(text: str, start: int) -> Tuple[Dict[str, str], int]:
    close = _balanced(text, text.find("(", start))
    if close == -1:
        return {}, start
    raw = text[text.find("(", start) + 1:close]
    args = _split_args(raw)
    out: Dict[str, str] = {}
    for i, a in enumerate(args):
        m = re.match(r"^(\w+)\s*[:=]\s*(.+)$", a, re.S)
        if m and not a.startswith(("'", '"')):
            out[m.group(1)] = m.group(2).strip()
        elif i == 0:
            out["path"] = a.strip()
    return out, close


def extract_symfony(ctx: WiringContext, classes: Dict[str, PhpClass], files: Dict[str, PhpFile]) -> None:
    class_by_path: Dict[str, List[PhpClass]] = {}
    for c in classes.values():
        class_by_path.setdefault(c.path, []).append(c)

    for rel, text_classes in sorted(class_by_path.items()):
        text = _read(ctx, rel)
        if not text:
            continue
        ns, imports = php_imports(text)
        # ---- routes by attribute or annotation
        class_prefix, class_name = "", ""
        found: List[Tuple[int, str, Dict[str, str]]] = []
        for rx in (ROUTE_ATTR, ROUTE_DOC):
            for m in rx.finditer(text):
                args, end = _attr_args(text, m.end() - 1)
                found.append((m.start(), "route", args))
        found.sort(key=lambda t: t[0])
        for pos, _k, args in found:
            tail = text[pos:pos + 1500]
            after = re.sub(r"#\[[^\]]*\]|/\*.*?\*/|//[^\n]*", " ", tail[tail.find("\n"):] if "\n" in tail else tail, flags=re.S)
            cm = re.search(r"\b(?:final\s+|abstract\s+)?class\s+(\w+)", after)
            fm = re.search(r"\bfunction\s+(\w+)", after)
            is_class = bool(cm) and (not fm or after.find(cm.group(0)) < after.find(fm.group(0)))
            path = (_string_arg(args.get("path", "")) or "") if args.get("path") else ""
            if is_class:
                class_prefix, class_name = path, (_string_arg(args.get("name", "")) or "")
                continue
            if not fm:
                continue
            owner = next((c for c in text_classes if c.kind == "class"), None)
            if owner is None:
                continue
            methods = re.findall(r"['\"](\w+)['\"]", args.get("methods", "")) or ["ANY"]
            full = (class_prefix.rstrip("/") + "/" + path.lstrip("/")).replace("//", "/") or "/"
            name = (class_name + (_string_arg(args.get("name", "")) or "")) or None
            line = _line_of(text, pos)
            for http in methods:
                rid = ctx.node(f"sf:route:{http.upper()} {full}", "sf_route", f"{http.upper()} {full}", rel, line, uri=full, method=http.upper(), route_name=name)
                ctx.edge(rid, ctx.ensure_method(owner.fqcn, fm.group(1)), "routes_to", "global", "EXTRACTED", rel, line, via="Route attribute")
                _fact(ctx, f"{http.upper()} {full}", "handled_by", {"controller": f"{owner.fqcn}::{fm.group(1)}", "name": name, "framework": "symfony"}, rel, line)

        for cls in text_classes:
            body = _class_body(ctx, cls)
            # ---- event subscribers
            if any(i.endswith("EventSubscriberInterface") for i in cls.implements):
                m = re.search(r"function\s+getSubscribedEvents\s*\([^)]*\)[^{]*\{(.*?)\n\s*\}", body, re.S)
                if m:
                    for em in re.finditer(r"(?:([\\\w]+)::(\w+)|['\"]([\w.\\-]+)['\"])\s*=>\s*(?:\[\s*)?['\"](\w+)['\"]", m.group(1)):
                        event = em.group(3) or (resolve_php_class(em.group(1), ns, imports) if em.group(2) == "class" else f"{resolve_php_class(em.group(1), ns, imports)}::{em.group(2)}")
                        ename = f"sf:event:{event}"
                        ctx.node(ename, "sf_event", event)
                        line = cls.line_start + body[:m.start() + em.start()].count("\n")
                        ctx.edge(ctx.ensure_method(cls.fqcn, em.group(4)), ename, "observes", "global", "EXTRACTED", rel, line, via="getSubscribedEvents")
            for am in re.finditer(r"#\[\s*AsEventListener\s*\(([^)]*)\)\s*\]\s*(?:public\s+)?(?:function\s+(\w+)|(?:final\s+)?class\s+\w+)", text):
                if cls.fqcn.rsplit("\\", 1)[-1] not in text[am.start():am.end() + 200] and am.group(2) is None:
                    continue
                args = am.group(1)
                ev = re.search(r"event\s*:\s*([\\\w]+)::class|^\s*([\\\w]+)::class", args) or re.search(r"event\s*:\s*['\"]([^'\"]+)['\"]", args)
                if ev:
                    event = resolve_php_class(ev.group(1) or ev.group(2) or "", ns, imports) if "::class" in args else ev.group(1)
                    method = am.group(2) or (re.search(r"method\s*:\s*['\"](\w+)['\"]", args) or [None, "__invoke"])[1]
                    ename = f"sf:event:{event}"
                    ctx.node(ename, "sf_event", event)
                    ctx.edge(ctx.ensure_method(cls.fqcn, method), ename, "observes", "global", "EXTRACTED", rel, _line_of(text, am.start()), via="AsEventListener")
            # ---- Doctrine relations
            for dm in re.finditer(r"#\[\s*ORM\\(ManyToOne|OneToMany|OneToOne|ManyToMany)\s*\(([^)]*)\)\s*\][^;]*?\$(\w+)", body, re.S):
                tm = re.search(r"targetEntity\s*:\s*([\\\w]+)::class", dm.group(2))
                if tm:
                    related = resolve_php_class(tm.group(1), ns, imports)
                    line = cls.line_start + body[:dm.start()].count("\n")
                    ctx.edge(ctx.ensure_class(cls.fqcn), ctx.ensure_class(related), "relates_to", "global", "EXTRACTED", rel, line, relation=dm.group(1), property=dm.group(3), via="Doctrine")

    # ---- config/routes.yaml and config/services.yaml
    for rel in sorted(f for f in ctx.files if re.match(r"(^|.*/)config/(routes|services)[^/]*\.ya?ml$", f) or re.match(r"(^|.*/)config/routes/[^/]+\.ya?ml$", f)):
        try:
            data = yaml.safe_load(_read(ctx, rel)) or {}
        except yaml.YAMLError:
            ctx.note("yaml_parse_error", rel, 1, "YAML could not be parsed")
            continue
        if not isinstance(data, dict):
            continue
        if "/routes" in rel:
            for name, entry in data.items():
                if isinstance(entry, dict) and entry.get("controller") and entry.get("path"):
                    ctrl = str(entry["controller"])
                    klass, _, method = ctrl.partition("::")
                    methods = entry.get("methods") or ["ANY"]
                    for http in (methods if isinstance(methods, list) else [methods]):
                        rid = ctx.node(f"sf:route:{str(http).upper()} {entry['path']}", "sf_route", f"{str(http).upper()} {entry['path']}", rel, 1, uri=entry["path"], method=str(http).upper(), route_name=str(name))
                        ctx.edge(rid, ctx.ensure_method(klass.lstrip("\\"), method or "__invoke"), "routes_to", "global", "EXTRACTED", rel, 1, via="routes.yaml")
                        _fact(ctx, f"{str(http).upper()} {entry['path']}", "handled_by", {"controller": ctrl, "name": str(name), "framework": "symfony"}, rel, 1)
        else:
            for sid, entry in (data.get("services") or {}).items():
                if not isinstance(entry, dict) and isinstance(entry, str) and entry.startswith("@"):
                    ctx.edge(ctx.ensure_class(str(sid).lstrip("\\")), ctx.ensure_class(entry[1:].lstrip("\\")), "prefers", "global", "EXTRACTED", rel, 1, via="services.yaml alias")
                    continue
                if not isinstance(entry, dict):
                    continue
                target = str(entry.get("class") or sid).lstrip("\\")
                if entry.get("alias"):
                    ctx.edge(ctx.ensure_class(str(sid).lstrip("\\")), ctx.ensure_class(str(entry["alias"]).lstrip("\\")), "prefers", "global", "EXTRACTED", rel, 1, via="services.yaml alias")
                args = entry.get("arguments")
                values = list(args.values()) if isinstance(args, dict) else (args or [])
                for a in values:
                    if isinstance(a, str) and a.startswith("@"):
                        ctx.edge(ctx.ensure_class(target), ctx.ensure_class(a[1:].lstrip("@").lstrip("\\")), "injects", "global", "EXTRACTED", rel, 1, via="services.yaml arguments")


# ======================================================================
# Django
# ======================================================================
SIGNALS = {"pre_save", "post_save", "pre_delete", "post_delete", "m2m_changed", "pre_init", "post_init", "request_started", "request_finished", "post_migrate", "pre_migrate"}


def _module_files(ctx: WiringContext, dotted: str, from_dir: str = "", level: int = 0) -> List[str]:
    parts = [p for p in dotted.split(".") if p]
    if level:
        base = from_dir.split("/") if from_dir else []
        base = base[: max(0, len(base) - (level - 1))]
        parts = base + parts
    cand = "/".join(parts)
    out = [f for f in (f"{cand}.py", f"{cand}/__init__.py") if f in ctx.files]
    if not out and parts:  # the package may live below a source root (src/, backend/)
        suffix = "/" + cand
        out = [f for f in ctx.files if f.endswith(suffix + ".py") or f.endswith(suffix + "/__init__.py")][:1]
    return out


class _Py:
    """One parsed Python file with its import map."""

    def __init__(self, ctx: WiringContext, rel: str) -> None:
        self.rel = rel
        self.text = _read(ctx, rel)
        try:
            self.tree: Optional[ast.Module] = ast.parse(self.text)
        except SyntaxError:
            self.tree = None
        self.dir = rel.rsplit("/", 1)[0] if "/" in rel else ""
        self.imports: Dict[str, Tuple[str, Optional[str], int]] = {}  # local name -> (module dotted, attribute or None, level)
        if self.tree:
            for n in ast.walk(self.tree):
                if isinstance(n, ast.ImportFrom):
                    for a in n.names:
                        self.imports[a.asname or a.name] = (n.module or "", a.name, n.level or 0)
                elif isinstance(n, ast.Import):
                    for a in n.names:
                        self.imports[(a.asname or a.name).split(".")[0]] = (a.name, None, 0)


def _py_symbol(node_ids: Set[str], files: List[str], name: str) -> Optional[str]:
    for f in files:
        for cand in (f"sym:{f}::{name}",):
            if cand in node_ids:
                return cand
    return None


def _resolve_view(ctx: WiringContext, py: _Py, expr: ast.AST, node_ids: Set[str]) -> Tuple[Optional[str], str]:
    """(node id or None, readable text of the view reference)."""
    text = ast.unparse(expr) if hasattr(ast, "unparse") else "view"
    target = expr
    if isinstance(target, ast.Call) and isinstance(target.func, ast.Attribute) and target.func.attr == "as_view":
        target = target.func.value
    if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):  # views.profile, views.ProfileView.as_view()
        mod, attr, level = py.imports.get(target.value.id, (target.value.id, None, 0))
        dotted = f"{mod}.{attr}" if (mod and attr) else (attr or mod)
        files = _module_files(ctx, dotted, py.dir, level)
        return _py_symbol(node_ids, files, target.attr), text
    if isinstance(target, ast.Name):  # ProfileView imported with `from .views import ProfileView`
        mod, attr, level = py.imports.get(target.id, ("", None, 0))
        if attr:
            return _py_symbol(node_ids, _module_files(ctx, mod, py.dir, level), attr), text
        return _py_symbol(node_ids, [py.rel], target.id), text
    return None, text


def extract_django(ctx: WiringContext, node_ids: Set[str]) -> None:
    py_files = [f for f in ctx.files if f.endswith(".py")]
    parsed = {f: _Py(ctx, f) for f in py_files if "/migrations/" not in f}

    # ---- settings
    root_urlconf = None
    for rel, py in sorted(parsed.items()):
        if not py.tree or not re.search(r"(^|/)(settings|config)[^/]*\.py$|(^|/)settings/", rel):
            continue
        for n in py.tree.body:
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                name = n.targets[0].id
                if name == "INSTALLED_APPS" and isinstance(n.value, (ast.List, ast.Tuple)):
                    for el in n.value.elts:
                        if isinstance(el, ast.Constant) and isinstance(el.value, str):
                            ctx.node(f"dj:app:{el.value}", "dj_app", el.value, rel, el.lineno)
                elif name == "MIDDLEWARE" and isinstance(n.value, (ast.List, ast.Tuple)):
                    for pos, el in enumerate(n.value.elts):
                        if isinstance(el, ast.Constant) and isinstance(el.value, str):
                            ctx.node(f"dj:middleware:{el.value}", "dj_middleware", el.value, rel, el.lineno, order=pos)
                elif name == "ROOT_URLCONF" and isinstance(n.value, ast.Constant):
                    root_urlconf = str(n.value.value)

    # ---- urls
    url_files = sorted(f for f in parsed if f.endswith("urls.py") and parsed[f].tree)
    included: Set[str] = set()
    plan: Dict[str, List[Tuple[str, ast.Call]]] = {}
    for rel in url_files:
        py = parsed[rel]
        calls: List[Tuple[str, ast.Call]] = []
        for n in ast.walk(py.tree):  # type: ignore[arg-type]
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in {"path", "re_path", "url"} and len(n.args) >= 2:
                calls.append((n.func.id, n))
        plan[rel] = calls
        for _k, c in calls:
            second = c.args[1]
            if isinstance(second, ast.Call) and isinstance(second.func, ast.Name) and second.func.id == "include" and second.args and isinstance(second.args[0], ast.Constant):
                for f in _module_files(ctx, str(second.args[0].value), py.dir):
                    included.add(f)
    roots = [f for f in _module_files(ctx, root_urlconf) if f in plan] if root_urlconf else []
    roots = roots or [f for f in url_files if f not in included]

    visited: Set[Tuple[str, str]] = set()

    def walk(rel: str, prefix: str, depth: int = 0) -> None:
        if depth > 8 or (rel, prefix) in visited or rel not in plan:
            return
        visited.add((rel, prefix))
        py = parsed[rel]
        for kind, c in plan[rel]:
            route = c.args[0].value if isinstance(c.args[0], ast.Constant) and isinstance(c.args[0].value, str) else None
            if route is None:
                continue
            route = route.lstrip("^").rstrip("$")
            full = (prefix + route) if prefix.endswith("/") or not prefix else prefix + "/" + route
            second = c.args[1]
            line = getattr(c, "lineno", 1)
            if isinstance(second, ast.Call) and isinstance(second.func, ast.Name) and second.func.id == "include":
                arg = second.args[0] if second.args else None
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    for f in _module_files(ctx, arg.value, py.dir):
                        walk(f, full, depth + 1)
                continue
            name = next((k.value.value for k in c.keywords if k.arg == "name" and isinstance(k.value, ast.Constant)), None)
            view_id, view_text = _resolve_view(ctx, py, second, node_ids)
            uri = "/" + full.lstrip("/")
            rid = ctx.node(f"dj:route:{uri}", "dj_route", uri, rel, line, uri=uri, route_name=name, route_kind=kind)
            if view_id:
                ctx.edge(rid, view_id, "routes_to", "global", "EXTRACTED", rel, line, via=f"{rel} {kind}()")
            else:
                ctx.note("django_view_unresolved", rel, line, f"{uri}: could not resolve the view `{view_text}` to a symbol in the repository")
            _fact(ctx, f"ROUTE {uri}", "handled_by", {"view": view_text, "name": name, "framework": "django"}, rel, line)

    for r in roots:
        walk(r, "")

    # ---- models, signals, admin
    model_classes: Dict[str, str] = {}  # class name -> node id
    for rel, py in sorted(parsed.items()):
        if not py.tree:
            continue
        for n in py.tree.body:
            if isinstance(n, ast.ClassDef):
                bases = {ast.unparse(b) for b in n.bases}
                if any(b in {"models.Model", "Model"} or b.endswith(".Model") for b in bases) or any(b in model_classes for b in bases):
                    app = rel.split("/")[-2] if rel.count("/") else rel
                    nid = ctx.node(f"dj:model:{app}.{n.name}", "dj_model", f"{app}.{n.name}", rel, n.lineno, app=app)
                    model_classes[n.name] = nid
                    sym = f"sym:{rel}::{n.name}"
                    if sym in node_ids:
                        ctx.edge(nid, sym, "implemented_by", "global", "EXTRACTED", rel, n.lineno)
        # second pass for fields once all models of the file are known
    for rel, py in sorted(parsed.items()):
        if not py.tree:
            continue
        for n in py.tree.body:
            if not (isinstance(n, ast.ClassDef) and n.name in model_classes):
                continue
            for item in n.body:
                if isinstance(item, ast.Assign) and isinstance(item.value, ast.Call) and len(item.targets) == 1 and isinstance(item.targets[0], ast.Name):
                    fn = ast.unparse(item.value.func)
                    kind = fn.rsplit(".", 1)[-1]
                    if kind in {"ForeignKey", "OneToOneField", "ManyToManyField"} and item.value.args:
                        a0 = item.value.args[0]
                        target = a0.value if isinstance(a0, ast.Constant) else ast.unparse(a0)
                        target = n.name if target == "self" else str(target).split(".")[-1]
                        if target == n.name:  # a relation to itself is not a graph edge; keep it as a property of the model
                            ctx.nodes[model_classes[n.name]]["properties"].setdefault("self_relations", []).append(item.targets[0].id)
                        elif target in model_classes:
                            related = next((k.value.value for k in item.value.keywords if k.arg == "related_name" and isinstance(k.value, ast.Constant)), None)
                            on_delete = next((ast.unparse(k.value) for k in item.value.keywords if k.arg == "on_delete"), None)
                            ctx.edge(model_classes[n.name], model_classes[target], "relates_to", "global", "EXTRACTED", rel, item.lineno,
                                     relation=kind, field=item.targets[0].id, related_name=related, on_delete=on_delete)
                        else:
                            ctx.note("django_model_unresolved", rel, item.lineno, f"{n.name}.{item.targets[0].id} points to `{target}`, which is not a model found in the repository")
    for rel, py in sorted(parsed.items()):
        if not py.tree:
            continue
        for n in ast.walk(py.tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in n.decorator_list:
                    if isinstance(dec, ast.Call) and ast.unparse(dec.func).endswith("receiver") and dec.args:
                        signals = [ast.unparse(a).rsplit(".", 1)[-1] for a in (dec.args[0].elts if isinstance(dec.args[0], (ast.List, ast.Tuple)) else [dec.args[0]])]
                        sender = next((ast.unparse(k.value).rsplit(".", 1)[-1] for k in dec.keywords if k.arg == "sender"), None)
                        handler = _py_symbol(node_ids, [rel], n.name)
                        if not handler:
                            continue
                        for sig in signals:
                            sid = ctx.node(f"dj:signal:{sig}", "dj_signal", sig)
                            ctx.edge(handler, sid, "observes", "global", "EXTRACTED", rel, n.lineno, sender=sender, via="@receiver")
                            if sender in model_classes:
                                ctx.edge(handler, model_classes[sender], "observes", "global", "EXTRACTED", rel, n.lineno, signal=sig, via="@receiver sender")
                    if isinstance(dec, ast.Call) and ast.unparse(dec.func) == "admin.register" and dec.args:
                        for a in dec.args:
                            name = ast.unparse(a).rsplit(".", 1)[-1]
                            if name in model_classes:
                                ctx.edge(model_classes[name], f"sym:{rel}::{n.name}", "registered_in", "global", "EXTRACTED", rel, n.lineno, via="@admin.register")
            if isinstance(n, ast.ClassDef):
                for dec in n.decorator_list:
                    if isinstance(dec, ast.Call) and ast.unparse(dec.func) == "admin.register":
                        for a in dec.args:
                            name = ast.unparse(a).rsplit(".", 1)[-1]
                            if name in model_classes and f"sym:{rel}::{n.name}" in node_ids:
                                ctx.edge(model_classes[name], f"sym:{rel}::{n.name}", "registered_in", "global", "EXTRACTED", rel, n.lineno, via="@admin.register")
            if isinstance(n, ast.Call) and ast.unparse(n.func) == "admin.site.register" and n.args:
                name = ast.unparse(n.args[0]).rsplit(".", 1)[-1]
                admin_cls = ast.unparse(n.args[1]).rsplit(".", 1)[-1] if len(n.args) > 1 else None
                if name in model_classes and admin_cls and f"sym:{rel}::{admin_cls}" in node_ids:
                    ctx.edge(model_classes[name], f"sym:{rel}::{admin_cls}", "registered_in", "global", "EXTRACTED", rel, n.lineno, via="admin.site.register")
    for rel in parsed:
        m = re.match(r"(.*)/management/commands/(\w+)\.py$", rel)
        if m and not m.group(2).startswith("_"):
            ctx.node(f"dj:command:{m.group(2)}", "dj_command", m.group(2), rel, 1, app=m.group(1).split("/")[-1])


# ======================================================================
# entry point (unified multi-framework wiring dispatcher)
# ======================================================================
SUPPORTED_WIRING_FRAMEWORKS = frozenset({
    "django", "fastapi", "laravel", "symfony", "wordpress",
    "shopify", "shopware6",
    "nextjs", "react", "express", "nestjs", "angular", "vue",
})


def extract_framework_wiring(
    repo_dir: Path, commit_sha: str, frameworks: Iterable[FrameworkFact], php_model: Dict[str, PhpClass], php_files: Dict[str, PhpFile], node_ids: Set[str],
) -> WiringContext:
    from src.ingestion.js_ts_framework_extractor import extract_js_ts_frameworks
    from src.ingestion.python_web_extractor import extract_django_extras, extract_fastapi
    from src.ingestion.shopify_extractor import extract_shopify
    from src.ingestion.shopware_extractor import extract_shopware
    from src.ingestion.wordpress_extractor import extract_laravel_blade, extract_wordpress

    names = {f.framework for f in frameworks}
    ctx = WiringContext(repo_dir, commit_sha, php_model, php_files, [])
    ctx.scan_files()

    runners = [
        ("Django", "django" in names, lambda: (extract_django(ctx, node_ids), extract_django_extras(ctx, node_ids))),
        ("FastAPI", "fastapi" in names, lambda: extract_fastapi(ctx, node_ids)),
        ("Laravel", "laravel" in names, lambda: (extract_laravel(ctx, php_model, php_files), extract_laravel_blade(ctx))),
        ("Symfony", "symfony" in names, lambda: extract_symfony(ctx, php_model, php_files)),
        ("WordPress", "wordpress" in names, lambda: extract_wordpress(ctx)),
        ("Shopify", "shopify" in names, lambda: extract_shopify(ctx)),
        ("Shopware 6", "shopware6" in names, lambda: extract_shopware(ctx, php_model)),
        ("JS/TS", bool(names & {"nextjs", "react", "express", "nestjs", "angular", "vue"}), lambda: extract_js_ts_frameworks(ctx)),
    ]
    for label, enabled, fn in runners:
        if not enabled:
            continue
        try:
            fn()
        except Exception as exc:  # one extractor must never stop the ingest
            ctx.note("extractor_error", None, None, f"{label} wiring failed: {type(exc).__name__}: {exc}")
    from src.ingestion import auth_guard_extractor, schema_extractor, ui_selector_extractor

    for label, fn in (  # Phase 5C signals; each one is independent and optional
        ("UI selectors", lambda: ui_selector_extractor.extract_ui_selectors(ctx, names)),
        ("auth guards", lambda: auth_guard_extractor.extract_guards(ctx, names, php_model, php_files, node_ids)),
        ("schema", lambda: schema_extractor.extract_schema(ctx, names)),
    ):
        try:
            fn()
        except Exception as exc:
            ctx.note("extractor_error", None, None, f"{label} extraction failed: {type(exc).__name__}: {exc}")
    return ctx
