from __future__ import annotations

"""
Phase 5C, signals 2 and 3: validation rules, database schema and state machines (deterministic, no LLM).

Reads:
  * SQL `CREATE TABLE` (NOT NULL / UNIQUE / PRIMARY KEY / CHECK / FOREIGN KEY / DEFAULT / enum CHECKs),
    Laravel migrations (`Schema::create`), Django models (fields, `Meta.constraints`, `choices`), Alembic (`op.create_table`),
    Prisma (`schema.prisma`), Magento `db_schema.xml`;
  * validation rules: Laravel `FormRequest::rules()`, Django REST serializers / forms / model validators, Zod and Yup schemas;
  * state machines: declared transition tables (Python / PHP arrays), django-fsm `@transition`, `transitions.Machine`,
    spatie model-states `allowTransition`, XState `createMachine`, PHP `STATE_*` constants with `setState()` sites, and
    enum / choices / CHECK-IN columns (states without transitions).

Output: `db_table`, `validation_rule_set` and `state_machine` nodes (properties hold the details), `db_table`,
`validation_rules` and `state_machine` facts, and the wiki page `architecture/db_state_machines.md` (built by `render_db_state_machines`).
Illegal transitions are *undeclared* pairs of a declared transition table and are tagged INFERRED: the code does not forbid
them explicitly, and a test should confirm the system rejects them.
"""

import ast
import hashlib
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

from src.ingestion.wiring_common import WiringContext, elements, local, parse_xml

