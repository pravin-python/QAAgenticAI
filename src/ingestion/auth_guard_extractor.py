from __future__ import annotations

"""
Phase 5C, signal 4: authentication and authorisation guards as `required_roles` metadata on route / API nodes.

Magento already declares ACL resources (`acl.xml`, `webapi.xml`, `ADMIN_RESOURCE`); this module reads them into
`required_roles` and does the same for:

  * Laravel: route `middleware` (`auth`, `can:`, `role:`, `permission:`), controller `$this->middleware(...)`,
    `authorize()` / `Gate::` calls inside controller methods, `Gate::define` and policy classes;
  * Django / DRF: `@login_required`, `@permission_required`, `@user_passes_test`, `PermissionRequiredMixin`, `permission_classes`;
  * FastAPI: `Depends(...)` guards (name-based) on routes;
  * Express: middleware arguments of route registrations (`authenticate`, `requireRole('admin')`, ...);
  * NestJS: `@UseGuards`, `@Roles`, `@Permissions`, `@Public`, `@Auth` at class and method level.

Values are short tags: `auth`, `role:<x>`, `perm:<x>`, `guard:<Name>`, `acl:<resource>`, `anonymous`, `public`. Everything is read
from the declaring code, so the edge/node is `EXTRACTED`; the *name* of a custom middleware says nothing about what it enforces
(`guard:` tags are therefore reported as declared, not as proven). No LLM.
"""

import ast
import re
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from src.ingestion.php_analyzer import PhpClass, PhpFile
from src.ingestion.wiring_common import WiringContext, elements, local, parse_xml

AUTH_NAME = re.compile(r"(?:^|[^a-z])(auth|authenticate|authenticated|jwt|login|loggedin|verifytoken|ensureloggedin|protect|requireauth|isauthenticated|passport)", re.I)
ROLE_NAME = re.compile(r"(role|admin|staff|superuser|manager|permit|permission|can|ability|scope|acl|guard)", re.I)


