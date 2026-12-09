from __future__ import annotations

"""
Deterministic Magento wiring lint (stored as `lint_finding` facts, read with query_facts 'lint' / 'conformance').

Answers described real defects as normal behaviour because nothing flagged them. These checks read the repository's XML and
PHP directly at ingest; each finding cites the declaring line. Leftover copies (dot / old / backup folders) and modules that
app/etc/config.php disables are not loaded by Magento, so they are not linted.

Rules
  lint.module_duplicate        one module name declared by two module.xml files (app/code copy and vendor/ copy)
  lint.cron_duplicate_name     one cron job name declared in two places: Magento keeps one definition, the other never runs
  lint.cron_no_schedule        a project-code job with no <schedule>, no <config_path> and no crontab/<group>/jobs/<name>/schedule/cron_expr
                               default in any config.xml: it runs only if someone set the schedule in the database
  lint.cron_admin_scheduled    (info) a project-code job whose only schedule is written to the database by an admin setting
  lint.module_name_case        routes.xml / module.xml <sequence> name that differs from a declared module only by case
                               (on a case-sensitive file system the controller lookup fails)
  lint.plugin_name_collision   a project plugin declared with the same name on the same type as a vendor plugin: it REPLACES
                               the vendor plugin, which then never runs
  lint.plugin_noop             a before/after/around plugin method that cannot change anything: no throw, no state-changing
                               call, and it returns nothing new (before), the original result (after) or $proceed(...) (around)

The PHP check is a heuristic: it reports only bodies it can prove are inert (getter calls and local variables only), so a
finding is strong evidence, and silence is not proof of an effect.
"""

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from src.retrieval.evidence import code_citation
from src.retrieval.path_state import is_inactive_path

LINT_FACT_TYPE = "lint_finding"
_SKIP_DIRS = {".git", "node_modules", "generated", "var", "pub", "dev", "setup", "Test", "Tests", "tests"}
_CONFIG_MODULE = re.compile(r"['\"]([A-Za-z0-9]+_[A-Za-z0-9_]+)['\"]\s*=>\s*([01])")


@dataclass
class LintFinding:
    rule_id: str
    severity: str  # error | warning
    message: str
    path: str
    line: int
    detail: Dict[str, Any] = field(default_factory=dict)

    def span(self, commit: Optional[str]) -> str:
        return code_citation(self.path, self.line, self.line, commit)


# ----------------------------------------------------------------------------------------------------------------------
# repository scan
# ----------------------------------------------------------------------------------------------------------------------
def _xml(path: Path) -> Optional[Any]:
    from src.ingestion.wiring_common import parse_xml

    return parse_xml(path)


def _local(el: Any) -> str:
    tag = el.tag
    return tag.split("}", 1)[1] if isinstance(tag, str) and "}" in tag else (tag if isinstance(tag, str) else "")


