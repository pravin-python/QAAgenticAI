"""Pixel diff of two full-page screenshots, reported as separate changed regions."""

import base64
import difflib
import io
import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageChops

PIXEL_THRESHOLD = 32  # channel difference at or below this counts as equal (antialiasing, compression)
ROW_KEY_WIDTH = 120  # each pixel row is reduced to this many blocks when lining up the two pages
MIN_ANCHOR_ROWS = 40  # matching rows needed in a row before they are used to line the pages up
CELL = 32  # grid cell size in px used to group changed pixels into regions
CELL_THRESHOLD = 0.02  # share of changed pixels for a cell to count as changed
CELL_GAP = 2  # changed cells this many cells apart are joined into one region (words in a line)
PADDING = 40  # px of context added around each region
MIN_CHANGED_PIXELS = 100  # regions with fewer changed pixels are treated as noise
PREVIEW_MAX_WIDTH = 1600  # crops wider than this are scaled down before being sent to the model
MIN_SHIFT_PX = 2  # a smaller measured offset is rendering noise, not a moved element
SHIFT_RESIDUAL = 0.4  # moved back by the offset, at most this share of the changed pixels may remain
BIG_SHIFT_PX = 8  # a layout shift (or height or spacing change) this large is a medium UI bug, a smaller one low
FACTS_MARGIN = 60  # px read above and below a height-changed area, so its neighbours' gaps are measured


def align_rows(ref: Image.Image, test: Image.Image) -> tuple[Image.Image, Image.Image, list[tuple]]:
    """Lines up matching pixel rows, so content added or removed in one place doesn't make
    everything below it look different; unmatched rows face blank space in the other image.
    Also returns the layout, (aligned y, ref y1, ref y2, test y1, test y2) per block, for page_y()."""

    def rows(image: Image.Image) -> list[bytes]:
        # rows are matched on a coarse version (16 px blocks, 8 shades), so small rendering
        # differences such as a re-encoded image don't stop identical layout from lining up
        data = image.convert("L").resize((ROW_KEY_WIDTH, image.height), Image.BOX).point(lambda p: p >> 5).tobytes()
        return [data[y * ROW_KEY_WIDTH : (y + 1) * ROW_KEY_WIDTH] for y in range(image.height)]

    # only long runs of matching rows are used as anchors; short matches inside a changed block
    # would slice it into stripes, so everything between two anchors is kept as one solid block
    blocks, i0, j0 = [], 0, 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, rows(ref), rows(test), autojunk=False).get_opcodes():
        if tag == "equal" and i2 - i1 >= MIN_ANCHOR_ROWS:
            if i1 > i0 or j1 > j0:
                blocks.append((i0, i1, j0, j1))
            blocks.append((i1, i2, j1, j2))
            i0, j0 = i2, j2
    if i0 < ref.height or j0 < test.height:
        blocks.append((i0, ref.height, j0, test.height))

    height = sum(max(i2 - i1, j2 - j1) for i1, i2, j1, j2 in blocks)
    aligned_ref = Image.new("RGB", (ref.width, height), "white")
    aligned_test = Image.new("RGB", (test.width, height), "white")
    y, layout = 0, []
    for i1, i2, j1, j2 in blocks:
        if i2 > i1:
            aligned_ref.paste(ref.crop((0, i1, ref.width, i2)), (0, y))
        if j2 > j1:
            aligned_test.paste(test.crop((0, j1, test.width, j2)), (0, y))
        layout.append((y, i1, i2, j1, j2))
        y += max(i2 - i1, j2 - j1)
    return aligned_ref, aligned_test, layout


def page_y(layout: list[tuple], y: int, tested: bool) -> int:
    """The page y of an aligned row on one site (rows facing inserted blank space map to its edge)."""
    for start, i1, i2, j1, j2 in reversed(layout):
        if y >= start:
            first, last = (j1, j2) if tested else (i1, i2)
            return min(first + (y - start), last)
    return y


def center_crop(image: Image.Image, width: int) -> Image.Image:
    # centered layouts shift by half the width difference (e.g. a scrollbar), so cut both sides
    left = (image.width - width) // 2
    return image.crop((left, 0, left + width, image.height))


