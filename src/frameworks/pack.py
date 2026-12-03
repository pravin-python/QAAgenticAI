from __future__ import annotations

"""
Framework pack: files on disk, the verifier gate, and human approval of rules.

A pack is written from a `PackDraft` (proposed by the Pack Synthesizer agent). Nothing in a draft is
trusted: the verifier checks every quote against the stored official page, and a rule only becomes
active after a person approves it. Agents may propose; code decides.
"""

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml
from pydantic import BaseModel, Field, ValidationError

from src.frameworks.checks import suggest_check, validate_check
from src.frameworks.snapshots import SnapshotStore

ARTICLE_DIRS = ("architecture", "standards", "wiring", "customization", "testing", "security", "upgrade")
SEVERITIES = ("info", "warn", "error")


class Quote(BaseModel):
    url: str
    quote: str


class Rule(BaseModel):
    id: str
    topic: str = ""
    text: str
    severity: str = "warn"
    applies_to: str = ""  # version or range the page says the rule applies to
    source_url: str
    quote: str
    check: Dict[str, Any] = Field(default_factory=dict)  # {"kind": "linter|graph_query|manual", ...}
    status: str = "proposed"  # proposed | approved | rejected
    verified: bool = False
    approved_by: Optional[str] = None
    approved_at: Optional[str] = None


class Article(BaseModel):
    path: str
    title: str
    body: str
    evidence: List[Quote] = Field(default_factory=list)
    verified: bool = False


class WiringEntry(BaseModel):
    file_pattern: str
    purpose: str
    syntax_example: str = ""
    merge_order: str = ""
    source_url: str
    quote: str
    verified: bool = False


class GlossaryTerm(BaseModel):
    term: str
    definition: str
    components: List[str] = Field(default_factory=list)
    source_url: str = ""
    quote: str = ""
    verified: bool = False


class Oracle(BaseModel):
    command: str
    purpose: str
    source_url: str
    quote: str
    verified: bool = False


class PackDraft(BaseModel):
    articles: List[Article] = Field(default_factory=list)
    rules: List[Rule] = Field(default_factory=list)
    wiring: List[WiringEntry] = Field(default_factory=list)
    glossary: List[GlossaryTerm] = Field(default_factory=list)
    oracles: List[Oracle] = Field(default_factory=list)


@dataclass
class VerifyReport:
    ok: bool
    errors: List[str] = field(default_factory=list)
    counts: Dict[str, int] = field(default_factory=dict)


# A pack is "verified" (reusable) when at least this share of its checkable items matched a stored page.
# Items that did not match stay in the pack flagged as unverified; rules that did not match cannot be approved.
MIN_VERIFIED_SHARE = 0.5


def _status_from_counts(counts: Dict[str, int], parse_errors: int = 0) -> bool:
    total = counts.get("rules", 0) + counts.get("articles", 0) + counts.get("wiring", 0) + counts.get("oracles", 0)
    good = counts.get("rules_verified", 0) + counts.get("articles_verified", 0) + counts.get("wiring_verified", 0) + counts.get("oracles_verified", 0)
    return parse_errors == 0 and total > 0 and good / total >= MIN_VERIFIED_SHARE


