from __future__ import annotations

import ast
import hashlib
import json
import re
import shutil
import subprocess
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import networkx as nx

from src.frameworks.detector import FrameworkFact, detect_frameworks, framework_facts, is_magento
from src.ingestion import composer_analyzer, php_analyzer
from src.ingestion.secrets_gate import should_quarantine_file

_VENDOR_OK = frozenset({"vendor"})


CODE_EXTENSIONS = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".java": "java",
    ".go": "go",
    ".rs": "rust",
    ".cs": "csharp",
    ".php": "php",
    ".rb": "ruby",
    ".sql": "sql",
    ".md": "markdown",
    ".yaml": "yaml",
    ".yml": "yaml",
    # Configuration, templates and styles. They get no symbols; they are indexed as line-numbered
    # chunks so framework wiring (di.xml, layout XML, .phtml) can be searched and cited exactly.
    ".xml": "xml",
    ".phtml": "phtml",
    ".less": "less",
    ".html": "html",
    ".graphqls": "graphql",
    ".liquid": "liquid",  # Phase 5C: templates are indexed as chunks so selectors and forms can be cited
    ".vue": "vue",
    ".prisma": "prisma",
}


@dataclass
class CodeAnalysisResult:
    parser_version: str
    nodes: List[Dict[str, Any]] = field(default_factory=list)
    edges: List[Dict[str, Any]] = field(default_factory=list)
    units: List[Dict[str, Any]] = field(default_factory=list)
    facts: List[Dict[str, Any]] = field(default_factory=list)
    communities: Dict[str, List[str]] = field(default_factory=dict)
    quarantined_files: List[Tuple[str, str]] = field(default_factory=list)
    parsed_file_count: int = 0
    frameworks: List[FrameworkFact] = field(default_factory=list)
    wiring_notes: List[Dict[str, Any]] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _apply_annotations(node_map: Dict[str, Dict[str, Any]], annotations: Dict[str, Dict[str, Any]]) -> None:
    """Phase 5C/5E: properties that an extractor attached to a node another pass owns (required_roles, tier, risk...). Lists are unioned."""
    for nid, props in annotations.items():
        node = node_map.get(nid)
        if node is None:
            continue
        target = node.setdefault("properties", {})
        for k, v in props.items():
            if isinstance(v, list) and isinstance(target.get(k), list):
                target[k] = list(dict.fromkeys(target[k] + v))
            else:
                target[k] = v


