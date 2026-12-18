"""The structured test report the model writes at the end of a run, and its Markdown form."""

import json
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from .browser import browser_label

logger = logging.getLogger(__name__)

MAX_REPORT_RETRIES = 3
# Findings longer than this (characters) are written up section by section instead of in one
# answer: the single JSON a model must write grows with the findings, and a long answer is what
# timed out runs that tested several pages.
SINGLE_CALL_LIMIT = 12_000
SEVERITIES = ("critical", "high", "medium", "low")
PIECE_WORKERS = 3  # sections written up at the same time
PIECE_ATTEMPTS = 3  # tries per piece (a bad JSON or a failed request each use one)
FALLBACK_NOTE_CHARS = 4_000  # of a section's findings kept in the notes when no model could write it up


class Coverage(BaseModel):
    section: str
    component: str
    tested: bool


class Observation(BaseModel):
    title: str
    section: str
    component: str
    observation: str
    tested: bool
    type: str = Field(
        description="Kind of finding, e.g. bug, missing, broken, ui issue, improvement, working as expected"
    )
    location: str = Field("", description="Where on the page, e.g. header, hero banner, footer")
    expected: str = Field(
        "",
        description="Behavior on the reference site when comparing two sites; otherwise the behavior "
        "the task or checklist describes as intended",
    )
    actual: str = Field("", description="Behavior on the tested site")
    severity: str = Field(
        "",
        description="critical, high, medium or low; empty if working as expected, including when the "
        "site behaves the way the task or checklist says it is meant to",
    )
    browsers: list[str] = Field(
        default_factory=list,
        description="Ids of the browsers this was seen in, when the site was tested in several "
        "browsers; every browser it was seen in, so a finding seen in all of them lists all of them",
    )


class ErrorWarning(BaseModel):
    title: str
    type: str
    observation: str


class TestReport(BaseModel):
    __test__ = False  # not a pytest test class

    test_title: str
    tech_stack: str
    coverage: list[Coverage]
    observations: list[Observation]
    error_warning: list[ErrorWarning]
    extra_notes: str


class SectionReport(BaseModel):
    """One section's share of the report: what a model writes for it when the report is split."""

    coverage: list[Coverage]
    observations: list[Observation]
    error_warning: list[ErrorWarning]
    extra_notes: str = ""


class ReportHeader(BaseModel):
    test_title: str
    tech_stack: str


@dataclass
class BuiltReport:
    report: TestReport
    # sections whose structured report could not be written by the model: what was found for them
    # is in the extra notes, but not in the observations, so the verdict must not call them clean
    unreported: list[str] = field(default_factory=list)


def _json_of(content: str) -> str:
    # models often wrap JSON in ```json fences or add prose around it
    return content[content.find("{") : content.rfind("}") + 1]


def _ask_json(chat: Callable, tag: str, messages: list, schema: type[BaseModel], attempts: int):
    """The model's answer as `schema`, asking again with the error when the JSON is invalid. Raises
    when the request itself fails or no valid answer comes in `attempts` tries."""
    messages = messages + [
        {
            "role": "user",
            "content": "Reply with a JSON object matching this JSON schema. JSON only, no "
            "markdown and no extra text.\n" + json.dumps(schema.model_json_schema()),
        }
    ]
    last: Exception | None = None
    for _ in range(attempts):
        content = ""
        try:
            content = chat(tag, messages=messages).content or ""
            return schema.model_validate_json(_json_of(content))
        except ValidationError as e:
            last = e
            messages = messages + [
                {"role": "assistant", "content": content},
                {"role": "user", "content": f"That JSON is invalid:\n{e}\nReply with corrected JSON only."},
            ]
    raise RuntimeError(f"no valid JSON for {tag}") from last


def _fallback_piece(title: str, findings: str, failed: bool, why: str) -> SectionReport:
    """What can be said about a section without a model: that it exists, and what was found."""
    text = findings.strip()
    if len(text) > FALLBACK_NOTE_CHARS:
        text = text[:FALLBACK_NOTE_CHARS] + "\n[…cut; the full findings are in the run's progress file]"
    return SectionReport(
        coverage=[
            Coverage(section=title, component="Whole section (details in the notes)", tested=not failed)
        ],
        observations=[],
        error_warning=[],
        extra_notes=f"{title}: the structured report could not be written ({why}). "
        f"What was found:\n{text}",
    )


