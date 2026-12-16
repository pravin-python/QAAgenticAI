from __future__ import annotations

"""Catalogue mode: test one page / functionality of the site (cart, homepage ...) against general QA catalogues
(`catalogues/*.yaml`: the universal website checklist, the Magento storefront catalogue) AND against what the page really does.

Flow (`run_catalogue`, CLI `qa_kb.py testgen-catalogue`, UI page "Catalogue"):
  1. select the catalogue rows of the area (`select_items`): rows that write data, need a state the run cannot make
     (items in the cart, a login, orders ...) or need what the browser executor cannot do (other viewports, other browsers,
     response headers ...) are listed with the reason and not generated;
  2. explore the live page with Playwright MCP, read-only (`page_explore.explore_page`): the AI records the behaviours it
     saw (what is shown, what a click / hover / typing does), each tied to the browser call it saw it in;
  3. one task text from both (`compose`): every catalogue row and every observed behaviour is one line with its id in
     brackets ([MAG-CART-003], [TC011], [OBS-2]); the normal pipeline then runs: Context (the KB code of the area) ->
     Explorer -> live probe -> Designer + Judge, without execution;
     Right after Context, `live_requirements` makes sure the live findings are requirements (code, not the model): every
     observed behaviour is one (the model dropped all four live findings of a homepage run, among them a menu link that
     opens a 404 page), a row whose feature the browse saw on the page is testable, one the page lacks is not UI-testable;
  4. `link_cases` writes `catalogue.json`: which catalogue rows / behaviours each case covers;
  5. the user approves or rejects the cases (`user_review`), and `testgen-execute` runs only the approved ones.
"""

import json
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urljoin, urlsplit

import yaml

CATALOGUE_DIR = Path(__file__).resolve().parents[3] / "catalogues"
DEFAULT_CATALOGUES = ("magento", "universal")
MODES = ("read_only", "state_mutating", "sandbox_only")
PRIORITY_ORDER = {"high": 0, "medium": 1, "low": 2}
DEFAULT_LIMIT = 12
LARGE_PICK = 30   # above this the run still goes, but writing the cases takes longer (one model call)
# what a check can take that the Playwright MCP executor cannot do: rows that need one of these are not generated
CAPABILITY_TEXT = {
    "viewport": "other screen sizes (the executor runs at 1280x800 only)",
    "browsers": "other browsers (the executor runs Chromium only)",
    "metrics": "performance metrics (load time, Core Web Vitals, asset sizes)",
    "headers": "response headers / the document head",
    "cookies": "cookie flags",
    "crawl": "crawling every link of the page",
    "styles": "computed styles (fonts, colours, focus outline, contrast)",
    "measure": "element geometry (overlap, overflow, alignment)",
    "manual": "a person's judgement",
    "time": "waiting for a session to expire",
}
NEED_TEXT = {
    "cart_items": "items in the cart (adding them writes data)",
    "login": "a logged-in customer (a login profile)",
    "orders": "past orders of the customer",
    "wishlist_items": "items in the wishlist",
    "compare_items": "products in the compare list (adding them writes data)",
    "test_data": "test data the catalogue row names (a coupon code, a registered email, a card ...)",
}
_ID_IN_TEXT = re.compile(r"\[?\b((?:MAG-[A-Z]+-\d{3})|(?:TC\d{3})|(?:OBS-\d{1,3})|(?:CHG-\d{1,3}))\b\]?")


def catalogue_dir() -> Path:
    return Path(os.getenv("QA_CATALOGUE_DIR") or CATALOGUE_DIR)


@dataclass
class Area:
    id: str
    label: str
    path: Optional[str] = None
    explore: str = ""
    kb: str = ""


