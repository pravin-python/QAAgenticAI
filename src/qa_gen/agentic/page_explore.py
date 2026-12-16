from __future__ import annotations

"""Catalogue mode, the live exploration: an AI agent browses ONE page of the site through Playwright MCP, read-only, and records
the behaviours it sees (what is shown as loaded, what a click / hover / typing does, where a link leads, which validation
message appears). These become requirements next to the catalogue rows (`catalogue.compose`), so the cases cover what the
page really does, not only the general checklist.

Safety is the executor's (`mcp_exec`): the same browser server, the same network guard (only GET / HEAD leave the browser:
no add to cart, no login, no form post reaches the site), the click denylist plus the explorer's own list, the same hosts rule.

Code checks every behaviour before it is used: it must cite a browser call that exists and succeeded, and the element it
names must appear in what the browser returned (a snapshot or a tool result). The rest is kept in `live_explore.json`
under `rejected`, with the reason, and is not used.

Coverage is decided by code too: the first snapshot of the page is cut into sections (header, menu, each block of the main
content under its heading, footer: `page_outline`), and the agent cannot finish while a section has no behaviour (it is
told which, once; a second finish is accepted). For the catalogue rows that apply "only if the page has this feature" the
agent says, with `record_feature`, whether the page has it: present needs the element as the browser showed it.
"""

import asyncio
import json
import re
import shutil
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Sequence

from src.qa_gen.agentic import mcp_exec as mx

SKILL = "testgen-page-explorer"
BEHAVIOUR_KINDS = ("display", "interaction", "navigation", "validation", "message")
MAX_BEHAVIOURS = 25
DEFAULT_SECONDS = 600  # seen live: 300 s gave 16 calls on a homepage (about 20 s a call) and the agent never reached the footer
# clicks the explorer never makes, on top of the executor's list (the guard blocks the request anyway; this keeps the agent
# from spending calls on them)
EXPLORE_DENY = ("add to cart", "add to basket", "add to wish list", "add to wishlist", "add to compare", "update shopping cart",
                "update cart", "subscribe", "place order", "buy now", "create an account", "send")
# A result that names the action instead of its outcome (run 20261216-112335, OBS-9: action "click", result "(pending -
# need to click)" - the click was never made; the stub then became a requirement's own text, and a case quoted it back as
# "evidence" in a warning no one could read). `record_behaviour` rejects it outright: do the action first, then describe
# what it did.
_PLACEHOLDER_RESULT = re.compile(
    r"^\s*[\(\[]?\s*(?:pending|tbd|t\.?b\.?d\.?|todo|n/?a|unknown|tba)\b|"
    r"\bneed(?:s|ed)?\s+to\s+(?:click|hover|check|verify|test|confirm|see|look|observe)\b|"
    r"\b(?:not\s+yet|no\s+result\s+yet|to\s+be\s+(?:determined|confirmed|checked|seen))\b", re.I)
_QUOTED = re.compile(r"[\"“']([^\"”']{2,80})[\"”']")
_WS = re.compile(r"\s+")
# one line of a Playwright MCP aria snapshot: `- role "name" [level=3] [ref=e12]:` (name and attributes optional)
_SNAP_LINE = re.compile(r'^(?P<ind>\s*)- (?P<role>[a-z]+)(?: "(?P<name>(?:[^"\\]|\\.)*)")?(?P<attrs>(?: \[[^\]]*\])*)(?::\s*(?P<text>.*))?$')
_LEVEL = re.compile(r"\[level=(\d)\]")
_LANDMARKS = {"banner": "Header", "contentinfo": "Footer", "navigation": "Menu", "complementary": "Side column",
              "dialog": "Dialog", "main": "Main content"}
_NAMED_ROLES = ("link", "button", "heading", "img", "textbox", "searchbox", "combobox", "checkbox", "tab", "menuitem", "option",
                "listitem", "paragraph", "strong", "generic")
_ICON_ONLY = re.compile(r"^[\ue000-\uf8ff\s\W]*$")  # private-use icon glyphs, punctuation: no visible name


def _norm(s: Any) -> str:
    return _WS.sub(" ", str(s or "")).strip().lower()