def _unique(items: Iterable[str]) -> List[str]:
    return list(dict.fromkeys(i for i in items if i))


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _read(ctx: WiringContext, rel: str) -> str:
    try:
        return (ctx.repo_dir / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _split_top(text: str) -> List[str]:
    """Split call arguments on top-level commas."""
    parts, depth, quote, cur = [], 0, "", []
    for i, c in enumerate(text):
        if quote:
            cur.append(c)
            if c == quote and text[i - 1] != "\\":
                quote = ""
            continue
        if c in "\"'`":
            quote = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        if c == "," and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(c)
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def _balanced(text: str, open_pos: int) -> int:
    depth, quote = 0, ""
    for i in range(open_pos, len(text)):
        c = text[i]
        if quote:
            if c == quote and text[i - 1] != "\\":
                quote = ""
            continue
        if c in "\"'`":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
    return -1


def _strings(text: str) -> List[str]:
    return re.findall(r"['\"`]([^'\"`]+)['\"`]", text)


# ----------------------------------------------------------------------
# Magento
# ----------------------------------------------------------------------
def extract_magento_roles(ctx: WiringContext) -> None:
    """`requires_acl` edges and `webapi.xml` resources become `required_roles` on controllers, webapi routes and routes."""
    acl_title = {nid: n["properties"].get("title") for nid, n in ctx.nodes.items() if n["node_kind"] == "mg_acl_resource"}
    roles_by_src: Dict[str, List[str]] = {}
    for e in ctx.edges.values():
        if e["kind"] == "requires_acl":
            res = e["dst"][len("mg:acl:"):] if e["dst"].startswith("mg:acl:") else e["dst"]
            roles_by_src.setdefault(e["src"], []).append(f"acl:{res}")
    for rel in sorted(f for f in ctx.files if f.endswith("etc/webapi.xml") and ctx.module_for_path(f) not in ctx.disabled_modules):
        root = parse_xml(ctx.repo_dir / rel)
        if root is None:
            continue
        for route in elements(root):
            if local(route) != "route" or not route.get("url"):
                continue
            node_id = f"mg:webapi:{(route.get('method') or 'GET').upper()} {route.get('url')}"
            for res_parent in (e for e in elements(route) if local(e) == "resources"):
                for r in elements(res_parent):
                    ref = r.get("ref") if local(r) == "resource" else None
                    if ref == "anonymous":
                        roles_by_src.setdefault(node_id, []).append("anonymous")
                    elif ref == "self":
                        roles_by_src.setdefault(node_id, []).append("customer:self")
                    elif ref:
                        roles_by_src.setdefault(node_id, []).append(f"acl:{ref}")
    for src, roles in sorted(roles_by_src.items()):
        ctx.annotate(src, required_roles=_unique(roles), required_roles_basis="acl.xml / webapi.xml / ADMIN_RESOURCE")
    for e in list(ctx.edges.values()):  # a route inherits the roles of the controllers it reaches
        if e["kind"] == "routes_to" and e["dst"] in roles_by_src:
            ctx.annotate(e["src"], required_roles=_unique(roles_by_src[e["dst"]]), required_roles_basis="controller ADMIN_RESOURCE")
    _roles_into_facts(ctx)


def _roles_into_facts(ctx: WiringContext) -> None:
    by_name = {n["name"]: ctx.annotations[nid].get("required_roles") for nid, n in ctx.nodes.items() if nid in ctx.annotations and ctx.annotations[nid].get("required_roles")}
    for f in ctx.facts:
        if f.get("fact_type") == "endpoint" and isinstance(f.get("object_value"), dict):
            roles = by_name.get(f.get("subject_key"))
            if roles:
                f["object_value"]["required_roles"] = roles


# ----------------------------------------------------------------------
# dispatcher for the other frameworks
# ----------------------------------------------------------------------
def extract_guards(ctx: WiringContext, frameworks: Iterable[str], php_model: Dict[str, PhpClass], php_files: Dict[str, PhpFile], node_ids: Set[str]) -> None:
    names = set(frameworks)
    if "laravel" in names:
        extract_laravel_guards(ctx, php_model)
    if "django" in names:
        extract_django_guards(ctx, node_ids)
    if "fastapi" in names:
        extract_fastapi_guards(ctx, node_ids)
    if names & {"express", "nextjs", "react", "nestjs"}:
        extract_js_guards(ctx)
    _roles_into_facts(ctx)


# ----------------------------------------------------------------------
# Laravel
# ----------------------------------------------------------------------
def laravel_middleware_roles(middleware: Iterable[str]) -> List[str]:
    roles: List[str] = []
    flat: List[str] = []
    for mw in middleware:
        flat += re.findall(r"['\"]([^'\"]+)['\"]", mw) if re.search(r"['\"\[]", mw) else [mw]
    for mw in flat:
        name, _, arg = mw.partition(":")
        low = name.lower()
        args = [a.strip() for a in re.split(r"[|,]", arg) if a.strip()]
        if low in {"auth", "auth.basic", "auth.session", "verified", "password.confirm", "signed"}:
            roles.append("auth")
        elif low == "guest":
            roles.append("guest")
        elif low in {"role", "roles"}:
            roles += [f"role:{a}" for a in args] or ["role:?"]
        elif low in {"permission", "permissions", "abilities", "ability"}:
            roles += [f"perm:{a}" for a in args] or ["perm:?"]
        elif low in {"role_or_permission"}:
            roles += [f"role_or_perm:{a}" for a in args]
        elif low == "can":
            roles.append("perm:" + " ".join(args) if args else "perm:?")
        elif low.startswith("auth") or AUTH_NAME.search(low) and low not in {"throttle", "cache.headers"}:
            roles.append(f"guard:{name}" if arg == "" else f"guard:{name}:{arg}")
        elif low in {"admin", "is_admin", "isadmin", "superadmin"}:
            roles.append(f"role:{low}")
    return _unique(roles)


GATE_DEFINE = re.compile(r"Gate::define\(\s*['\"]([^'\"]+)['\"]")
GATE_POLICY = re.compile(r"Gate::policy\(\s*([\\\w]+)::class\s*,\s*([\\\w]+)::class")
AUTHORIZE_CALL = re.compile(r"(?:\$this->authorize|Gate::(?:authorize|allows|denies|check|any|inspect)|\$[\w>-]*user\(?\)?->(?:can|cannot)|auth\(\)->user\(\)->can|Auth::user\(\)->can)\s*\(\s*['\"]([^'\"]+)['\"]")
CTRL_MIDDLEWARE = re.compile(r"\$this->middleware\(\s*((?:['\"][^'\"]+['\"])(?:\s*,\s*['\"][^'\"]*['\"])*)\s*\)((?:\s*->(?:only|except)\(\s*\[?([^\])]*)\]?\s*\))?)")
AUTHORIZE_RESOURCE = re.compile(r"\$this->authorizeResource\(\s*([\\\w]+)::class")
POLICY_METHODS = {"viewAny", "view", "create", "update", "delete", "restore", "forceDelete"}


def extract_laravel_guards(ctx: WiringContext, php_model: Dict[str, PhpClass]) -> None:
    method_roles: Dict[str, List[str]] = {}  # php:Class::method -> roles
    class_roles: Dict[str, List[str]] = {}
    for fqcn, cls in sorted(php_model.items()):
        if cls.kind != "class":
            continue
        body = "\n".join([cls.content or ""] + [m.content or "" for m in cls.methods])
        if "Controller" not in fqcn and "$this->middleware" not in body and "authorize" not in body:
            continue
        for m in CTRL_MIDDLEWARE.finditer(body):
            roles = laravel_middleware_roles(re.findall(r"['\"]([^'\"]+)['\"]", m.group(1)))
            only = re.findall(r"['\"](\w+)['\"]", m.group(3) or "")
            if only and "->only" in (m.group(2) or ""):
                for method in only:
                    method_roles.setdefault(f"php:{fqcn}::{method}", []).extend(roles)
            else:
                class_roles.setdefault(f"php:{fqcn}", []).extend(roles)
        if AUTHORIZE_RESOURCE.search(body):
            class_roles.setdefault(f"php:{fqcn}", []).append("perm:policy(resource)")
        for method in cls.methods:
            found = [f"perm:{a}" for a in AUTHORIZE_CALL.findall(method.content or "")]
            if found:
                method_roles.setdefault(f"php:{fqcn}::{method.name}", []).extend(found)
    for nid, roles in method_roles.items():
        ctx.annotate(nid, required_roles=_unique(roles), required_roles_basis="authorize() / Gate call in the method or controller middleware")
    for nid, roles in class_roles.items():
        ctx.annotate(nid, required_roles=_unique(roles), required_roles_basis="controller middleware")

    for rel in sorted(f for f in ctx.files if f.endswith(".php")):
        text = _read(ctx, rel)
        if "Gate::" not in text and "Policy" not in rel:
            continue
        for m in GATE_DEFINE.finditer(text):
            ctx.node(f"lv:gate:{m.group(1)}", "lv_gate", m.group(1), rel, _line_of(text, m.start()), ability=m.group(1))
        for m in GATE_POLICY.finditer(text):
            model, policy = m.group(1).lstrip("\\"), m.group(2).lstrip("\\")
            ctx.edge(ctx.ensure_class(model), ctx.ensure_class(policy), "guarded_by", "global", "EXTRACTED", rel, _line_of(text, m.start()), via="Gate::policy")
    for fqcn, cls in sorted(php_model.items()):
        if cls.kind == "class" and fqcn.endswith("Policy"):
            abilities = [m.name for m in cls.methods if m.name in POLICY_METHODS or (m.visibility == "public" and not m.name.startswith("__"))]
            if abilities:
                ctx.node(f"lv:policy:{fqcn}", "lv_policy", fqcn, cls.path, cls.line_start, abilities=abilities)

    # routes: roles from middleware plus what the controller method / class declares
    routes_to: Dict[str, str] = {e["src"]: e["dst"] for e in ctx.edges.values() if e["kind"] == "routes_to"}
    for nid, n in list(ctx.nodes.items()):
        if n["node_kind"] != "lv_route":
            continue
        roles = laravel_middleware_roles(n["properties"].get("middleware") or [])
        target = routes_to.get(nid)
        if target:
            roles += method_roles.get(target, [])
            roles += class_roles.get("php:" + target[4:].split("::")[0], [])
        if roles:
            ctx.annotate(nid, required_roles=_unique(roles), required_roles_basis="route middleware / controller guards")
        elif n["properties"].get("handler") != "closure" or n["properties"].get("method"):
            ctx.annotate(nid, public_route_candidate=True)  # no guard was found: reported as a candidate, never as a proof of "public"


# ----------------------------------------------------------------------
# Django / DRF / FastAPI
# ----------------------------------------------------------------------
def _dec_name(dec: ast.AST) -> Tuple[str, List[ast.AST], List[ast.keyword]]:
    call = dec if isinstance(dec, ast.Call) else None
    target = call.func if call else dec
    name = target.attr if isinstance(target, ast.Attribute) else target.id if isinstance(target, ast.Name) else ""
    return name, (call.args if call else []), (call.keywords if call else [])


def _const(node: ast.AST) -> Optional[str]:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def django_guard_roles(node: ast.AST) -> List[str]:
    roles: List[str] = []
    for dec in getattr(node, "decorator_list", []):
        name, args, kws = _dec_name(dec)
        if name == "login_required":
            roles.append("auth")
        elif name == "permission_required":
            perms = []
            if args:
                first = args[0]
                perms = [_const(first)] if _const(first) else [_const(e) for e in getattr(first, "elts", []) if _const(e)]
            roles += [f"perm:{p}" for p in perms if p] or ["perm:?"]
        elif name in {"staff_member_required"}:
            roles.append("role:staff")
        elif name in {"user_passes_test"}:
            roles.append("guard:user_passes_test")
        elif name == "permission_classes" and args:
            roles += [f"guard:{_cls_name(e)}" for e in getattr(args[0], "elts", [])]
        elif name in {"superuser_required"}:
            roles.append("role:superuser")
    if isinstance(node, ast.ClassDef):
        for base in node.bases:
            b = base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", "")
            if b == "LoginRequiredMixin":
                roles.append("auth")
            elif b in {"PermissionRequiredMixin"}:
                roles.append("perm:?")
            elif b in {"UserPassesTestMixin"}:
                roles.append("guard:UserPassesTestMixin")
            elif b in {"IsAdminUser"}:
                roles.append("role:admin")
        for stmt in node.body:
            if isinstance(stmt, ast.Assign) and any(isinstance(t, ast.Name) and t.id in {"permission_required", "permission_classes"} for t in stmt.targets):
                tname = next(t.id for t in stmt.targets if isinstance(t, ast.Name))
                val = stmt.value
                if tname == "permission_required":
                    perms = [_const(val)] if _const(val) else [_const(e) for e in getattr(val, "elts", []) if _const(e)]
                    roles = [r for r in roles if r != "perm:?"] + [f"perm:{p}" for p in perms if p]
                else:
                    for e in getattr(val, "elts", []):
                        n = _cls_name(e)
                        roles.append("auth" if n in {"IsAuthenticated"} else "role:admin" if n == "IsAdminUser" else "public" if n == "AllowAny" else f"guard:{n}")
    return _unique(roles)


def _cls_name(node: ast.AST) -> str:
    if isinstance(node, ast.Call):
        node = node.func
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "?")


