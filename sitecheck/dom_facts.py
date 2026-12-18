"""Facts about a page area read from the page code, so a UI bug says what changed in numbers.

The visual diff finds *where* the tested page differs from the reference; this reads the elements in
that area on both sites (position, size, a few computed styles) and compares them: a gap between
neighbours that changed (8 px -> 0 px), an element that grew or shrank, a colour or border that
changed, an element that is missing. No model is involved, so it cannot misread an image.

Positions and sizes are read to 1/100 px. Comparing two sites, they are rounded to whole pixels as
before; comparing the same page in two browsers (`exact`), they are compared as the browsers laid
them out, so a box that sits in the same place in both is the same, however its pixels were drawn.
"""

import json
import math
import re

MAX_ELEMENTS = 150  # elements read per area (a full-width area holds many)
MAX_FACTS = 8  # facts kept per UI bug
MIN_DIFF_PX = 2  # a position, size or gap difference below this is rendering noise
# the same in exact layout values: two browsers that lay a box out less than 1 px apart drew the
# same layout (they keep positions in 1/64 and 1/60 px and round each its own way when painting)
EXACT_MIN_DIFF_PX = 1.0
MAX_NEIGHBOUR_GAP = 80  # px; elements further apart than this are not neighbours
COLOUR_TOLERANCE = 8  # per rgb channel; closer colours are the same colour rendered differently
STYLE_LABELS = {
    "color": "text colour",
    "background": "background",
    "border": "border",
    "font": "font",
    "radius": "corner radius",
}

# runs in the page: visible elements whose centre lies in the area, with their page position, size
# and the styles that make up how they look; only elements that show something of their own
# (text, a control, an image or icon) so a wrapper does not hide what is inside it
_ELEMENTS_JS = """() => {
  const R = {x1: %d, y1: %d, x2: %d, y2: %d};
  const SHOWN = ['a', 'button', 'input', 'select', 'textarea', 'img', 'svg', 'video', 'canvas'];
  // every colour as plain rgb, whatever notation the CSS uses (rgb, hex, oklch...), via a 1 px canvas
  const cv = document.createElement('canvas').getContext('2d', {willReadFrequently: true});
  cv.canvas.width = cv.canvas.height = 1;
  const rgb = c => {
    cv.clearRect(0, 0, 1, 1); cv.fillStyle = '#000'; cv.fillStyle = c; cv.fillRect(0, 0, 1, 1);
    const d = cv.getImageData(0, 0, 1, 1).data;
    return d[3] === 0 ? 'transparent' : `rgb(${d[0]}, ${d[1]}, ${d[2]})` + (d[3] < 255 ? ` alpha ${Math.round(d[3] / 2.55)}%%` : '');
  };
  const out = [];
  for (const el of document.querySelectorAll('body *')) {
    const tag = el.tagName.toLowerCase();
    if (tag !== 'svg' && el.closest('svg')) continue;
    const r = el.getBoundingClientRect();
    // 2 px or less: nothing a visitor sees (screen-reader-only text is 1x1 px)
    if (r.width <= 2 || r.height <= 2) continue;
    const x = r.left + scrollX, y = r.top + scrollY, cx = x + r.width / 2, cy = y + r.height / 2;
    if (cx < R.x1 || cx > R.x2 || cy < R.y1 || cy > R.y2) continue;
    const s = getComputedStyle(el);
    if (s.visibility === 'hidden' || s.display === 'none' || parseFloat(s.opacity) === 0) continue;
    // clipped away: screen-reader-only text that takes up space but shows nothing
    if (s.clip === 'rect(0px, 0px, 0px, 0px)' || /inset\\(50%%/.test(s.clipPath)) continue;
    const own = [...el.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent.trim()).join(' ').trim();
    if (!own && !SHOWN.includes(tag)) continue;
    // fixed overlays (cookie banners, chat and accessibility widgets) float over the page and are
    // not part of its layout; their place depends on the scroll position
    let fixed = false;
    for (let a = el; a && a !== document.body; a = a.parentElement) {
      if (getComputedStyle(a).position === 'fixed') { fixed = true; break; }
    }
    if (fixed) continue;
    const name = (el.getAttribute('aria-label') || el.getAttribute('alt') || el.getAttribute('title')
      || el.getAttribute('placeholder') || own || (tag === 'input' ? el.type : '') || '').replace(/\\s+/g, ' ').trim().slice(0, 60);
    const borderColour = rgb(s.borderTopColor);
    const border = parseFloat(s.borderTopWidth) && s.borderTopStyle !== 'none' && borderColour !== 'transparent'
      ? s.borderTopWidth + ' ' + s.borderTopStyle + ' ' + borderColour : 'none';
    const cent = v => Math.round(v * 100) / 100;
    out.push({tag, name, x: cent(x), y: cent(y), w: cent(r.width), h: cent(r.height), style: {
      color: rgb(s.color), background: rgb(s.backgroundColor), border,
      font: s.fontSize + ' ' + s.fontWeight,
      // 9999px and 3.4e7px both mean a pill or circle
      radius: parseFloat(s.borderTopLeftRadius) >= Math.min(r.width, r.height) / 2 ? 'fully round' : s.borderTopLeftRadius}});
    if (out.length >= %d) break;
  }
  return JSON.stringify(out);
}"""


