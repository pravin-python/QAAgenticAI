"""A tiny local site for the executor's end-to-end test (127.0.0.1, a thread of the test, no network).

Pages: `/` (header icon that reveals the search form, two ambiguous links, a destructive button, links), `/search?q=`
(validation message under 3 characters, results filtered by keyword, empty state, a DELIBERATE BUG: the count label is one too
high), `/item/alpha` (detail page), `/login` (POST: the fake user and password given to `serve`, sets a session cookie),
`/account` (shows the user name only with the cookie), `/boom` (HTTP 500), `/flaky` (the first request of a server run shows an
error, the later ones the page: a deterministic flaky test).

The password never appears in any response and is never logged."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

CATALOG = ["Alpha", "Alpine", "Alpha Two", "Beta", "Gamma"]
USER = "tester"
SESSION = "sess-4f9a1c"  # the cookie value (not the password)

HEAD = "<!doctype html><html lang=en><head><meta charset=utf-8><title>{title}</title></head><body>"
HEADER = ("<header><a href='/' id='home'>Home</a> "
          "<button id='search-toggle' type='button' aria-label='Open search'>&#128269;</button>"
          "<form id='search-form' method='get' action='/search' hidden>"
          "<label for='q'>Search</label><input id='q' name='q' type='text'>"
          "<button type='submit'>Search</button></form></header>"
          "<script>document.getElementById('search-toggle').addEventListener('click',function(){"
          "document.getElementById('search-form').hidden=false;document.getElementById('q').focus();});</script>")
FOOT = "</body></html>"


class _Handler(BaseHTTPRequestHandler):
    server_version = "testgen-site"

    def log_message(self, *a) -> None:  # silence
        pass

    def _send(self, body: str, status: int = 200, headers: Optional[Dict[str, str]] = None) -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _signed_in(self) -> bool:
        return f"session={SESSION}" in (self.headers.get("Cookie") or "")

    def do_GET(self) -> None:  # noqa: N802
        u = urlsplit(self.path)
        q = parse_qs(u.query)
        page = lambda title, body: self._send(HEAD.format(title=title) + HEADER + body + FOOT)  # noqa: E731
        if u.path == "/":
            page("Home", "<main><h1 id='title'>Fixture shop</h1>"
                         "<a class='dup' href='/search?q=alp'>Offers</a> <a class='dup' href='/search?q=bet'>Deals</a> "
                         "<a id='to-login' href='/login'>Sign in</a> <a id='to-account' href='/account'>Account</a>"
                         "<button id='delete-account' type='button'>Delete account</button></main>")
        elif u.path == "/search":
            term = (q.get("q") or [""])[0].strip()
            if "q" in q and len(term) < 3:
                page("Search", "<main><p id='msg' class='error' role='alert'>Minimum length is 3</p></main>")
                return
            hits = [n for n in CATALOG if term.lower() in n.lower()]
            if not hits:
                page("Search", "<main><p id='empty'>No results found</p></main>")
                return
            items = "".join(f"<li><a href='/item/{n.lower().split()[0]}'>{n}</a></li>" for n in hits)
            # DELIBERATE BUG: the count label says one more than the list holds
            page("Search", f"<main><p id='count'>{len(hits) + 1} results</p><ul id='results'>{items}</ul></main>")
        elif u.path == "/item/alpha":
            page("Alpha", "<main><h1 id='item-title'>Alpha</h1><p>Details of Alpha.</p></main>")
        elif u.path == "/login":
            page("Sign in", "<main><form id='login-form' method='post' action='/login'>"
                            "<label for='user'>User</label><input id='user' name='user' type='text' autocomplete='off'>"
                            "<label for='password'>Password</label><input id='password' name='password' type='password'>"
                            "<button type='submit'>Sign in</button></form></main>")
        elif u.path == "/account":
            who = f"Signed in as {USER}" if self._signed_in() else "Please sign in"
            page("Account", f"<main><h1>Account</h1><p id='whoami'>{who}</p></main>")
        elif u.path == "/boom":
            self._send(HEAD.format(title="Error") + "<h1>Server error</h1>" + FOOT, 500)
        elif u.path == "/flaky":
            with self.server.lock:  # type: ignore[attr-defined]
                self.server.hits["flaky"] = self.server.hits.get("flaky", 0) + 1  # type: ignore[attr-defined]
                n = self.server.hits["flaky"]  # type: ignore[attr-defined]
            page("Flaky", "<main><p id='flaky-error'>Temporary error</p></main>" if n == 1 else "<main><p id='flaky-ok'>All good</p></main>")
        else:
            self._send(HEAD.format(title="Not found") + "<h1>Not found</h1>" + FOOT, 404)

    def do_POST(self) -> None:  # noqa: N802
        if urlsplit(self.path).path != "/login":
            self._send("not found", 404)
            return
        form = parse_qs(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8", "replace"))
        ok = (form.get("user") or [""])[0] == USER and (form.get("password") or [""])[0] == self.server.password  # type: ignore[attr-defined]
        if ok:
            self.send_response(302)
            self.send_header("Location", "/account")
            self.send_header("Set-Cookie", f"session={SESSION}; Path=/; HttpOnly")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._send(HEAD.format(title="Sign in") + HEADER + "<main><p id='login-error' role='alert'>Invalid credentials</p></main>" + FOOT)


class Site(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, password: str) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.password = password
        self.hits: Dict[str, int] = {}
        self.lock = threading.Lock()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def reset(self) -> None:
        with self.lock:
            self.hits.clear()


def serve(password: str) -> Tuple[Site, threading.Thread]:
    site = Site(password)
    t = threading.Thread(target=site.serve_forever, daemon=True)
    t.start()
    return site, t


if __name__ == "__main__":  # manual look: python tests/fixtures/testgen_site/server.py
    s, _ = serve("not-a-real-password")
    print(s.url)
    threading.Event().wait()