def extract_django_guards(ctx: WiringContext, node_ids: Set[str]) -> None:
    guards: Dict[str, List[str]] = {}
    for rel in sorted(f for f in ctx.files if f.endswith(".py")):
        text = _read(ctx, rel)
        if not any(k in text for k in ("login_required", "permission_required", "permission_classes", "PermissionRequiredMixin", "LoginRequiredMixin", "user_passes_test", "staff_member_required", "UserPassesTestMixin")):
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        for node in tree.body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                roles = django_guard_roles(node)
                if roles:
                    nid = f"sym:{rel}::{node.name}"
                    guards[nid] = roles
                    ctx.annotate(nid, required_roles=roles, required_roles_basis="decorator / mixin / permission_classes")
    for e in list(ctx.edges.values()):
        if e["kind"] == "routes_to" and e["dst"] in guards:
            ctx.annotate(e["src"], required_roles=guards[e["dst"]], required_roles_basis="the routed view's decorators / mixins")


def extract_fastapi_guards(ctx: WiringContext, node_ids: Set[str]) -> None:
    for rel in sorted(f for f in ctx.files if f.endswith(".py")):
        text = _read(ctx, rel)
        if "Depends" not in text and "Security" not in text:
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            roles: List[str] = []
            route = None
            for dec in node.decorator_list:
                name, args, kws = _dec_name(dec)
                if name in {"get", "post", "put", "patch", "delete"} and args and _const(args[0]) is not None:
                    route = (name.upper(), _const(args[0]))
                    for kw in kws:
                        if kw.arg == "dependencies":
                            roles += _depends_roles(kw.value)
            for default in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                roles += _depends_roles(default)
            roles = _unique(roles)
            if roles:
                nid = f"sym:{rel}::{node.name}"
                ctx.annotate(nid, required_roles=roles, required_roles_basis="FastAPI Depends()")
                for e in list(ctx.edges.values()):
                    if e["kind"] == "routes_to" and e["dst"] == nid:
                        ctx.annotate(e["src"], required_roles=roles, required_roles_basis="FastAPI Depends()")
                if route:
                    for nid2, n in ctx.nodes.items():
                        if n["node_kind"] in {"fastapi_route", "fa_route"} and n["name"].endswith(route[1]):
                            ctx.annotate(nid2, required_roles=roles, required_roles_basis="FastAPI Depends()")


