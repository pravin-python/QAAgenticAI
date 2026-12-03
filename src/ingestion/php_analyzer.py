from __future__ import annotations

"""
PHP structure extraction with tree-sitter (grammar `php`, which also parses .phtml files).

Produces fully qualified class names (FQCN), methods with their modifiers, inheritance,
constructor-injected types, calls made through typed properties, `new` expressions and literal
event dispatches. Framework wiring (for example Magento di.xml) refers to classes by FQCN, so
this identity is what the wiring edges attach to.

If tree-sitter is not installed `parse_php` returns None and the caller falls back to the
line-regex parser, which only finds `class` and `interface` lines.
"""

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Tuple

try:  # optional dependency
    import tree_sitter_php as _tsp
    from tree_sitter import Language, Parser

    _LANGUAGE = Language(_tsp.language_php())
except Exception:  # pragma: no cover - exercised only when the package is missing
    _tsp = None
    _LANGUAGE = None
    Parser = None  # type: ignore[assignment]

_PARSER: Optional[Any] = None

BUILTIN_TYPES = {
    "self", "static", "parent", "int", "integer", "float", "double", "string", "bool", "boolean", "array",
    "callable", "iterable", "mixed", "object", "void", "null", "never", "false", "true", "resource",
}
CLASS_KINDS = {
    "class_declaration": "class",
    "interface_declaration": "interface",
    "trait_declaration": "trait",
    "enum_declaration": "enum",
}


def available() -> bool:
    return _LANGUAGE is not None


def _parser() -> Any:
    global _PARSER
    if _PARSER is None:
        _PARSER = Parser(_LANGUAGE)
    return _PARSER


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


# ----------------------------------------------------------------------
# Model
# ----------------------------------------------------------------------
@dataclass
class PhpCall:
    class_fqcn: str
    method: str
    line: int
    via: str  # property:<name> | self | parent | static | scope
    certain: bool = True


@dataclass
class PhpMethod:
    name: str
    visibility: str
    is_static: bool
    is_final: bool
    is_abstract: bool
    line_start: int
    line_end: int
    content: str
    calls: List[PhpCall] = field(default_factory=list)
    instantiates: List[Tuple[str, int]] = field(default_factory=list)
    dispatches: List[Tuple[str, int]] = field(default_factory=list)  # (literal event name, line)


@dataclass
class PhpClass:
    fqcn: str
    kind: str  # class | interface | trait | enum | function
    path: str
    line_start: int
    line_end: int
    header_end: int
    is_final: bool = False
    is_abstract: bool = False
    extends: List[str] = field(default_factory=list)
    implements: List[str] = field(default_factory=list)
    traits: List[str] = field(default_factory=list)
    methods: List[PhpMethod] = field(default_factory=list)
    ctor_params: List[Tuple[str, List[str], int]] = field(default_factory=list)  # (param, types, line)
    prop_types: Dict[str, List[str]] = field(default_factory=dict)
    event_prefix: Optional[str] = None
    event_object: Optional[str] = None
    admin_resource: Optional[str] = None
    content: str = ""

    def method(self, name: str) -> Optional[PhpMethod]:
        for m in self.methods:
            if m.name == name:
                return m
        return None


@dataclass
class PhpFile:
    path: str
    classes: List[PhpClass] = field(default_factory=list)
    has_errors: bool = False


# ----------------------------------------------------------------------
# Tree helpers
# ----------------------------------------------------------------------
def _text(node: Any) -> str:
    return node.text.decode("utf-8", errors="replace") if node is not None else ""


def _walk(node: Any) -> Iterator[Any]:
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.children))


def _line(node: Any) -> int:
    return node.start_point[0] + 1


def _end_line(node: Any) -> int:
    return node.end_point[0] + 1


def _resolve(name: str, namespace: str, uses: Dict[str, str]) -> Optional[str]:
    """Turn a name as written into an FQCN, using the file's namespace and `use` imports."""
    t = (name or "").strip()
    if not t:
        return None
    if t.startswith("\\"):
        return t[1:]
    if t.lower() in BUILTIN_TYPES:
        return None
    if t.lower().startswith("namespace\\"):
        t = t[len("namespace\\"):]
        return f"{namespace}\\{t}" if namespace else t
    first, _, rest = t.partition("\\")
    imported = uses.get(first.lower())
    if imported:
        return imported + (f"\\{rest}" if rest else "")
    return f"{namespace}\\{t}" if namespace else t