MAX_TABLES = 400
MAX_ILLEGAL = 60
STATE_COLUMN = re.compile(r"(^|_)(status|state|stage|phase|step)$", re.I)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _read(ctx: WiringContext, rel: str) -> str:
    try:
        return (ctx.repo_dir / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _fact(ctx: WiringContext, fact_type: str, subject: str, value: Dict[str, Any], rel: str, line: int, tag: str = "EXTRACTED") -> None:
    ctx.facts.append({
        "fact_id": "fact_qa_" + _sha(f"{fact_type}:{subject}:{rel}:{line}")[:18],
        "fact_type": fact_type, "subject_key": subject, "predicate": "defined_in", "object_value": value,
        "evidence_unit_id": None, "evidence_span": ctx.span(rel, line), "confidence_tag": tag, "scope": "repo",
    })


def _split_top(text: str) -> List[str]:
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


def _balanced(text: str, open_pos: int, open_ch: str = "(", close_ch: str = ")") -> int:
    depth, quote = 0, ""
    for i in range(open_pos, len(text)):
        c = text[i]
        if quote:
            if c == quote and text[i - 1] != "\\":
                quote = ""
            continue
        if c in "\"'`":
            quote = c
        elif c == open_ch:
            depth += 1
        elif c == close_ch:
            depth -= 1
            if depth == 0:
                return i
    return -1


def _col(name: str, typ: str = "", **kw: Any) -> Dict[str, Any]:
    c: Dict[str, Any] = {"name": name, "type": typ, "nullable": None, "unique": False, "primary": False, "default": None, "length": None,
                         "check": None, "references": None, "enum": None, "on_delete": None}
    c.update({k: v for k, v in kw.items() if v is not None})
    return c


class SchemaSink:
    """Collects tables, rule sets and state machines, then writes nodes and facts once per name (a later file adds, never erases)."""

    def __init__(self, ctx: WiringContext) -> None:
        self.ctx = ctx
        self.tables: Dict[str, Dict[str, Any]] = {}
        self.rule_sets: Dict[str, Dict[str, Any]] = {}
        self.machines: Dict[str, Dict[str, Any]] = {}

    def table(self, name: str, rel: str, line: int, source: str, columns: List[Dict[str, Any]], constraints: List[Dict[str, Any]], **extra: Any) -> None:
        key = name.lower()
        t = self.tables.setdefault(key, {"name": name, "path": rel, "line": line, "sources": [], "columns": [], "constraints": []})
        t["sources"] = sorted(set(t["sources"]) | {source})
        have = {c["name"] for c in t["columns"]}
        for c in columns:
            if c["name"] not in have:
                t["columns"].append(c)
                have.add(c["name"])
            else:  # an ALTER / later migration refines the column
                old = next(x for x in t["columns"] if x["name"] == c["name"])
                for k, v in c.items():
                    if v not in (None, False, "") and old.get(k) in (None, False, ""):
                        old[k] = v
        t["constraints"] += [c for c in constraints if c not in t["constraints"]]
        t.update({k: v for k, v in extra.items() if v})

    def rules(self, set_id: str, name: str, kind: str, rel: str, line: int, rules: Dict[str, List[str]], **extra: Any) -> None:
        if not rules:
            return
        self.rule_sets[set_id] = {"id": set_id, "name": name, "kind": kind, "path": rel, "line": line, "rules": rules, **extra}

    def machine(self, entity: str, field: str, rel: str, line: int, source: str, states: List[str], transitions: List[Tuple[str, str]],
                tag: str = "EXTRACTED", declared_table: bool = False, **extra: Any) -> None:
        states = list(dict.fromkeys(s for s in states if s))
        if len(states) < 2 and not transitions:
            return
        key = f"{entity}.{field}"
        m = self.machines.get(key)
        if m is None:
            self.machines[key] = {"entity": entity, "field": field, "path": rel, "line": line, "source": source, "states": states,
                                  "transitions": sorted(set(transitions)), "tag": tag, "declared_table": declared_table, **extra}
            return
        m["states"] = list(dict.fromkeys(m["states"] + states))
        m["transitions"] = sorted(set(m["transitions"]) | set(transitions))
        m["declared_table"] = m["declared_table"] or declared_table
        if transitions and tag == "EXTRACTED":
            m["tag"], m["source"], m["path"], m["line"] = "EXTRACTED", source, rel, line

    def flush(self) -> None:
        ctx = self.ctx
        for key, t in sorted(self.tables.items())[:MAX_TABLES]:
            nn = [c["name"] for c in t["columns"] if c["nullable"] is False]
            uq = [c["name"] for c in t["columns"] if c["unique"]]
            for con in t["constraints"]:
                if con.get("kind") == "unique":
                    uq += [x for x in (con.get("columns") or []) if x]
            fks = [{"column": c["name"], "references": c["references"]} for c in t["columns"] if c["references"]] + \
                  [{"column": c.get("columns"), "references": c.get("references")} for c in t["constraints"] if c.get("kind") == "foreign"]
            checks = [c["check"] for c in t["columns"] if c["check"]] + [c["expr"] for c in t["constraints"] if c.get("kind") == "check"]
            summary = {"table": t["name"], "sources": t["sources"], "column_count": len(t["columns"]), "not_null": nn, "unique": uq, "foreign_keys": fks,
                       "checks": checks, "columns": t["columns"][:80]}
            node_id = f"mg:table:{t['name']}" if "db_schema.xml" in t["sources"] else f"db:table:{t['name']}"
            ctx.node(node_id, "mg_db_table" if node_id.startswith("mg:") else "db_table", t["name"], t["path"], t["line"],
                     column_details=summary["columns"], not_null_columns=nn, unique_columns=uq, foreign_keys=fks, check_constraints=checks, schema_sources=t["sources"])
            _fact(ctx, "db_table", t["name"], summary, t["path"], t["line"])
            ctx.edge(node_id, f"file:{t['path']}", "defined_in", "global", "EXTRACTED", t["path"], t["line"], via="schema")
            for fk in fks:
                ref = (fk["references"] or "")
                target = ref.split(".")[0].split("(")[0].strip().strip('`"')
                if target:
                    tid = f"mg:table:{target}" if f"mg:table:{target}" in ctx.nodes else f"db:table:{target}"
                    ctx.node(tid, "mg_db_table" if tid.startswith("mg:") else "db_table", target)
                    ctx.edge(node_id, tid, "references", "global", "EXTRACTED", t["path"], t["line"], column=fk["column"], via="schema constraint")
        for sid, rs in sorted(self.rule_sets.items()):
            ctx.node(sid, "validation_rule_set", rs["name"], rs["path"], rs["line"], rule_kind=rs["kind"], rules=rs["rules"], model=rs.get("model"), selector_source="schema")
            _fact(ctx, "validation_rules", rs["name"], {"kind": rs["kind"], "rules": rs["rules"], "model": rs.get("model")}, rs["path"], rs["line"])
            ctx.edge(sid, f"file:{rs['path']}", "defined_in", "global", "EXTRACTED", rs["path"], rs["line"], via="validation rules")
            model = rs.get("model")
            if model:
                for nid in (f"db:table:{model}", f"mg:table:{model}", f"sym:{rs['path']}::{model}"):
                    if nid in ctx.nodes or nid.startswith("sym:"):
                        ctx.edge(sid, nid, "validates", "global", "EXTRACTED", rs["path"], rs["line"], via="Meta.model")
                        break
        self._link_states_to_columns()
        for key, m in sorted(self.machines.items()):
            illegal = illegal_transitions(m) if m["declared_table"] else []
            sid = f"sm:{key}"
            ctx.node(sid, "state_machine", key, m["path"], m["line"], states=m["states"], transitions=[list(t) for t in m["transitions"]],
                     illegal_transitions=[list(t) for t in illegal[:MAX_ILLEGAL]], machine_source=m["source"], declared_table=m["declared_table"],
                     db_column=m.get("db_column"))
            _fact(ctx, "state_machine", key, {"entity": m["entity"], "field": m["field"], "states": m["states"],
                                              "transitions": [list(t) for t in m["transitions"]], "illegal": [list(t) for t in illegal[:MAX_ILLEGAL]],
                                              "source": m["source"], "declared_table": m["declared_table"]}, m["path"], m["line"], m["tag"])
            ctx.edge(sid, f"file:{m['path']}", "defined_in", "global", m["tag"], m["path"], m["line"], via=m["source"])
            if m.get("table_node") and m["table_node"] in ctx.nodes:
                ctx.edge(m["table_node"], sid, "has_state_machine", "global", m["tag"], m["path"], m["line"], field=m["field"])

    def _link_states_to_columns(self) -> None:
        for m in self.machines.values():
            for key, t in self.tables.items():
                if key == m["entity"].lower() or key.endswith("_" + m["entity"].lower()):
                    for c in t["columns"]:
                        if c["name"] == m["field"]:
                            m["db_column"] = f"{t['name']}.{c['name']}"
                            m["table_node"] = f"mg:table:{t['name']}" if "db_schema.xml" in t["sources"] else f"db:table:{t['name']}"
                            break


def illegal_transitions(machine: Dict[str, Any]) -> List[Tuple[str, str]]:
    """Ordered pairs of states that a *declared* transition table does not allow (candidates for negative tests)."""
    allowed = set(machine["transitions"])
    states = machine["states"]
    return [(a, b) for a in states for b in states if a != b and (a, b) not in allowed]


# ----------------------------------------------------------------------
# SQL
# ----------------------------------------------------------------------
CREATE_TABLE = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([`\"\[\]\w.]+)\s*\(", re.I)
ALTER_ADD = re.compile(r"ALTER\s+TABLE\s+([`\"\w.]+)\s+ADD\s+(?:COLUMN\s+)?([`\"\w]+)\s+([^;]+);", re.I)


def parse_sql_column(definition: str) -> Optional[Dict[str, Any]]:
    d = definition.strip()
    if re.match(r"(?:CONSTRAINT|PRIMARY|UNIQUE|FOREIGN|CHECK|KEY|INDEX|FULLTEXT)\b", d, re.I):
        return None
    m = re.match(r"([`\"\[]?[\w]+[`\"\]]?)\s+([\w]+(?:\([^)]*\))?(?:\s+unsigned)?)(.*)$", d, re.I | re.S)
    if not m:
        return None
    name, typ, rest = m.group(1).strip('`"[]'), m.group(2), m.group(3)
    low = rest.lower()
    length = re.search(r"\((\d+)(?:\s*,\s*\d+)?\)", typ)
    c = _col(name, typ.lower(), nullable=False if "not null" in low or "primary key" in low else (True if re.search(r"\bnull\b", low) else None),
             unique=bool(re.search(r"\bunique\b", low)), primary="primary key" in low, length=int(length.group(1)) if length else None)
    default = re.search(r"\bdefault\s+('(?:[^']|'')*'|[\w.()+-]+)", rest, re.I)
    if default:
        c["default"] = default.group(1)
    ref = re.search(r"\breferences\s+([`\"\w.]+)\s*(?:\(([^)]*)\))?", rest, re.I)
    if ref:
        c["references"] = ref.group(1).strip('`"') + (f".{ref.group(2).strip()}" if ref.group(2) else "")
    check = re.search(r"\bcheck\s*\((.*)\)", rest, re.I | re.S)
    if check:
        c["check"] = re.sub(r"\s+", " ", check.group(1)).strip()
        enum = re.findall(r"'([^']+)'", check.group(1))
        if re.search(r"\bin\s*\(", check.group(1), re.I) and enum:
            c["enum"] = enum
    en = re.match(r"enum\((.*)\)", typ, re.I)
    if en:
        c["enum"] = re.findall(r"'([^']+)'", en.group(1))
    return c


def extract_sql(ctx: WiringContext, sink: SchemaSink) -> None:
    for rel in sorted(f for f in ctx.files if f.lower().endswith(".sql")):
        text = _read(ctx, rel)
        for m in CREATE_TABLE.finditer(text):
            close = _balanced(text, m.end() - 1)
            if close == -1:
                continue
            name = m.group(1).strip('`"[]').split(".")[-1]
            line = _line_of(text, m.start())
            cols: List[Dict[str, Any]] = []
            cons: List[Dict[str, Any]] = []
            for part in _split_top(text[m.end():close]):
                part = re.sub(r"--[^\n]*", "", part).strip()
                col = parse_sql_column(part)
                if col:
                    cols.append(col)
                    continue
                pk = re.match(r"(?:CONSTRAINT\s+\S+\s+)?PRIMARY\s+KEY\s*\(([^)]*)\)", part, re.I)
                uq = re.match(r"(?:CONSTRAINT\s+\S+\s+)?UNIQUE(?:\s+(?:KEY|INDEX))?\s*(?:\S+\s*)?\(([^)]*)\)", part, re.I)
                fk = re.match(r"(?:CONSTRAINT\s+\S+\s+)?FOREIGN\s+KEY\s*\(([^)]*)\)\s*REFERENCES\s+([`\"\w.]+)\s*\(([^)]*)\)", part, re.I)
                ck = re.match(r"(?:CONSTRAINT\s+\S+\s+)?CHECK\s*\((.*)\)\s*$", part, re.I | re.S)
                if pk:
                    for c in cols:
                        if c["name"] in [x.strip().strip('`"') for x in pk.group(1).split(",")]:
                            c["primary"], c["nullable"] = True, False
                elif uq:
                    cons.append({"kind": "unique", "columns": [x.strip().strip('`"') for x in uq.group(1).split(",")]})
                elif fk:
                    ref_table = fk.group(2).strip("`\"")
                    cons.append({"kind": "foreign", "columns": fk.group(1).strip().strip("`\""), "references": f"{ref_table}.{fk.group(3).strip()}"})
                elif ck:
                    cons.append({"kind": "check", "expr": re.sub(r"\s+", " ", ck.group(1)).strip()})
            sink.table(name, rel, line, "sql", cols, cons)
            for c in cols:
                if c.get("enum") and STATE_COLUMN.search(c["name"]):
                    sink.machine(name, c["name"], rel, line, "sql enum/CHECK", c["enum"], [], "EXTRACTED")
        for m in ALTER_ADD.finditer(text):
            col = parse_sql_column(f"{m.group(2)} {m.group(3)}")
            if col:
                sink.table(m.group(1).strip('`"').split(".")[-1], rel, _line_of(text, m.start()), "sql", [col], [])


# ----------------------------------------------------------------------
# Magento db_schema.xml
# ----------------------------------------------------------------------
XSI = "{http://www.w3.org/2001/XMLSchema-instance}type"


def extract_magento_schema(ctx: WiringContext, sink: SchemaSink) -> None:
    for rel in sorted(f for f in ctx.files if f.endswith("etc/db_schema.xml") and ctx.module_for_path(f) not in ctx.disabled_modules):
        root = parse_xml(ctx.repo_dir / rel)
        if root is None:
            continue
        for table in root.iter("table"):
            name = table.get("name")
            if not name:
                continue
            cols: List[Dict[str, Any]] = []
            cons: List[Dict[str, Any]] = []
            for el in elements(table):
                tag, typ = local(el), el.get(XSI)
                if tag == "column" and el.get("name"):
                    cols.append(_col(el.get("name"), typ or "", nullable=(el.get("nullable", "true").lower() == "true"), default=el.get("default"),
                                     length=int(el.get("length")) if (el.get("length") or "").isdigit() else (int(el.get("padding")) if (el.get("padding") or "").isdigit() else None),
                                     primary=el.get("identity") == "true"))
                elif tag == "constraint":
                    columns = [c.get("name") for c in elements(el) if local(c) == "column"]
                    if typ == "primary":
                        for c in cols:
                            if c["name"] in columns or el.get("column") == c["name"]:
                                c["primary"], c["nullable"] = True, False
                    elif typ == "unique":
                        cons.append({"kind": "unique", "columns": columns or [el.get("column")], "line": getattr(el, "sourceline", 1)})
                    elif typ == "foreign" and el.get("referenceTable"):
                        cons.append({"kind": "foreign", "columns": el.get("column"), "references": f"{el.get('referenceTable')}.{el.get('referenceColumn')}", "on_delete": el.get("onDelete")})
            sink.table(name, rel, getattr(table, "sourceline", 1), "db_schema.xml", cols, cons)


# ----------------------------------------------------------------------
# Laravel migrations and FormRequests
# ----------------------------------------------------------------------
COLUMN_METHODS = {
    "string": "varchar", "char": "char", "text": "text", "mediumText": "mediumtext", "longText": "longtext", "integer": "int", "tinyInteger": "tinyint",
    "smallInteger": "smallint", "mediumInteger": "mediumint", "bigInteger": "bigint", "unsignedInteger": "int unsigned", "unsignedBigInteger": "bigint unsigned",
    "unsignedTinyInteger": "tinyint unsigned", "decimal": "decimal", "float": "float", "double": "double", "boolean": "boolean", "date": "date",
    "dateTime": "datetime", "timestamp": "timestamp", "time": "time", "json": "json", "jsonb": "jsonb", "uuid": "uuid", "ulid": "ulid", "binary": "binary",
    "enum": "enum", "set": "set", "ipAddress": "ip", "year": "year",
}


def extract_laravel_migrations(ctx: WiringContext, sink: SchemaSink) -> None:
    for rel in sorted(f for f in ctx.files if re.search(r"(^|/)database/migrations/[^/]+\.php$", f)):
        text = _read(ctx, rel)
        for m in re.finditer(r"Schema::(create|table)\(\s*['\"]([^'\"]+)['\"]\s*,\s*(?:function|fn)\s*\(", text):
            brace = text.find("{", m.end())
            close = _balanced(text, brace, "{", "}") if brace != -1 else -1
            if close == -1:
                continue
            body = text[brace + 1:close]
            cols: List[Dict[str, Any]] = []
            cons: List[Dict[str, Any]] = []
            for stmt in re.split(r";\s*(?:\n|$)", body):
                s = stmt.strip()
                head = re.match(r"\$\w+->(\w+)\s*\(", s)
                if not head:
                    continue
                method = head.group(1)
                open_pos = s.find("(", head.start())
                close_pos = _balanced(s, open_pos)
                args = _split_top(s[open_pos + 1:close_pos]) if close_pos != -1 else []
                chain = s[close_pos + 1:] if close_pos != -1 else ""
                mods = re.findall(r"->(\w+)\s*(?:\(((?:[^()]|\([^()]*\))*)\))?", chain)
                names = {k for k, _ in mods}
                first = re.findall(r"['\"]([^'\"]+)['\"]", args[0])[0] if args and re.findall(r"['\"]([^'\"]+)['\"]", args[0]) else None
                if method in {"id", "bigIncrements", "increments"}:
                    cols.append(_col(first or "id", "bigint unsigned", nullable=False, primary=True))
                elif method in {"foreignId", "foreignUuid"} and first:
                    ref = None
                    for k, a in mods:
                        if k == "constrained":
                            tbl = re.findall(r"['\"]([^'\"]+)['\"]", a or "")
                            ref = (tbl[0] if tbl else re.sub(r"_id$", "", first) + "s") + ".id"
                    cols.append(_col(first, "bigint unsigned", nullable=False if "nullable" not in names else True, references=ref,
                                     on_delete="cascade" if "cascadeOnDelete" in names else None))
                elif method == "timestamps":
                    cols += [_col("created_at", "timestamp", nullable=True), _col("updated_at", "timestamp", nullable=True)]
                elif method == "softDeletes":
                    cols.append(_col(first or "deleted_at", "timestamp", nullable=True))
                elif method == "rememberToken":
                    cols.append(_col("remember_token", "varchar", nullable=True, length=100))
                elif method == "foreign" and first:
                    ref_col = next((re.findall(r"['\"]([^'\"]+)['\"]", a or "") for k, a in mods if k == "references"), [])
                    on = next((re.findall(r"['\"]([^'\"]+)['\"]", a or "") for k, a in mods if k == "on"), [])
                    cons.append({"kind": "foreign", "columns": first, "references": f"{on[0] if on else '?'}.{ref_col[0] if ref_col else 'id'}"})
                elif method in {"unique", "primary"} and args:
                    cols_in = re.findall(r"['\"]([^'\"]+)['\"]", args[0])
                    cons.append({"kind": "unique" if method == "unique" else "primary", "columns": cols_in})
                elif method in COLUMN_METHODS and first:
                    length = None
                    typ = COLUMN_METHODS[method]
                    if method in {"string", "char"}:
                        length = int(args[1]) if len(args) > 1 and args[1].strip().isdigit() else 255
                    c = _col(first, typ, nullable=True if "nullable" in names else False, unique="unique" in names, length=length)
                    for k, a in mods:
                        if k == "default" and a is not None:
                            c["default"] = a.strip().strip("'\"")
                    if method in {"enum", "set"} and len(args) > 1:
                        c["enum"] = re.findall(r"['\"]([^'\"]+)['\"]", args[1])
                    if method in {"decimal", "double", "float"} and len(args) > 2:
                        c["type"] = f"decimal({args[1].strip()},{args[2].strip()})"
                    cols.append(c)
            sink.table(m.group(2), rel, _line_of(text, m.start()), "laravel migration" + (" (alter)" if m.group(1) == "table" else ""), cols, cons)
            for c in cols:
                if c.get("enum") and STATE_COLUMN.search(c["name"]):
                    sink.machine(m.group(2), c["name"], rel, _line_of(text, m.start()), "migration enum", c["enum"], [], "EXTRACTED")


def laravel_rule_tokens(expr: str) -> List[str]:
    """`'required|string|max:255'` or `['required', 'email', Rule::unique('users')]` -> a list of short tokens."""
    expr = expr.strip()
    if expr.startswith("["):
        out = []
        for part in _split_top(expr[1:-1] if expr.endswith("]") else expr[1:]):
            p = part.strip()
            m = re.match(r"['\"]([^'\"]+)['\"]$", p)
            if m:
                out += m.group(1).split("|")
            else:
                rm = re.match(r"(?:new\s+)?(?:Rule::)?(\w+)\s*(?:\((.*)\))?", p, re.S)
                if rm:
                    arg = re.findall(r"['\"]([^'\"]+)['\"]", rm.group(2) or "")
                    out.append(rm.group(1).lower() + (":" + ",".join(arg) if arg else ""))
        return out
    m = re.match(r"['\"]([^'\"]+)['\"]$", expr)
    return m.group(1).split("|") if m else []


def extract_laravel_requests(ctx: WiringContext, sink: SchemaSink) -> None:
    for rel in sorted(f for f in ctx.files if f.endswith(".php") and ("Requests" in f or "Request" in f.rsplit("/", 1)[-1])):
        text = _read(ctx, rel)
        cm = re.search(r"class\s+(\w+)\s+extends\s+(?:\\?[\w\\]*)?FormRequest", text)
        if not cm:
            continue
        rm = re.search(r"function\s+rules\s*\(\s*\)[^{]*\{(.*?)return\s*\[", text, re.S)
        if not rm:
            continue
        open_pos = text.find("[", rm.end() - 1)
        close = _balanced(text, open_pos, "[", "]")
        if close == -1:
            continue
        rules: Dict[str, List[str]] = {}
        for item in _split_top(text[open_pos + 1:close]):
            km = re.match(r"['\"]([^'\"]+)['\"]\s*=>\s*(.*)$", item.strip(), re.S)
            if km:
                tokens = laravel_rule_tokens(km.group(2))
                if tokens:
                    rules[km.group(1)] = tokens
        authorize = re.search(r"function\s+authorize\s*\(\s*\)[^{]*\{\s*return\s+(true|false)\s*;", text)
        ns = re.search(r"^namespace\s+([^;]+);", text, re.M)
        fq = f"{ns.group(1)}\\{cm.group(1)}" if ns else cm.group(1)
        sink.rules(f"val:{rel}::{cm.group(1)}", cm.group(1), "laravel FormRequest", rel, _line_of(text, cm.start()), rules,
                   authorize_returns=authorize.group(1) if authorize else None, fqcn=fq)


# ----------------------------------------------------------------------
# Python: Django models, serializers, forms, Alembic
# ----------------------------------------------------------------------
def _kw(call: ast.Call, name: str) -> Optional[ast.AST]:
    return next((k.value for k in call.keywords if k.arg == name), None)


def _lit(node: Optional[ast.AST]) -> Any:
    if node is None:
        return None
    try:
        return ast.literal_eval(node)
    except Exception:
        return ast.unparse(node) if hasattr(ast, "unparse") else None


def _call_name(call: ast.AST) -> str:
    if isinstance(call, ast.Call):
        call = call.func
    return call.attr if isinstance(call, ast.Attribute) else getattr(call, "id", "")


DJ_TYPES = {"CharField": "varchar", "TextField": "text", "IntegerField": "int", "BigIntegerField": "bigint", "SmallIntegerField": "smallint",
            "PositiveIntegerField": "int unsigned", "PositiveSmallIntegerField": "smallint unsigned", "BooleanField": "boolean", "DateField": "date",
            "DateTimeField": "datetime", "DecimalField": "decimal", "FloatField": "float", "EmailField": "varchar", "URLField": "varchar",
            "SlugField": "varchar", "UUIDField": "uuid", "JSONField": "json", "ForeignKey": "bigint", "OneToOneField": "bigint", "FileField": "varchar",
            "ImageField": "varchar", "AutoField": "int", "BigAutoField": "bigint", "TimeField": "time", "IPAddressField": "ip", "GenericIPAddressField": "ip",
            "FSMField": "varchar"}


def _django_field(name: str, call: ast.Call) -> Dict[str, Any]:
    kind = _call_name(call)
    null = _lit(_kw(call, "null"))
    choices = _kw(call, "choices")
    enum = None
    if choices is not None:
        val = _lit(choices)
        if isinstance(val, (list, tuple)):
            enum = [str(x[0]) if isinstance(x, (list, tuple)) else str(x) for x in val]
    c = _col(name, DJ_TYPES.get(kind, kind.lower()), nullable=bool(null) if null is not None else False, unique=bool(_lit(_kw(call, "unique"))) or kind == "SlugField" and False,
             primary=bool(_lit(_kw(call, "primary_key"))), default=str(_lit(_kw(call, "default"))) if _kw(call, "default") is not None else None,
             length=_lit(_kw(call, "max_length")) if isinstance(_lit(_kw(call, "max_length")), int) else (254 if kind == "EmailField" else None), enum=enum)
    if kind == "EmailField":
        c["check"] = "valid email"
    if kind in {"ForeignKey", "OneToOneField"} and call.args:
        c["references"] = str(_lit(call.args[0])).strip("'\"")
        c["on_delete"] = _call_name(_kw(call, "on_delete")) if _kw(call, "on_delete") is not None else None
    validators = _kw(call, "validators")
    if validators is not None:
        c["check"] = (c["check"] + "; " if c["check"] else "") + ", ".join(_validator_text(v) for v in getattr(validators, "elts", []))
    return c


def _validator_text(node: ast.AST) -> str:
    name = _call_name(node)
    if isinstance(node, ast.Call):
        args = [str(_lit(a)) for a in node.args] + [f"{k.arg}={_lit(k.value)}" for k in node.keywords if k.arg]
        return f"{name}({', '.join(args)})"
    return name


def extract_python_schema(ctx: WiringContext, sink: SchemaSink) -> None:
    for rel in sorted(f for f in ctx.files if f.endswith(".py")):
        base = rel.rsplit("/", 1)[-1]
        text = None
        lrel = "/" + rel
        if base in {"models.py", "serializers.py", "forms.py"} or "/models/" in lrel or "/migrations/versions/" in lrel or "/alembic/" in lrel \
                or base.endswith(("_serializer.py", "_serializers.py", "_forms.py")) or "/migrations/" in lrel:
            text = _read(ctx, rel)
        if text is None or not text.strip():
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        app = rel.split("/")[-2] if "/" in rel else "app"
        if "/migrations/versions/" in lrel or "/alembic/" in lrel:
            _alembic(sink, tree, rel)
            continue
        if "/migrations/" in lrel:
            _django_migration(sink, tree, rel, app)
            continue
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            bases = {(_call_name(b)) for b in node.bases}
            if base == "models.py" or "/models/" in lrel:
                if bases & {"Model", "AbstractUser", "AbstractBaseUser", "TextChoices", "IntegerChoices"} or any("Model" in b for b in bases):
                    _django_model(sink, node, rel, app, text)
            if bases & {"Serializer", "ModelSerializer", "HyperlinkedModelSerializer", "Form", "ModelForm", "BaseModel"} or any(b.endswith(("Serializer", "Form")) for b in bases):
                _python_rule_set(sink, node, rel, bases)


def _django_model(sink: SchemaSink, node: ast.ClassDef, rel: str, app: str, text: str) -> None:
    cols: List[Dict[str, Any]] = []
    cons: List[Dict[str, Any]] = []
    choices: Dict[str, List[str]] = {}
    class_consts: Dict[str, str] = {}
    for stmt in node.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            tname = stmt.targets[0].id
            if isinstance(stmt.value, ast.Call) and _call_name(stmt.value) in DJ_TYPES:
                cols.append(_django_field(tname, stmt.value))
            elif isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                class_consts[tname] = stmt.value.value
            elif tname.endswith("CHOICES") or tname.endswith("_STATES") or tname.endswith("STATUSES"):
                val = _lit(stmt.value)
                if isinstance(val, (list, tuple)):
                    choices[tname] = [str(x[0]) if isinstance(x, (list, tuple)) else str(x) for x in val]
        elif isinstance(stmt, ast.ClassDef) and stmt.name == "Meta":
            for m in stmt.body:
                if isinstance(m, ast.Assign) and isinstance(m.targets[0], ast.Name):
                    if m.targets[0].id == "unique_together":
                        val = _lit(m.value)
                        if isinstance(val, (list, tuple)) and val:
                            groups = val if isinstance(val[0], (list, tuple)) else [val]
                            cons += [{"kind": "unique", "columns": list(g)} for g in groups]
                    elif m.targets[0].id == "constraints" and isinstance(m.value, (ast.List, ast.Tuple)):
                        for c in m.value.elts:
                            cname = _call_name(c)
                            if cname == "UniqueConstraint" and isinstance(c, ast.Call):
                                cons.append({"kind": "unique", "columns": _lit(_kw(c, "fields")) or []})
                            elif cname == "CheckConstraint" and isinstance(c, ast.Call):
                                chk = _kw(c, "check") or _kw(c, "condition")
                                cons.append({"kind": "check", "expr": ast.unparse(chk) if chk is not None else "?"})
    if not cols:
        return
    table = f"{app}_{node.name.lower()}"
    sink.table(table, rel, node.lineno, "django model", cols, cons, model_class=node.name)
    for c in cols:
        if c.get("enum") and STATE_COLUMN.search(c["name"]):
            sink.machine(node.name, c["name"], rel, node.lineno, "django choices", c["enum"], [], "EXTRACTED")
        elif STATE_COLUMN.search(c["name"]) and choices:
            vals = next(iter(choices.values()))
            sink.machine(node.name, c["name"], rel, node.lineno, "django choices constant", vals, [], "EXTRACTED")
    _django_fsm(sink, node, rel)


def _django_migration(sink: SchemaSink, tree: ast.AST, rel: str, app: str) -> None:
    for call in ast.walk(tree):
        if isinstance(call, ast.Call) and _call_name(call) == "CreateModel":
            name = _lit(_kw(call, "name")) or (_lit(call.args[0]) if call.args else None)
            fields = _kw(call, "fields") or (call.args[1] if len(call.args) > 1 else None)
            cols = []
            for tup in getattr(fields, "elts", []):
                if isinstance(tup, ast.Tuple) and len(tup.elts) == 2 and isinstance(tup.elts[1], ast.Call):
                    cols.append(_django_field(str(_lit(tup.elts[0])), tup.elts[1]))
            app_dir = rel.split("/migrations/")[0].rsplit("/", 1)[-1]
            if name and cols:
                sink.table(f"{app_dir}_{str(name).lower()}", rel, call.lineno, "django migration", cols, [])


def _alembic(sink: SchemaSink, tree: ast.AST, rel: str) -> None:
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        cname = _call_name(call)
        if cname == "create_table" and call.args:
            table = _lit(call.args[0])
            cols: List[Dict[str, Any]] = []
            cons: List[Dict[str, Any]] = []
            for a in call.args[1:]:
                n = _call_name(a)
                if n == "Column" and isinstance(a, ast.Call) and a.args:
                    cols.append(_sa_column(a))
                elif n == "PrimaryKeyConstraint" and isinstance(a, ast.Call):
                    keys = [str(_lit(x)) for x in a.args]
                    for c in cols:
                        if c["name"] in keys:
                            c["primary"], c["nullable"] = True, False
                elif n == "UniqueConstraint" and isinstance(a, ast.Call):
                    cons.append({"kind": "unique", "columns": [str(_lit(x)) for x in a.args if not isinstance(x, ast.keyword)]})
                elif n == "ForeignKeyConstraint" and isinstance(a, ast.Call) and len(a.args) >= 2:
                    cons.append({"kind": "foreign", "columns": ",".join(map(str, _lit(a.args[0]) or [])), "references": ",".join(map(str, _lit(a.args[1]) or []))})
                elif n == "CheckConstraint" and isinstance(a, ast.Call) and a.args:
                    cons.append({"kind": "check", "expr": str(_lit(a.args[0]))})
            if isinstance(table, str):
                sink.table(table, rel, call.lineno, "alembic", cols, cons)
        elif cname == "add_column" and len(call.args) >= 2 and isinstance(call.args[1], ast.Call):
            table = _lit(call.args[0])
            if isinstance(table, str):
                sink.table(table, rel, call.lineno, "alembic (alter)", [_sa_column(call.args[1])], [])


def _sa_column(call: ast.Call) -> Dict[str, Any]:
    name = str(_lit(call.args[0]))
    typ_node = call.args[1] if len(call.args) > 1 else None
    typ = _call_name(typ_node).lower() if typ_node is not None else ""
    length = None
    enum = None
    if isinstance(typ_node, ast.Call):
        if typ_node.args and isinstance(_lit(typ_node.args[0]), int):
            length = _lit(typ_node.args[0])
        if typ == "enum":
            enum = [str(_lit(a)) for a in typ_node.args if isinstance(_lit(a), str)]
    nullable = _lit(_kw(call, "nullable"))
    c = _col(name, typ, nullable=bool(nullable) if nullable is not None else None, unique=bool(_lit(_kw(call, "unique"))), primary=bool(_lit(_kw(call, "primary_key"))),
             length=length, enum=enum)
    if c["primary"]:
        c["nullable"] = False
    for a in call.args[2:]:
        if _call_name(a) == "ForeignKey" and isinstance(a, ast.Call) and a.args:
            c["references"] = str(_lit(a.args[0]))
    return c


PY_FIELD_RULES = ("max_length", "min_length", "max_value", "min_value", "required", "allow_null", "allow_blank", "max_digits", "decimal_places", "choices", "regex")


def _python_rule_set(sink: SchemaSink, node: ast.ClassDef, rel: str, bases: set) -> None:
    rules: Dict[str, List[str]] = {}
    model = None
    kind = "django REST serializer" if any("Serializer" in b for b in bases) else "django form" if any("Form" in b for b in bases) else "pydantic model"
    for stmt in node.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name) and isinstance(stmt.value, ast.Call):
            call = stmt.value
            fname = _call_name(call)
            if fname.endswith("Field") or fname in {"Field"}:
                toks = [fname]
                for k in call.keywords:
                    if k.arg in PY_FIELD_RULES or k.arg in {"ge", "le", "gt", "lt", "pattern", "min_items", "max_items"}:
                        toks.append(f"{k.arg}={_lit(k.value)}")
                if fname == "Field" and call.args and not (isinstance(call.args[0], ast.Constant) and call.args[0].value is Ellipsis):
                    pass
                if fname == "Field" and call.args and isinstance(call.args[0], ast.Constant) and call.args[0].value is Ellipsis:
                    toks.append("required=True")
                if "required=False" not in toks and fname != "Field" and not any(t.startswith("required") for t in toks):
                    toks.append("required=True")
                rules[stmt.targets[0].id] = toks
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and kind == "pydantic model":
            toks = [ast.unparse(stmt.annotation)]
            if isinstance(stmt.value, ast.Call) and _call_name(stmt.value) == "Field":
                toks += [f"{k.arg}={_lit(k.value)}" for k in stmt.value.keywords if k.arg]
                if stmt.value.args and isinstance(stmt.value.args[0], ast.Constant) and stmt.value.args[0].value is Ellipsis:
                    toks.append("required=True")
            elif stmt.value is None:
                toks.append("required=True")
            rules[stmt.target.id] = toks
        elif isinstance(stmt, ast.FunctionDef) and stmt.name.startswith("validate_") and len(stmt.name) > 9:
            rules.setdefault(stmt.name[9:], []).append("custom validator " + stmt.name)
        elif isinstance(stmt, ast.ClassDef) and stmt.name == "Meta":
            for m in stmt.body:
                if isinstance(m, ast.Assign) and isinstance(m.targets[0], ast.Name) and m.targets[0].id == "model":
                    model = ast.unparse(m.value).split(".")[-1]
    if kind == "pydantic model" and not any(b == "BaseModel" for b in bases):
        return
    sink.rules(f"val:{rel}::{node.name}", node.name, kind, rel, node.lineno, rules, model=model.lower() if model else None)


def _django_fsm(sink: SchemaSink, node: ast.ClassDef, rel: str) -> None:
    transitions: List[Tuple[str, str]] = []
    states: List[str] = []
    field_name = "state"
    for stmt in node.body:
        if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call) and _call_name(stmt.value) == "FSMField":
            field_name = stmt.targets[0].id if isinstance(stmt.targets[0], ast.Name) else field_name
            d = _lit(_kw(stmt.value, "default"))
            if isinstance(d, str):
                states.append(d)
        if isinstance(stmt, ast.FunctionDef):
            for dec in stmt.decorator_list:
                if isinstance(dec, ast.Call) and _call_name(dec) == "transition":
                    src, tgt = _lit(_kw(dec, "source")), _lit(_kw(dec, "target"))
                    srcs = [src] if isinstance(src, str) else list(src or [])
                    if isinstance(tgt, str):
                        states.append(tgt)
                        for s in srcs:
                            if s != "*":
                                states.append(s)
                                transitions.append((s, tgt))
    if transitions:
        sink.machine(node.name, field_name, rel, node.lineno, "django-fsm @transition", states, transitions, "EXTRACTED", declared_table=True)