@dataclass
class Item:
    id: str
    catalogue: str
    section: str
    name: str
    areas: List[str]
    mode: str = "read_only"
    conditional: bool = False
    needs: List[str] = field(default_factory=list)
    checks_with: List[str] = field(default_factory=list)
    priority: str = "medium"
    preconditions: str = ""
    action: str = ""
    pass_: str = ""

    def line(self) -> str:
        """The item as one requirement line of the task text."""
        bits = [f"[{self.id}] {self.name}."]
        if self.preconditions:
            bits.append(f"Given: {self.preconditions.rstrip('.')}.")
        if self.action and self.action.rstrip(".") != self.name:
            bits.append(f"Do: {self.action.rstrip('.')}.")
        bits.append(f"Pass: {self.pass_.rstrip('.')}.")
        if self.conditional:
            bits.append("(Only if the page has this feature.)")
        return " ".join(bits)

    def to_json(self) -> Dict[str, Any]:
        d = asdict(self)
        d["pass"] = d.pop("pass_")
        return d


def _list(v: Any) -> List[str]:
    if v is None:
        return []
    if isinstance(v, str):
        return [v.strip()] if v.strip() else []
    return [str(x).strip() for x in v if str(x).strip()]


def load_areas(path: Optional[Path] = None) -> Dict[str, Area]:
    p = Path(path) if path else catalogue_dir() / "areas.yaml"
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    out: Dict[str, Area] = {}
    for k, v in (raw.get("areas") or {}).items():
        v = v or {}
        out[str(k)] = Area(id=str(k), label=str(v.get("label") or k), path=v.get("path") or None,
                           explore=str(v.get("explore") or ""), kb=str(v.get("kb") or ""))
    return out


def available_catalogues() -> List[str]:
    d = catalogue_dir()
    return sorted(p.stem for p in d.glob("*.yaml") if p.stem != "areas") if d.is_dir() else []


def load_catalogue(name: str) -> List[Item]:
    """The rows of `catalogues/<name>.yaml`. ValueError for an unknown mode / priority or a duplicate id."""
    p = catalogue_dir() / f"{name}.yaml"
    if not p.is_file():
        raise ValueError(f"no catalogue {name!r} (known: {', '.join(available_catalogues()) or 'none'})")
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    items: List[Item] = []
    seen = set()
    for r in raw.get("items") or []:
        iid = str(r.get("id") or "").strip()
        if not iid or iid in seen:
            raise ValueError(f"catalogue {name}: missing or duplicate id {iid!r}")
        seen.add(iid)
        mode = str(r.get("mode") or "read_only")
        pri = str(r.get("priority") or "medium")
        if mode not in MODES or pri not in PRIORITY_ORDER:
            raise ValueError(f"catalogue {name} {iid}: mode {mode!r} / priority {pri!r} unknown")
        items.append(Item(id=iid, catalogue=name, section=str(r.get("section") or ""), name=str(r.get("name") or iid),
                          areas=_list(r.get("areas")) or ["any"], mode=mode, conditional=bool(r.get("conditional")),
                          needs=_list(r.get("needs")), checks_with=_list(r.get("checks_with")), priority=pri,
                          preconditions=str(r.get("preconditions") or ""), action=str(r.get("action") or r.get("name") or ""),
                          pass_=str(r.get("pass") or "")))
    return items


def skip_reason(item: Item, *, allow_writes: bool = False, have: Iterable[str] = ()) -> Optional[str]:
    """Why the row cannot be generated for this run, or None. Sandbox-only rows (orders, registrations, payments) never are."""
    have = set(have)
    if item.mode == "sandbox_only":
        return "sandbox only: never run on this site (places orders, creates accounts or sends messages)"
    if item.mode == "state_mutating" and not allow_writes:
        return "writes data: only with writes allowed on a test environment"
    missing = [n for n in item.needs if n not in have]
    if missing:
        return "needs " + "; ".join(NEED_TEXT.get(n, n) for n in missing)
    cannot = [c for c in item.checks_with if c not in have]
    if cannot:
        return "the browser executor cannot check " + "; ".join(CAPABILITY_TEXT.get(c, c) for c in cannot)
    return None