def changed_boxes(mask: Image.Image) -> list[tuple[int, int, int, int]]:
    """Groups changed pixels into padded bounding boxes using a coarse grid and flood fill."""
    cols, rows = -(-mask.width // CELL), -(-mask.height // CELL)
    grid = mask.resize((cols, rows), Image.BOX).load()  # each cell holds its average, 0-255
    hot = {(x, y) for y in range(rows) for x in range(cols) if grid[x, y] > 255 * CELL_THRESHOLD}

    boxes = []
    while hot:
        stack, cells = [hot.pop()], []
        while stack:
            x, y = stack.pop()
            cells.append((x, y))
            for dx in range(-CELL_GAP, CELL_GAP + 1):
                for dy in range(-CELL_GAP, CELL_GAP + 1):
                    if (x + dx, y + dy) in hot:
                        hot.remove((x + dx, y + dy))
                        stack.append((x + dx, y + dy))
        xs, ys = [c[0] for c in cells], [c[1] for c in cells]
        boxes.append(
            (
                max(0, min(xs) * CELL - PADDING),
                max(0, min(ys) * CELL - PADDING),
                min(mask.width, (max(xs) + 1) * CELL + PADDING),
                min(mask.height, (max(ys) + 1) * CELL + PADDING),
            )
        )

    # padding can make neighbouring boxes overlap, so merge until none do
    merged = True
    while merged:
        merged = False
        for i, a in enumerate(boxes):
            for b in boxes[i + 1 :]:
                if a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]:
                    boxes.remove(a)
                    boxes.remove(b)
                    boxes.append((min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])))
                    merged = True
                    break
            if merged:
                break
    return sorted(boxes, key=lambda b: (b[1], b[0]))


def measure_shift(ref: Image.Image, test: Image.Image) -> dict | None:
    """How far the tested crop's content is moved against the reference (phase correlation), when
    moving it back explains most of the difference: a layout shift a model cannot see by eye.

    dx > 0: moved right on the tested site, dy > 0: moved down. None when the content differs
    rather than moves, or the offset is too small to matter.
    """
    a = np.asarray(ref.convert("L"), dtype=float)
    b = np.asarray(test.convert("L"), dtype=float)
    if a.shape != b.shape or min(a.shape) < 16:
        return None
    cross = np.fft.fft2(a - a.mean()).conj() * np.fft.fft2(b - b.mean())
    corr = np.fft.ifft2(cross / (np.abs(cross) + 1e-9)).real
    dy, dx = (int(v) for v in np.unravel_index(np.argmax(corr), corr.shape))
    h, w = a.shape
    dy, dx = dy - h if dy > h // 2 else dy, dx - w if dx > w // 2 else dx
    if max(abs(dx), abs(dy)) < MIN_SHIFT_PX:
        return None

    def changed(x: int, y: int) -> float:
        r = a[max(0, -y) : h - max(0, y), max(0, -x) : w - max(0, x)]
        t = b[max(0, y) : h - max(0, -y), max(0, x) : w - max(0, -x)]
        return float((np.abs(r - t) > PIXEL_THRESHOLD).mean()) if r.size else 1.0

    before, after = changed(0, 0), changed(dx, dy)
    if not before or after > before * SHIFT_RESIDUAL:
        return None
    return {"dx": dx, "dy": dy, "changed_before": round(before * 100, 1), "changed_after": round(after * 100, 1)}


def describe_shift(shift: dict) -> str:
    """'moved 12 px up and 2 px left' for a measured shift."""
    parts = []
    if shift["dy"]:
        parts.append(f"{abs(shift['dy'])} px {'down' if shift['dy'] > 0 else 'up'}")
    if shift["dx"]:
        parts.append(f"{abs(shift['dx'])} px {'right' if shift['dx'] > 0 else 'left'}")
    return "moved " + " and ".join(parts)


def crop_white(image: Image.Image, box: tuple[int, int, int, int]) -> Image.Image:
    """A crop that may reach past the image's edges, padded with white instead of black."""
    out = Image.new("RGB", (box[2] - box[0], box[3] - box[1]), "white")
    x1, y1 = max(0, box[0]), max(0, box[1])
    x2, y2 = min(image.width, box[2]), min(image.height, box[3])
    if x2 > x1 and y2 > y1:
        out.paste(image.crop((x1, y1, x2, y2)), (x1 - box[0], y1 - box[1]))
    return out


def side_by_side(ref: Image.Image, test: Image.Image, mask: Image.Image) -> Image.Image:
    """reference | tested | tested with the changed pixels in red."""
    highlight = Image.composite(Image.blend(test, Image.new("RGB", test.size, (255, 0, 0)), 0.6), test, mask)
    side = Image.new("RGB", (test.width * 3 + 20, test.height), "white")
    for i, part in enumerate((ref, test, highlight)):
        side.paste(part, (i * (test.width + 10), 0))
    return side