# ----------------------------------------------------------------------
# Prisma
# ----------------------------------------------------------------------
def extract_prisma(ctx: WiringContext, sink: SchemaSink) -> None:
    for rel in sorted(f for f in ctx.files if f.endswith(".prisma")):
        text = _read(ctx, rel)
        enums = {m.group(1): re.findall(r"^\s*(\w+)\s*$", m.group(2), re.M) for m in re.finditer(r"enum\s+(\w+)\s*\{(.*?)\}", text, re.S)}
        for m in re.finditer(r"model\s+(\w+)\s*\{(.*?)\n\}", text, re.S):
            name, body = m.group(1), m.group(2)
            cols: List[Dict[str, Any]] = []
            cons: List[Dict[str, Any]] = []
            table = name
            for line in body.splitlines():
                s = line.strip()
                if not s or s.startswith("//"):
                    continue
                if s.startswith("@@"):
                    um = re.match(r"@@unique\(\s*\[([^\]]*)\]", s)
                    mm = re.match(r"@@map\(\s*\"([^\"]+)\"", s)
                    if um:
                        cons.append({"kind": "unique", "columns": [x.strip() for x in um.group(1).split(",")]})
                    if mm:
                        table = mm.group(1)
                    continue
                fm = re.match(r"(\w+)\s+(\w+)(\[\])?(\?)?\s*(.*)$", s)
                if not fm or fm.group(3):
                    continue
                fname, ftype, optional, attrs = fm.group(1), fm.group(2), bool(fm.group(4)), fm.group(5)
                if ftype in {"String", "Int", "BigInt", "Float", "Decimal", "Boolean", "DateTime", "Json", "Bytes"} or ftype in enums:
                    length = re.search(r"@db\.VarChar\((\d+)\)", attrs)
                    default = re.search(r"@default\(([^)]*(?:\([^)]*\))?[^)]*)\)", attrs)
                    cols.append(_col(fname, ftype.lower(), nullable=optional, unique="@unique" in attrs, primary="@id" in attrs, length=int(length.group(1)) if length else None,
                                     default=default.group(1) if default else None, enum=enums.get(ftype)))
                rel_m = re.search(r"@relation\(.*?fields:\s*\[([^\]]*)\].*?references:\s*\[([^\]]*)\]", attrs)
                if rel_m:
                    cons.append({"kind": "foreign", "columns": rel_m.group(1).strip(), "references": f"{ftype}.{rel_m.group(2).strip()}"})
            sink.table(table, rel, _line_of(text, m.start()), "prisma", cols, cons)
            for c in cols:
                if c.get("enum") and STATE_COLUMN.search(c["name"]):
                    sink.machine(name, c["name"], rel, _line_of(text, m.start()), "prisma enum", c["enum"], [], "EXTRACTED")