def page_outline(snapshot: Optional[str], title: str = "") -> List[Dict[str, Any]]:
    """The sections of a page, from its aria snapshot: the header, the menu, the footer, and the main content cut at each heading
    of level 2 to 4 (the block before the first such heading is named by its first heading or text). Each section:
    `{id: S1.., name, names: [visible names in it, at most 15], controls: n}`. Code uses it to tell the agent which parts of the
    page it has not looked at, so the order and the names are what the page shows; an empty snapshot gives []."""
    sections: List[Dict[str, Any]] = []
    stack: List[tuple] = []  # (indent, landmark label)
    cur: Optional[Dict[str, Any]] = None

    def start(name: str, where: str) -> Dict[str, Any]:
        sec = {"name": name, "where": where, "names": [], "controls": 0}
        sections.append(sec)
        return sec

    for raw in (snapshot or "").splitlines():
        m = _SNAP_LINE.match(raw)
        if not m:
            continue
        ind, role = len(m.group("ind")), m.group("role")
        name = (m.group("name") or "").replace('\\"', '"').strip()
        while stack and stack[-1][0] >= ind:
            stack.pop()
            cur = None
        where = stack[-1][1] if stack else ""
        if role in _LANDMARKS and (role != "navigation" or where != "Footer"):
            label = _LANDMARKS[role] + (f" \"{name}\"" if name and role in ("navigation", "dialog", "complementary") else "")
            stack.append((ind, label))
            cur = start(label, label) if role != "main" else None
            continue
        if where.startswith("Main") or not where:
            lvl = _LEVEL.search(m.group("attrs") or "")
            if role == "heading" and lvl and 2 <= int(lvl.group(1)) <= 4 and name:
                cur = start(f"\"{name}\"", where or "Page")
                continue
            if cur is None:
                first = name or (m.group("text") or "").strip()
                if not first or _ICON_ONLY.match(first):
                    continue
                cur = start(f"first block (\"{first[:60]}\")" if where else f"\"{first[:60]}\"", where or "Page")
        if cur is None:
            cur = next((x for x in reversed(sections) if x["where"] == where), None) or start(where or "Page", where or "Page")
        text = name or (m.group("text") or "").strip() if role in _NAMED_ROLES else name
        if text and not _ICON_ONLY.match(text) and text not in cur["names"] and len(cur["names"]) < 15:
            cur["names"].append(text[:80])
        if role in ("link", "button", "textbox", "searchbox", "combobox", "checkbox", "tab", "menuitem"):
            cur["controls"] += 1
    out = [x for x in sections if x["names"] or x["controls"]]
    for k, sec in enumerate(out, 1):
        sec["id"] = f"S{k}"
    return [{"id": x["id"], "name": x["name"], "names": x["names"], "controls": x["controls"]} for x in out]


def section_of(outline: Sequence[Dict[str, Any]], *texts: Any) -> List[str]:
    """The ids of the outline sections that hold one of `texts` (an element name, a behaviour's result): a name of the section
    inside the text, or the text inside a name."""
    hits: List[str] = []
    blob = " ".join(_norm(t) for t in texts if t)
    for sec in outline:
        for n in sec["names"]:
            nn = _norm(n)
            if len(nn) >= 3 and (nn in blob or any(len(_norm(t)) >= 3 and _norm(t) in nn for t in texts if t)):
                hits.append(sec["id"])
                break
    return hits