def inner_changes(name: str, r: Image.Image, t: Image.Image, shift: dict, out_dir: Path) -> list[dict]:
    """The spots of a moved area that still differ once the move is undone: an element inside it
    whose spacing, size or style changed (e.g. a gap that closed), which the move would hide."""
    dx, dy = shift["dx"], shift["dy"]
    # the tested crop moved back onto the reference's coordinates
    back = crop_white(t, (dx, dy, dx + t.width, dy + t.height))
    a = np.asarray(r.convert("L"), dtype=float)
    b = np.asarray(back.convert("L"), dtype=float)
    changed = np.abs(a - b) > PIXEL_THRESHOLD
    # rows and columns the move pushed out of the crop have nothing to compare with
    h, w = changed.shape
    changed[: max(0, -dy)], changed[h - max(0, dy) :] = False, False
    changed[:, : max(0, -dx)], changed[:, w - max(0, dx) :] = False, False
    mask = Image.fromarray((changed * 255).astype("uint8"), "L")
    found = []
    for box in changed_boxes(mask):
        pixels = mask.crop(box).histogram()[255]
        if pixels < MIN_CHANGED_PIXELS:
            continue
        inner = f"{name}_inner_{len(found) + 1}"
        side_by_side(r.crop(box), back.crop(box), mask.crop(box)).save(out_dir / f"{inner}.png")
        # plain crops for the model, which reads the red of the changes panel as the site's colour
        r.crop(box).save(out_dir / f"{inner}_reference.png")
        back.crop(box).save(out_dir / f"{inner}_tested.png")
        found.append({"name": inner, "box": box, "changed_pixels": pixels})
    return found


def severity_for(px: int) -> str:
    return "medium" if abs(px) >= BIG_SHIFT_PX else "low"


def height_changes(
    layout: list[tuple], ref: Image.Image, test: Image.Image, ref_left: int, test_left: int, out_dir: Path
) -> list[dict]:
    """Full-width areas whose height differs between the sites: added or removed space (a margin or
    padding that grew) or content that got taller or shorter. Row alignment lines these up with
    blank rows so the rest of the page still compares, which also hides them from the pixel diff:
    white space that grew compares as white against white. Read from the alignment itself."""
    found = []
    for _start, i1, i2, j1, j2 in layout:
        ref_h, test_h = i2 - i1, j2 - j1
        delta = test_h - ref_h
        if abs(delta) < MIN_SHIFT_PX:
            continue
        name = f"height_{len(found) + 1:02d}"
        r = crop_white(ref, (0, i1 - PADDING, ref.width, i2 + PADDING))
        t = crop_white(test, (0, j1 - PADDING, test.width, j2 + PADDING))
        side = Image.new("RGB", (r.width + t.width + 10, max(r.height, t.height)), "white")
        side.paste(r, (0, 0))
        side.paste(t, (r.width + 10, 0))
        side.save(out_dir / f"{name}.png")
        r.save(out_dir / f"{name}_reference.png")
        t.save(out_dir / f"{name}_tested.png")
        direction = "down" if delta > 0 else "up"
        found.append(
            {
                "kind": "height_changed",
                "title": f"Section height changed: {abs(delta)} px {'taller' if delta > 0 else 'shorter'}",
                "measured": (
                    f"This full-width page area is {ref_h} px tall on the reference site and {test_h} px "
                    f"on the tested site (added or removed space, or content that changed height), so "
                    f"everything below it is {abs(delta)} px further {direction}."
                ),
                "location": f"y {i1}-{i2} px on the reference page (y {j1}-{j2} on the tested page)",
                "dx": 0,
                "dy": delta,
                "severity": severity_for(delta),
                "image": f"{name}.png",
                "reference_image": f"{name}_reference.png",
                "tested_image": f"{name}_tested.png",
                "region": name,
                "reference_rect": [ref_left, i1 - FACTS_MARGIN, ref_left + ref.width, i2 + FACTS_MARGIN],
                "tested_rect": [test_left, j1 - FACTS_MARGIN, test_left + test.width, j2 + FACTS_MARGIN],
                "facts": [],
                "sort_y": i1,
            }
        )
    return found