# ----------------------------------------------------------------------
# Zod / Yup
# ----------------------------------------------------------------------
SCHEMA_START = re.compile(r"(?:const|let|export\s+const)\s+(\w+)\s*(?::[^=]+)?=\s*(z|yup|Yup)\.object\s*\(\s*(?:\)\s*\.shape\s*\(\s*)?\{")


def _chain_rules(chain: str) -> List[str]:
    toks: List[str] = []
    head = re.match(r"\s*(?:z|yup|Yup)\.(\w+)", chain)
    if head:
        toks.append(head.group(1))
    for name, arg in re.findall(r"\.(\w+)\s*\(((?:[^()]|\([^()]*\))*)\)", chain):
        arg = arg.strip()
        if name in {"max", "min", "length", "gte", "lte", "gt", "lt", "positive", "negative", "int", "email", "url", "uuid", "regex", "matches", "nonempty",
                    "required", "optional", "nullable", "oneOf", "enum", "integer", "trim", "nonnegative", "multipleOf", "datetime", "startsWith", "endsWith"}:
            first = _split_top(arg)[0] if arg else ""
            toks.append(f"{name}({first})" if first and not first.startswith(("'", '"')) or name in {"regex", "matches"} else (f"{name}({first})" if first else name))
    return toks


def extract_js_validation(ctx: WiringContext, sink: SchemaSink) -> None:
    for rel in sorted(f for f in ctx.files if f.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs"))):
        text = _read(ctx, rel)
        if "z.object" not in text and "yup.object" not in text and "Yup.object" not in text:
            continue
        for m in SCHEMA_START.finditer(text):
            brace = m.end() - 1
            close = _balanced(text, brace, "{", "}")
            if close == -1:
                continue
            rules: Dict[str, List[str]] = {}
            for part in _split_top(text[brace + 1:close]):
                km = re.match(r"['\"]?([\w$]+)['\"]?\s*:\s*(.*)$", part.strip(), re.S)
                if km:
                    toks = _chain_rules(km.group(2))
                    if toks:
                        rules[km.group(1)] = toks
            lib = "zod" if m.group(2) == "z" else "yup"
            sink.rules(f"val:{rel}::{m.group(1)}", m.group(1), lib + " schema", rel, _line_of(text, m.start()), rules)


# ----------------------------------------------------------------------
# State machines in code
# ----------------------------------------------------------------------
PY_DICT_NAME = re.compile(r"(transition|allowed|valid|next_state|state_flow|status_flow|workflow)", re.I)


def extract_state_machines(ctx: WiringContext, sink: SchemaSink) -> None:
    for rel in sorted(ctx.files):
        low = rel.lower()
        if low.endswith(".py"):
            text = _read(ctx, rel)
            if not re.search(r"transition|Machine\(|ALLOWED|workflow|status_flow|state_flow", text, re.I):
                continue
            try:
                tree = ast.parse(text)
            except SyntaxError:
                continue
            _py_state_tables(sink, tree, rel)
        elif low.endswith(".php"):
            text = _read(ctx, rel)
            if re.search(r"allowTransition|TRANSITION|STATE_|STATUS_|setState|setStatus", text):
                _php_state_machines(sink, text, rel)
        elif low.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs")):
            text = _read(ctx, rel)
            if "createMachine" in text or "Machine(" in text:
                _xstate(sink, text, rel)


def _py_state_tables(sink: SchemaSink, tree: ast.AST, rel: str) -> None:
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], (ast.Name, ast.Attribute)):
            tname = node.targets[0].id if isinstance(node.targets[0], ast.Name) else node.targets[0].attr
            if PY_DICT_NAME.search(tname) and isinstance(node.value, ast.Dict) and node.value.keys:
                table = _lit(node.value)
                if isinstance(table, dict) and all(isinstance(k, str) for k in table) and all(isinstance(v, (list, tuple, set)) for v in table.values()):
                    trans = [(k, str(v)) for k, vs in table.items() for v in vs if isinstance(v, str)]
                    states = list(table) + [t for _, t in trans]
                    entity = re.sub(r"(_?transitions?|_?allowed.*|_?flow|_?map)$", "", tname, flags=re.I).strip("_") or rel.rsplit("/", 1)[-1].rsplit(".", 1)[0]
                    if entity.upper() == entity:
                        entity = rel.rsplit("/", 1)[-1].rsplit(".", 1)[0]
                    sink.machine(entity.lower(), "status", rel, node.lineno, f"transition table `{tname}`", states, trans, "EXTRACTED", declared_table=True)
        if isinstance(node, ast.Call) and _call_name(node) == "Machine":
            states = _lit(_kw(node, "states"))
            trs = _lit(_kw(node, "transitions"))
            names: List[str] = []
            if isinstance(states, list):
                names = [s if isinstance(s, str) else (s.get("name") if isinstance(s, dict) else str(s)) for s in states]
            pairs: List[Tuple[str, str]] = []
            if isinstance(trs, list):
                for t in trs:
                    if isinstance(t, dict):
                        src, dst = t.get("source"), t.get("dest")
                    elif isinstance(t, (list, tuple)) and len(t) >= 3:
                        src, dst = t[1], t[2]
                    else:
                        continue
                    srcs = [src] if isinstance(src, str) else list(src or [])
                    for s in srcs:
                        if isinstance(dst, str) and s != "*":
                            pairs.append((s, dst))
                            names += [s, dst]
            if names:
                sink.machine("machine", "state", rel, node.lineno, "transitions.Machine", names, pairs, "EXTRACTED", declared_table=bool(pairs))