def _type_names(type_node: Any, namespace: str, uses: Dict[str, str]) -> List[str]:
    if type_node is None:
        return []
    names: List[str] = []
    for n in _walk(type_node):
        if n.type == "named_type":
            resolved = _resolve(_text(n), namespace, uses)
            if resolved:
                names.append(resolved)
    return names


def _string_literal(node: Any) -> Optional[str]:
    """Value of a plain string literal node, or None when it is dynamic (contains a variable)."""
    if node is None or node.type not in {"string", "encapsed_string"}:
        return None
    if any(c.type in {"variable_name", "member_access_expression"} for c in _walk(node) if c is not node):
        return None
    content = "".join(_text(c) for c in node.children if c.type in {"string_content", "string_value"})
    if not content and node.type == "string":
        raw = _text(node)
        return raw[1:-1] if len(raw) >= 2 else None
    return content


# ----------------------------------------------------------------------
# Parsing
# ----------------------------------------------------------------------
def _collect_uses(root: Any) -> Dict[str, str]:
    uses: Dict[str, str] = {}
    for node in root.children:
        if node.type != "namespace_use_declaration":
            continue
        prefix = ""
        for child in node.children:
            if child.type == "namespace_name":
                prefix = _text(child)
        group = next((c for c in node.children if c.type == "namespace_use_group"), None)
        clauses = [c for c in (group.children if group else node.children) if c.type == "namespace_use_clause"]
        for clause in clauses:
            if clause.child_by_field_name("type") is not None:  # use function / use const
                continue
            parts = [c for c in clause.children if c.type in {"name", "qualified_name"}]
            if not parts:
                continue
            target = _text(parts[0]).lstrip("\\")
            alias_node = clause.child_by_field_name("alias")
            alias = _text(alias_node) if alias_node is not None else target.rsplit("\\", 1)[-1]
            full = f"{prefix}\\{target}" if group is not None and prefix else target
            uses[alias.lower()] = full
    return uses


def _modifiers(method_node: Any) -> Tuple[str, bool, bool, bool]:
    visibility, static, final, abstract = "public", False, False, False
    for c in method_node.children:
        if c.type == "visibility_modifier":
            visibility = _text(c).strip()
        elif c.type == "static_modifier":
            static = True
        elif c.type == "final_modifier":
            final = True
        elif c.type == "abstract_modifier":
            abstract = True
    return visibility, static, final, abstract


def _param_types(params: Any, namespace: str, uses: Dict[str, str]) -> List[Tuple[str, List[str], int, bool]]:
    result: List[Tuple[str, List[str], int, bool]] = []
    if params is None:
        return result
    for p in params.children:
        if p.type not in {"simple_parameter", "property_promotion_parameter", "variadic_parameter"}:
            continue
        name_node = p.child_by_field_name("name")
        name = _text(name_node).lstrip("$")
        types = _type_names(p.child_by_field_name("type"), namespace, uses)
        result.append((name, types, _line(p), p.type == "property_promotion_parameter"))
    return result


