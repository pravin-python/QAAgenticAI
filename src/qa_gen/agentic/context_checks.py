from __future__ import annotations

"""Code checks of stage 1 (Context). Nothing here is AI: every claim the researcher made is re-checked against the repository.

1. Citations. Each code citation must be at the snapshot commit, inside the file, and (task mode) among the spans the tools
   returned in this run (the evidence ledger). Wiki pages are never evidence. Failing citations are removed.
2. Status. A requirement left with no valid citation becomes `unclear` (plan: "every requirement has a code citation or is
   marked unclear").
3. Task quotes. A task-mode requirement must quote words that are really in the task; otherwise it was invented.
4. Values. Numbers and quoted texts in `page_should` must appear in the cited code, otherwise they are flagged (the judge in
   stage 4 repeats this check against the final cases).
5. URLs. Each candidate URL is resolved with the repository's own routes.xml and controller files: `controller` (the action
   class exists), `front_name` (the route exists, the action was not found), `rewrite_or_cms` (not a code route: catalog /
   CMS URL rewrites are only known at run time), `external` (another host), or `unknown`.
"""

import re
import xml.etree.ElementTree as ET
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlparse, urlsplit

from src.ingestion.git_ingestor import _run_git
from src.qa_gen.agentic.models import ContextBrief, Requirement
from src.retrieval.evidence import EvidenceLedger, parse_citation

_WORD = re.compile(r"[^\W_]+")  # letters and digits of any script
_NUMBER = re.compile(r"(?<![\w.])(\d{1,6})(?![\w.])")
_DOUBLE_QUOTED = re.compile(r"[\"“”]([^\"“”]{3,160})[\"“”]")
_SINGLE_QUOTED = re.compile(r"'([^']{3,160})'")


def quoted_values(line: str) -> List[str]:
    """Quoted texts in a line. A double-quoted value keeps the single quotes inside it whole:
    data-validate="{required:true, 'validate-email':true}" is one value, not three pieces."""
    found = [m.group(1) for m in _DOUBLE_QUOTED.finditer(line)]
    rest = _DOUBLE_QUOTED.sub(" ", line)
    found += [m.group(1) for m in _SINGLE_QUOTED.finditer(rest)]
    return found


_LABEL_LIKE = re.compile(r"[A-Za-z][A-Za-z0-9 '&-]{1,38}[A-Za-z0-9]")
_SENTENCE_START = re.compile(r"(^|[.!?:;\n]\s*|\(\s*)$")


def task_named_labels(req: Requirement) -> List[str]:
    """Plain `page_should.contain` entries that the user's own words (`task_quote`) write as a UI label: quoted, or in
    Title Case inside a sentence ("Clicking View All returns..."). Such an entry is literal page text, so it is checked
    against the cited code like a quoted value (seen live: "View All" listed under contain and never checked, while the
    live theme's template had dropped the link). A description ("brand list"), a dynamic value ("?char=A") or a label
    the task does not name is not one."""
    quote = req.task_quote or ""
    if not quote:
        return []
    out: List[str] = []
    for entry in req.page_should.contain:
        e = entry.strip()
        if not _LABEL_LIKE.fullmatch(e) or len(e.split()) > 5 or quoted_values(entry):
            continue
        if any(q.strip().lower() == e.lower() for q in quoted_values(quote)):
            out.append(e)
            continue
        for m in re.finditer(r"(?<![\w-])" + re.escape(e) + r"(?![\w-])", quote, re.I):
            written = m.group(0)
            words = [w for w in written.split() if len(w) >= 3 or w == written.split()[0]]
            title_case = all(w[0].isupper() for w in words if w[0].isalpha())
            if title_case and not _SENTENCE_START.search(quote[:m.start()]):
                out.append(e)
                break
    return out


_INDEX = "index"
_TEST_CODE = re.compile(r"(^|/)(dev/tests/|Test/|tests?/|Mftf/)", re.I)


def is_test_code(citation: str) -> bool:
    c = parse_citation(citation.strip().strip("[]`"))
    return bool(c and c.kind == "code" and _TEST_CODE.search(c.key or ""))