PHP_CONST = re.compile(r"const\s+((?:STATE|STATUS)_\w+)\s*=\s*['\"]([^'\"]+)['\"]")
PHP_TABLE = re.compile(r"(?:const\s+|\$)(\w*(?:TRANSITIONS?|STATE_MACHINE|FLOW|ALLOWED\w*)\w*)\s*=\s*\[", re.I)


def _php_state_machines(sink: SchemaSink, text: str, rel: str) -> None:
    cls = re.search(r"class\s+(\w+)", text)
    entity = cls.group(1) if cls else rel.rsplit("/", 1)[-1][:-4]
    consts = {n: v for n, v in PHP_CONST.findall(text)}
    for tm in PHP_TABLE.finditer(text):
        open_pos = tm.end() - 1
        close = _balanced(text, open_pos, "[", "]")
        if close == -1:
            continue
        pairs: List[Tuple[str, str]] = []
        states: List[str] = []
        for item in _split_top(text[open_pos + 1:close]):
            km = re.match(r"(.+?)\s*=>\s*\[(.*)\]\s*$", item.strip(), re.S)
            if not km:
                continue
            src = _php_state_value(km.group(1), consts)
            for tgt in _split_top(km.group(2)):
                dst = _php_state_value(tgt, consts)
                if src and dst:
                    pairs.append((src, dst))
                    states += [src, dst]
        if pairs:
            sink.machine(entity, "status", rel, _line_of(text, tm.start()), f"PHP transition table `{tm.group(1)}`", states, pairs, "EXTRACTED", declared_table=True)
    pairs = [(_php_state_value(a, consts) or a, _php_state_value(b, consts) or b) for a, b in re.findall(r"allowTransition\(\s*([\\\w]+)::class\s*,\s*([\\\w]+)::class", text)]
    if pairs:
        sink.machine(entity, "state", rel, 1, "spatie model-states allowTransition", [p for pr in pairs for p in pr], pairs, "EXTRACTED", declared_table=True)
    if len(consts) >= 2:
        sets = re.findall(r"function\s+(\w+)\s*\([^)]*\)[^{]*\{[^{}]*?set(?:State|Status)\(\s*(?:self::|static::|\\?[\w\\]+::)(\w+)", text, re.S)
        trans = [("(any)", consts[c]) for _m, c in sets if c in consts]
        sink.machine(entity, "state", rel, 1, "PHP STATE_*/STATUS_* constants (+ setState sites)", list(consts.values()), trans, "INFERRED", declared_table=False)