def run_has(*, allow_writes: bool, auth: bool) -> List[str]:
    """States the run can have: writes let the cases add items to the cart / compare list first; a login profile logs in."""
    have = []
    if allow_writes:
        have += ["cart_items", "compare_items"]
    if auth:
        have += ["login"]
        if allow_writes:
            have += ["wishlist_items"]
    return have


def items_for_area(area: str, catalogues: Sequence[str] = DEFAULT_CATALOGUES) -> List[Item]:
    out: List[Item] = []
    for name in catalogues:
        out += [i for i in load_catalogue(name) if area in i.areas or "any" in i.areas]
    return out


def select_items(area: str, *, catalogues: Sequence[str] = DEFAULT_CATALOGUES, allow_writes: bool = False,
                 have: Iterable[str] = (), include: Optional[Sequence[str]] = None, limit: int = DEFAULT_LIMIT,
                 exclude: Iterable[str] = ()) -> Dict[str, Any]:
    """The rows of the area: `usable` (can be generated), `chosen` (`include` when given, else the default pick: rows made
    for this area before the page-wide ones, then by priority, at most `limit`; never a row of `exclude`, the rows the user
    already decided on in a retest), `skipped` (with the reason)."""
    rows = items_for_area(area, catalogues)
    have = list(have)
    usable, skipped = [], []
    for it in rows:
        why = skip_reason(it, allow_writes=allow_writes, have=have)
        (skipped if why else usable).append((it, why))
    usable_items = [it for it, _ in usable]
    if include:
        want = {x.strip().upper() for x in include if x and x.strip()}
        known = {it.id.upper() for it in rows}
        unknown = sorted(want - known)
        if unknown:
            raise ValueError(f"not catalogue rows of area {area!r}: {', '.join(unknown)}")
        blocked = [f"{it.id} ({why})" for it, why in skipped if it.id.upper() in want]
        if blocked:
            raise ValueError("cannot be generated: " + "; ".join(blocked))
        chosen = [it for it in usable_items if it.id.upper() in want]
    else:
        done = {x.upper() for x in exclude}
        ranked = sorted((it for it in usable_items if it.id.upper() not in done), key=lambda it: ("any" in it.areas, PRIORITY_ORDER[it.priority], it.catalogue != "magento"))
        chosen = ranked[:max(1, int(limit or DEFAULT_LIMIT))] if ranked else []
    order = {it.id: k for k, it in enumerate(rows)}
    chosen.sort(key=lambda it: order[it.id])
    return {"area": area, "usable": usable_items, "chosen": chosen,
            "skipped": [{"id": it.id, "name": it.name, "catalogue": it.catalogue, "reason": why} for it, why in skipped]}


def page_url(site: str, area: Area, page: str = "") -> str:
    """The page to test: `page` (a path or a full URL) on `site`, else the area's default path. ValueError when neither."""
    from src.qa_gen.agentic.pipeline import check_url

    site = check_url(site)
    target = (page or "").strip() or (area.path or "")
    if not target:
        sp = urlsplit(site)
        if sp.path not in ("", "/"):
            return site  # the user gave the page itself as the site URL
        raise ValueError(f"the area {area.label!r} has no default page: give the page URL (e.g. a category or product page)")
    if "://" in target:
        return check_url(target)
    sp = urlsplit(site)
    return urljoin(f"{sp.scheme}://{sp.netloc}/", target.lstrip("/") if target != "/" else "")


def _feature_note(f: Optional[Dict[str, Any]]) -> str:
    if not f:
        return "(Only if the page has this feature.)"
    if f.get("present"):
        return f"(Only if the page has this feature. The live page has it: \"{f.get('element')}\".)"
    return (f"(Only if the page has this feature. The live page does not have it ({f.get('note') or 'not found'}): list it "
            f"under not_ui_testable.)")