# ----------------------------------------------------------------------------------------------------------------------
# repository access at the snapshot commit
# ----------------------------------------------------------------------------------------------------------------------
class RepoAtCommit:
    """Reads files of the git mirror at one commit. Uses the working tree when HEAD is that commit (fast), `git show` otherwise."""

    def __init__(self, repo_dir: Optional[Path], commit: Optional[str], worktree_is_commit: bool = False) -> None:
        """`worktree_is_commit=True` trusts a plain folder as the files of `commit` (offline tests, exported trees)."""
        self.repo_dir = repo_dir
        self.commit = commit or ""
        self._cache: Dict[str, Optional[List[str]]] = {}
        self.head_matches = bool(worktree_is_commit and repo_dir is not None)
        if not self.head_matches and repo_dir and (repo_dir / ".git").exists() and commit:
            try:
                head = _run_git(["rev-parse", "HEAD"], cwd=repo_dir).strip()
                self.head_matches = head.startswith(commit[:10]) or commit.startswith(head[:10])
            except Exception:
                self.head_matches = False

    def lines(self, rel_path: str) -> Optional[List[str]]:
        rel = rel_path.replace("\\", "/").lstrip("/")
        if rel in self._cache:
            return self._cache[rel]
        text: Optional[str] = None
        if self.repo_dir is not None:
            full = (self.repo_dir / rel).resolve()
            inside = str(full).startswith(str(self.repo_dir.resolve()))
            if self.head_matches and inside and full.is_file():
                text = full.read_text(encoding="utf-8", errors="replace")
            elif self.commit and (self.repo_dir / ".git").exists():
                try:
                    text = _run_git(["show", f"{self.commit}:{rel}"], cwd=self.repo_dir)
                except Exception:
                    text = None
        out = text.splitlines() if text is not None else None
        self._cache[rel] = out
        return out

    def exists(self, rel_path: str) -> bool:
        return self.lines(rel_path) is not None

    def glob(self, pattern: str) -> List[str]:
        if self.repo_dir is None or not self.head_matches:
            return []
        root = self.repo_dir
        return sorted(str(p.relative_to(root)).replace("\\", "/") for p in root.glob(pattern) if p.is_file())


# ----------------------------------------------------------------------------------------------------------------------
# 1-2. citations and status
# ----------------------------------------------------------------------------------------------------------------------
def check_citation(raw: str, repo: RepoAtCommit, ledger: Optional[EvidenceLedger]) -> Tuple[Optional[str], str]:
    """(problem or None, cited text). Problems: not_a_citation, wiki_not_evidence, doc_not_retrieved, wrong_commit,
    file_not_found, bad_range, not_retrieved."""
    cite = parse_citation(raw.strip().strip("[]`"))
    if cite is None:
        return "not_a_citation", ""
    if cite.kind == "wiki":
        return "wiki_not_evidence", ""
    if cite.kind == "doc":
        if ledger is not None and not ledger.covers_doc(cite.key or "", cite.start, cite.end):
            return "doc_not_retrieved", ""
        return None, ""
    if repo.commit and cite.commit and not (repo.commit.startswith(cite.commit) or cite.commit.startswith(repo.commit[:len(cite.commit)])):
        return "wrong_commit", ""
    lines = repo.lines(cite.key or "")
    if lines is None:
        return "file_not_found", ""
    if cite.start < 1 or cite.end < cite.start or cite.end > len(lines):
        return "bad_range", ""
    if ledger is not None and not ledger.covers_code(cite.key or "", cite.start, cite.end, cite.commit):
        return "not_retrieved", ""
    return None, "\n".join(lines[cite.start - 1:cite.end])


def _norm_words(text: str) -> List[str]:
    return _WORD.findall((text or "").lower())


def quote_in_task(quote: Optional[str], task: Optional[str]) -> bool:
    """True when the quote's words appear in the task in that order (case, punctuation and spacing ignored)."""
    q = _norm_words(quote or "")
    t = _norm_words(task or "")
    if not q or not t:
        return False
    n = len(q)
    return any(t[i:i + n] == q for i in range(len(t) - n + 1))


# A source reference written inline, e.g. "lib/web/mage/validation.js:1711-1711" or "Save.php:84": its line numbers
# say where a value is, they are not a value the page shows.
_INLINE_REF = re.compile(r"[\w./-]+\.[A-Za-z]{1,6}:\d+(?:-\d+)?(?:@[0-9a-f]{7,40})?")


def page_values(req: Requirement) -> List[Tuple[str, str]]:
    """The values page_should claims, as (label, needle): quoted texts ('"..."', lower-cased text) and numbers.
    Inline source references ("validation.js:1711-1711") are skipped: their numbers are line numbers."""
    out: List[Tuple[str, str]] = []
    for line in [*req.page_should.contain, *req.page_should.do]:
        for q in quoted_values(line):
            if q.strip():
                out.append((f'"{q.strip()}"', q.strip().lower()))
        unquoted = _SINGLE_QUOTED.sub(" ", _DOUBLE_QUOTED.sub(" ", line))
        for n in _NUMBER.findall(_INLINE_REF.sub(" ", unquoted)):
            out.append((n, n))
    for label in task_named_labels(req):
        out.append((f'"{label}"', label.lower()))
    seen: List[Tuple[str, str]] = []
    for v in out:
        if v not in seen:
            seen.append(v)
    return seen


def value_in(text: str, needle: str) -> bool:
    """A number must be a whole word of the text; a quoted value a substring (case ignored)."""
    hay = (text or "").lower()
    return needle in set(_WORD.findall(hay)) if needle.isdigit() else needle in hay


def values_missing_from_code(req: Requirement, cited_text: str) -> List[str]:
    """Numbers and quoted texts in page_should that the cited code does not contain."""
    return [label for label, needle in page_values(req) if not value_in(cited_text, needle)]


