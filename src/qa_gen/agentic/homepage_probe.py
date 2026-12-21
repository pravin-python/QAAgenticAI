"""Read-only homepage inventory for the guest storefront playbook."""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

from .models import ContextBrief, Requirement, UiMap, UiPage, UiTarget

PROFILE = "guest_homepage"
# Preserve each numbered task as a separate requirement, including non-template checks.
AREAS = ("header", "categor", "search", "account", "cart", "banner", "product",
         "add to cart", "newsletter", "footer", "broken", "responsive", "keyboard", "refresh")


_BULLET = re.compile(r"^\s*(?:\d+[.)]|[-*\u2022\u2013])?\s*")


def area_rows(body):
    """The checklist as [(n, line)], one row per area of AREAS in order, or None when the task has no such list.

    Accepts a numbered list (`1. Header ...`) and the same list without numbers or with bullets (`- Header ...`), since a
    pasted task often loses its numbering, or all its line breaks (then each sentence is one item). An unnumbered list
    must be one contiguous block of lines or sentences, each naming its area in order, so prose that merely mentions
    these words does not switch the playbook on."""
    rows = re.findall(r"(?m)^\s*(\d+)[.)]\s+([^\n]+)", body)
    if len(rows) == len(AREAS) and all(int(n) == i and AREAS[i-1] in line.lower()
                                       for i, (n, line) in enumerate(rows, 1)):
        return rows
    # one segment per line, and per sentence inside a line: a pasted list can lose its line breaks and arrive as one
    # paragraph ("Header, logo and navigation. All main categories ... . Search icon ...")
    lines = [seg for ln in body.splitlines() if ln.strip()
             for seg in (_BULLET.sub("", s).strip() for s in re.split(r"(?<=[.;])\s+", ln.strip())) if seg]
    for start, first in enumerate(lines):
        if AREAS[0] not in first.lower():
            continue
        block = lines[start:start + len(AREAS)]
        if len(block) == len(AREAS) and all(area in ln.lower() for area, ln in zip(AREAS, block)):
            return [(str(i), ln) for i, ln in enumerate(block, 1)]
    return None


def homepage_brief(task, url, project, run_id, kb):
    """Select only the complete numbered guest checklist. Other tasks keep the usual flow."""
    from .pipeline import EXPECTED_HEADER

    body, _, expected = task.partition("\n\n" + EXPECTED_HEADER + "\n")
    clues = kb.get("live_clues") or {}
    if (not url or urlsplit(url).path not in ("", "/") or urlsplit(url).query
            or not expected or not clues or "homepage" not in body.lower()
            or "guest" not in body.lower() or "signed-in customer" in body.lower()
            or not any(t.lower().startswith("hyva/") for t in clues.get("themes_seen", []))):
        return None
    rows = area_rows(body)
    if rows is None:
        return None
    reqs = [Requirement(id=f"R{n}", text=line.strip(), task_quote=line.strip(), status="task_specified",
                        pages=["/"]) for n, line in rows]
    return ContextBrief(run_id=run_id, project=project, mode="task", task=task, url=url,
                        kb={k: kb.get(k) for k in ("commit", "snapshot", "theme", "live_clues", "thorough")},
                        requirements=reqs, candidate_urls=["/"],
                        stage={"n": 1, "name": "Context", "profile": PROFILE,
                               "done_by": "Numbered guest homepage tasks and user acceptance criteria"},
                        validation={"ok": True}, done_when={"all_requested_areas_preserved": True})


def entry_map(brief):
    from .explore_stage import map_from_output
    from .models import ExplorerOutput

    page = UiPage(path="/", requirement_ids=[r.id for r in brief.requirements], how_to_reach=["Open /"])
    return map_from_output(ExplorerOutput(targets=[], pages=[page]), brief,
                           {"name": "Explorer", "n": 2, "profile": PROFILE,
                            "done_by": "Homepage entry page followed by live control discovery"})


