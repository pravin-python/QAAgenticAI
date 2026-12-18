"""The browser agent: tests a site (optionally against a reference site) and writes a TestReport.

Without a checklist the model does the task in one conversation. With one, every checklist section
gets a fresh conversation and its own browser, several at a time, and only each section's written
findings are carried on to the report. With a reference site an automatic pixel diff of the two
pages runs too, and the model confirms each changed region in the browser.

Every section (or page, or the task) is tested in each of the run's browsers: the primary browser
first, which settles how each check is verified, then the others at once, held to those steps. The
report writes each issue once with the browsers it was seen in, and a cross-browser pixel diff
measures where the page's layout differs from the primary browser.

The engine never imports Django: the caller hands in the model client and callbacks for events,
model-call logging, cancellation and the budget (SiteCheck).
"""

import asyncio
import json
import logging
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from urllib.parse import urlparse

from mcp import ClientSession

from .browser import (
    DEFAULT_BROWSERS,
    DESKTOP_VIEWPORT,
    TOOL_TIMEOUT,
    browser,
    browser_label,
    call_tool,
    drop_snapshot_depth,
    link_check,
    prefix,
    redirect_filename,
    screenshot,
    settle,
)
from .checklists import load_checklist, section_title
from .dom_facts import compare, elements_js, parse_elements
from .report import TestReport, build_report_robust, stamp_browsers, to_markdown
from .visual_diff import describe_shift, diff_pages, preview_url, qualify_spacing

logger = logging.getLogger(__name__)

MAX_STEPS = 1000000
MAX_PLAN_STEPS = 25  # for the planning pass that lists the pages a task covers
MAX_TARGETS = 12  # most same-kind pages one task is fanned out over
MAX_TOOL_OUTPUT = 60000  # cap for a single fresh tool result
STALE_PREVIEW = 500  # chars kept from older tool results (action, URL, title)
MAX_LOOP_SIZE = 8  # longest block of calls checked for back-to-back repetition
LOOP_REPEATS = 3  # times a block must repeat, with no page change, before the model is warned
LOOP_EXTRA_CYCLES = 2  # further repeats after the warning before the loop is wrapped up
STALL_LIMIT = 3  # failed or no-effect actions in a row before a snapshot is taken for the model
MAX_IMAGES = 4  # screenshot messages kept in context, so the model can compare recent views
OVERLAY_STEPS = 15  # steps allowed to clear cookie banners before a visual diff screenshot
FULL_PAGE_TRIES = 2  # a full-page screenshot that fails is prepared and taken once more
MAX_DIFF_REGIONS = 8  # most-changed page regions the model is shown from the visual diff
MODEL_TIMEOUT = 180  # seconds before a model request is abandoned and retried
MODEL_RETRIES = 3
# seconds one model request (with all its retries) may take before the section stops waiting and
# keeps the findings it has; a hung request otherwise blocks its section for timeout x retries
MODEL_DEADLINE = 360
REPORT_TIMEOUT = 240  # seconds one request for the report may take (it writes far more than a step)
REPORT_DEADLINE = 900  # seconds the whole report may take before sections fall back to their findings
SLOW_MODEL_NOTICE = 30  # seconds between "still waiting for model" notices
CANCEL_POLL = 2  # seconds between cancel checks while a model request is running
DEFAULT_WORKERS = 3  # checklist sections tested at the same time, each in its own browser
# tools that only read the page or end the session, so there is nothing new to capture
NO_SCREENSHOT = {
    "browser_snapshot",
    "browser_take_screenshot",
    "browser_console_messages",
    "browser_network_requests",
    "browser_network_request",
    "browser_find",
    "browser_close",
}
# browser_evaluate can change the page, so it still gets a screenshot, but the probes that only
# read it (is the video playing, where is this element) never do. Counting their unchanged page as
# a stalled action penalises the one reliable way to verify anything that moves or changes.
READ_ONLY_ACTIONS = {"browser_evaluate"}

BASE_PROMPT = (
    "You control a browser using the provided tools. "
    f"Test the desktop site only, at a {DESKTOP_VIEWPORT} viewport. Do not test "
    "mobile or tablet layouts, responsive breakpoints, or mobile-only menus. "
    "Work step by step. Actions do not return the page, so call browser_snapshot "
    "whenever you need to see it; it gives the page structure, text and element refs. "
    "When you need to check how the page looks (layout, alignment, overlapping "
    "elements, broken or missing images, styling, colors, banners, sliders) or the "
    'snapshot is unclear, call browser_take_screenshot with type "jpeg" and you '
    "will be shown the image. Old tool results get trimmed, so note important "
    "findings in your replies as you go. "
    "If you cannot find an element or feature after 3 tries (a try is one snapshot, "
    "browser_find search, or scroll and screenshot), mark it as missing and move on. "
    "Do not search for it again. "
    "Target elements by the ref from your latest browser_snapshot; do not invent CSS selectors. "
    "After an action, take a snapshot or screenshot to confirm what it did before moving on. "
    "To open a link, click it. Never build a URL out of a link's text or a page's name and "
    "browser_navigate to that: the 404 you get is your guess, not a broken link. Only "
    "browser_navigate to a URL you have actually read on the site. "
)

# a visual pass is part of every run, whatever the task or checklist asks for; screenshots saved
# after each action are evidence only, the model sees an image only when it asks for one
VISUAL_CHECKS = (
    "broken or missing images, overlapping or clipped elements, content outside its container, "
    "misaligned elements or uneven spacing, unreadable text or poor contrast, inconsistent fonts, "
    "colors or button styles, unexpected horizontal scrolling, and blank or broken sections"
)
VISUAL_TASK_RULES = (
    "Visual testing is required in every run, whatever the task says. Before you finish, go "
    "through every page you tested from top to bottom: scroll one screen at a time and call "
    'browser_take_screenshot with type "jpeg" for each screen, then look at the image. Check for '
    f"{VISUAL_CHECKS}. Report every visual problem as its own finding with its location and "
    "severity, and include the visual check of each page in your findings even when nothing is "
    "wrong. "
)
VISUAL_SECTION_RULES = (
    "Visual testing is required in every section, whatever the checklist says. Before you "
    "finish, look at the parts of the page this section covers: scroll to each one and call "
    'browser_take_screenshot with type "jpeg", then look at the image. Check for '
    f"{VISUAL_CHECKS}. Report every visual problem as its own finding with its location and "
    "severity, and include a visual check item in your findings even when nothing is wrong. "
)
# what the user says about how the site is meant to work overrides the model's idea of a typical
# site: without it, "price is for logged-in users only" tested as a guest came back as a missing price
TASK_FACTS_RULES = (
    "What the task or checklist says about how the site is meant to behave (for example that a "
    "feature, price or button is only shown to logged-in users, or that something is disabled or "
    "hidden on purpose) is the expected behavior. When the site behaves that way, it is working as "
    "expected: do not report it as a bug, missing or broken. "
)
# menus keep their deeper levels in hidden flyouts: asked for "all categories, three levels deep",
# the model read two fixed class names, stopped there and called the list complete, and asked to
# confirm named categories it looked only at category pages and reported linked ones as missing
COMPLETENESS_RULES = (
    "When the task asks for all items of a menu, list or tree (all categories, every link, all "
    "levels), read the structure from the DOM with browser_evaluate: walk each item's child "
    "elements until there are none, instead of picking one class name per level, and include "
    "hidden flyout, dropdown and hover menus, which are in the DOM even when not shown. Report the "
    "total number of items and the deepest level found. A depth or count the task gives is a hint "
    "about scope, not a place to stop: if the page goes deeper, include the deeper levels and "
    "note that it differs from what the task said. Before you report a named item as missing, "
    "search the whole page DOM for its text and links, hidden menus included; an item linked from "
    "the site's navigation is present even when its parent page does not list it. "
)

# A task like "check every video detail page" is one task but many pages, and testing them in a
# single conversation makes the first page the only one that is really tested: it gets the whole
# step budget, and the later pages inherit its conclusions through context instead of being
# measured. The planning pass below finds those pages so each can get its own conversation.
PLAN_PROMPT = (
    "Plan this task before testing anything: {task}\n\n"
    "A task often covers several pages of the same kind - every product page, every blog post, "
    "every video detail page. Those get split up and tested separately, so decide now whether "
    "this task is one of them.\n\n"
    "Splitting is only allowed when every page can be tested ON ITS OWN: in any order, at the "
    "same time as the others, in a fresh browser that remembers nothing the other pages did. "
    "Check the task against that before you list anything. It is NOT allowed when the task:\n"
    "- lays out steps to follow in order, or says to do one thing after another;\n"
    "- carries something from one step into the next - a product or item you picked, a "
    "logged-in session, a cart, a form part-way through;\n"
    "- compares one page against itself in two states, such as before and after login.\n"
    "Any of those means the whole task has to run as one session, so return no targets at all. "
    "A task that merely visits many pages in order to get its job done is still one session.\n\n"
    "If splitting IS allowed, open {url}, look at the page, and collect the URL of every page "
    "the task asks you to test. Read those URLs from the page's links; never build one out of a "
    "link's text. Do not test anything and do not report any findings yet.\n\n"
    "Then reply with JSON only, no markdown and no extra text:\n"
    '{{"independent": true|false, "why": "...", "kind": "...", '
    '"targets": [{{"url": "...", "title": "..."}}]}}\n\n'
    '"independent" is your answer to the test above, and "why" is one short sentence saying '
    'which part of the task decided it. Set "independent" to false with an empty "targets" list '
    "whenever the task has to run as one session. "
    '"kind" is a short name for the page type, such as "Video detail page"; leave it "" when '
    "there is nothing to split."
)

# what went wrong in run 64: a play button still sitting on a thumbnail was read off a screenshot
# as "the video plays", because a still frame cannot show the difference; and in run 86: a cart
# total read while its update was still in flight was reported as a pricing bug
MEASURE_RULES = (
    "A screenshot is one still frame, so it cannot show anything that moves or changes over time. "
    "Never judge playback, animation, loading, a timer or an action's effect from a screenshot, "
    "or from an element merely being present: measure it with browser_evaluate, reading the live "
    "DOM twice a few hundred ms apart when you need to show that something is progressing. A play "
    "button still sitting on a thumbnail is proof the video did not start. "
    "Anything the server recalculates - a cart total, a price, a quantity, a count, a stock figure "
    "- lands some time after the click that caused it, and the parts of the page showing it do not "
    "all update together. Never report two such values disagreeing, or one of them looking stale, "
    "from a single reading: read them again with browser_evaluate once the page has stopped "
    "changing, and only call it a bug if they still disagree then. "
)

