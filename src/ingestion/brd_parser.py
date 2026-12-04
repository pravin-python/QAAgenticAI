from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.ingestion.pdf_fallback import (
    compare_headings_to_bookmarks,
    extract_pdf_bookmarks,
    heading_in_text,
    ocr_pages,
    ocr_status,
)


@dataclass
class PageGateResult:
    page_number: int
    passed: bool
    char_ratio: float
    token_overlap: float
    numbers_match: bool
    has_loop: bool
    possible_split_table: bool
    reasons: List[str] = field(default_factory=list)
    # Gate #6 (Phase 5B): headings vs PDF bookmarks. `bookmark_checked` is False when the PDF has no bookmark for this page.
    bookmark_checked: bool = False
    bookmark_ok: bool = True


@dataclass
class BrdParseResult:
    source_sha256: str
    parser_name: str
    parser_version: str
    stored_raw_path: Path
    page_count: int
    pages_passed_gates: int
    quarantined_pages: List[int] = field(default_factory=list)
    gate_reports: List[PageGateResult] = field(default_factory=list)
    outline_nodes: List[Dict[str, Any]] = field(default_factory=list)
    units: List[Dict[str, Any]] = field(default_factory=list)
    requirements: List[Dict[str, Any]] = field(default_factory=list)
    # Phase 5B: merged into `sources.metadata` by the pipeline (bookmark agreement, OCR outcome, quarantine policy)
    source_metadata: Dict[str, Any] = field(default_factory=dict)
    ocr_pages: List[int] = field(default_factory=list)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _extract_numbers_and_units(text: str) -> Counter:
    """Extract numbers, currency, and percentage tokens for conservation gate."""
    tokens = re.findall(r"(?:[$€£₹]\s*\d+(?:[.,]\d+)?|\d+(?:[.,]\d+)?\s*%|\b\d+(?:[.,]\d+)?\b)", text)
    return Counter(t.replace(" ", "") for t in tokens)


def _detect_looped_paragraph(text: str) -> bool:
    paras = [p.strip() for p in re.split(r"\n{2,}", text) if len(p.strip()) >= 80]
    counts = Counter(paras)
    return any(c >= 3 for c in counts.values())


def evaluate_page_gates(
    page_num: int,
    parsed_text: str,
    pdf_text_layer: Optional[str],
    next_page_starts_with_table: bool = False,
    bookmark_titles: Optional[List[str]] = None,
) -> PageGateResult:
    """
    Deterministic per-page validation gates against the PDF embedded text layer:
    1. Char-count ratio check
    2. Shared token overlap check
    3. Numbers/units conservation check
    4. Repeated/looped paragraph check
    5. Cross-page split table flag
    6. (Phase 5B) Headings vs PDF bookmarks: every bookmark that points at this page must have its title words on the parsed page
       (`bookmark_titles` = the titles of the bookmarks for this page; None or empty skips the gate)
    """
    reasons: List[str] = []
    parsed_clean = parsed_text.strip()
    layer_clean = (pdf_text_layer or "").strip()

    has_loop = _detect_looped_paragraph(parsed_clean)
    if has_loop:
        reasons.append("looped_paragraph_detected")

    bookmark_checked = bool(bookmark_titles)
    missing_headings = (
        [t for t in (bookmark_titles or []) if not heading_in_text(t, parsed_clean)] if parsed_clean else []
    )
    bookmark_ok = not missing_headings
    if missing_headings:
        reasons.append(f"bookmark_heading_missing:{len(missing_headings)}:{missing_headings[0][:40]}")

    lines = [ln.strip() for ln in parsed_clean.splitlines() if ln.strip()]
    ends_with_table = bool(lines and ("|" in lines[-1] or "\t" in lines[-1]))
    possible_split_table = ends_with_table and next_page_starts_with_table

    # If the PDF has no embedded text layer (e.g., scanned page), flag for OCR/escalation if parsed is also empty
    if not layer_clean:
        if not parsed_clean:
            reasons.append("empty_page_or_unocr_scan")
            return PageGateResult(
                page_number=page_num,
                passed=False,
                char_ratio=0.0,
                token_overlap=0.0,
                numbers_match=True,
                has_loop=has_loop,
                possible_split_table=possible_split_table,
                reasons=reasons,
                bookmark_checked=bookmark_checked,
                bookmark_ok=bookmark_ok,
            )
        return PageGateResult(
            page_number=page_num,
            passed=not has_loop and bookmark_ok,
            char_ratio=1.0,
            token_overlap=1.0,
            numbers_match=True,
            has_loop=has_loop,
            possible_split_table=possible_split_table,
            reasons=reasons,
            bookmark_checked=bookmark_checked,
            bookmark_ok=bookmark_ok,
        )

    char_ratio = len(parsed_clean) / max(1, len(layer_clean))
    if char_ratio < 0.70 or char_ratio > 1.60:
        reasons.append(f"char_ratio_out_of_bounds:{char_ratio:.2f}")

    p_tokens = set(re.findall(r"[a-zA-Z0-9]+", parsed_clean.lower()))
    l_tokens = set(re.findall(r"[a-zA-Z0-9]+", layer_clean.lower()))
    token_overlap = len(p_tokens & l_tokens) / max(1, len(l_tokens))
    if len(l_tokens) >= 15 and token_overlap < 0.70:
        reasons.append(f"low_token_overlap:{token_overlap:.2f}")

    p_nums = _extract_numbers_and_units(parsed_clean)
    l_nums = _extract_numbers_and_units(layer_clean)
    missing_nums = sum((l_nums - p_nums).values())
    numbers_match = missing_nums <= max(2, int(0.15 * sum(l_nums.values())))
    if not numbers_match:
        reasons.append(f"missing_numbers_count:{missing_nums}")

    return PageGateResult(
        page_number=page_num,
        passed=len(reasons) == 0,
        char_ratio=char_ratio,
        token_overlap=token_overlap,
        numbers_match=numbers_match,
        has_loop=has_loop,
        possible_split_table=possible_split_table,
        reasons=reasons,
        bookmark_checked=bookmark_checked,
        bookmark_ok=bookmark_ok,
    )