def _piece(chat: Callable, header: str, rules: str, title: str, findings: str, failed: bool):
    """(SectionReport, written_by_model) for one section."""
    messages = [
        {
            "role": "user",
            "content": f"{header}\n\nFindings for the section \"{title}\" (write up only this section; "
            f"its coverage, its observations and its errors):\n\n{findings}\n\n{rules}",
        }
    ]
    try:
        piece = _ask_json(chat, f"report: {title}", messages, SectionReport, PIECE_ATTEMPTS)
        # the model was given one section: whatever it calls it, it is this one. Without this the
        # same finding on five pages could not be told apart in the merged report.
        for item in [*piece.coverage, *piece.observations]:
            item.section = title
        return piece, True
    except Exception as e:  # noqa: BLE001 - a section the model cannot write up is still reported
        logger.warning("report: could not write up %r (%s: %s)", title, type(e).__name__, e)
        return _fallback_piece(title, findings, failed, type(e).__name__), False


def _header(chat: Callable, task: str, context: str, pieces: list[tuple[str, str]]) -> ReportHeader:
    """The report's title and tech stack: asked for from a short extract, never worth failing for."""
    extract = "\n\n".join(f"{t}\n{f[:1500]}" for t, f in pieces[:3])
    messages = [
        {
            "role": "user",
            "content": f"{context}\nTask: {task}\n\nExtract of the findings:\n{extract}\n\n"
            "Give the report a short title and name the site's tech stack (platform, framework, "
            'libraries) as far as the findings show it; "Not determined" when they do not.',
        }
    ]
    try:
        return _ask_json(chat, "report: title", messages, ReportHeader, 2)
    except Exception:  # noqa: BLE001
        first = task.strip().splitlines()[0] if task.strip() else "Site check"
        return ReportHeader(test_title=f"Test report: {first[:100]}", tech_stack="Not determined")


def merge_pieces(header: ReportHeader, pieces: list[SectionReport]) -> TestReport:
    seen, errors = set(), []
    for piece in pieces:
        for e in piece.error_warning:
            key = (e.type.strip().lower(), e.title.strip().lower())
            if key not in seen:  # the same console error is seen by several sections
                seen.add(key)
                errors.append(e)
    notes = "\n\n".join(p.extra_notes.strip() for p in pieces if p.extra_notes.strip())
    return TestReport(
        test_title=header.test_title,
        tech_stack=header.tech_stack,
        coverage=[c for p in pieces for c in p.coverage],
        observations=[o for p in pieces for o in p.observations],
        error_warning=errors,
        extra_notes=notes,
    )


def build_report_in_pieces(
    chat: Callable,
    sections: list[tuple[str, str, bool]],
    *,
    task: str,
    context: str,
    rules: str,
    deadline: float = 900.0,
) -> BuiltReport:
    """The report written one section at a time (a few at once) and merged. `sections` is
    (title, findings, failed). Never raises: what no model writes up in time is covered by
    `_fallback_piece`, and `BuiltReport.unreported` names those sections."""
    header_text = f"{context}\nTask: {task}"
    pool = ThreadPoolExecutor(max_workers=PIECE_WORKERS, thread_name_prefix="sitecheck-report")
    try:
        futures = [
            pool.submit(_piece, chat, header_text, rules, title, findings, failed)
            for title, findings, failed in sections
        ]
        title_future = pool.submit(_header, chat, task, context, [(t, f) for t, f, _ in sections])
        wait([*futures, title_future], timeout=deadline)
        pieces, unreported = [], []
        for (title, findings, failed), future in zip(sections, futures, strict=True):
            if future.done() and future.exception() is None:
                piece, by_model = future.result()
            else:  # out of time (or the thread itself failed)
                piece, by_model = _fallback_piece(title, findings, failed, "timed out"), False
            pieces.append(piece)
            if not by_model:
                unreported.append(title)
        header = (
            title_future.result()
            if title_future.done() and title_future.exception() is None
            else ReportHeader(test_title=f"Test report: {task.strip()[:100] or 'Site check'}", tech_stack="Not determined")
        )
        return BuiltReport(merge_pieces(header, pieces), unreported)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def build_report_robust(
    chat: Callable,
    messages: list,
    sections: list[tuple[str, str, bool]],
    *,
    task: str,
    context: str,
    rules: str,
    deadline: float = 900.0,
) -> BuiltReport:
    """A report that always comes back. Small findings are written up in one answer; large ones,
    or any the model failed to write in one answer, section by section; and a section no model can
    write up still appears, with its findings in the notes. `messages` is the full request for the
    one-answer try; `sections` is (title, findings, failed) for each section."""
    total = sum(len(findings) for _, findings, _ in sections)
    if total <= SINGLE_CALL_LIMIT:
        # one attempt may use a third of the time the report has; after that (or on any error) the
        # report is written section by section with what is left
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sitecheck-report")
        try:
            return BuiltReport(pool.submit(build_report, chat, messages).result(timeout=deadline / 3))
        except Exception as e:  # noqa: BLE001 - e.g. the request timed out: try it in pieces
            logger.warning("report: one answer failed (%s: %s); writing it section by section",
                           type(e).__name__ or "timeout", e)  # fmt: skip
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
    return build_report_in_pieces(
        chat, sections, task=task, context=context, rules=rules, deadline=deadline
    )