METHOD_HEADING = "## Verification method"

FIRST_TARGET_RULES = (
    "This is the first page of this kind, so work out here how the task is verified. End your "
    f'reply with a section headed "{METHOD_HEADING}" listing the exact steps that proved each '
    "thing: the tool calls in order, and the exact JavaScript of every browser_evaluate. The "
    "other pages of this kind are tested with these same steps, so write them to be followed "
    "exactly. "
)

LATER_TARGET_RULES = (
    "Pages of this kind have already been tested, and the steps that worked are below. Test this "
    "page from scratch with those same steps: run the same browser_evaluate probes, in the same "
    "order, and read the result on this page. What another page did is not evidence about this "
    "one, so never carry a conclusion across - if a check does not pass here, report it as a "
    "failure even though it passed elsewhere. If a step cannot be run here, say so instead of "
    "assuming how it would have turned out.\n\n"
    "Steps established on the first page:\n{method}"
)

# A run tested in several browsers: the primary works out how each check is verified, and the
# other browsers are held to the same steps, so the browsers' results can be compared at all.
BROWSER_FIRST_RULES = (
    "This is tested in several browsers ({browsers}), and you are the first, in {browser}. Work out "
    "here how each check is verified. End your reply with a section headed "
    f'"{METHOD_HEADING}" listing the exact steps that proved each thing: the tool calls in order, '
    "and the exact JavaScript of every browser_evaluate. The other browsers repeat these same "
    "steps, so write them to be followed exactly. "
)

BROWSER_LATER_RULES = (
    "This is a cross-browser check: you are testing in {browser}, and the same checks were already "
    "run in {primary}. Test from scratch with the steps below: run the same browser_evaluate probes, "
    "in the same order, and read the result in this browser. What happened in {primary} is not "
    "evidence about {browser}, so never carry a conclusion across - if a check does not pass here, "
    "report it as a failure even though it passed there. Look out for what browsers do "
    "differently: layout, fonts, forms, media, scrolling and script errors. If a step cannot be run "
    "here, say so instead of assuming how it would have turned out.\n\n"
    "Steps established in {primary}:\n{method}"
)

BROWSER_ALONE_RULES = (
    "This is a cross-browser check: you are testing in {browser}. Test it from scratch, and look "
    "out for what browsers do differently: layout, fonts, forms, media, scrolling and script errors. "
)

BROWSER_REPORT_RULES = (
    " The site was tested separately in each of these browsers: {browsers}; each browser's "
    "findings are under its own heading. Write each issue once, and set its browsers to the ids of "
    "every browser it was seen in, so an issue seen in all of them lists all of them. A check that "
    "passed in one browser and failed in another is an issue only in the browsers it failed in. "
    "A component counts as tested when it was tested in any browser."
)

VISUAL_DIFF_TITLE = "Automatic visual diff"

# short ids for the UI bugs the cross-browser diff measures, so they don't clash with UI-01...
BROWSER_CODES = {"chrome": "CH", "msedge": "ED", "firefox": "FF", "webkit": "WK", "chromium": "CR"}

# cheap page fingerprint taken after every action: it changes on navigation, scrolling, focus
# moves, opened menus and content changes, but not on carousel images, so it shows real progress
PAGE_STATE_JS = """() => [
  location.href,
  Math.round(scrollY),
  document.activeElement ? document.activeElement.outerHTML.slice(0, 200) : '',
  document.querySelectorAll('[aria-expanded="true"], [open], .active, .show').length,
  document.body.innerText.length,
].join('|')"""

# freezes animations and scrolls through the page so lazy images load before a full-page screenshot;
# scrollbars and Magento's temporary messages (e.g. "You saved your cookie settings") are hidden
# because they differ between captures, not between sites. Carousels are stopped on their first
# slide for the same reason: run 289 caught an autoplaying slider one slide apart in two captures
# and measured it as a 480 px layout shift. Each slider library is asked through its own API, and
# one that is not on the page (or throws) is skipped; it runs again after the scroll, for sliders
# that only start when scrolled into view.
PREPARE_PAGE_JS = """async () => {
  const style = document.createElement('style');
  style.textContent = `
    *, *::before, *::after { animation: none !important; transition: none !important; caret-color: transparent !important; }
    html, body { scrollbar-width: none !important; }
    ::-webkit-scrollbar { display: none !important; }
    .page.messages { display: none !important; }`;
  document.head.appendChild(style);
  document.querySelectorAll('video').forEach(v => v.pause());
  const attempt = f => { try { f(); } catch (e) {} };
  const firstSlides = () => {
    // Shopware 6: slider plugins keep their tiny-slider instance as _slider
    const pm = window.PluginManager;
    if (pm && pm.getPluginList) {
      for (const name of Object.keys(pm.getPluginList())) {
        if (!/slider|carousel/i.test(name)) continue;
        let found = [];
        attempt(() => { found = pm.getPluginInstances(name) || []; });
        for (const p of found) {
          const s = p && p._slider;
          if (s) attempt(() => { s.pause && s.pause(); s.goTo && s.goTo(0); });
        }
      }
    }
    // Swiper
    document.querySelectorAll('.swiper, .swiper-container').forEach(el => attempt(() => {
      const s = el.swiper;
      if (!s) return;
      if (s.autoplay && s.autoplay.stop) s.autoplay.stop();
      if (s.params && s.params.loop && s.slideToLoop) s.slideToLoop(0, 0); else s.slideTo(0, 0);
    }));
    const $ = window.jQuery;
    if ($) {
      // Slick and Owl Carousel (Magento themes)
      attempt(() => $('.slick-initialized').each(function () { attempt(() => $(this).slick('slickPause').slick('slickGoTo', 0, true)); }));
      attempt(() => $('.owl-carousel').trigger('stop.owl.autoplay').trigger('to.owl.carousel', [0, 0]));
    }
    // Bootstrap 5
    const bs = window.bootstrap;
    if (bs && bs.Carousel && bs.Carousel.getInstance) {
      document.querySelectorAll('.carousel').forEach(el => attempt(() => {
        const c = bs.Carousel.getInstance(el);
        if (c) { c.pause(); c.to(0); }
      }));
    }
  };
  firstSlides();
  for (let y = 0; y < document.body.scrollHeight; y += 800) {
    window.scrollTo(0, y);
    await new Promise(r => setTimeout(r, 200));
  }
  firstSlides();
  window.scrollTo(0, 0);
  await new Promise(r => setTimeout(r, 1000));
  return document.body.scrollHeight;
}"""


UI_BUG_PROMPT = (
    "An automatic pixel measurement compared the tested site ({url}) with the reference site "
    "({compare_url}) and found the UI bugs below. Each comes with two images of the same area: "
    "first the reference site, then the tested site (for a spot inside a moved area, moved back "
    "into place so the two line up). Some also list facts read from the page code on both sites. "
    "The measurements and facts are true: do not judge whether they are bugs, do not leave any out, "
    "and do not contradict a fact. For each one, write one sentence that names the elements in "
    "that area and says what moved or changed, using the facts' numbers where given (for example "
    "\"The product details column (title, options, price, quantity box and Add to Cart) sits 32 px "
    "higher\", \"The gap between the quantity box and the Add to Cart button closed from 8 px "
    "to 0 px\" or \"The empty space below the hero carousel grew from 15 px to 56 px\"). "
    "Describe only what differs between the two images or what the facts state. "
    "Reply with JSON only, no markdown: "
    '{{"descriptions": [{{"id": "UI-01", "description": "..."}}]}}'
)

CROSS_BROWSER_BUG_PROMPT = (
    "An automatic pixel measurement compared the same page ({url}) in {browser} with {primary}, the "
    "primary browser, and found the UI bugs below. Each comes with two images of the same area: "
    "first {primary}, then {browser} (for a spot inside a moved area, moved back into place so the "
    "two line up). Some also list facts read from the page code in both browsers. The measurements "
    "and facts are true: do not judge whether they are bugs, do not leave any out, and do not "
    "contradict a fact. For each one, write one sentence that names the elements in that area and "
    "says what moved or changed in {browser}, using the facts' numbers where given. Describe only "
    "what differs between the two images or what the facts state. Reply with JSON only, no "
    'markdown: {{"descriptions": [{{"id": "{code}-01", "description": "..."}}]}}'
)


class Cancelled(Exception):
    """The run was cancelled; no report is written."""


class ModelTimeout(Exception):
    """A model request did not answer within SiteCheck.model_deadline, retries included."""


class InputRejected(Exception):
    """The model provider refused a request's input, e.g. NVIDIA's content safety screen (HTTP 422).
    Usually a false positive on an image; sending the same input again gets the same answer."""


def is_rejection(error: Exception) -> bool:
    return getattr(error, "status_code", None) == 422 or "content safety" in str(error).lower()


REJECTED_NOTE = "the model provider rejected this input (its content safety check)"


@dataclass
class CallRecord:
    """One model request, handed to SiteCheck.on_call whether it succeeded or failed."""

    tag: str
    messages: list
    content: str
    error: str
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int
    started_at: datetime


@dataclass
class SiteCheck:
    """Everything one run needs from its caller.

    `on_event` and `over_budget` run in a worker thread (they may use the database); `on_call` runs
    in the thread that made the request; `is_cancelled` is called from the event loop, so it must be
    cheap and must not touch the database.
    """

    client: object  # an openai.OpenAI client
    model: str
    out_dir: Path
    mcp_command: list[str]
    workers: int = DEFAULT_WORKERS
    temperature: float | None = 0
    headless: bool = True
    on_event: Callable[[str, str, dict], None] = lambda *_: None
    on_call: Callable[[CallRecord], None] = lambda _: None
    is_cancelled: Callable[[], bool] = lambda: False
    over_budget: Callable[[], str] = lambda: ""
    model_deadline: float = MODEL_DEADLINE
    report_timeout: float = REPORT_TIMEOUT
    report_deadline: float = REPORT_DEADLINE
    # Playwright MCP --browser names; the first is the primary, the others repeat its steps
    browsers: list[str] = field(default_factory=lambda: list(DEFAULT_BROWSERS))
    usage: dict = field(default_factory=lambda: {"input": 0, "output": 0})
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)