def _depends_roles(node: ast.AST) -> List[str]:
    roles: List[str] = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call) and _cls_name(sub) in {"Depends", "Security"} and sub.args:
            target = sub.args[0]
            name = _cls_name(target) if not isinstance(target, ast.Call) else _cls_name(target.func)
            if isinstance(target, ast.Call) and target.args and _const(target.args[0]):
                roles.append(f"role:{_const(target.args[0])}")
            elif AUTH_NAME.search(name) or ROLE_NAME.search(name) or "user" in name.lower():
                roles.append("auth" if "admin" not in name.lower() else "role:admin")
                roles.append(f"guard:{name}")
            for kw in sub.keywords:
                if kw.arg == "scopes":
                    roles += [f"perm:{_const(e)}" for e in getattr(kw.value, "elts", []) if _const(e)]
    return roles


# ----------------------------------------------------------------------
# Express and NestJS
# ----------------------------------------------------------------------
EXPRESS_REG = re.compile(r"\b(?:app|router|\w+Router)\.(get|post|put|patch|delete|all)\s*\(")
EXPRESS_USE_GLOBAL = re.compile(r"\b(?:app|router|\w+Router)\.use\s*\(\s*([A-Za-z_$][\w$.]*(?:\([^)]*\))?)\s*\)")
DECORATOR = re.compile(r"@(\w+)\s*(\()?")
HTTP_DECORATORS = {"Get", "Post", "Put", "Patch", "Delete", "All"}


