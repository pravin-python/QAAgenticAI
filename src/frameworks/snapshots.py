from __future__ import annotations

"""
Snapshot store for official framework documentation.

Every page a research agent reads is fetched through this store, which:
  * only fetches https URLs on the framework's allowlisted hosts (redirects are re-checked),
  * keeps an immutable copy of the extracted text with its URL, fetch time and SHA-256,
  * lets the pack verifier compare a rule's quote against the stored copy instead of the live page.

Fetched pages are untrusted input: they are stored and quoted, never executed or followed as instructions.
"""

import hashlib
import ipaddress
import json
import re
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urldefrag, urljoin, urlparse

from src.frameworks.registry import FrameworkSeed

MAX_BYTES = 2_000_000
MAX_REDIRECTS = 3
USER_AGENT = "QAAgenticAI-framework-research/1.0"

# (final_url, status_code, content_type, body_text)
Fetcher = Callable[[str], Tuple[str, int, str, str]]


@dataclass
class PageSnapshot:
    url: str
    sha256: str
    fetched_at: str
    path: str  # file name inside the pages directory
    title: str
    chars: int
    source_id: str

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


class SnapshotError(Exception):
    pass


class _TextExtractor(HTMLParser):
    _SKIP = {"script", "style", "noscript", "svg", "nav", "footer", "header", "form"}
    _BLOCK = {"p", "div", "section", "article", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "table", "ul", "ol", "dd", "dt"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self.links: List[str] = []
        self.title = ""
        self._skip = 0
        self._in_title = False
        self._pre = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip += 1
            return
        if tag == "title":
            self._in_title = True
        if tag == "pre":
            self._pre += 1
        if tag in self._BLOCK:
            self.parts.append("\n")
        if tag in {"h1", "h2", "h3", "h4"}:
            self.parts.append("#" * int(tag[1]) + " ")
        if tag == "a":
            for k, v in attrs:
                if k == "href" and v:
                    self.links.append(v)

    def handle_endtag(self, tag):
        if tag in self._SKIP:
            self._skip = max(0, self._skip - 1)
            return
        if tag == "title":
            self._in_title = False
        if tag == "pre":
            self._pre = max(0, self._pre - 1)
        if tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        if self._skip:
            return
        self.parts.append(data if self._pre else re.sub(r"[ \t\r\f\v]+", " ", data))


def html_to_text(html: str) -> Tuple[str, str, List[str]]:
    """Returns (text, title, raw_links)."""
    parser = _TextExtractor()
    parser.feed(html)
    text = "".join(parser.parts)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text, " ".join(parser.title.split()), parser.links


_TYPO = {
    0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"', 0x2013: "-", 0x2014: "-", 0x00A0: " ", 0x200B: None, 0x2011: "-",
}


def normalize_for_match(text: str) -> str:
    """Whitespace- and case-insensitive form used when checking that a quote appears in a page."""
    text = (text or "").translate(_TYPO)
    return re.sub(r"\s+", " ", text).strip().lower()


def _host_allowed(host: str, domains: List[str]) -> bool:
    host = (host or "").lower().strip(".")
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return False  # raw IPs are never official documentation hosts
    except ValueError:
        pass
    if host in {"localhost"} or host.endswith((".local", ".internal", ".localhost")):
        return False
    return any(host == d or host.endswith("." + d) for d in (x.lower() for x in domains))


def make_default_fetcher(allowed: Callable[[str], bool]) -> Fetcher:
    """HTTP fetcher that checks every redirect hop against the allowlist and retries transient 429/5xx errors."""

    def fetch(url: str) -> Tuple[str, int, str, str]:
        import httpx

        current = url
        for _ in range(MAX_REDIRECTS + 1):
            if not allowed(current):
                raise SnapshotError(f"URL is not on the allowlist: {current}")
            resp = None
            last_exc: Optional[Exception] = None
            for attempt in range(3):
                try:
                    with httpx.Client(follow_redirects=False, timeout=25.0, headers={"User-Agent": USER_AGENT}) as client:
                        resp = client.get(current)
                    if resp.status_code in (429, 502, 503, 504) and attempt < 2:
                        time.sleep(1.2 * (attempt + 1))
                        continue
                    break
                except Exception as exc:
                    last_exc = exc
                    if attempt < 2:
                        time.sleep(1.0 * (attempt + 1))
                        continue
                    raise
            if resp is None:
                raise SnapshotError(f"fetch failed for {current}: {last_exc}")
            if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                current = urljoin(current, resp.headers["location"])
                continue
            body = resp.content[:MAX_BYTES].decode(resp.encoding or "utf-8", errors="replace")
            return current, resp.status_code, resp.headers.get("content-type", ""), body
        raise SnapshotError("too many redirects")

    return fetch


class SnapshotStore:
    def __init__(self, pages_dir: Path, seed: FrameworkSeed, fetcher: Optional[Fetcher] = None) -> None:
        self.pages_dir = Path(pages_dir)
        self.seed = seed
        self.fetcher: Fetcher = fetcher or make_default_fetcher(self.allowed)
        self.index_file = self.pages_dir / "index.jsonl"
        self._io_lock = threading.Lock()
        self._url_locks: Dict[str, threading.Lock] = {}
        self._links_cache: Dict[str, List[str]] = {}

    def _lock_for_url(self, url: str) -> threading.Lock:
        with self._io_lock:
            lock = self._url_locks.get(url)
            if lock is None:
                lock = threading.Lock()
                self._url_locks[url] = lock
            return lock

    # -- policy -----------------------------------------------------------------
    def allowed(self, url: str) -> bool:
        try:
            p = urlparse(url)
        except Exception:
            return False
        host = (p.hostname or "").lower()
        if p.scheme != "https":
            return False
        prefixes = {h.lower(): ps for h, ps in self.seed.allow_paths.items()}.get(host)
        if prefixes is not None:  # a shared host: only listed path prefixes (case-insensitive) count as official
            path = (p.path or "/").lower()
            return any(path.startswith(pre.lower()) for pre in prefixes)
        return _host_allowed(host, self.seed.allow_domains)

    # -- index ------------------------------------------------------------------
    def snapshots(self) -> List[PageSnapshot]:
        with self._io_lock:
            if not self.index_file.exists():
                return []
            raw_lines = self.index_file.read_text(encoding="utf-8").splitlines()
        out: Dict[str, PageSnapshot] = {}
        for line in raw_lines:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                out[rec["url"]] = PageSnapshot(**rec)
            except Exception:
                continue
        return list(out.values())

    def find(self, url: str) -> Optional[PageSnapshot]:
        url = urldefrag(url)[0]
        for s in self.snapshots():
            if s.url == url:
                return s
        return None

    def text_of(self, url: str) -> Optional[str]:
        snap = self.find(url)
        if snap is None:
            return None
        f = self.pages_dir / snap.path
        return f.read_text(encoding="utf-8") if f.exists() else None

    # -- fetch ------------------------------------------------------------------
    def fetch(self, url: str, refresh: bool = False) -> Tuple[PageSnapshot, List[str]]:
        """Thread-safe fetch (or reuse) of a page. Parallel researchers share per-URL deduplication & link cache."""
        url = urldefrag(url)[0]
        if not self.allowed(url):
            raise SnapshotError(f"URL is not on the allowlist for {self.seed.framework}: {url}")

        url_lock = self._lock_for_url(url)
        with url_lock:
            existing = None if refresh else self.find(url)
            if existing is not None:
                return existing, list(self._links_cache.get(url, []))

            final_url, status, ctype, body = self.fetcher(url)
            final_url = urldefrag(final_url)[0]
            if not self.allowed(final_url):
                raise SnapshotError(f"redirected outside the allowlist: {final_url}")
            if status >= 400:
                raise SnapshotError(f"HTTP {status} for {url}")
            ctype_l = (ctype or "").lower()
            if ctype_l and not any(t in ctype_l for t in ("html", "text", "markdown", "xml", "json")):
                raise SnapshotError(f"unsupported content type {ctype!r} for {url}")

            if "html" in ctype_l or body.lstrip().lower().startswith(("<!doctype", "<html")):
                text, title, raw_links = html_to_text(body)
            else:
                text, title, raw_links = body.strip(), "", []
            if not text.strip():
                raise SnapshotError(f"page has no readable text: {url}")

            links: List[str] = []
            for href in raw_links:
                absolute = urldefrag(urljoin(final_url, href))[0]
                if self.allowed(absolute) and absolute not in links:
                    links.append(absolute)

            sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
            file_name = f"{hashlib.sha256(url.encode()).hexdigest()[:12]}.txt"
            snap = PageSnapshot(
                url=url,
                sha256=sha,
                fetched_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                path=file_name,
                title=title or url,
                chars=len(text),
                source_id=f"src_fw_{hashlib.sha256(url.encode()).hexdigest()[:12]}",
            )
            with self._io_lock:
                self.pages_dir.mkdir(parents=True, exist_ok=True)
                (self.pages_dir / file_name).write_text(text, encoding="utf-8")
                with self.index_file.open("a", encoding="utf-8") as fh:
                    fh.write(snap.to_json() + "\n")
                self._links_cache[url] = links[:60]
            return snap, links[:60]

    # -- verification helper ------------------------------------------------------
    def contains_quote(self, url: str, quote: str) -> bool:
        text = self.text_of(url)
        if text is None or not quote or not quote.strip():
            return False
        return normalize_for_match(quote) in normalize_for_match(text)


_URL = re.compile(r"https://[^\s)\]>\"'`]+")


def urls_in(text: str) -> List[str]:
    seen: List[str] = []
    for m in _URL.finditer(text or ""):
        u = urldefrag(m.group(0).rstrip(".,;"))[0]
        if u not in seen:
            seen.append(u)
    return seen
