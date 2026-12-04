from __future__ import annotations

"""
Phase 5C, signal 6: API request / response contracts and error codes (deterministic, no LLM, no network).

Reads OpenAPI / Swagger documents (JSON and YAML), GraphQL SDL (`.graphql`, `.graphqls`) and Postman collections, and scans
controller source for the HTTP status codes it returns (Laravel, Express, DRF, FastAPI, NestJS). Output:

  * `api_contract` facts (one per operation: parameters, request body fields and constraints, response codes, security);
  * `api_status_codes` facts (per source file: the status codes the code returns, with line spans);
  * `code_symbol` knowledge units whose content is the *verbatim* lines of the operation in the spec, so a contract can be
    retrieved and cited as `[path:start-end@commit]` like any other source;
  * the Markdown for the `## Contracts` part of `architecture/API_CATALOG.md` (see `render_contract_sections`).

Postman header and variable *values* are never stored (only header names), because collections often hold tokens. A spec
file that the secrets gate quarantines is not read. Line spans for JSON documents are found by text search and are exact for the
operation's first line; the last line of a Postman item is approximate (a window), and it says so.
"""

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import yaml

from src.frameworks.detector import SKIP_DIRS
from src.ingestion.secrets_gate import should_quarantine_file

MAX_SPEC_BYTES = 2_000_000
MAX_OPERATIONS_PER_FILE = 400
MAX_UNIT_LINES = 70
HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
SENSITIVE_HEADERS = re.compile(r"(authorization|api[-_]?key|token|secret|cookie|x-auth|password)", re.I)
STATUS_PATTERNS = [
    ("laravel", re.compile(r"(?:response\(\)->json|->setStatusCode|abort(?:_if|_unless)?)\s*\([^;]*?\b([1-5]\d\d)\b")),
    ("express", re.compile(r"\bres\.(?:status|sendStatus)\(\s*([1-5]\d\d)\s*\)")),
    ("drf", re.compile(r"status\.HTTP_([1-5]\d\d)_\w+|Response\([^)]*status\s*=\s*([1-5]\d\d)")),
    ("fastapi", re.compile(r"status_code\s*=\s*([1-5]\d\d)|HTTPException\(\s*(?:status_code\s*=\s*)?([1-5]\d\d)")),
    ("nest-code", re.compile(r"@HttpCode\(\s*([1-5]\d\d)\s*\)")),
    ("django", re.compile(r"HttpResponse(?:Forbidden|NotFound|BadRequest|ServerError)|JsonResponse\([^)]*status\s*=\s*([1-5]\d\d)")),
]
NEST_EXCEPTIONS = {"BadRequestException": 400, "UnauthorizedException": 401, "ForbiddenException": 403, "NotFoundException": 404, "ConflictException": 409,
                   "UnprocessableEntityException": 422, "InternalServerErrorException": 500, "NotAcceptableException": 406, "GoneException": 410}
DJANGO_NAMES = {"HttpResponseForbidden": 403, "HttpResponseNotFound": 404, "HttpResponseBadRequest": 400, "HttpResponseServerError": 500}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _read_spec(path: Path) -> Optional[str]:
    try:
        if path.stat().st_size > MAX_SPEC_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def discover(repo: Path) -> Dict[str, List[str]]:
    """Candidate spec files by kind: openapi, graphql, postman. Content is sniffed, names alone are not trusted."""
    found: Dict[str, List[str]] = {"openapi": [], "graphql": [], "postman": []}
    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and d not in {"lib", "pub"})
        for name in sorted(filenames):
            low = name.lower()
            full = Path(dirpath) / name
            rel = full.relative_to(repo).as_posix()
            if low.endswith((".graphql", ".graphqls", ".gql")):
                found["graphql"].append(rel)
            elif low.endswith((".json", ".yaml", ".yml")):
                if low.endswith(".json") and ("postman" in low or "collection" in low) or low.endswith(".json"):
                    head = ""
                    try:
                        if full.stat().st_size <= MAX_SPEC_BYTES:
                            head = full.read_text(encoding="utf-8", errors="replace")[:6000]
                    except OSError:
                        continue
                    if "getpostman.com" in head or "_postman_id" in head:
                        found["postman"].append(rel)
                        continue
                    if re.search(r"""["']?(openapi|swagger)["']?\s*:\s*["']?\d""", head):
                        found["openapi"].append(rel)
                elif low.endswith((".yaml", ".yml")):
                    try:
                        if full.stat().st_size > MAX_SPEC_BYTES:
                            continue
                        head = full.read_text(encoding="utf-8", errors="replace")[:4000]
                    except OSError:
                        continue
                    if re.search(r"^\s*(openapi|swagger)\s*:\s*['\"]?\d", head, re.M):
                        found["openapi"].append(rel)
    return found