def js_middleware_roles(expr: str) -> List[str]:
    expr = expr.strip()
    m = re.match(r"([\w$.]+)\s*(?:\((.*)\))?$", expr, re.S)
    if not m:
        return []
    name, arg = m.group(1), m.group(2) or ""
    strings = _strings(arg)
    last = name.split(".")[-1]
    low = last.lower()
    if low in {"authenticate", "authenticated", "isauthenticated", "ensureauthenticated"} and not strings:
        return ["auth"]
    if low in {"authenticate", "authorize", "requirerole", "hasrole", "checkrole", "allowroles", "restrictto", "roles", "role", "permit", "permittedroles", "authorizeroles"} \
            or (low.startswith(("require", "has", "check", "ensure", "only", "allow")) and strings):
        if low in {"authenticate"} and name.startswith("passport"):
            return ["auth"]
        if strings:
            kind = "perm" if any(k in low for k in ("perm", "ability", "can", "scope")) else "role"
            return [f"{kind}:{s}" for s in strings]
        return [f"guard:{last}"]
    if low in {"checkpermission", "haspermission", "requirepermission", "can", "ability", "permissions", "scopes", "requirescope"} and strings:
        return [f"perm:{s}" for s in strings]
    if AUTH_NAME.search(last) or low in {"protect", "isauth", "isauthed", "ensureauth", "verifytoken", "validatetoken"}:
        return ["auth"] if not strings else ["auth", *[f"perm:{s}" for s in strings]]
    if low in {"isadmin", "adminonly", "adminmiddleware", "requireadmin", "onlyadmin"}:
        return ["role:admin"]
    if low in {"ispublic", "publicroute"}:
        return ["public"]
    return []


def extract_js_guards(ctx: WiringContext) -> None:
    for rel in sorted(f for f in ctx.files if f.endswith((".ts", ".js", ".tsx", ".jsx", ".mjs", ".cjs"))):
        text = _read(ctx, rel)
        if "@Controller" in text:
            _nest_guards(ctx, rel, text)
        if EXPRESS_REG.search(text):
            _express_guards(ctx, rel, text)


