from __future__ import annotations

"""
Phase 5B item 6 / Phase 5C: an optional AST pass for JavaScript and TypeScript (deterministic, no LLM).

It finds what the line-regex extractor in `js_ts_framework_extractor.py` misses:

  * decorators whose arguments span several lines or hold an options object (`@Get(\\n  ':id',\\n)`, `@Controller({ path: 'orders' })`);
  * barrel re-exports (`export * from './a'`, `export { x as y } from './b'`, `export * as ns from './c'`);
  * wrapper API clients (`const api = axios.create({ baseURL: '/api' })`, then `api.get('/orders')` resolves to `/api/orders`,
    and one-line wrapper functions such as `const getOrder = (id) => api.get(`/orders/${id}`)`).

Two implementations return the same result shape:

  * `tree-sitter` (`tree-sitter-javascript` / `tree-sitter-typescript`), used when the grammar packages import;
  * a balanced-parenthesis text scanner, used when they do not. The text scanner is what runs today unless the grammars are installed.

`available()` says which one will run. The tree-sitter branch could not be exercised in the environment this was written in (the grammar
packages are not installed there), so it is covered by a test that is skipped without them; the text scanner is covered by fixtures.
"""

import re
from typing import Any, Dict, List, Optional, Tuple

try:  # the grammar packages are optional
    import tree_sitter_javascript as _tsjs
    import tree_sitter_typescript as _tsts
    from tree_sitter import Language, Parser

    _LANGS = {"js": Language(_tsjs.language()), "ts": Language(_tsts.language_typescript()), "tsx": Language(_tsts.language_tsx())}
    _AVAILABLE = True
except Exception:  # ImportError, or a grammar built for another tree-sitter ABI
    _LANGS = {}
    Parser = None  # type: ignore[assignment]
    _AVAILABLE = False

HTTP_DECORATORS = {"Get": "GET", "Post": "POST", "Put": "PUT", "Patch": "PATCH", "Delete": "DELETE", "All": "ANY", "Head": "HEAD", "Options": "OPTIONS"}
VERBS = ("get", "post", "put", "patch", "delete")


def available() -> bool:
    return _AVAILABLE


def _lang_for(rel: str) -> Optional[str]:
    low = rel.lower()
    if low.endswith(".tsx"):
        return "tsx"
    if low.endswith(".ts"):
        return "ts"
    if low.endswith((".js", ".jsx", ".mjs", ".cjs")):
        return "js"
    return None


# ----------------------------------------------------------------------
# text scanner (always available)
# ----------------------------------------------------------------------
def _balanced(text: str, open_pos: int, open_ch: str = "(", close_ch: str = ")") -> int:
    depth, quote = 0, ""
    i = open_pos
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = ""
        elif c in "\"'`":
            quote = c
        elif c == "/" and text[i : i + 2] == "//":
            nl = text.find("\n", i)
            i = len(text) if nl == -1 else nl
            continue
        elif c == open_ch:
            depth += 1
        elif c == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _strings(text: str) -> List[str]:
    return re.findall(r"""['"`]([^'"`]*)['"`]""", text)