@dataclass
class SiteCheckResult:
    report: TestReport
    markdown: str
    sections: list[dict]  # {"title", "browser", "failed": bool}, one per section and browser
    visual_diff: str
    usage: dict
    ui_bugs: list[dict] = field(default_factory=list)  # measured by the visual diff, with AI descriptions
    # sections whose structured report no model could write: their findings are in the notes only
    unreported: list[str] = field(default_factory=list)
    browsers: list[str] = field(default_factory=list)
    cross_browser: str = ""  # what the cross-browser visual diff measured, per browser


def loop_key(args: dict) -> str:
    """The part of a tool's arguments that decides what it does, as a comparable string.

    Playwright MCP takes both `target` (the element reference it actually acts on) and `element`
    (a human-readable description, used only for the permission prompt). A model that is getting
    nowhere rewords that description on every attempt, so keeping it here would make the same click
    on the same element look like a new call each time and hide the loop.
    """
    return json.dumps({k: v for k, v in args.items() if k != "element"}, sort_keys=True)


NEAR_LINKS = 5  # existing links resembling an invented one, offered as the likely intended target


async def check_navigation(session: ClientSession, url: str, seen: set[str], tag: str = "") -> str:
    """What is worth telling the model about a browser_navigate, or "" if there is nothing.

    A model that wants to open a link sometimes turns the link's text into a URL instead of
    clicking it ("Community" -> /community/, where the site links to /factsscan-community/) and
    then reports the 404 its own guess produced as a broken link. The page's links say whether a
    URL exists on the site; `seen` carries them across the section, because a link read on one
    page is a fair thing to open from another. The navigation still happens: this only records
    what was measured, since the model may be opening a URL it read somewhere this cannot see.
    """
    checked = await link_check(session, url, tag)
    if checked is None:
        return ""
    target, links = checked
    found = target in links or target in seen
    seen.update(links)
    # a page with no links at all (about:blank, the first step of a section) proves nothing
    if found or not links:
        return ""
    slug = target.rsplit("/", 1)[-1]
    near = [u for u in sorted(seen) if slug and slug in u][:NEAR_LINKS]
    logger.info("%s   (%s is not linked from any page seen so far)", prefix(tag), target)
    return (
        f"Note: nothing on the pages you have visited links to {target}. If you built this URL "
        "from a link's text, open the link itself instead; a 404 here would be your URL, not a "
        "broken link on the site, and must not be reported as one."
        + (f" Links that do exist and look similar: {', '.join(near)}." if near else "")
    )


def find_loop(history: list) -> tuple[int, int]:
    """Size and repeat count of the block of calls that repeats back to back at the end of history."""
    for size in range(1, MAX_LOOP_SIZE + 1):
        block = history[-size:]
        if len(block) < size:
            break
        count = 1
        while history[-size * (count + 1) : len(history) - size * count] == block:
            count += 1
        if count >= LOOP_REPEATS:
            return size, count
    return 0, 0


def clip(text: str, limit: int = MAX_TOOL_OUTPUT) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return (
        f"{text[:half]}\n\n[... {len(text) - limit} chars omitted from the middle: this result was "
        "too long, so it is incomplete. If you need what was cut, request it again in smaller "
        "parts, e.g. one branch or one range at a time ...]\n\n"
        f"{text[-half:]}"
    )


def compact_stale_results(messages: list):
    # results from before the latest assistant turn are out of date page states
    last = max((i for i, m in enumerate(messages) if m["role"] == "assistant"), default=0)
    for m in messages[:last]:
        if m["role"] == "tool" and len(m["content"]) > STALE_PREVIEW:
            m["content"] = m["content"][:STALE_PREVIEW] + "\n[older output trimmed; take a new snapshot if needed]"
    # screenshots cost many tokens, so only the latest few stay in context
    image_messages = [m for m in messages if m["role"] == "user" and isinstance(m["content"], list)]
    for m in image_messages[:-MAX_IMAGES]:
        m["content"] = "[older screenshot removed; take a new one if needed]"


def drop_images(messages: list) -> bool:
    """Replaces every screenshot in the conversation with a note; True when there was one."""
    dropped = False
    for m in messages:
        if m.get("role") == "user" and isinstance(m.get("content"), list):
            m["content"] = f"[screenshots removed: {REJECTED_NOTE}; take a new one if needed]"
            dropped = True
    return dropped


def first_json_object(reply: str) -> dict | None:
    """The first balanced {...} in the reply that parses as a plan.

    Slicing the first "{" to the last "}" joins two objects into invalid JSON whenever the model
    adds prose or a second object around its answer, which threw the whole plan away.
    """
    depth = start = 0
    in_string = escaped = False
    for i, ch in enumerate(reply):
        if in_string:
            in_string = not (ch == '"' and not escaped)
            escaped = ch == "\\" and not escaped
            continue
        if ch == '"':
            in_string, escaped = True, False
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0:
                try:
                    found = json.loads(reply[start : i + 1])
                except ValueError:
                    continue
                if isinstance(found, dict) and ("targets" in found or "independent" in found):
                    return found
    return None


def parse_plan(reply: str) -> tuple[str, list[dict]]:
    """(kind, targets) from the planning pass's JSON. ("", []) means test the task in one go.

    Targets are returned uncapped; the caller applies MAX_TARGETS so it can report what it drops.
    """
    plan = first_json_object(reply)
    if plan is None:
        logger.warning("   (the planning pass did not answer with JSON)")
        return "", []
    # a task with ordered steps, or one that carries a chosen item or a login between steps,
    # cannot be split: each target gets its own conversation and its own cookie-less browser
    if plan.get("independent") is False:
        logger.info("   (one session: %s)", plan.get("why") or "the planning pass said so")
        return "", []
    targets, seen = [], set()
    for t in plan.get("targets") or []:
        # a repeated URL would be tested twice and reported as two separate pages
        if isinstance(t, dict) and t.get("url") and t["url"] not in seen:
            seen.add(t["url"])
            targets.append({"url": str(t["url"]), "title": str(t.get("title") or t["url"])})
    return str(plan.get("kind") or ""), targets


def extract_method(findings: str) -> str:
    """The steps the first page of a kind settled on, so the other pages can be held to them."""
    _, _, method = findings.partition(METHOD_HEADING)
    return method.strip()


def where_of(tag: str) -> str:
    """"3" -> section 3, "3-firefox" -> section 3 in Firefox, "" -> the task."""
    base, _, name = tag.partition("-")
    where = f"section {base}" if base.isdigit() else (base or "the task")
    return f"{where} in {browser_label(name)}" if name else where


def unwrap(error: BaseException) -> BaseException:
    """The error itself: the MCP client's task groups wrap what went wrong inside a browser."""
    while isinstance(error, BaseExceptionGroup) and error.exceptions:
        error = error.exceptions[0]
    return error


def calls_of(history: list) -> list[dict]:
    """The tool calls in a slice of loop history, for an event payload (args clipped)."""
    return [{"tool": tool, "args": args[:300]} for tool, args, _ in history]


def report_rules_for(compared: bool) -> str:
    """What the model is told about observations when it writes the report."""
    return (
        "Each difference between the two sites must be its own observation with location, "
        "expected (reference site behavior), actual (tested site behavior) and severity. "
        if compared
        else "For each observation, expected is the behavior the task or checklist describes (or, "
        "where it says nothing, what a working site would do) and actual is what the site did. "
    ) + (
        "When the site behaves the way the task or checklist says it is meant to, the observation's "
        "type is \"working as expected\" and its severity is empty, even if a feature is not shown."
    )


async def run_check(
    ctx: SiteCheck,
    url: str,
    task: str,
    checklist: str | None = None,
    compare_url: str | None = None,
) -> SiteCheckResult:
    # model requests get their own threads: one abandoned past its deadline keeps running until the
    # client gives up, and the run must not wait for it at the end (asyncio's default pool would)
    pool = ThreadPoolExecutor(max_workers=ctx.workers * 2 + 4, thread_name_prefix="sitecheck-model")
    try:
        return await _run_check(ctx, pool, url, task, checklist, compare_url)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


