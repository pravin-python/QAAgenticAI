from __future__ import annotations

"""
Checks for framework rules: validation, deterministic suggestions, and the guide a synthesizer is given.

A rule only protects a project when the Conformance Runner can test it, so every rule should carry a `check`:

  {"kind": "regex",       "pattern": "...", "paths": ["*.php"], "exclude_paths": ["*/Test/*"]}
  {"kind": "graph_query", "edge_kind": "plugin_around", "scope": "global", "dst_like": "%Save%"}
  {"kind": "linter",      "command": ["phpcs", "--standard=Magento2", "--report=json"], "format": "phpcs-json"}
  {"kind": "manual"}

Model-written checks are untrusted: `validate_check` drops anything that is malformed, uses an unknown edge kind, an
executable outside the linter allowlist, or a regular expression that is too long or nests quantifiers. A rule that
has no check gets a *suggested* one from `suggest_check` when its text clearly names a pattern; a suggestion is marked
`origin: suggested` and, because it changes what a rule does, an approved rule must be approved again.
"""

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

DEFAULT_LINTERS = {"phpcs", "phpstan", "eslint", "ruff", "flake8", "stylelint"}
LINTER_FORMATS = {"phpcs-json", "eslint-json", "lines"}
KNOWN_EDGE_KINDS = {
    "prefers", "resolves_to", "plugin_before", "plugin_after", "plugin_around", "observes", "dispatches", "routes_to", "uses_handle", "includes_handle",
    "declares_block", "uses_template", "calls_block_method", "initializes_js", "mixin_of", "injects", "calls", "instantiates", "inherits", "implements",
    "uses_trait", "exposes", "requires_acl", "runs", "handles", "resolves", "depends_on", "virtual_of", "references", "subscribes_to", "implemented_by",
    "rendered_by", "opens_page", "uses_section", "uses_action_group", "uses_data", "tests_module", "relates_to", "registered_in", "binds",
}
MAX_PATTERN = 300
_NESTED_QUANTIFIER = re.compile(r"\((?:[^()\\]|\\.)*[+*](?:[^()\\]|\\.)*\)[+*{]")

CHECK_GUIDE = """For every rule add a `check` the Conformance Runner can run, or {"kind": "manual"} when none is possible:
- {"kind": "regex", "pattern": "<python regex matching the FORBIDDEN code, one line>", "paths": ["*.php"], "exclude_paths": ["*/Test/*"]}
- {"kind": "graph_query", "edge_kind": "<one of: %s>", "scope": "global|frontend|adminhtml|...", "dst_like": "%%Name%%"}  (every matching edge is a finding)
- {"kind": "linter", "command": ["<one of: %s>", "<official ruleset flags>"], "format": "phpcs-json|eslint-json|lines"}
A check must test the FORBIDDEN pattern, so a clean project has no findings. Never invent edge kinds or linters.""" % (", ".join(sorted(KNOWN_EDGE_KINDS)), ", ".join(sorted(DEFAULT_LINTERS)))


def validate_check(check: Any) -> Tuple[Dict[str, Any], List[str]]:
    """Returns (clean check, problems). An unusable check becomes {"kind": "manual"}."""
    manual: Dict[str, Any] = {"kind": "manual"}
    if not isinstance(check, dict) or not check:
        return manual, []
    kind = check.get("kind", "manual")
    problems: List[str] = []
    clean: Dict[str, Any] = {"kind": kind}
    if "origin" in check:
        clean["origin"] = str(check["origin"])[:30]
    if kind == "manual":
        if check.get("detail"):
            clean["detail"] = str(check["detail"])[:300]
        return clean, problems
    if kind == "regex":
        pattern = check.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            problems.append("regex check has no pattern")
        elif len(pattern) > MAX_PATTERN:
            problems.append("regex pattern is too long")
        elif _NESTED_QUANTIFIER.search(pattern):
            problems.append("regex nests quantifiers (catastrophic backtracking risk)")
        else:
            try:
                re.compile(pattern)
                clean["pattern"] = pattern
            except re.error as exc:
                problems.append(f"regex does not compile: {exc}")
        for key in ("paths", "exclude_paths"):
            val = check.get(key)
            if val is not None:
                if isinstance(val, list) and all(isinstance(v, str) and len(v) <= 120 for v in val):
                    clean[key] = val
                else:
                    problems.append(f"{key} must be a list of glob strings")
    elif kind == "graph_query":
        if check.get("edge_kind") not in KNOWN_EDGE_KINDS:
            problems.append(f"unknown edge kind {check.get('edge_kind')!r}")
        else:
            clean["edge_kind"] = check["edge_kind"]
        for key in ("scope", "src_like", "dst_like"):
            if check.get(key):
                clean[key] = str(check[key])[:120]
    elif kind == "linter":
        cmd = check.get("command")
        if not (isinstance(cmd, list) and cmd and all(isinstance(c, str) for c in cmd)):
            problems.append("linter check needs a command list")
        elif cmd[0] not in DEFAULT_LINTERS:
            problems.append(f"'{cmd[0]}' is not an allowed linter")
        else:
            clean["command"] = cmd[:12]
        if check.get("format", "lines") not in LINTER_FORMATS:
            problems.append("unknown linter format")
        else:
            clean["format"] = check.get("format", "lines")
    else:
        problems.append(f"unknown check kind {kind!r}")
    if problems:
        return {"kind": "manual", "detail": "; ".join(problems)[:300], "origin": "invalid_check_dropped"}, problems
    return clean, problems