def _try_run_graphify(repo_dir: Path) -> Optional[Dict[str, Any]]:
    """
    If pinned Graphify CLI is installed in the environment (Python 3.11+),
    run `graphify extract . --code-only` and load graph.json directly.
    """
    if not shutil.which("graphify"):
        return None
    try:
        proc = subprocess.run(
            ["graphify", "extract", ".", "--code-only", "--no-viz"],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=300,
        )
        if proc.returncode != 0:
            return None
        for candidate in (repo_dir / ".graphify" / "graph.json", repo_dir / "graphify-out" / "graph.json"):
            if candidate.exists():
                return json.loads(candidate.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None
    return None


def _extract_python_symbols(
    rel_path: str,
    text: str,
    commit_sha: str,
) -> Tuple[List[Dict[str, Any]], List[Tuple[str, str, str, str]], List[Dict[str, Any]]]:
    """Deterministic Python AST extractor with exact line ranges, imports, calls, and API routes."""
    symbols: List[Dict[str, Any]] = []
    raw_edges: List[Tuple[str, str, str, str]] = []  # (src_id, target_name, edge_kind, provenance)
    endpoints: List[Dict[str, Any]] = []
    lines = text.splitlines()

    try:
        tree = ast.parse(text)
    except SyntaxError:
        return symbols, raw_edges, endpoints

    file_node_id = f"file:{rel_path}"

    # Collect imports
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                raw_edges.append((file_node_id, alias.name, "imports", "EXTRACTED"))
        elif isinstance(node, ast.ImportFrom) and node.module:
            raw_edges.append((file_node_id, node.module, "imports", "EXTRACTED"))

    def _collect_calls(fn_node: ast.AST, src_id: str) -> None:
        for child in ast.walk(fn_node):
            if isinstance(child, ast.Call):
                callee = None
                if isinstance(child.func, ast.Name):
                    callee = child.func.id
                elif isinstance(child.func, ast.Attribute):
                    callee = child.func.attr
                if callee and len(callee) > 1:
                    raw_edges.append((src_id, callee, "calls", "INFERRED"))

    def _check_route_decorators(fn_node: ast.AST, fn_name: str, line_no: int) -> None:
        for dec in getattr(fn_node, "decorator_list", []):
            if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute):
                method = dec.func.attr.lower()
                if method in {"get", "post", "put", "patch", "delete", "route", "api_view"}:
                    route_path = ""
                    if dec.args and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str):
                        route_path = dec.args[0].value
                    endpoints.append(
                        {
                            "method": method.upper(),
                            "path": route_path or fn_name,
                            "handler": f"{rel_path}::{fn_name}",
                            "line": line_no,
                        }
                    )

    for top in tree.body:
        if isinstance(top, ast.ClassDef):
            start = top.lineno
            end = getattr(top, "end_lineno", start)
            body_text = "\n".join(lines[start - 1 : end])
            cls_id = f"sym:{rel_path}::{top.name}"
            symbols.append(
                {
                    "node_id": cls_id,
                    "node_kind": "class",
                    "name": top.name,
                    "qualified_name": f"{rel_path}::{top.name}",
                    "source_path": rel_path,
                    "line_start": start,
                    "line_end": end,
                    "content": body_text,
                    "body_sha256": _sha256(body_text),
                }
            )
            raw_edges.append((file_node_id, cls_id, "contains", "EXTRACTED"))
            for base in top.bases:
                base_name = base.id if isinstance(base, ast.Name) else getattr(base, "attr", None)
                if base_name:
                    raw_edges.append((cls_id, base_name, "inherits", "EXTRACTED"))

            for item in top.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    m_start = item.lineno
                    m_end = getattr(item, "end_lineno", m_start)
                    m_text = "\n".join(lines[m_start - 1 : m_end])
                    m_id = f"sym:{rel_path}::{top.name}.{item.name}"
                    symbols.append(
                        {
                            "node_id": m_id,
                            "node_kind": "method",
                            "name": f"{top.name}.{item.name}",
                            "qualified_name": f"{rel_path}::{top.name}.{item.name}",
                            "source_path": rel_path,
                            "line_start": m_start,
                            "line_end": m_end,
                            "content": m_text,
                            "body_sha256": _sha256(m_text),
                        }
                    )
                    raw_edges.append((cls_id, m_id, "contains", "EXTRACTED"))
                    _collect_calls(item, m_id)
                    _check_route_decorators(item, f"{top.name}.{item.name}", m_start)

        elif isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = top.lineno
            end = getattr(top, "end_lineno", start)
            body_text = "\n".join(lines[start - 1 : end])
            fn_id = f"sym:{rel_path}::{top.name}"
            symbols.append(
                {
                    "node_id": fn_id,
                    "node_kind": "function",
                    "name": top.name,
                    "qualified_name": f"{rel_path}::{top.name}",
                    "source_path": rel_path,
                    "line_start": start,
                    "line_end": end,
                    "content": body_text,
                    "body_sha256": _sha256(body_text),
                }
            )
            raw_edges.append((file_node_id, fn_id, "contains", "EXTRACTED"))
            _collect_calls(top, fn_id)
            _check_route_decorators(top, top.name, start)

    # Django urls.py path(...) extraction
    for m in re.finditer(r"\b(?:path|re_path)\(\s*['\"]([^'\"]*)['\"]\s*,\s*([a-zA-Z0-9_\.]+)", text):
        line_no = text[: m.start()].count("\n") + 1
        endpoints.append(
            {
                "method": "ROUTE",
                "path": m.group(1) or "/",
                "handler": f"{rel_path}::{m.group(2)}",
                "line": line_no,
            }
        )

    return symbols, raw_edges, endpoints