def layout_bugs(regions: list[dict], heights: list[dict] = ()) -> list[dict]:
    """The UI bugs the visual diff measured, in page order: every layout shift, every spot inside a
    moved area that still differs once the move is undone, every full-width height change, and,
    as candidates (`qualify`), every other changed area: those become UI bugs only when their page
    facts show a gap, position or size change (see qualify_spacing). Measured, not judged by a model."""
    bugs = list(heights)
    for region in sorted(regions, key=lambda r: (r["box"][1], r["box"][0])):
        shift = region.get("shift")
        x1, y1, x2, y2 = region["box"]
        if not shift:
            bugs.append(
                {
                    "kind": "spacing_changed",
                    "qualify": True,
                    "title": "Spacing or size changed",
                    "measured": (
                        f"{region['percent']}% of this page area differs from the reference site; the "
                        "page code shows elements here changed their spacing, position or size."
                    ),
                    "location": f"x {x1}-{x2}, y {y1}-{y2} px on the reference page",
                    "dx": 0,
                    "dy": 0,
                    "severity": "low",
                    "image": f"{region['name']}.png",
                    "reference_image": f"{region['name']}_reference.png",
                    "tested_image": f"{region['name']}_tested.png",
                    "region": region["name"],
                    "reference_rect": region.get("reference_rect"),
                    "tested_rect": region.get("tested_rect"),
                    "facts": [],
                    "sort_y": y1,
                }
            )
            continue
        moved = describe_shift(shift)
        bugs.append(
            {
                "kind": "layout_shift",
                "title": f"Layout shift: content {moved}",
                "measured": (
                    f"This page area shows the same content as the reference site, {moved}. "
                    f"{shift['changed_before']}% of the area differs; with the move undone "
                    f"{shift['changed_after']}% still does."
                ),
                "location": f"x {x1}-{x2}, y {y1}-{y2} px on the reference page",
                "dx": shift["dx"],
                "dy": shift["dy"],
                "severity": severity_for(max(abs(shift["dx"]), abs(shift["dy"]))),
                "image": f"{region['name']}.png",
                "reference_image": f"{region['name']}_reference.png",
                "tested_image": f"{region['name']}_tested.png",
                "region": region["name"],
                "facts": [],
                "sort_y": y1,
            }
        )
        for inner in shift.get("inner", []):
            ix1, iy1, ix2, iy2 = inner["box"]
            bugs.append(
                {
                    "kind": "changed_in_moved_area",
                    "title": "Spacing, size or style changed inside a moved area",
                    "measured": (
                        f"With this area's move ({moved.removeprefix('moved ')}) undone, this spot still differs "
                        "from the reference site: an element here changed its spacing, size or "
                        f"style ({inner['changed_pixels']} px differ)."
                    ),
                    "location": f"x {x1 + ix1}-{x1 + ix2}, y {y1 + iy1}-{y1 + iy2} px on the reference page",
                    "dx": 0,
                    "dy": 0,
                    "severity": "medium",
                    "image": f"{inner['name']}.png",
                    "reference_image": f"{inner['name']}_reference.png",
                    "tested_image": f"{inner['name']}_tested.png",
                    "region": region["name"],
                    # where the spot is on each site's page, for reading its elements (dom_facts)
                    "reference_rect": inner.get("reference_rect"),
                    "tested_rect": inner.get("tested_rect"),
                    "facts": [],
                    "sort_y": y1 + iy1,
                }
            )
    return number_bugs(bugs)


def number_bugs(bugs: list[dict]) -> list[dict]:
    """Page order and UI-01, UI-02... ids (again after candidates are dropped)."""
    bugs = sorted(bugs, key=lambda b: b.get("sort_y", 0))
    for n, bug in enumerate(bugs, start=1):
        bug["id"] = f"UI-{n:02d}"
    return bugs