class PageRecorder(mx.CaseRecorder):
    """The executor's recorder (calls, guard, refusals) with the explorer's two local tools instead of the case tools."""

    def __init__(self, *, url: str, features: Optional[Dict[str, str]] = None, **kw: Any) -> None:
        case = SimpleNamespace(id="explore", title=f"explore {url}", steps=[], assertions=[])
        super().__init__(case, **kw)
        self.url = url
        self.behaviours: List[Dict[str, Any]] = []
        self.rejected: List[Dict[str, Any]] = []
        self.features_wanted: Dict[str, str] = dict(features or {})  # catalogue row id -> name ("only if the page has it")
        self.features: Dict[str, Dict[str, Any]] = {}
        self.outline: List[Dict[str, Any]] = []
        self.covered: set = set()
        self.finish_held = False

    def _outline(self) -> List[Dict[str, Any]]:
        """The page's sections, from the first good snapshot of the explored page (computed once)."""
        if not self.outline:
            want = self.url.rstrip("/")
            for c in self.calls:
                if c.ok and c.snapshot and (c.url or "").split("#")[0].rstrip("/") == want:
                    self.outline = page_outline(c.snapshot, getattr(c, "title", "") or "")
                    break
        return self.outline

    def _left(self) -> Dict[str, Any]:
        """What the agent still has to look at: sections with no behaviour, feature rows not answered."""
        out: Dict[str, Any] = {}
        secs = [f"{s['id']} {s['name']}: {', '.join(s['names'][:4])}" for s in self._outline() if s["id"] not in self.covered]
        if secs:
            out["sections_not_looked_at"] = secs
        feats = [f"{k} {v}" for k, v in self.features_wanted.items() if k not in self.features]
        if feats:
            out["features_not_answered"] = feats
        return out

    def _page_text(self, upto: Optional[int] = None) -> str:
        return _norm(" ".join(f"{c.text or ''} {c.snapshot or ''}" for c in self.calls[: upto or len(self.calls)]))

    def record_behaviour(self, element: str, action: str, result: str, kind: str = "display", call: int = 0) -> Dict[str, Any]:
        """Record ONE behaviour of the page you saw in the browser. `element`: the visible name of the control or text, exactly as
        the page shows it. `action`: what you did ("none" for what the page shows as loaded; "click", "hover", "type 'abc'",
        "open the link" ...). `result`: what the page showed or did, factual, with the exact texts in quotes. `kind`: display |
        interaction | navigation | validation | message. `call`: the number of the browser call ([call #N]) that shows the result."""
        element, action, result = (self.redact(str(x or "")).strip() for x in (element, action, result))
        k = str(kind or "display").strip().lower()
        k = k if k in BEHAVIOUR_KINDS else "display"
        n = self._call_no(call)
        row = {"element": element[:160], "action": action[:160] or "none", "result": result[:400], "kind": k, "call": n}
        why = None
        if len(self.behaviours) >= MAX_BEHAVIOURS:
            why = f"already {MAX_BEHAVIOURS} behaviours recorded: call finish_exploration"
        elif not element or not result:
            why = "element and result are required"
        elif _PLACEHOLDER_RESULT.search(result):
            why = ("result names the action instead of its outcome: do it first (click/hover/...), look at what the "
                   "browser returned, then call record_behaviour again with what you actually saw")
        elif not n or n > len(self.calls):
            why = "cite the browser call ([call #N]) that shows it"
        elif not self.calls[n - 1].ok:
            why = f"call #{n} failed: cite a call that shows the page"
        elif _norm(element) not in self._page_text(n) and not any(_norm(q) in self._page_text() for q in _QUOTED.findall(element)):
            why = f"{element!r} is not in what the browser returned up to call #{n}: use the name exactly as the page shows it"
        elif any(_norm(b["element"]) == _norm(element) and _norm(b["action"]) == _norm(action) for b in self.behaviours):
            why = "already recorded (same element and action)"
        if why:
            self.rejected.append({**row, "reason": why})
            return {"ok": False, "error": why}
        quotes = [q for q in _QUOTED.findall(result) if _norm(q) not in self._page_text()]
        row["url"] = self.calls[n - 1].url
        if quotes:  # a quoted text the browser never returned: kept, but marked so the designer does not assert it word for word
            row["unconfirmed_quotes"] = quotes[:5]
        secs = section_of(self._outline(), element, result)
        if secs:
            row["sections"] = secs
            self.covered.update(secs)
        self.behaviours.append(row)
        return {"ok": True, "recorded": len(self.behaviours),
                **({"note": "these quoted texts were not in any browser result: " + ", ".join(quotes[:5])} if quotes else {}),
                **self._left()}

    def record_feature(self, check: str, present: bool, element: str = "", call: int = 0, note: str = "") -> Dict[str, Any]:
        """Say whether the page has the feature of a check marked "only if the page has this feature". `check`: its id (e.g.
        MAG-HOME-004). `present`: true or false. When present, `element`: the name of the feature's element exactly as the page
        shows it (a heading, a button, an image name) and `call`: the browser call that shows it. When absent, `note`: what you
        looked for and where (e.g. "no language or store switcher in the header or the footer")."""
        cid = str(check or "").strip().strip("[]").upper()
        element, note = self.redact(str(element or "")).strip(), self.redact(str(note or "")).strip()
        why = None
        if cid not in self.features_wanted:
            why = f"{cid!r} is not one of the checks to answer: {', '.join(self.features_wanted) or 'none'}"
        elif present:
            n = self._call_no(call)
            if not element:
                why = "name the element that shows the feature, exactly as the page shows it"
            elif not n or n > len(self.calls) or not self.calls[n - 1].ok:
                why = "cite the browser call ([call #N]) that shows the feature"
            elif _norm(element) not in self._page_text(n) and not any(_norm(q) in self._page_text() for q in _QUOTED.findall(element)):
                why = f"{element!r} is not in what the browser returned up to call #{n}: use the name exactly as the page shows it"
        elif not note:
            why = "say what you looked for and where"
        if why:
            self.rejected.append({"feature": cid, "present": bool(present), "element": element, "note": note, "reason": why})
            return {"ok": False, "error": why}
        row: Dict[str, Any] = {"id": cid, "name": self.features_wanted[cid], "present": bool(present)}
        if present:
            n = self._call_no(call)
            row.update(element=element[:160], call=n, url=self.calls[n - 1].url)
            self.covered.update(section_of(self._outline(), element))
        if note:
            row["note"] = note[:300]
        self.features[cid] = row
        return {"ok": True, **self._left()}

    def finish_exploration(self, summary: str = "") -> Dict[str, Any]:
        """Call this when every section of the page has a behaviour and every feature check is answered, or you cannot continue."""
        left = self._left()
        if left and not self.finish_held and self.behaviours:
            self.finish_held = True  # held once: the agent is told what is missing; a second finish is accepted
            return {"ok": False, "finished": False, "error": "not finished: look at these parts of the page first (one behaviour "
                    "each), answer the feature checks, then call finish_exploration again", **left}
        self.finished = True
        self.summary = self.redact(str(summary or ""))[:600]
        return {"ok": True, "finished": True, "behaviours": len(self.behaviours)}

    def local_tools(self) -> List[Callable[..., Any]]:
        rec = self

        def record_behaviour(element: str, action: str, result: str, kind: str = "display", call: int = 0) -> dict:
            return rec.record_behaviour(element, action, result, kind, call)

        def finish_exploration(summary: str = "") -> dict:
            return rec.finish_exploration(summary)

        def record_feature(check: str, present: bool, element: str = "", call: int = 0, note: str = "") -> dict:
            return rec.record_feature(check, present, element, call, note)

        record_behaviour.__doc__ = self.record_behaviour.__doc__
        finish_exploration.__doc__ = self.finish_exploration.__doc__
        record_feature.__doc__ = self.record_feature.__doc__
        return [record_behaviour, record_feature, finish_exploration] if self.features_wanted else [record_behaviour, finish_exploration]


