"""A Playwright MCP browser per checklist section, and the tool calls made through it."""

import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

logger = logging.getLogger(__name__)

TOOL_TIMEOUT = 90  # seconds before a browser tool call is treated as failed
# desktop-only testing: fixed desktop viewport, and the model can't resize to a mobile width
DESKTOP_VIEWPORT = "1920x1080"
BLOCKED_TOOLS = {}
# What Playwright MCP's --browser takes, and the name a person reads. "chromium" is Chrome for
# Testing, the others the installed browser of that name (`make browsers`).
BROWSERS = {
    "chrome": "Chrome",
    "msedge": "Edge",
    "firefox": "Firefox",
    "webkit": "WebKit (Safari)",
    "chromium": "Chromium",
}
DEFAULT_BROWSERS = ("chrome", "msedge", "firefox", "webkit")
# what a browser that is not installed says when Playwright launches it
_NOT_INSTALLED = (
    "is not installed",
    "executable doesn't exist",
    "is not found at",
    "please run the following command",
    "playwright install",
    "install-browser",
)


class BrowserMissing(Exception):
    """The browser a run asked for is not installed on this machine."""


def browser_label(name: str) -> str:
    return BROWSERS.get(name, name)


def clean_browsers(names, default=DEFAULT_BROWSERS) -> list[str]:
    """The known browser names in `names`, in order and once each; `default` when none is left."""
    out = []
    for name in names or ():
        name = str(name).strip().lower()
        if name in BROWSERS and name not in out:
            out.append(name)
    return out or list(default)

# A browser tool returns as soon as its action is dispatched, which is before the page has
# re-rendered or its lazy images have painted. Reading the page at that moment gives a screenshot
# full of grey placeholders and, worse, a page fingerprint of the *old* page, which makes an action
# that did work look like it changed nothing. So wait for the requests the action started, then for
# the DOM to go quiet, then for the images the shot will actually show. All are capped: a page that
# mutates forever (a JS clock, an autoplaying carousel), polls forever, or an image that never
# loads must not hold up the run.
SETTLE_QUIET_MS = 150  # no DOM mutations for this long means the page has finished reacting
# a request in flight is a quiet DOM too, so the cap has to cover a server round trip as well;
# only a page that really is still working ever reaches it
SETTLE_CAP_MS = 5000
IMAGE_CAP_MS = 3000
# The state is read in the same call as the wait: a round trip to the browser costs far more than
# the wait itself, and this way the state and the screenshot that follows are of the same page.
_SETTLE_JS = """async () => {
  if (document.body) {
    // Count requests in flight. Waiting on the server mutates nothing, so a DOM that has gone
    // quiet mid-request looks exactly like a finished page: that is how run 86 read a cart total
    // that had not been re-rendered yet and reported the old price as a bug. The counter is
    // installed on first use and lives until the next navigation, so an action on an already
    // loaded page is covered; the request a page makes while loading is not, which is fine
    // because navigating is waited for in its own right.
    if (!window.__qaNet) {
      const net = window.__qaNet = {n: 0};
      const done = () => { if (net.n > 0) net.n--; };
      const fetch_ = window.fetch;
      if (fetch_) {
        window.fetch = function (...a) { net.n++; return fetch_.apply(this, a).finally(done); };
      }
      const send_ = XMLHttpRequest.prototype.send;
      XMLHttpRequest.prototype.send = function (...a) {
        net.n++;
        this.addEventListener('loadend', done);
        return send_.apply(this, a);
      };
    }
    const started = Date.now();
    let last = Date.now();
    const seen = new MutationObserver(() => { last = Date.now(); });
    seen.observe(document.body, {subtree: true, childList: true, characterData: true, attributes: true});
    // a pending request, or anything the page marks as busy, keeps the page unsettled; the re-render
    // it causes then has to go quiet for __QUIET__ of its own before the page counts as finished
    const busy = () => window.__qaNet.n > 0 || document.querySelector('[aria-busy="true"]') !== null;
    while (Date.now() - started < __CAP__) {
      if (busy()) last = Date.now();
      else if (Date.now() - last >= __QUIET__) break;
      await new Promise(done => setTimeout(done, 25));
    }
    seen.disconnect();
    // images below the fold are left alone, so lazy loading isn't forced for a viewport-only shot
    const onscreen = [...document.images].filter(img => {
      const r = img.getBoundingClientRect();
      return r.bottom > 0 && r.top < innerHeight && r.right > 0 && r.left < innerWidth;
    });
    await Promise.race([
      Promise.all(onscreen.map(img => img.decode().catch(() => {}))),
      new Promise(done => setTimeout(done, __IMAGES__)),
    ]);
    // let the decoded images make it into a painted frame
    await new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)));
  }
  return (__STATE__)();
}"""


def settle_js(state_js: str) -> str:
    return (
        _SETTLE_JS.replace("__QUIET__", str(SETTLE_QUIET_MS))
        .replace("__CAP__", str(SETTLE_CAP_MS))
        .replace("__IMAGES__", str(IMAGE_CAP_MS))
        .replace("__STATE__", state_js)
    )


def prefix(tag: str) -> str:
    # parallel sections log to the same place, so each line says which one it came from
    return f"[{tag}] " if tag else ""