def build_report(chat: Callable, messages: list) -> TestReport:
    """Has the model turn its findings into a TestReport; `chat(tag, messages=...)` returns a message."""
    messages = messages + [
        {
            "role": "user",
            "content": "Turn your findings into a JSON object matching this JSON schema. "
            "Reply with the JSON only, no markdown and no extra text.\n"
            + json.dumps(TestReport.model_json_schema()),
        }
    ]
    for _ in range(MAX_REPORT_RETRIES):
        msg = chat("report", messages=messages)
        content = msg.content or ""
        # models often wrap JSON in ```json fences or add prose around it
        raw = content[content.find("{") : content.rfind("}") + 1]
        try:
            return TestReport.model_validate_json(raw)
        except ValidationError as e:
            messages.append({"role": "assistant", "content": content})
            messages.append(
                {"role": "user", "content": f"That JSON is invalid:\n{e}\nReply with corrected JSON only."}
            )
    raise RuntimeError("Model did not return a valid report.")


def stamp_browsers(report: TestReport, browsers: list[str]) -> None:
    """Every observation's `browsers` as ids of the run's browsers, in the run's order. The model
    names them, so anything else it wrote is dropped, and a finding it gave no (known) browser for
    counts as seen in all of them."""
    # the model may write a browser's name instead of its id ("Edge", "Safari", "WebKit (Safari)")
    alias = {**{b: b for b in browsers}, **{browser_label(b).lower(): b for b in browsers}}
    alias.update({k: v for k, v in (("edge", "msedge"), ("safari", "webkit"), ("google chrome", "chrome")) if v in browsers})
    for o in report.observations:
        named = {alias.get(str(b).strip().lower()) for b in o.browsers}
        o.browsers = [b for b in browsers if b in named] or list(browsers)


def browser_specific(observation: dict, browsers: list[str]) -> bool:
    """True when the run had several browsers and the finding was not seen in all of them."""
    seen = observation.get("browsers") or browsers
    return len(browsers) > 1 and set(seen) != set(browsers)


def severity_of(observation: dict) -> str:
    """The observation's severity if it is one of SEVERITIES, else "". Models write these as free
    text ("High", " low ", "info"); only the four levels make an observation a bug, the same rule
    the report page and the verdict use."""
    value = (observation.get("severity") or "").strip().lower()
    return value if value in SEVERITIES else ""


def tick(tested: bool) -> str:
    return "✅ Yes" if tested else "❌ No"


def cell(text: str) -> str:
    # pipes and newlines would break the markdown table
    return str(text).replace("|", "\\|").replace("\n", " ")