# (words that must all appear in the rule text or quote) -> check
_SUGGESTIONS: List[Tuple[Tuple[str, ...], Dict[str, Any], str]] = [
    (("objectmanager",), {"kind": "regex", "pattern": r"ObjectManager::getInstance\(|\$objectManager->(get|create)\(", "paths": ["*.php"], "exclude_paths": ["*/Test/*", "*/dev/*"]},
     "direct ObjectManager use"),
    (("around", "plugin"), {"kind": "graph_query", "edge_kind": "plugin_around"}, "every around plugin is listed for review"),
    (("observers", "global"), {"kind": "graph_query", "edge_kind": "observes", "scope": "global"}, "observers registered globally"),
    (("escap", ".phtml"), {"kind": "regex", "pattern": r"<\?=\s*\$block->(?!escape)[A-Za-z]+\(", "paths": ["*.phtml"]}, "template output without an escaper"),
    (("csrf", "django"), {"kind": "regex", "pattern": r"@csrf_exempt", "paths": ["*.py"], "exclude_paths": ["*/tests/*", "*test*.py"]}, "csrf_exempt views"),
    (("debug", "production"), {"kind": "regex", "pattern": r"^\s*DEBUG\s*=\s*True\b", "paths": ["*settings*.py"]}, "DEBUG enabled in settings"),
    (("sql", "injection"), {"kind": "regex", "pattern": r"\.raw\(\s*f?[\"'].*(\{|%s|\+)|cursor\.execute\(\s*f[\"']|DB::raw\(", "paths": ["*.py", "*.php"], "exclude_paths": ["*/tests/*", "*/Test/*"]},
     "raw SQL built from strings"),
    (("xss", "blade"), {"kind": "regex", "pattern": r"\{!!", "paths": ["*.blade.php"]}, "unescaped Blade output"),
    (("var_dump",), {"kind": "regex", "pattern": r"\b(var_dump|print_r|dd|dump)\(", "paths": ["*.php"], "exclude_paths": ["*/Test/*", "*/tests/*"]}, "debug output left in code"),
]


def suggest_check(rule: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """A check for a rule whose text names a pattern the runner can find; None when no suggestion is safe."""
    haystack = f"{rule.get('text', '')} {rule.get('quote', '')} {rule.get('applies_to', '')} {rule.get('source_url', '')}".lower()
    for words, check, reason in _SUGGESTIONS:
        if all(w in haystack for w in words):
            clean, problems = validate_check({**check, "origin": "suggested"})
            if not problems:
                clean["detail"] = reason
                return clean
    return None


def apply_suggestions(pack_dir: Path) -> Dict[str, Any]:
    """Fill the missing checks of a pack's rules.yaml with suggestions. A changed rule loses its approval."""
    path = Path(pack_dir) / "rules.yaml"
    rules = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else []
    rules = rules or []
    added, reset = [], []
    for r in rules:
        current = r.get("check") or {}
        if current.get("kind") not in {None, "manual"}:
            continue
        s = suggest_check(r)
        if not s:
            continue
        r["check"] = s
        added.append(r["id"])
        if r.get("status") == "approved":
            r["status"], r["approved_by"], r["approved_at"] = "proposed", None, None
            reset.append(r["id"])
    if added:
        path.write_text(yaml.safe_dump(rules, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return {"rules": len(rules), "suggested": added, "approval_reset": reset,
            "without_check": [r["id"] for r in rules if (r.get("check") or {}).get("kind") in {None, "manual"} and r["id"] not in added]}