def _method_body_facts(
    method: PhpMethod,
    body: Any,
    cls: PhpClass,
    namespace: str,
    uses: Dict[str, str],
) -> None:
    seen_calls = set()
    seen_new = set()
    for n in _walk(body):
        if n.type == "member_call_expression":
            name_node = n.child_by_field_name("name")
            obj = n.child_by_field_name("object")
            if name_node is None or obj is None:
                continue
            called = _text(name_node)
            if called == "dispatch":
                args = n.child_by_field_name("arguments")
                first = next((a for a in (args.children if args is not None else []) if a.type == "argument"), None)
                literal = _string_literal(first.children[0]) if first is not None and first.children else None
                if literal:
                    method.dispatches.append((literal, _line(n)))
            targets: List[Tuple[str, str, bool]] = []
            if obj.type == "variable_name" and _text(obj) == "$this":
                targets.append((cls.fqcn, "self", True))
            elif obj.type == "member_access_expression":
                inner = obj.child_by_field_name("object")
                prop = _text(obj.child_by_field_name("name"))
                if inner is not None and inner.type == "variable_name" and _text(inner) == "$this":
                    types = cls.prop_types.get(prop, [])
                    for t in types:
                        targets.append((t, f"property:{prop}", len(types) == 1))
            for fqcn, via, certain in targets:
                key = (fqcn, called)
                if key not in seen_calls:
                    seen_calls.add(key)
                    method.calls.append(PhpCall(fqcn, called, _line(n), via, certain))
        elif n.type == "scoped_call_expression":
            scope = n.child_by_field_name("scope")
            name_node = n.child_by_field_name("name")
            if scope is None or name_node is None:
                continue
            scope_text = _text(scope)
            called = _text(name_node)
            if scope_text in {"self", "static"}:
                target, via, certain = cls.fqcn, "self", True
            elif scope_text == "parent":
                target = cls.extends[0] if cls.extends else None
                via, certain = "parent", False
            else:
                target, via, certain = _resolve(scope_text, namespace, uses), "scope", True
            if target and (target, called) not in seen_calls:
                seen_calls.add((target, called))
                method.calls.append(PhpCall(target, called, _line(n), via, certain))
        elif n.type == "object_creation_expression":
            target_node = next((c for c in n.children if c.type in {"name", "qualified_name"}), None)
            if target_node is not None:
                target = _resolve(_text(target_node), namespace, uses)
                if target and target not in seen_new:
                    seen_new.add(target)
                    method.instantiates.append((target, _line(n)))


def _parse_class(
    node: Any,
    kind: str,
    path: str,
    namespace: str,
    uses: Dict[str, str],
    source_lines: List[str],
) -> Optional[PhpClass]:
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return None
    short = _text(name_node)
    fqcn = f"{namespace}\\{short}" if namespace else short
    body = node.child_by_field_name("body")
    cls = PhpClass(
        fqcn=fqcn,
        kind=kind,
        path=path,
        line_start=_line(node),
        line_end=_end_line(node),
        header_end=_end_line(node),
    )
    for c in node.children:
        if c.type == "final_modifier":
            cls.is_final = True
        elif c.type == "abstract_modifier":
            cls.is_abstract = True
        elif c.type == "base_clause":
            cls.extends += [r for r in (_resolve(_text(n), namespace, uses) for n in c.children if n.type in {"name", "qualified_name"}) if r]
        elif c.type == "class_interface_clause":
            cls.implements += [r for r in (_resolve(_text(n), namespace, uses) for n in c.children if n.type in {"name", "qualified_name"}) if r]
    if body is None:
        cls.content = "\n".join(source_lines[cls.line_start - 1 : cls.line_end])
        return cls

    method_nodes = []
    for member in body.children:
        if member.type == "use_declaration":
            for n in member.children:
                if n.type in {"name", "qualified_name"}:
                    resolved = _resolve(_text(n), namespace, uses)
                    if resolved:
                        cls.traits.append(resolved)
        elif member.type == "const_declaration":
            m = re.search(r"\bADMIN_RESOURCE\s*=\s*['\"]([^'\"]+)['\"]", _text(member))
            if m:
                cls.admin_resource = m.group(1)
        elif member.type == "property_declaration":
            text = _text(member)
            m = re.search(r"\$_eventPrefix\s*=\s*['\"]([^'\"]*)['\"]", text)
            if m:
                cls.event_prefix = m.group(1)
            m = re.search(r"\$_eventObject\s*=\s*['\"]([^'\"]*)['\"]", text)
            if m:
                cls.event_object = m.group(1)
            types = _type_names(member.child_by_field_name("type"), namespace, uses)
            if types:
                for n in _walk(member):
                    if n.type == "property_element":
                        var = next((c for c in n.children if c.type == "variable_name"), None)
                        if var is not None:
                            cls.prop_types[_text(var).lstrip("$")] = types
        elif member.type == "method_declaration":
            method_nodes.append(member)

    # constructor first: it fills prop_types used when scanning other methods
    ctor_node = next((m for m in method_nodes if _text(m.child_by_field_name("name")) == "__construct"), None)
    if ctor_node is not None:
        params = _param_types(ctor_node.child_by_field_name("parameters"), namespace, uses)
        types_by_param = {name: types for name, types, _line_no, _promoted in params}
        for name, types, line_no, promoted in params:
            cls.ctor_params.append((name, types, line_no))
            if promoted and types:
                cls.prop_types[name] = types
        ctor_body = ctor_node.child_by_field_name("body")
        if ctor_body is not None:
            for n in _walk(ctor_body):
                if n.type == "assignment_expression":
                    left, right = n.child_by_field_name("left"), n.child_by_field_name("right")
                    if (
                        left is not None
                        and right is not None
                        and left.type == "member_access_expression"
                        and right.type == "variable_name"
                    ):
                        inner = left.child_by_field_name("object")
                        if inner is not None and _text(inner) == "$this":
                            prop = _text(left.child_by_field_name("name"))
                            types = types_by_param.get(_text(right).lstrip("$"))
                            if types:
                                cls.prop_types.setdefault(prop, types)

    for m in method_nodes:
        name = _text(m.child_by_field_name("name"))
        visibility, static, final, abstract = _modifiers(m)
        method = PhpMethod(
            name=name,
            visibility=visibility,
            is_static=static,
            is_final=final,
            is_abstract=abstract or kind == "interface",
            line_start=_line(m),
            line_end=_end_line(m),
            content="\n".join(source_lines[_line(m) - 1 : _end_line(m)]),
        )
        body_node = m.child_by_field_name("body")
        if body_node is not None:
            _method_body_facts(method, body_node, cls, namespace, uses)
        cls.methods.append(method)

    cls.header_end = (cls.methods[0].line_start - 1) if cls.methods else cls.line_end
    cls.header_end = max(cls.header_end, cls.line_start)
    cls.content = "\n".join(source_lines[cls.line_start - 1 : cls.header_end])
    return cls