# ----------------------------------------------------------------------
# OpenAPI
# ----------------------------------------------------------------------
def _resolve(doc: Dict[str, Any], node: Any, depth: int = 0) -> Any:
    if isinstance(node, dict) and "$ref" in node and isinstance(node["$ref"], str) and node["$ref"].startswith("#/") and depth < 5:
        cur: Any = doc
        for part in node["$ref"][2:].split("/"):
            if not isinstance(cur, dict):
                return {}
            cur = cur.get(part.replace("~1", "/").replace("~0", "~"))
        merged = _resolve(doc, cur, depth + 1)
        return {**merged, "x-ref": node["$ref"].rsplit("/", 1)[-1]} if isinstance(merged, dict) else merged
    return node


def _schema_fields(doc: Dict[str, Any], schema: Any, depth: int = 0) -> Dict[str, Any]:
    """Flatten an object schema into {field: constraints}, resolving local $refs (depth limited)."""
    schema = _resolve(doc, schema)
    if not isinstance(schema, dict) or depth > 3:
        return {}
    out: Dict[str, Any] = {}
    for sub in schema.get("allOf", []) if isinstance(schema.get("allOf"), list) else []:
        out.update(_schema_fields(doc, sub, depth + 1))
    required = set(schema.get("required") or [])
    if schema.get("type") == "array" and schema.get("items"):
        inner = _schema_fields(doc, schema["items"], depth + 1)
        return {f"[]{k}": v for k, v in inner.items()} or {"[]": {"type": _resolve(doc, schema["items"]).get("type", "object") if isinstance(_resolve(doc, schema["items"]), dict) else "object"}}
    for name, raw in (schema.get("properties") or {}).items():
        prop = _resolve(doc, raw)
        if not isinstance(prop, dict):
            continue
        c: Dict[str, Any] = {"type": prop.get("type") or ("object" if prop.get("properties") else None), "required": name in required}
        for key in ("format", "enum", "pattern", "minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems", "nullable", "default", "exclusiveMinimum", "exclusiveMaximum"):
            if key in prop:
                c[key] = prop[key]
        if prop.get("type") == "object" and prop.get("properties") and depth < 2:
            c["fields"] = _schema_fields(doc, prop, depth + 1)
        out[name] = {k: v for k, v in c.items() if v is not None}
    return out


def _locate_yaml(lines: List[str], path: str, method: str) -> Tuple[int, int]:
    pat = re.compile(r"^(\s*)['\"]?" + re.escape(path) + r"['\"]?\s*:")
    for i, line in enumerate(lines):
        m = pat.match(line)
        if not m:
            continue
        indent = len(m.group(1))
        mpat = re.compile(r"^(\s*)['\"]?" + re.escape(method) + r"['\"]?\s*:")
        for j in range(i + 1, len(lines)):
            if lines[j].strip() and len(lines[j]) - len(lines[j].lstrip()) <= indent:
                break
            mm = mpat.match(lines[j])
            if mm:
                m_indent = len(mm.group(1))
                end = j
                for k in range(j + 1, len(lines)):
                    if lines[k].strip() and len(lines[k]) - len(lines[k].lstrip()) <= m_indent:
                        break
                    end = k
                return j + 1, end + 1
    return 1, 1