def explore_prompt(url: str, area: Any, items: Sequence[Any]) -> str:
    items = list(items)
    checks = "\n".join(f"- [{it.id}] {it.name}: {it.pass_}" for it in items[:20]) or "- (none selected)"
    feats = [it for it in items if getattr(it, "conditional", False)]
    feat_text = ("\n\nThese checks apply only if the page has the feature. For each one call record_feature: present (with the "
                 "element as the page shows it and the call) or absent (with what you looked for):\n"
                 + "\n".join(f"- [{it.id}] {it.name}" for it in feats)) if feats else ""
    return (f"Explore this page of the store in the browser, read-only, and record what it does.\n\n"
            f"Page: {url} ({getattr(area, 'label', 'page')})\n"
            f"Look at: {getattr(area, 'explore', '') or 'the main content, its controls and links'}\n\n"
            f"The page will later be tested against these general checks. They tell you what matters; do not run them as tests:\n"
            f"{checks}{feat_text}\n\n"
            "Start with browser_navigate to the page. Then go through the page section by section, from the header to the "
            "footer (each record_behaviour answer lists the sections you have not looked at yet), and record its behaviours "
            "with record_behaviour, one at a time, each right after the browser call that shows it. Act on elements by their "
            "ref (`target`: e12). Finish with finish_exploration.")


def _behaviour_text(b: Dict[str, Any]) -> str:
    act = b["action"].strip().rstrip(".")
    if act.lower() in ("none", "", "load", "loaded", "as loaded", "none (as loaded)"):
        return f"\"{b['element']}\": {b['result'].rstrip('.')}."
    return f"{act[0].upper() + act[1:]} \"{b['element']}\": {b['result'].rstrip('.')}."