def scan(repo_dir: Path) -> Dict[str, List[str]]:
    """Repo-relative paths of the files the rules read, by kind. Leftover copies are left out."""
    want = {"module.xml": "module", "di.xml": "di", "crontab.xml": "crontab", "routes.xml": "routes", "config.xml": "config"}
    out: Dict[str, List[str]] = {k: [] for k in want.values()}
    out["config_php"] = []
    repo_dir = Path(repo_dir)
    for dirpath, dirnames, filenames in os.walk(repo_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        rel_dir = Path(dirpath).relative_to(repo_dir).as_posix()
        for name in filenames:
            rel = name if rel_dir == "." else f"{rel_dir}/{name}"
            if rel == "app/etc/config.php":
                out["config_php"].append(rel)
                continue
            kind = want.get(name)
            if not kind or "/etc/" not in f"/{rel}" or is_inactive_path(rel):
                continue
            out[kind].append(rel)
    for k in out:
        out[k].sort()
    return out


def _modules(repo_dir: Path, files: Iterable[str]) -> Dict[str, str]:
    """{module root dir: module name} from etc/module.xml files."""
    roots: Dict[str, str] = {}
    for rel in files:
        root = _xml(repo_dir / rel)
        mod = next((e for e in (root if root is not None else []) if isinstance(e.tag, str) and _local(e) == "module"), None)
        if mod is not None and mod.get("name"):
            roots[rel[: -len("/etc/module.xml")] if rel.endswith("/etc/module.xml") else "."] = mod.get("name")
    return roots


def lint_module_duplicates(roots: Dict[str, str]) -> List[LintFinding]:
    """One module name declared by two module.xml files (for example once in app/code and once in vendor/): Magento refuses to
    start with "Module ... has been already defined", or, when one copy is not registered, it is unclear which copy runs."""
    by_name: Dict[str, List[str]] = {}
    for root, name in roots.items():
        by_name.setdefault(name, []).append(root)
    out: List[LintFinding] = []
    for name, dirs in sorted(by_name.items()):
        if len(dirs) < 2:
            continue
        for d in sorted(dirs):
            out.append(LintFinding(
                "lint.module_duplicate", "error",
                f"Module '{name}' is declared {len(dirs)} times ({', '.join(sorted(dirs))}). Only one copy can be registered: "
                "its events, plugins and cron jobs are duplicated in the code, and it is unclear which copy runs.",
                f"{d}/etc/module.xml" if d != "." else "etc/module.xml", 1, {"module": name, "copies": sorted(dirs)},
            ))
    return out


def _module_for(rel: str, roots: Dict[str, str]) -> Optional[str]:
    p = rel
    while "/" in p:
        p = p.rsplit("/", 1)[0]
        if p in roots:
            return roots[p]
    return None


def _disabled(repo_dir: Path, files: List[str]) -> Set[str]:
    if not files:
        return set()
    text = (repo_dir / files[0]).read_text(encoding="utf-8", errors="replace")
    return {m for m, flag in _CONFIG_MODULE.findall(text) if flag == "0"}


# ----------------------------------------------------------------------------------------------------------------------
# cron
# ----------------------------------------------------------------------------------------------------------------------
def _cron_config_defaults(repo_dir: Path, config_files: List[str]) -> Set[Tuple[str, str]]:
    """(group, job) pairs that get a schedule from a config.xml default: crontab/<group>/jobs/<job>/schedule/cron_expr."""
    found: Set[Tuple[str, str]] = set()
    for rel in config_files:
        root = _xml(repo_dir / rel)
        if root is None:
            continue
        for crontab in root.iter("crontab"):
            for group in crontab:
                if not isinstance(group.tag, str):
                    continue
                jobs = next((j for j in group if isinstance(j.tag, str) and _local(j) == "jobs"), None)
                for job in (jobs if jobs is not None else []):
                    if not isinstance(job.tag, str):
                        continue
                    if any(_local(e) in {"cron_expr", "config_path"} for e in job.iter() if isinstance(e.tag, str)):
                        found.add((_local(group), _local(job)))
    return found


def _schedule_written_in_module(repo_dir: Path, crontab_rel: str, group: str, job: str) -> Optional[Tuple[str, int]]:
    """(path, line) where the job's own module mentions `jobs/<job>/schedule` (typically an admin backend model that writes the
    cron expression when the setting is saved), else None."""
    module_dir = repo_dir / crontab_rel.split("/etc/")[0]
    needle = f"jobs/{job}/schedule"
    for path in sorted(module_dir.rglob("*.php"))[:2000] + sorted(module_dir.rglob("*.xml"))[:500]:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        pos = text.find(needle)
        if pos != -1:
            return path.relative_to(repo_dir).as_posix(), text[:pos].count("\n") + 1
    return None


def lint_cron(repo_dir: Path, files: List[str], config_files: List[str], live: Any) -> List[LintFinding]:
    jobs: Dict[str, List[Dict[str, Any]]] = {}
    defaults = _cron_config_defaults(repo_dir, [f for f in config_files if live(f)])
    out: List[LintFinding] = []
    for rel in files:
        if not live(rel):
            continue
        root = _xml(repo_dir / rel)
        if root is None:
            continue
        for group in root.iter("group"):
            gid = group.get("id") or "default"
            for job in group.iter("job"):
                name = job.get("name")
                if not name:
                    continue
                line = int(getattr(job, "sourceline", 1) or 1)
                has_schedule = any(_local(e) in {"schedule", "config_path"} and (e.text or "").strip() for e in job if isinstance(e.tag, str))
                jobs.setdefault(name, []).append({"path": rel, "line": line, "group": gid, "instance": job.get("instance"), "method": job.get("method")})
                if has_schedule or (gid, name) in defaults or not rel.startswith(("app/code/", "app/design/")):
                    continue
                writer = _schedule_written_in_module(repo_dir, rel, gid, name)
                if writer:
                    out.append(LintFinding(
                        "lint.cron_admin_scheduled", "info",
                        f"Cron job '{name}' (group {gid}) has NO default schedule: no <schedule> in crontab.xml and no cron_expr in "
                        f"config.xml. Its schedule is written to the database by {writer[0]}:{writer[1]} when an admin saves the "
                        "related setting; until then it does not run. Do not describe a default schedule for it.",
                        rel, line, {"job": name, "group": gid, "schedule_writer": f"{writer[0]}:{writer[1]}"},
                    ))
                else:
                    out.append(LintFinding(
                        "lint.cron_no_schedule", "warning",
                        f"Cron job '{name}' (group {gid}) has no <schedule>, no <config_path> and no cron_expr default in any config.xml: "
                        "it never runs unless a schedule is set in the database (core_config_data crontab/"
                        f"{gid}/jobs/{name}/schedule/cron_expr).",
                        rel, line, {"job": name, "group": gid, "instance": job.get("instance"), "method": job.get("method")},
                    ))
    for name, decls in jobs.items():
        if len(decls) < 2:
            continue
        where = "; ".join(f"{d['path']}:{d['line']} ({d['instance']}::{d['method'] or 'execute'})" for d in decls)
        if len({d["instance"] for d in decls}) == 1:
            where += " - the same class each time, so this is one module installed twice (see lint.module_duplicate)"
        for d in decls:
            out.append(LintFinding(
                "lint.cron_duplicate_name", "error",
                f"Cron job name '{name}' is declared {len(decls)} times ({where}). Magento keys jobs by name, so one definition "
                "replaces the other and only one instance/method runs.",
                d["path"], d["line"], {"job": name, "declarations": decls},
            ))
    return out


# ----------------------------------------------------------------------------------------------------------------------
# module name case
# ----------------------------------------------------------------------------------------------------------------------
def lint_module_case(repo_dir: Path, routes: List[str], module_xmls: List[str], declared: Set[str], live: Any) -> List[LintFinding]:
    lower = {m.lower(): m for m in declared}
    out: List[LintFinding] = []

    def check(rel: str, el: Any, where: str) -> None:
        name = el.get("name") or ""
        real = lower.get(name.lower())
        if name and real and real != name:
            out.append(LintFinding(
                "lint.module_name_case", "error",
                f"{where} names module '{name}' but the module is declared as '{real}'. Module names are case-sensitive: "
                "on Linux the class lookup for this name fails (for a route: the controllers are not found).",
                rel, int(getattr(el, "sourceline", 1) or 1), {"written": name, "declared": real},
            ))

    for rel in routes:
        if not live(rel):
            continue
        root = _xml(repo_dir / rel)
        if root is None:
            continue
        for route in root.iter("route"):
            for el in route:
                if isinstance(el.tag, str) and _local(el) == "module":
                    check(rel, el, f"routes.xml route '{route.get('id')}'")
    for rel in module_xmls:
        if not live(rel):
            continue
        root = _xml(repo_dir / rel)
        if root is None:
            continue
        for seq in root.iter("sequence"):
            for el in seq:
                if isinstance(el.tag, str) and _local(el) == "module":
                    check(rel, el, "module.xml <sequence>")
    return out


# ----------------------------------------------------------------------------------------------------------------------
# plugins
# ----------------------------------------------------------------------------------------------------------------------
def _area(rel: str) -> str:
    parts = rel.split("/")
    return parts[-2] if len(parts) >= 3 and parts[-3] == "etc" else "global"


def _plugin_decls(repo_dir: Path, files: List[str], live: Any) -> List[Dict[str, Any]]:
    decls: List[Dict[str, Any]] = []
    for rel in files:
        if not live(rel):
            continue
        root = _xml(repo_dir / rel)
        if root is None:
            continue
        for t in root.iter("type"):
            tname = (t.get("name") or "").lstrip("\\")
            for p in t:
                if isinstance(p.tag, str) and _local(p) == "plugin" and p.get("name"):
                    decls.append({
                        "type": tname, "name": p.get("name"), "class": (p.get("type") or "").lstrip("\\") or None,
                        "disabled": (p.get("disabled") or "").lower() == "true", "path": rel, "area": _area(rel),
                        "line": int(getattr(p, "sourceline", 1) or 1),
                    })
    return decls


def lint_plugin_collisions(decls: List[Dict[str, Any]]) -> List[LintFinding]:
    by_key: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for d in decls:
        by_key.setdefault((d["type"], d["name"]), []).append(d)
    out: List[LintFinding] = []
    for (tname, pname), ds in by_key.items():
        vendor = [d for d in ds if d["path"].startswith("vendor/") and d["class"]]
        project = [d for d in ds if d["path"].startswith(("app/code/", "app/design/")) and d["class"] and not d["disabled"]]
        for d in project:
            for v in vendor:
                if v["class"] == d["class"]:
                    continue
                out.append(LintFinding(
                    "lint.plugin_name_collision", "warning",
                    f"Plugin '{pname}' on {tname} in {d['path']} uses the same name as the vendor plugin declared at "
                    f"{v['path']}:{v['line']} ({v['class']}). Magento merges plugins by name, so {d['class']} REPLACES "
                    f"{v['class']}: the vendor plugin no longer runs.",
                    d["path"], d["line"], {"type": tname, "plugin": pname, "project_class": d["class"], "vendor_class": v["class"],
                                           "vendor_declaration": f"{v['path']}:{v['line']}"},
                ))
    return out


# Magento calls only PUBLIC interceptor methods; `afterwards()` is not one (the suffix must start with an upper-case letter).
_METHOD = re.compile(r"\bpublic\s+(?:static\s+)?function\s+(before|after|around)([A-Z][A-Za-z0-9_]*)\s*\(")
_READ_PREFIX = ("get", "is", "has", "can", "should", "to", "count", "contains", "exists")
_SAFE_FUNCS = {
    "if", "elseif", "while", "for", "foreach", "switch", "array", "list", "isset", "empty", "return", "function", "fn", "match",
    "catch", "count", "in_array", "is_array", "is_null", "is_string", "is_int", "is_numeric", "is_object", "strtolower",
    "strtoupper", "trim", "array_key_exists", "__", "sprintf", "strlen", "intval", "floatval", "boolval", "strval", "print_r",
}


def _strip_comments(code: str) -> str:
    code = re.sub(r"/\*.*?\*/", " ", code, flags=re.S)
    return re.sub(r"(^|\s)(//|#)[^\n]*", r"\1", code)


def _balanced(text: str, start: int, open_ch: str, close_ch: str) -> int:
    """Index just past the bracket that closes text[start] (== open_ch); -1 when unbalanced."""
    depth = 0
    quote = None
    i = start
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = None
        elif c in "'\"":
            quote = c
        elif c == open_ch:
            depth += 1
        elif c == close_ch:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return -1


def interceptor_noops(php: str) -> List[Dict[str, Any]]:
    """[{method, kind, line}] for the before/after/around methods of `php` that provably change nothing."""
    code = _strip_comments(php)
    out: List[Dict[str, Any]] = []
    for m in _METHOD.finditer(code):
        kind = m.group(1)
        p_open = m.end() - 1
        p_close = _balanced(code, p_open, "(", ")")
        if p_close < 0:
            continue
        params = [p for p in re.findall(r"\$([A-Za-z_]\w*)\s*(?:=[^,]*)?(?:,|$)", code[p_open + 1 : p_close - 1] + ",")]
        b_open = code.find("{", p_close)
        if b_open < 0 or ";" in code[p_close:b_open]:
            continue
        b_close = _balanced(code, b_open, "{", "}")
        if b_close < 0:
            continue
        body = code[b_open + 1 : b_close - 1].strip()
        if _inert(kind, body, params):
            out.append({"method": f"{kind}{m.group(2)}", "kind": kind})
    return out


def _inert(kind: str, body: str, params: List[str]) -> bool:
    if re.search(r"\bthrow\b|\bnew\b\s+\\?\w*Exception|\bexit\b|\bdie\b|\becho\b|\bprint\b|\binclude\b|\brequire\b|\byield\b", body):
        return False
    if re.search(r"\$this\s*->|\bstatic::|\bself::\w+\s*\(|\$GLOBALS|\$_(SESSION|COOKIE|SERVER|POST|GET)", body):
        return False
    if re.search(r"->\s*\w+\s*(\[[^\]]*\])?\s*(=(?!=|>)|\.=|\+=|-=|\+\+|--)", body):  # writes a property
        return False
    for call in re.finditer(r"->\s*([A-Za-z_]\w*)\s*\(", body):
        if not call.group(1).lower().startswith(_READ_PREFIX):
            return False
    if re.search(r"\b[A-Za-z_][\w\\]*::[A-Za-z_]\w*\s*\(", body):  # static call
        return False
    for fn in re.finditer(r"(?<![>:\w$\\])([A-Za-z_]\w*)\s*\(", body):  # plain function call ($proceed(...) is a variable)
        if fn.group(1).lower() not in _SAFE_FUNCS:
            return False
    returns = [r.strip() for r in re.findall(r"\breturn\b([^;]*);", body)]
    if kind == "before":
        return all(r in ("", "null", "NULL") for r in returns)
    if kind == "after":
        result = params[1] if len(params) > 1 else None
        return bool(result) and bool(returns) and all(r == f"${result}" for r in returns) and _only_reads_and(body, result)
    if kind == "around":
        proceed = params[1] if len(params) > 1 else None
        if not proceed:
            return False
        rest = params[2:]
        compact = re.sub(r"\s+", "", body)
        ok_args = {",".join(f"${p}" for p in rest), "...func_get_args()", ""}
        m = re.fullmatch(r"return\$" + re.escape(proceed) + r"\((.*)\);", compact)
        if m and (m.group(1) in ok_args or m.group(1).startswith("...$")):
            return True
        return False
    return False


def _only_reads_and(body: str, result: str) -> bool:
    """An after-plugin that returns $result unchanged is inert only if nothing assigns to $result first."""
    return not re.search(r"\$" + re.escape(result) + r"(\s*\[[^\]]*\])*\s*(=(?!=|>)|\.=|\+=|-=)|&\s*\$" + re.escape(result) + r"\b", body)


def _class_file(cls: str, repo_dir: Path) -> Optional[str]:
    parts = (cls or "").lstrip("\\").split("\\")
    if len(parts) < 3:
        return None
    rel = "app/code/" + "/".join(parts) + ".php"
    return rel if (repo_dir / rel).is_file() else None


def lint_plugin_noops(repo_dir: Path, decls: List[Dict[str, Any]]) -> List[LintFinding]:
    out: List[LintFinding] = []
    seen: Set[str] = set()
    for d in decls:
        if d["disabled"] or not d["class"] or not d["path"].startswith(("app/code/", "app/design/")):
            continue
        rel = _class_file(d["class"], repo_dir)
        if not rel or rel in seen or is_inactive_path(rel):
            continue
        seen.add(rel)
        php = (repo_dir / rel).read_text(encoding="utf-8", errors="replace")
        for n in interceptor_noops(php):
            line = _find_line(php, n["method"])
            out.append(LintFinding(
                "lint.plugin_noop", "warning",
                f"{d['class']}::{n['method']} (plugin '{d['name']}' on {d['type']}) has no effect: it throws nothing, calls only "
                "getters and " + {"before": "returns no new arguments", "after": "returns the original result",
                                  "around": "only returns $proceed(...)"}[n["kind"]] + ". The interception does nothing.",
                rel, line, {"plugin": d["name"], "type": d["type"], "class": d["class"], "method": n["method"],
                            "declared_at": f"{d['path']}:{d['line']}"},
            ))
    return out


def _find_line(php: str, method: str) -> int:
    m = re.search(r"function\s+" + re.escape(method) + r"\s*\(", php)
    return php[: m.start()].count("\n") + 1 if m else 1


# ----------------------------------------------------------------------------------------------------------------------
# entry points
# ----------------------------------------------------------------------------------------------------------------------
def lint_repo(repo_dir: Path) -> Dict[str, Any]:
    repo_dir = Path(repo_dir)
    files = scan(repo_dir)
    roots = _modules(repo_dir, files["module"])
    disabled = _disabled(repo_dir, files["config_php"])

    def live(rel: str) -> bool:
        return not is_inactive_path(rel) and _module_for(rel, roots) not in disabled

    decls = _plugin_decls(repo_dir, files["di"], live)
    findings = (
        lint_module_duplicates(roots)
        + lint_cron(repo_dir, files["crontab"], files["config"], live)
        + lint_module_case(repo_dir, files["routes"], files["module"], set(roots.values()), live)
        + lint_plugin_collisions(decls)
        + lint_plugin_noops(repo_dir, decls)
    )
    # A plugin that replaces a vendor plugin AND does nothing removes the vendor behaviour silently: raise both to error.
    noop_classes = {f.detail.get("class") for f in findings if f.rule_id == "lint.plugin_noop"}
    for f in findings:
        if f.rule_id == "lint.plugin_name_collision" and f.detail.get("project_class") in noop_classes:
            f.severity = "error"
            f.message += " The replacing plugin is a no-op (see lint.plugin_noop), so the vendor behaviour is removed entirely."
        if f.rule_id == "lint.plugin_noop" and any(
            g.rule_id == "lint.plugin_name_collision" and g.detail.get("project_class") == f.detail.get("class") for g in findings
        ):
            f.severity = "error"
    by_rule: Dict[str, int] = {}
    for f in findings:
        by_rule[f.rule_id] = by_rule.get(f.rule_id, 0) + 1
    return {"findings": findings, "by_rule": by_rule, "modules": len(roots), "disabled_modules": sorted(disabled)}


def fact_rows(project_id: str, snapshot_id: int, commit: Optional[str], findings: List[LintFinding]) -> List[Dict[str, Any]]:
    rows = []
    for f in findings:
        span = f.span(commit)
        sig = f"{project_id}|{snapshot_id}|{f.rule_id}|{span}|{json.dumps(f.detail, sort_keys=True, default=str)}"
        rows.append({
            "fact_id": "fact_lint_" + hashlib.sha256(sig.encode()).hexdigest()[:18], "project_id": project_id, "snapshot_id": snapshot_id,
            "fact_type": LINT_FACT_TYPE, "subject_key": f.rule_id, "predicate": f.severity,
            "object_value": {"message": f.message, "detail": f.detail, "rule_source": "src/ingestion/magento_lint.py"},
            "evidence_unit_id": None, "evidence_span": span, "confidence_tag": "EXTRACTED", "scope": "lint",
        })
    return rows


def run_lint(project_id: str, settings: Any = None) -> Dict[str, Any]:
    """Lint the active snapshot's repository and replace that snapshot's lint facts. Never raises (ingest step)."""
    from src.config import get_settings
    from src.db.repository import KnowledgeRepository
    from src.ingestion import lifecycle as lc
    from src.ingestion.git_ingestor import _run_git

    settings = settings or get_settings()
    try:
        repo = KnowledgeRepository(settings.database_url)
        with repo.connect() as conn:
            snap = lc.active_snapshot(conn, project_id)
            if snap is None:
                return {"status": "no_active_snapshot"}
            with conn.cursor() as cur:
                cur.execute("SELECT commit_sha FROM knowledge_units WHERE project_id = %s AND snapshot_id = %s AND commit_sha IS NOT NULL LIMIT 1",
                            (project_id, snap))
                row = cur.fetchone()
            commit = row["commit_sha"] if row else None
            repo_dir = settings.raw_dir / project_id / "git_mirror"
            if not (repo_dir / "app").is_dir():
                return {"status": "not_magento_or_no_mirror"}
            head = None
            try:
                head = _run_git(["rev-parse", "HEAD"], cwd=repo_dir).strip()
            except Exception:
                pass
            if commit and head and not head.startswith(commit[:10]) and not commit.startswith(head[:10]):
                return {"status": "skipped", "reason": f"mirror is at {head[:10]}, the active snapshot at {commit[:10]}: lint would cite the wrong lines"}
            res = lint_repo(repo_dir)
            rows = fact_rows(project_id, int(snap), commit, res["findings"])
            with conn.cursor() as cur:
                cur.execute("DELETE FROM facts WHERE project_id = %s AND snapshot_id = %s AND fact_type = %s", (project_id, int(snap), LINT_FACT_TYPE))
            conn.commit()
            repo.insert_facts(conn, rows)
        return {"status": "ok", "snapshot_id": int(snap), "findings": len(rows), "by_rule": res["by_rule"]}
    except Exception as exc:
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