# ----------------------------------------------------------------------------------------------------------------------
# 5. URLs
# ----------------------------------------------------------------------------------------------------------------------
def _repo_from_key(repo_key: Tuple[str, ...]) -> "RepoAtCommit":
    return RepoAtCommit(Path(repo_key[0]), repo_key[1], worktree_is_commit=len(repo_key) > 2 and repo_key[2] == "worktree")


def repo_key(repo: "RepoAtCommit") -> Tuple[str, ...]:
    trusted = repo.repo_dir is not None and not (repo.repo_dir / ".git").exists() and repo.head_matches
    return (str(repo.repo_dir), repo.commit, "worktree") if trusted else (str(repo.repo_dir), repo.commit)


@lru_cache(maxsize=8)
def _module_dirs(repo_key: Tuple[str, ...]) -> Dict[str, str]:
    repo = _repo_from_key(repo_key)
    out: Dict[str, str] = {}
    pat = re.compile(r"ComponentRegistrar::MODULE\s*,\s*['\"]([A-Za-z0-9_]+)['\"]")
    for reg in repo.glob("app/code/*/*/registration.php") + repo.glob("vendor/*/*/registration.php"):
        from src.retrieval.path_state import is_inactive_path

        if is_inactive_path(reg):
            continue
        m = pat.search("\n".join(repo.lines(reg) or []))
        if m and m.group(1) not in out:
            out[m.group(1)] = reg.rsplit("/", 1)[0]
    return out


@lru_cache(maxsize=8)
def route_table(repo_key: Tuple[str, ...], area: str = "frontend") -> Dict[str, Dict[str, Any]]:
    """frontName -> {route_id, modules: [module dirs], files: [routes.xml]} from every live routes.xml of the area."""
    repo = _repo_from_key(repo_key)
    dirs = _module_dirs(repo_key)
    table: Dict[str, Dict[str, Any]] = {}
    from src.retrieval.path_state import is_inactive_path

    for f in repo.glob(f"app/code/*/*/etc/{area}/routes.xml") + repo.glob(f"vendor/*/*/etc/{area}/routes.xml"):
        if is_inactive_path(f):
            continue
        try:
            root = ET.fromstring("\n".join(repo.lines(f) or []))
        except ET.ParseError:
            continue
        for route in root.iter("route"):
            front = (route.get("frontName") or route.get("id") or "").lower()
            if not front:
                continue
            entry = table.setdefault(front, {"route_id": route.get("id"), "modules": [], "files": []})
            entry["files"].append(f)
            for mod in route.iter("module"):
                d = dirs.get(mod.get("name") or "")
                if d and d not in entry["modules"]:
                    entry["modules"].append(d)
    return table


def _controller_file(repo: RepoAtCommit, module_dir: str, controller: str, action: str) -> Optional[str]:
    """Controller/<Controller>/<Action>.php. Magento adds "Action" to an action named by a PHP reserved word
    (`new` -> NewAction.php, `list` -> ListAction.php), so that file name is tried too."""
    base = f"{module_dir}/Controller"
    wants = {f"{controller}/{action}.php".lower(), f"{controller}/{action}action.php".lower()}
    for f in repo.glob(f"{base}/*/*.php"):
        if f[len(base) + 1:].lower() in wants:
            return f
    return None


_READS_POST = re.compile(r"getPost(?:Value)?\s*\(|isPost\s*\(")
_REDIRECTS = re.compile(r"TYPE_REDIRECT|resultRedirectFactory|->_redirect\s*\(|getRefererUrl\s*\(")
_BUILDS_PAGE = re.compile(r"TYPE_PAGE|[pP]ageFactory->create\s*\(|loadLayout\s*\(|renderLayout\s*\(|TYPE_LAYOUT")


def post_only_basis(repo: RepoAtCommit, controller_file: str) -> Optional[str]:
    """Why the controller is a form's target, not a page (None = it can be opened as a page):
    it implements HttpPostActionInterface and not the GET one; or (older controllers without the interfaces, seen live:
    wpro's Save.php) it reads POST data, returns redirects and never builds a page."""
    text = "\n".join(repo.lines(controller_file) or [])
    if "HttpGetActionInterface" in text:
        return None
    if "HttpPostActionInterface" in text:
        return "implements HttpPostActionInterface"
    if _READS_POST.search(text) and _REDIRECTS.search(text) and not _BUILDS_PAGE.search(text):
        return "reads POST data and only redirects (no page is built)"
    return None


def post_only(repo: RepoAtCommit, controller_file: str) -> bool:
    return post_only_basis(repo, controller_file) is not None