def explore_page(run_dir: Path, *, url: str, area: Any, items: Sequence[Any] = (), allow_hosts: Sequence[str] = (),
                 seconds: Optional[int] = None, driver: Optional[mx.Driver] = None, tool_factory: Optional[Callable[..., Any]] = None,
                 provider_name: Optional[str] = None, model_name: Optional[str] = None, progress: bool = True) -> Dict[str, Any]:
    """Explore `url` and write `live_explore.json` (+ the calls under `artifacts/_explore/`). Returns `{ok, behaviours: [{id,
    text, element, action, result, kind, call, url}], rejected, stop_reason, seconds, tool_calls, model, summary}`. Refuses a host
    that is not localhost and not allowed (testgen.yaml `execute.allowed_hosts` or `allow_hosts`), like the probe."""
    from src.execution.browser_session import validate_target_url
    from src.qa_gen.agentic.exec_data import DEFAULT_DENY_CLICK_TEXT, load_exec_settings

    d = Path(run_dir)
    project = d.parent.name
    try:
        configured = list(getattr(load_exec_settings(project), "allowed_hosts", None) or [])
    except Exception:  # noqa: BLE001 - a broken testgen.yaml only loses the configured hosts
        configured = []
    hosts_in = sorted({h.strip().lower() for h in [*configured, *allow_hosts] if h and h.strip()})
    validate_target_url(url, hosts_in)
    case_dir = d / "artifacts" / "_explore"
    work = d / "artifacts" / "_mcp" / "_explore"
    shutil.rmtree(case_dir, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    case_dir.mkdir(parents=True, exist_ok=True)
    guard_log = work / "guard.jsonl"
    guard_file = work / "guard.ts"
    hosts = mx.host_rules(url, hosts_in)
    guard_file.write_text(mx.render_guard(hosts=hosts, allow_writes=False, write_paths=[], log_file=str(guard_log)), encoding="utf-8")
    launch = mx.Launch(workspace=work, guard_file=guard_file)
    deny = list(dict.fromkeys([*DEFAULT_DENY_CLICK_TEXT, *EXPLORE_DENY]))
    feats = {it.id: it.name for it in items if getattr(it, "conditional", False)}
    rec = PageRecorder(url=url, features=feats, workspace=work, case_dir=case_dir, redact=lambda t: t, deny_click_text=deny,
                       progress=(lambda m: print(f"[explore] {m}", file=sys.stderr, flush=True)) if progress else None)
    t0 = time.monotonic()
    info = asyncio.run(mx.run_case(rec.case, rec, launch, explore_prompt(url, area, items), driver=driver, tool_factory=tool_factory,
                                   provider_name=provider_name, model_name=model_name, seconds=int(seconds or DEFAULT_SECONDS),
                                   skill=SKILL))
    secs = round(time.monotonic() - t0, 1)
    blocked = mx.read_guard_log(guard_log)
    shutil.rmtree(work, ignore_errors=True)
    behaviours = [{"id": f"OBS-{k}", "text": _behaviour_text(b), **b} for k, b in enumerate(rec.behaviours, 1)]
    outline = [{**sec, "looked_at": sec["id"] in rec.covered} for sec in rec._outline()]
    page_title = next((getattr(c, "title", None) for c in rec.calls if c.ok and getattr(c, "title", None)
                       and (c.url or "").split("#")[0].rstrip("/") == url.rstrip("/")), None)
    out = {"ok": bool(behaviours), "url": url, "page_title": page_title, "behaviours": behaviours,
           "features": [rec.features[k] for k in feats if k in rec.features],
           "features_not_answered": [k for k in feats if k not in rec.features],
           "outline": outline, "sections_not_looked_at": [s["id"] for s in outline if not s["looked_at"]],
           "rejected": rec.rejected, "summary": rec.summary or None,
           "finished": rec.finished, "stop_reason": info.get("stop_reason"), "model": info.get("model"), "seconds": secs,
           "tool_calls": len(rec.calls), "refused": rec.refused, "blocked_requests": blocked[:30],
           "console_errors": [r for r in mx.console_rows(rec.calls) if r["type"] == "error"][:10]}
    calls = [{"n": c.n, "tool": c.tool, "args": c.args, "ok": c.ok, "url": c.url, "error": c.error} for c in rec.calls]
    (case_dir / "calls.json").write_text(json.dumps(calls, indent=1, ensure_ascii=False), encoding="utf-8")
    (d / "live_explore.json").write_text(json.dumps(out, indent=1, ensure_ascii=False), encoding="utf-8")
    return out