def parse_php(text: str, path: str) -> Optional[PhpFile]:
    """Parse one .php or .phtml file. Returns None when tree-sitter is not installed."""
    if not available():
        return None
    data = text.encode("utf-8", errors="replace")
    tree = _parser().parse(data)
    root = tree.root_node
    result = PhpFile(path=path, has_errors=bool(root.has_error))
    source_lines = text.splitlines()

    namespace = ""
    uses: Dict[str, str] = {}
    containers = [root]
    # a file can hold several `namespace X { ... }` blocks
    for child in root.children:
        if child.type == "namespace_definition":
            name = child.child_by_field_name("name")
            namespace = _text(name) if name is not None else ""
            body = child.child_by_field_name("body")
            if body is not None:
                containers.append(body)
    uses = _collect_uses(root)

    for container in containers:
        for node in container.children:
            kind = CLASS_KINDS.get(node.type)
            if kind:
                parsed = _parse_class(node, kind, path, namespace, uses, source_lines)
                if parsed:
                    result.classes.append(parsed)
            elif node.type == "function_definition":
                name_node = node.child_by_field_name("name")
                if name_node is None:
                    continue
                fqcn = f"{namespace}\\{_text(name_node)}" if namespace else _text(name_node)
                fn = PhpClass(
                    fqcn=fqcn,
                    kind="function",
                    path=path,
                    line_start=_line(node),
                    line_end=_end_line(node),
                    header_end=_end_line(node),
                    content="\n".join(source_lines[_line(node) - 1 : _end_line(node)]),
                )
                result.classes.append(fn)
    return result


# ----------------------------------------------------------------------
# Conversion to graph pieces
# ----------------------------------------------------------------------
KIND_TO_NODE = {
    "class": "php_class",
    "interface": "php_interface",
    "trait": "php_trait",
    "enum": "php_enum",
    "function": "php_function",
}


def class_node_id(fqcn: str) -> str:
    return f"php:{fqcn}"


def method_node_id(fqcn: str, method: str) -> str:
    return f"php:{fqcn}::{method}"