def item_line(it: Item, feature: Optional[Dict[str, Any]] = None) -> str:
    """The row's line of the task text, with what the live page showed of its feature (a conditional row)."""
    line = it.line()
    return line.replace("(Only if the page has this feature.)", _feature_note(feature)) if it.conditional else line


def behaviour_line(b: Dict[str, Any]) -> str:
    tag = "changed on the live page since the last test" if b.get("before") else "seen on the live page"
    return f"[{b['id']}] ({tag}) {b['text']}"


def outline_text(exploration: Optional[Dict[str, Any]]) -> str:
    """What the live page shows, section by section (code read it from the first snapshot), for the task text."""
    ex = exploration or {}
    secs = ex.get("outline") or []
    if not secs:
        return ""
    rows = [f"{s['name']}: {', '.join(chr(34) + n + chr(34) for n in s['names'][:6])}" for s in secs]
    title = f" Its title is \"{ex['page_title']}\"." if ex.get("page_title") else ""
    return (f" What the live page shows, section by section (read from the browser):{title} " + "; ".join(rows)
            + ". Use it to tell whether a feature is on the page; it is not a requirement by itself.")


def compose(area: Area, url: str, items: Sequence[Item], behaviours: Sequence[Dict[str, Any]],
            changes: Sequence[Dict[str, Any]] = (), exploration: Optional[Dict[str, Any]] = None) -> Tuple[str, str]:
    """(task, expected) for the pipeline. Every line carries its id, so the requirement it becomes can be traced back.
    `exploration` (the live exploration without its behaviours) adds the page outline to the task and, on each row that
    applies only if the page has a feature, whether the live page has it."""
    feats = {f["id"]: f for f in (exploration or {}).get("features") or []}
    task = (f"Test the {area.label} of the store at {url}. The page is tested against the selected checks of the QA "
            f"catalogue AND against the behaviour observed on the live page. Each line of the expected behaviour is one "
            f"requirement: keep its id in brackets (e.g. [{items[0].id if items else 'OBS-1'}]) at the start of the "
            f"requirement text. Rows marked 'Only if the page has this feature' apply only when the page or its code has it; "
            f"otherwise list them under not_ui_testable with that reason (not as a requirement). Read-only: no order, no account, no message is created.")
    if changes:
        task += (" The page was tested before: only what is listed below is new. Lines marked 'code changed' come from the "
                 "store's code changed since the last test; their citations point at the changed code.")
    if area.kb:
        task += f" Related code to look for in the knowledge base: {area.kb}."
    if behaviours:
        task += (" Lines marked 'seen on the live page' are facts the browser showed: each is a requirement even when no code "
                 "is found for it.")
    task += outline_text(exploration)
    lines = [f"- {item_line(it, feats.get(it.id))}" for it in items]
    for b in behaviours:
        lines.append(f"- {behaviour_line(b)}")
    for ch in changes:
        lines.append(f"- [{ch['id']}] (code changed since the last test) {ch['text']}"
                     + (f" Code: {', '.join(ch['code'][:3])}." if ch.get("code") else ""))
    return task, "\n".join(lines)


def ids_in(text: Any) -> List[str]:
    return list(dict.fromkeys(m.group(1) for m in _ID_IN_TEXT.finditer(str(text or ""))))


def _requirement_items(req: Dict[str, Any], rows: Dict[str, Dict[str, Any]], obs: set) -> List[str]:
    """The catalogue rows / behaviours one requirement stands for. The ids come from its id, text and task quote (the context
    stage often makes the row id the requirement id); a catalogue id counts only if it was picked for the run, and a row
    whose name the requirement quotes counts too (the model sometimes writes a wrong number: "[TC009] Verify the website
    logo" for TC011)."""
    blob = f"{req.get('text') or ''} {req.get('task_quote') or ''}"
    named = [rid for rid, row in rows.items() if row.get("name") and str(row["name"]).lower() in blob.lower()]
    got: List[str] = []
    for x in ids_in(f"{req.get('id') or ''} {blob}"):
        if x in obs or (x in rows and (not named or x in named)):
            got.append(x)
    return got + [x for x in named if x not in got]