def _php_state_value(expr: str, consts: Dict[str, str]) -> Optional[str]:
    expr = expr.strip()
    m = re.match(r"['\"]([^'\"]+)['\"]$", expr)
    if m:
        return m.group(1)
    m = re.match(r"(?:self|static|[\\\w]+)::(\w+)(?:::class)?$", expr)
    if m:
        return consts.get(m.group(1), m.group(1))
    return None


def _xstate(sink: SchemaSink, text: str, rel: str) -> None:
    for m in re.finditer(r"(?:createMachine|Machine)\s*\(\s*\{", text):
        brace = m.end() - 1
        close = _balanced(text, brace, "{", "}")
        if close == -1:
            continue
        body = text[brace:close + 1]
        sm = re.search(r"\bstates\s*:\s*\{", body)
        if not sm:
            continue
        sopen = body.find("{", sm.start())
        sclose = _balanced(body, sopen, "{", "}")
        states_body = body[sopen + 1:sclose]
        idm = re.search(r"\bid\s*:\s*['\"]([^'\"]+)['\"]", body)
        pairs: List[Tuple[str, str]] = []
        names: List[str] = []
        for part in _split_top(states_body):
            km = re.match(r"['\"]?(\w+)['\"]?\s*:\s*\{(.*)\}\s*$", part.strip(), re.S)
            if not km:
                continue
            names.append(km.group(1))
            on = re.search(r"\bon\s*:\s*\{(.*?)\}\s*(?:,|$)", km.group(2), re.S)
            if on:
                for tgt in re.findall(r"['\"]?\w+['\"]?\s*:\s*(?:\{\s*target\s*:\s*)?['\"](\w+)['\"]", on.group(1)):
                    pairs.append((km.group(1), tgt))
                    names.append(tgt)
        if names:
            sink.machine(idm.group(1) if idm else rel.rsplit("/", 1)[-1].split(".")[0], "state", rel, _line_of(text, m.start()), "XState createMachine", names, pairs,
                         "EXTRACTED", declared_table=bool(pairs))


