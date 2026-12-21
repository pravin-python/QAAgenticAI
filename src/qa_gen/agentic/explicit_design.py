"""Design simple guest flows when the user supplies all outcomes and the KB lacks templates."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from .models import Assertion, DesignerOutput, Step, TestCase
from .task_expectations import expected_text


def _checks(expected):
    """Parse complete, unconditional clauses only. Leave unknown or compound rules to the designer."""
    checks = []
    patterns = (
        (r'(?:the )?(?:destination )?url contains "([^"]+)"', "url_contains", None),
        (r'(?:the )?(?:main )?heading (reads|includes|contains) "([^"]+)"', "heading", "Main heading"),
        (r'(?:a )?product link (?:named|with text) "([^"]+)"', "text_equals", "Matching product link in results"),
        (r'(?:no|zero|0) product links(?: in the results)?', "count", "Product links in the results"),
        (r'sku "([^"]+)"', "text_equals", "Product SKU"),
        (r'price "([^"]+)"', "text_equals", "Product price"),
        (r'"(in stock|out of stock)"', "text_equals", "Stock status"),
        (r'"([^"]+)"', "text_contains", "Main page content"),
        (r'([\w -]+) is (enabled|disabled)', "state", None),
    )
    # Split separators outside quoted literals only. A message may include punctuation and "and".
    pieces = re.split(r'(?:,\s*|\.\s+|\s+and\s+)(?=(?:[^"]*"[^"]*")*[^"]*$)', expected.rstrip("."))
    for piece in pieces:
        clause = re.sub(r"^(?:(?:the product|results) )?shows?\s+", "", piece.strip(), flags=re.I)
        for pattern, kind, target in patterns:
            match = re.fullmatch(pattern, clause, re.I)
            if not match:
                continue
            value = match.groups()[-1] if match.groups() else 0
            if kind == "heading":
                kind = "text_equals" if match[1].lower() == "reads" else "text_contains"
            if kind == "state":
                kind, target, value = match[2].lower(), match[1] + " button", None
            checks.append(Assertion(kind=kind, target=target, expected=value, source="task", ref=expected))
            break
        else:
            return []
    return checks


def explicit_design(brief, ui, obligations):
    """A single verified starting interaction with all required results stated in the task."""
    expected = expected_text(brief.task)
    if (brief.mode != "task" or not expected or not obligations or not brief.requirements
            or any(r.status != "unclear" or r.source != "task" for r in brief.requirements)
            or any(o.level == "must" and o.kind != "positive_flow" for o in obligations)
            or not (ui.validation.get("live") or {}).get("ok")):
        return None
    checks = _checks(expected)
    if not checks:
        return None
    action = brief.task.split("\n\n", 1)[0].strip().rstrip(".")
    path = urlsplit(brief.url or "").path or "/"
    if not any(page.path == path for page in ui.pages):
        return None
    steps = [Step(action="goto", url=path)]
    search = re.fullmatch(r'Search for "?([^"\n]+?)"? from (?:the )?(?:home ?page|header) '
                          r'using (?:the )?search field and Enter', action, re.I)
    link = re.fullmatch(r'(?:Open|Click) "?([^"\n]+?)"? from (?:the )?[\w -]+ listing', action, re.I)
    targets = [t for t in ui.targets if t.page == path]
    extra = []
    if search:
        fields = [t for t in targets if t.kind == "field" and "search" in t.name.lower()
                  and t.live.get("count") == 1]
        if len(fields) != 1:
            return None
        field = fields[0]
        if not field.live.get("visible"):
            reveal = field.live.get("reveal") or {}
            if not reveal.get("verified") or not reveal.get("target"):
                return None
            steps.append(Step(action="click", target=reveal["target"], note=reveal.get("label")))
        ui_checks, covered = [], []
        for obligation in obligations:
            if field.id not in obligation.target_ids:
                continue
            if obligation.kind == "toggle_reveals" and len(steps) == 2:
                ui_checks.extend([Assertion(kind="hidden", target=field.id, after_step=1, source="task", ref=action),
                                  Assertion(kind="visible", target=field.id, after_step=2, source="task", ref=action)])
            elif obligation.kind == "label_present":
                ui_checks.append(Assertion(kind="accessible_name", target=field.id, after_step=len(steps),
                                           source="task", ref=action))
            else:
                continue
            covered.append(obligation.id)
        if ui_checks:
            extra.append(TestCase(id="C2", title="Check search field visibility and accessible name", type="ui",
                                  steps=list(steps), assertions=ui_checks, covers=covered,
                                  requirement_ids=list(field.requirement_ids)))
        steps.extend([Step(action="fill", target=field.id, data=search[1], note=field.name),
                      Step(action="press", target=field.id, data="Enter")])
    elif link:
        links = [t for t in targets if t.kind == "link" and t.live.get("visible")
                 and t.live.get("shown_count", t.live.get("count")) == 1
                 and f'"{link[1].lower()}"' in t.name.lower()]
        if len(links) != 1:
            return None
        steps.append(Step(action="click", target=links[0].id, note=links[0].name))
    elif re.fullmatch(r"(?:Check|Verify) (?:the )?[\w '-]+ product details(?: without adding it to the cart)?",
                      action, re.I):
        if not any(t.live.get("visible") and t.kind != "field" and
                   any(a.expected and f'"{a.expected}"' in t.name for a in checks) for t in targets):
            return None
    else:
        return None
    return DesignerOutput(cases=[TestCase(id="C1", title=action, steps=steps, assertions=checks,
                                          requirement_ids=[r.id for r in brief.requirements],
                                          covers=[o.id for o in obligations if o.kind == "positive_flow"]), *extra])
