"""Guest homepage test design from user requirements and a rendered Hyva inventory."""
from __future__ import annotations

import re
from collections import Counter
from urllib.parse import quote_plus, urlsplit

from .models import Assertion, DesignerOutput, NotCovered, Step, TestCase
from .obligations import Obligation
from .task_expectations import expected_text


def click(target, note=None):
    return Step(action="click", target=target, note=note)


def fill(target, value):
    return Step(action="fill", target=target, data=value)


def press(target, key="Enter"):
    return Step(action="press", target=target, data=key)


def check(kind, target=None, value=None, *, at=None, says="", ref="", negate=False):
    return Assertion(kind=kind, target=target, expected=value, after_step=at, says=says,
                     source="task", ref=ref, negate=negate)


def status():
    return check("response_status", value=200, says="The destination document returns HTTP 200")


def manual(subject, criterion):
    return check("manual_check", subject, says=criterion)


_NAV_MARKER = "Verify the following navigation individually:"
_LIST_ITEM = re.compile(r"^\s*(?:\d+[.)]|[-*\u2022\u2013])?\s*(.+?)\s*$")


def requested_menu_names(expected, known=()):
    """The menu destinations the user listed after `Verify the following navigation individually:`.

    The list may be bulleted (`- Women > Tops`), numbered, or plain lines, and may start after a blank line. It ends at
    a blank line or at the first line that reads as a sentence (ends with a full stop, or is long), so the paragraph that
    follows the list is never taken for a menu name.

    A pasted list sometimes loses its line breaks (`What's New Women Women > Tops ... Sale Each category should ...`).
    That run-on line is split with `known`, the menu names found on the live page (`Parent > Child` for a submenu):
    the longest known name at each point is one item, and the words between two known names are one item the page does
    not have (so it is still reported as missing). The split stops at the sentence that follows the list."""
    head, found, rest = (expected or "").partition(_NAV_MARKER)
    if not found:
        return []
    names = []
    for line in rest.lstrip("\n").splitlines():
        if not line.strip():
            if names:
                break
            continue
        item = _LIST_ITEM.match(line).group(1)
        if not names and len(item.split()) > 8 and known:
            return _split_run_on(item, known)
        if item.endswith(".") or len(item.split()) > 8:
            break
        names.append(item)
    return names


def _split_run_on(line, known):
    by_length = sorted({k.strip() for k in known if k and k.strip()}, key=len, reverse=True)
    words, out, unknown, i = line.split(), [], [], 0

    def close_unknown():
        if unknown:
            out.append(" ".join(unknown))
            unknown.clear()

    while i < len(words):
        rest = " ".join(words[i:])
        hit = next((k for k in by_length if rest.casefold().startswith(k.casefold())
                    and (len(rest) == len(k) or rest[len(k)] == " ")), None)
        if hit:
            close_unknown()
            i += len(hit.split())
            if ">" not in hit and i < len(words) and words[i] == ">":  # a known parent with a submenu the page lacks
                unknown.extend([hit, ">"])
                i += 1
                continue
            out.append(hit)
            continue
        unknown.append(words[i])
        i += 1
        # the sentence after the list: an unknown stretch that ends a sentence or runs long is not a menu name
        if unknown[-1].endswith((".", ",", ":")) or len([w for w in unknown if w != ">"]) > 5:
            unknown.clear()
            break
    close_unknown()
    return out


# `Searching for "x" should display <outcome>`: the outcome ends at the first full stop outside quotes, so two examples
# in one paragraph (a pasted task often has no line breaks) stay two examples: "Your search returned no results." keeps
# its own full stop because it is quoted.
_SEARCH_EXAMPLE = re.compile(r'Searching for ["\u201c]([^"\u201d\n]+)["\u201d] should display '
                             r'((?:"[^"\n]*"|\u201c[^\u201d\n]*\u201d|[^"\u201c.\n])+)', re.I)


def search_examples(expected):
    """[(term, outcome)] for every `Searching for "term" should display outcome.` sentence of the expected behaviour."""
    return [(term, outcome.strip()) for term, outcome in _SEARCH_EXAMPLE.findall(expected or "")]


