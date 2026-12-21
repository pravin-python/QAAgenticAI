"""Recover desktop category navigation tests when the store menu is missing from the KB."""
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from .models import Assertion, DesignerOutput, Step, TestCase
from .obligations import Obligation


class MenuParser(HTMLParser):
    """Read the desktop Magento menu. Ignore account, mobile duplicate and footer links."""

    def __init__(self, url):
        super().__init__()
        self.url = url
        self.links = []
        self.in_nav = False
        self.anchor = None
        self.parent = None

    def handle_starttag(self, tag, attrs):
        if tag == "nav":
            self.in_nav = True
            self.parent = None
        if tag == "a" and self.in_nav:
            self.anchor = dict(attrs)
            self.parts = []

    def handle_data(self, data):
        if self.anchor is not None:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "nav":
            self.in_nav = False
            self.anchor = None
        if tag != "a" or self.anchor is None:
            return
        anchor, self.anchor = self.anchor, None
        top = "level-0" in (anchor.get("class") or "").split()
        if top:
            self.parent = None
        elif not self.parent:
            return
        label = " ".join("".join(self.parts).split())
        dest = urlsplit(urljoin(self.url, anchor.get("href") or ""))
        origin = urlsplit(self.url)
        if ((dest.scheme, dest.netloc) != (origin.scheme, origin.netloc)
                or dest.query or dest.fragment or not re.fullmatch(r"/[\w/-]+\.html", dest.path)
                or not re.fullmatch(r"[\w &'-]{1,64}", label)):
            return
        if not top and not dest.path.startswith(self.parent["path"][:-5] + "/"):
            return
        row = dict(label=label, path=dest.path, parent="" if top else self.parent["label"])
        if top:
            self.parent = row
        if row not in self.links:
            self.links.append(row)


def navigation_design(brief, obligations):
    """Expand a simple navigation plan for an explicit all-category navigation task."""
    links = ((brief.kb or {}).get("live_clues") or {}).get("category_links") or []
    task = brief.task or ""
    if (brief.mode != "task" or not links or not obligations
            or any(o.kind == "positive_flow" and (o.fact_ids or o.target_ids) for o in obligations)
            or any(o.kind not in {"needs_clarification", "positive_flow"} for o in obligations)
            or urlsplit(brief.url or "").path not in ("", "/")
            or not re.search(r"\b(all|every|each)\s+(the\s+)?categor(y|ies)\b", task, re.I)
            or not re.search(r"redirect|navigate|open|broken|load", task, re.I)):
        return None
    # Explicit destination, message or other feature constraints need the full designer.
    if re.search(r'filter|sort|price|product|cart|search|login|mobile|except|excluding|only|https?://|\.html|[0-9]|"',
                 re.sub(r"\bHTTP\s+200\b", "", task, flags=re.I), re.I):
        return None
    if re.search(r"sub[ -]?categor", task, re.I) and not any(
            re.search(r"sub[ -]?categor", r.text, re.I) for r in brief.requirements):
        return None
    if any(o.kind == "positive_flow" for o in obligations) and (
            any(o.kind == "needs_clarification" for o in obligations)
            or any(r.status != "unclear" for r in brief.requirements)):
        return None
    cases, plan = [], []
    for req in brief.requirements:
        text = req.text.lower()
        sub = bool(re.search(r"sub[ -]?categor", text))
        top = bool(re.search(r"\bcategor", re.sub(r"sub[ -]?categor", "", text)))
        if not (top or sub) or re.search(r"filter|sort|price|product|cart|search|login|mobile", text):
            return None
        rows = [row for row in links if (sub if row["parent"] else top)]
        if not rows:
            return None
        for i, row in enumerate(rows, 1):
            parent, label = row["parent"], row["label"]
            title = " > ".join(filter(None, (parent, label)))
            oid = f"{req.id}.positive_flow.{i}"
            target = f'Header menu link "{label}"' + (f' under "{parent}"' if parent else "")
            plan.append(Obligation(id=oid, requirement_id=req.id, type="functional", kind="positive_flow",
                                   title=f"Open {title}", reason="Category link in the homepage menu",
                                   data={**row, "menu_target": target}, page="/"))
            steps = [Step(action="goto", url="/")]
            if parent:
                steps.append(Step(action="hover", target=f'Header menu link "{parent}"'))
            steps.append(Step(action="click", target=target))
            ref = task.split("\n\n")[0]
            cases.append(TestCase(id=f"C{len(cases)+1}", title=f"Open {title} from the homepage",
                                  requirement_ids=[req.id], covers=[oid], steps=steps,
                                  preconditions=["Desktop viewport with the category menu visible"],
                                  assertions=[
                                      Assertion(kind="response_status", expected=200, source="task", ref=ref,
                                                says="The destination page returns HTTP 200"),
                                      Assertion(kind="url_contains", expected=row["path"], source="task", ref=ref,
                                                says=f'The destination URL contains the link path {row["path"]}'),
                                      Assertion(kind="text_equals", target="Main page heading", expected=label,
                                                source="task", ref=ref, says=f'The page heading reads "{label}"'),
                                  ]))
    # Never silently claim full coverage when one of the requested levels was missed.
    expected = {row["path"] for row in links if not row["parent"] or re.search(r"sub[ -]?categor", task, re.I)}
    if not cases or len(plan) != len(expected) or {o.data["path"] for o in plan} != expected:
        return None
    return DesignerOutput(cases=cases), plan
