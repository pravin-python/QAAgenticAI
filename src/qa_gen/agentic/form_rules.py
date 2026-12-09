from __future__ import annotations

"""`form_rules`: the message a storefront form shows for each client-side validation rule, read from the repository.

A Magento field declares its rules in the template (`data-validate="{required:true, 'validate-email':true}"`). The browser
checks them before anything is sent, so these are the messages a tester sees first; server-side messages only appear when the
browser check passes. The messages live in `lib/web/mage/validation.js` (rule table, plus a `messages` block that overrides
the jQuery Validate defaults) and `lib/web/mage/validation/validation.js`; theme copies under app/design win over lib/web.
"""

import re
from typing import Any, Dict, List, Optional, Tuple

from src.retrieval.evidence import code_citation, get_ledger

_FILES = ("lib/web/mage/validation.js", "lib/web/mage/validation/validation.js", "lib/web/jquery/jquery.validate.js")
_RULE_KEY = re.compile(r"""^\s*['"]?([A-Za-z][\w-]*)['"]?\s*:\s*\[\s*$""")
_MESSAGE = re.compile(r"""\$\.mage\.__\(\s*(['"])(.+?)\1\s*\)""")
_PLAIN_MSG = re.compile(r"""^\s*['"]?([A-Za-z][\w-]*)['"]?\s*:\s*(?:\$\.mage\.__\(\s*|\$\.validator\.format\(\s*)?(['"])(.+?)\2""")


def _rule_blocks(lines: List[str]) -> Dict[str, Tuple[int, int, List[Tuple[int, str]]]]:
    """rule -> (first line, last line, [(line, message), ...]) for `'rule': [ function..., $.mage.__('msg') ]` entries.
    A rule can hold several messages (the password rule has one per failure); all are returned in source order."""
    out: Dict[str, Tuple[int, int, List[Tuple[int, str]]]] = {}
    i = 0
    while i < len(lines):
        m = _RULE_KEY.match(lines[i])
        if not m:
            i += 1
            continue
        rule, start, end = m.group(1), i + 1, i + 1
        msgs: List[Tuple[int, str]] = []
        depth = 0
        for j in range(i, min(len(lines), i + 80)):
            depth += lines[j].count("[") - lines[j].count("]")
            if j > i:
                msgs += [(j + 1, mm.group(2)) for mm in _MESSAGE.finditer(lines[j])]
            end = j + 1
            if depth <= 0 and j > i:
                break
        out.setdefault(rule, (start, end, msgs))
        i = end
    return out


def _message_overrides(lines: List[str]) -> Dict[str, Tuple[int, str]]:
    """The `messages: { required: $.mage.__('...'), equalTo: ... }` style overrides: rule -> (line, message)."""
    out: Dict[str, Tuple[int, str]] = {}
    for n, line in enumerate(lines, 1):
        m = _PLAIN_MSG.match(line)
        if m and m.group(1) not in out and not _RULE_KEY.match(line):
            out[m.group(1)] = (n, m.group(3))
    return out


def lookup_rules(repo: Any, rules: List[str], commit: str) -> List[Dict[str, Any]]:
    """Pure lookup over a RepoAtCommit, so it can be tested without a database."""
    wanted = [r.strip().strip("'\"") for r in rules if r and r.strip()]
    tables: List[Tuple[str, List[str], Dict[str, Tuple[int, int, Optional[str]]], Dict[str, Tuple[int, str]]]] = []
    for f in _FILES:
        lines = repo.lines(f)
        if lines:
            tables.append((f, lines, _rule_blocks(lines), _message_overrides(lines)))
    out: List[Dict[str, Any]] = []
    for rule in wanted:
        entry: Dict[str, Any] = {"rule": rule}
        # Magento's own table and overrides come first; jQuery Validate's English defaults are the fallback.
        for f, lines, blocks, overrides in tables:
            if rule in blocks:
                start, end, msgs = blocks[rule]
                entry.update(file=f, definition=code_citation(f, start, end, commit))
                if msgs:
                    entry.update(message=msgs[0][1], message_citation=code_citation(f, msgs[0][0], msgs[0][0], commit))
                    if len(msgs) > 1:
                        entry["all_messages"] = [{"message": t, "citation": code_citation(f, n, n, commit)} for n, t in msgs]
                        entry["note"] = "several messages: which one shows depends on the failure (read the definition)"
                else:
                    entry["note"] = "message is built at run time (read the definition)"
                break
            if rule in overrides and f != "lib/web/jquery/jquery.validate.js":
                line, msg = overrides[rule]
                entry.update(file=f, message=msg, message_citation=code_citation(f, line, line, commit))
                break
        else:
            for f, lines, blocks, overrides in tables:
                if rule in overrides:
                    line, msg = overrides[rule]
                    entry.update(file=f, message=msg, message_citation=code_citation(f, line, line, commit))
                    break
            else:
                entry["note"] = "rule not found in the validation libraries"
        out.append(entry)
    return out


def form_rules(project_id: str, rules: str) -> Dict[str, Any]:
    """Messages of storefront client-side validation rules, with citations.

    Use it after reading a form template: pass the rule names from the field's `data-validate` attribute (comma separated),
    e.g. "required, validate-email, equalTo, validate-customer-password". These are the messages a user sees first; the
    server-side messages in a controller only appear when the browser check passes. Copy `message_citation` to cite a message.

    Args:
        project_id: Project slug.
        rules: Comma-separated rule names.
    """
    from src.qa_gen.agentic.context_checks import RepoAtCommit
    from src.qa_gen.agentic.context_stage import kb_state

    kb = kb_state(project_id)
    repo = RepoAtCommit(kb["repo_dir"], kb["commit"])
    commit = (kb["commit"] or "")[:10]
    found = lookup_rules(repo, [r for r in re.split(r"[,\s]+", rules or "") if r], commit)
    ledger = get_ledger()
    if ledger is not None:
        for e in found:
            for c in [e.get("definition"), e.get("message_citation"), *[m["citation"] for m in e.get("all_messages", [])]]:
                if c:
                    ledger.add_citation_string(c, origin="read_source")
    return {"rules": found, "note": "Client-side messages (shown before the form is sent). Cite `message_citation`."}