def classify_url(url: str, base_url: Optional[str], repo: RepoAtCommit, area: str = "frontend") -> Dict[str, Any]:
    """Resolve one candidate URL against the repository's routes and controllers."""
    raw = (url or "").strip()
    out: Dict[str, Any] = {"url": raw}
    parsed = urlparse(raw)
    base_host = urlparse(base_url or "").netloc.lower()
    if parsed.netloc and base_host and parsed.netloc.lower() not in {base_host, f"www.{base_host}", base_host.removeprefix("www.")}:
        out["status"] = "external"
        return out
    path = parsed.path or "/"
    out["path"] = path
    segs = [s for s in path.split("/") if s]
    if not segs:
        out["status"] = "home"
        return out
    if any(s.startswith("{") for s in segs) or "<" in path:
        out["status"] = "placeholder"
        out["note"] = "needs test data (a product / category / order URL) to become a real address"
        return out
    if segs[-1].endswith(".html") or segs[0].endswith(".html"):
        out["status"] = "rewrite_or_cms"
        out["note"] = "catalog / CMS URL rewrite: not a code route, resolved at run time"
        return out
    if repo.repo_dir is None or not repo.head_matches:
        out["status"] = "unchecked"
        out["note"] = "repository mirror not at the snapshot commit"
        return out
    table = route_table(repo_key(repo), area)
    front = segs[0].lower()
    route = table.get(front)
    if route is None:
        out["status"] = "rewrite_or_cms" if len(segs) == 1 else "unknown"
        out["note"] = ("no routes.xml declares this front name: a CMS page or URL rewrite, or a wrong path"
                       if len(segs) == 1 else "no routes.xml declares this front name")
        return out
    controller = segs[1] if len(segs) > 1 else _INDEX
    action = segs[2] if len(segs) > 2 else _INDEX
    for mod in route["modules"]:
        hit = _controller_file(repo, mod, controller, action)
        if hit:
            out.update(status="controller", controller_file=hit, routes_xml=route["files"][0])
            basis = post_only_basis(repo, hit)
            if basis:
                out["post_only"] = True
                out["note"] = f"a form's action, not a page a customer opens ({basis})"
            return out
    out.update(status="front_name", routes_xml=route["files"][0],
               note=f"route `{front}` exists but no Controller/{controller.title()}/{action.title()}.php "
                    f"(or {action.title()}Action.php) was found in its modules")
    return out


# ----------------------------------------------------------------------------------------------------------------------
# the whole brief
# ----------------------------------------------------------------------------------------------------------------------
def _url_list(values: Iterable[str]) -> List[str]:
    seen: List[str] = []
    for v in values:
        v = (v or "").strip()
        if v and v not in seen:
            seen.append(v)
    return seen


_CITE_PARTS = re.compile(r"^(?P<path>.+):(?P<a>\d+)(?:-(?P<b>\d+))?@(?P<commit>[0-9a-f]{7,40})$")
WIDEN_LINES = 3


def _widen_to_values(kept: List[str], values: List[str], repo: RepoAtCommit,
                     ledger: Optional[EvidenceLedger]) -> Tuple[List[str], List[Dict[str, str]]]:
    """Seen live: the researcher cited line 22 for a value on line 23. When a missing value is within WIDEN_LINES lines of
    a cited range in the same file, extend that range to the value's line, if the wider range passes the same checks
    (commit, bounds, read in this run). Returns the new citation list and what was widened."""
    out = list(kept)
    changes: List[Dict[str, str]] = []
    for value in values:
        needle = value.strip('"').strip().lower()
        if not needle or needle.isdigit():
            continue
        for i, c in enumerate(out):
            m = _CITE_PARTS.match(c.strip().strip("[]`"))
            lines = repo.lines(m.group("path")) if m else None
            if not m or lines is None:
                continue
            a, b = int(m.group("a")), int(m.group("b") or m.group("a"))
            near = [n for n in range(max(1, a - WIDEN_LINES), min(len(lines), b + WIDEN_LINES) + 1)
                    if not a <= n <= b and needle in lines[n - 1].lower()]
            if not near:
                continue
            n = min(near, key=lambda x: min(abs(x - a), abs(x - b)))
            new = f"{m.group('path')}:{min(a, n)}-{max(b, n)}@{m.group('commit')}"
            if check_citation(new, repo, ledger)[0] is None:
                changes.append({"from": c, "to": new, "for": value})
                out[i] = new
                break
    return out, changes


def _cite(path: str, a: int, b: int, commit: str) -> str:
    return f"{path}:{a}-{b}@{commit}"


def _lines_holding(lines: List[str], a: int, b: int, needles: List[str]) -> Dict[str, List[int]]:
    """needle -> line numbers in a..b that hold it."""
    return {n: [i for i in range(a, b + 1) if value_in(lines[i - 1], n)] for n in needles}