def elements_js(rect: list[int]) -> str:
    """The browser_evaluate function that reads the elements in a page area (x1, y1, x2, y2)."""
    x1, y1, x2, y2 = (int(v) for v in rect)
    return _ELEMENTS_JS % (x1, y1, x2, y2, MAX_ELEMENTS)


def parse_elements(text: str) -> list[dict] | None:
    """The element list from a browser_evaluate result (Playwright MCP wraps it in Markdown)."""
    body = text.split("### Result", 1)[-1].split("###", 1)[0].strip()
    body = re.sub(r"^```\w*\s*|\s*```$", "", body)
    try:
        value = json.loads(body)
        if isinstance(value, str):
            value = json.loads(value)
    except ValueError:
        return None
    return value if isinstance(value, list) else None


def _whole(elements: list[dict]) -> list[dict]:
    """Positions and sizes rounded to whole pixels (halves up, as the page's Math.round did)."""
    return [{**el, **{k: int(math.floor(el[k] + 0.5)) for k in ("x", "y", "w", "h")}} for el in elements]


def _px(value: float) -> str:
    """107.09 -> "107.09", 21.0 -> "21"."""
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _label(el: dict) -> str:
    kind = {"a": "link", "img": "image", "svg": "icon", "input": "input"}.get(el["tag"], el["tag"])
    return f'{kind} "{el["name"]}"' if el["name"] else kind


def _same_style(a: str | None, b: str | None) -> bool:
    """Equal, treating colours a few shades apart as the same colour."""
    if a == b:
        return True
    na, nb = re.findall(r"\d+(?:\.\d+)?", a or ""), re.findall(r"\d+(?:\.\d+)?", b or "")
    words_a, words_b = re.sub(r"[\d.]+", "#", a or ""), re.sub(r"[\d.]+", "#", b or "")
    return (
        words_a == words_b
        and len(na) == len(nb)
        and all(abs(float(x) - float(y)) <= COLOUR_TOLERANCE for x, y in zip(na, nb, strict=True))
    )


def _match(ref: list[dict], test: list[dict]) -> list[tuple[dict, dict]]:
    """Pairs elements by tag and name, in page order for repeats."""
    pool: dict[tuple, list[dict]] = {}
    for el in test:
        pool.setdefault((el["tag"], el["name"]), []).append(el)
    pairs = []
    for el in ref:
        same = pool.get((el["tag"], el["name"]))
        if same:
            pairs.append((el, same.pop(0)))
    return pairs