# ---------------------------------------------------------------------------
# Parsing a model's draft
# ---------------------------------------------------------------------------
def extract_json_object(text: str) -> Optional[Dict[str, Any]]:
    """Find the first balanced {...} object in model output (handles ``` fences and prose around it)."""
    if not text:
        return None
    cleaned = re.sub(r"```(?:json)?", "", text)
    start = cleaned.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(cleaned)):
            ch = cleaned[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(cleaned[start : i + 1])
                        if isinstance(obj, dict):
                            return obj
                    except json.JSONDecodeError:
                        pass
                    break
        start = cleaned.find("{", start + 1)
    return None


def parse_draft(model_output: str) -> Tuple[PackDraft, List[str]]:
    """Validate item by item so one malformed rule does not discard the rest."""
    errors: List[str] = []
    obj = extract_json_object(model_output)
    if obj is None:
        return PackDraft(), ["synthesizer output contained no JSON object"]
    kinds = {"articles": Article, "rules": Rule, "wiring": WiringEntry, "glossary": GlossaryTerm, "oracles": Oracle}
    parsed: Dict[str, list] = {}
    for key, model in kinds.items():
        items = obj.get(key) or []
        good = []
        if not isinstance(items, list):
            errors.append(f"{key}: expected a list")
            items = []
        for n, item in enumerate(items):
            try:
                good.append(model(**{k: v for k, v in item.items() if k not in {"verified", "approved_by", "approved_at"}}))
            except (ValidationError, TypeError, AttributeError) as exc:
                errors.append(f"{key}[{n}]: {str(exc).splitlines()[0]}")
        parsed[key] = good
    return PackDraft(**parsed), errors


# ---------------------------------------------------------------------------
# Verification gate
# ---------------------------------------------------------------------------
def _safe_article_path(path: str) -> bool:
    p = Path(path)
    return (
        not p.is_absolute()
        and ".." not in p.parts
        and len(p.parts) >= 2
        and p.parts[0] in ARTICLE_DIRS
        and p.suffix == ".md"
        and re.fullmatch(r"[A-Za-z0-9_.\-/]+", path) is not None
    )


def verify_draft(draft: PackDraft, store: SnapshotStore) -> VerifyReport:
    """Mark each item verified when its quote appears verbatim in the stored official page."""
    errors: List[str] = []

    for r in draft.rules:
        r.verified = store.contains_quote(r.source_url, r.quote)
        if not r.verified:
            errors.append(f"rule {r.id}: quote not found in stored page {r.source_url}")
        if r.severity not in SEVERITIES:
            r.severity = "warn"
        r.check, check_problems = validate_check(r.check)  # model-written checks are untrusted
        for problem in check_problems:
            errors.append(f"rule {r.id}: check dropped ({problem})")
        if r.check.get("kind") in {None, "manual"} and not r.check.get("detail"):
            suggestion = suggest_check(r.model_dump())
            if suggestion:
                r.check = suggestion
        r.status = "proposed"  # a draft can never arrive pre-approved
        r.approved_by = r.approved_at = None

    for a in draft.articles:
        if not _safe_article_path(a.path):
            a.verified = False
            errors.append(f"article {a.path!r}: path is not allowed")
            continue
        good = [q for q in a.evidence if store.contains_quote(q.url, q.quote)]
        dropped = len(a.evidence) - len(good)
        a.evidence = good  # only quotes that appear verbatim in a stored page are kept
        a.verified = bool(good)
        if dropped:
            errors.append(f"article {a.path}: {dropped} evidence quote(s) were not verbatim in a stored page and were removed")
        if not good:
            errors.append(f"article {a.path}: no verified evidence quote, article is marked unverified")

    for w in draft.wiring:
        w.verified = store.contains_quote(w.source_url, w.quote)
        if not w.verified:
            errors.append(f"wiring {w.file_pattern}: quote not found in {w.source_url}")
    for g in draft.glossary:
        g.verified = bool(g.source_url) and store.contains_quote(g.source_url, g.quote)
        if not g.verified:
            errors.append(f"glossary {g.term}: quote not found")
    for o in draft.oracles:
        o.verified = store.contains_quote(o.source_url, o.quote)
        if not o.verified:
            errors.append(f"oracle {o.command}: quote not found in {o.source_url}")

    seen: set = set()
    for r in draft.rules:
        if r.id in seen:
            errors.append(f"duplicate rule id {r.id}")
        seen.add(r.id)

    counts = {
        "articles": len(draft.articles), "articles_verified": sum(a.verified for a in draft.articles),
        "rules": len(draft.rules), "rules_verified": sum(r.verified for r in draft.rules),
        "wiring": len(draft.wiring), "wiring_verified": sum(w.verified for w in draft.wiring),
        "glossary": len(draft.glossary), "glossary_verified": sum(g.verified for g in draft.glossary),
        "oracles": len(draft.oracles), "oracles_verified": sum(o.verified for o in draft.oracles),
    }
    return VerifyReport(ok=_status_from_counts(counts), errors=errors, counts=counts)


# ---------------------------------------------------------------------------
# Files on disk
# ---------------------------------------------------------------------------
def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _dump_yaml(path: Path, data: Any) -> None:
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")


def write_pack(pack_dir: Path, framework: str, version: str, draft: PackDraft, report: VerifyReport, store: SnapshotStore, model_note: str = "") -> Path:
    """Write the pack. Existing human decisions on rules (approved / rejected) are kept when the rule is unchanged."""
    pack_dir = Path(pack_dir)
    old = {r["id"]: r for r in _load_yaml(pack_dir / "rules.yaml", [])}
    for d in ARTICLE_DIRS:
        (pack_dir / d).mkdir(parents=True, exist_ok=True)
    (pack_dir / "sources").mkdir(exist_ok=True)

    for r in draft.rules:
        prev = old.get(r.id)
        if prev and prev.get("text") == r.text and prev.get("quote") == r.quote and prev.get("status") in {"approved", "rejected"}:
            if r.verified or prev["status"] == "rejected":
                r.status, r.approved_by, r.approved_at = prev["status"], prev.get("approved_by"), prev.get("approved_at")

    for a in draft.articles:
        if not _safe_article_path(a.path):
            continue
        target = pack_dir / a.path
        target.parent.mkdir(parents=True, exist_ok=True)
        banner = "" if a.verified else "> **UNVERIFIED:** no quote of this article matched a stored official page. Do not rely on it.\n\n"
        evidence = "\n".join(f"- {q.url}\n  > {q.quote.strip()}" for q in a.evidence)
        target.write_text(
            f"---\nid: {a.path.replace('/', '-')[:-3]}\ntype: framework_article\nframework: {framework}\nversion: \"{version}\"\n"
            f"status: {'verified' if a.verified else 'unverified'}\n---\n# {a.title}\n\n{banner}{a.body.strip()}\n\n## Evidence\n{evidence or '_none_'}\n",
            encoding="utf-8",
        )

    _dump_yaml(pack_dir / "rules.yaml", [r.model_dump() for r in draft.rules])
    _dump_yaml(pack_dir / "wiring_spec.yaml", [w.model_dump() for w in draft.wiring])
    _dump_yaml(pack_dir / "glossary.yaml", [g.model_dump() for g in draft.glossary])
    # A re-verify of a pack written before oracles.yaml existed has no oracle data: keep its oracles.md as it is.
    if draft.oracles or not (pack_dir / "oracles.md").exists():
        _dump_yaml(pack_dir / "oracles.yaml", [o.model_dump() for o in draft.oracles])
        oracle_lines = [f"# Runtime oracles ({framework} {version})\n", "Commands that print ground truth on a running install. Output of these commands is `ORACLE_CONFIRMED` evidence.\n"]
        for o in draft.oracles:
            flag = "" if o.verified else " _(unverified)_"
            oracle_lines.append(f"- `{o.command}` — {o.purpose}{flag}\n  Source: {o.source_url}")
        (pack_dir / "oracles.md").write_text("\n".join(oracle_lines) + "\n", encoding="utf-8")

    for n, snap in enumerate(store.snapshots(), 1):
        (pack_dir / "sources" / f"{n:03d}.md").write_text(
            f"---\nurl: {snap.url}\nfetched_at: {snap.fetched_at}\nsha256: {snap.sha256}\nsource_id: {snap.source_id}\n---\n# {snap.title}\n",
            encoding="utf-8",
        )

    status = "verified" if report.ok else "draft"  # see MIN_VERIFIED_SHARE
    meta = {
        "framework": framework, "version": version, "status": status, "built_at": _now(),
        "last_checked_at": _now(), "sources": len(store.snapshots()), "synthesizer": model_note,
        "verify": report.counts, "errors": report.errors[:50],
        "review": "rules are inactive until a person approves them (`qa_kb.py framework-approve`)",
    }
    (pack_dir / "PACK.md").write_text(
        "---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True) + "---\n"
        f"# {framework} {version} framework pack\n\nStatus: **{status}**. {report.counts.get('rules_verified', 0)}/{report.counts.get('rules', 0)} rules verified, "
        f"{report.counts.get('articles_verified', 0)}/{report.counts.get('articles', 0)} articles verified, {meta['sources']} source pages.\n"
        "Rules are inactive until approved by a person.\n",
        encoding="utf-8",
    )
    return pack_dir


def _load_yaml(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:
        return default
    return default if data is None else data


def pack_meta(pack_dir: Path) -> Optional[Dict[str, Any]]:
    f = Path(pack_dir) / "PACK.md"
    if not f.exists():
        return None
    text = f.read_text(encoding="utf-8")
    m = re.match(r"---\n(.*?)\n---", text, re.S)
    if not m:
        return None
    try:
        return yaml.safe_load(m.group(1))
    except Exception:
        return None


def pack_is_usable(pack_dir: Path, max_age_days: int = 90) -> bool:
    """A pack is reused (no new research) when it exists, passed verification and is not stale."""
    meta = pack_meta(pack_dir)
    if not meta or meta.get("status") != "verified":
        return False
    try:
        checked = datetime.fromisoformat(str(meta.get("last_checked_at")))
    except ValueError:
        return False
    if checked.tzinfo is None:
        checked = checked.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - checked <= timedelta(days=max_age_days)


def load_rules(pack_dir: Path) -> List[Dict[str, Any]]:
    return list(_load_yaml(Path(pack_dir) / "rules.yaml", []))


def active_rules(pack_dir: Path) -> List[Dict[str, Any]]:
    return [r for r in load_rules(pack_dir) if r.get("status") == "approved" and r.get("verified")]


def _decide(pack_dir: Path, rule_id: str, approver: str, new_status: str) -> Dict[str, Any]:
    if not (approver or "").strip():
        raise ValueError("a named person is required to approve or reject a rule")
    rules = load_rules(pack_dir)
    for r in rules:
        if r.get("id") == rule_id:
            if new_status == "approved" and not r.get("verified"):
                raise ValueError(f"rule {rule_id} did not pass verification (its quote is not in a stored page); it cannot be approved")
            r["status"] = new_status
            r["approved_by"] = approver.strip()
            r["approved_at"] = _now()
            _dump_yaml(Path(pack_dir) / "rules.yaml", rules)
            return r
    raise KeyError(f"no rule with id {rule_id}")


def approve_rule(pack_dir: Path, rule_id: str, approver: str) -> Dict[str, Any]:
    return _decide(pack_dir, rule_id, approver, "approved")


def reject_rule(pack_dir: Path, rule_id: str, approver: str) -> Dict[str, Any]:
    return _decide(pack_dir, rule_id, approver, "rejected")


def reverify_rules(pack_dir: Path, store: SnapshotStore) -> VerifyReport:
    """Re-check stored rules against the stored pages (for example after a page was added or a rule hand-edited).
    A rule that no longer verifies loses its approval."""
    rules = load_rules(pack_dir)
    errors: List[str] = []
    for r in rules:
        ok = store.contains_quote(r.get("source_url", ""), r.get("quote", ""))
        if not ok:
            errors.append(f"rule {r.get('id')}: quote not found in stored page {r.get('source_url')}")
            if r.get("status") == "approved":
                r["status"], r["approved_by"], r["approved_at"] = "proposed", None, None
        r["verified"] = ok
    _dump_yaml(Path(pack_dir) / "rules.yaml", rules)
    return VerifyReport(ok=not errors, errors=errors, counts={"rules": len(rules), "rules_verified": sum(1 for r in rules if r["verified"])})


# ---------------------------------------------------------------------------
# Re-verify a pack that is already on disk (new pages were stored, or a rule was edited)
# ---------------------------------------------------------------------------
_EVIDENCE = re.compile(r"^- (https://\S+)\n  > (.+)$", re.M)


def _read_article(path: Path, rel: str) -> Article:
    text = path.read_text(encoding="utf-8")
    body_part = re.sub(r"^---\n.*?\n---\n", "", text, count=1, flags=re.S)
    title_m = re.match(r"# (.+)\n", body_part)
    title = title_m.group(1).strip() if title_m else rel
    body_part = body_part[title_m.end():] if title_m else body_part
    body, _, evidence_text = body_part.partition("\n## Evidence")
    body = re.sub(r"^> \*\*UNVERIFIED:\*\*.*?\n\n", "", body.lstrip("\n"), flags=re.S)
    return Article(path=rel, title=title, body=body.strip(), evidence=[Quote(url=u, quote=q) for u, q in _EVIDENCE.findall(evidence_text)])


def reverify_pack(pack_dir: Path, store: SnapshotStore) -> VerifyReport:
    """Run the verifier again over everything in the pack. Rules that stop verifying lose their approval."""
    pack_dir = Path(pack_dir)
    meta = pack_meta(pack_dir) or {}
    draft = PackDraft(
        rules=[Rule(**{k: v for k, v in r.items()}) for r in load_rules(pack_dir)],
        wiring=[WiringEntry(**w) for w in _load_yaml(pack_dir / "wiring_spec.yaml", [])],
        glossary=[GlossaryTerm(**g) for g in _load_yaml(pack_dir / "glossary.yaml", [])],
        oracles=[Oracle(**o) for o in _load_yaml(pack_dir / "oracles.yaml", [])],
    )
    for d in ARTICLE_DIRS:
        for f in sorted((pack_dir / d).glob("*.md")) if (pack_dir / d).exists() else []:
            draft.articles.append(_read_article(f, f.relative_to(pack_dir).as_posix()))

    decisions = {r.id: (r.status, r.approved_by, r.approved_at, r.text, r.quote) for r in draft.rules}
    report = verify_draft(draft, store)
    for r in draft.rules:  # verify_draft resets a draft to "proposed"; a reverify keeps decisions that still hold
        status, by, at, text, quote = decisions[r.id]
        if status in {"approved", "rejected"} and (r.verified or status == "rejected"):
            r.status, r.approved_by, r.approved_at = status, by, at
    write_pack(pack_dir, meta.get("framework", ""), str(meta.get("version", "")), draft, report, store, model_note=str(meta.get("synthesizer", "")))
    return report