def _locate_json(text: str, lines: List[str], path: str, method: str) -> Tuple[int, int]:
    pat = re.compile(r'^\s*"' + re.escape(path) + r'"\s*:\s*\{')
    for i, line in enumerate(lines):
        if not pat.match(line):
            continue
        mpat = re.compile(r'^\s*"' + re.escape(method) + r'"\s*:\s*\{')
        depth = 0
        for j in range(i, len(lines)):
            depth += lines[j].count("{") - lines[j].count("}")
            if j > i and mpat.match(lines[j]):
                d, end = 0, j
                for k in range(j, len(lines)):
                    d += lines[k].count("{") - lines[k].count("}")
                    end = k
                    if d <= 0:
                        break
                return j + 1, end + 1
            if depth <= 0 and j > i:
                break
    return 1, 1


def parse_openapi(rel: str, text: str) -> List[Dict[str, Any]]:
    try:
        doc = json.loads(text) if rel.lower().endswith(".json") else yaml.safe_load(text)
    except Exception:
        return []
    if not isinstance(doc, dict) or not isinstance(doc.get("paths"), dict):
        return []
    lines = text.splitlines()
    is_json = rel.lower().endswith(".json")
    swagger2 = "swagger" in doc
    ops: List[Dict[str, Any]] = []
    servers = [s.get("url") for s in doc.get("servers", []) if isinstance(s, dict)] if isinstance(doc.get("servers"), list) else []
    base = doc.get("basePath") if swagger2 else None
    for path, item in doc["paths"].items():
        item = _resolve(doc, item)
        if not isinstance(item, dict):
            continue
        shared_params = item.get("parameters") or []
        for method in HTTP_METHODS:
            op = item.get(method)
            if not isinstance(op, dict):
                continue
            params = []
            for raw in list(shared_params) + list(op.get("parameters") or []):
                prm = _resolve(doc, raw)
                if not isinstance(prm, dict) or not prm.get("name"):
                    continue
                schema = _resolve(doc, prm.get("schema") or {k: prm[k] for k in ("type", "format", "enum", "minimum", "maximum", "maxLength", "minLength", "pattern") if k in prm})
                row: Dict[str, Any] = {"name": prm["name"], "in": prm.get("in"), "required": bool(prm.get("required")) or prm.get("in") == "path"}
                for k in ("type", "format", "enum", "minimum", "maximum", "maxLength", "minLength", "pattern", "default"):
                    if isinstance(schema, dict) and k in schema:
                        row[k] = schema[k]
                params.append(row)
            body_fields: Dict[str, Any] = {}
            content_types: List[str] = []
            rb = _resolve(doc, op.get("requestBody")) if op.get("requestBody") else None
            if isinstance(rb, dict):
                for ctype, media in (rb.get("content") or {}).items():
                    content_types.append(ctype)
                    body_fields = body_fields or _schema_fields(doc, (media or {}).get("schema"))
                body_required = bool(rb.get("required"))
            else:
                body_required = False
                for prm in (op.get("parameters") or []) + list(shared_params):  # swagger 2 body parameter
                    prm = _resolve(doc, prm)
                    if isinstance(prm, dict) and prm.get("in") == "body":
                        body_fields = _schema_fields(doc, prm.get("schema"))
                        body_required = bool(prm.get("required"))
                        content_types = op.get("consumes") or doc.get("consumes") or []
            responses: Dict[str, Any] = {}
            for code, raw in (op.get("responses") or {}).items():
                resp = _resolve(doc, raw)
                fields: Dict[str, Any] = {}
                if isinstance(resp, dict):
                    for media in (resp.get("content") or {}).values():
                        fields = fields or _schema_fields(doc, (media or {}).get("schema"))
                    if not fields and resp.get("schema"):
                        fields = _schema_fields(doc, resp["schema"])
                responses[str(code)] = {"description": str((resp or {}).get("description", ""))[:120] if isinstance(resp, dict) else "", "fields": dict(list(fields.items())[:25])}
            start, end = (_locate_json(text, lines, path, method) if is_json else _locate_yaml(lines, path, method))
            full_path = (base.rstrip("/") + path) if base and base != "/" else path
            ops.append({
                "kind": "openapi", "method": method.upper(), "path": full_path, "operation_id": op.get("operationId"), "summary": str(op.get("summary") or "")[:160],
                "tags": op.get("tags") or [], "parameters": params, "request_body": {"content_types": content_types, "required": body_required, "fields": dict(list(body_fields.items())[:40])},
                "responses": responses, "status_codes": sorted(str(c) for c in responses), "security": [list(s) for s in (op.get("security") or doc.get("security") or []) if isinstance(s, dict)],
                "servers": servers[:2], "file": rel, "line_start": start, "line_end": end, "span_exact": start > 1 or not lines,
            })
            if len(ops) >= MAX_OPERATIONS_PER_FILE:
                return ops
    return ops