def playwright_server(
    command: list[str], output_dir: Path, cwd: Path, headless: bool, browser_name: str = "chrome"
) -> StdioServerParameters:
    # no automatic snapshots: the model calls browser_snapshot when it needs to see the page
    # --isolated keeps the profile in memory, so every run starts with no logins or cookies
    # --output-dir keeps automatically named files (console logs, unnamed screenshots) in the run's folder
    return StdioServerParameters(
        command=command[0],
        args=[
            *command[1:],
            "--browser", browser_name,
            "--isolated",
            "--snapshot-mode", "none",
            "--codegen", "none",
            "--console-level", "error",
            "--viewport-size", DESKTOP_VIEWPORT,
            "--output-dir", str(output_dir),
            *(["--headless"] if headless else []),
        ],
        # explicit file names are resolved against the server's working directory
        cwd=str(cwd),
    )


@asynccontextmanager
async def browser(command: list[str], output_dir: Path, cwd: Path, headless: bool, browser_name: str = "chrome"):
    """A fresh Playwright browser and its tool list; each parallel section gets its own.
    Raises BrowserMissing when `browser_name` is not installed."""
    cwd.mkdir(parents=True, exist_ok=True)
    server = playwright_server(command, output_dir, cwd, headless, browser_name)
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            # the browser starts on the first tool call: open a blank page now, so a browser that is
            # not installed fails here once, instead of on every step the model tries
            probe = await call_tool(session, "browser_navigate", {"url": "about:blank"}, browser_name)
            if probe is not None and probe.is_error:
                text = "\n".join(c.text for c in probe.content if hasattr(c, "text"))
                if any(marker in text.lower() for marker in _NOT_INSTALLED):
                    # the answer is a "### Error" heading, then the error itself
                    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")]
                    first = (lines[0] if lines else text.strip()).removeprefix("Error: ")
                    raise BrowserMissing(
                        f"{browser_label(browser_name)} is not installed on this machine "
                        f"(run `make browsers`): {first[:300]}"
                    )
            tools = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description or "",
                        "parameters": t.input_schema,
                    },
                }
                for t in (await session.list_tools()).tools
                if t.name not in BLOCKED_TOOLS
            ]
            yield session, tools


def redirect_filename(args: dict, files_dir: Path, base_dir: Path) -> dict:
    """Files the model names itself would land in the server's working directory, so they go in files/."""
    if not args.get("filename"):
        return args
    files_dir.mkdir(parents=True, exist_ok=True)
    return {**args, "filename": str((files_dir / Path(args["filename"]).name).relative_to(base_dir))}


def drop_snapshot_depth(name: str, args: dict, tag: str = "") -> dict:
    """`browser_snapshot`'s `depth` cuts the accessibility tree short instead of failing, and a
    model cannot tell the result apart from an empty page: on a blog listing, depth 5 dropped every
    post and left only the hero and the footer, so the page was reported as having no posts. The
    model reaches for it to keep the output small, which `clip` already takes care of."""
    if name != "browser_snapshot" or "depth" not in args:
        return args
    logger.info("%s   (ignoring depth=%s: a shallow snapshot hides page content)", prefix(tag), args["depth"])
    return {k: v for k, v in args.items() if k != "depth"}


async def call_tool(session: ClientSession, name: str, args: dict, tag: str = ""):
    """Returns None if the tool times out or fails, so a hung page can't block the run."""
    try:
        return await session.call_tool(name, args, read_timeout_seconds=TOOL_TIMEOUT)
    except Exception as e:  # noqa: BLE001
        logger.info("%s   (%s failed: %s)", prefix(tag), name, e or type(e).__name__)
        return None


async def settle(session: ClientSession, state_js: str, tag: str = "") -> str | None:
    """Wait for the page to finish reacting to the last action, then read `state_js` from it.
    Call before screenshotting, so neither the state nor the shot is of the previous render.
    Returns None if the page could not be read."""
    result = await call_tool(session, "browser_evaluate", {"function": settle_js(state_js)}, tag)
    if result is None or result.is_error:
        return None
    return "\n".join(c.text for c in result.content if hasattr(c, "text"))


# Every URL the page links to, and the navigation target put through the same normalisation, so
# the two can be compared without reimplementing URL parsing on the Python side.
_LINK_CHECK_JS = """() => {
  const norm = u => {
    try { const x = new URL(u, location.href); x.hash = ''; return x.href.replace(/\\/+$/, ''); }
    catch (e) { return ''; }
  };
  return JSON.stringify({
    target: norm(__URL__),
    links: [...new Set([...document.querySelectorAll('a[href]')].map(a => norm(a.href)).filter(Boolean))],
  });
}"""


async def link_check(
    session: ClientSession, url: str, tag: str = ""
) -> tuple[str, list[str]] | None:
    """`url` and the current page's links, all normalised the same way.
    Returns None if the page could not be read."""
    js = _LINK_CHECK_JS.replace("__URL__", json.dumps(url))
    result = await call_tool(session, "browser_evaluate", {"function": js}, tag)
    if result is None or result.is_error:
        return None
    text = "\n".join(c.text for c in result.content if hasattr(c, "text"))
    try:
        # the answer is a "### Result" line and then the returned value, itself JSON
        data = json.loads(json.loads(text.split("\n", 1)[1]))
        return data["target"], data["links"]
    except (IndexError, KeyError, ValueError):
        return None


async def screenshot(session: ClientSession, path: Path, base_dir: Path, tag: str = ""):
    filename = str(path.relative_to(base_dir))
    result = await call_tool(session, "browser_take_screenshot", {"filename": filename}, tag)
    if result is None or result.is_error:
        logger.info("%s   (screenshot failed: %s)", prefix(tag), filename)