def to_graph(php_file: PhpFile) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    (symbols, edges) for one file. Symbols use the generic analyzer's dict shape; edges are dicts
    with src, dst, kind, provenance, line and props. `dst` may name a class that is not defined
    in the repository; the caller creates an external stub for it.
    """
    symbols: List[Dict[str, Any]] = []
    edges: List[Dict[str, Any]] = []
    rel = php_file.path

    for cls in php_file.classes:
        cid = class_node_id(cls.fqcn)
        symbols.append(
            {
                "node_id": cid,
                "node_kind": KIND_TO_NODE[cls.kind],
                "name": cls.fqcn,
                "qualified_name": f"{rel}::{cls.fqcn}",
                "line_start": cls.line_start,
                "line_end": cls.header_end,
                "content": cls.content,
                "body_sha256": _sha256(cls.content),
                "properties": {
                    "fqcn": cls.fqcn,
                    "final": cls.is_final,
                    "abstract": cls.is_abstract,
                    "event_prefix": cls.event_prefix,
                    "admin_resource": cls.admin_resource,
                    "class_line_end": cls.line_end,
                },
            }
        )
        edges.append({"src": f"file:{rel}", "dst": cid, "kind": "contains", "provenance": "EXTRACTED", "line": cls.line_start, "props": {}})
        for parent in cls.extends:
            edges.append({"src": cid, "dst": class_node_id(parent), "kind": "inherits", "provenance": "EXTRACTED", "line": cls.line_start, "props": {}})
        for iface in cls.implements:
            edges.append({"src": cid, "dst": class_node_id(iface), "kind": "implements", "provenance": "EXTRACTED", "line": cls.line_start, "props": {}})
        for trait in cls.traits:
            edges.append({"src": cid, "dst": class_node_id(trait), "kind": "uses_trait", "provenance": "EXTRACTED", "line": cls.line_start, "props": {}})
        for param, types, line_no in cls.ctor_params:
            for t in types:
                edges.append(
                    {"src": cid, "dst": class_node_id(t), "kind": "injects", "provenance": "EXTRACTED", "line": line_no, "props": {"parameter": param, "via": "constructor"}}
                )

        for m in cls.methods:
            mid = method_node_id(cls.fqcn, m.name)
            symbols.append(
                {
                    "node_id": mid,
                    "node_kind": "php_method",
                    "name": f"{cls.fqcn}::{m.name}",
                    "qualified_name": f"{rel}::{cls.fqcn}::{m.name}",
                    "line_start": m.line_start,
                    "line_end": m.line_end,
                    "content": m.content,
                    "body_sha256": _sha256(m.content),
                    "properties": {
                        "fqcn": cls.fqcn,
                        "method": m.name,
                        "visibility": m.visibility,
                        "static": m.is_static,
                        "final": m.is_final,
                        "abstract": m.is_abstract,
                    },
                }
            )
            edges.append({"src": cid, "dst": mid, "kind": "contains", "provenance": "EXTRACTED", "line": m.line_start, "props": {}})
            for call in m.calls:
                edges.append(
                    {
                        "src": mid,
                        "dst": method_node_id(call.class_fqcn, call.method),
                        "kind": "calls",
                        "provenance": "EXTRACTED" if call.certain else "INFERRED",
                        "line": call.line,
                        "props": {"via": call.via},
                    }
                )
            for target, line_no in m.instantiates:
                edges.append({"src": mid, "dst": class_node_id(target), "kind": "instantiates", "provenance": "EXTRACTED", "line": line_no, "props": {}})
    return symbols, edges


# ----------------------------------------------------------------------
# Templates (.phtml): method calls on template variables
# ----------------------------------------------------------------------
_VAR_DOC = re.compile(r"@var\s+(\\?[A-Za-z_][\w\\]*)\s+\$(\w+)")


def template_calls(text: str) -> Optional[Tuple[List[Tuple[str, str, int]], Dict[str, str]]]:
    """
    For a .phtml file: ([(variable, method, line)], {variable: FQCN from an @var docblock}).
    Only calls made directly on a variable (`$block->getFoo()`) are returned. None when
    tree-sitter is not installed.
    """
    if not available():
        return None
    data = text.encode("utf-8", errors="replace")
    root = _parser().parse(data).root_node
    calls: List[Tuple[str, str, int]] = []
    types: Dict[str, str] = {}
    seen = set()
    for n in _walk(root):
        if n.type == "member_call_expression":
            obj = n.child_by_field_name("object")
            name = n.child_by_field_name("name")
            if obj is not None and name is not None and obj.type == "variable_name":
                key = (_text(obj).lstrip("$"), _text(name))
                if key not in seen:
                    seen.add(key)
                    calls.append((key[0], key[1], _line(n)))
        elif n.type == "comment":
            for m in _VAR_DOC.finditer(_text(n)):
                types[m.group(2)] = m.group(1).lstrip("\\")
    return calls, types