def qualify_spacing(bugs: list[dict], every: bool = False) -> list[dict]:
    """Drops the candidate areas whose page facts show no gap, position or size change (a change of
    text, colour or image only is left to the model's findings), sets the severity of the ones
    kept from their largest change, and numbers the list again.

    `every`: hold every measured bug to its page facts, not only the candidates, and keep one whose
    facts show an element on one side only. For the same page in two browsers, where pixels differ
    over an unchanged layout whenever the browsers draw text or round positions differently: a
    shift or a height change with no element moved, resized or missing behind it is that."""
    def area(bug: dict) -> int:
        r = bug.get("reference_rect")
        return (r[2] - r[0]) * (r[3] - r[1]) if r else 10**12

    kept, seen = [], set()
    # overlapping areas can read the same elements: each fact is kept once, on the smallest area
    # that has it (the most precise location); the list is put back in page order after
    for bug in sorted(bugs, key=area):
        pairs = list(zip(bug.get("facts", []), bug.get("fact_changes", [(None, 0)] * len(bug.get("facts", []))), strict=False))
        pairs = [(text, change) for text, change in pairs if text not in seen]
        seen.update(text for text, _ in pairs)
        bug["facts"] = [text for text, _ in pairs]
        bug["fact_changes"] = [change for _, change in pairs if change[0] is not None]
        if every or bug.get("qualify"):
            spacing = [d for kind, d in bug.get("fact_changes", []) if kind in ("gap", "size")]
            missing = every and any(kind == "only" for kind, _ in bug.get("fact_changes", []))
            if not spacing and not missing:
                continue
            bug["severity"] = severity_for(max(spacing)) if spacing else "medium"
            bug.pop("qualify", None)
        kept.append(bug)
    return number_bugs(kept)


def diff_pages(reference: Path, tested: Path, out_dir: Path) -> dict:
    """Saves reference, tested and side-by-side crops for every changed region of the page."""
    ref = Image.open(reference).convert("RGB")
    test = Image.open(tested).convert("RGB")
    info = {"reference_size": ref.size, "tested_size": test.size}
    width = min(ref.width, test.width)
    ref_left, test_left = (ref.width - width) // 2, (test.width - width) // 2
    ref_page, test_page = center_crop(ref, width), center_crop(test, width)
    ref, test, layout = align_rows(ref_page, test_page)
    mask = ImageChops.difference(ref, test).convert("L").point(lambda p: 255 if p > PIXEL_THRESHOLD else 0)

    def rect(box: tuple, tested: bool, dx: int = 0, dy: int = 0) -> list[int]:
        """An aligned-image box as a page area on one site (page coordinates, for dom_facts)."""
        left = test_left if tested else ref_left
        return [
            box[0] + dx + left,
            page_y(layout, box[1] + dy, tested),
            box[2] + dx + left,
            page_y(layout, box[3] + dy, tested),
        ]

    out_dir.mkdir(parents=True, exist_ok=True)
    regions = []
    for box in changed_boxes(mask):
        changed = mask.crop(box).histogram()[255]
        if changed < MIN_CHANGED_PIXELS:
            continue
        r, t = ref.crop(box), test.crop(box)
        name = f"region_{len(regions) + 1:02d}"
        side_by_side(r, t, mask.crop(box)).save(out_dir / f"{name}.png")
        r.save(out_dir / f"{name}_reference.png")
        t.save(out_dir / f"{name}_tested.png")
        shift = measure_shift(r, t)
        if shift:
            shift["inner"] = inner_changes(name, r, t, shift, out_dir)
            for inner in shift["inner"]:
                ix1, iy1, ix2, iy2 = inner["box"]
                spot = (box[0] + ix1, box[1] + iy1, box[0] + ix2, box[1] + iy2)
                inner["reference_rect"] = rect(spot, False)
                inner["tested_rect"] = rect(spot, True, shift["dx"], shift["dy"])
        regions.append(
            {
                "name": name,
                "box": box,
                "changed_pixels": changed,
                "percent": round(changed / ((box[2] - box[0]) * (box[3] - box[1])) * 100, 1),
                "shift": shift,
                "reference": out_dir / f"{name}_reference.png",
                "tested": out_dir / f"{name}_tested.png",
                "reference_rect": rect(box, False),
                "tested_rect": rect(box, True),
            }
        )
    # what was measured per region, for the report page's captions
    (out_dir / "regions.json").write_text(
        json.dumps({r["name"]: {"box": r["box"], "shift": r["shift"]} for r in regions}, indent=2),
        encoding="utf-8",
    )
    heights = height_changes(layout, ref_page, test_page, ref_left, test_left, out_dir)
    return {**info, "regions": regions, "ui_bugs": layout_bugs(regions, heights)}


def preview_url(path: Path) -> str:
    """JPEG data URL of a crop, scaled down only if it is wider than PREVIEW_MAX_WIDTH."""
    image = Image.open(path).convert("RGB")
    if image.width > PREVIEW_MAX_WIDTH:
        image = image.resize((PREVIEW_MAX_WIDTH, round(image.height * PREVIEW_MAX_WIDTH / image.width)))
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=90)
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode()