def _line(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _first_string_arg(args: str) -> Optional[str]:
    m = re.match(r"""\s*(?:\{[^}]*?\bpath\s*:\s*)?['"`]([^'"`]*)['"`]""", args)
    return m.group(1) if m else None


def _scan_decorated_routes(text: str) -> Dict[str, Any]:
    decorators: List[Dict[str, Any]] = []
    for m in re.finditer(r"@(\w+)\s*(\()?", text):
        end, args = m.end(), ""
        if m.group(2):
            close = _balanced(text, m.end() - 1)
            if close == -1:
                continue
            args, end = text[m.end():close], close + 1
        decorators.append({"name": m.group(1), "args": args, "start": m.start(), "end": end})
    runs: List[List[Dict[str, Any]]] = []
    for d in decorators:
        if runs and not text[runs[-1][-1]["end"]:d["start"]].strip():
            runs[-1].append(d)
        else:
            runs.append([d])
    prefix, controller_line = "", None
    routes: List[Dict[str, Any]] = []
    for run in runs:
        ctrl = next((d for d in run if d["name"] == "Controller"), None)
        if ctrl:
            prefix = (_first_string_arg(ctrl["args"]) or "").strip("/")
            controller_line = _line(text, ctrl["start"])
    for run in runs:
        http = next((d for d in run if d["name"] in HTTP_DECORATORS), None)
        if http:
            sub = (_first_string_arg(http["args"]) or "").strip("/")
            routes.append({"method": HTTP_DECORATORS[http["name"]], "path": "/" + "/".join(p for p in (prefix, sub) if p), "line": _line(text, http["start"]),
                           "decorators": [d["name"] for d in run]})
    return {"controller_prefix": prefix, "controller_line": controller_line, "routes": routes}


REEXPORT_ALL = re.compile(r"""export\s+\*\s*(?:as\s+(\w+)\s+)?from\s+['"]([^'"]+)['"]""")
REEXPORT_NAMED = re.compile(r"""export\s*(?:type\s*)?\{([^}]*)\}\s*from\s+['"]([^'"]+)['"]""", re.S)


def _scan_reexports(text: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for m in REEXPORT_ALL.finditer(text):
        out.append({"source": m.group(2), "names": ["*"] if not m.group(1) else [f"* as {m.group(1)}"], "line": _line(text, m.start())})
    for m in REEXPORT_NAMED.finditer(text):
        names = []
        for part in m.group(1).split(","):
            part = part.strip()
            if part:
                names.append(re.sub(r"\s+", " ", part))
        out.append({"source": m.group(2), "names": names, "line": _line(text, m.start())})
    return out


CLIENT_CREATE = re.compile(r"""(?:const|let|var|export\s+const)\s+(\w+)\s*(?::[^=]+)?=\s*(?:\w+\.)?(?:axios\.create|ky\.create|createClient|got\.extend|wretch)\s*\(""")


def _scan_api_clients(text: str) -> Dict[str, Any]:
    clients: Dict[str, Dict[str, Any]] = {}
    for m in CLIENT_CREATE.finditer(text):
        close = _balanced(text, m.end() - 1)
        body = text[m.end():close] if close != -1 else ""
        base = re.search(r"""baseURL\s*:\s*['"`]([^'"`]*)['"`]""", body, re.I) or re.search(r"""prefixUrl\s*:\s*['"`]([^'"`]*)['"`]""", body, re.I)
        clients[m.group(1)] = {"base": base.group(1) if base else "", "line": _line(text, m.start())}
    calls: List[Dict[str, Any]] = []
    for name, info in clients.items():
        for m in re.finditer(rf"\b{re.escape(name)}\.(get|post|put|patch|delete)\s*(?:<[^>]*>)?\(\s*([`'\"])([^`'\"]*)\2", text):
            path = m.group(3)
            if path.startswith("http"):
                continue
            full = (info["base"].rstrip("/") + "/" + path.lstrip("/")) if info["base"] else path
            calls.append({"client": name, "method": m.group(1).upper(), "path": "/" + full.strip("/").split("?")[0], "line": _line(text, m.start())})
    # one-line wrappers: `function request(path, ...) { return fetch(BASE + path) }` is not resolved (dynamic); report none
    return {"clients": clients, "calls": calls}


# ----------------------------------------------------------------------
# tree-sitter implementation
# ----------------------------------------------------------------------
def _ts_text(node: Any, src: bytes) -> str:
    return src[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def _ts_walk(node: Any):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.children))


def _ts_string(node: Any, src: bytes) -> Optional[str]:
    if node is None:
        return None
    if node.type in {"string", "template_string"}:
        raw = _ts_text(node, src)
        return raw[1:-1] if len(raw) >= 2 else None
    if node.type == "object":
        for pair in node.children:
            if pair.type == "pair":
                key = pair.child_by_field_name("key")
                if key is not None and _ts_text(key, src).strip("'\"") == "path":
                    return _ts_string(pair.child_by_field_name("value"), src)
    return None


def _analyze_ts(text: str, rel: str) -> Optional[Dict[str, Any]]:
    lang = _lang_for(rel)
    if not _AVAILABLE or lang is None:
        return None
    try:
        parser = Parser(_LANGS[lang])
        src = text.encode("utf-8", errors="replace")
        tree = parser.parse(src)
    except Exception:
        return None
    prefix, controller_line = "", None
    routes: List[Dict[str, Any]] = []
    reexports: List[Dict[str, Any]] = []
    for node in _ts_walk(tree.root_node):
        if node.type == "export_statement":
            source = node.child_by_field_name("source")
            if source is not None:
                names = [_ts_text(c, src) for c in _ts_walk(node) if c.type in {"export_specifier", "namespace_export"}] or ["*"]
                reexports.append({"source": _ts_text(source, src).strip("'\""), "names": names, "line": node.start_point[0] + 1})
        elif node.type == "class_declaration":
            decs = [c for c in node.children if c.type == "decorator"]
            for d in decs:
                call = d.children[-1] if d.children else None
                if call is not None and call.type == "call_expression" and _ts_text(call.child_by_field_name("function"), src) == "Controller":
                    args = call.child_by_field_name("arguments")
                    first = args.named_children[0] if args is not None and args.named_children else None
                    prefix = (_ts_string(first, src) or "").strip("/")
                    controller_line = d.start_point[0] + 1
            body = node.child_by_field_name("body")
            if body is None:
                continue
            for member in body.named_children:
                decs = [c for c in member.children if c.type == "decorator"]
                for d in decs:
                    call = d.children[-1] if d.children else None
                    if call is None or call.type != "call_expression":
                        continue
                    name = _ts_text(call.child_by_field_name("function"), src)
                    if name in HTTP_DECORATORS:
                        args = call.child_by_field_name("arguments")
                        first = args.named_children[0] if args is not None and args.named_children else None
                        sub = (_ts_string(first, src) or "").strip("/")
                        routes.append({"method": HTTP_DECORATORS[name], "path": "/" + "/".join(p for p in (prefix, sub) if p), "line": d.start_point[0] + 1,
                                       "decorators": [_ts_text(x.children[-1].child_by_field_name("function"), src) if x.children[-1].type == "call_expression" else _ts_text(x.children[-1], src) for x in decs]})
    # wrapper API clients: reuse the text scanner (the declaration shapes are simple); the AST confirmed the file parses
    clients = _scan_api_clients(text)
    return {"controller_prefix": prefix, "controller_line": controller_line, "routes": routes, "reexports": reexports, **clients, "engine": "tree-sitter",
            "has_errors": bool(tree.root_node.has_error)}


def analyze(text: str, rel: str) -> Dict[str, Any]:
    """{'routes', 'controller_prefix', 'reexports', 'clients', 'calls', 'engine'}; tree-sitter when available, else the text scanner."""
    if _AVAILABLE:
        result = _analyze_ts(text, rel)
        if result is not None and not result.get("has_errors"):
            return result
    base = _scan_decorated_routes(text) if "@" in text else {"controller_prefix": "", "controller_line": None, "routes": []}
    return {**base, "reexports": _scan_reexports(text) if "export" in text and "from" in text else [], **(_scan_api_clients(text) if "create" in text or "extend" in text else {"clients": {}, "calls": []}),
            "engine": "text-scanner"}


# ----------------------------------------------------------------------
# integration with the framework extractor
# ----------------------------------------------------------------------
def _resolve_relative(files: set, rel: str, source: str) -> Optional[str]:
    if not source.startswith("."):
        return None
    base = rel.rsplit("/", 1)[0] if "/" in rel else ""
    parts = [p for p in (base + "/" + source).split("/") if p]
    out: List[str] = []
    for p in parts:
        if p == "..":
            if out:
                out.pop()
        elif p != ".":
            out.append(p)
    stem = "/".join(out)
    for cand in (stem, f"{stem}.ts", f"{stem}.tsx", f"{stem}.js", f"{stem}.jsx", f"{stem}/index.ts", f"{stem}/index.tsx", f"{stem}/index.js"):
        if cand in files:
            return cand
    return None


def augment(ctx: Any, backend_endpoints: Dict[str, str], frontend_api_calls: List[Tuple[str, str, str, str, int]], add_endpoint_fact: Any, norm_api_path: Any) -> Dict[str, Any]:
    """Add what the regex extractor missed: multi-line decorator routes, barrel re-export edges and wrapper-client API calls."""
    stats = {"engine": "tree-sitter" if _AVAILABLE else "text-scanner", "routes": 0, "reexports": 0, "client_calls": 0}
    files = set(ctx.files)
    for rel in ctx.files:
        if not rel.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")):
            continue
        try:
            text = (ctx.repo_dir / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not any(k in text for k in ("@Controller", "export *", "export {", "export type {", "axios.create", ".create(", "createClient")):
            continue
        res = analyze(text, rel)
        file_node = ctx.node(f"file:{rel}", "file", rel.rsplit("/", 1)[-1], rel, 1)
        for r in res.get("routes", []):
            nid = f"nest:route:{r['method']} {r['path']}"
            if nid in ctx.nodes:
                continue
            node = ctx.node(nid, "nest_route", f"{r['method']} {r['path']}", rel, r["line"], decorators=r.get("decorators"), via=res["engine"])
            ctx.edge(node, file_node, "routes_to", "api", "EXTRACTED", rel, r["line"], method=r["method"], via=f"multi-line decorator ({res['engine']})")
            backend_endpoints[norm_api_path(r["path"])] = node
            add_endpoint_fact(ctx, r["method"], r["path"], rel, "nestjs", rel, r["line"])
            stats["routes"] += 1
        for rx in res.get("reexports", []):
            target = _resolve_relative(files, rel, rx["source"])
            if target:
                tnode = ctx.node(f"file:{target}", "file", target.rsplit("/", 1)[-1], target, 1)
                ctx.edge(file_node, tnode, "re_exports", "frontend", "EXTRACTED", rel, rx["line"], names=rx["names"][:20], via=f"barrel ({res['engine']})")
                stats["reexports"] += 1
        for c in res.get("calls", []):
            frontend_api_calls.append((file_node, c["method"], c["path"], rel, c["line"]))
            stats["client_calls"] += 1
    return stats