def _page_path(url: str) -> str:
    return urlsplit(url).path or "/"


def _live_from_behaviour(b: Dict[str, Any]) -> Dict[str, Any]:
    return {"by": "browse", "behaviour": b["id"], **{k: b[k] for k in ("element", "action", "result", "kind", "call", "url") if b.get(k) is not None}}


def live_requirements(brief: Any, meta: Dict[str, Any]) -> Dict[str, Any]:
    """Put the live findings into the Context brief (in place), by code: the model keeps only what it finds code for, and a
    homepage run lost all four live findings that way. Returns what changed (also kept in `brief.validation['live']`).

    * a requirement that stands for a behaviour (OBS-n) gets `live` and is testable (`cited`, no code needed);
    * a behaviour no requirement kept becomes one, from its line in the task;
    * a row whose feature the browse saw on the page: its requirement gets `live` (testable) and leaves not_ui_testable; a row
      whose feature the page lacks: its requirement goes to not_ui_testable with what the browse looked for;
    * a selected row the model neither kept nor set aside becomes a requirement (`unclear` unless its feature was seen)."""
    from src.qa_gen.agentic.models import NotUiTestable, Requirement

    rows = {i["id"]: i for i in meta.get("items") or []}
    behaviours = {b["id"]: b for b in meta.get("behaviours") or []}
    feats = {f["id"]: f for f in (meta.get("exploration") or {}).get("features") or []}
    obs = set(behaviours) | {ch["id"] for ch in meta.get("code_changes") or []}
    page = _page_path(meta.get("url") or "")
    lines = {x: ln[2:] for ln in str(meta.get("expected") or "").splitlines() for x in ids_in(ln[:24])[:1] if ln.startswith("- ")}
    done: Dict[str, List[str]] = {"behaviour_set_live": [], "behaviour_added": [], "feature_seen": [], "feature_absent": [],
                                  "row_added": []}
    keep: List[Any] = []
    kept: set = set()
    for r in brief.requirements:
        ids = _requirement_items(r.model_dump(), rows, obs)
        kept.update(ids)
        b = next((behaviours[x] for x in ids if x in behaviours), None)
        f = next((feats[x] for x in ids if x in feats), None)
        if f and not f.get("present") and not b:
            done["feature_absent"].append(f["id"])  # set aside below, once, with what the browse looked for
            continue
        if b:
            r.live = _live_from_behaviour(b)
            done["behaviour_set_live"].append(b["id"])
        elif f and f.get("present"):
            r.live = {"by": "browse", "feature": f["id"], "element": f.get("element"), "call": f.get("call"), "url": f.get("url")}
            r.text = r.text.rstrip() + f" The live page has it: \"{f.get('element')}\"."
            done["feature_seen"].append(f["id"])
        if r.live:
            r.status, r.unclear_reason = "cited", None
            r.pages = r.pages or [page]
        keep.append(r)
    brief.requirements = keep
    answered = set(feats)  # the browse's answer replaces the model's guess about the feature ("unclear if it is on the page")
    brief.not_ui_testable = [n for n in brief.not_ui_testable
                             if not (set(ids_in(f"{n.item} {n.reason}")) & answered and not str(n.reason).startswith("not on the live page"))]
    for x in done["feature_absent"]:
        if not any(x in ids_in(n.item) for n in brief.not_ui_testable):
            brief.not_ui_testable.append(NotUiTestable(item=f"[{x}] {feats[x].get('name')}",
                                                       reason=f"not on the live page: {feats[x].get('note') or 'not found'}"))
    set_aside = {x for n in brief.not_ui_testable for x in ids_in(n.item)}
    for x, b in behaviours.items():
        if x not in kept:
            q = lines.get(x) or behaviour_line(b)
            brief.requirements.append(Requirement(id=f"[{x}]", text=q, task_quote=q, status="cited", pages=[page],
                                                  live=_live_from_behaviour(b)))
            done["behaviour_added"].append(x)
    for x in rows:
        if x in kept or x in set_aside:
            continue
        f = feats.get(x)
        if f and not f.get("present"):
            if x not in done["feature_absent"]:
                done["feature_absent"].append(x)
                brief.not_ui_testable.append(NotUiTestable(item=f"[{x}] {rows[x].get('name')}",
                                                           reason=f"not on the live page: {f.get('note') or 'not found'}"))
            continue
        from src.qa_gen.agentic.context_checks import catalogue_row_self_specified

        q = lines.get(x) or f"[{x}] {rows[x].get('name')}."
        # The row's own line already states its pass condition ("[TC001] ... Pass: ..."), so a row the model simply left
        # out needs no code to be testable either - only a genuinely code-dependent row (none in practice: every row's
        # text is self-contained) would stay `unclear` here.
        self_specified = catalogue_row_self_specified(Requirement(id=f"[{x}]", text=q, task_quote=q, source="task"))
        r = Requirement(id=f"[{x}]", text=q, task_quote=q, pages=[page],
                        status="cited" if self_specified else "unclear",
                        unclear_reason=None if self_specified else
                        "the code stage kept no requirement for this check and found no code for it")
        if f and f.get("present"):
            r.status, r.unclear_reason = "cited", None
            r.live = {"by": "browse", "feature": x, "element": f.get("element"), "call": f.get("call"), "url": f.get("url")}
        brief.requirements.append(r)
        done["row_added"].append(x)
    brief.validation = {**(brief.validation or {}), "live": done}
    return done