# ----------------------------------------------------------------------
# GraphQL
# ----------------------------------------------------------------------
GQL_BLOCK = re.compile(r"^\s*(?:extend\s+)?(type|input|enum|interface)\s+(\w+)[^{]*\{", re.M)
GQL_FIELD_LINE = re.compile(r"^\s*(\w+)\s*(\(([^)]*)\))?\s*:\s*([\[\]\w!]+)", re.M)


def parse_graphql(rel: str, text: str) -> List[Dict[str, Any]]:
    ops: List[Dict[str, Any]] = []
    for m in GQL_BLOCK.finditer(text):
        kind, name = m.group(1), m.group(2)
        brace = m.end() - 1
        depth, end = 0, brace
        for i in range(brace, len(text)):
            depth += (text[i] == "{") - (text[i] == "}")
            if depth == 0:
                end = i
                break
        body = text[brace + 1:end]
        base_line = text.count("\n", 0, brace + 1) + 1
        if kind == "type" and name in {"Query", "Mutation", "Subscription"}:
            for fm in GQL_FIELD_LINE.finditer(body):
                args = []
                for a in re.split(r",(?![^(]*\))", fm.group(3) or ""):
                    am = re.match(r"\s*(\w+)\s*:\s*([\[\]\w!]+)(?:\s*=\s*(\S+))?", a.strip())
                    if am:
                        args.append({"name": am.group(1), "type": am.group(2), "required": am.group(2).endswith("!"), "default": am.group(3)})
                line = base_line + body[:fm.start()].count("\n")
                ops.append({"kind": "graphql", "method": name.upper(), "path": fm.group(1), "returns": fm.group(4), "parameters": args,
                            "request_body": {"content_types": ["application/json"], "required": False, "fields": {a["name"]: {"type": a["type"], "required": a["required"]} for a in args}},
                            "responses": {"200": {"description": f"returns {fm.group(4)}", "fields": {}}}, "status_codes": ["200"], "security": [], "summary": "",
                            "tags": [name], "file": rel, "line_start": line, "line_end": line, "span_exact": True})
        elif kind == "input":
            fields = {fm.group(1): {"type": fm.group(4), "required": fm.group(4).endswith("!")} for fm in GQL_FIELD_LINE.finditer(body)}
            line = text.count("\n", 0, m.start()) + 1
            ops.append({"kind": "graphql-input", "method": "INPUT", "path": name, "parameters": [], "request_body": {"content_types": [], "required": False, "fields": fields},
                        "responses": {}, "status_codes": [], "security": [], "summary": "", "tags": [], "file": rel, "line_start": line, "line_end": base_line + body.count("\n"), "span_exact": True})
    return ops


