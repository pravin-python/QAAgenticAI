from __future__ import annotations

"""
Conformance Runner: check a project against the APPROVED rules of its framework pack.

Only rules that are verified (quote found in a stored official page) and approved by a person are run. Each rule
carries a `check` that tells the runner how to test it, all deterministic and pinned to the active snapshot:

  {"kind": "regex",       "pattern": "ObjectManager::getInstance", "paths": ["*.php"], "exclude_paths": ["*/Test/*"]}
  {"kind": "graph_query", "edge_kind": "plugin_around", "scope": "global", "dst_like": "%Save%"}
  {"kind": "linter",      "command": ["phpcs", "--standard=Magento2", "--report=json", "app/code"], "format": "phpcs-json"}
  {"kind": "manual"}      (listed for a reviewer; never evaluated)

Every finding names the rule id, cites the project span as `path:line@commit`, and carries the pack rule's source page,
so the framework claim and the project claim stay separate citations. Findings are `EXTRACTED`: a tool found them,
not a model.
"""

import fnmatch
import hashlib
import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from src.config import AppSettings, get_settings
from src.db.repository import KnowledgeRepository
from src.frameworks.pack import active_rules
from src.frameworks.pack_index import packs_for_project
from src.frameworks.registry import pack_dir

DEFAULT_LINTERS = {"phpcs", "phpstan", "eslint", "ruff", "flake8", "stylelint"}
LINTER_TIMEOUT = 180
MAX_FINDINGS_PER_RULE = 200


@dataclass
class Finding:
    rule_id: str
    severity: str
    message: str
    path: Optional[str]
    line: Optional[int]
    commit: Optional[str]
    rule_source: str
    detail: Dict[str, Any] = field(default_factory=dict)

    @property
    def span(self) -> str:
        if not self.path:
            return "project"
        loc = f"{self.path}:{self.line}" if self.line else self.path
        return f"{loc}@{(self.commit or '')[:10]}" if self.commit else loc


def _matches(path: str, patterns: List[str]) -> bool:
    return any(fnmatch.fnmatch(path, p) or fnmatch.fnmatch(path.rsplit("/", 1)[-1], p) for p in patterns)


# ---------------------------------------------------------------------------
# checks
# ---------------------------------------------------------------------------
def _check_regex(conn: Any, project_id: str, snap: int, rule: Dict[str, Any], commit: Optional[str]) -> List[Finding]:
    """Scan every file of the snapshot as it was at its commit (git show, never the working tree)."""
    from src.ingestion import lifecycle as lc

    check = rule["check"]
    try:
        pattern = re.compile(check["pattern"])
    except (re.error, KeyError) as exc:
        raise ValueError(f"invalid regex check: {exc}")
    include, exclude = list(check.get("paths") or ["*"]), list(check.get("exclude_paths") or [])
    out: List[Finding] = []
    for node in sorted(lc._file_nodes(conn, project_id, snap), key=lambda n: n["source_path"]):
        path = node["source_path"]
        if not _matches(path, include) or (exclude and _matches(path, exclude)):
            continue
        text = lc._git_text(project_id, node["commit_sha"], path)
        for number, line in enumerate((text or "").splitlines(), start=1):
            if pattern.search(line):
                out.append(Finding(rule["id"], rule["severity"], rule["text"], path, number, node["commit_sha"] or commit,
                                   rule["source_url"], {"match": line.strip()[:200]}))
                if len(out) >= MAX_FINDINGS_PER_RULE:
                    return out
    return out


def _check_graph(cur: Any, project_id: str, snap: int, rule: Dict[str, Any], commit: Optional[str]) -> List[Finding]:
    check = rule["check"]
    if not check.get("edge_kind"):
        raise ValueError("graph_query check needs edge_kind")
    sql = (
        "SELECT e.edge_kind, e.scope, e.evidence_span, s.name AS src_name, d.name AS dst_name FROM kg_edges e "
        "JOIN kg_nodes s ON s.project_id = e.project_id AND s.snapshot_id = e.snapshot_id AND s.node_id = e.src_node_id "
        "JOIN kg_nodes d ON d.project_id = e.project_id AND d.snapshot_id = e.snapshot_id AND d.node_id = e.dst_node_id "
        "WHERE e.project_id = %s AND e.snapshot_id = %s AND e.edge_kind = %s"
    )
    params: List[Any] = [project_id, snap, check["edge_kind"]]
    for key, column in (("scope", "e.scope = %s"), ("src_like", "s.name LIKE %s"), ("dst_like", "d.name LIKE %s")):
        if check.get(key):
            sql += f" AND {column}"
            params.append(check[key])
    cur.execute(sql + f" ORDER BY s.name, d.name LIMIT {MAX_FINDINGS_PER_RULE}", params)
    out: List[Finding] = []
    for row in cur.fetchall():
        m = re.match(r"^(.*?):(\d+)@(\w+)$", row["evidence_span"] or "")
        path, line, c = (m.group(1), int(m.group(2)), m.group(3)) if m else (None, None, commit)
        out.append(Finding(rule["id"], rule["severity"], rule["text"], path, line, c, rule["source_url"],
                           {"edge_kind": row["edge_kind"], "scope": row["scope"], "src": row["src_name"], "dst": row["dst_name"]}))
    return out