class HomepagePlan:
    def __init__(self, brief, inventory):
        self.brief = brief
        self.inventory = inventory
        self.refs = {r.id: r.task_quote for r in brief.requirements}
        self.expected = expected_text(brief.task)
        self.cases = []
        self.obligations = []
        self.gaps = []
        self.findings = []
        self.counts = Counter()

    def gap(self, area, reason):
        self.gaps.append(NotCovered(requirement_id=f"R{area}", reason=reason))

    def add(self, area, title, steps, checks, *, kind="functional", pre="", start="/", link=None, writes=False):
        rid = f"R{area}"
        self.counts[rid] += 1
        oid = f"{rid}.homepage.{self.counts[rid]}"
        for a in checks:
            a.ref = a.ref or self.refs[rid]
        self.obligations.append(Obligation(id=oid, requirement_id=rid, kind="homepage", type=kind,
                                           title=title, page=start, reason=self.refs[rid], data=link or {}))
        self.cases.append(TestCase(
            id=f"C{len(self.cases)+1}", title=title, type=kind, requirement_ids=[rid], covers=[oid],
            preconditions=["Fresh guest session", *([pre] if pre else [])],
            steps=[Step(action="goto", url=start), *steps], assertions=checks,
            automatable=not any(a.kind == "manual_check" for a in checks), writes_data=writes,
            cleanup=["Discard the isolated guest session and its temporary cart"] if writes else []))

    def control(self, name, fallback):
        return self.inventory["controls"].get(name, {}).get("id", fallback)

    def navigate(self, area, title, row, target, before=(), *, heading=True):
        path, label = row["path"], row["label"]
        if not path or path == "/" or row["external"]:
            reason = ("Check the external destination only in an approved browser environment."
                      if row["external"] else "The observed link has no distinct destination.")
            if not row["external"]:
                self.findings.append(f"{title} has an empty, fragment-only or homepage destination.")
            self.add(area, title, [*before, click(target, title)],
                     [manual(title, f"Verify a non-placeholder URL for {label}, HTTP 200 after redirects and "
                             f"destination content matching the link. Expected site: {path or 'the named section'}.")],
                     pre=reason)
            return
        checks = [status(), check("url_contains", value=path, says=f"The destination path matches {path}")]
        if heading:
            checks.append(check("text_equals", "Main heading", label, says=f'The main heading reads "{label}"'))
        else:
            checks.append(check("visible", f"Main content for {label}"))
        checks.append(check("visible", "Relevant main content, with no error page"))
        checks.append(check("visible", target, at=1 + len(before)))
        self.add(area, title, [*before, click(target, title)], checks,
                 link={"menu_target": target, "label": label, "path": path})

    def header(self):
        logo = self.control("logo", "Header store logo")
        self.add(1, "Header controls and store logo", [],
                 [check("visible", logo), check("accessible_name", logo),
                  *[check("visible", self.control(key, name)) for key, name in
                    (("account", "Account"), ("searchIcon", "Search"), ("cart", "Cart"))]], kind="ui")
        self.add(1, "Return home via the store logo", [click("Store logo in the category header")],
                 [status(), manual("Homepage", "The final origin and path equal the original homepage URL. "
                                   "The homepage hero and product sections replace the category content.")],
                 start=next((r["path"] for r in self.inventory["menu"] if not r["parent"] and
                             r["path"].startswith("/") and not r["external"]), "/"))
        rows = self.inventory["menu"]
        names = set()
        destinations = {}
        for row in rows:
            parent = row["parent"]
            name = " > ".join(filter(None, (parent, row["label"])))
            names.add(name.casefold())
            if row["path"] and not row["external"]:
                other = destinations.setdefault(row["path"], name)
                if other != name:
                    self.gap(2, f"{name} and {other} share a destination. Verify the intended paths independently.")
            else:
                self.gap(2, f"Cannot verify a local destination for {name}")
            before = [Step(action="hover", target=f'Header menu link "{parent}"')] if parent else []
            self.navigate(2, "Open " + name, row, row["id"], before)
        known = [" > ".join(filter(None, (r["parent"], r["label"]))) for r in rows]
        for name in requested_menu_names(self.expected, known):
            if name.strip().casefold() not in names:
                self.gap(2, f"Requested menu destination missing on the homepage: {name}")
        if not rows:
            self.gap(2, "No desktop category links were discovered")
        for parent in sorted({r["parent"] for r in rows if r["parent"]}):
            sub = f"{parent} submenu"
            self.add(2, f"Expand and dismiss {sub}",
                     [Step(action="hover", target=f'Header menu link "{parent}"'), Step(action="hover", target="Store logo")],
                     [check("hidden", sub, at=1), check("visible", sub, at=2), check("hidden", sub, at=3)], kind="ui")

    def search(self):
        opener = self.control("searchIcon", "Header search toggle")
        field = self.control("search", "Header search input")
        submit = self.control("submit", "Search submit button")
        self.add(3, "Reveal search and check its accessible name", [click(opener, "Open header search")],
                 [check("hidden", field, at=1), check("visible", field, at=2),
                  check("accessible_name", field), check("visible", submit)], kind="ui")
        terms = search_examples(self.expected)
        if not terms:
            self.gap(3, "No explicit positive or negative search examples were supplied")
        for term, outcome in terms:
            msg = re.search(r'["“]([^"”]+)["”].*?(zero|no) product (results|links)', outcome, re.I)
            for mode in ("Enter", "button"):
                steps = [click(opener), fill(field, term), press(field) if mode == "Enter" else click(submit)]
                ref = f'Searching for "{term}" should display {outcome}'
                checks = [check("value", field, term, at=3, ref=ref), status(), check("url_contains", value="q=" + quote_plus(term), ref=ref),
                          check("text_contains", "Search results main heading", term, ref=ref)]
                if msg:
                    checks.extend([check("text_contains", "No-results notice in the results area", msg[1], ref=ref),
                                   check("count", "Product links in the results", 0, ref=ref)])
                else:
                    checks.append(check("text_equals", "Matching product link in search results", term, ref=ref))
                self.add(3, f'Search for "{term}" using {mode}', steps, checks,
                         kind="negative" if msg else "functional",
                         pre=f'The test catalogue {"has no results" if msg else "has a matching product"} for {term}.')
        for title, value in (("Empty input", ""), ("Spaces only", "   "), ("Below the minimum", "ab"),
                             ("At the minimum", "bag"), ("Special characters", "!@#$%&")):
            steps = [click(opener), *([fill(field, value)] if value else []), press(field)]
            criterion = ("The browser blocks submission and reports the minimum query length of 3. The URL stays unchanged."
                         if title in ("Empty input", "Below the minimum") else
                         "The trimmed query is empty. No product search runs. The page remains usable without a script error."
                         if title == "Spaces only" else
                         "The submitted query is preserved in the results URL and heading. Results or a clear empty state "
                         "appear without an application error.")
            self.add(3, f"Search validation: {title}", steps, [manual("Search submission", criterion)],
                     kind="boundary" if "minimum" in title else "negative")
        maximum = self.inventory.get("maxLength")
        if isinstance(maximum, int) and 1 < maximum < 10000:
            for size in (maximum-1, maximum, maximum+1):
                self.add(3, f"Search input at {size} characters", [click(opener), fill(field, "a"*size), press(field)],
                         [manual("Search length", f"Before submit the input holds {min(size, maximum)} characters "
                                 f"(maximum {maximum}). After submit the query matches the accepted input and the "
                                 "page presents results or a clear empty state without an error.")], kind="boundary")
        else:
            self.gap(3, "No browser maxlength was available for upper boundary checks")
        if terms:
            prefix = terms[0][0].split()[0]
            self.add(3, "Check autocomplete relevance and selection", [click(opener), fill(field, prefix),
                     click("First matching autocomplete suggestion")],
                     [manual("Suggestions", f"After entering {prefix}, matching options appear. Selecting one opens its "
                             "matching URL and content. Record unavailable if suggestions are disabled.")],
                     pre="Autocomplete is enabled and has a suggestion for this prefix.")

    def guest(self):
        account = self.control("account", "My Account toggle")
        login, register = self.control("login", "Sign In link"), self.control("register", "Create an Account link")
        self.add(4, "Show guest account choices", [click(account)], [
            check("hidden", login, at=1), check("hidden", register, at=1),
            check("visible", login, at=2), check("visible", register, at=2)])
        for target, label, path, content in ((login, "Sign In", "/customer/account/login", "Customer login form"),
                                             (register, "Create an Account", "/customer/account/create", "Registration form")):
            self.navigate(4, "Open " + label, dict(path=path, label=content, external=False), target,
                          [click(account)], heading=False)
        self.add(4, "Guest account access is restricted", [click("My Account link in the footer")],
                 [status(), check("visible", "Customer login form"), check("hidden", "Customer orders and private details"),
                  manual("Guest destination", "The final URL is the login route, not the authenticated dashboard.")],
                 kind="negative")
        cart = self.control("cart", "Minicart toggle")
        close = self.control("close", "Close minicart")
        for action, step in (("Close button", click(close)), ("Continue Shopping", click("Continue Shopping button"))):
            self.add(5, f"Open empty minicart and dismiss using {action}", [click(cart), step],
                     [check("hidden", "My Cart drawer", at=1), check("visible", "My Cart drawer", at=2),
                      check("visible", "Cart is empty notice", at=2), check("hidden", "My Cart drawer", at=3)],
                     pre="Guest cart is empty.")
        self.add(5, "Check cart totals after changing quantity", [click(cart), fill("Item quantity", "2"),
                 click("Update quantity")], [manual("Cart totals", "Before update a single item has quantity 1. "
                 "After update it has quantity 2, unchanged name, options and unit price, and subtotal twice the unit price.")],
                 pre="Use an isolated guest cart with one non-discounted item and two units available.", writes=True)

    def content(self):
        inv = self.inventory
        self.add(6, "Hero and promotional images load", [], [manual("Homepage promotions",
                 "Every promotional image finishes loading with positive natural width. The hero text and CTA "
                 "are legible, unobscured and keyboard reachable.")], kind="ui")
        for row in inv["promos"]:
            self.navigate(6, "Follow promotion: " + row["label"], row, row["id"], heading=False)
        if "theme" in inv["controls"]:
            self.add(6, "Preview and restore theme colours", [click(self.control("theme", "Colour preview")),
                     click(self.control("theme", "Colour preview"), "Repeat until the original palette returns")], [manual("Colour controls", "The preview changes the theme "
                     "without obscuring content. Restoring the original selection returns the initial palette.")], kind="ui")
        for group in inv["sliders"]:
            self.add(6, f"Move {group} carousel forward and back", [click(f"{group} Next slide"),
                     click(f"{group} Previous slide")], [manual(group, "Record the first visible card. Next shows a "
                     "different set of cards without gaps or overlap. Previous restores the first card and order.")], kind="ui")
            self.add(13, f"Skip the {group} carousel with the keyboard", [press(f"Skip {group} carousel link")],
                     [check("focused", f"Content immediately after the {group} carousel")], kind="ui")
        if not inv["cards"]:
            self.gap(7, "No homepage product cards were discovered")
        for card in inv["cards"]:
            label = f'{card["group"]} / {card["label"]}'
            pre = f'Scroll the {card["group"]} carousel until {card["label"]} is in view.'
            self.add(7, "Inspect product card: " + label, [], [
                check("visible", card["id"]), check("visible", f"{label} product image"),
                check("visible", f"{label} product price"),
                manual(label, "Compare the name and applicable price with the detail page for the same configuration. Image loads with meaningful alt text. "
                       "If reviews exist, the displayed rating and count agree with the detail page.")], kind="ui", pre=pre)
            for part, target in (("name", card["id"]), ("image", f"{label} product image")):
                self.navigate(7, f"Open by {part}: {label}", card, target)
                case = self.cases[-1]
                case.preconditions.append(pre)
                case.steps[-1].note = f"Record the card name and price before selecting the {part} of {label}."
                if part == "name":
                    case.assertions.append(check("visible", "Displayed product price",
                        says="The product detail page displays a price.",
                        ref=self.refs["R7"]))
            if card["image"] != card["path"]:
                self.findings.append(f"{label}: product name and image link destinations differ or an image link is missing.")
        if not inv["cards"]:
            self.gap(8, "No product controls available for guest action tests")
            return
        actions = {a for card in inv["cards"] for a in card["actions"]}
        for action, criterion in (
                ("Add to Cart", "Cart count increases by one. The drawer shows the selected product and the expected price."),
                ("Add to Wish List", "The guest is prompted to sign in or sees a login page. No account is created."),
                ("Add to Compare", "The comparison count increases by one. The comparison list contains this product once.")):
            card = next((x for x in inv["cards"] if action in x["actions"] and not x["options"]), None)
            if not card:
                self.gap(8, f"No simple product with {action} available. Discovered actions: {sorted(actions)}")
                continue
            title = f'{action} for {card["label"]} in {card["group"]}'
            self.add(8, title, [click(title)], [manual(action, criterion)], writes=True,
                     pre="Use a disposable guest session with empty cart and comparison list. Record the initial counts.")
        option = next((x for x in inv["cards"] if x["options"]), None)
        if option:
            item = option["label"]
            self.add(8, f"Required options missing for {item}", [click(f"Add to Cart for {item}")],
                     [manual(item, "No item is added. Missing required selections are identified or the correct "
                             "product page opens for configuration.")], kind="negative", writes=True)
            self.add(8, f"Select size and colour for {item}", [click(f"First available size for {item}"),
                     click(f"First available colour for {item}"), click(f"Add to Cart for {item}")],
                     [manual(item, "Selected options become active and unavailable combinations cannot be selected. "
                             "The cart shows exactly one unit with the selected size, colour and matching price.")],
                     writes=True)
        else:
            self.gap(8, "No configurable product options were found")

    def footer(self):
        email = self.control("newsletter", "Newsletter email")
        if "newsletter" in self.inventory["controls"]:
            for title, value, expected in (("empty", "", "required field error and validity.valueMissing is true"),
                    ("malformed", "invalid@", "email format error and validity.typeMismatch is true"),
                    ("valid", "guest@example.test", "no format error and checkValidity() is true")):
                self.add(9, f"Newsletter input: {title}", [*([fill(email, value)] if value else []),
                         press(email, "Tab")], [manual("Newsletter email", "Run reportValidity() on the newsletter "
                         f"field without submitting. Expect {expected}. No subscription request is sent.")],
                         kind="functional" if title == "valid" else "negative")
        else:
            self.gap(9, "Newsletter email field unavailable in the live footer")
        for row in self.inventory["footer"]:
            label = row["label"]
            if label.casefold() == "my account":
                row = {**row, "path": "/customer/account/login"}
            self.navigate(10, "Footer: " + label, row, row["id"], heading=False)
        if not self.inventory["footer"]:
            self.gap(10, "No footer links were found")
        self.add(10, "Footer copyright", [], [manual("Copyright", "Scroll to the footer. The copyright notice is "
                 "visible, readable and identifies the store owner without overlapping links.")], kind="ui")

    def quality(self):
        self.add(11, "Homepage response and browser errors", [Step(action="reload")],
                 [status(), manual("Browser console and network", "Monitor through reload and header interactions. "
                  "No uncaught exceptions or failed essential scripts, styles or images. Record URL and error for each failure.")],
                 kind="regression")
        self.add(11, "Audit homepage destinations", [], [manual("Homepage links", "Inspect each header, main and footer "
                 "link. Flag empty or placeholder destinations, broken anchors, 4xx/5xx, loops and unrelated redirects. "
                 "Verify approved read-only destinations against link labels and final content.")], kind="regression")
        for size in ("1440 x 900 desktop", "768 x 1024 tablet", "390 x 844 mobile"):
            self.add(12, f"Full-page layout at {size}", [], [manual("Responsive layout", "Scroll from header to footer "
                     "and open navigation. Document scrollWidth must not exceed clientWidth. Check all controls, text, "
                     "cards and images for clipping, overlap and inaccessible off-screen content. Verify hover, active "
                     "and focus feedback where supported.")], kind="ui", pre=f"Set the viewport to {size} before loading.")
        self.add(13, "Keyboard navigation and focus order", [press("Page", "Tab"), press("Page", "Shift+Tab")],
                 [manual("Keyboard focus", "Repeat through all interactive elements in both directions. Focus follows "
                  "a logical reading order, stays visible and never gets trapped. Enter or Space activates controls, "
                  "Escape dismisses menus and returns focus to the trigger.")], kind="ui")
        self.add(13, "Accessible labels and alternative text", [], [manual("Accessibility tree", "Inspect every button, "
                 "input and link for a meaningful accessible name. Informative images have equivalent alt text. "
                 "Decorative images are ignored by assistive technology.")], kind="ui")
        self.add(14, "Reload preserves the homepage", [Step(action="reload")],
                 [status(), check("visible", "Homepage hero"), manual("Reload", "The URL is unchanged. The header, "
                  "product groups and footer appear once with no new errors.")], kind="regression")
        if self.inventory["menu"]:
            link = self.inventory["menu"][0]
            self.add(14, "Return from category with browser Back", [click(link["id"], link["label"]), Step(action="go_back")],
                     [check("visible", "Category heading", at=2), check("visible", "Homepage hero", at=3),
                      manual("Browser history", "After Back the URL is the homepage and navigation still works.")],
                     kind="regression")
        for toggle, panel in (("searchIcon", "Search field"), ("account", "Guest account menu"), ("cart", "My Cart drawer")):
            opener = self.control(toggle, toggle)
            closer = self.control("close", "Close minicart") if toggle == "cart" else opener
            self.add(14, f"Open and close {panel} three times", [click(t) for t in [opener, closer]*3],
                     [check("visible" if i % 2 == 0 else "hidden", panel, at=i) for i in range(1, 8)]
                     + [manual(panel, "Inspect the DOM after the last close. Exactly one panel exists and no overlay obstructs the page.")],
                     kind="regression")

    def build(self):
        for area, controls in ((1, ("logo",)), (3, ("searchIcon", "search", "submit")),
                               (4, ("account", "login", "register")), (5, ("cart", "close"))):
            for key in controls:
                if not self.inventory["controls"].get(key, {}).get("id"):
                    self.gap(area, f"Required homepage control was not found: {key}")
        self.header()
        self.search()
        self.guest()
        self.content()
        self.footer()
        self.quality()
        return DesignerOutput(cases=self.cases, not_covered=self.gaps)