def _extract_generic_symbols(
    rel_path: str,
    language: str,
    text: str,
) -> Tuple[List[Dict[str, Any]], List[Tuple[str, str, str, str]], List[Dict[str, Any]]]:
    """Deterministic multi-language symbol & route extractor for JS/TS/Java/Go/C#/PHP/SQL."""
    symbols: List[Dict[str, Any]] = []
    raw_edges: List[Tuple[str, str, str, str]] = []
    endpoints: List[Dict[str, Any]] = []
    lines = text.splitlines()
    file_node_id = f"file:{rel_path}"

    def_patterns = [
        ("class", re.compile(r"^\s*(?:export\s+)?(?:public\s+|private\s+|abstract\s+)?(?:class|interface|struct|enum)\s+([A-Za-z_][A-Za-z0-9_]*)")),
        ("function", re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function|def|func|fn)\s+([A-Za-z_][A-Za-z0-9_]*)")),
        ("function", re.compile(r"^\s*(?:export\s+)?(?:const|let)\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*=>")),
    ]
    if language == "sql":
        def_patterns = [
            ("db_table", re.compile(r"^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z0-9_.\"]+)", re.IGNORECASE)),
        ]

    matches: List[Tuple[int, str, str]] = []
    for idx, line in enumerate(lines, start=1):
        for kind, pat in def_patterns:
            m = pat.match(line)
            if m:
                matches.append((idx, kind, m.group(1).strip('"')))
                break

    for pos, (start, kind, name) in enumerate(matches):
        next_start = matches[pos + 1][0] - 1 if pos + 1 < len(matches) else len(lines)
        end = min(next_start, start + 120)
        body = "\n".join(lines[start - 1 : end])
        sym_id = f"sym:{rel_path}::{name}"
        symbols.append(
            {
                "node_id": sym_id,
                "node_kind": kind,
                "name": name,
                "qualified_name": f"{rel_path}::{name}",
                "source_path": rel_path,
                "line_start": start,
                "line_end": end,
                "content": body,
                "body_sha256": _sha256(body),
            }
        )
        raw_edges.append((file_node_id, sym_id, "contains", "EXTRACTED"))

    # Express / Fastify / NestJS / Gin route heuristics
    for m in re.finditer(r"\.(get|post|put|patch|delete)\(\s*['\"]([^'\"]+)['\"]", text, re.IGNORECASE):
        line_no = text[: m.start()].count("\n") + 1
        endpoints.append(
            {
                "method": m.group(1).upper(),
                "path": m.group(2),
                "handler": rel_path,
                "line": line_no,
            }
        )

    return symbols, raw_edges, endpoints


def _handler_file(value: Dict[str, Any], php_classes: Dict[str, Any], node_map: Dict[str, Dict[str, Any]]) -> Optional[str]:
    """The repository file behind an endpoint fact (controller class, `path::function`, or a path), when it can be told."""
    if not isinstance(value, dict):
        return None
    if value.get("file") and f"file:{value['file']}" in node_map:
        return value["file"]
    handler = str(value.get("handler") or value.get("controller") or value.get("view") or "")
    if "::" in handler and handler.split("::")[0] in php_classes:
        return php_classes[handler.split("::")[0]].path
    m = re.match(r"([\w./\-]+\.(?:py|ts|tsx|js|jsx|php))", handler)
    return m.group(1) if m and f"file:{m.group(1)}" in node_map else None