def _parse_linter(fmt: str, stdout: str, rule: Dict[str, Any], commit: Optional[str]) -> List[Finding]:
    out: List[Finding] = []
    if fmt == "phpcs-json":
        data = json.loads(stdout or "{}")
        for path, info in (data.get("files") or {}).items():
            for msg in info.get("messages", []):
                out.append(Finding(rule["id"], rule["severity"], rule["text"], path.replace("\\", "/").lstrip("./"), msg.get("line"), commit,
                                   rule["source_url"], {"linter_message": msg.get("message"), "source": msg.get("source")}))
    elif fmt == "eslint-json":
        for entry in json.loads(stdout or "[]"):
            for msg in entry.get("messages", []):
                out.append(Finding(rule["id"], rule["severity"], rule["text"], entry.get("filePath", "").replace("\\", "/"), msg.get("line"), commit,
                                   rule["source_url"], {"linter_message": msg.get("message"), "source": msg.get("ruleId")}))
    elif fmt == "lines":  # path:line: message
        for line in (stdout or "").splitlines():
            m = re.match(r"^(.+?):(\d+)(?::\d+)?:\s*(.*)$", line)
            if m:
                out.append(Finding(rule["id"], rule["severity"], rule["text"], m.group(1).replace("\\", "/"), int(m.group(2)), commit,
                                   rule["source_url"], {"linter_message": m.group(3)}))
    else:
        raise ValueError(f"unknown linter format '{fmt}'")
    return out[:MAX_FINDINGS_PER_RULE]


def _check_linter(rule: Dict[str, Any], repo_dir: Any, commit: Optional[str], allowed: set) -> Any:
    """Returns a list of findings, or a string explaining why the linter was skipped."""
    cmd = list(rule["check"].get("command") or [])
    if not cmd:
        raise ValueError("linter check needs a command")
    exe = cmd[0]
    if exe not in allowed:
        return f"skipped: '{exe}' is not in the allowed linter list ({', '.join(sorted(allowed))})"
    if shutil.which(exe) is None:
        return f"skipped: '{exe}' is not installed"
    if not repo_dir or not repo_dir.exists():
        return "skipped: the repository mirror is not on disk"
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo_dir), capture_output=True, text=True).stdout.strip()
    if commit and head and not head.startswith(commit[:10]):
        return f"skipped: the mirror is at {head[:10]}, not the snapshot commit {commit[:10]}"
    proc = subprocess.run(cmd, cwd=str(repo_dir), capture_output=True, text=True, timeout=LINTER_TIMEOUT, shell=False)
    return _parse_linter(rule["check"].get("format", "lines"), proc.stdout, rule, commit)


# ---------------------------------------------------------------------------
# runner
# ---------------------------------------------------------------------------
def evaluate_rules(conn: Any, project_id: str, snap: int, commit: Optional[str], rules: List[Dict[str, Any]], repo_dir: Any = None,
                   run_linters: bool = True, allowed_linters: Optional[set] = None) -> Dict[str, Any]:
    allowed = set(allowed_linters or DEFAULT_LINTERS)
    results: List[Dict[str, Any]] = []
    findings: List[Finding] = []
    for rule in rules:
        kind = (rule.get("check") or {}).get("kind", "manual")
        entry = {"rule_id": rule["id"], "kind": kind, "severity": rule.get("severity", "warn"), "text": rule["text"], "status": "passed", "findings": 0}
        rule = {**rule, "severity": rule.get("severity", "warn")}
        try:
            if kind == "regex":
                found = _check_regex(conn, project_id, snap, rule, commit)
            elif kind == "graph_query":
                with conn.cursor() as cur:
                    found = _check_graph(cur, project_id, snap, rule, commit)
            elif kind == "linter":
                if not run_linters:
                    entry["status"], entry["note"] = "skipped", "linters were not requested"
                    results.append(entry)
                    continue
                found = _check_linter(rule, repo_dir, commit, allowed)
                if isinstance(found, str):
                    entry["status"], entry["note"] = "skipped", found
                    results.append(entry)
                    continue
            else:
                entry["status"] = "manual"
                results.append(entry)
                continue
        except Exception as exc:
            entry["status"], entry["note"] = "error", f"{type(exc).__name__}: {exc}"
            results.append(entry)
            continue
        entry["findings"] = len(found)
        entry["status"] = "failed" if found else "passed"
        findings.extend(found)
        results.append(entry)
    return {"rules": results, "findings": findings}