def _quarantine_meta(page_start: int, page_end: int, quarantined: set, ocr: set) -> Dict[str, Any]:
    """Unit metadata for a section spanning `page_start..page_end`: which of its pages failed a gate and which were OCR-recovered."""
    span = range(int(page_start), int(page_end) + 1)
    q = [p for p in span if p in quarantined]
    meta: Dict[str, Any] = {}
    if q:
        meta["quarantined"] = True
        meta["quarantined_pages"] = q
    if any(p in ocr for p in span):
        meta["ocr"] = True
    return meta


def _convert_docx_to_pdf(docx_path: Path, out_dir: Path) -> Optional[Path]:
    """Convert DOCX to PDF via headless LibreOffice so physical page numbers exist."""
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        return None
    try:
        proc = subprocess.run(
            [soffice, "--headless", "--convert-to", "pdf", "--outdir", str(out_dir), str(docx_path)],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if proc.returncode != 0:
            return None
        pdf_path = out_dir / f"{docx_path.stem}.pdf"
        return pdf_path if pdf_path.exists() else None
    except Exception:
        return None


def _extract_pdf_text_layer(pdf_path: Path) -> List[str]:
    from pypdf import PdfReader

    reader = PdfReader(str(pdf_path))
    return [(page.extract_text() or "") for page in reader.pages]


def _try_parse_with_docling(pdf_path: Path) -> Optional[Tuple[str, Dict[int, str]]]:
    """Use Docling (MIT, local) when installed; returns (version, {1-based page: markdown})."""
    try:
        import docling
        from docling.document_converter import DocumentConverter
    except ImportError:
        return None

    converter = DocumentConverter()
    res = converter.convert(str(pdf_path))
    doc = res.document
    pages_text: Dict[int, List[str]] = {}
    for item, _level in doc.iterate_items():
        text = getattr(item, "text", None)
        if not text:
            export_md = getattr(item, "export_to_markdown", None)
            if callable(export_md):
                try:
                    text = export_md(doc=doc)
                except Exception:
                    text = ""
        if not text:
            continue
        provs = getattr(item, "prov", None) or []
        pno = int(provs[0].page_no) if provs and getattr(provs[0], "page_no", None) else 1
        pages_text.setdefault(pno, []).append(str(text))

    version = getattr(docling, "__version__", "installed")
    return f"docling:{version}", {p: "\n\n".join(parts) for p, parts in pages_text.items()}


def _parse_docx_directly(docx_path: Path) -> List[str]:
    """Fallback DOCX parser when LibreOffice is unavailable (groups paragraphs into pseudo-pages)."""
    from docx import Document

    doc = Document(str(docx_path))
    blocks: List[str] = []
    for p in doc.paragraphs:
        txt = p.text.strip()
        if not txt:
            continue
        style_name = (p.style.name or "").lower() if p.style else ""
        if "heading 1" in style_name:
            blocks.append(f"# {txt}")
        elif "heading 2" in style_name:
            blocks.append(f"## {txt}")
        elif "heading 3" in style_name:
            blocks.append(f"### {txt}")
        else:
            blocks.append(txt)

    for tbl in doc.tables:
        rows = []
        for r in tbl.rows:
            rows.append(" | ".join(c.text.strip().replace("\n", " ") for c in r.cells))
        if rows:
            blocks.append("\n".join(rows))

    # Group roughly ~2,800 chars per virtual page so citations remain localized
    pages: List[str] = []
    buf: List[str] = []
    size = 0
    for b in blocks:
        if size + len(b) > 2800 and buf:
            pages.append("\n\n".join(buf))
            buf = [b]
            size = len(b)
        else:
            buf.append(b)
            size += len(b)
    if buf:
        pages.append("\n\n".join(buf))
    return pages or [""]


HEADING_RE = re.compile(
    r"^(?:(#{1,4})\s+(.+)|(\d+(?:\.\d+){0,3})\s+([A-Z][^\n]{2,100}))$"
)
EXPLICIT_REQ_RE = re.compile(r"\b((?:REQ|FR|NFR|BR|UC|SR)[-_][A-Z0-9]+(?:[-_][0-9]+)?)\b")
MODAL_REQ_RE = re.compile(r"\b(?:shall|must|should|required to)\b", re.IGNORECASE)


def parse_brd_document(
    project_id: str,
    snapshot_id: int,
    source_id: str,
    input_file: Path,
    raw_docs_dir: Path,
    version_label: str = "v1",
    ocr: Optional[bool] = None,
    ocr_func: Optional[Callable[[bytes, str], str]] = None,
    vlm_func: Optional[Callable[[bytes, str], str]] = None,
) -> BrdParseResult:
    """
    Phase 5B additions: Gate #6 (headings vs PDF bookmarks), an optional OCR / VLM fallback for image-only pages
    (`ocr=None` follows ENABLE_PDF_OCR; off by default; skipped when tesseract is missing), and a quarantine flag on every unit
    whose pages failed a gate (the text is still chunked, see `quarantine_policy` in the source metadata).

    Parse a BRD PDF/DOCX/MD into:
    - Immutable raw copy (with DOCX->PDF conversion if LibreOffice is available)
    - Per-page validation gates against PDF text layer
    - PageIndex hierarchical outline_nodes
    - Cross-page sentence-safe knowledge_units
    - Deterministic REQ-* requirements with normative SHA-256
    """
    raw_docs_dir.mkdir(parents=True, exist_ok=True)
    stored_raw = raw_docs_dir / f"{version_label}_{input_file.name}"
    if input_file.resolve() != stored_raw.resolve():
        shutil.copy2(input_file, stored_raw)

    source_sha256 = _file_sha256(stored_raw)
    ext = stored_raw.suffix.lower()

    pdf_path: Optional[Path] = None
    parser_name = "pypdf"
    parser_version = "pypdf:fallback"
    parsed_pages: List[str] = []
    text_layer_pages: Optional[List[str]] = None

    if ext == ".docx":
        converted = _convert_docx_to_pdf(stored_raw, raw_docs_dir)
        if converted:
            pdf_path = converted
        else:
            parser_name = "python-docx"
            parser_version = "python-docx:fallback-no-libreoffice"
            parsed_pages = _parse_docx_directly(stored_raw)
    elif ext == ".pdf":
        pdf_path = stored_raw
    elif ext in {".md", ".txt"}:
        parser_name = "plain-text"
        parser_version = "plain-text:1.0"
        raw_txt = stored_raw.read_text(encoding="utf-8", errors="replace")
        parsed_pages = [raw_txt[i : i + 3000] for i in range(0, max(1, len(raw_txt)), 3000)]
    else:
        raise ValueError(f"Unsupported BRD file type '{ext}'. Supported: .pdf, .docx, .md, .txt")

    if pdf_path is not None:
        text_layer_pages = _extract_pdf_text_layer(pdf_path)
        docling_out = _try_parse_with_docling(pdf_path)
        if docling_out is not None:
            parser_name = "docling"
            parser_version, page_map = docling_out
            parsed_pages = [page_map.get(i + 1, "") for i in range(len(text_layer_pages))]
        else:
            parser_name = "pypdf"
            parser_version = "pypdf:text-layer"
            parsed_pages = list(text_layer_pages)

    page_count = len(parsed_pages)
    gate_reports: List[PageGateResult] = []
    quarantined_pages: List[int] = []

    # Gate #6 input: PDF bookmarks grouped by the page they point at (PDF-based inputs only)
    bookmarks = extract_pdf_bookmarks(pdf_path) if pdf_path is not None else []
    bookmark_titles_by_page: Dict[int, List[str]] = {}
    for bm in bookmarks:
        bookmark_titles_by_page.setdefault(int(bm["page"]), []).append(bm["title"])

    for idx, ptext in enumerate(parsed_pages):
        pno = idx + 1
        next_lines = (
            [ln.strip() for ln in parsed_pages[idx + 1].splitlines() if ln.strip()]
            if idx + 1 < page_count
            else []
        )
        next_is_table = bool(next_lines and ("|" in next_lines[0] or "\t" in next_lines[0]))
        layer = text_layer_pages[idx] if text_layer_pages and idx < len(text_layer_pages) else None
        gate = evaluate_page_gates(
            pno, ptext, layer, next_page_starts_with_table=next_is_table,
            bookmark_titles=bookmark_titles_by_page.get(pno),
        )
        gate_reports.append(gate)
        if not gate.passed:
            quarantined_pages.append(pno)
            # Fall back to raw PDF text layer if Docling dropped a page
            if layer and len(layer.strip()) > len(ptext.strip()):
                parsed_pages[idx] = layer

    # Optional OCR / VLM fallback for image-only pages (nothing in the parsed text and nothing in the text layer).
    # OCR text is lower trust and cannot be compared with a text layer, so such a page STAYS quarantined; it is only made searchable.
    if ocr is None:
        try:
            from src.config import get_settings

            ocr = bool(get_settings().enable_pdf_ocr)
        except Exception:
            ocr = False
    image_only = [g.page_number for g in gate_reports if "empty_page_or_unocr_scan" in g.reasons]
    ocr_outcome = ocr_pages(
        pdf_path if pdf_path is not None else Path("."),
        image_only if pdf_path is not None else [],
        enabled=bool(ocr),
        ocr_func=ocr_func,
        vlm_func=vlm_func,
    )
    for pno, text in ocr_outcome.recovered.items():
        parsed_pages[pno - 1] = text
    ocr_recovered_pages = sorted(ocr_outcome.recovered)

    result = BrdParseResult(
        source_sha256=source_sha256,
        parser_name=parser_name,
        parser_version=parser_version,
        stored_raw_path=stored_raw,
        page_count=page_count,
        pages_passed_gates=page_count - len(quarantined_pages),
        quarantined_pages=quarantined_pages,
        gate_reports=gate_reports,
        ocr_pages=ocr_recovered_pages,
    )
    quarantined_set = set(quarantined_pages)
    ocr_set = set(ocr_recovered_pages)

    # Build PageIndex Outline + Cross-Page Section Units
    sections: List[Dict[str, Any]] = []
    current_sec: Dict[str, Any] = {
        "section_number": "0",
        "title": f"{input_file.stem} Introduction",
        "level": 1,
        "page_start": 1,
        "page_end": 1,
        "lines": [],
    }

    for idx, ptext in enumerate(parsed_pages):
        pno = idx + 1
        for raw_line in ptext.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            hm = HEADING_RE.match(line)
            if hm and len(line) <= 120:
                if current_sec["lines"]:
                    sections.append(current_sec)
                if hm.group(1):
                    level = len(hm.group(1))
                    sec_num = str(len(sections) + 1)
                    title = hm.group(2).strip()
                else:
                    sec_num = hm.group(3).strip()
                    level = min(4, sec_num.count(".") + 1)
                    title = hm.group(4).strip()
                current_sec = {
                    "section_number": sec_num,
                    "title": title,
                    "level": level,
                    "page_start": pno,
                    "page_end": pno,
                    "lines": [],
                }
            else:
                current_sec["lines"].append(line)
                current_sec["page_end"] = pno

    if current_sec["lines"] or not sections:
        sections.append(current_sec)

    req_counter = 1
    seen_req_uids = set()

    for s_idx, sec in enumerate(sections, start=1):
        sec_text = "\n".join(sec["lines"]).strip()
        sec_num = sec["section_number"]
        sec_title = sec["title"]
        outline_id = f"out_{_sha256(f'{source_id}:{s_idx}:{sec_num}:{sec_title}')[:18]}"
        heading_path = f"{sec_num} {sec_title}".strip()
        summary = (sec_text[:240] + "...") if len(sec_text) > 240 else sec_text

        result.outline_nodes.append(
            {
                "node_id": outline_id,
                "project_id": project_id,
                "snapshot_id": snapshot_id,
                "source_id": source_id,
                "parent_node_id": None,
                "section_number": sec["section_number"],
                "title": sec["title"],
                "level": sec["level"],
                "page_start": sec["page_start"],
                "page_end": sec["page_end"],
                "printed_page_label": str(sec["page_start"]),
                "summary": summary,
                "is_generated": False,
            }
        )

        # Separate atomic tables (including cross-page stitched tables) from prose lines
        def _is_table_line(ln: str) -> bool:
            s = ln.strip()
            return ("|" in s and s.count("|") >= 2) or ("\t" in s and len(s.split("\t")) >= 2)

        prose_lines: List[str] = []
        table_blocks: List[str] = []
        cur_table: List[str] = []
        for ln in sec["lines"]:
            if _is_table_line(ln):
                cur_table.append(ln)
            else:
                if len(cur_table) >= 2:
                    table_blocks.append("\n".join(cur_table))
                elif cur_table:
                    prose_lines.extend(cur_table)
                cur_table = []
                prose_lines.append(ln)
        if len(cur_table) >= 2:
            table_blocks.append("\n".join(cur_table))
        elif cur_table:
            prose_lines.extend(cur_table)

        prose_text = "\n".join(prose_lines).strip()
        # Split long prose sections cleanly by sentence boundaries (~2,400 chars max, 1-sentence overlap)
        sentences = re.split(r"(?<=[.!?])\s+", prose_text) if prose_text else []
        chunks: List[str] = []
        buf: List[str] = []
        buf_len = 0
        for sent in sentences:
            if buf_len + len(sent) > 2400 and buf:
                chunks.append(" ".join(buf))
                buf = [buf[-1], sent] if len(buf[-1]) < 300 else [sent]
                buf_len = sum(len(x) for x in buf)
            else:
                buf.append(sent)
                buf_len += len(sent) + 1
        if buf:
            chunks.append(" ".join(buf))

        first_unit_id: Optional[str] = None
        page_span = (
            f"p.{sec['page_start']}"
            if sec["page_start"] == sec["page_end"]
            else f"pp.{sec['page_start']}-{sec['page_end']}"
        )
        prefix = f"BRD {version_label} ({input_file.name}) | Section {heading_path} | {page_span}"
        qmeta = _quarantine_meta(sec["page_start"], sec["page_end"], quarantined_set, ocr_set)
        # Keep chunking failed/OCR pages (recall over silence), flag metadata AND downgrade trust_tier
        # so retrieval (`hybrid_search` returns `trust_tier` on every hit) reports quarantine status immediately.
        if qmeta.get("quarantined"):
            unit_trust_tier = "raw_ocr_quarantined" if qmeta.get("ocr") else "raw_quarantined"
        else:
            unit_trust_tier = "raw_authoritative"
        for c_idx, chunk_text in enumerate(chunks, start=1):
            uid = f"u_{_sha256(f'{source_id}:{outline_id}:{c_idx}')[:20]}"
            if first_unit_id is None:
                first_unit_id = uid
            result.units.append(
                {
                    "unit_id": uid,
                    "project_id": project_id,
                    "snapshot_id": snapshot_id,
                    "source_id": source_id,
                    "unit_type": "brd_section",
                    "parent_unit_id": outline_id,
                    "outline_node_id": outline_id,
                    "symbol_or_path": f"{input_file.name}:{page_span}",
                    "heading_path": heading_path,
                    "content": chunk_text,
                    "context_prefix": prefix,
                    "indexed_text": f"{prefix}\n{chunk_text}",
                    "content_sha256": _sha256(chunk_text),
                    "pdf_page_start": sec["page_start"],
                    "pdf_page_end": sec["page_end"],
                    "printed_page_label": str(sec["page_start"]),
                    "parser_version": parser_version,
                    "is_generated": False,
                    "trust_tier": unit_trust_tier,
                    "metadata": {"brd_version": version_label, "file_name": input_file.name, **qmeta},
                }
            )

        # Store each table atomically as `brd_table` (never split mid-row; stitched across page breaks)
        for t_idx, tbl_text in enumerate(table_blocks, start=1):
            t_uid = f"u_{_sha256(f'{source_id}:{outline_id}:tbl:{t_idx}')[:20]}"
            if first_unit_id is None:
                first_unit_id = t_uid
            tbl_prefix = f"{prefix} | Table {t_idx}"
            result.units.append(
                {
                    "unit_id": t_uid,
                    "project_id": project_id,
                    "snapshot_id": snapshot_id,
                    "source_id": source_id,
                    "unit_type": "brd_table",
                    "parent_unit_id": outline_id,
                    "outline_node_id": outline_id,
                    "symbol_or_path": f"{input_file.name}:{page_span}#table-{t_idx}",
                    "heading_path": heading_path,
                    "content": tbl_text,
                    "context_prefix": tbl_prefix,
                    "indexed_text": f"{tbl_prefix}\n{tbl_text}",
                    "content_sha256": _sha256(tbl_text),
                    "pdf_page_start": sec["page_start"],
                    "pdf_page_end": sec["page_end"],
                    "printed_page_label": str(sec["page_start"]),
                    "parser_version": parser_version,
                    "is_generated": False,
                    "trust_tier": unit_trust_tier,
                    "metadata": {
                        "brd_version": version_label,
                        "file_name": input_file.name,
                        "atomic_table": True,
                        "stitched_pages": sec["page_start"] != sec["page_end"],
                        **qmeta,
                    },
                }
            )

        # Deterministic requirement extraction (explicit REQ-* IDs or normative shall/must clauses)
        for sent in sentences:
            s_clean = sent.strip()
            if len(s_clean) < 25:
                continue
            exp_match = EXPLICIT_REQ_RE.search(s_clean)
            if exp_match or MODAL_REQ_RE.search(s_clean):
                if exp_match and exp_match.group(1) not in seen_req_uids:
                    req_uid = exp_match.group(1)
                else:
                    req_uid = f"REQ-{req_counter:03d}"
                    while req_uid in seen_req_uids:
                        req_counter += 1
                        req_uid = f"REQ-{req_counter:03d}"
                    req_counter += 1
                seen_req_uids.add(req_uid)

                norm_text = re.sub(r"\s+", " ", s_clean).strip()
                category = "non_functional" if re.search(r"\b(latency|uptime|sla|security|encrypt|performance|scalab)\b", norm_text, re.I) else "functional"
                result.requirements.append(
                    {
                        "req_uid": req_uid,
                        "project_id": project_id,
                        "snapshot_id": snapshot_id,
                        "source_id": source_id,
                        "section_anchor": heading_path,
                        "title": sec["title"][:120],
                        "statement": norm_text[:1000],
                        "normative_sha256": _sha256(norm_text.lower()),
                        "category": category,
                        "status": "not_verified",
                        "pdf_page_start": sec["page_start"],
                        "pdf_page_end": sec["page_end"],
                        "evidence_unit_id": first_unit_id,
                    }
                )

    result.source_metadata = {
        # Failed pages are listed in `quarantined_pages` AND their text is still chunked (recall over silence); every unit whose
        # section touches such a page carries metadata.quarantined=true so a reader can tell. See `_quarantine_meta`.
        "quarantine_policy": "chunked_and_flagged",
        "quarantined_unit_count": sum(1 for u in result.units if (u.get("metadata") or {}).get("quarantined")),
        "gate6_bookmarks": compare_headings_to_bookmarks(sections, bookmarks),
        "gate6_failed_pages": [g.page_number for g in gate_reports if g.bookmark_checked and not g.bookmark_ok],
        "ocr": {**ocr_outcome.metadata(), "tesseract": ocr_status().get("tesseract")},
    }
    return result