async def _run_check(
    ctx: SiteCheck,
    pool: ThreadPoolExecutor,
    url: str,
    task: str,
    checklist: str | None,
    compare_url: str | None,
) -> SiteCheckResult:
    out_dir = ctx.out_dir
    shots_dir = out_dir / "screenshots"
    shot = 0  # shared by all sections so screenshot file names stay unique
    files_dir = out_dir / "files"  # anything Playwright or the model saves
    # findings are written as they come in, so a crash doesn't lose finished work
    progress_file = out_dir / "progress.md"
    shots_dir.mkdir(parents=True, exist_ok=True)
    ui_bugs: list[dict] = []  # what the visual diff measured, filled in by run_visual_diff
    browsers = list(ctx.browsers) or list(DEFAULT_BROWSERS)
    primary, others = browsers[0], browsers[1:]
    several = bool(others)
    # browsers (each section's, the visual diffs') take a slot each, so this many run at once
    slots = asyncio.Semaphore(max(1, ctx.workers))
    cross_summary: list[str] = []  # filled in by the cross-browser visual diff
    shot_errors: dict[Path, str] = {}  # why a full-page screenshot failed, by its path
    cross_task: asyncio.Task | None = None

    def tag_for(base: str, name: str) -> str:
        """A log and screenshot tag per section and browser: "3", or "3-firefox" in a run tested in
        several browsers ("task-firefox" for the task)."""
        return f"{base or 'task'}-{name}" if several else base

    def in_browser(name: str) -> str:
        return f" in {browser_label(name)}" if several else ""

    def browser_line(name: str) -> str:
        return f"Browser: {browser_label(name)}\n" if several else ""

    def browser_rules(name: str, method: str) -> str:
        """What a run in several browsers tells one browser: the primary settles the steps, the others
        repeat them. Nothing when the run has one browser."""
        if not several:
            return ""
        if name == primary:
            listed = ", ".join(browser_label(b) for b in browsers)
            return "\n\n" + BROWSER_FIRST_RULES.format(browsers=listed, browser=browser_label(name))
        if method:
            return "\n\n" + BROWSER_LATER_RULES.format(
                browser=browser_label(name), primary=browser_label(primary), method=method
            )
        return "\n\n" + BROWSER_ALONE_RULES.format(browser=browser_label(name))

    def chat(tag: str = "", **kwargs):
        start, started_at = time.monotonic(), datetime.now(UTC)
        extra = {"temperature": ctx.temperature} if ctx.temperature is not None else {}
        resp, error = None, ""
        try:
            resp = ctx.client.chat.completions.create(model=ctx.model, **extra, **kwargs)
            return resp.choices[0].message
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            raise
        finally:
            latency = time.monotonic() - start
            logger.info("%s   (model %.0fs)", prefix(tag), latency)
            usage = getattr(resp, "usage", None)
            tokens_in = usage.prompt_tokens if usage else None
            tokens_out = usage.completion_tokens if usage else None
            with ctx._lock:
                ctx.usage["input"] += tokens_in or 0
                ctx.usage["output"] += tokens_out or 0
            content = ""
            if resp is not None and resp.choices:
                message = resp.choices[0].message
                content = message.content or ""
                if message.tool_calls:
                    content += "\n" + json.dumps(
                        [{"name": c.function.name, "arguments": c.function.arguments} for c in message.tool_calls]
                    )
            try:
                ctx.on_call(
                    CallRecord(
                        tag=tag,
                        messages=kwargs.get("messages", []),
                        content=content,
                        error=error,
                        input_tokens=tokens_in,
                        output_tokens=tokens_out,
                        latency_ms=int(latency * 1000),
                        started_at=started_at,
                    )
                )
            except Exception:  # noqa: BLE001 - logging a call never fails it
                logger.exception("could not record a model call")

    async def achat(tag: str = "", **kwargs):
        """chat() in a worker thread, so other sections keep running while this one waits."""
        request = asyncio.get_running_loop().run_in_executor(pool, partial(chat, tag, **kwargs))
        waited = 0.0
        while True:
            done, _ = await asyncio.wait({request}, timeout=CANCEL_POLL)
            if done:
                try:
                    return request.result()
                except Exception as e:
                    if is_rejection(e):
                        raise InputRejected(str(e)) from e
                    raise
            if ctx.is_cancelled():
                raise Cancelled()
            waited += CANCEL_POLL
            if waited % SLOW_MODEL_NOTICE == 0:
                # shows whether a pause is the model thinking or a stuck browser
                logger.info("%s   (still waiting for model, %.0fs)", prefix(tag), waited)
            if waited >= ctx.model_deadline:
                # the thread cannot be stopped; it ends on its own when the client gives up, and
                # its error is read here so it is not reported as never retrieved
                request.add_done_callback(lambda t: t.cancelled() or t.exception())
                raise ModelTimeout(f"the model did not answer for {waited:.0f}s")

    async def emit(event_type: str, message: str, **payload):
        try:
            await asyncio.to_thread(ctx.on_event, event_type, message, payload)
        except Exception:  # noqa: BLE001 - progress events never fail the run
            logger.exception("could not emit %s", event_type)

    def save_progress(text: str):
        with progress_file.open("a", encoding="utf-8") as f:
            f.write(text + "\n\n")

    def site_label(page: str | None) -> str:
        if compare_url and page:
            host = urlparse(page).netloc
            if host == urlparse(url).netloc:
                return f"tested site, {page}"
            if host == urlparse(compare_url).netloc:
                return f"reference site, {page}"
        return page or "unknown page"

    def open_browser(name: str = ""):
        return browser(ctx.mcp_command, files_dir, out_dir, ctx.headless, name or primary)

    def last_findings(messages: list) -> str:
        """What the model wrote last, as text: its findings at the end of a one-conversation run."""
        for message in reversed(messages):
            if isinstance(message, dict) and message.get("role") == "assistant":
                content = message.get("content")
                if isinstance(content, str) and content.strip():
                    return content
        return ""

    async def finish(
        messages: list,
        sections: list[dict],
        visual_diff: str = "",
        pieces: list[tuple[str, str, bool]] | None = None,
        context: str = "",
    ) -> SiteCheckResult:
        """Writes the report. `pieces` is (title, findings, failed) for each section, every browser's
        findings in one; without it (one conversation) the model's last message is the one
        section's findings. `sections` is one entry per section and browser."""
        if ctx.is_cancelled():
            raise Cancelled()
        if cross_task is not None:
            # its UI bugs go in the report, so the report waits for it
            try:
                await cross_task
            except Cancelled:
                raise
            except Exception as e:  # noqa: BLE001 - measured extras never fail the run
                e = unwrap(e)
                logger.error("   (cross-browser visual diff failed: %r)", e, exc_info=e)
                cross_summary.append(f"The cross-browser visual diff could not run: {e!r}.")
        await emit("report_started", "Writing the report")
        if pieces is None:
            pieces = [(sections[0]["title"], last_findings(messages), bool(sections[0].get("failed")))]

        def report_chat(tag: str = "", **kwargs):
            # the report is a long answer: it gets its own, longer time limit
            return chat(tag, timeout=ctx.report_timeout, **kwargs)

        built = await asyncio.get_running_loop().run_in_executor(
            pool,
            partial(
                build_report_robust, report_chat, messages, pieces, task=task,
                context=context or f"Site: {url}", rules=report_rules, deadline=ctx.report_deadline,
            ),
        )  # fmt: skip
        report = built.report
        stamp_browsers(report, browsers)
        if built.unreported:
            await emit(
                "report_degraded",
                "The model could not write up: " + ", ".join(built.unreported)
                + ". Their findings are in the report's notes.",
                sections=built.unreported,
            )
        diff_images = sorted(p.relative_to(out_dir) for p in out_dir.glob("screenshots/visual_diff/region_[0-9][0-9].png"))
        markdown = to_markdown(
            report.model_dump(), diff_images, compared=bool(compare_url), ui_bugs=ui_bugs, task=task,
            browsers=browsers,
        )  # fmt: skip
        (out_dir / "report.md").write_text(markdown, encoding="utf-8")
        (out_dir / "report.json").write_text(report.model_dump_json(indent=2), encoding="utf-8")
        return SiteCheckResult(
            report, markdown, sections, visual_diff, dict(ctx.usage), list(ui_bugs), built.unreported,
            browsers, "\n".join(cross_summary),
        )  # fmt: skip

    async def wrap_up(messages: list, reason: str, tag: str) -> str:
        messages.append({"role": "user", "content": f"{reason} Stop testing now and write up your findings so far."})
        msg = await achat(tag, messages=messages)
        messages.append({"role": "assistant", "content": msg.content or ""})
        return msg.content or ""

    async def agent_loop(session: ClientSession, tools: list, messages: list, max_steps: int, tag: str = "") -> str:
        """Run tool calls until the model replies without one; returns that reply. When the model
        stops answering, returns what it wrote so far instead, saying testing stopped there."""
        try:
            return await run_loop(session, tools, messages, max_steps, tag)
        except (ModelTimeout, InputRejected) as e:
            reason = REJECTED_NOTE if isinstance(e, InputRejected) else str(e)
            logger.warning("%s   (%s, keeping the findings so far)", prefix(tag), reason)
            where = where_of(tag)
            event = "input_rejected" if isinstance(e, InputRejected) else "model_timeout"
            await emit(event, f"{where}: {reason}; testing stopped there", tag=tag)
            e = reason
            notes = [
                m["content"]
                for m in messages
                if m.get("role") == "assistant" and isinstance(m.get("content"), str) and m["content"].strip()
            ]
            return (
                f"[Testing stopped early: {e}. Items not reported below were not tested.]\n\n"
                + ("\n\n".join(notes) or "No findings were written before it stopped.")
            )

    async def run_loop(session: ClientSession, tools: list, messages: list, max_steps: int, tag: str = "") -> str:
        nonlocal shot
        p = prefix(tag)
        page_url = None  # last known page, used to label screenshots by site
        history = []  # (tool, args, page state after) for loop detection
        seen_urls = set()  # every URL linked from a page this section has been on
        state, stalled, warned_at = None, 0, None
        for _ in range(max_steps):
            if ctx.is_cancelled():
                raise Cancelled()
            if budget := await asyncio.to_thread(ctx.over_budget):
                logger.info("%s   (%s, wrapping up)", p, budget)
                return await wrap_up(messages, f"The run's model budget is used up ({budget}).", tag)
            compact_stale_results(messages)
            try:
                msg = await achat(tag, messages=messages, tools=tools)
            except InputRejected:
                # the screenshots are what a content check usually objects to: drop them and try
                # once more; a second rejection ends the section (agent_loop keeps its findings)
                if not drop_images(messages):
                    raise
                logger.warning("%s   (%s, retrying without screenshots)", p, REJECTED_NOTE)
                await emit("input_rejected", f"{where_of(tag)}: {REJECTED_NOTE}; screenshots removed and retried", tag=tag)
                msg = await achat(tag, messages=messages, tools=tools)
            messages.append(msg.model_dump(exclude_none=True))

            if not msg.tool_calls:
                return msg.content or ""

            images = []
            for call in msg.tool_calls:
                args = redirect_filename(json.loads(call.function.arguments or "{}"), files_dir, out_dir)
                args = drop_snapshot_depth(call.function.name, args, tag)
                logger.info("%s-> %s(%s)", p, call.function.name, args)
                # read the page's links before leaving it, so an invented URL can still be spotted
                unlinked = (
                    await check_navigation(session, args["url"], seen_urls, tag)
                    if call.function.name == "browser_navigate" and args.get("url")
                    else ""
                )
                result = await call_tool(session, call.function.name, args, tag)
                content = result.content if result else []
                text = clip(
                    "\n".join(c.text for c in content if hasattr(c, "text"))
                    if result
                    else f"Error: {call.function.name} timed out or failed. The page may be stuck; "
                    "try a different action or reload the page."
                )
                # appended after the cap, so the note itself is never the part that gets trimmed
                text += f"\n\n{unlinked}" if unlinked else ""
                if call.function.name == "browser_navigate":
                    page_url = args.get("url", page_url)
                if found := re.search(r"Page URL: (\S+)", text):
                    page_url = found.group(1)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": text,
                    }
                )
                for c in content:
                    if getattr(c, "type", None) == "image":
                        images.append(
                            {"type": "text", "text": f"Image from {call.function.name} ({site_label(page_url)}):"}
                        )
                        images.append(
                            {"type": "image_url", "image_url": {"url": f"data:{c.mime_type};base64,{c.data}"}}
                        )
                if call.function.name not in NO_SCREENSHOT:
                    shot += 1
                    name = f"{shot:03d}_{tag}_{call.function.name}" if tag else f"{shot:03d}_{call.function.name}"
                    # wait for the action to finish taking effect before reading the page, so that
                    # neither the state nor the shot is of the render the action replaced
                    # read-only tools can't change the page, so only actions get a new state
                    fingerprint = await settle(session, PAGE_STATE_JS, tag)
                    await screenshot(session, shots_dir / f"{name}.png", out_dir, tag)
                    # an unreadable page never matches, so it can't fake a loop
                    new_state = fingerprint if fingerprint is not None else f"unknown {len(history)}"
                    if result is None or result.is_error:
                        stalled += 1
                    elif call.function.name in READ_ONLY_ACTIONS:
                        pass  # it cannot change the page, so an unchanged page says nothing
                    elif state is not None and new_state == state:
                        stalled += 1
                    else:
                        stalled = 0
                    state = new_state
                history.append((call.function.name, loop_key(args), state))

            # tool messages only hold text, and must directly follow the tool calls,
            # so images go in one user message after all of them
            if images:
                messages.append({"role": "user", "content": images})

            if stalled >= STALL_LIMIT:
                logger.info("%s   (%s actions failed or changed nothing, sending a fresh snapshot)", p, stalled)
                await emit(
                    "stall_snapshot",
                    f"{where_of(tag)}: {stalled} actions failed or changed nothing; sent a fresh snapshot",
                    tag=tag,
                    calls=calls_of(history[-stalled:]),
                )
                stalled = 0
                snapshot = await call_tool(session, "browser_snapshot", {}, tag)
                snapshot_text = "\n".join(c.text for c in snapshot.content if hasattr(c, "text")) if snapshot else ""
                messages.append(
                    {
                        "role": "user",
                        "content": f"Your last {STALL_LIMIT} actions failed or did not change the "
                        "page. Here is a fresh snapshot of the current page. Target elements by "
                        "their ref from it instead of guessing CSS selectors, and if what you "
                        "want is not in it, mark it as missing and move on.\n\n"
                        + clip(snapshot_text or "(snapshot failed)"),
                    }
                )

            size, count = find_loop(history)
            if not size:
                warned_at = None
            elif warned_at is None:
                warned_at = len(history)
                logger.info("%s   (warning model: same %s call(s) repeated %s times)", p, size, count)
                await emit(
                    "loop_warning",
                    f"{where_of(tag)}: same {size} call(s) repeated {count} times with no page change; model warned",
                    tag=tag,
                    size=size,
                    count=count,
                    calls=calls_of(history[-size:]),
                )
                messages.append(
                    {
                        "role": "user",
                        "content": f"You have repeated the same {size} call(s) {count} times in a "
                        "row and the page is not changing, so you are stuck in a loop. Do "
                        "something different, mark what you were looking for as missing, or "
                        "finish if you are done.",
                    }
                )
            elif len(history) - warned_at >= LOOP_EXTRA_CYCLES * size:
                logger.info("%s   (stuck: same %s call(s) repeated %s times, wrapping up)", p, size, count)
                await emit(
                    "loop_stopped",
                    f"{where_of(tag)}: same {size} call(s) repeated {count} times with no page change; testing stopped there",
                    tag=tag,
                    size=size,
                    count=count,
                    calls=calls_of(history[-size:]),
                )
                return await wrap_up(messages, f"You repeated the same {size} call(s) {count} times with no progress.", tag)

        logger.info("%s   (reached %s steps, wrapping up)", p, max_steps)
        return await wrap_up(messages, f"You have used the maximum of {max_steps} steps.", tag)

    compare_rules = (
        f"You are comparing two sites. Reference site (the expected behavior): {compare_url}. "
        f"Site under test: {url}. For every difference give its location, the reference "
        "behavior, the tested behavior and severity (critical, high, medium or low). "
        if compare_url
        else ""
    )
    report_rules = report_rules_for(bool(compare_url))
    if several:
        report_rules += BROWSER_REPORT_RULES.format(
            browsers=", ".join(f"{browser_label(b)} (id {b})" for b in browsers)
        )

    async def capture_full_page(session: ClientSession, tools: list, site: str, path: Path, tag: str) -> Path | None:
        # cookie banners differ per site, so the model clears them before the screenshot
        await agent_loop(
            session,
            tools,
            [
                {"role": "system", "content": BASE_PROMPT},
                {
                    "role": "user",
                    "content": f"Open {site}, accept the cookie banner and close any popups or "
                    "overlays so the page is unobstructed. Do nothing else, then reply "
                    '"done" with no tool calls.',
                },
            ],
            OVERLAY_STEPS,
            tag,
        )
        # one retry: a page still busy (a late script, a re-render) fails a shot that works a moment later
        for attempt in range(1, FULL_PAGE_TRIES + 1):
            await call_tool(session, "browser_evaluate", {"function": PREPARE_PAGE_JS}, tag)
            result = await call_tool(
                session,
                "browser_take_screenshot",
                {"filename": str(path.relative_to(out_dir)), "fullPage": True, "type": "png"},
                tag,
            )
            if result is not None and not result.is_error and path.exists():
                return path
            if result is None:
                why = f"the screenshot did not finish within {TOOL_TIMEOUT}s"
            else:
                text = "\n".join(c.text for c in result.content if hasattr(c, "text"))
                lines = [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")]
                why = (lines[0][:300] if lines else "") if result.is_error else "no image file was written"
                why = why or "the screenshot tool returned an error"
            shot_errors[path] = why
            logger.warning("%s   (full-page screenshot of %s failed, try %s of %s: %s)", prefix(tag), site, attempt, FULL_PAGE_TRIES, why)
        return None

    async def read_facts(
        sides: list[tuple[ClientSession, str, str]],
        bugs: list[dict],
        tag: str,
        exact: bool = False,
        names: tuple[str, str] = ("on the reference", "on the tested site"),
    ) -> None:
        """For each spot inside a moved area, reads its elements on both sides from the page code
        and keeps what changed (gaps, sizes, styles) as the bug's facts. `sides` is (browser
        session, site, "reference_rect" or "tested_rect") for the reference side, then the tested
        one; `exact` and `names` go to dom_facts.compare. Best effort: a page that cannot be read
        leaves the facts empty."""
        spots = [b for b in bugs if b.get("reference_rect") and b.get("tested_rect")]
        if not spots:
            return
        found: dict[str, dict] = {}
        for session, site, key in sides:
            await call_tool(session, "browser_navigate", {"url": site}, tag)
            # the same state the full-page screenshot was taken in (animations off, lazy content loaded)
            await call_tool(session, "browser_evaluate", {"function": PREPARE_PAGE_JS}, tag)
            for bug in spots:
                result = await call_tool(session, "browser_evaluate", {"function": elements_js(bug[key])}, tag)
                text = "\n".join(c.text for c in result.content if hasattr(c, "text")) if result and not result.is_error else ""
                found.setdefault(bug["id"], {})[key] = parse_elements(text)
        for bug in spots:
            ref, test = found[bug["id"]].get("reference_rect"), found[bug["id"]].get("tested_rect")
            if ref is not None and test is not None:
                facts = compare(ref, test, exact, names)
                bug["facts"] = [text for _, _, text in facts]
                bug["fact_changes"] = [(kind, px) for kind, px, _ in facts]
        logger.info("%s   page facts read for %s area(s)", prefix(tag), len(spots))

    async def describe_ui_bugs(
        bugs: list[dict],
        diff_dir: Path,
        prompt: str = "",
        sides: tuple[str, str] = ("reference site", "tested site"),
        tag: str = "ui_bugs",
    ) -> None:
        """One model call that names the elements behind each measured UI bug. The measurement
        stands either way: on a failure or timeout the bugs keep an empty description, and when the
        provider's content check rejects the images, each bug is asked about on its own so only the
        rejected ones go without (`ai_note` says why). `prompt` and `sides` (what the two images
        are) default to the comparison with the reference site."""
        prompt = prompt or UI_BUG_PROMPT.format(url=url, compare_url=compare_url)

        async def ask(subset: list[dict]) -> dict[str, str]:
            """id -> description; raises InputRejected, returns {} when no valid JSON comes back."""
            content = [{"type": "text", "text": prompt}]
            for bug in subset:
                facts = "".join(f"\n- {f}" for f in bug.get("facts") or [])
                content += [
                    {
                        "type": "text",
                        "text": f"{bug['id']}: {bug['title']} ({bug['location']}). Measured: {bug['measured']}"
                        + (f"\nFacts from the page code:{facts}" if facts else ""),
                    },
                    # plain crops only: the changes panel paints changed pixels red, and a model reads
                    # that red as the site's own colour
                    {"type": "text", "text": f"{bug['id']}, {sides[0]}:"},
                    {"type": "image_url", "image_url": {"url": preview_url(diff_dir / bug["reference_image"])}},
                    {"type": "text", "text": f"{bug['id']}, {sides[1]}:"},
                    {"type": "image_url", "image_url": {"url": preview_url(diff_dir / bug["tested_image"])}},
                ]
            messages = [{"role": "user", "content": content}]
            for _ in range(2):  # one retry when the JSON does not parse
                reply = (await achat(tag, messages=messages)).content or ""
                try:
                    rows = json.loads(reply[reply.find("{") : reply.rfind("}") + 1])["descriptions"]
                    return {str(r["id"]): str(r["description"]).strip() for r in rows}
                except (ValueError, KeyError, TypeError) as e:
                    messages += [
                        {"role": "assistant", "content": reply},
                        {"role": "user", "content": f"That is not valid JSON in the asked shape ({e}). Reply with the JSON only."},
                    ]
            return {}

        try:
            try:
                found = await ask(bugs)
            except InputRejected:
                logger.warning("%s   (%s, asking bug by bug)", prefix(tag), REJECTED_NOTE)
                found = {}
                for bug in bugs:
                    try:
                        found.update(await ask([bug]))
                    except InputRejected:
                        bug["ai_note"] = REJECTED_NOTE
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001 - a description is never worth the run
            logger.warning("%s   (UI bug descriptions unavailable: %s)", prefix(tag), e)
            return
        for bug in bugs:
            bug["ai_description"] = found.get(bug["id"], "")

    async def run_visual_diff(session: ClientSession, tools: list) -> str:
        """Pixel-diffs both pages, has the model describe each changed region, then has it
        confirm every one in the browser, since pixel differences can come from the capture."""
        tag = "diff"
        await emit("visual_diff_started", "Visual diff started")
        diff_dir = shots_dir / "visual_diff"
        diff_dir.mkdir(parents=True, exist_ok=True)
        reference = await capture_full_page(session, tools, compare_url, diff_dir / "reference_full.png", tag)
        tested = await capture_full_page(session, tools, url, diff_dir / "tested_full.png", tag)
        if not (reference and tested):
            failed = "The automatic visual diff could not run because a full-page screenshot failed."
            await emit("visual_diff_finished", failed, regions=0)
            return failed

        diff = await asyncio.to_thread(diff_pages, reference, tested, diff_dir)
        (ref_w, ref_h), (test_w, test_h) = diff["reference_size"], diff["tested_size"]
        summary = (
            f"Full-page size: reference site {ref_w}x{ref_h} px, tested site {test_w}x{test_h} px. "
            f"{len(diff['regions'])} changed region(s) found after lining up matching rows."
        )
        logger.info("%s   %s", prefix(tag), summary)
        bugs = [{**bug, "ai_description": ""} for bug in diff["ui_bugs"]]
        if bugs:
            await read_facts([(session, compare_url, "reference_rect"), (session, url, "tested_rect")], bugs, tag)
            # a changed area becomes a UI bug only when its page facts show spacing or size changed
            bugs = qualify_spacing(bugs)
            for bug in bugs:
                bug.pop("fact_changes", None)
                bug.pop("sort_y", None)
        if bugs:
            await describe_ui_bugs(bugs, diff_dir)
            ui_bugs.extend(bugs)
            (diff_dir / "ui_bugs.json").write_text(json.dumps(bugs, indent=2), encoding="utf-8")
            await emit("ui_bugs_found", f"{len(bugs)} UI bug(s) measured by the visual diff", count=len(bugs))
        if not diff["regions"]:
            await emit("visual_diff_finished", summary, regions=0)
            return summary

        worst = sorted(diff["regions"], key=lambda r: r["changed_pixels"], reverse=True)[:MAX_DIFF_REGIONS]
        ordered = sorted(worst, key=lambda r: (r["box"][1], r["box"][0]))
        # a moved element looks the same in both crops to a model, so the offset is measured in code
        measured_shift: dict[str, str] = {}
        for region in ordered:
            if shift := region.get("shift"):
                x1, y1, x2, y2 = region["box"]
                measured = (
                    f"{region['name']} (x {x1}-{x2}, y {y1}-{y2}): measured layout shift, the "
                    f"tested site's content is the reference's content {describe_shift(shift)} "
                    f"(changed pixels drop from {shift['changed_before']}% to "
                    f"{shift['changed_after']}% when it is moved back)"
                )
                if shift.get("inner"):
                    measured += (
                        f"; {len(shift['inner'])} spot(s) inside it still differ once the move is "
                        "undone (an element there changed its spacing, size or style)"
                    )
                measured_shift[region["name"]] = measured

        def leads_request(regions: list[dict]) -> list[dict]:
            content = [
                {
                    "type": "text",
                    "text": f"An automatic pixel diff compared two pages. Reference site (expected): "
                    f"{compare_url}. Tested site: {url}.\n{summary}\nFor each changed region you get "
                    "the reference crop, then the tested crop of the same area. Matching rows were "
                    "lined up first, so a blank area in one crop means that content exists only on "
                    "the other site.",
                }
            ]
            for region in regions:
                x1, y1, x2, y2 = region["box"]
                content += [
                    {"type": "text", "text": f"{region['name']} (x {x1}-{x2}, y {y1}-{y2}), reference site:"},
                    {"type": "image_url", "image_url": {"url": preview_url(region["reference"])}},
                    {"type": "text", "text": f"{region['name']}, tested site:"},
                    {"type": "image_url", "image_url": {"url": preview_url(region["tested"])}},
                ]
                if region["name"] in measured_shift:
                    content.append({"type": "text", "text": f"Measured: {measured_shift[region['name']]}."})
            content.append(
                {
                    "type": "text",
                    "text": "For each region, describe only the differences you can actually see "
                    "between its two crops: what part of the page it is, what the reference shows "
                    "and what the tested site shows. If the two crops look the same, say so. Say "
                    "when a difference is likely just a carousel on a different slide or other "
                    "dynamic content. A region with a measured layout shift has the same content in "
                    "a different position: report it as a layout shift with the measured offset and "
                    "name the elements that moved, even if the two crops look alike to you.",
                }
            )
            return [{"role": "user", "content": content}]

        skipped: list[str] = []
        try:
            leads = (await achat(tag, messages=leads_request(ordered))).content or ""
        except InputRejected:
            # one crop the provider's content check objects to must not cost the whole diff: ask
            # region by region and leave out only the ones it rejects
            logger.warning("%s   (%s, asking region by region)", prefix(tag), REJECTED_NOTE)
            parts = []
            for region in ordered:
                try:
                    parts.append((await achat(tag, messages=leads_request([region]))).content or "")
                except InputRejected:
                    skipped.append(region["name"])
            leads = "\n\n".join(p for p in parts if p)
            if skipped:
                await emit(
                    "input_rejected",
                    f"visual diff: {REJECTED_NOTE} for {', '.join(skipped)}; those regions were not described",
                    regions=skipped,
                )
        if measured_shift:
            leads += "\n\nMeasured layout shifts (from the pixels, not a guess):\n" + "\n".join(
                f"- {m}" for m in measured_shift.values()
            )
        skipped_note = (
            f"\n\nNot compared by the model, because {REJECTED_NOTE}: {', '.join(skipped)} "
            "(see the visual diff images in the report)."
            if skipped
            else ""
        )

        # the description above can be wrong, so each lead is checked on the live pages
        logger.info("%s--- verifying visual differences ---", prefix(tag))
        verified = await agent_loop(
            session,
            tools,
            [
                {"role": "system", "content": BASE_PROMPT + compare_rules},
                {
                    "role": "user",
                    "content": f"An automatic pixel diff of {compare_url} (reference) and {url} "
                    "(tested) produced the possible differences below. They are unverified and "
                    "may be wrong. For each one, open both sites and look at the same spot with "
                    "a screenshot or snapshot. A shift of a few pixels cannot be judged from a "
                    "screenshot, so confirm a measured layout shift by reading the position of the "
                    "same element on both sites with browser_evaluate (scroll to the top, then "
                    "compare its getBoundingClientRect() and its offset inside its parent "
                    "element); report a confirmed shift with both positions and the offset in px. "
                    "Then reply with no tool calls, listing only the differences you confirmed "
                    "(location, reference behavior, tested behavior, severity), followed by the "
                    "leads you rejected and why.\n\n" + leads,
                },
            ],
            MAX_STEPS,
            tag,
        )
        result = f"{summary}\n\nVerified in the browser:\n\n{verified}{skipped_note}"
        save_progress(f"## Automatic visual diff\n\n{result}")
        await emit("visual_diff_finished", summary, regions=len(diff["regions"]))
        return result

    async def cross_browser_diff() -> None:
        """Full-page shots of the page in every browser, each pixel-diffed against the primary's;
        where the layout differs is measured into the UI bugs, with its browser. No model judges it,
        so it is listed apart and not counted in the verdict. It takes one worker slot, but the
        primary's browser stays open while each other one is compared with it, to read page facts.

        Two browsers draw text and round positions to pixels each their own way, so their pixels
        differ even where the layout is the same. Every changed area is therefore held to the page
        code, read to 1/100 px in both browsers: it is a UI bug only when an element in it moved
        apart from its neighbour, changed size by 1 px or more, or is there in one browser only."""
        names = ", ".join(browser_label(b) for b in others)
        await emit(
            "cross_browser_started",
            f"Cross-browser visual diff: {names} against {browser_label(primary)}",
            browsers=browsers,
        )
        base_dir = shots_dir / "cross_browser"
        base_dir.mkdir(parents=True, exist_ok=True)
        found = 0
        async with slots:
            if ctx.is_cancelled():
                raise Cancelled()
            ref_tag = f"xb-{primary}"
            async with open_browser(primary) as (ref_session, ref_tools):
                reference = await capture_full_page(ref_session, ref_tools, url, base_dir / f"{primary}_full.png", ref_tag)
                if reference is None:
                    why = shot_errors.get(base_dir / f"{primary}_full.png", "unknown reason")
                    cross_summary.append(
                        f"The cross-browser visual diff could not run: the full-page screenshot in "
                        f"{browser_label(primary)} failed ({why})."
                    )
                for name in others if reference else []:
                    if ctx.is_cancelled():
                        raise Cancelled()
                    label, tag = browser_label(name), f"xb-{name}"
                    try:
                        async with open_browser(name) as (session, tools):
                            tested = await capture_full_page(session, tools, url, base_dir / f"{name}_full.png", tag)
                            if tested is None:
                                why = shot_errors.get(base_dir / f"{name}_full.png", "unknown reason")
                                cross_summary.append(f"{label}: the full-page screenshot failed ({why}).")
                                continue
                            diff_dir = base_dir / name
                            diff = await asyncio.to_thread(diff_pages, reference, tested, diff_dir)
                            bugs = [{**bug, "ai_description": ""} for bug in diff["ui_bugs"]]
                            # a moved area is read like any other, so its move is held to the page code too
                            regions = {r["name"]: r for r in diff["regions"]}
                            for bug in bugs:
                                region = regions.get(bug.get("region"))
                                if region and not bug.get("reference_rect"):
                                    bug["reference_rect"], bug["tested_rect"] = region["reference_rect"], region["tested_rect"]
                            if bugs:
                                await read_facts(
                                    [(ref_session, url, "reference_rect"), (session, url, "tested_rect")],
                                    bugs,
                                    tag,
                                    exact=True,
                                    names=(f"in {browser_label(primary)}", f"in {label}"),
                                )
                                bugs = qualify_spacing(bugs, every=True)
                            code = BROWSER_CODES.get(name, name.upper())
                            for n, bug in enumerate(bugs, 1):
                                bug.pop("fact_changes", None)
                                bug.pop("sort_y", None)
                                bug.update(
                                    id=f"{code}-{n:02d}", browser=name, reference_browser=primary,
                                    dir=f"cross_browser/{name}",
                                )  # fmt: skip
                            if bugs:
                                await describe_ui_bugs(
                                    bugs,
                                    diff_dir,
                                    CROSS_BROWSER_BUG_PROMPT.format(
                                        url=url, browser=label, primary=browser_label(primary), code=code
                                    ),
                                    (browser_label(primary), label),
                                    tag,
                                )
                                ui_bugs.extend(bugs)
                                (diff_dir / "ui_bugs.json").write_text(json.dumps(bugs, indent=2), encoding="utf-8")
                            found += len(bugs)
                            (ref_w, ref_h), (test_w, test_h) = diff["reference_size"], diff["tested_size"]
                            cross_summary.append(
                                f"{label}: full page {test_w}x{test_h} px against {ref_w}x{ref_h} px in "
                                f"{browser_label(primary)}; {len(diff['regions'])} changed region(s), "
                                f"{len(bugs)} UI bug(s) measured."
                            )
                    except Cancelled:
                        raise
                    except Exception as e:  # noqa: BLE001 - one browser that cannot be compared leaves the others
                        e = unwrap(e)
                        if isinstance(e, Cancelled):
                            raise e
                        logger.error("   (cross-browser diff of %s failed: %r)", label, e)
                        cross_summary.append(f"{label}: could not be compared ({e}).")
        summary = "\n".join(cross_summary)
        save_progress(f"## Cross-browser visual diff\n\n{summary}")
        await emit("cross_browser_finished", summary, ui_bugs=found)

    async def in_browsers(run_one: Callable, first: object = None) -> list[tuple[str, object]]:
        """(browser, findings or the error) for every browser of the run. The primary goes first and
        alone, because the steps it settles on are what the others are held to; then the others at
        once. `run_one(browser, method)` tests in one browser; `first` is the primary's outcome when
        it has already run."""
        if first is None:
            try:
                first = await run_one(primary, "")
            except Cancelled:
                raise
            except Exception as e:  # noqa: BLE001 - reported as a failed browser, like the others
                first = e
        method = extract_method(first) if isinstance(first, str) else ""
        if others and isinstance(first, str) and not method:
            logger.warning("   (%s wrote no %s; the other browsers get no steps)", browser_label(primary), METHOD_HEADING)
        rest = await asyncio.gather(*(run_one(b, method) for b in others), return_exceptions=True)
        return list(zip(browsers, [first, *rest], strict=True))

    async def combine(
        title: str, what: str, outcomes: list[tuple[str, object]], intro: str = "", heading: str = ""
    ) -> tuple[str, list[dict], bool]:
        """One section's (page's, task's) findings from every browser as one text, each browser under
        its own heading; its entries for the result's sections; and whether every browser failed.
        A browser that failed is reported as such. Raises Cancelled when any browser was cancelled."""
        blocks, done = [], []
        for name, outcome in outcomes:
            if isinstance(outcome, Cancelled):
                raise outcome
            failed = isinstance(outcome, BaseException)
            outcome = unwrap(outcome) if failed else outcome
            if isinstance(outcome, Cancelled):
                raise outcome
            if failed:
                logger.error("   (%s%s failed: %r)", title, in_browser(name), outcome, exc_info=outcome)
                await emit(
                    "section_failed", f"{title}{in_browser(name)} failed: {outcome!r}", title=title, browser=name
                )
                outcome = f"This {what} could not be tested{in_browser(name)}: it failed with {outcome!r}."
            blocks.append((name, outcome, failed))
            done.append({"title": title, "browser": name, "failed": failed})
        all_failed = all(failed for _, _, failed in blocks)
        if not several:
            _, text, failed = blocks[0]
            return (f"## {title}\n\n{text}" if failed else f"## {title}\n\n{intro}{text}"), done, all_failed
        body = "\n\n".join(f"### {heading}{browser_label(name)}\n\n{text}" for name, text, _ in blocks)
        return f"## {title}\n\n{intro}{body}", done, all_failed

    async def plan_targets(session: ClientSession, tools: list) -> tuple[str, list[dict]]:
        logger.info("--- planning which pages the task covers ---")
        await emit("plan_started", "Working out which pages the task covers")
        try:
            reply = await agent_loop(
                session,
                tools,
                [
                    {"role": "system", "content": BASE_PROMPT},
                    {"role": "user", "content": PLAN_PROMPT.format(url=url, task=task)},
                ],
                MAX_PLAN_STEPS,
                "plan",
            )
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001 - without a plan the task is tested in one go
            logger.error("   (the planning pass failed: %r)", e)
            await emit("plan_finished", f"Could not plan the pages ({e!r}); testing the task in one go", total=1)
            return "", []
        kind, targets = parse_plan(reply)
        if len(targets) < 2:
            await emit("plan_finished", "The task runs as one session", total=max(1, len(targets)))
            return kind, []
        if len(targets) > MAX_TARGETS:
            # dropping these quietly made a capped plan indistinguishable from a short one
            logger.warning("   (the plan listed %s pages; testing the first %s)", len(targets), MAX_TARGETS)
            await emit(
                "plan_truncated",
                f"The plan listed {len(targets)} pages; only the first {MAX_TARGETS} are tested",
                listed=len(targets),
                tested=MAX_TARGETS,
                dropped=[t["title"] for t in targets[MAX_TARGETS:]],
            )
            targets = targets[:MAX_TARGETS]
        return kind, targets

    async def run_task(
        session: ClientSession, tools: list, visual_diff: str, name: str = "", method: str = ""
    ) -> list:
        """The whole task in one conversation: the right shape when it is about a single page.
        `name` is the browser it runs in, `method` the primary's steps for the other browsers."""
        name = name or primary
        task_text = f"{browser_line(name)}Open {url} and do this: {task}"
        if compare_url:
            first = (
                "Check each thing on the reference site first, then on the site under test."
                if name == primary
                else f"The reference site was already checked in {browser_label(primary)}: test the "
                "site under test here, and open the reference site only to double-check a difference."
            )
            task_text += (
                f"\n\n{first}"
                f"\n\nAn automatic visual diff of the two pages, already checked in the browser, "
                f"found:\n{visual_diff}\n\nInclude its confirmed differences in your report; "
                "you don't need to check them again."
            )
        task_text += browser_rules(name, method)
        messages = [
            {
                "role": "system",
                "content": BASE_PROMPT + compare_rules + TASK_FACTS_RULES + COMPLETENESS_RULES
                + VISUAL_TASK_RULES + MEASURE_RULES
                + "When the task is finished, reply with a full report and no tool calls.",
            },
            {"role": "user", "content": task_text},
        ]
        await emit("section_started", f"Testing the task{in_browser(name)}", index=1, total=1, title="Task", browser=name)
        findings = await agent_loop(session, tools, messages, MAX_STEPS, tag_for("", name))
        save_progress(f"## Findings{in_browser(name)}\n\n{findings}")
        await emit("section_finished", f"Task tested{in_browser(name)}", index=1, total=1, title="Task", browser=name)
        return messages

    async def task_in_other_browsers(messages: list, visual_diff: str) -> SiteCheckResult:
        """The task, already tested in the primary browser (`messages`), in every other browser,
        each in its own conversation held to the primary's steps; then the report from all of them."""

        async def run_one(name: str, method: str) -> str:
            async with slots:
                if ctx.is_cancelled():
                    raise Cancelled()
                async with open_browser(name) as (session, tools):
                    return last_findings(await run_task(session, tools, visual_diff, name, method))

        outcomes = await in_browsers(run_one, first=last_findings(messages))
        text, done, failed = await combine("Task", "task", outcomes)
        sites = f"Tested site: {url}\nReference site: {compare_url}" if compare_url else f"Site: {url}"
        return await finish(
            [
                {
                    "role": "user",
                    "content": f"{sites}\nTask: {task}\n\nThe task was tested on its own in each "
                    "browser; the findings from each are below.\n\n" + text + "\n\n" + report_rules,
                }
            ],
            done,
            visual_diff,
            pieces=[("Task", text, failed)],
            context=sites,
        )

    async def run_targets(kind: str, targets: list[dict]) -> SiteCheckResult:
        """One conversation and one browser per page, so no page can inherit another's conclusions
        and every page gets the same step budget. The first page works out how the task is
        verified; the rest are given those steps and have to run them again here."""
        label = kind or "Page"
        total = len(targets)
        names = [f"{label} {i}: {t['title']}" for i, t in enumerate(targets, 1)]
        logger.info("The task covers %s pages, testing %s at a time", total, ctx.workers)
        # the titles replace the single "Task" the run was created with, so the page lists the pages
        await emit(
            "plan_finished",
            f"The task covers {total} pages, each tested on its own",
            total=total,
            titles=names,
        )
        system = {
            "role": "system",
            "content": BASE_PROMPT + TASK_FACTS_RULES + COMPLETENESS_RULES + VISUAL_SECTION_RULES
            + MEASURE_RULES
            + "\n\nWhen this page is done, reply with your findings for it and no tool calls: "
            "what you checked and the result of each check, every issue with its location, "
            "expected vs actual behavior and severity, and any console and network errors.",
        }

        async def run_target(i: int, target: dict, name: str, method: str) -> str:
            tag = tag_for(str(i), name)
            async with slots:
                if ctx.is_cancelled():
                    raise Cancelled()
                await emit(
                    "section_started",
                    f"{label} {i}/{total}: {target['title']}{in_browser(name)}",
                    index=i,
                    total=total,
                    title=names[i - 1],
                    browser=name,
                )
                if name == primary:
                    rules = LATER_TARGET_RULES.format(method=method) if method else FIRST_TARGET_RULES
                else:  # the same steps, in another browser
                    rules = browser_rules(name, method).lstrip("\n")
                async with open_browser(name) as (session, tools):
                    findings = await agent_loop(
                        session,
                        tools,
                        [
                            system,
                            {
                                "role": "user",
                                "content": f"Site: {url}\n{browser_line(name)}Overall task: {task}\n\n"
                                f"Test only this page now, which is {i} of {total} of its kind: "
                                f"{target['url']}\nOpen it and do the task on it.\n\n{rules}",
                            },
                        ],
                        MAX_STEPS,
                        tag,
                    )
            save_progress(f"## {names[i - 1]}{in_browser(name)}\n\n{target['url']}\n\n{findings}")
            await emit(
                "section_finished",
                f"{label} {i}/{total} done: {target['title']}{in_browser(name)}",
                index=i,
                total=total,
                title=names[i - 1],
                browser=name,
            )
            return findings

        # the first page is tested alone in the primary browser, because the steps it settles on
        # are what every other page and browser is held to; testing them alongside it would leave
        # them nothing to be held to
        try:
            first = await run_target(1, targets[0], primary, "")
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001 - reported as a failed page, like the others
            first = e
        method = extract_method(first) if isinstance(first, str) else ""
        if not method and isinstance(first, str):
            logger.warning("   (the first page wrote no %s; the rest get no steps)", METHOD_HEADING)
        jobs = [(i, t, b) for i, t in enumerate(targets, 1) for b in browsers if (i, b) != (1, primary)]
        rest = await asyncio.gather(*(run_target(i, t, b, method) for i, t, b in jobs), return_exceptions=True)
        outcome_of = {(1, primary): first, **{(i, b): o for (i, _, b), o in zip(jobs, rest, strict=True)}}

        results, done, pieces = [], [], []
        for i, (name, target) in enumerate(zip(names, targets, strict=True), 1):
            text, entries, failed = await combine(
                name, "page", [(b, outcome_of[(i, b)]) for b in browsers], intro=f"{target['url']}\n\n"
            )
            results.append(text)
            done += entries
            pieces.append((name, text, failed))

        return await finish(
            [
                {
                    "role": "user",
                    "content": f"Site: {url}\nTask: {task}\n\nEvery page below was tested on its "
                    "own, so report each one separately and never merge them: a finding about one "
                    "page says nothing about another. Give each page its own observations, and "
                    "only mark something as tested on a page where it was actually checked."
                    "\n\nFindings from each page:\n\n" + "\n\n".join(results) + "\n\n" + report_rules,
                }
            ],
            done,
            pieces=pieces,
            context=f"Site: {url}\n\nEvery page was tested on its own: report only the page you are given.",
        )

    if several:
        # alongside everything else; finish() waits for it before writing the report (an error or
        # a cancel anywhere else ends the run, and asyncio.run cancels it with its browsers)
        cross_task = asyncio.create_task(cross_browser_diff())

    if not checklist:
        visual_diff, targets, kind, messages = "", [], "", None
        async with open_browser(primary) as (session, tools):
            if compare_url:
                try:
                    visual_diff = await run_visual_diff(session, tools)
                except Cancelled:
                    raise
                except Exception as e:  # noqa: BLE001 - the task is tested without it, as in checklist runs
                    if is_rejection(e) or isinstance(e, InputRejected):
                        e = REJECTED_NOTE
                    logger.error("   (automatic visual diff failed: %s)", e)
                    visual_diff = f"The automatic visual diff could not run: {e}."
                    await emit("visual_diff_finished", visual_diff, regions=0)
            else:
                # a comparison run is already structured around its baseline, so it is left alone
                kind, targets = await plan_targets(session, tools)
            if not targets:
                messages = await run_task(session, tools, visual_diff)
        if messages is not None:
            if several:
                return await task_in_other_browsers(messages, visual_diff)
            messages.append({"role": "user", "content": report_rules})
            return await finish(messages, [{"title": "Task", "browser": primary, "failed": False}], visual_diff)
        return await run_targets(kind, targets)

    # one fresh conversation per checklist section keeps context small and stops the model from
    # skipping sections; sections run in parallel, each in its own browser, so carts and cookies
    # from one can't affect another; only each section's written findings are carried on
    preamble, sections = load_checklist(checklist)
    system = {
        "role": "system",
        "content": BASE_PROMPT + compare_rules + TASK_FACTS_RULES + COMPLETENESS_RULES
        + VISUAL_SECTION_RULES + MEASURE_RULES + "\n\n" + preamble
        + "\n\nWhen the section is "
        "done, reply with your findings for it and no tool calls: for each checklist item say "
        "whether you tested it, did not test it, or it is missing, and the result; list every "
        "issue with its location, expected vs actual behavior and severity; list console "
        "and network errors.",
    }
    logger.info("Testing %s sections in %s browser(s), %s at a time", len(sections), len(browsers), ctx.workers)

    async def run_section(i: int, section: str) -> tuple[str, list[dict], bool]:
        """The section in every browser, the primary first; (findings, sections entries, all failed)."""
        title = section_title(section)
        total = len(sections)
        baseline = ""  # with a reference site: its findings, tested once, in the primary browser

        async def run_one(name: str, method: str) -> str:
            tag = tag_for(str(i), name)
            async with slots:
                if ctx.is_cancelled():
                    raise Cancelled()
                await emit(
                    "section_started", f"Section {i}/{total}: {title}{in_browser(name)}",
                    index=i, total=total, title=title, browser=name,
                )  # fmt: skip
                async with open_browser(name) as (session, tools):
                    findings = await test_section(session, tools, name, method, tag)
            save_progress(f"## {title}{in_browser(name)}\n\n{findings}")
            await emit(
                "section_finished", f"Section {i}/{total} done: {title}{in_browser(name)}",
                index=i, total=total, title=title, browser=name,
            )  # fmt: skip
            return findings

        async def test_section(session: ClientSession, tools: list, name: str, method: str, tag: str) -> str:
            nonlocal baseline
            rules = browser_rules(name, method)
            if not compare_url:
                return await agent_loop(
                    session,
                    tools,
                    [
                        system,
                        {
                            "role": "user",
                            "content": f"Site: {url}\n{browser_line(name)}Overall task: {task}\n\n"
                            f"Test only this checklist section now, starting by opening {url}.\n\n{section}"
                            f"{rules}",
                        },
                    ],
                    MAX_STEPS,
                    tag,
                )
            if name == primary:
                # the reference site is tested first so its findings can serve as the baseline; the
                # other browsers compare against the same baseline instead of testing it again
                logger.info("%s--- reference site ---", prefix(tag))
                baseline = await agent_loop(
                    session,
                    tools,
                    [
                        system,
                        {
                            "role": "user",
                            "content": f"Site: {compare_url} (reference site, the expected behavior)\n"
                            f"{browser_line(name)}Overall task: {task}\n\nTest only this checklist section "
                            "on the reference site now. Your findings will be the baseline the other site "
                            "is compared against, so describe what you see in detail. Start by opening "
                            f"{compare_url}.\n\n{section}",
                        },
                    ],
                    MAX_STEPS,
                    tag,
                )
                save_progress(f"## {title}: reference site ({compare_url})\n\n{baseline}")
            logger.info("%s--- tested site ---", prefix(tag))
            return await agent_loop(
                session,
                tools,
                [
                    system,
                    {
                        "role": "user",
                        "content": f"Site: {url} (site under test)\nReference site: {compare_url}\n"
                        f"{browser_line(name)}Overall task: {task}\n\nTest only this checklist section on "
                        f"the site under test now, starting by opening {url}. Check the same items in the "
                        "same way as the baseline below. You may open the reference site again to "
                        f"double-check a difference.\n\n{section}\n\nBaseline findings from the reference "
                        f"site:\n{baseline or '(not available: the reference site could not be tested)'}"
                        "\n\nIn your findings, compare every item with the baseline and say whether it "
                        "is the same or different. For each difference give its location, the reference "
                        "behavior, the tested behavior and severity (critical, high, medium or low). Also "
                        f"list issues present on both sites.{rules}",
                    },
                ],
                MAX_STEPS,
                tag,
            )

        outcomes = await in_browsers(run_one)
        if not compare_url:
            return await combine(title, "section", outcomes)
        if not several:
            intro = f"### Reference site ({compare_url})\n\n{baseline}\n\n### Tested site ({url})\n\n"
            return await combine(title, "section", outcomes, intro=intro)
        intro = f"### Reference site ({compare_url}, in {browser_label(primary)})\n\n{baseline}\n\n"
        return await combine(title, "section", outcomes, intro=intro, heading=f"Tested site ({url}) in ")

    async def visual_diff_job() -> str:
        # takes a worker slot like a section, since it drives its own browser and model calls
        async with slots:
            async with open_browser(primary) as (session, tools):
                return f"## Automatic visual diff\n\n{await run_visual_diff(session, tools)}"

    # the visual diff goes first because it is long; slots are handed out in this order
    names = [section_title(s) for s in sections]
    jobs = [run_section(i, s) for i, s in enumerate(sections, 1)]
    if compare_url:
        names.insert(0, VISUAL_DIFF_TITLE)
        jobs.insert(0, visual_diff_job())
    # a section that crashes is reported as failed instead of stopping the others
    results, done, pieces = [], [], []
    for name, outcome in zip(names, await asyncio.gather(*jobs, return_exceptions=True), strict=True):
        if isinstance(outcome, Cancelled):
            raise outcome
        failed = isinstance(outcome, BaseException)
        # the MCP client's task groups wrap a section's error; report the error itself
        outcome = unwrap(outcome) if failed else outcome
        if isinstance(outcome, Cancelled):
            raise outcome
        if failed:
            logger.error("   (%s failed: %r)", name, outcome, exc_info=outcome)
            await emit("section_failed", f"{name} failed: {outcome!r}", title=name)
            outcome = f"## {name}\n\nThis section could not be tested: it failed with {outcome!r}."
            entries = [{"title": name, "browser": b, "failed": True} for b in browsers]
            if name == VISUAL_DIFF_TITLE:
                entries = entries[:1]
        elif isinstance(outcome, tuple):  # a section, from every browser
            outcome, entries, failed = outcome
        else:  # the visual diff, in the primary browser
            entries = [{"title": name, "browser": primary, "failed": False}]
        results.append(outcome)
        done += entries
        pieces.append((name, outcome, failed))

    sites = f"Tested site: {url}\nReference site: {compare_url}" if compare_url else f"Site: {url}"
    visual_diff = results[0] if compare_url else ""
    return await finish(
        [
            {
                "role": "user",
                "content": f"{sites}\nTask: {task}\n\nTesting rules and scope:\n{preamble}\n\n"
                "Findings from each checklist section:\n\n" + "\n\n".join(results)
                + "\n\n" + report_rules,
            }
        ],
        done,
        visual_diff,
        pieces=pieces,
        context=f"{sites}\n\nTesting rules and scope:\n{preamble}",
    )