def _express_guards(ctx: WiringContext, rel: str, text: str) -> None:
    global_guards: List[Tuple[int, List[str]]] = []
    for m in EXPRESS_USE_GLOBAL.finditer(text):
        roles = js_middleware_roles(m.group(1))
        if roles:
            global_guards.append((m.start(), roles))
    for m in EXPRESS_REG.finditer(text):
        close = _balanced(text, m.end() - 1)
        if close == -1:
            continue
        args = _split_top(text[m.end():close])
        path = _strings(args[0])[0] if args and _strings(args[0]) else None
        if path is None or len(args) < 2:
            continue
        roles: List[str] = []
        for a in args[1:-1]:  # the last argument is the handler
            roles += js_middleware_roles(a)
        via = "route middleware arguments"
        if not roles and len(args) == 2 and re.match(r"^[\w$.]+$", args[1]) is None:
            pass
        earlier = [r for pos, rs in global_guards if pos < m.start() for r in rs]
        if earlier:
            roles = _unique(earlier + roles)
            via = "route middleware and an earlier router.use() guard in the same file"
        if roles:
            node_id = f"express:route:{m.group(1).upper()} {path}"
            if node_id in ctx.nodes:
                ctx.annotate(node_id, required_roles=_unique(roles), required_roles_basis=via)


def _nest_guards(ctx: WiringContext, rel: str, text: str) -> None:
    decos: List[Dict[str, Any]] = []
    for m in DECORATOR.finditer(text):
        name = m.group(1)
        end = m.end()
        args = ""
        if m.group(2):
            close = _balanced(text, m.end() - 1)
            if close == -1:
                continue
            args, end = text[m.end():close], close + 1
        decos.append({"name": name, "args": args, "start": m.start(), "end": end})
    runs: List[List[Dict[str, Any]]] = []
    for d in decos:
        if runs and not text[runs[-1][-1]["end"]:d["start"]].strip():
            runs[-1].append(d)
        else:
            runs.append([d])
    class_roles: List[str] = []
    class_public = False
    prefix = ""
    for run in runs:
        if any(d["name"] == "Controller" for d in run):
            ctrl = next(d for d in run if d["name"] == "Controller")
            pm = re.search(r"""\bpath\s*:\s*['"`]([^'"`]*)['"`]""", ctrl["args"])
            if pm:
                prefix = pm.group(1).strip("/")
            else:
                sp = _strings(ctrl["args"])
                prefix = (sp[0] if sp else "").strip("/")
            class_roles, class_public = _nest_roles(run)
    for run in runs:
        http = next((d for d in run if d["name"] in HTTP_DECORATORS), None)
        if http is None:
            continue
        method_roles, method_public = _nest_roles(run)
        sub = (_strings(http["args"]) or [""])[0].strip("/")
        full = "/" + "/".join(p for p in (prefix, sub) if p)
        verb = "ANY" if http["name"] == "All" else http["name"].upper()
        node_id = f"nest:route:{verb} {full}"
        roles = _unique(([] if method_public else class_roles) + method_roles)
        if method_public or (class_public and not roles):
            roles = ["public"]
        if roles and node_id in ctx.nodes:
            ctx.annotate(node_id, required_roles=roles, required_roles_basis="NestJS decorators (class + method)")


def _nest_roles(run: List[Dict[str, Any]]) -> Tuple[List[str], bool]:
    roles: List[str] = []
    public = False
    for d in run:
        name, args = d["name"], d["args"]
        strings = _strings(args)
        if name == "UseGuards":
            for part in _split_top(args):
                gm = re.match(r"(\w+)\s*(?:\((.*)\))?$", part.strip(), re.S)
                if not gm:
                    continue
                gname = gm.group(1)
                if gname == "AuthGuard":
                    roles.append("auth")
                    roles += [f"guard:AuthGuard({s})" for s in _strings(gm.group(2) or "")]
                elif gname in {"JwtAuthGuard", "LocalAuthGuard", "SessionGuard"} or "Auth" in gname:
                    roles.append("auth")
                    roles.append(f"guard:{gname}")
                else:
                    roles.append(f"guard:{gname}")
        elif name in {"Roles", "Role"}:
            roles += [f"role:{s}" for s in strings] + [f"role:{x.split('.')[-1]}" for x in re.findall(r"\b(?:Role|Roles|UserRole)\.(\w+)", args)]
        elif name in {"Permissions", "RequirePermissions", "Scopes"}:
            roles += [f"perm:{s}" for s in strings] + [f"perm:{x.split('.')[-1]}" for x in re.findall(r"\b(?:Permission|Permissions)\.(\w+)", args)]
        elif name == "Auth":
            roles.append("auth")
            roles += [f"role:{x.split('.')[-1]}" for x in re.findall(r"\b(?:Role|UserRole)\.(\w+)", args)] + [f"role:{s}" for s in strings]
        elif name == "Public":
            public = True
    return _unique(roles), public