def link_cases(run_dir: Path) -> Dict[str, Any]:
    """catalogue.json `links`: catalogue rows / behaviours -> requirements -> cases, from the ids kept in the requirement
    texts (or their task quotes). Rows no requirement kept are listed under `not_kept`."""
    d = Path(run_dir)
    meta = _read(d / "catalogue.json") or {}
    reqs = (_read(d / "requirements.json") or {}).get("requirements") or []
    cases = (_read(d / "cases.json") or {}).get("cases") or []
    rows = {i["id"]: i for i in meta.get("items") or []}
    obs = {b["id"] for b in meta.get("behaviours") or []} | {ch["id"] for ch in meta.get("code_changes") or []}
    req_ids: Dict[str, List[str]] = {str(r.get("id")): _requirement_items(r, rows, obs) for r in reqs}
    by_case: Dict[str, List[str]] = {}
    for c in cases:
        got: List[str] = []
        for rid in c.get("requirement_ids") or []:
            got += [x for x in req_ids.get(str(rid), []) if x not in got]
        got += [x for x in ids_in(c.get("title")) if x not in got]
        by_case[str(c.get("id"))] = got
    by_item: Dict[str, List[str]] = {}
    for cid, xs in by_case.items():
        for x in xs:
            by_item.setdefault(x, []).append(cid)
    wanted = ([i["id"] for i in meta.get("items") or []] + [b["id"] for b in meta.get("behaviours") or []]
              + [ch["id"] for ch in meta.get("code_changes") or []])
    kept = {x for xs in req_ids.values() for x in xs}
    meta["links"] = {"by_case": by_case, "by_item": {k: by_item[k] for k in sorted(by_item)},
                     "not_kept": [x for x in wanted if x not in kept],
                     "not_covered": [x for x in wanted if x in kept and x not in by_item]}
    _write(d / "catalogue.json", meta)
    return meta["links"]


def _read(p: Path) -> Any:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write(p: Path, data: Any) -> None:
    p.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")