def _phase5_signals(
    result: "CodeAnalysisResult", node_map: Dict[str, Dict[str, Any]], repo_dir: Path, project_id: str, snapshot_id: int, source_id: str,
    commit_sha: str, parser_version: str, composer_report: Any, wiring: Any, php_classes: Dict[str, Any],
) -> None:
    """Phase 5C signals that need the finished graph (hotspots, API contracts, test environment) and the 5E composer facts."""
    from src.ingestion import api_contract_extractor, git_ingestor, test_environment
    from src.ingestion.ui_selector_extractor import norm_path

    def tag(facts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [{**f, "project_id": project_id, "snapshot_id": snapshot_id} for f in facts]

    try:
        if composer_report is not None:
            result.facts.extend(tag(composer_analyzer.build_composer_facts(wiring, composer_report, commit_sha)))
    except Exception as exc:
        result.warnings.append(f"composer facts failed: {type(exc).__name__}: {exc}")
    try:
        mined = git_ingestor.mine_bugfix_hotspots(repo_dir)
        result.facts.extend(tag(git_ingestor.hotspot_facts(mined, commit_sha)))
        for h in mined["hotspots"]:
            node = node_map.get(f"file:{h['path']}")
            if node is not None:
                node["properties"].update({"risk_score": h["risk_score"], "fix_commits": h["fix_commits"], "churn_commits": h["commits"], "risk_basis": h["basis"]})
        if mined["meta"].get("reason"):
            result.warnings.append(f"bug-fix hotspots: {mined['meta']['reason']}")
    except Exception as exc:
        result.warnings.append(f"hotspot mining failed: {type(exc).__name__}: {exc}")
    try:
        contracts = api_contract_extractor.extract_contracts(repo_dir, commit_sha, project_id, snapshot_id, source_id, parser_version)
        result.facts.extend(tag(contracts["facts"]))
        result.units.extend(contracts["units"])
        endpoints: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for f in result.facts:
            if f.get("fact_type") == "endpoint":
                endpoints[norm_path((f.get("subject_key") or "").partition(" ")[2])].append(f)
        for f in contracts["facts"]:
            v = f["object_value"]
            if f["fact_type"] == "api_status_codes":
                node = node_map.get(f"file:{v['file']}")
                if node is not None:
                    node["properties"]["status_codes"] = {c: rows[0]["line"] for c, rows in v["codes"].items()}
            elif f["fact_type"] == "api_contract" and v.get("kind") in {"openapi", "postman"}:
                for ep in endpoints.get(norm_path(v["path"]), [])[:2]:
                    target = _handler_file(ep.get("object_value"), php_classes, node_map)
                    node = node_map.get(f"file:{target}") if target else None
                    if node is not None:
                        lst = node["properties"].setdefault("api_contracts", [])
                        if len(lst) < 6:
                            lst.append({"method": v["method"], "path": v["path"], "status_codes": v["status_codes"],
                                        "required_fields": [k for k, c in v["request_body"]["fields"].items() if c.get("required")], "evidence": f["evidence_span"]})
        for note in contracts["notes"][:10]:
            result.warnings.append(f"api contracts: {note}")
    except Exception as exc:
        result.warnings.append(f"api contract extraction failed: {type(exc).__name__}: {exc}")
    try:
        result.facts.extend(tag(test_environment.extract_test_environment(repo_dir, commit_sha)))
    except Exception as exc:
        result.warnings.append(f"test environment extraction failed: {type(exc).__name__}: {exc}")


def analyze_repository(
    project_id: str,
    snapshot_id: int,
    source_id: str,
    repo_dir: Path,
    commit_sha: str,
) -> CodeAnalysisResult:
    """
    Deterministic zero-LLM repository analyzer.

    Python is parsed with `ast`, PHP with tree-sitter (fully qualified names, methods, inheritance,
    constructor-injected calls) when `tree-sitter-php` is installed, and other languages with a
    line-regex symbol finder. Framework wiring (Magento 2 today) is added on top and merged into
    the same graph. Graphify's `graph.json` is not loaded: the label used to say it was, and it was not.
    """
    use_tree_sitter = php_analyzer.available()
    parser_version = "builtin-ast:1.1" + ("+tree-sitter-php" if use_tree_sitter else "")
    result = CodeAnalysisResult(parser_version=parser_version)
    result.frameworks = detect_frameworks(repo_dir)
    magento = is_magento(result.frameworks)
    if not use_tree_sitter:
        result.warnings.append(
            "tree-sitter-php is not installed: PHP is parsed with a line regex that finds class and "
            "interface declarations only (no methods, namespaces, inheritance or calls); Magento wiring needs it."
        )

    # Phase 5E: classify composer packages and pick the paid / free vendor plugin files that deep indexing keeps
    composer_report = None
    try:
        composer_report = composer_analyzer.analyze_composer(repo_dir, deep_index=magento)
    except Exception as exc:  # a malformed manifest must never stop the ingest
        result.warnings.append(f"composer analysis failed: {type(exc).__name__}: {exc}")
    vendor_allow: Set[str] = set(composer_report.selected_files) if composer_report is not None and magento else set()

    symbol_by_name: Dict[str, List[str]] = defaultdict(list)
    raw_edges: List[Tuple[str, str, str, str]] = []
    php_edges: List[Dict[str, Any]] = []  # already-resolved edges from the PHP parser (node ids)
    php_files: Dict[str, php_analyzer.PhpFile] = {}
    php_classes: Dict[str, php_analyzer.PhpClass] = {}
    node_map: Dict[str, Dict[str, Any]] = {}
    all_endpoints: List[Dict[str, Any]] = []

    for abs_path in sorted(repo_dir.rglob("*")):
        if not abs_path.is_file():
            continue
        rel_posix = abs_path.relative_to(repo_dir).as_posix()
        ext = abs_path.suffix.lower()
        if ext not in CODE_EXTENSIONS:
            continue

        quarantined, reason = should_quarantine_file(rel_posix, abs_path, allow_dirs=_VENDOR_OK if rel_posix in vendor_allow else frozenset())
        if quarantined:
            result.quarantined_files.append((rel_posix, reason))
            continue

        text = abs_path.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        lang = CODE_EXTENSIONS[ext]
        result.parsed_file_count += 1

        file_node_id = f"file:{rel_posix}"
        top_dir = rel_posix.split("/")[0] if "/" in rel_posix else "root"
        file_hash = _sha256(text)
        node_map[file_node_id] = {
            "project_id": project_id,
            "snapshot_id": snapshot_id,
            "node_id": file_node_id,
            "node_kind": "file",
            "name": abs_path.name,
            "community_id": top_dir,
            "source_path": rel_posix,
            "line_start": 1,
            "line_end": len(lines),
            "commit_sha": commit_sha,
            "body_sha256": file_hash,
            "callers_sha256": "",
            "properties": {"language": lang},
        }

        if lang == "python":
            syms, edges, eps = _extract_python_symbols(rel_posix, text, commit_sha)
        elif lang == "php" and use_tree_sitter:
            parsed_php = php_analyzer.parse_php(text, rel_posix)
            syms, edges, eps = [], [], []
            if parsed_php is not None:
                if parsed_php.has_errors:
                    result.warnings.append(f"PHP syntax errors in {rel_posix}; symbols from the valid parts were kept")
                php_files[rel_posix] = parsed_php
                for cls in parsed_php.classes:
                    if cls.fqcn in php_classes:
                        result.warnings.append(f"{cls.fqcn} is defined more than once ({php_classes[cls.fqcn].path} and {rel_posix}); the first is kept")
                    else:
                        php_classes[cls.fqcn] = cls
                syms, php_file_edges = php_analyzer.to_graph(parsed_php)
                for pe in php_file_edges:
                    pe["path"] = rel_posix
                php_edges.extend(php_file_edges)
        elif lang in {"phtml", "xml", "less", "html", "graphql", "liquid", "vue", "prisma"}:
            syms, edges, eps = [], [], []  # indexed as chunks; framework extractors read them separately
        else:
            syms, edges, eps = _extract_generic_symbols(rel_posix, lang, text)

        all_endpoints.extend(eps)
        raw_edges.extend(edges)

        if not syms:
            # Store file-level chunks (cAST fallback for markdown/yaml/small script files)
            chunk_size = 120
            for start_idx in range(0, max(1, len(lines)), chunk_size):
                end_idx = min(len(lines), start_idx + chunk_size)
                chunk_text = "\n".join(lines[start_idx:end_idx])
                if not chunk_text.strip():
                    continue
                uid = f"u_{_sha256(f'{source_id}:{rel_posix}:{start_idx + 1}')[:20]}"
                prefix = f"File: {rel_posix} (lang: {lang}, lines {start_idx + 1}-{end_idx})"
                result.units.append(
                    {
                        "unit_id": uid,
                        "project_id": project_id,
                        "snapshot_id": snapshot_id,
                        "source_id": source_id,
                        "unit_type": "code_file",
                        "parent_unit_id": None,
                        "symbol_or_path": rel_posix,
                        "heading_path": top_dir,
                        "content": chunk_text,
                        "context_prefix": prefix,
                        "indexed_text": f"{prefix}\n{chunk_text}",
                        "content_sha256": _sha256(chunk_text),
                        "commit_sha": commit_sha,
                        "line_start": start_idx + 1,
                        "line_end": end_idx,
                        "parser_version": parser_version,
                        "is_generated": False,
                        "trust_tier": "raw_authoritative",
                        "metadata": {"language": lang, "module": top_dir},
                    }
                )
        else:
            for sym in syms:
                nid = sym["node_id"]
                if nid in node_map:
                    continue  # duplicate definition elsewhere in the repository: keep the first
                symbol_by_name[sym["name"]].append(nid)
                short_name = sym["name"].split(".")[-1]
                if short_name != sym["name"]:
                    symbol_by_name[short_name].append(nid)

                node_map[nid] = {
                    "project_id": project_id,
                    "snapshot_id": snapshot_id,
                    "node_id": nid,
                    "node_kind": sym["node_kind"],
                    "name": sym["name"],
                    "community_id": top_dir,
                    "source_path": rel_posix,
                    "line_start": sym["line_start"],
                    "line_end": sym["line_end"],
                    "commit_sha": commit_sha,
                    "body_sha256": sym["body_sha256"],
                    "callers_sha256": "",
                    "properties": {"language": lang, "qualified_name": sym["qualified_name"], **sym.get("properties", {})},
                }

                uid = f"u_{_sha256(f'{source_id}:{nid}')[:20]}"
                prefix = (
                    f"Code {sym['node_kind']} {sym['qualified_name']} "
                    f"(module: {top_dir}, lines {sym['line_start']}-{sym['line_end']})"
                )
                result.units.append(
                    {
                        "unit_id": uid,
                        "project_id": project_id,
                        "snapshot_id": snapshot_id,
                        "source_id": source_id,
                        "unit_type": "code_symbol",
                        "parent_unit_id": file_node_id,
                        "symbol_or_path": sym["qualified_name"],
                        "heading_path": top_dir,
                        "content": sym["content"][:12000],
                        "context_prefix": prefix,
                        "indexed_text": f"{prefix}\n{sym['content'][:12000]}",
                        "content_sha256": sym["body_sha256"],
                        "commit_sha": commit_sha,
                        "line_start": sym["line_start"],
                        "line_end": sym["line_end"],
                        "parser_version": parser_version,
                        "is_generated": False,
                        "trust_tier": "raw_authoritative",
                        "metadata": {
                            "language": lang,
                            "module": top_dir,
                            "symbol_kind": sym["node_kind"],
                            "graph_node_id": nid,
                        },
                    }
                )

    # Resolve edges and compute RepoAgent callers_sha256
    def _is_external(nid: str) -> bool:
        return node_map[nid]["node_kind"].startswith("php_external") if nid in node_map else False

    nx_graph = nx.Graph()
    callers_by_node: Dict[str, Set[str]] = defaultdict(set)
    dedup_edges: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    dropped_edges = 0

    def _stub(nid: str, kind: str, name: str) -> None:
        node_map[nid] = {
            "project_id": project_id, "snapshot_id": snapshot_id, "node_id": nid, "node_kind": kind, "name": name,
            "community_id": "external", "source_path": None, "line_start": None, "line_end": None,
            "commit_sha": commit_sha, "body_sha256": "", "callers_sha256": "", "properties": {"external": True},
        }

    def _ensure_php_node(nid: str) -> bool:
        """True when `nid` exists or could be created as an external stub; False when the edge must be dropped."""
        if nid in node_map:
            return True
        if not nid.startswith("php:"):
            return False
        body = nid[4:]
        if "::" in body:
            cls, method = body.split("::", 1)
            class_id = f"php:{cls}"
            if class_id in node_map and not _is_external(class_id):
                return False  # a repository class that does not declare this method (it is inherited or magic)
            if class_id not in node_map:
                _stub(class_id, "php_external", cls)
            _stub(nid, "php_external_method", body)
            return True
        _stub(nid, "php_external", body)
        return True

    def _add_edge(src: str, dst: str, kind: str, provenance: str, path: Optional[str], line: Optional[int],
                  scope: str = "global", props: Optional[Dict[str, Any]] = None, confidence: Optional[float] = None) -> None:
        nonlocal dropped_edges
        if src == dst:
            return
        if not (_ensure_php_node(src) and _ensure_php_node(dst)):
            dropped_edges += 1
            return
        key = (src, dst, kind, scope)
        if key in dedup_edges:
            return
        if confidence is None:
            confidence = 1.0 if provenance in {"EXTRACTED", "ORACLE_CONFIRMED", "HUMAN_VERIFIED"} else (0.75 if provenance == "INFERRED" else 0.4)
        dedup_edges[key] = {
            "project_id": project_id,
            "snapshot_id": snapshot_id,
            "src_node_id": src,
            "dst_node_id": dst,
            "edge_kind": kind,
            "scope": scope,
            "provenance_tag": provenance,
            "confidence": confidence,
            "evidence_span": f"{path or node_map[src].get('source_path') or 'unknown'}:{line or 1}@{commit_sha[:10]}",
            "properties": props or {},
        }
        if not _is_external(src) and not _is_external(dst):
            nx_graph.add_edge(src, dst)
        callers_by_node[dst].add(src)

    for pe in php_edges:
        _add_edge(pe["src"], pe["dst"], pe["kind"], pe["provenance"], pe.get("path"), pe.get("line"), props=pe.get("props"))

    wiring = None
    if magento and use_tree_sitter:
        from src.ingestion.magento_wiring import extract_magento_wiring

        wiring = extract_magento_wiring(repo_dir, commit_sha, php_classes, php_files, vendor_files=sorted(vendor_allow))
        if composer_report is not None:
            composer_analyzer.annotate_wiring(wiring, composer_report)
        for nid, wn in wiring.nodes.items():
            if nid in node_map:
                continue
            node_map[nid] = {
                "project_id": project_id, "snapshot_id": snapshot_id, "node_id": nid, "node_kind": wn["node_kind"],
                "name": wn["name"], "community_id": None, "source_path": wn.get("source_path"),
                "line_start": wn.get("line_start"), "line_end": wn.get("line_end"), "commit_sha": commit_sha,
                "body_sha256": _sha256(nid + json.dumps(wn["properties"], sort_keys=True, default=str)),
                "callers_sha256": "", "properties": {"framework": "magento2", **wn["properties"]},
            }
        for e in wiring.edges.values():
            _add_edge(e["src"], e["dst"], e["kind"], e["provenance"], e.get("path"), e.get("line"), scope=e["scope"], props=e["props"])
        _apply_annotations(node_map, wiring.annotations)
        result.facts.extend({**f, "project_id": project_id, "snapshot_id": snapshot_id} for f in wiring.facts)
        result.wiring_notes = list(wiring.notes)

    # Multi-framework wiring (Django, FastAPI, Laravel, Symfony, WordPress, Shopify, Shopware 6, JS/TS)
    from src.ingestion.framework_wiring import SUPPORTED_WIRING_FRAMEWORKS, extract_framework_wiring

    other_frameworks = [f for f in result.frameworks if f.framework in SUPPORTED_WIRING_FRAMEWORKS]
    if other_frameworks:
        fw = extract_framework_wiring(repo_dir, commit_sha, other_frameworks, php_classes, php_files, set(node_map))
        names = ",".join(sorted({f.framework for f in other_frameworks}))
        for nid, wn in fw.nodes.items():
            if nid in node_map:
                continue
            node_map[nid] = {
                "project_id": project_id, "snapshot_id": snapshot_id, "node_id": nid, "node_kind": wn["node_kind"],
                "name": wn["name"], "community_id": None, "source_path": wn.get("source_path"),
                "line_start": wn.get("line_start"), "line_end": wn.get("line_end"), "commit_sha": commit_sha,
                "body_sha256": _sha256(nid + json.dumps(wn["properties"], sort_keys=True, default=str)),
                "callers_sha256": "", "properties": {"framework": names, **wn["properties"]},
            }
        for e in fw.edges.values():
            _add_edge(e["src"], e["dst"], e["kind"], e["provenance"], e.get("path"), e.get("line"), scope=e["scope"], props=e["props"])
        _apply_annotations(node_map, fw.annotations)
        result.facts.extend({**f, "project_id": project_id, "snapshot_id": snapshot_id} for f in fw.facts)
        result.wiring_notes = list(result.wiring_notes) + list(fw.notes)

    # Phase 5C: schema, validation rules and state machines also for repositories without a recognised framework
    if wiring is None and not other_frameworks:
        try:
            from src.ingestion.schema_extractor import extract_schema
            from src.ingestion.wiring_common import WiringContext

            gctx = WiringContext(repo_dir, commit_sha, php_classes, php_files, [])
            gctx.scan_files()
            extract_schema(gctx, set())
            for nid, wn in gctx.nodes.items():
                if nid not in node_map:
                    node_map[nid] = {
                        "project_id": project_id, "snapshot_id": snapshot_id, "node_id": nid, "node_kind": wn["node_kind"], "name": wn["name"], "community_id": None,
                        "source_path": wn.get("source_path"), "line_start": wn.get("line_start"), "line_end": wn.get("line_end"), "commit_sha": commit_sha,
                        "body_sha256": _sha256(nid + json.dumps(wn["properties"], sort_keys=True, default=str)), "callers_sha256": "", "properties": dict(wn["properties"]),
                    }
            for e in gctx.edges.values():
                _add_edge(e["src"], e["dst"], e["kind"], e["provenance"], e.get("path"), e.get("line"), scope=e["scope"], props=e["props"])
            result.facts.extend({**f, "project_id": project_id, "snapshot_id": snapshot_id} for f in gctx.facts)
            result.wiring_notes = list(result.wiring_notes) + list(gctx.notes)
        except Exception as exc:
            result.warnings.append(f"schema extraction failed: {type(exc).__name__}: {exc}")

    for nid in node_map:
        if not _is_external(nid):
            nx_graph.add_node(nid)

    for src_id, target_ref, edge_kind, provenance in raw_edges:
        if src_id not in node_map:
            continue
        targets: List[str] = []
        if target_ref in node_map:
            targets = [target_ref]
        elif target_ref in symbol_by_name:
            # Avoid ambiguous high-frequency names (>5 definitions, Aider heuristic)
            cands = symbol_by_name[target_ref]
            if len(cands) <= 5:
                targets = cands
            else:
                continue
        else:
            continue

        for dst_id in targets:
            if dst_id == src_id:
                continue
            src_node = node_map[src_id]
            _add_edge(
                src_id, dst_id, edge_kind,
                provenance if len(targets) == 1 else "AMBIGUOUS",
                src_node["source_path"], src_node["line_start"],
                confidence=1.0 if provenance == "EXTRACTED" else (0.75 if len(targets) == 1 else 0.4),
            )

    if dropped_edges:
        result.warnings.append(f"{dropped_edges} edges were dropped because an endpoint is not in the graph (file not indexed, or method not declared in the repository)")

    # Magento projects: one community per module, which is how Magento code is organised.
    # Other projects: Louvain clustering over the symbol graph, labelled by the dominant directory.
    module_roots = sorted(((m.root, m.name) for m in wiring.modules.values()), key=lambda x: -len(x[0])) if wiring else []
    if module_roots:
        for nid, nd in node_map.items():
            if _is_external(nid):
                nd["community_id"] = "external"
                continue
            path = nd.get("source_path") or ""
            owner = next((name for root_dir, name in module_roots if root_dir == "." or path == root_dir or path.startswith(root_dir + "/")), None)
            nd["community_id"] = owner or ("framework" if not path else (path.split("/")[0] if "/" in path else "root"))
        by_module: Dict[str, List[str]] = defaultdict(list)
        for nid, nd in node_map.items():
            by_module[nd["community_id"]].append(nid)
        result.communities = {k: sorted(v) for k, v in by_module.items()}
    elif nx_graph.number_of_edges() > 0:
        try:
            comms = list(nx.community.louvain_communities(nx_graph, seed=42))
            for idx, members in enumerate(sorted(comms, key=len, reverse=True)):
                # Label community by most common top-level directory
                dirs = [
                    ((node_map[m].get("source_path") or "root").split("/")[0])
                    for m in members
                    if m in node_map
                ]
                dominant_dir = max(set(dirs), key=dirs.count) if dirs else f"mod_{idx + 1}"
                comm_slug = f"{dominant_dir}" if dominant_dir not in result.communities else f"{dominant_dir}_{idx + 1}"
                result.communities[comm_slug] = sorted(members)
                for m in members:
                    if m in node_map:
                        node_map[m]["community_id"] = comm_slug
        except Exception:
            pass

    if not result.communities:
        by_dir: Dict[str, List[str]] = defaultdict(list)
        for nid, nd in node_map.items():
            if nd["community_id"] is None:
                nd["community_id"] = "external" if _is_external(nid) else "root"
            by_dir[nd["community_id"]].append(nid)
        result.communities = dict(by_dir)

    # Attach callers_sha256 (RepoAgent change detection rule)
    for nid, nd in node_map.items():
        caller_sig = "|".join(sorted(callers_by_node.get(nid, set())))
        nd["callers_sha256"] = _sha256(caller_sig)

    result.nodes = list(node_map.values())
    result.edges = list(dedup_edges.values())

    result.facts.extend(framework_facts(result.frameworks, project_id, snapshot_id, commit_sha))
    _phase5_signals(result, node_map, repo_dir, project_id, snapshot_id, source_id, commit_sha, parser_version, composer_report, wiring, php_classes)

    # Emit extracted API endpoint facts for query_facts
    for ep in all_endpoints:
        ep_sig = f"{ep['method']}:{ep['path']}:{ep['handler']}"
        fid = f"fact_ep_{_sha256(ep_sig)[:18]}"
        result.facts.append(
            {
                "fact_id": fid,
                "project_id": project_id,
                "snapshot_id": snapshot_id,
                "fact_type": "endpoint",
                "subject_key": f"{ep['method']} {ep['path']}",
                "predicate": "handled_by",
                "object_value": ep,
                "evidence_unit_id": None,
                "evidence_span": f"{ep['handler']}:{ep['line']}@{commit_sha[:10]}",
                "confidence_tag": "EXTRACTED",
                "scope": "repo",
            }
        )

    return result
