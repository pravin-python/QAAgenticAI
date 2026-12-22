from __future__ import annotations

"""Live probe (stage 2b): one read-only visit of the live pages of `ui_map.json`, to learn what the code cannot say: is each
target's element really visible when the page loads, or hidden behind an icon, menu or tab? The code (templates) says an
element exists; CSS and scripts decide whether a visitor sees it. Without this the designer writes "wait until the search box is
visible" for a box that opens only after a click, and every such case fails in the executor.

Result: `live_probe.json` in the run folder and, for every target the probe reached, `target.live` in `ui_map.json`
(`count`, `visible`, `hidden_by`, `reveal`). A target that is hidden at load and has a verified `reveal` also gets the click
in its `navigation`, which the designer turns into a step. The probe loads pages and clicks one opener per hidden target; it
types, submits and logs in nowhere. The same host rule as the executor applies (`validate_target_url`: production hosts are
refused unless listed), and every request to another host is blocked.
"""

import json
import re
from html.parser import HTMLParser
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

PROBE_TIMEOUT_S = 600
_GENERIC = {"input", "text", "form", "button", "field", "element", "header", "main", "wrapper", "container", "content", "icon", "page"}


def describe_in_words(d: Any) -> str:
    """The element as a person sees it (`button named "Menu"`, `region that contains the text "Contact Us"`) from the probe's description.
    This is what the executor is told: class names are not on the page, so a name made of one finds nothing."""
    if not isinstance(d, dict):
        return ""
    role = str(d.get("role") or "").strip()
    name = str(d.get("name") or "").strip()
    text = str(d.get("text") or "").strip()
    within = str(d.get("within") or "").strip()
    if name:
        return f'{role or "element"} named "{name}"'
    if text:
        return f'{role or "container"} that contains the text "{text[:40]}"'
    base = f'{role or "element"} with no visible name or text (probably an icon only)'
    pinned = str(d.get("pinned") or "").strip()
    if pinned:  # fixed to the window: it is not in any section of the page, so no heading helps find it
        return f"{base}, fixed to the {pinned} of the window (not inside any section of the page)"
    landmark = str(d.get("landmark") or "").strip()
    where = str(d.get("where") or "").strip()
    if landmark:  # a header control is found by where it is on screen, not by a heading elsewhere in the header
        return f"{base}, in the {landmark}" + (f" ({where} of the window)" if where else "")
    if within:
        return f'{base}, inside the part headed "{within}"'
    return f"{base} ({where} of the window)" if where else base


def _tokens(target: Any) -> List[str]:
    """Words that tie an opener to the hidden element: ids and classes in its locator, and its name."""
    words = re.findall(r"[A-Za-z][A-Za-z0-9]{3,}", " ".join([target.locator or "", target.name or ""]).replace("-", " ").replace("_", " "))
    out: List[str] = []
    for w in (w.lower() for w in words):
        if w not in _GENERIC and w not in {"page", "locator", "getbyrole", "name", "role", "first", "button"} and w not in out:
            out.append(w)
    return out[:6]


_THEME_ASSET_RE = re.compile(r"/static/(?:version\d+/)?frontend/([A-Za-z0-9_]+/[A-Za-z0-9_]+)/")
_FORM_RE = re.compile(r"<form\b([^>]*)>(.*?)</form>", re.I | re.S)
_ATTR_RE = re.compile(r"""([a-zA-Z_:][\w:.-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_CTRL_RE = re.compile(r"<(input|button|select|textarea)\b([^>]*)>", re.I)
_CONTAINER_CLASS_RE = re.compile(r'\bclass\s*=\s*["\']([^"\']+)["\']', re.I)


def _attrs(raw: str) -> Dict[str, str]:
    return {m.group(1).lower(): (m.group(2) if m.group(2) is not None else m.group(3) or "") for m in _ATTR_RE.finditer(raw or "")}


def _action_signature(action: str, method: str) -> Tuple[str, str]:
    """Generic form action signature: collapses per-item IDs/tokens (`.../product/1327/`, `/uenc/.../`) so repeating
    product-card/list forms never crowd out header, search, login or newsletter forms."""
    p = urlsplit(action or "").path or "/"
    p = re.sub(r"/uenc/[^/]+", "/uenc/<tok>", p)
    p = re.sub(r"/\d+(?=/|$)", "/<id>", p)
    return (method or "get").lower(), p.rstrip("/") or "/"


class _Outline(HTMLParser):
    """What a page is made of, read from plain HTML semantics (no site, theme or framework class names): the headings,
    the `<select>` controls with their label and options, the labelled `<nav>` landmarks with their links, and the buttons.
    It tells the researcher which components the live page really has, whatever the platform."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title, self.headings, self.selects, self.navs, self.buttons = "", [], [], [], []
        self._labels: Dict[str, str] = {}
        self._text: List[str] = []
        self._in: List[str] = []   # open tags we collect text for: title, h1-h3, button, label, option, a
        self._sel: Optional[Dict[str, Any]] = None
        self._nav: Optional[Dict[str, Any]] = None
        self._label_for = ""
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag in ("script", "style", "noscript", "template"):
            self._skip += 1
        if self._skip:
            return
        if tag in ("title", "h1", "h2", "h3", "button", "option", "a") or tag == "label":
            self._in.append(tag)
            self._text.append("")
            if tag == "label":
                self._label_for = a.get("for", "")
            if tag == "option" and self._sel is not None:
                self._sel["_v"] = a.get("value", "")
        if tag == "select":
            self._sel = {"id": a.get("id", ""), "name": a.get("name", ""), "label": a.get("aria-label", ""), "options": []}
        elif tag == "nav" and len(self.navs) < 8:
            self._nav = {"label": a.get("aria-label", ""), "links": []}
        elif tag == "input" and a.get("type", "").lower() in ("submit", "button") and a.get("value"):
            self.buttons.append(a["value"].strip())

    def handle_data(self, data):
        if not self._skip and self._text:
            self._text[-1] += data

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "template"):
            self._skip = max(0, self._skip - 1)
            return
        if self._skip:
            return
        if tag == "select" and self._sel is not None:
            sel, self._sel = self._sel, None
            sel.pop("_v", None)
            if sel["options"]:
                self.selects.append(sel)
        elif tag == "nav" and self._nav is not None:
            nav, self._nav = self._nav, None
            if nav["links"]:
                self.navs.append({"label": nav["label"], "links": nav["links"][:12]})
        if tag in self._in and tag in ("title", "h1", "h2", "h3", "button", "option", "label", "a"):
            while self._in and self._in[-1] != tag:
                self._in.pop(); self._text.pop()
            if not self._in:
                return
            self._in.pop()
            text = " ".join(self._text.pop().split())
            if not text:
                return
            if tag == "title":
                self.title = text[:120]
            elif tag in ("h1", "h2", "h3") and len(self.headings) < 15:
                self.headings.append(f"{tag}: {text[:80]}")
            elif tag == "button" and text not in self.buttons and len(self.buttons) < 25:
                self.buttons.append(text[:60])
            elif tag == "label" and self._label_for:
                self._labels[self._label_for] = text[:60]
            elif tag == "option" and self._sel is not None and len(self._sel["options"]) < 12:
                self._sel["options"].append(text[:40])
            elif tag == "a" and self._nav is not None and text not in self._nav["links"]:
                self._nav["links"].append(text[:40])

    def result(self) -> Dict[str, Any]:
        for s in self.selects:
            s["label"] = s["label"] or self._labels.get(s["id"], "")
            for k in [k for k, v in s.items() if v == ""]:
                s.pop(k)
        out = {"title": self.title, "headings": self.headings, "selects": self.selects[:8], "navs": self.navs,
               "buttons": self.buttons[:25]}
        return {k: v for k, v in out.items() if v}