def _retarget_to_theme(req: Requirement, repo: RepoAtCommit, theme_list: List[str], configured: Optional[str]
                       ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Template citations against the theme fallback. Returns (citations moved to the file the live theme renders,
    values that the file some theme renders does not hold). Seen live (car): mgsblank's subscribe.phtml was cited, but the
    live theme Mgs/unero renders its own copy."""
    from src.qa_gen.agentic.themes import rendered_file, template_id

    moved: List[Dict[str, Any]] = []
    differs: List[Dict[str, Any]] = []
    values = page_values(req)
    for i, c in enumerate(list(req.code)):
        m = _CITE_PARTS.match(c.strip().strip("[]`"))
        tid = template_id(m.group("path"), repo) if m else None
        if not m or tid is None:
            continue
        path, a, b, commit = m.group("path"), int(m.group("a")), int(m.group("b") or m.group("a")), m.group("commit")
        cited_text = "\n".join((repo.lines(path) or [])[a - 1:b])
        held = [(label, n) for label, n in values if value_in(cited_text, n)]  # what this citation backs
        for theme in theme_list:
            live = rendered_file(tid, theme, repo)
            if not live or live == path:
                continue
            live_lines = repo.lines(live) or []
            hits = _lines_holding(live_lines, 1, len(live_lines), [n for _, n in held])
            missing = [label for label, n in held if not hits.get(n)]
            if missing or not held:
                differs.append({"requirement": req.id, "theme": theme, "cited": c, "theme_renders": live,
                                "values_not_there": missing,
                                "note": "no value to compare: cite the file this theme renders" if not held else ""})
                continue
            if configured:  # one live theme: point the citation at the file the site really shows
                rows = sorted({min(v) for v in hits.values()} | {max(v) for v in hits.values()})
                new = _cite(live, rows[0], rows[-1], commit)
                if check_citation(new, repo, None)[0] is None:
                    req.code[i] = new
                    moved.append({"requirement": req.id, "from": c, "to": new, "theme": theme})
    return moved, differs


MAX_CITE_LINES = 40


def _shrink_wide(req: Requirement, repo: RepoAtCommit) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """A citation longer than MAX_CITE_LINES is cut to the lines that hold the requirement's values (one citation per
    group of nearby lines). Seen live: NewAction.php:1-253 cited for one message on line 251. Returns (shrunk, still
    wide: no value inside, so the code cannot tell which lines matter)."""
    shrunk: List[Dict[str, Any]] = []
    wide: List[Dict[str, Any]] = []
    needles = [n for _, n in page_values(req)]
    new_code: List[str] = []
    for c in req.code:
        m = _CITE_PARTS.match(c.strip().strip("[]`"))
        a = int(m.group("a")) if m else 0
        b = int(m.group("b") or a) if m else 0
        lines = repo.lines(m.group("path")) if m else None
        if not m or lines is None or b - a + 1 <= MAX_CITE_LINES:
            new_code.append(c)
            continue
        rows = sorted({r for hits in _lines_holding(lines, a, min(b, len(lines)), needles).values() for r in hits})
        if not rows:
            wide.append({"requirement": req.id, "citation": c, "lines": b - a + 1})
            new_code.append(c)
            continue
        groups: List[List[int]] = [[rows[0]]]
        for r in rows[1:]:
            (groups[-1].append(r) if r - groups[-1][-1] <= 5 else groups.append([r]))
        parts = [_cite(m.group("path"), g[0], g[-1], m.group("commit")) for g in groups]
        new_code += [p for p in parts if p not in new_code]
        shrunk.append({"requirement": req.id, "from": c, "to": parts})
    req.code = new_code
    return shrunk, wide


def _hook_disabled_by_default(h: Dict[str, Any], repo: RepoAtCommit, live_clues: Optional[Dict[str, Any]] = None) -> bool:
    """True when a layout hook is gated by an `ifconfig` setting whose config.xml default is off/unset, or when the live
    page pre-scan explicitly observed the block without that module's markup."""
    if live_clues and h.get("module", "").lower() == "mgs_instantsearch" and live_clues.get("has_instantsearch_markup") is False:
        return True
    ifconfigs = [c for c in (h.get("ifconfig") or []) if c]
    if not ifconfigs:
        return False
    try:
        from src.qa_gen.agentic.explore_checks import _config_defaults, _truthy

        defaults = _config_defaults(repo_key(repo))
    except Exception:
        return False
    for path in ifconfigs:
        entry = defaults.get(path)
        val = entry[0] if isinstance(entry, tuple) else entry
        if val is None or not _truthy(val):
            return True
    return False