def to_markdown(
    report: dict,
    diff_images: list[Path] = (),
    compared: bool = True,
    ui_bugs: list[dict] = (),
    task: str = "",
    browsers: list[str] = (),
) -> str:
    """`compared`: the run had a reference site. Without one there are no differences between
    sites, so expected/actual stay with their observation. `ui_bugs`: what the visual diff
    measured (layout shifts), listed apart from the model's findings. `task`: what the run was
    asked to test, shown at the top. `browsers`: what the run was tested in, the primary first."""
    browsers = list(browsers)
    several = len(browsers) > 1

    def seen_in(o: dict) -> str:
        return ", ".join(browser_label(b) for b in (o.get("browsers") or browsers)) or "-"

    lines = [
        f"# {report['test_title']}",
        "",
        f"**Tech stack:** {report['tech_stack']}",
        "",
        *([f"**Browsers:** {', '.join(browser_label(b) for b in browsers)}", ""] if browsers else []),
        *(
            ["## Task", "", *(f"> {line}" if line.strip() else ">" for line in task.strip().splitlines()), ""]
            if task.strip()
            else []
        ),
        "## Coverage",
        "",
    ]

    if report["coverage"]:
        lines += ["| Section | Component | Tested |", "| --- | --- | --- |"]
        for c in report["coverage"]:
            lines.append(f"| {cell(c['section'])} | {cell(c['component'])} | {tick(c['tested'])} |")
    else:
        lines.append("_No coverage recorded._")

    if ui_bugs:
        lines += [
            "",
            "## UI bugs",
            "",
            "Measured by the automatic visual diff (against the reference site, or a browser against "
            "the primary browser); not counted in the verdict.",
            "",
            "| ID | Severity | Bug | Measured | AI description | Image |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for b in ui_bugs:
            image = f"screenshots/{b.get('dir') or 'visual_diff'}/{b['image']}"
            measured = b["measured"] + "".join(f" {f}." for f in b.get("facts") or [])
            ai = b.get("ai_description") or "unavailable"
            if not b.get("ai_description") and b.get("ai_note"):
                ai += f" ({b['ai_note']})"
            where = cell(b["location"]) + (
                f"; {browser_label(b['browser'])} vs {browser_label(b.get('reference_browser', ''))}"
                if b.get("browser")
                else ""
            )
            lines.append(
                f"| {b['id']} | {cell(b['severity'])} | {cell(b['title'])} ({where}) "
                f"| {cell(measured)} | {cell(ai)} | [{cell(b['image'])}]({image}) |"
            )

    # observations with reference/tested behavior come from a two-site comparison
    differences = (
        [o for o in report["observations"] if o.get("expected") or o.get("actual")] if compared else []
    )
    # bugs (observations with a severity) are listed in their own section, not as observations
    bugs = [o for o in report["observations"] if severity_of(o)]
    observations = [o for o in report["observations"] if o not in differences and o not in bugs]

    if differences:
        lines += [
            "",
            "## Differences",
            "",
            "| Title | Location | Expected (reference site) | Actual (tested site) | Severity |",
            "| --- | --- | --- | --- | --- |",
        ]
        for o in differences:
            location = o.get("location") or f"{o['section']} / {o['component']}"
            lines.append(
                f"| {cell(o['title'])} | {cell(location)} | {cell(o.get('expected', ''))} "
                f"| {cell(o.get('actual', ''))} | {cell(severity_of(o) or o.get('severity', ''))} |"
            )

    specific = [o for o in bugs if browser_specific(o, browsers)]
    if specific:
        lines += [
            "",
            "## Browser-specific issues",
            "",
            "Bugs seen in some of the browsers only.",
            "",
            "| Browsers | Severity | Section | Title | Bug |",
            "| --- | --- | --- | --- | --- |",
        ]
        for o in specific:
            lines.append(
                f"| {cell(seen_in(o))} | {severity_of(o)} | {cell(o['section'])} | {cell(o['title'])} "
                f"| {cell(o['observation'])} |"
            )

    lines += ["", "## Bugs", ""]
    if bugs:
        lines += [
            "| Severity | Section | Title | Location | Type | Bug | Expected | Actual |"
            + (" Browsers |" if several else ""),
            "| --- | --- | --- | --- | --- | --- | --- | --- |" + (" --- |" if several else ""),
        ]
        for o in bugs:
            location = o.get("location") or o["component"]
            lines.append(
                f"| {severity_of(o)} | {cell(o['section'])} | {cell(o['title'])} | {cell(location)} | {cell(o['type'])} "
                f"| {cell(o['observation'])} | {cell(o.get('expected', ''))} | {cell(o.get('actual', ''))} |"
                + (f" {cell(seen_in(o))} |" if several else "")
            )
        lines.append("")
    else:
        lines += ["_No bugs found._", ""]

    lines += ["## Observations", ""]
    if observations:
        lines += [
            "| Title | Section | Component | Type | Observation | Tested |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for o in observations:
            text = o["observation"]
            if o.get("expected") or o.get("actual"):
                text += f" Expected: {o.get('expected') or '-'}. Actual: {o.get('actual') or '-'}."
            if (o.get("severity") or "").strip():  # not one of the four levels: kept, not a bug
                text += f" Severity: {o['severity'].strip()}."
            lines.append(
                f"| {cell(o['title'])} | {cell(o['section'])} | {cell(o['component'])} "
                f"| {cell(o['type'])} | {cell(text)} | {tick(o['tested'])} |"
            )
        lines.append("")
    else:
        lines += ["_No observations recorded._", ""]

    lines += ["## Errors & warnings", ""]
    if report.get("error_warning"):
        lines += ["| Title | Type | Observation |", "| --- | --- | --- |"]
        for e in report["error_warning"]:
            lines.append(f"| {cell(e['title'])} | {cell(e['type'])} | {cell(e['observation'])} |")
        lines.append("")
    else:
        lines += ["_No errors or warnings recorded._", ""]

    if report["extra_notes"]:
        lines += ["## Extra notes", "", report["extra_notes"], ""]

    if diff_images:
        lines += [
            "## Visual diff",
            "",
            "Each image shows one changed region: reference site | tested site | differences in red.",
            "",
        ]
        lines += [f"![{p.stem}]({p.as_posix()})" for p in diff_images]
        lines.append("")

    return "\n".join(lines)