def _fact_rows(project_id: str, snap: int, findings: List[Finding], framework: str, version: str) -> List[Dict[str, Any]]:
    rows = []
    for f in findings:
        sig = f"{project_id}|{f.rule_id}|{f.path}|{f.line}|{json.dumps(f.detail, sort_keys=True, default=str)}"
        rows.append({
            "fact_id": "fact_conf_" + hashlib.sha256(sig.encode()).hexdigest()[:18], "project_id": project_id, "snapshot_id": snap,
            "fact_type": "conformance_finding", "subject_key": f.rule_id, "predicate": f.severity,
            "object_value": {"message": f.message, "framework": framework, "version": version, "rule_source": f.rule_source, "detail": f.detail},
            "evidence_unit_id": None, "evidence_span": f.span, "confidence_tag": "EXTRACTED", "scope": "conformance",
        })
    return rows


def _page(project_id: str, commit: Optional[str], packs: List[Dict[str, Any]], results: List[Dict[str, Any]], findings: List[Finding]) -> str:
    lines = [
        "---", f"id: customizations-conformance", f"project_id: {project_id}", "type: architecture", "status: verified",
        f"commit: {(commit or 'unknown')[:10]}", f"generated_at: {datetime.now(timezone.utc).isoformat(timespec='seconds')}", "---",
        "# Conformance against framework rules", "",
        "Generated by the Conformance Runner from **approved, verified** framework rules. Each finding cites the project span; "
        "the framework claim cites the rule's stored official page. Never edited by hand.", "",
        "## Packs checked", *[f"- {p['framework']} {p['version']} (`{p['pack_project_id']}`)" for p in packs], "",
        "## Rules", "", "| Rule | Kind | Result | Findings |", "|---|---|---|---|",
    ]
    for r in results:
        note = f" ({r['note']})" if r.get("note") else ""
        lines.append(f"| `{r['rule_id']}` | {r['kind']} | {r['status']}{note} | {r['findings']} |")
    lines += ["", "## Findings", ""]
    if not findings:
        lines.append("_No findings._")
    for f in findings[:500]:
        lines.append(f"- **{f.severity}** `{f.rule_id}`: {f.message} — `[{f.span}]`  \n  Rule source: {f.rule_source}")
    return "\n".join(lines) + "\n"


def run_conformance(project_id: str, settings: Optional[AppSettings] = None, run_linters: bool = False, allowed_linters: Optional[set] = None,
                    write_wiki: bool = True) -> Dict[str, Any]:
    """Check the active snapshot of a project against the approved rules of every framework pack it uses."""
    from src.ingestion import lifecycle as lc
    from src.ingestion.wiki_compiler import WikiCompiler

    settings = settings or get_settings()
    packs = packs_for_project(project_id, settings)
    if not packs:
        return {"project_id": project_id, "status": "no_framework_detected", "rules_checked": 0, "findings": 0}
    repo = KnowledgeRepository(settings.database_url)
    all_results: List[Dict[str, Any]] = []
    all_findings: List[Finding] = []
    rows: List[Dict[str, Any]] = []
    with repo.connect() as conn:
        snap = lc.active_snapshot(conn, project_id)
        if snap is None:
            return {"project_id": project_id, "status": "no_active_snapshot", "rules_checked": 0, "findings": 0}
        with conn.cursor() as cur:
            cur.execute("SELECT commit_sha FROM knowledge_units WHERE project_id = %s AND snapshot_id = %s AND commit_sha IS NOT NULL LIMIT 1", (project_id, snap))
            row = cur.fetchone()
        commit = row["commit_sha"] if row else None
        repo_dir = settings.raw_dir / project_id / "git_mirror"
        for p in packs:
            rules = active_rules(pack_dir(p["framework"], p["version"], settings))
            outcome = evaluate_rules(conn, project_id, snap, commit, rules, repo_dir=repo_dir, run_linters=run_linters, allowed_linters=allowed_linters)
            all_results += outcome["rules"]
            all_findings += outcome["findings"]
            rows += _fact_rows(project_id, snap, outcome["findings"], p["framework"], p["version"])
        with conn.cursor() as cur:  # replace the previous run's findings for this snapshot
            cur.execute("DELETE FROM facts WHERE project_id = %s AND fact_type = 'conformance_finding'", (project_id,))
        conn.commit()
        repo.insert_facts(conn, rows)
        lc.append_event(conn, project_id, "conformance_run", project_id,
                        {"rules": len(all_results), "findings": len(all_findings), "packs": [p["pack_project_id"] for p in packs]})
    wiki_file = None
    if write_wiki:
        compiler = WikiCompiler(settings.wiki_dir / project_id)
        wiki_file = "customizations/conformance.md"
        compiler._write_file(wiki_file, _page(project_id, commit, packs, all_results, all_findings))
    by_status: Dict[str, int] = {}
    for r in all_results:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    return {"project_id": project_id, "status": "ok", "commit": commit, "packs": [p["pack_project_id"] for p in packs],
            "rules_checked": len(all_results), "rules_by_status": by_status, "rules": all_results, "findings": len(all_findings), "wiki_file": wiki_file,
            "active_rules": sum(len(active_rules(pack_dir(p["framework"], p["version"], settings))) for p in packs)}