def _other_code_on_block(req: Requirement, repo: RepoAtCommit, theme_list: List[str],
                         live_clues: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Hooks of other modules that change the behaviour of a block whose template the requirement cites, when the
    requirement neither cites that module's code nor names the module (its way of saying the hook does not matter)."""
    from src.qa_gen.agentic.layout_blocks import block_hooks, module_dir_of

    cited = [m.group("path") for m in (_CITE_PARTS.match(c) for c in req.code) if m]
    said = " ".join([req.text or "", req.unclear_reason or "", *req.page_should.contain, *req.page_should.do]).lower()
    out: List[Dict[str, Any]] = []
    seen: set = set()
    for path in cited:
        if not path.endswith(".phtml"):
            continue
        for h in block_hooks(repo, path, theme_list):
            if not h["changes_behaviour"] or h["hook"] in seen:
                continue
            if _hook_disabled_by_default(h, repo, live_clues):
                continue
            seen.add(h["hook"])
            folder = module_dir_of(h, repo).rstrip("/") + "/"
            vendor, _, name = h["module"].lower().partition("_")
            named = any(f"{vendor}{sep}{name}" in said for sep in ("_", "\\", "/"))
            if any(c.startswith(folder) for c in cited) or named:
                continue
            out.append({"requirement": req.id, "cited": path, "block": h["block"], "module": h["module"],
                        "hook": h["hook"], "handle": h["handle"], "ifconfig": h["ifconfig"], "what": h["what"]})
    return out


_BEHAVIOUR_VERB = re.compile(r"\b(?:opens?|opening|clos(?:e|es|ing)|toggles?|toggling|expands?|expanding|collapses?|collapsing|slides?)\b", re.I)
_BEHAVIOUR_THING = re.compile(r"\b(?:click|clicks|clicking|press|tap|button|icon|menu|drawer|sidebar|dropdown|tab|accordion|modal|popup|panel|toggle)\b", re.I)
# what shows that cited code is the thing that reacts to the click: a script, or markup that wires one
_HANDLER = re.compile(r"addEventListener|\.on\(|\.click\(|toggleClass|addClass|removeClass|classList|data-mage-init|x-magento-init|data-bind|"
                      r"data-toggle|onclick|\$\(|jQuery|define\(\s*\[|\bclick\s*:", re.I)


# A catalogue row's line (`catalogue.Item.line`) always has this shape: "[TC001] Open the page URL. Pass: The page loads
# successfully." The bracketed id and the "Pass:" clause are the task's own words, not a code-backed claim about this
# particular app - a generic web truth (the page answers 200, the favicon loads, the title tag isn't empty...) that no
# amount of reading the code would make less ambiguous. Downgrading it to `unclear` for want of a code citation, as every
# other requirement is, only turned it into a pointless "needs_clarification" case (run 20261216-112335: 19 of 43 cases,
# nearly half, asked things like "How should favicon loading be verified?" when the task line already answers that).
_CATALOGUE_ROW_WITH_PASS = re.compile(r"^\s*\[(?:TC\d{3}|MAG-[A-Z]+-\d{3})\].*\bPass:\s*\S", re.I | re.S)


def catalogue_row_self_specified(req: Requirement) -> bool:
    """True when the task's own words for this requirement already give an unambiguous pass condition (a universal or
    Magento catalogue row), so a missing code citation should not push it to `unclear`."""
    return req.source == "task" and bool(_CATALOGUE_ROW_WITH_PASS.search(req.task_quote or req.text or ""))


def _url_key(url: str, base: str) -> Optional[Tuple[str, Optional[int], str, str]]:
    try:
        p = urlsplit(urljoin(base, url))
        if not p.hostname:
            return None
        return p.hostname.lower(), p.port, p.path.rstrip("/") or "/", p.query
    except ValueError:
        return None


def _retarget_live_post_form_pages(brief: ContextBrief) -> List[Dict[str, str]]:
    """Keep live-observed POST form actions as submit destinations, not pages for the browser to open directly."""
    clues = (brief.kb or {}).get("live_clues") or {}
    base = brief.url or ""
    if not base:
        return []
    actions = {
        key for form in clues.get("forms") or []
        if isinstance(form, dict) and str(form.get("method") or "get").lower() == "post"
        if (key := _url_key(str(form.get("action") or ""), base))
    }
    if not actions:
        return []
    target = urlsplit(base).path or "/"
    moved: List[Dict[str, str]] = []
    for req in brief.requirements:
        old_pages = list(req.pages)
        req.pages = [target if _url_key(page, base) in actions else page for page in req.pages]
        for old, new in zip(old_pages, req.pages):
            if old != new:
                moved.append({"requirement": req.id, "from": old, "to": new})
    still_used = {_url_key(page, base) for req in brief.requirements for page in req.pages}
    brief.candidate_urls = [url for url in brief.candidate_urls
                            if _url_key(url, base) not in actions or _url_key(url, base) in still_used]
    return moved


def behaviour_handler_missing(req: Requirement, cited: str, files: List[str]) -> bool:
    """A requirement that says a click opens, closes or toggles something, whose cited code is only markup and styles. The
    markup says WHAT is clicked and the styles what it looks like; the script that reacts is what the requirement is about.
    False when a cited file is a script or the cited text wires one."""
    said = " ".join([req.text or "", *((req.page_should.do or []) if req.page_should else [])])
    if not (_BEHAVIOUR_VERB.search(said) and _BEHAVIOUR_THING.search(said)):
        return False
    if any(re.search(r"\.(?:js|ts|jsx|tsx|html)$", f, re.I) for f in files):
        return False
    return not _HANDLER.search(cited)


def validate_brief(brief: ContextBrief, repo: RepoAtCommit, ledger: Optional[EvidenceLedger],
                   require_ledger: bool = True) -> ContextBrief:
    """Apply checks 1-5 in place and fill `validation` and `done_when`. `require_ledger=False` (change mode: citations made
    by code from the diff) checks commit and bounds only."""
    led = ledger if require_ledger else None
    dropped: List[Dict[str, str]] = []
    invented: List[str] = []
    only_tests: List[str] = []
    value_flags: List[Dict[str, Any]] = []
    widened: List[Dict[str, str]] = []
    retargeted: List[Dict[str, Any]] = []
    theme_differs: List[Dict[str, Any]] = []
    shrunk: List[Dict[str, Any]] = []
    wide: List[Dict[str, Any]] = []
    block_hooks_found: List[Dict[str, Any]] = []
    no_handler: List[str] = []
    from src.qa_gen.agentic.themes import candidate_themes

    configured = (brief.kb or {}).get("theme")
    theme_list = candidate_themes(repo, configured) if repo.repo_dir is not None and repo.head_matches else []
    for req in brief.requirements:
        kept: List[str] = []
        texts: List[str] = []
        for c in req.code:
            problem, text = check_citation(c, repo, led)
            if problem:
                dropped.append({"requirement": req.id, "citation": c, "problem": problem})
            elif c not in kept:
                kept.append(c)
                texts.append(text)
        req.code = kept
        if not kept and req.status == "cited" and not catalogue_row_self_specified(req):
            req.status = "unclear"
            req.unclear_reason = req.unclear_reason or "no verified code citation"
        if kept and all(is_test_code(c) for c in kept):
            only_tests.append(req.id)
        if kept and repo.repo_dir is not None and behaviour_handler_missing(
                req, "\n".join(texts), [(parse_citation(c.strip().strip("[]`")).key or "") for c in kept if parse_citation(c.strip().strip("[]`"))]):
            no_handler.append(req.id)
        if brief.mode == "task" and req.source == "task" and not quote_in_task(req.task_quote, brief.task):
            invented.append(req.id)
        if req.changed:  # change mode: the diff's added lines are a source too (the KB may hold the code before the change)
            texts.append("\n".join((req.changed.get("diff") or {}).get("added") or []))
        if kept:
            missing = values_missing_from_code(req, "\n".join(texts))
            if missing:
                code, changes = _widen_to_values(req.code, missing, repo, led)
                if changes:
                    req.code = code
                    texts = [check_citation(c, repo, led)[1] for c in code]
                    if req.changed:
                        texts.append("\n".join((req.changed.get("diff") or {}).get("added") or []))
                    widened += [{"requirement": req.id, **ch} for ch in changes]
                    missing = values_missing_from_code(req, "\n".join(texts))
            if missing:
                value_flags.append({"requirement": req.id, "not_in_cited_code": missing})
            if theme_list:
                moved, differs = _retarget_to_theme(req, repo, theme_list, configured)
                retargeted += moved
                theme_differs += differs
            s_done, s_wide = _shrink_wide(req, repo)
            shrunk += s_done
            wide += s_wide
            if repo.repo_dir is not None and repo.head_matches:
                block_hooks_found += _other_code_on_block(req, repo, theme_list, (brief.kb or {}).get("live_clues"))

    post_form_actions_retargeted = _retarget_live_post_form_pages(brief)
    urls = _url_list([*brief.candidate_urls, *(p for r in brief.requirements for p in r.pages)])
    brief.candidate_urls = urls
    url_checks = [classify_url(u, brief.url, repo) for u in urls]
    bad_urls = [u for u in url_checks if u["status"] in {"unknown", "external", "front_name"}]
    post_only_urls = {u["url"] for u in url_checks if u.get("post_only")}
    post_pages = [{"requirement": r.id, "url": p} for r in brief.requirements for p in r.pages if p.strip() in post_only_urls]

    every_cited_or_unclear = all(r.status in {"cited", "unclear"}
                                 and (r.code or r.status == "unclear" or catalogue_row_self_specified(r))
                                 for r in brief.requirements)
    every_has_page = all(r.pages or r.status == "unclear" for r in brief.requirements)
    brief.done_when = {
        "every_requirement_cited_or_unclear": every_cited_or_unclear,
        "every_requirement_has_a_page_or_is_unclear": every_has_page,
        **({"every_change_leads_to_a_page_or_is_not_ui_testable": brief.done_when.get("every_change_leads_to_a_page_or_is_not_ui_testable")}
           if brief.mode == "change" else {}),
    }
    brief.validation = {
        "citations_checked": sum(len(r.code) for r in brief.requirements) + len(dropped),
        "citations_dropped": dropped,
        "requirements_unclear": [r.id for r in brief.requirements if r.status == "unclear"],
        "quotes_not_in_task": invented,
        "only_test_code_cited": only_tests,
        "values_not_in_cited_code": value_flags,
        "citations_widened": widened,
        "theme": {"configured": configured, "checked": theme_list},
        "citations_moved_to_live_theme": retargeted,
        "values_not_in_theme_template": theme_differs,
        "citations_shrunk": shrunk,
        "citations_too_wide": wide,
        "other_code_on_cited_block": block_hooks_found,
        "behaviour_code_not_cited": no_handler,
        "pages_that_only_accept_post": post_pages,
        "post_form_actions_retargeted": post_form_actions_retargeted,
        "urls": url_checks,
        "urls_needing_attention": [u["url"] for u in bad_urls],
        "repo_at_snapshot_commit": repo.head_matches,
        "test_code_citations": sorted({c for r in brief.requirements for c in r.code if is_test_code(c)}),
        "ok": (not dropped and not invented and not value_flags and not bad_urls and not only_tests and not post_pages
               and not theme_differs and not wide and not block_hooks_found and not no_handler and every_cited_or_unclear),
    }
    return brief


def issues_for_revision(brief: ContextBrief) -> List[str]:
    """Plain-language list of what the researcher must fix in its one revision round (empty = nothing)."""
    v = brief.validation or {}
    out: List[str] = []
    for d in v.get("citations_dropped", []):
        hint = {
            "not_retrieved": "you never read that span in this run: read it with read_source and copy the citation it returns",
            "wiki_not_evidence": "wiki pages are not evidence: read the source file",
            "wrong_commit": "the commit is not the snapshot commit: copy the citation from a tool result",
            "file_not_found": "no such file at this commit",
            "bad_range": "the line range is outside the file",
            "not_a_citation": "not in the form path:a-b@commit",
        }.get(d["problem"], d["problem"])
        out.append(f"{d['requirement']}: citation {d['citation']} removed ({hint}).")
    for rid in v.get("quotes_not_in_task", []):
        out.append(f"{rid}: task_quote is not words of the task. Copy the exact words of the task, or drop the requirement if the task does not ask for it.")
    for rid in v.get("only_test_code_cited", []):
        out.append(f"{rid}: only test code is cited. Cite the code the site runs (template, validation rule via form_rules, controller, config).")
    for f in v.get("values_not_in_cited_code", []):
        out.append(f"{f['requirement']}: page_should mentions {', '.join(f['not_in_cited_code'])} but the cited code does not contain it. "
                   "Cite the line that holds the value, or remove the value. If the task names it and no code the store "
                   "renders (the live theme's copy of the template) holds it, keep it, set the requirement's status to "
                   "unclear and say in unclear_reason which file the store renders and that it lacks the value.")
    for u in v.get("urls", []):
        if u["status"] in {"unknown", "front_name", "external"}:
            out.append(f"URL {u['url']}: {u['status']} ({u.get('note', '')}). Use a URL whose route exists (query_facts 'endpoints', the routes.xml of the module) or drop it.")
    for d in v.get("values_not_in_theme_template", []):
        what = (f"{', '.join(d['values_not_there'])} not in it" if d["values_not_there"] else d.get("note") or "")
        out.append(f"{d['requirement']}: theme {d['theme']} renders {d['theme_renders']}, not the cited file ({what}). "
                   "Read that file and take the values from it; if themes differ, say which theme each value is for.")
    for d in v.get("citations_too_wide", []):
        out.append(f"{d['requirement']}: citation {d['citation']} covers {d['lines']} lines and none holds a value in "
                   f"page_should. Cite only the lines that matter (at most {MAX_CITE_LINES}).")
    for rid in v.get("behaviour_code_not_cited", []):
        out.append(f"{rid}: the requirement says a click opens, closes or toggles something, but the cited code is only markup or styles "
                   "(a CSS file says how it looks, not when it appears). Find and cite the script that reacts to the click (a .js "
                   "file, a data-mage-init / x-magento-init / data-bind line, a click handler that adds or removes a class), "
                   "and name in page_should.do the element that changes. If you cannot find one, set the status to unclear and say so.")
    for h in v.get("other_code_on_cited_block", []):
        when = [f"layout handle {h['handle']}"] + [f"admin setting {c} is on" for c in h["ifconfig"]]
        out.append(f"{h['requirement']}: you cite {h['cited']} (layout block {h['block']}), but module {h['module']} also "
                   f"changes that block at {h['hook']} ({' and '.join(when)}): {h['what']}. The live page may run that code "
                   "instead of, or on top of, what you cite. Read it (its layout, template and JS config, such as minimum "
                   "length or delay) and cite what the store runs. If it does not affect this requirement, say so in the "
                   f"requirement text and name {h['module']}.")
    for p in v.get("pages_that_only_accept_post", []):
        out.append(f"{p['requirement']}: page {p['url']} only accepts POST (it is the form's action). In pages, list where the "
                   "customer sees the form (a form in the header or footer is on every page: use \"/\"); keep the action URL "
                   "in page_should.contain.")
    for rid in v.get("requirements_unclear", []):
        out.append(f"{rid}: no verified code citation. Find and read the code behind it, or keep it unclear with unclear_reason.")
    return out