# ----------------------------------------------------------------------
# Magento validation.js / validator.addRule
# ----------------------------------------------------------------------
MAGENTO_ADD_RULE = re.compile(
    r"""(?:\$\.validator\.addMethod|validator\.addRule)\s*\(\s*['"]([\w\-]+)['"]\s*,\s*function\s*\([^)]*\)\s*\{([^}]{0,600})\}""",
    re.S,
)


def extract_magento_js_validation(ctx: WiringContext, sink: SchemaSink) -> None:
    """Custom Magento validation rules (`$.validator.addMethod` / `validator.addRule`) in module JS."""
    for rel in sorted(f for f in ctx.files if f.endswith(".js") and not f.endswith(".min.js")):
        text = _read(ctx, rel)
        if "addMethod" not in text and "addRule" not in text:
            continue
        rules: Dict[str, List[str]] = {}
        first_line = 1
        for m in MAGENTO_ADD_RULE.finditer(text):
            rname, body = m.group(1), m.group(2)
            if not rules:
                first_line = _line_of(text, m.start())
            toks: List[str] = ["custom_validator"]
            rx = re.search(r"/((?:\\/|[^/\n])+)/[gimsuy]*\.test\(", body)
            if rx:
                toks.append(f"pattern({rx.group(1)})")
            len_max = re.search(r"\.length\s*<=\s*(\d+)", body)
            if len_max:
                toks.append(f"maxlength={len_max.group(1)}")
            len_min = re.search(r"\.length\s*>=\s*(\d+)", body)
            if len_min:
                toks.append(f"minlength={len_min.group(1)}")
            rules[rname] = toks
        if rules:
            sink.rules(f"val:{rel}::magento_validation", rel.rsplit("/", 1)[-1], "magento validation.js", rel, first_line, rules)