# ----------------------------------------------------------------------
# Postman
# ----------------------------------------------------------------------
def parse_postman(rel: str, text: str) -> List[Dict[str, Any]]:
    try:
        doc = json.loads(text)
    except ValueError:
        return []
    lines = text.splitlines()
    ops: List[Dict[str, Any]] = []

    def locate(name: str, after: int) -> int:
        pat = '"name": "' + name.replace('"', '\\"') + '"'
        for i in range(after, len(lines)):
            if pat in lines[i]:
                return i + 1
        return 1

    cursor = [0]

    def walk(items: Iterable[Any], folder: str) -> None:
        for it in items or []:
            if not isinstance(it, dict):
                continue
            if "item" in it:
                walk(it["item"], f"{folder}/{it.get('name', '')}".strip("/"))
                continue
            req = it.get("request")
            if not isinstance(req, dict):
                continue
            url = req.get("url")
            raw = url.get("raw") if isinstance(url, dict) else url if isinstance(url, str) else ""
            path = "/" + "/".join(url.get("path", [])) if isinstance(url, dict) and url.get("path") else re.sub(r"^\{\{[^}]+\}\}|^https?://[^/]+", "", raw or "") or "/"
            path = re.sub(r"\{\{[^}]+\}\}", "{var}", path).split("?")[0]
            headers = [h.get("key") for h in req.get("header", []) if isinstance(h, dict) and h.get("key")]
            body = req.get("body") or {}
            fields: Dict[str, Any] = {}
            if isinstance(body, dict):
                if body.get("mode") == "raw" and body.get("raw"):
                    try:
                        parsed = json.loads(body["raw"])
                        if isinstance(parsed, dict):
                            fields = {k: {"type": type(v).__name__, "example": None if SENSITIVE_HEADERS.search(k) else (v if isinstance(v, (int, float, bool)) else str(v)[:40])} for k, v in list(parsed.items())[:30]}
                    except ValueError:
                        pass
                elif body.get("mode") in {"urlencoded", "formdata"}:
                    fields = {f.get("key"): {"type": "string"} for f in body.get(body["mode"], []) if isinstance(f, dict) and f.get("key")}
            codes = set(re.findall(r"to\.have\.status\(\s*(\d{3})\s*\)|response\.code\)\.to\.(?:eql|equal)\(\s*(\d{3})\s*\)|responseCode\.code\s*===?\s*(\d{3})",
                                    " ".join("\n".join(e.get("script", {}).get("exec", [])) for e in it.get("event", []) if isinstance(e, dict))))
            status = sorted({c for tup in codes for c in tup if c} | {str(r.get("code")) for r in it.get("response", []) if isinstance(r, dict) and r.get("code")})
            line = locate(str(it.get("name", "")), cursor[0])
            cursor[0] = max(cursor[0], line - 1)
            ops.append({"kind": "postman", "method": str(req.get("method", "GET")).upper(), "path": path, "summary": str(it.get("name", ""))[:120], "tags": [folder] if folder else [],
                        "parameters": [{"name": q.get("key"), "in": "query", "required": not q.get("disabled", False)} for q in (url.get("query", []) if isinstance(url, dict) else []) if isinstance(q, dict) and q.get("key")],
                        "request_body": {"content_types": [], "required": bool(fields), "fields": fields}, "headers": headers,
                        "responses": {c: {"description": "from a Postman test or saved example", "fields": {}} for c in status}, "status_codes": status, "security": [],
                        "file": rel, "line_start": line, "line_end": min(len(lines), line + 25), "span_exact": False})

    walk(doc.get("item", []), "")
    return ops


# ----------------------------------------------------------------------
# status codes returned by source code
# ----------------------------------------------------------------------
def scan_status_codes(repo: Path, rel: str, text: str) -> Optional[Dict[str, Any]]:
    found: Dict[str, List[Dict[str, Any]]] = {}
    for fw, pat in STATUS_PATTERNS:
        for m in pat.finditer(text):
            code = next((g for g in m.groups() if g and g.isdigit()), None)
            if code is None:
                name = re.match(r"HttpResponse(\w+)", m.group(0))
                code = str(DJANGO_NAMES.get("HttpResponse" + name.group(1), "")) if name else None
            if code:
                found.setdefault(code, []).append({"line": text.count("\n", 0, m.start()) + 1, "framework": fw})
    for name, code in NEST_EXCEPTIONS.items():
        for m in re.finditer(rf"new\s+{name}\b", text):
            found.setdefault(str(code), []).append({"line": text.count("\n", 0, m.start()) + 1, "framework": "nest-exception"})
    if not found:
        return None
    return {"file": rel, "codes": {c: v[:5] for c, v in sorted(found.items())}}