# Only keep labels, short public paths and presentation data. Never collect form values or session URLs.
_INVENTORY = r"""() => {
 const all = (sel, root=document) => [...root.querySelectorAll(sel)];
 const text = el => (el?.textContent || '').replace(/\s+/g,' ').trim().slice(0,120);
 const visible = el => !!el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
 const link = a => {
   const href = a.getAttribute('href')?.trim() || '';
   const local = a.origin === location.origin;
   const valid = /^https?:$/.test(a.protocol) && href && !href.startsWith('#');
   return {label:text(a) || a.getAttribute('aria-label') || text(a.querySelector('img')),
           path: valid ? (local ? a.pathname.split('/referer/')[0] : a.origin+a.pathname) : '',
           external:!local, shown:visible(a)};
 };
 const controls = {};
 for (const [name, selector] of Object.entries({
   logo:'header a:has(img[alt])', searchIcon:'#menu-search-icon', search:'#search',
   submit:'#search_mini_form button[type=submit]', account:'#customer-menu',
   login:'header a[id="customer.header.sign.in.link"]', register:'header a[id="customer.header.register.link"]',
   cart:'#menu-cart-icon', close:'header button[aria-label="Close minicart"]',
   newsletter:'footer input[type=email]', subscribe:'footer button[type=submit]',
   theme:'main button[x-data="demoThemeToggle"]'
 })) {
   const nodes = all(selector);
   if(nodes.length) controls[name] = {selector,count:nodes.length,visible:nodes.some(visible)};
 }
 const nav = all('header nav').find(n=>visible(n) && n.querySelector('a.level-0'));
 const menu = [];
 let parent = '';
 for(const a of all('a',nav || document.createElement('nav'))) {
   const row = link(a);
   if(a.classList.contains('level-0')) {parent=row.label; row.parent='';}
   else row.parent=parent;
   menu.push(row);
 }
 const cards = all('main form.product-item').map(form=>{
   const a=form.querySelector('a.product-item-link'), image=form.querySelector('a.product-item-photo');
   if(!a) return null;
   return {...link(a), group:form.closest('section')?.getAttribute('aria-label') || 'Products',
     image:image ? link(image).path : '', price:text(form.querySelector('.price')),
     rating:!!form.querySelector('.rating-summary'), options:!!form.querySelector('[class*="swatch"]'),
     actions:all('button[aria-label]',form).map(b=>b.ariaLabel.split(text(a))[0].trim())};
 }).filter(Boolean);
 return {controls,menu,cards, maxLength:document.querySelector('#search')?.maxLength,
    sliders:all('main section:has([data-next])').map(s=>s.getAttribute('aria-label')).filter(Boolean),
    promos:all('main a').filter(a=>visible(a)&&!a.closest('form,section.product-slider')&&!a.hash).map(link),
    footer:all('footer a').filter(visible).map(link)};
}"""


def capture(url):
    """Call only with the URL already checked against the project's host allowlist."""
    from playwright.sync_api import sync_playwright

    origin = urlsplit(url)
    with sync_playwright() as pw:
        from pathlib import Path
        channel = None if Path(pw.chromium.executable_path).is_file() else "chrome"
        browser = pw.chromium.launch(headless=True, channel=channel)
        try:
            ctx = browser.new_context(viewport={"width": 1280, "height": 720}, service_workers="block")

            def restrict(route):
                u = urlsplit(route.request.url)
                if (u.scheme, u.netloc) == (origin.scheme, origin.netloc) and route.request.method in ("GET", "HEAD"):
                    route.continue_()
                else:
                    route.abort()

            ctx.route("**/*", restrict)
            page = ctx.new_page()
            response = page.goto(url, wait_until="load", timeout=45000)
            if not response or response.status != 200 or urlsplit(page.url).path != "/":
                raise ValueError("The storefront did not return the homepage with HTTP 200")
            return page.evaluate(_INVENTORY)
        finally:
            browser.close()


def save_inventory(folder, m: UiMap, inventory):
    from .explore_stage import write_map

    m.targets = []
    m.pages = [page for page in m.pages if page.path == "/"]
    for path in dict.fromkeys(row["path"] for row in inventory["menu"] if not row["external"]
                              and row["path"].startswith("/") and row["path"] != "/"):
        m.pages.append(UiPage(path=path, requirement_ids=["R2"], note="Linked from the desktop menu"))
    by_id = {}
    groups = {1: ["logo"], 3: ["searchIcon", "search", "submit"], 4: ["account", "login", "register"],
              5: ["cart", "close"], 6: ["theme"], 9: ["newsletter", "subscribe"]}

    def add(area, name, kind, selector, shown, count=1):
        tid = f"T{len(m.targets)+1}"
        live = {"count": count, "visible": shown}
        target = UiTarget(id=tid, page="/", requirement_ids=[f"R{area}"], kind=kind, name=name,
                          locator=f"page.locator({json.dumps(selector)})" if selector else None,
                          locator_basis="css" if selector else "semantic", live=live,
                          note="Discovered on the rendered homepage")
        m.targets.append(target)
        by_id[tid] = live
        return tid

    for area, keys in groups.items():
        for key in keys:
            rec = inventory["controls"].get(key)
            if rec:
                kind = "field" if key in ("search", "newsletter") else "link" if key in ("logo", "login", "register") else "button"
                rec["id"] = add(area, key, kind, rec["selector"], rec["visible"], rec["count"])
    for group, area in (("menu", 2), ("promos", 6), ("cards", 7), ("footer", 10)):
        for row in inventory[group]:
            prefix = row.get("parent") or row.get("group") or group
            name = f"{prefix} link \"{row['label']}\""
            row["id"] = add(area, name, "link", None, row["shown"])
    m.coverage = {rid: [t.id for t in m.targets if rid in t.requirement_ids] for rid in m.pages[0].requirement_ids}
    m.validation = {"ok": True, "live": {"ok": True, "targets": len(m.targets)}, "inventory": inventory}
    write_map(m, folder)
    report = {"pages": {"/": {"status": 200, "error": None}}, "targets": by_id, "inventory": inventory}
    (folder / "live_probe.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf8")
    return {**m.validation["live"], "pages": report["pages"], "counts": {
        k: len(inventory[k]) for k in ("menu", "cards", "sliders", "promos", "footer")}}