def new_run_id(area: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", area.lower()).strip("-") or "page"
    return f"{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-catalogue-{slug}"


def run_catalogue(project_id: str, site: str, area_id: str, *, page: str = "", catalogues: Sequence[str] = DEFAULT_CATALOGUES,
                  include: Optional[Sequence[str]] = None, limit: int = DEFAULT_LIMIT, allow_hosts: Sequence[str] = (),
                  allow_writes: bool = False, auth: bool = False, explore_seconds: Optional[int] = None,
                  run_id: Optional[str] = None, out_base: Optional[Path] = None, test_data: Optional[Path] = None,
                  provider_name: Optional[str] = None, model_name: Optional[str] = None,
                  probe: bool = True, report: Optional[Callable[[str, Dict[str, Any]], None]] = None, fresh: bool = False,
                  explorer: Optional[Callable[..., Dict[str, Any]]] = None, pipeline: Optional[Callable[..., Dict[str, Any]]] = None,
                  executor: Optional[Callable[..., Dict[str, Any]]] = None,
                  code_diff: Optional[Callable[..., Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Catalogue mode end to end up to the new cases (they never run here: the user approves them first). The live page is
    always explored first (read-only), and there is no AI judge: code gates check the cases, then the user approves or
    rejects each one.

    When the page has a saved suite (cases the user decided on before; see `retest`) and not `fresh`, this is a retest: the
    suite's approved cases run again first, automatically (`previous.json`), and new cases are designed only for what
    changed: live behaviours new or different since the suite, code changed since its KB commit that reaches the page, and
    catalogue rows not decided before (unless `include` names them). Nothing changed: no case is designed (`nothing_new`).

    Returns the pipeline's result plus `catalogue` (the run's catalogue.json). `explorer` / `pipeline` / `executor` /
    `code_diff` replace the live parts in tests."""
    from src.qa_gen.agentic import retest
    from src.qa_gen.agentic.context_stage import run_dir as make_run_dir
    from src.qa_gen.agentic.pipeline import DEFAULT_OUTPUT_DIR, run_task_pipeline

    areas = load_areas()
    if area_id not in areas:
        raise ValueError(f"unknown area {area_id!r} (known: {', '.join(areas)})")
    area = areas[area_id]
    url = page_url(site, area, page)
    base = out_base or DEFAULT_OUTPUT_DIR
    suite = None if fresh else retest.load_suite(project_id, area_id, url, base)
    if suite is not None and not retest.suite_cases(suite):
        suite = None
    handled = retest.handled_items(suite)
    sel = select_items(area_id, catalogues=catalogues, allow_writes=allow_writes, have=run_has(allow_writes=allow_writes, auth=auth),
                       include=include, limit=limit, exclude=handled if include is None else ())
    run_id = run_id or new_run_id(area_id)
    d = make_run_dir(project_id, run_id, base)
    meta: Dict[str, Any] = {"mode": "retest" if suite else "catalogue", "area": asdict(area), "url": url,
                            "catalogues": list(catalogues), "allow_writes": allow_writes,
                            "items": [it.to_json() for it in sel["chosen"]], "skipped": sel["skipped"], "behaviours": [],
                            "code_changes": [], "exploration": None}
    if suite:
        meta["suite"] = {"key": retest.suite_key(area_id, url), "approved": len(retest.suite_cases(suite, "approved")),
                         "rejected": len(retest.suite_cases(suite, "rejected")), "kb_commit": retest.suite_commit(suite),
                         "runs": sorted(suite.get("runs") or {}), "items_decided": handled}
    _write(d / "catalogue.json", meta)

    # 1. retest: the approved cases of the suite run again (rejected ones never do)
    if suite:
        prev = retest.run_previous(d, suite, project=project_id, allow_hosts=allow_hosts, executor=executor)
        meta["previous"] = {k: prev[k] for k in ("cases", "counts", "rejected_not_run")}
        _write(d / "catalogue.json", meta)
        if report:
            report("previous", prev)

    # 2. the live page
    if explorer is None:
        from src.qa_gen.agentic.page_explore import explore_page as explorer  # noqa: N811
    try:
        ex = explorer(d, url=url, area=area, items=sel["chosen"], allow_hosts=tuple(allow_hosts), seconds=explore_seconds)
    except Exception as exc:  # noqa: BLE001 - the exploration only adds behaviours; the catalogue rows still give cases
        ex = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:300]}", "behaviours": [], "rejected": []}
    behaviours = list(ex.get("behaviours") or [])
    meta["exploration"] = {k: v for k, v in ex.items() if k != "behaviours"}
    if suite:
        diff = retest.diff_behaviours(behaviours, retest.known_behaviours(suite))
        meta["behaviour_diff"] = {"new": [b["id"] for b in diff["new"]],
                                  "changed": [{"id": b["id"], "before": b["before"], "before_run": b["before_run"]} for b in diff["changed"]],
                                  "same": [{"id": b["id"], "text": b.get("text"), "same_as": b["same_as"]} for b in diff["same"]]}
        meta["behaviours_seen"] = behaviours
        behaviours = [b for b in behaviours if b["id"] in set(meta["behaviour_diff"]["new"]) | {c["id"] for c in diff["changed"]}]
        befores = {c["id"]: c["before"] for c in diff["changed"]}
        behaviours = [{**b, "before": befores[b["id"]]} if b["id"] in befores else b for b in behaviours]
    meta["behaviours"] = behaviours
    _write(d / "catalogue.json", meta)
    if report:
        report("live_explore", meta["exploration"] | {"behaviours": len(behaviours)}
               | ({"new": len(meta["behaviour_diff"]["new"]), "changed": len(meta["behaviour_diff"]["changed"]),
                   "unchanged": len(meta["behaviour_diff"]["same"])} if suite else {}))

    # 3. retest: the code changed since the suite's commit that reaches this page
    if suite:
        try:
            cc = (code_diff or retest.code_changes)(project_id, retest.suite_commit(suite), url)
        except Exception as exc:  # noqa: BLE001 - the live changes and the catalogue rows still give cases
            cc = {"error": f"{type(exc).__name__}: {str(exc)[:300]}", "changes": []}
        meta["code_changes"] = list(cc.get("changes") or [])
        meta["code_diff"] = {k: v for k, v in cc.items() if k != "changes"}
        _write(d / "catalogue.json", meta)
        if report:
            report("code_changes", cc)

    if not sel["chosen"] and not behaviours and not meta["code_changes"]:
        if suite:
            meta["nothing_new"] = True
            _write(d / "catalogue.json", meta)
            return {"run_dir": str(d), "nothing_new": True, "catalogue": meta}
        return {"run_dir": str(d), "stopped_after": "live_explore", "catalogue": meta,
                "stop_reason": "no catalogue row can be generated here and the live exploration recorded no behaviour"}

    task, expected = compose(area, url, sel["chosen"], behaviours, meta["code_changes"], meta["exploration"])
    meta["task"], meta["expected"] = task, expected
    _write(d / "catalogue.json", meta)

    def after_context(_d: Path, brief: Any) -> None:
        meta["live_requirements"] = live_requirements(brief, meta)
        _write(d / "catalogue.json", meta)

    res = (pipeline or run_task_pipeline)(project_id, url, task, expected, run_id=run_id, out_base=base,
                                          test_data=test_data, provider_name=provider_name, model_name=model_name,
                                          use_judge=False, report=report, execute=False, allow_hosts=tuple(allow_hosts),
                                          probe=probe, after_context=after_context)
    try:
        link_cases(d)
    except Exception:  # noqa: BLE001 - the links only help the reader
        pass
    res["catalogue"] = _read(d / "catalogue.json")
    return res