def area_coverage(cs):
    """Count concrete checks separately from explanations, rejections and open questions."""
    rows = []
    for req in cs.requirements:
        rid = req["id"]
        valid = [c for c in cs.cases if rid in c.requirement_ids and c.assertions and c.steps
                 and not c.needs_clarification and not c.review.get("gate_problems")
                 and c.review.get("status") not in ("rejected_by_user", "rejected_by_checks")]
        planned = {o["id"] for o in cs.obligations if o["requirement_id"] == rid}
        covered = {oid for c in valid for oid in c.covers}
        missing = len(planned - covered) + sum(n.requirement_id == rid for n in cs.not_covered)
        rows.append({"Area": f"{rid} {req['text']}", "Browser candidates": sum(c.automatable for c in valid),
                     "Manual": sum(not c.automatable for c in valid), "Gaps": max(int(not valid), missing)})
    return rows


def design_homepage(folder, brief, m, repo):
    from .design_checks import set_from_output, validate_cases
    from .design_stage import _finish, map_state, write_outputs

    inventory = m.validation.get("inventory")
    if not inventory or not (m.validation.get("live") or {}).get("ok"):
        raise ValueError("Homepage inventory unavailable. Run the live probe before designing homepage cases.")
    plan = HomepagePlan(brief, inventory)
    draft = plan.build()
    stage = {"n": 3, "name": "Designer", "profile": brief.stage["profile"], "ui_map": map_state(folder, m),
             "done_by": "Guest homepage checks from live controls and task requirements",
             "observations": plan.findings, "rounds": []}
    cs = set_from_output(draft, brief, m, stage)
    cs.obligations = [o.model_dump() for o in plan.obligations]
    validate_cases(cs, brief, m, repo, None, obligations=plan.obligations)
    names = {t.id: t.name for t in m.targets}
    for case in cs.cases:
        for step in case.steps:
            if step.target in names and not step.note:
                step.note = names[step.target]
    _finish(cs, stage)
    return {"cases": cs, "paths": write_outputs(cs, [], folder), "run_dir": str(folder)}

