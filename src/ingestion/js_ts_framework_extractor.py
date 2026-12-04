from __future__ import annotations

"""
Deterministic JavaScript / TypeScript framework wiring extractor
(Next.js, React, Express, NestJS, Angular, Vue + Frontend-to-Backend API call bridge).

Extracts:
  * Next.js App Router (`app/**/page.*`, `app/api/**/route.*`) and Pages Router (`pages/**`)
  * Express (`app.get/post/...`, `router.get/post/...`, `.use(...)` middleware)
  * NestJS (`@Controller`, `@Get/@Post/...`, `@Injectable`, `@Module`)
  * Angular (`@Component`, `@NgModule`, `Routes` definitions)
  * React / Zustand / Redux Toolkit stores (`create(...)`, `createSlice({name})`)
  * Frontend `fetch('/api/...')` / `axios.get|post('/api/...')` calls (`calls_api`) linked directly
    to matching backend endpoint nodes when present in the same repository (or ready for cross-repo linking).
"""

import hashlib
import re
from typing import Dict, List, Tuple

from src.ingestion.wiring_common import WiringContext

_JS_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
_EXPRESS_ROUTE = re.compile(r"\b(app|router)\.(get|post|put|patch|delete|all)\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*([^)]+)\)")
_EXPRESS_USE = re.compile(r"\b(app|router)\.use\s*\(\s*(?:['\"]([^'\"]+)['\"]\s*,\s*)?([A-Za-z0-9_$.]+)")
_NEST_CTRL = re.compile(r"@Controller\s*\(\s*(?:['\"]([^'\"]*)['\"])?\s*\)")
_NEST_METHOD = re.compile(r"@(Get|Post|Put|Patch|Delete)\s*\(\s*(?:['\"]([^'\"]*)['\"])?\s*\)")
_NEST_INJ = re.compile(r"@Injectable\s*\(")
_ANGULAR_COMP = re.compile(r"@Component\s*\(\s*\{(.*?)\}\s*\)", re.S)
_ANGULAR_ROUTE = re.compile(r"\{\s*path\s*:\s*['\"]([^'\"]*)['\"]\s*,\s*component\s*:\s*([A-Za-z_][A-Za-z0-9_]*)")
_REDUX_SLICE = re.compile(r"createSlice\s*\(\s*\{[^}]*name\s*:\s*['\"]([^'\"]+)['\"]", re.S)
_ZUSTAND_STORE = re.compile(r"(?:export\s+)?const\s+(use[A-Za-z0-9_]+)\s*=\s*create(?:<[^>]+>)?\s*\(")
_FETCH_CALL = re.compile(r"\bfetch\s*\(\s*[`'\"](/[^`'\"\s?]+)")
_AXIOS_CALL = re.compile(r"\b(?:axios|apiClient|http)\.(get|post|put|patch|delete)\s*(?:<[^>]+>)?\s*\(\s*[`'\"](/[^`'\"\s?]+)")
_NEXT_EXPORT_METHOD = re.compile(r"\bexport\s+(?:async\s+)?function\s+(GET|POST|PUT|PATCH|DELETE)\b")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _read(ctx: WiringContext, rel: str) -> str:
    try:
        return (ctx.repo_dir / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _norm_api_path(path: str) -> str:
    cleaned = "/" + path.strip("/")
    return re.sub(r"\$\{[^}]+\}|:[A-Za-z_][A-Za-z0-9_]*|\[[^\]]+\]", ":param", cleaned)


def _add_endpoint_fact(ctx: WiringContext, method: str, path: str, handler: str, framework: str, rel: str, line: int) -> None:
    ctx.facts.append({
        "fact_id": "fact_fw_" + _sha(f"{framework}:{method}:{path}:{rel}:{line}")[:18],
        "fact_type": "endpoint",
        "subject_key": f"{method.upper()} {path}",
        "predicate": "handled_by",
        "object_value": {"method": method.upper(), "path": path, "handler": handler, "framework": framework},
        "evidence_unit_id": None,
        "evidence_span": ctx.span(rel, line),
        "confidence_tag": "EXTRACTED",
        "scope": "api" if path.startswith("/api") else "web",
    })


def extract_js_ts_frameworks(ctx: WiringContext) -> None:
    backend_endpoints: Dict[str, str] = {}  # normalized path -> endpoint node_id
    frontend_api_calls: List[Tuple[str, str, str, str, int]] = []  # (src_node, method, path, rel, line)

    for rel in ctx.files:
        if not rel.endswith(_JS_EXTS):
            continue
        text = _read(ctx, rel)
        file_node = ctx.node(f"file:{rel}", "file", rel.rsplit("/", 1)[-1], rel, 1)

        # 1. Next.js file-based routing (App Router & Pages Router)
        m_app_route = re.match(r"^(?:src/)?app/(.+)/route\.(?:ts|js|mjs)$", rel)
        m_app_page = re.match(r"^(?:src/)?app/(?:(.+)/)?page\.(?:tsx|jsx|ts|js)$", rel)
        m_pages_api = re.match(r"^(?:src/)?pages/api/(.+)\.(?:ts|js)$", rel)
        if m_app_route:
            route_path = "/" + m_app_route.group(1)
            methods = _NEXT_EXPORT_METHOD.findall(text) or ["ANY"]
            for meth in methods:
                rnode = ctx.node(f"next:route:{meth} {route_path}", "next_api_route", f"{meth} {route_path}", rel, 1)
                ctx.edge(rnode, file_node, "routes_to", "api", "EXTRACTED", rel, 1, method=meth)
                backend_endpoints[_norm_api_path(route_path)] = rnode
                _add_endpoint_fact(ctx, meth, route_path, rel, "nextjs", rel, 1)
        elif m_app_page:
            seg = m_app_page.group(1) or ""
            route_path = "/" + seg if seg else "/"
            rnode = ctx.node(f"next:page:{route_path}", "next_page", route_path, rel, 1)
            ctx.edge(rnode, file_node, "routes_to", "frontend", "EXTRACTED", rel, 1)
        elif m_pages_api:
            route_path = "/api/" + re.sub(r"/index$", "", m_pages_api.group(1))
            rnode = ctx.node(f"next:route:ANY {route_path}", "next_api_route", f"ANY {route_path}", rel, 1)
            ctx.edge(rnode, file_node, "routes_to", "api", "EXTRACTED", rel, 1)
            backend_endpoints[_norm_api_path(route_path)] = rnode
            _add_endpoint_fact(ctx, "ANY", route_path, rel, "nextjs", rel, 1)

        # 2. Express routes & middleware
        for m in _EXPRESS_ROUTE.finditer(text):
            _owner, meth, rpath, rest = m.groups()
            line = _line_of(text, m.start())
            rnode = ctx.node(f"express:route:{meth.upper()} {rpath}", "express_route", f"{meth.upper()} {rpath}", rel, line)
            ctx.edge(rnode, file_node, "routes_to", "api", "EXTRACTED", rel, line, method=meth.upper(), handler=rest.strip()[:80])
            backend_endpoints[_norm_api_path(rpath)] = rnode
            _add_endpoint_fact(ctx, meth.upper(), rpath, f"{rel}:{line}", "express", rel, line)

        for m in _EXPRESS_USE.finditer(text):
            _owner, mount_path, mw_name = m.groups()
            line = _line_of(text, m.start())
            mw_node = ctx.node(f"express:mw:{mw_name}", "express_middleware", mw_name)
            ctx.edge(file_node, mw_node, "uses_middleware", "api", "EXTRACTED", rel, line, mount=mount_path or "/")

        # 3. NestJS controllers & injectables
        ctrl_m = _NEST_CTRL.search(text)
        if ctrl_m:
            prefix = (ctrl_m.group(1) or "").strip("/")
            for mm in _NEST_METHOD.finditer(text):
                meth = mm.group(1).upper()
                sub = (mm.group(2) or "").strip("/")
                full = "/" + "/".join(p for p in (prefix, sub) if p)
                line = _line_of(text, mm.start())
                rnode = ctx.node(f"nest:route:{meth} {full}", "nest_route", f"{meth} {full}", rel, line)
                ctx.edge(rnode, file_node, "routes_to", "api", "EXTRACTED", rel, line, method=meth)
                backend_endpoints[_norm_api_path(full)] = rnode
                _add_endpoint_fact(ctx, meth, full, rel, "nestjs", rel, line)
        if _NEST_INJ.search(text):
            ctx.node(f"nest:provider:{rel}", "nest_injectable", rel.rsplit("/", 1)[-1], rel, 1)

        # 4. Angular components & routes
        for cm in _ANGULAR_COMP.finditer(text):
            body = cm.group(1)
            line = _line_of(text, cm.start())
            sel_m = re.search(r"selector\s*:\s*['\"]([^'\"]+)['\"]", body)
            tpl_m = re.search(r"templateUrl\s*:\s*['\"]([^'\"]+)['\"]", body)
            if sel_m:
                cnode = ctx.node(f"ng:component:{sel_m.group(1)}", "angular_component", sel_m.group(1), rel, line)
                ctx.edge(file_node, cnode, "declares_component", "frontend", "EXTRACTED", rel, line)
                if tpl_m:
                    tnode = ctx.node(f"ng:template:{tpl_m.group(1)}", "angular_template", tpl_m.group(1))
                    ctx.edge(cnode, tnode, "renders", "frontend", "EXTRACTED", rel, line)
        for rm in _ANGULAR_ROUTE.finditer(text):
            rpath, comp = rm.group(1), rm.group(2)
            line = _line_of(text, rm.start())
            rnode = ctx.node(f"ng:route:/{rpath.lstrip('/')}", "angular_route", f"/{rpath.lstrip('/')}", rel, line)
            cnode = ctx.node(f"ng:component_cls:{comp}", "angular_component", comp)
            ctx.edge(rnode, cnode, "routes_to", "frontend", "EXTRACTED", rel, line)

        # 5. Redux Toolkit slices & Zustand stores
        for sm in _REDUX_SLICE.finditer(text):
            sname = sm.group(1)
            line = _line_of(text, sm.start())
            snode = ctx.node(f"redux:slice:{sname}", "state_store", sname, rel, line, library="redux")
            ctx.edge(file_node, snode, "defines_store", "frontend", "EXTRACTED", rel, line)
        for zm in _ZUSTAND_STORE.finditer(text):
            sname = zm.group(1)
            line = _line_of(text, zm.start())
            snode = ctx.node(f"zustand:store:{sname}", "state_store", sname, rel, line, library="zustand")
            ctx.edge(file_node, snode, "defines_store", "frontend", "EXTRACTED", rel, line)

        # 6. Collect Frontend API calls (`fetch`, `axios`, `apiClient`, `http`)
        for fm in _FETCH_CALL.finditer(text):
            frontend_api_calls.append((file_node, "FETCH", fm.group(1), rel, _line_of(text, fm.start())))
        for am in _AXIOS_CALL.finditer(text):
            frontend_api_calls.append((file_node, am.group(1).upper(), am.group(2), rel, _line_of(text, am.start())))

    # Phase 5B/5C: multi-line decorators, barrel re-exports and wrapper API clients (tree-sitter when installed, else a text scanner)
    try:
        from src.ingestion import js_ts_treesitter

        js_ts_treesitter.augment(ctx, backend_endpoints, frontend_api_calls, _add_endpoint_fact, _norm_api_path)
    except Exception as exc:  # optional pass: never stops the framework wiring
        ctx.note("extractor_error", None, None, f"JS/TS AST pass failed: {type(exc).__name__}: {exc}")

    # Bridge Frontend API calls -> Backend endpoint nodes (in-repo) or logical API contract nodes
    for src_node, method, raw_path, rel, line in frontend_api_calls:
        norm = _norm_api_path(raw_path)
        target_id = backend_endpoints.get(norm)
        if target_id:
            ctx.edge(src_node, target_id, "calls_api", "fullstack", "EXTRACTED", rel, line, method=method, api_path=raw_path)
        else:
            api_node = ctx.node(f"api:endpoint:{norm}", "api_contract", f"{method} {raw_path}", api_path=raw_path, method=method)
            ctx.edge(src_node, api_node, "calls_api", "fullstack", "EXTRACTED", rel, line, method=method, api_path=raw_path)