def _gap(a: dict, b: dict) -> tuple[str, int] | None:
    """The gap from a to its neighbour b: ("right", px) or ("below", px), when they are neighbours."""
    v_overlap = min(a["y"] + a["h"], b["y"] + b["h"]) - max(a["y"], b["y"])
    h_overlap = min(a["x"] + a["w"], b["x"] + b["w"]) - max(a["x"], b["x"])
    if v_overlap > min(a["h"], b["h"]) / 2 and 0 <= b["x"] - (a["x"] + a["w"]) <= MAX_NEIGHBOUR_GAP:
        return "right", b["x"] - (a["x"] + a["w"])
    if h_overlap > min(a["w"], b["w"]) / 2 and 0 <= b["y"] - (a["y"] + a["h"]) <= MAX_NEIGHBOUR_GAP:
        return "below", b["y"] - (a["y"] + a["h"])
    return None


def compare(
    ref: list[dict],
    test: list[dict],
    exact: bool = False,
    sides: tuple[str, str] = ("on the reference", "on the tested site"),
) -> list[tuple[str, float, str]]:
    """What changed between the same area on the reference and the tested site, most telling first:
    gaps between neighbours, then sizes, then styles, then elements only one side has. Each fact is
    (kind, px changed, text); kind is "gap", "size", "style" or "only". `exact` compares the layout
    to 1/100 px (the same page in two browsers) instead of in whole pixels; `sides` names the two."""
    if not exact:
        ref, test = _whole(ref), _whole(test)
    min_diff = EXACT_MIN_DIFF_PX if exact else MIN_DIFF_PX
    on_ref, on_test = sides
    pairs = _match(ref, test)
    gaps, sizes, styles = [], [], []
    for i, (ra, ta) in enumerate(pairs):
        # the nearest neighbour to the right and below, on the reference
        best: dict[str, tuple[int, int]] = {}
        for j, (rb, _) in enumerate(pairs):
            if i != j and (found := _gap(ra, rb)) and found[1] < best.get(found[0], (10**6,))[0]:
                best[found[0]] = (found[1], j)
        for side, (ref_gap, j) in best.items():
            tb = pairs[j][1]
            test_gap = (tb["x"] - (ta["x"] + ta["w"])) if side == "right" else (tb["y"] - (ta["y"] + ta["h"]))
            if abs(test_gap - ref_gap) >= min_diff:
                where = "and" if side == "right" else "and, below it,"
                gaps.append(
                    (
                        round(abs(test_gap - ref_gap), 2),
                        f"Gap between {_label(ra)} {where} {_label(pairs[j][0])}: {_px(ref_gap)} px "
                        f"{on_ref}, {_px(test_gap)} px {on_test}",
                    )
                )
        grew = max(abs(ra["w"] - ta["w"]), abs(ra["h"] - ta["h"]))
        if grew >= min_diff:
            sizes.append(
                (
                    "size",
                    round(grew, 2),
                    f"{_label(ra)}: {_px(ra['w'])}x{_px(ra['h'])} px {on_ref}, "
                    f"{_px(ta['w'])}x{_px(ta['h'])} px {on_test}",
                )
            )
        for key, name in STYLE_LABELS.items():
            if not _same_style(ra["style"].get(key), ta["style"].get(key)):
                styles.append(
                    ("style", 0, f"{_label(ra)} {name}: {ra['style'].get(key)} {on_ref}, {ta['style'].get(key)} {on_test}")
                )
    paired_ref = {id(r) for r, _ in pairs}
    paired_test = {id(t) for _, t in pairs}
    only = [("only", 0, f"{_label(e)} is {on_ref} only") for e in ref if id(e) not in paired_ref and e["name"]]
    only += [("only", 0, f"{_label(e)} is {on_test} only") for e in test if id(e) not in paired_test and e["name"]]
    # the biggest change in spacing first, then in size: that is what a reader notices
    ordered = [("gap", d, text) for d, text in sorted(gaps, key=lambda g: -g[0])]
    sizes.sort(key=lambda f: -f[1])
    return (ordered + sizes + styles + only)[:MAX_FACTS]