SOURCE_SUFFIXES = (".php", ".py", ".js", ".ts", ".mjs")


def _source_files(repo: Path) -> List[str]:
    out: List[str] = []
    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and d not in {"lib", "pub", "tests", "test", "__tests__", "spec", "migrations", "database"})
        for name in sorted(filenames):
            low = name.lower()
            if low.endswith(SOURCE_SUFFIXES) and not low.endswith((".test.js", ".test.ts", ".spec.ts", ".spec.js", ".d.ts")) and not low.startswith("test_"):
                out.append((Path(dirpath) / name).relative_to(repo).as_posix())
        if len(out) > 4000:
            break
    return out


# ----------------------------------------------------------------------
# entry points
# ----------------------------------------------------------------------
def _fact(op: Dict[str, Any], commit_sha: str) -> Dict[str, Any]:
    subject = f"{op['method']} {op['path']}"
    return {"fact_id": "fact_api_" + _sha(f"{op['file']}:{subject}:{op['line_start']}")[:18], "fact_type": "api_contract", "subject_key": subject, "predicate": "documented_in",
            "object_value": op, "evidence_unit_id": None, "evidence_span": f"{op['file']}:{op['line_start']}@{commit_sha[:10]}",
            "confidence_tag": "EXTRACTED", "scope": "repo"}


def contract_summary(op: Dict[str, Any]) -> str:
    params = ", ".join(f"{p['name']}{'*' if p.get('required') else ''}" for p in op.get("parameters", [])[:8])
    body = ", ".join(f"{k}{'*' if v.get('required') else ''}" for k, v in list(op.get("request_body", {}).get("fields", {}).items())[:8])
    return f"API contract {op['method']} {op['path']} ({op['kind']}): params [{params}] body [{body}] responses [{', '.join(op.get('status_codes', []))}]"