# ----------------------------------------------------------------------
# entry point and wiki page
# ----------------------------------------------------------------------
def extract_schema(ctx: WiringContext, frameworks: Iterable[str]) -> Dict[str, int]:
    fw = {f.lower() for f in frameworks}
    sink = SchemaSink(ctx)
    steps = []
    if "magento2" in fw:
        steps.append(extract_magento_schema)
        steps.append(extract_magento_js_validation)
        steps.append(extract_state_machines_php_only)
    if fw - {"magento2"} or not fw:
        steps += [extract_sql, extract_laravel_migrations, extract_laravel_requests, extract_python_schema, extract_prisma, extract_js_validation, extract_state_machines]
    for step in steps:
        try:
            step(ctx, sink)
        except Exception as exc:
            ctx.note("extractor_error", None, None, f"schema step {step.__name__} failed: {type(exc).__name__}: {exc}")
    sink.flush()
    return {"tables": len(sink.tables), "rule_sets": len(sink.rule_sets), "state_machines": len(sink.machines)}


def extract_state_machines_php_only(ctx: WiringContext, sink: SchemaSink) -> None:
    for rel in sorted(f for f in ctx.files if f.lower().endswith(".php")):
        text = _read(ctx, rel)
        if re.search(r"allowTransition|TRANSITION|STATE_|STATUS_", text):
            _php_state_machines(sink, text, rel)


def _cell(v: Any) -> str:
    return str(v).replace("|", "\\|").replace("\n", " ")


def render_db_state_machines(project_id: str, snapshot_id: int, commit_sha: str, facts: List[Dict[str, Any]]) -> Optional[str]:
    """`architecture/db_state_machines.md` from `db_table` / `state_machine` facts; None when there is nothing to say."""
    tables = sorted((f for f in facts if f.get("fact_type") == "db_table"), key=lambda f: f["subject_key"])
    machines = sorted((f for f in facts if f.get("fact_type") == "state_machine"), key=lambda f: f["subject_key"])
    if not tables and not machines:
        return None
    lines = [f"---\nid: arch-db-state-machines\nproject_id: {project_id}\nsnapshot_id: {snapshot_id}\ntype: architecture\nstatus: verified\ncommit: {commit_sha}\n---\n",
             "# Database Schema, Constraints & State Machines [EXTRACTED]", "",
             "Read from migrations, SQL, models and `db_schema.xml`. Constraints are the declared ones; a database may carry more. "
             "Illegal transitions are *undeclared pairs* of a declared transition table (tag INFERRED): confirm in a test that the system rejects them.", ""]
    if tables:
        lines += ["## Tables", "", "| Table | Source | NOT NULL | UNIQUE | Foreign keys | CHECK / enum | Evidence |", "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |"]
        for f in tables[:150]:
            v = f["object_value"]
            fks = ", ".join(f"{k['column']}→{k['references']}" for k in v.get("foreign_keys", [])[:6])
            lines.append(f"| `{v['table']}` | {_cell(', '.join(v.get('sources', [])))} | {_cell(', '.join(v.get('not_null', [])[:10]) or '-')} | "
                         f"{_cell(', '.join(str(u) for u in v.get('unique', [])[:6]) or '-')} | {_cell(fks or '-')} | {_cell('; '.join(v.get('checks', [])[:3]) or '-')} | `{f['evidence_span']}` |")
        lines.append("")
    if machines:
        lines += ["## State machines", ""]
        for f in machines[:60]:
            v = f["object_value"]
            lines += [f"### `{f['subject_key']}` [{f['confidence_tag']}] (`{f['evidence_span']}`)", "", f"- **Source:** {_cell(v.get('source'))}",
                      f"- **States:** {', '.join(f'`{s}`' for s in v['states'])}"]
            if v["transitions"]:
                lines.append("- **Declared transitions:** " + ", ".join(f"`{a}`→`{b}`" for a, b in v["transitions"][:40]))
            else:
                lines.append("- **Declared transitions:** none found (states come from an enum / choices / CHECK list)")
            if v.get("illegal"):
                lines.append("- **Illegal transition candidates [INFERRED]:** " + ", ".join(f"`{a}`→`{b}`" for a, b in v["illegal"][:30]))
            lines.append("")
    return "\n".join(lines) + "\n"


def render_validation_rules(project_id: str, snapshot_id: int, commit_sha: str, facts: List[Dict[str, Any]]) -> Optional[str]:
    sets = sorted((f for f in facts if f.get("fact_type") == "validation_rules"), key=lambda f: f["subject_key"])
    if not sets:
        return None
    lines = [f"---\nid: arch-validation-rules\nproject_id: {project_id}\nsnapshot_id: {snapshot_id}\ntype: architecture\nstatus: verified\ncommit: {commit_sha}\n---\n",
             "# Validation Rules & Boundary Constraints [EXTRACTED]", "",
             "Rules exactly as declared (Laravel FormRequest, Django/DRF serializers and forms, Zod/Yup, pydantic). Boundary cases are derived from the numbers in the rules only.", "",
             "| Rule set | Kind | Field | Rules | Evidence |", "| :--- | :--- | :--- | :--- | :--- |"]
    for f in sets[:120]:
        v = f["object_value"]
        for field, toks in list(v["rules"].items())[:30]:
            lines.append(f"| `{f['subject_key']}` | {_cell(v['kind'])} | `{field}` | {_cell(', '.join(toks))} | `{f['evidence_span']}` |")
    return "\n".join(lines) + "\n"


def rule_boundaries(tokens: List[str]) -> List[Dict[str, str]]:
    """Boundary / negative inputs from validation tokens such as `max:255`, `min_length=3`, `max(10)`, `required`, `email`."""
    cases: List[Dict[str, str]] = []
    for t in tokens:
        m = re.match(r"(max|maxlength|max_length|le|lte)\W+(-?\d+)", t, re.I)
        n = re.match(r"(min|minlength|min_length|ge|gte)\W+(-?\d+)", t, re.I)
        if m:
            v = int(m.group(2))
            cases += [{"input": f"value/length {v}", "expect": "accepted (at the maximum)"}, {"input": f"value/length {v + 1}", "expect": "rejected (beyond the maximum)"}]
        elif n:
            v = int(n.group(2))
            cases += [{"input": f"value/length {v}", "expect": "accepted (at the minimum)"}, {"input": f"value/length {v - 1}", "expect": "rejected (below the minimum)"}]
        elif t.lower() in {"required", "required=true", "nonempty"}:
            cases.append({"input": "(empty / missing)", "expect": "rejected: required"})
        elif t.lower().startswith(("email", "emailfield")):
            cases.append({"input": "not-an-email", "expect": "rejected: invalid email"})
        elif t.lower().startswith(("unique", "rule::unique")):
            cases.append({"input": "a value that already exists", "expect": "rejected: duplicate"})
        elif t.lower() in {"positive", "nonnegative"}:
            cases.append({"input": "-1", "expect": "rejected: must not be negative"})
        elif t.lower() in {"int", "integer"}:
            cases.append({"input": "1.5", "expect": "rejected: must be an integer"})
    return cases