def page_outline(raw: str) -> Dict[str, Any]:
    p = _Outline()
    try:
        p.feed(raw)
        p.close()
    except Exception:  # noqa: BLE001 - a hint only; broken markup must never stop a run
        pass
    return p.result()


def _parse_live_html(raw: str, safe_url: str) -> Dict[str, Any]:
    themes_seen: Dict[str, int] = {}
    for m in _THEME_ASSET_RE.finditer(raw):
        t = m.group(1)
        themes_seen[t] = themes_seen.get(t, 0) + 1
    forms: List[Dict[str, Any]] = []
    seen_sigs: set = set()
    for fm in _FORM_RE.finditer(raw):
        fa = _attrs(fm.group(1))
        sig = _action_signature(fa.get("action") or "", fa.get("method") or "get")
        fid = (fa.get("id") or "").strip()
        # Keep unique forms (by action signature, or distinct non-numbered id) so repeating item forms appear once.
        id_base = re.sub(r"[-_]\d+$", "", fid)
        sig_key = (sig[0], sig[1], id_base)
        if sig_key in seen_sigs:
            continue
        seen_sigs.add(sig_key)
        ctrls = []
        for cm in _CTRL_RE.finditer(fm.group(2)):
            ca = _attrs(cm.group(2))
            if ca.get("type", "").lower() == "hidden" and ca.get("name") in ("form_key", "uenc"):
                continue
            item = {k: ca[k] for k in ("id", "name", "type", "placeholder", "title", "class") if ca.get(k)}
            if item:
                item["tag"] = cm.group(1).lower()
                ctrls.append(item)
        entry: Dict[str, Any] = {k: fa[k] for k in ("id", "action", "method", "class") if fa.get(k)}
        if ctrls:
            entry["controls"] = ctrls[:6]
        if entry:
            forms.append(entry)
    # Sort so named forms and GET forms (e.g. search, filter, login) appear first if capped at 15.
    forms.sort(key=lambda f: (0 if f.get("id") else 1, 0 if (f.get("method") or "get").lower() == "get" else 1))
    forms = forms[:15]
    markers: Dict[str, int] = {}
    for cm in _CONTAINER_CLASS_RE.finditer(raw):
        for tok in cm.group(1).split():
            tl = tok.lower()
            if any(p in tl for p in ("carousel", "slider", "brand", "search", "instant", "mgs-", "owl-", "minicart", "swatch")):
                markers[tok] = markers.get(tok, 0) + 1
    from .category_navigation import MenuParser

    menu = MenuParser(safe_url)
    try:
        menu.feed(raw)
        menu.close()
    except ValueError:
        menu.links.clear()
    top_markers = [k for k, _ in sorted(markers.items(), key=lambda kv: (-kv[1], kv[0]))[:20]]
    return {
        "url": safe_url,
        **({"category_links": menu.links} if menu.links else {}),
        "themes_seen": [k for k, _ in sorted(themes_seen.items(), key=lambda kv: (-kv[1], kv[0]))],
        "forms": forms,
        "page_outline": page_outline(raw),
        "notable_classes": top_markers,
        "has_instantsearch_markup": "instantsearch" in raw.lower() or "mgs-instant" in raw.lower(),
    }


def prescan_live_page(url: Optional[str], project_id: str, allow_hosts: Sequence[str] = (),
                      timeout_s: float = 8.0) -> Dict[str, Any]:
    """Lightweight read-only HTML pre-scan before Stage 1 (no browser launch, never raises).
    Collects the live storefront theme from `/static/.../frontend/<Vendor>/<theme>/`, deduplicated `<form>` actions &
    controls, and notable widget/component class tokens so Stage 1 cites the files the live page actually renders."""
    if not url:
        return {}
    try:
        import urllib.request
        from urllib.parse import urlsplit

        from src.execution.browser_session import validate_target_url
        from src.qa_gen.agentic.exec_data import load_exec_settings

        configured = list(getattr(load_exec_settings(project_id), "allowed_hosts", None) or [])
        hosts = sorted({h.strip().lower() for h in [*configured, *allow_hosts] if h and h.strip()})
        safe_url = validate_target_url(url, hosts)
        req = urllib.request.Request(safe_url, headers={"User-Agent": "Mozilla/5.0 QAAgenticAI-Prescan/1.0"})
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 - validated by validate_target_url
            final_url = resp.geturl()
            if urlsplit(final_url).hostname != urlsplit(safe_url).hostname and (urlsplit(final_url).hostname or "").lower() not in hosts:
                return {}
            raw = resp.read(750_000).decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001 - best-effort helper; offline/blocked environments skip cleanly
        return {}
    return _parse_live_html(raw, safe_url)


_QUOTED = re.compile(r'"([^"\n]{2,60})"|\u201c([^\u201d\n]{2,60})\u201d')
MAX_LABELS_PER_PAGE = 10