def extract_contracts(repo_dir: Path, commit_sha: str, project_id: str = "", snapshot_id: int = 0, source_id: str = "", parser_version: str = "api-contract:1.0") -> Dict[str, Any]:
    """Returns {facts, units, notes, stats}. Units are only produced when `project_id` and `source_id` are given."""
    repo = Path(repo_dir)
    found = discover(repo)
    facts: List[Dict[str, Any]] = []
    units: List[Dict[str, Any]] = []
    notes: List[str] = []
    ops_all: List[Dict[str, Any]] = []
    for kind, parser in (("openapi", parse_openapi), ("graphql", parse_graphql), ("postman", parse_postman)):
        for rel in found[kind]:
            quarantined, reason = should_quarantine_file(rel, repo / rel)
            if quarantined:
                notes.append(f"{rel} not read ({reason})")
                continue
            text = _read_spec(repo / rel)
            if text is None:
                continue
            ops = parser(rel, text)
            if not ops:
                notes.append(f"{rel} looked like a {kind} document but yielded no operations")
            lines = text.splitlines()
            for op in ops:
                ops_all.append(op)
                facts.append(_fact(op, commit_sha))
                if project_id and source_id:
                    s, e = op["line_start"], min(op["line_end"], op["line_start"] + MAX_UNIT_LINES - 1)
                    content = "\n".join(lines[s - 1:e])
                    if not content.strip():
                        continue
                    sym = f"{rel}::{op['method']} {op['path']}"
                    prefix = f"Code api_contract {sym} (lines {s}-{e})  {contract_summary(op)}"
                    units.append({
                        "unit_id": f"u_{_sha(f'{source_id}:api:{sym}:{s}')[:20]}", "project_id": project_id, "snapshot_id": snapshot_id, "source_id": source_id,
                        "unit_type": "code_symbol", "parent_unit_id": f"file:{rel}", "symbol_or_path": sym, "heading_path": "api_contract", "content": content[:12000],
                        "context_prefix": prefix, "indexed_text": f"{prefix}\n{content[:12000]}", "content_sha256": _sha(content), "commit_sha": commit_sha,
                        "line_start": s, "line_end": e, "parser_version": parser_version, "is_generated": False, "trust_tier": "raw_authoritative",
                        "metadata": {"language": kind, "module": rel.split("/")[0], "symbol_kind": "api_contract", "contract": True, "method": op["method"], "path": op["path"],
                                     "span_exact": op.get("span_exact", True)},
                    })
    code_files = 0
    for rel in _source_files(repo):
        quarantined, _ = should_quarantine_file(rel, repo / rel)
        if quarantined:
            continue
        try:
            text = (repo / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not re.search(r"status|abort|Exception|HttpCode|Response", text):
            continue
        code_files += 1
        rec = scan_status_codes(repo, rel, text)
        if rec:
            facts.append({"fact_id": "fact_sc_" + _sha(rel)[:18], "fact_type": "api_status_codes", "subject_key": rel, "predicate": "returns_status", "object_value": rec,
                          "evidence_unit_id": None, "evidence_span": f"{rel}:{min(l['line'] for v in rec['codes'].values() for l in v)}@{commit_sha[:10]}",
                          "confidence_tag": "EXTRACTED", "scope": "repo"})
    return {"facts": facts, "units": units, "notes": notes, "operations": ops_all,
            "stats": {"spec_files": sum(len(v) for v in found.values()), "operations": len(ops_all), "units": len(units), "files_scanned_for_status_codes": code_files}}


def render_contract_sections(facts: List[Dict[str, Any]]) -> List[str]:
    """Markdown lines appended to `architecture/API_CATALOG.md`; empty when the repository has no contract."""
    contracts = sorted((f for f in facts if f.get("fact_type") == "api_contract"), key=lambda f: (f["object_value"]["file"], f["subject_key"]))
    codes = sorted((f for f in facts if f.get("fact_type") == "api_status_codes"), key=lambda f: f["subject_key"])
    if not contracts and not codes:
        return []
    cell = lambda v: str(v).replace("|", "\\|").replace("\n", " ")  # noqa: E731
    lines: List[str] = ["", "## API contracts [EXTRACTED]", "",
                        "From OpenAPI / GraphQL / Postman documents, exactly as declared. `*` marks a required field. Request bodies and status codes below are "
                        "the contract, not an observed response.", ""]
    if contracts:
        lines += ["| Operation | Kind | Parameters | Request body fields | Response codes | Security | Evidence |", "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |"]
        for f in contracts[:300]:
            v = f["object_value"]
            if v["kind"] == "graphql-input":
                continue
            params = ", ".join(f"{p['name']}{'*' if p.get('required') else ''}({p.get('in') or 'arg'})" for p in v.get("parameters", [])[:8]) or "-"
            body = ", ".join(f"{k}{'*' if c.get('required') else ''}:{c.get('type')}" for k, c in list(v["request_body"]["fields"].items())[:8]) or "-"
            sec = ", ".join(",".join(s) for s in v.get("security", [])[:3]) or "-"
            lines.append(f"| `{cell(f['subject_key'])}` | {v['kind']} | {cell(params)} | {cell(body)} | {', '.join(v['status_codes']) or '-'} | {cell(sec)} | `{f['evidence_span']}` |")
    if codes:
        lines += ["", "## Status codes returned by source code [EXTRACTED]", "", "| File | Status codes (first line) |", "| :--- | :--- |"]
        for f in codes[:150]:
            v = f["object_value"]
            lines.append(f"| `{f['subject_key']}` | " + ", ".join(f"{c} (line {rows[0]['line']})" for c, rows in v["codes"].items()) + " |")
    return lines