def requirement_labels(run_dir: Path) -> Dict[str, Dict[str, List[str]]]:
    """Page path -> {label: [requirement ids]}: the short texts the task quotes ("Shop Now", "Load More", "Popular Products")
    for the pages its requirements are on. A quoted sentence (a message that appears after an action, ending in `.` / `!` / `?`, or
    longer than 5 words) is left out: "not on the page as loaded" would say nothing about it. {} when requirements.json is missing."""
    try:
        d = json.loads((Path(run_dir) / "requirements.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    candidates = [c for c in d.get("candidate_urls") or [] if isinstance(c, str) and c.startswith("/")]
    out: Dict[str, Dict[str, List[str]]] = {}
    for r in d.get("requirements") or []:
        if not isinstance(r, dict):
            continue
        named = [p.strip() for p in r.get("pages") or [] if isinstance(p, str) and p.strip()]
        pages = [p for p in named if p.startswith("/") and "{" not in p] if named else candidates[:1]
        for page in pages:
            for m in _QUOTED.finditer(f"{r.get('text') or ''} {r.get('task_quote') or ''}"):
                label = " ".join((m.group(1) or m.group(2) or "").split())
                if not re.search(r"[A-Za-z]", label) or label[-1] in ".!?" or len(label.split()) > 5 or label.startswith("/") or "{" in label:
                    continue
                ids = out.setdefault(page, {}).setdefault(label, [])
                if str(r.get("id")) not in ids:
                    ids.append(str(r.get("id")))
    # Navigation starts on the page supplied by the user. Its named link can be
    # missing from the KB even when the destination has a known route.
    task = d.get("task") or ""
    if d.get("url") and re.match(r"(?i)^(open|click|follow|select)\b", task):
        entry = urlsplit(d["url"]).path or "/"
        for match in _QUOTED.finditer(task):
            label = (match[1] or match[2]).strip()
            if not re.fullmatch(r"[\w &'-]{2,60}", label) or label.lower() not in task.split("\n\n")[0].lower():
                continue
            ids = [r["id"] for r in d.get("requirements", []) if isinstance(r, dict) and r.get("id")
                   and label.lower() in str(r.get("text") or "").lower()]
            if ids:
                out.setdefault(entry, {}).setdefault(label, ids)
    return {p: dict(list(ls.items())[:MAX_LABELS_PER_PAGE]) for p, ls in out.items()}


def probe_inputs(ui_map: Any, candidates: Optional[Dict[str, List[Dict[str, Any]]]] = None,
                 labels: Optional[Dict[str, Dict[str, List[str]]]] = None) -> List[Dict[str, Any]]:
    """Pages to visit with the targets on them. Only fixed paths (no `{term}` templates) and targets with a locator;
    runtime targets (a validation message a script writes after a submit) are not on a freshly loaded page, so they are
    not probed. `candidates`: per target id, locators of the same control in other templates (code_candidates)."""
    by_page: Dict[str, List[Dict[str, Any]]] = {}
    for t in ui_map.targets:
        if not t.locator or getattr(t, "runtime", False) or "{" in (t.page or "") or not (t.page or "").startswith("/"):
            continue
        by_page.setdefault(t.page, []).append({"id": t.id, "kind": t.kind, "locator": t.locator, "tokens": _tokens(t),
                                               "alternatives": list(t.alternatives or []),
                                               "candidates": [{"locator": c["locator"]} for c in (candidates or {}).get(t.id, [])]})
    for p in labels or {}:  # a page with only quoted labels (the map has no target on it) is still visited
        by_page.setdefault(p, [])
    return [{"path": p, "targets": ts, **({"labels": list(labels[p])} if labels and labels.get(p) else {})} for p, ts in by_page.items()]


_CONTROL_KINDS = {"field", "button", "link", "form"}
MAX_CANDIDATES = 4


def code_candidates(m: Any, run_dir: Path) -> Dict[str, List[Dict[str, Any]]]:
    """Per control target (field, button, link, form): the same control written in another template of its module, as
    {locator, eid, citation}. A form posts the same field names wherever it is drawn (the header mini-login and the login
    page both post `login[username]`), and a button keeps its role and name; when the map chose the copy the live page
    does not render, the probe finds the one it does. From code only; {} when there is no code mirror."""
    out: Dict[str, List[Dict[str, Any]]] = {}
    try:
        from src.config import get_settings
        from src.qa_gen.agentic.context_checks import RepoAtCommit
        from src.qa_gen.agentic.explore_checks import (_best_locator, _file_records, _placed_on_page, _resolve_eid,
                                                       _role_names, _sibling_templates, page_handle)
        from src.qa_gen.agentic.explore_stage import load_brief

        brief = load_brief(run_dir)
        kb = brief.kb or {}
        rd = get_settings().raw_dir / brief.project / "git_mirror"
        if not rd.exists():
            return out
        repo = RepoAtCommit(rd, kb.get("commit") or "")
        configured = kb.get("theme")
        for t in m.targets:
            if getattr(t, "runtime", False) or t.kind not in _CONTROL_KINDS or not t.eid:
                continue
            rec = _resolve_eid(t.eid, repo)
            if rec is None:
                continue
            name = rec.get("name") if isinstance(rec.get("name"), str) and not re.search(r"[<$]", rec.get("name") or "") else None
            roles = _role_names(rec)
            handle = page_handle(t.page, brief.url, repo)
            found: List[Tuple[int, Dict[str, Any]]] = []
            for path in _sibling_templates(rec["file"], repo, configured):
                placed = _placed_on_page(path, handle, repo)  # a template layout puts on this page comes first
                for r in _file_records(repo, path):
                    if r.get("tag") != rec.get("tag") or not ((name and r.get("name") == name) or (roles & _role_names(r))):
                        continue
                    loc = _best_locator(r)
                    if loc and loc != t.locator:
                        found.append((0 if placed else 1, {"locator": loc, "eid": r["eid"], "citation": r["citation"]}))
            uniq: List[Dict[str, Any]] = []
            for _, f in sorted(found, key=lambda x: x[0]):  # stable: the same folder first within a rank
                if all(f["locator"] != u["locator"] for u in uniq):
                    uniq.append(f)
            if uniq:
                out[t.id] = uniq[:MAX_CANDIDATES]
    except Exception:  # noqa: BLE001 - candidates are an aid: the probe runs without them
        return out
    return out


def remap_dead_pages(run_dir: Path, dead: Sequence[str]) -> Optional[str]:
    """A page path that came from code (a framework route such as `/catalog/category/view/`) is not always a URL of the
    site: the live probe got a 404 for it. Move its targets to the page the task gave (`requirements.json` url), which
    is known to exist, and drop the dead page. Returns that path, or None when nothing could be moved."""
    from src.qa_gen.agentic.design_stage import load_map
    from src.qa_gen.agentic.explore_stage import load_brief, write_map

    brief = load_brief(run_dir)
    target = urlsplit(brief.url or "").path or ""
    m = load_map(run_dir)
    dead_set = set(dead)
    moved = [p for p in m.pages if p.path in dead_set]
    if not moved:
        return None
    if not target.startswith("/") or target.rstrip("/") in {d.rstrip("/") for d in dead}:
        # no known-live page to move them to: keep them, but say so, so no case opens a URL that does not exist
        for p in moved:
            p.note = ((p.note + " ") if p.note else "") + "LIVE PROBE: this path answered 404, it is not a URL of the site. Do not goto it; reach the element by clicking from a page that exists."
        for t in m.targets:
            if t.page in dead_set:
                t.note = ((t.note + " ") if t.note else "") + "LIVE PROBE: its page path answered 404 (a code route, not a URL): reach it by clicks from a live page."
        write_map(m, run_dir)
        return None
    keep = next((p for p in m.pages if p.path == target), None)
    for p in moved:
        if keep is None:
            p.path, p.how_to_reach = target, [f"open {target} (the page the task gave; the code route {p.path} is not a URL of the site)"]
            keep = p
        else:
            keep.requirement_ids = sorted(dict.fromkeys([*keep.requirement_ids, *p.requirement_ids]))
    m.pages = [p for p in m.pages if p.path not in dead_set]
    for t in m.targets:
        if t.page in dead_set:
            t.page = target
    write_map(m, run_dir)
    return target


def add_search_field(m: Any, run_dir: Path) -> None:
    """Seed a missing search field from the page HTML. The probe still has to verify it."""
    from html import unescape
    from .models import UiTarget

    try:
        brief = json.loads((run_dir / "requirements.json").read_text(encoding="utf8"))
    except (OSError, ValueError):
        return
    clues = (brief.get("kb") or {}).get("live_clues") or {}
    if not clues or not re.search(r"\bsearch\b", brief.get("task") or "", re.I):
        return
    page = urlsplit(brief.get("url") or "").path or "/"
    fields = [c for form in clues.get("forms", []) if (form.get("method") or "get").lower() == "get"
              for c in form.get("controls", []) if c.get("type") == "search"
              and re.fullmatch(r"[A-Za-z][\w-]*", c.get("id") or "")]
    if len(fields) != 1:
        return
    field = fields[0]
    if any(t.page == page and t.kind == "field" and
           ("#" + field["id"] in (t.locator or "") or "search" in t.name.lower()) for t in m.targets):
        return
    ids = [r["id"] for r in brief.get("requirements", []) if re.search(
        r"\b(search|query|keyword|results?)\b", f"{r.get('text')} {r.get('task_quote')}", re.I)]
    if not ids:
        return
    n = 1 + max((int(t.id[1:]) for t in m.targets if re.fullmatch(r"T\d+", t.id)), default=0)
    name = unescape(field.get("placeholder") or "Search")[:80]
    m.targets.append(UiTarget(id=f"T{n}", requirement_ids=ids, page=page, kind="field",
                              name=f"Search field ({name})", locator=f"page.locator('#{field['id']}')",
                              note="Search input from the live GET form. Check visibility before typing."))


_CONTROLS_JS = r"""() => {
  const vis = e => { const r = e.getBoundingClientRect(), cs = getComputedStyle(e); return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none'; };
  const txt = e => (e.innerText || e.textContent || '').replace(/\s+/g, ' ').trim();
  const nameOf = e => {
    const lb = e.getAttribute('aria-labelledby');
    if (lb) { const t = lb.split(/\s+/).map(i => document.getElementById(i)).filter(Boolean).map(txt).join(' ').trim(); if (t) return t; }
    if (e.getAttribute('aria-label')) return e.getAttribute('aria-label').trim();
    if (e.id) { const l = document.querySelector('label[for="' + CSS.escape(e.id) + '"]'); if (l && txt(l)) return txt(l); }
    const wrap = e.closest('label'); if (wrap && txt(wrap)) return txt(wrap);
    const own = txt(e); if (own) return own;
    const img = e.querySelector('img[alt]'); if (img && img.alt.trim()) return img.alt.trim();
    return (e.getAttribute('title') || e.getAttribute('placeholder') || e.value || '').trim();
  };
  const roleOf = e => {
    const r = e.getAttribute('role'); if (r) return r;
    const t = e.tagName.toLowerCase(), ty = (e.getAttribute('type') || 'text').toLowerCase();
    if (t === 'a') return 'link'; if (t === 'button' || t === 'summary') return 'button'; if (t === 'select') return 'combobox';
    if (t === 'textarea') return 'textbox';
    if (t === 'input') return ({checkbox: 'checkbox', radio: 'radio', search: 'searchbox', submit: 'button', button: 'button', range: 'slider'})[ty] || (ty === 'hidden' ? '' : 'textbox');
    return '';
  };
  const seen = new Map(), out = [];
  for (const e of document.querySelectorAll('a[href], button, input, select, textarea, summary, [role=button], [role=link], [role=tab], [role=checkbox], [role=radio], [role=combobox], [role=switch]')) {
    if (!vis(e)) continue;
    const role = roleOf(e), name = nameOf(e).slice(0, 70); if (!role || !name) continue;
    const key = role + '|' + name; if (seen.has(key)) { seen.get(key).count++; continue; }
    const row = {role, name, count: 1, in: (() => { const c = e.closest('header,nav,footer,aside,main'); if (!c) return ''; const n = e.closest('nav'); if (n && !n.closest('header,footer') && /pagina|breadcrumb|page|toolbar/i.test(n.getAttribute('aria-label') || '')) return 'main'; return c.tagName.toLowerCase(); })(),
                 options: e.tagName === 'SELECT' ? [...e.options].map(o => txt(o)).slice(0, 12) : []};
    seen.set(key, row); out.push(row);
  }
  return out.slice(0, 400);
}"""

_ROLE_KIND = {"link": "link", "button": "button", "tab": "button", "switch": "field", "textbox": "field", "searchbox": "field",
              "combobox": "field", "checkbox": "field", "radio": "field", "slider": "field"}


def capture_controls(url: str) -> List[Dict[str, Any]]:
    """The visible interactive controls of one live page (role + accessible name + options of a dropdown), read from the DOM
    with the browser's own accessibility semantics: no site, theme or framework names. [] when the page cannot be opened."""
    try:
        from pathlib import Path as _P

        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            channel = None if _P(pw.chromium.executable_path).is_file() else "chrome"
            browser = pw.chromium.launch(headless=True, channel=channel)
            try:
                page = browser.new_context(viewport={"width": 1280, "height": 900}, service_workers="block").new_page()
                resp = page.goto(url, wait_until="load", timeout=30000)
                if not resp or resp.status >= 400:
                    return []
                page.wait_for_timeout(2500)  # script-drawn controls (swatches, toolbars) appear after load
                return page.evaluate(_CONTROLS_JS)
            finally:
                browser.close()
    except Exception:  # noqa: BLE001 - a hint source; the run goes on without it
        return []


_WORD = re.compile(r"[a-z][a-z0-9]{2,}")
_STOP = {"the", "and", "for", "with", "that", "this", "from", "page", "shows", "show", "all", "are", "any", "its", "can", "not"}


def seed_live_controls(m: Any, run_dir: Path, base: str, controls: Optional[List[Dict[str, Any]]] = None, limit: int = 120) -> int:
    """When the code gave the map (almost) no target for the entry page, take the page's real controls from the live DOM so the
    designer has something to write steps on. Each becomes a `semantic` target (getByRole + accessible name), linked to the
    requirements whose words it shares (a control no requirement mentions is added to none, but is still in the map); the probe
    then verifies each one is on the page. Returns the number of targets added."""
    from .models import UiTarget

    try:
        brief = json.loads((run_dir / "requirements.json").read_text(encoding="utf8"))
    except (OSError, ValueError):
        return 0
    page_path = urlsplit(base).path or "/"
    if sum(1 for t in m.targets if t.page == page_path) >= 3:
        return 0
    rows = controls if controls is not None else capture_controls(base)
    reqs = [(r["id"], set(_WORD.findall(f"{r.get('text')} {r.get('task_quote')}".lower())) - _STOP) for r in brief.get("requirements", [])
            if isinstance(r, dict) and r.get("id")]
    n = max((int(t.id[1:]) for t in m.targets if re.fullmatch(r"T\d+", t.id)), default=0)
    added = 0
    have = {(t.kind, t.name.lower()) for t in m.targets if t.page == page_path}
    # the page's own content first (main, sidebars, anything outside the header/menu/footer chrome), then a few of the chrome
    # controls: a long menu must not use up the room the toolbar, filters and product controls need
    chrome = [r for r in rows if r.get("in") in ("header", "nav", "footer")]
    content = [r for r in rows if r.get("in") not in ("header", "nav", "footer")]
    from html import unescape

    per_shape: Dict[Tuple[str, str], int] = {}
    ordered = []
    for row in [*content, *chrome[:15]]:
        # a list of look-alike controls ("Jackets filter, 11 available products", "Tees filter, 12 available products", ...)
        # is one kind of control: three samples say as much as eighty and leave room for the rest of the page
        words = re.sub(r"\d+", "#", unescape(row.get("name") or "").lower()).split()
        shape = (row.get("role") or "", " ".join(w.rstrip("s") for w in words[-2:]) if len(words) >= 4 else "")
        head = (row.get("role") or "", "^" + " ".join(words[:3])) if len(words) >= 5 else ("", "")  # "Add to Cart <product name>"
        per_shape[shape] = per_shape.get(shape, 0) + 1
        per_shape[head] = per_shape.get(head, 0) + 1
        if (not shape[1] or per_shape[shape] <= 3) and (not head[1] or per_shape[head] <= 3):
            ordered.append(row)
    for row in ordered[:limit]:
        name, role = unescape(row.get("name") or ""), row.get("role") or ""
        kind = _ROLE_KIND.get(role, "element")
        if not name or (kind, name.lower()) in have:
            continue
        words = (set(_WORD.findall(name.lower())) | set(_WORD.findall(unescape(" ".join(row.get("options") or [])).lower()))) - _STOP
        ids = [rid for rid, rw in reqs if words & rw]
        n += 1
        added += 1
        loc = f"page.getByRole({json.dumps(role)}, {{ name: {json.dumps(name)} }})"
        opts = f" Options: {', '.join(row['options'])}." if row.get("options") else ""
        m.targets.append(UiTarget(id=f"T{n}", requirement_ids=ids, page=page_path, kind=kind, name=name, locator=loc, locator_basis="semantic",
                                  note=f"Found on the live page ({role}{', in ' + row['in'] if row.get('in') else ''}"
                                       f"{', ' + str(row['count']) + ' times' if row.get('count', 1) > 1 else ''}).{opts}"))
    return added


def run_probe(run_dir: Path, base_url: str, allow_hosts: Sequence[str] = (), *, runner: Optional[Any] = None,
              _remapped: bool = False) -> Dict[str, Any]:
    """Visit the live pages of the run and write `live_probe.json` + `target.live` into `ui_map.json`. Returns a summary
    (never raises for a site that does not answer: `error` says why and nothing in the map changes)."""
    from src.execution.browser_session import validate_target_url
    from src.qa_gen.agentic.design_stage import load_map
    from src.qa_gen.agentic.explore_stage import write_map
    from src.qa_gen.agentic.node_runner import probe_command, runner_dir

    run_dir = Path(run_dir).resolve()  # node runs in the runner folder: its paths must not be relative
    m = load_map(run_dir)
    from src.qa_gen.agentic.exec_data import load_exec_settings

    configured = list(getattr(load_exec_settings(m.project), "allowed_hosts", None) or [])  # testgen.yaml execute.allowed_hosts
    allow_hosts = [*configured, *allow_hosts]
    base = validate_target_url(base_url, sorted({h.strip().lower() for h in allow_hosts if h and h.strip()}))  # refuses production unless listed
    host = (urlsplit(base).hostname or "").lower()
    add_search_field(m, run_dir)
    seed_live_controls(m, run_dir, base)
    cands = code_candidates(m, run_dir)
    labels = requirement_labels(run_dir)
    pages = probe_inputs(m, cands, labels)
    if not pages:
        return {"ok": True, "skipped": "no target with a fixed page and a locator, and no quoted label to look for", "targets": 0}
    cfg = {"base": base, "hosts": sorted({host, *[h.strip().lower() for h in allow_hosts if h and h.strip()]}), "pages": pages}
    cfg_path, out_path = run_dir / ".probe_in.json", run_dir / "live_probe.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    try:
        if runner is not None:
            runner(cfg_path, out_path)
        else:
            r = subprocess.run([*probe_command(), str(cfg_path), str(out_path)], cwd=str(runner_dir()), capture_output=True,
                               text=True, timeout=PROBE_TIMEOUT_S)
            if r.returncode != 0:
                lines = [x for x in (r.stderr or r.stdout or "probe failed").strip().splitlines() if x.strip()]
                err = next((x for x in lines if re.search(r"Error|Cannot|ENOENT", x)), lines[-1])
                return record_probe_failure(run_dir, err.strip()[:300])
    except (subprocess.TimeoutExpired, OSError) as exc:
        return record_probe_failure(run_dir, f"probe did not finish: {exc}"[:300])
    finally:
        cfg_path.unlink(missing_ok=True)
    res = json.loads(out_path.read_text(encoding="utf-8"))
    dead = [p for p, r in (res.get("pages") or {}).items() if (r.get("status") or 0) in (404, 410)]
    if dead and not _remapped:
        moved_to = remap_dead_pages(run_dir, dead)
        if moved_to:
            again = run_probe(run_dir, base_url, allow_hosts, runner=runner, _remapped=True)
            again["pages_moved"] = {"from": dead, "to": moved_to}
            return again
    hidden, revealed = [], []
    for t in list(m.targets):
        rec = (res.get("targets") or {}).get(t.id)
        if not rec or rec.get("error"):
            # what an earlier probe saw is not evidence any more (the locator may have changed): say it is unverified
            if not getattr(t, "runtime", False):
                t.live = {"probe_error": str(rec.get("error"))[:200]} if rec and rec.get("error") else {}
            continue
        t.note = re.sub(r"\s*LIVE PROBE:.*$", "", t.note or "") or None  # a note from an earlier probe is stale
        t.live = {k: rec[k] for k in ("count", "visible", "shown_count", "checked_matches", "hidden_by", "reveal", "reveal_candidates", "disabled", "matches_nothing") if rec.get(k) not in (None, [], "")}
        t.live["visible"] = bool(rec.get("visible"))
        words = describe_in_words(rec.get("described"))
        if words:
            t.live["described"] = words
            if t.kind == "field" and (t.note or "").startswith("Search input from the live GET form"):
                t.name = words
        rules = live_rules(rec.get("attrs"))
        if rules:  # the validation the live element carries (its template may compute it): kept for the facts
            t.live["validation_rules"] = rules
        if rec.get("working_locator"):  # the map's locator found nothing live, an alternative did: use it
            old = t.locator
            t.alternatives = [old, *[a for a in t.alternatives if a not in (rec["working_locator"], old)]]
            t.locator = rec["working_locator"]
            t.live["locator_replaced_by_probe"] = True
            t.live.pop("matches_nothing", None)
            rec["matches_nothing"] = False
            pool, i = cands.get(t.id) or [], rec.get("candidate")
            cand = pool[i] if rec.get("working_from") == "code_candidate" and isinstance(i, int) and 0 <= i < len(pool) else None
            if cand:  # the same control in another template: that template is what the page renders, cite it
                from src.qa_gen.agentic.explore_checks import is_template

                t.eid = cand["eid"]
                t.code = [cand["citation"], *[c for c in t.code if not is_template(c.split(":")[0])]]
                t.live["element_moved_by_probe"] = {"from": old, "to": cand["eid"]}
                t.note = ((t.note + " ") if t.note else "") + (
                    f"LIVE PROBE: the mapped element ({old}) is not on the live page; the same control in {cand['eid']} is.")
        if rec.get("matches_nothing"):
            t.note = ((t.note + " ") if t.note else "") + "LIVE PROBE: this locator matched nothing on the page as loaded (even after opening it). It may appear only after an earlier step (a search, a submit): reach it by those steps, or use an alternative locator."
        if rec.get("count") and not rec.get("visible"):
            hidden.append(t.id)
            rv = rec.get("reveal")
            if rv and rv.get("verified"):
                revealed.append(t.id)
                opener = _opener_target(m, t, rv)
                step = f"click {opener.id} ({rv.get('label') or rv.get('click')}) to show it"
                if not any(n.startswith(f"click {opener.id} ") for n in t.navigation):
                    t.navigation.append(step)
                t.live["reveal"] = {**rv, "target": opener.id}
    few = fewer_live_than_implied(m, res, _requirement_texts(run_dir))
    for f in few:
        for t in m.targets:
            if t.id == f["target"] and "LIVE PROBE: only 1" not in (t.note or ""):
                t.note = ((t.note + " ") if t.note else "") + f["detail"]
    for t in m.targets:  # a click target that matched several elements is not one thing: say so
        rec = (res.get("targets") or {}).get(t.id, {})
        n = rec.get("count") or 0
        if n > 1 and (t.kind or "") in {"button", "link", "field", "element"} and "LIVE PROBE: matched" not in (t.note or ""):
            shown = rec.get("shown_count")
            if shown is not None and 0 < shown < n:
                t.note = ((t.note + " ") if t.note else "") + (
                    f"LIVE PROBE: matched {n} elements, only {shown} shown in a 1280 px wide window (the others are hidden or off-screen, "
                    "e.g. a mobile copy and a desktop copy). Name the shown one: its visible name and where it is in the header or page.")
            else:
                t.note = ((t.note + " ") if t.note else "") + (
                    f"LIVE PROBE: matched {n} elements on the page, not one. Name the one the case needs (its role, visible "
                    "name and where it is) instead of relying on this target's text or locator.")
    live_msgs = add_live_messages(m, run_dir, res)
    label_info = apply_labels(m, run_dir, res, labels)
    absent = requirements_absent_live(m, res)
    for rid in absent:
        for t in m.targets:
            if rid in t.requirement_ids and not getattr(t, "runtime", False) and "LIVE PROBE: none of" not in (t.note or ""):
                t.note = ((t.note + " ") if t.note else "") + (
                    f"LIVE PROBE: none of {rid}'s elements is on the live page (as loaded, openers and alternatives "
                    "tried): the feature may be off in this store (an admin setting, a theme or a module). Do not write "
                    "cases that need it until that is confirmed.")
    m.validation = {**(m.validation or {}), "live": {"ok": True, "base": base, "requirements_absent_live": absent,
                                                      "fewer_live_than_implied": few, **({"labels": label_info} if label_info else {})}}
    write_map(m, run_dir)
    if live_msgs:
        m.validation["live"]["runtime_messages_added"] = live_msgs
        write_map(m, run_dir)
    return {"ok": True, "targets": len(res.get("targets") or {}), "hidden_on_load": hidden, "revealed_by_click": revealed,
            "requirements_absent_live": absent, "runtime_messages_added": [x["target"] for x in live_msgs],
            "labels": {p: {k: v["shown"] for k, v in ls.items()} for p, ls in label_info.items()},
            "pages": res.get("pages")}


def label_words(label: str, rec: Dict[str, Any]) -> str:
    """What the probe found for a quoted text, in words: `3 shown (link)` or `not on the page as loaded`."""
    shown, count = int(rec.get("shown") or 0), int(rec.get("count") or 0)
    if shown:
        what = f" ({rec['role']})" if rec.get("role") else ""
        return f"{shown} shown{what}" + (f", {count - shown} more hidden" if count > shown else "")
    if count:
        return f"{count} on the page but none shown (hidden when it loads)"
    return "not on the page as loaded (it may appear only after an action, or this store does not have it)"


def apply_labels(m: Any, run_dir: Path, res: Dict[str, Any], wanted: Dict[str, Dict[str, List[str]]]) -> Dict[str, Dict[str, Any]]:
    """What the live page says about the texts the task quotes. Returns {page: {label: {shown, count, role, says, requirements}}}
    (kept in `validation.live.labels`, and shown to the designer as `live_labels`).
    A label that is SHOWN and that no target of the map names becomes a target (`link` / `button` / `element`), found on the live
    page and tied to the requirements that quote it, so a case can check or click it by id even when the code mapped nothing (seen
    live: the code cited a CMS demo file, no target survived, and the probe never ran). It borrows the code citations of the
    requirements. A label that is not on the page adds a note to the targets of those requirements."""
    from src.qa_gen.agentic.models import UiTarget

    try:
        reqs = {str(r.get("id")): r for r in (json.loads((Path(run_dir) / "requirements.json").read_text(encoding="utf-8")).get("requirements") or [])
                if isinstance(r, dict)}
    except (OSError, ValueError):
        reqs = {}
    info: Dict[str, Dict[str, Any]] = {}
    pages = res.get("pages") or {}
    for page, labs in (res.get("labels") or {}).items():
        if (pages.get(page) or {}).get("error"):
            continue
        for label, rec in labs.items():
            if rec.get("error"):
                continue
            rids = list((wanted.get(page) or {}).get(label) or [])
            words = describe_in_words((rec.get("samples") or [None])[0])
            info.setdefault(page, {})[label] = {"shown": int(rec.get("shown") or 0), "count": int(rec.get("count") or 0),
                                                "role": rec.get("role"), "says": label_words(label, rec), "requirements": rids,
                                                **({"held_by": words} if words else {})}
            low = label.lower()
            if rec.get("shown"):
                named = any(t.page == page and (low in (t.name or "").lower() or low in (t.locator or "").lower()) for t in m.targets)
                if named:
                    continue
                n = 1 + max([int(re.sub(r"\D", "", x.id) or 0) for x in m.targets] or [0])
                role = rec.get("role") if rec.get("role") in ("link", "button") else None
                code: List[str] = []
                for rid in rids:
                    code += [c for c in (reqs.get(rid) or {}).get("code") or [] if c not in code]
                t = UiTarget(id=f"T{n}", requirement_ids=rids, page=page, kind=role or "element", name=f'the "{label}" text on the page',
                             locator=rec.get("locator"), code=code[:3],
                             note=f'found by the live probe from the text "{label}" the task quotes: {label_words(label, rec)}')
                t.live = {"count": int(rec.get("count") or 0), "visible": True, "shown_count": int(rec.get("shown") or 0),
                          **({"described": words} if words else {})}
                m.targets.append(t)
                info[page][label]["target"] = t.id
            else:
                for t in m.targets:
                    if t.page == page and set(t.requirement_ids) & set(rids) and f'the text "{label}"' not in (t.note or ""):
                        t.note = ((t.note + " ") if t.note else "") + (
                            f'LIVE PROBE: the text "{label}" the task quotes is {label_words(label, rec)}. Do not write a case that '
                            "needs it without a step that makes it appear, or say in `not_covered` that the page does not show it.")
    return info


def record_probe_failure(run_dir: Path, error: str) -> Dict[str, Any]:
    """A probe that could not run leaves the map's earlier live evidence stale: the map says so (`validation.live`), so the
    design and execute stages can tell a checked map from an unchecked one."""
    from src.qa_gen.agentic.design_stage import load_map
    from src.qa_gen.agentic.explore_stage import write_map

    try:
        m = load_map(run_dir)
        m.validation = {**(m.validation or {}), "live": {"ok": False, "error": error}}
        write_map(m, run_dir)
    except Exception:  # the map may be missing: the error is still returned
        pass
    return {"ok": False, "error": error}


_LIVE_VALIDATED = re.compile(r"\brequired(?:-entry)?\b|\bvalidate-[\w-]+")
# one `rule: value` of a data-validate object; the value may be a quoted selector (`equalTo:'#password'`), a number, a
# word or a nested list (`'validate-length':[1, 30]`)
_DATA_VALIDATE_RULE = re.compile(r"""['"]?([A-Za-z][\w-]*)['"]?\s*:\s*('[^']*'|"[^"]*"|\[[^\]]*\]|[\w.#-]+)""")


def live_rules(attrs: Any) -> List[str]:
    """The validation rule names a live element carries, from what the probe read on it: the `required` /
    aria-required flag, `required-entry` and `validate-*` classes, and the keys of a `data-validate` object
    (`{required:true, 'validate-email':true}`). Rule names are the validator's own (`required-entry` stays itself: it is
    a rule of its own in the rule table). [] when nothing says the element is validated."""
    if not isinstance(attrs, dict):
        return []
    out: List[str] = []
    if attrs.get("required"):
        out.append("required")
    for c in str(attrs.get("cls") or "").split():
        if c == "required-entry" or c.startswith("validate-"):
            out.append(c)
    dv = str(attrs.get("validate") or "")
    for m in _DATA_VALIDATE_RULE.finditer(dv.strip().strip("{}")):
        if m.group(2).strip().strip("'\"").lower() not in ("false", "0", ""):
            out.append(m.group(1))
    return list(dict.fromkeys(out))


def add_live_messages(m: Any, run_dir: Path, res: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Validation message targets for fields whose id the template computes (`getFieldId('firstname')`), which the
    explore stage could not name: from the live element's own id (or name, for a checkbox / radio) and only when the live
    element is validated (`required`, aria-required, a `required-entry` / `validate-*` class, data-validate). Same rule
    and citations as `explore_checks.add_runtime_messages`. [] when there is no code mirror or no validator convention."""
    try:
        from src.config import get_settings
        from src.qa_gen.agentic.context_checks import RepoAtCommit
        from src.qa_gen.agentic.explore_checks import live_message_targets
        from src.qa_gen.agentic.explore_stage import load_brief

        brief = load_brief(run_dir)
        rd = get_settings().raw_dir / brief.project / "git_mirror"
        if not rd.exists():
            return []
        repo = RepoAtCommit(rd, (brief.kb or {}).get("commit") or "")
    except Exception:  # noqa: BLE001 - an aid: the probe result stands without it
        return []
    attrs = {}
    for tid, rec in (res.get("targets") or {}).items():
        a = rec.get("attrs") or {}
        validated = bool(a.get("required") or a.get("validate") or _LIVE_VALIDATED.search(a.get("cls") or ""))
        if a and validated:
            attrs[tid] = a
    return live_message_targets(m, brief, repo, attrs)


_MANY_CUE = re.compile(r"\b(between|switch\w*|previous|other|another|next|each|every|all|several|multiple|both|others|"
                       r"first|second|last)\b", re.I)
_STOP = {"the", "and", "its", "for", "with", "that", "this", "from", "page", "element", "container", "link", "button"}


def _requirement_texts(run_dir: Path) -> Dict[str, str]:
    """Requirement id -> its text plus the task, for the probe's checks of what the wording implies."""
    try:
        d = json.loads((Path(run_dir) / "requirements.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    task = str(d.get("task") or "")
    return {str(r.get("id")): f"{r.get('text') or ''} {r.get('task_quote') or ''} {task}" for r in d.get("requirements") or []
            if isinstance(r, dict)}


def _stem(w: str) -> str:
    w = w.lower().strip("'\"")
    return w[:-1] if len(w) > 3 and w.endswith("s") else w


def fewer_live_than_implied(m: Any, res: Dict[str, Any], texts: Dict[str, str]) -> List[Dict[str, Any]]:
    """A target that matched exactly once on the live page, though its requirement talks about several of it ("between
    tabs", "the previous tab", "each item"): the page under test may not have what the case needs (a product with one tab
    cannot test switching). Any site: the words are the target's own name words found in the requirement's wording next to
    a plurality cue. The designer is told in the target's note and chooses a precondition or `not_covered`."""
    out: List[Dict[str, Any]] = []
    recs = res.get("targets") or {}
    for t in m.targets:
        rec = recs.get(t.id) or {}
        if getattr(t, "runtime", False) or rec.get("error") or rec.get("count") != 1:
            continue
        words = {_stem(w) for w in re.findall(r"[A-Za-z]{3,}", t.name or "")} - _STOP
        for rid in t.requirement_ids:
            text = texts.get(rid) or ""
            if not _MANY_CUE.search(text):
                continue
            hit = sorted(w for w in words if re.search(rf"\b{re.escape(w)}s?\b", text, re.I))
            if hit:
                out.append({"target": t.id, "requirement_id": rid, "word": hit[0], "detail": (
                    f"LIVE PROBE: only 1 match on the page as loaded, but {rid} talks about several ({hit[0]}s: "
                    f"{_MANY_CUE.search(text).group(1)}). A case that needs a second one cannot run on this page: add a "
                    "precondition that names a page that has several, or say in `not_covered` that this page has only one.")})
                break
    return out


def requirements_absent_live(m: Any, res: Dict[str, Any]) -> List[str]:
    """Requirements none of whose probed elements is on a live page that loaded (seen live: a product page whose store
    has reviews off; every review target matched nothing, yet cases were planned for them). Only requirements with at
    least one probed target, every one of them a definite miss (page answered, no element, no reveal, no replacement).
    When a requirement has control targets (link, button, field), they alone decide: a container or a layout element
    found on the page is no sign that the control the requirement is about is there (seen live: 'clicking View All'
    mapped to the View All link, absent on the live theme, and to the character list around it, present, so the
    requirement passed as present)."""
    pages = res.get("pages") or {}
    recs = res.get("targets") or {}
    by_req: Dict[str, List[Tuple[bool, bool]]] = {}
    for t in m.targets:
        rec = recs.get(t.id)
        if getattr(t, "runtime", False) or not rec or rec.get("error"):
            continue
        page = pages.get(t.page) or {}
        if page.get("error") or (page.get("status") or 0) >= 400:
            continue
        missing = bool(rec.get("matches_nothing")) or (not rec.get("count") and not rec.get("working_locator")
                                                       and not rec.get("reveal"))
        control = (t.kind or "") in _CONTROL_KINDS
        for rid in t.requirement_ids:
            by_req.setdefault(rid, []).append((control, missing))

    def absent(xs: List[Tuple[bool, bool]]) -> bool:
        controls = [miss for is_control, miss in xs if is_control]
        return all(controls) if controls else bool(xs) and all(miss for _, miss in xs)

    return sorted((r for r, xs in by_req.items() if xs and absent(xs)), key=lambda s: (len(s), s))


_CONTROL_KINDS = {"link", "button", "field"}


def _opener_target(m: Any, hidden: Any, rv: Dict[str, Any]) -> Any:
    """The control that reveals `hidden`, as a UI target of the map (so a case can click it by id). It is found on the live
    page, so it borrows the code citations of the target it opens."""
    from src.qa_gen.agentic.models import UiTarget

    loc = f"page.locator({json.dumps(rv['click'])})"
    for x in m.targets:
        if x.locator == loc and x.page == hidden.page:
            return x
    n = 1 + max([int(re.sub(r"\D", "", x.id) or 0) for x in m.targets] or [0])
    t = UiTarget(id=f"T{n}", requirement_ids=list(hidden.requirement_ids), page=hidden.page, kind="element",
                 name=f"opener of {hidden.name or hidden.id}", locator=loc, code=list(hidden.code),
                 note=f"found by the live probe: clicking it makes {hidden.id} visible")
    m.targets.append(t)
    return t


def hidden_without_reveal(target: Any) -> bool:
    """True when the probe saw this target's element on the page but not visible (so a step must open it first)."""
    live = getattr(target, "live", None) or {}
    return bool(live) and live.get("count", 0) > 0 and live.get("visible") is False
