from __future__ import annotations

"""
1000-page reference book mode (`qa_kb.py ingest-book`).

A book goes through the same page gates as a BRD (the stored text is compared with the PDF's own text layer), is kept
in `raw/<project>/books/`, gets a PageIndex outline, and its definitions, theorems, worked examples and exercises are
pulled out deterministically into `concepts/<book>/<chapter>.md`. Every concept carries its exact page range, so the
Teacher agent reads the real pages (`read_source`) and cites `[doc:<source_id> p.X-Y]`; the concept pages are only a
navigation aid and are never citable.
"""

import hashlib
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.config import AppSettings, get_settings
from src.db.connection import detect_capabilities
from src.db.repository import KnowledgeRepository
from src.db.schema import init_database
from src.ingestion.brd_parser import parse_brd_document
from src.ingestion.wiki_compiler import WikiCompiler, _git_commit_wiki
from src.providers.registry import ProviderRegistry, get_provider_registry

MARKER = re.compile(
    r"^\s*(?P<kind>Definition|Theorem|Lemma|Proposition|Corollary|Axiom|Rule|Worked\s+Example|Example|Exercise|Problem|Solution|Proof)"
    r"\b\s*(?P<label>[0-9]+(?:[.\-][0-9]+)*[a-z]?)?\s*[.:)\-–]?\s*(?P<rest>.*)$",
    re.IGNORECASE,
)
MAX_CONCEPT_CHARS = 1500
KIND_NORMAL = {"worked example": "example", "problem": "exercise"}


def _slug(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "-", text.strip()).strip("-").lower()[:60] or "book"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


INLINE_MARKER = re.compile(
    r"(?<=[.!?])\s+(?=(?:Definition|Theorem|Lemma|Proposition|Corollary|Axiom|Worked\s+Example|Example|Exercise|Problem|Solution|Proof)"
    r"\b\s*(?:[0-9]+(?:[.\-][0-9]+)*[a-z]?)?\s*[.:)])",
    re.IGNORECASE,
)


def _split_inline_markers(text: str) -> str:
    """Parsed pages are often one long line. A marker that starts a sentence and is followed by a number or a full stop
    (`Example 1.3.`, `Solution.`) starts a new line, so `Example` in the middle of a sentence is not split."""
    return INLINE_MARKER.sub("\n", text)


def extract_concepts(units: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Definitions, theorems, examples, exercises and solutions with exact page ranges. A Solution or Proof that follows
    an Example, Exercise or Theorem is attached to it, so a worked solution is one concept with its full steps."""
    concepts: List[Dict[str, Any]] = []
    for unit in sorted(units, key=lambda u: (u.get("pdf_page_start") or 0, u.get("unit_id", ""))):
        if unit.get("unit_type") not in {"brd_section", "brd_table"}:
            continue
        lines = _split_inline_markers(unit.get("content") or "").splitlines()
        page_start, page_end = unit.get("pdf_page_start") or 0, unit.get("pdf_page_end") or unit.get("pdf_page_start") or 0
        i = 0
        while i < len(lines):
            m = MARKER.match(lines[i])
            if not m:
                i += 1
                continue
            kind = re.sub(r"\s+", " ", m.group("kind").lower())
            kind = KIND_NORMAL.get(kind, kind)
            body = [lines[i].strip()]
            j = i + 1
            while j < len(lines) and len(" ".join(body)) < MAX_CONCEPT_CHARS:
                if MARKER.match(lines[j]):
                    break  # the next definition / example / solution / proof starts its own entry
                if re.match(r"^\s*(Chapter|Section)\s+\d+", lines[j], re.I):
                    break
                body.append(lines[j].strip())
                j += 1
            text = " ".join(b for b in body if b)[:MAX_CONCEPT_CHARS]
            entry = {
                "kind": kind, "label": (m.group("label") or "").strip(), "text": text,
                "page_start": page_start, "page_end": page_end,
                "heading_path": unit.get("heading_path") or "", "source_unit": unit.get("unit_id"),
            }
            if kind in {"solution", "proof"} and concepts and concepts[-1]["kind"] in {"example", "exercise", "theorem", "lemma", "proposition", "corollary"} \
                    and concepts[-1].get("solution") is None:
                concepts[-1]["solution"] = text
                concepts[-1]["page_end"] = max(concepts[-1]["page_end"], page_end)
            else:
                concepts.append(entry)
            i = max(j, i + 1)
    return concepts


def _chapter_of(heading_path: str) -> str:
    first = (heading_path or "").split(">")[0].strip()
    return _slug(first) if first else "general"


def compile_concept_pages(compiler: WikiCompiler, project_id: str, snapshot_id: int, source_id: str, book_slug: str, title: str,
                          concepts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Write `concepts/<book>/<chapter>.md` plus an index; returns wiki_chunk units for search (navigation aids)."""
    by_chapter: Dict[str, List[Dict[str, Any]]] = {}
    for c in concepts:
        by_chapter.setdefault(_chapter_of(c["heading_path"]), []).append(c)
    units: List[Dict[str, Any]] = []
    index = [f"# Concepts of {title}\n", f"Source: `{source_id}`. Pages cited as `[doc:{source_id} p.X-Y]`; read the page with `read_source` before citing.\n"]
    for chapter, items in sorted(by_chapter.items()):
        rel = f"concepts/{book_slug}/{chapter}.md"
        lines = [
            "---", f"id: concepts-{book_slug}-{chapter}", f"project_id: {project_id}", "type: concept", "status: verified", f"snapshot_id: {snapshot_id}",
            f"source_id: {source_id}", "---", f"# {title} - {chapter}", "",
        ]
        for c in items:
            pages = f"p.{c['page_start']}" if c["page_start"] == c["page_end"] else f"p.{c['page_start']}-{c['page_end']}"
            label = f" {c['label']}" if c["label"] else ""
            lines += [f"## {c['kind'].title()}{label}  `[doc:{source_id} {pages}]`", "", f"> {c['text']}", ""]
            if c.get("solution"):
                lines += ["**Worked solution (verbatim from the book):**", "", f"> {c['solution']}", ""]
        body = "\n".join(lines) + "\n"
        compiler._write_file(rel, body)
        index.append(f"- [{chapter}]({chapter}.md): {len(items)} concepts")
        units.append({
            "unit_id": "u_cn_" + _sha(f"{source_id}:{rel}")[:20], "project_id": project_id, "snapshot_id": snapshot_id, "source_id": source_id,
            "unit_type": "wiki_chunk", "symbol_or_path": rel, "heading_path": f"{title} > {chapter}", "content": body[:6000],
            "context_prefix": f"Book concepts | {title} | {chapter}", "indexed_text": f"Book concepts | {title} | {chapter}\n{body[:6000]}",
            "content_sha256": _sha(body), "parser_version": "book-concepts:1", "is_generated": True, "trust_tier": "generated",
            "metadata": {"book": title, "chapter": chapter},
        })
    compiler._write_file(f"concepts/{book_slug}/index.md", "\n".join(index) + "\n")
    return units


def ingest_book(
    project_id: str,
    book_file: Path,
    title: Optional[str] = None,
    version_label: str = "v1",
    skip_embeddings: bool = False,
    settings: Optional[AppSettings] = None,
    registry: Optional[ProviderRegistry] = None,
) -> Dict[str, Any]:
    from src.ingestion.lifecycle import record_publish
    from src.ingestion.pipeline import _embed_units_with_cache, _fail_snapshot

    settings = settings or get_settings()
    registry = registry or get_provider_registry()
    init_database(settings.database_url)
    if not Path(book_file).exists():
        raise FileNotFoundError(f"Book file not found: {book_file}")
    book_file = Path(book_file)
    title = title or book_file.stem
    book_slug = _slug(title)
    repo_db = KnowledgeRepository(settings.database_url)
    raw_dir = settings.raw_dir / project_id / "books"
    wiki_dir = settings.wiki_dir / project_id
    source_id = f"src_book_{_sha(f'{project_id}:{book_file.name}:{version_label}')[:12]}"

    with repo_db.connect() as conn:
        caps = detect_capabilities(conn)
        proj = repo_db.ensure_project(conn, project_id, name=project_id, wiki_path=str(wiki_dir), caps=caps)
        prev_snapshot_id = proj.get("active_snapshot_id")
        snapshot_id = repo_db.create_staging_snapshot(conn, project_id, trigger_type="book_ingest")
        try:
            parsed = parse_brd_document(project_id, snapshot_id, source_id, book_file, raw_dir, version_label)
            source_record = {
                "source_id": source_id, "project_id": project_id, "source_type": "book", "display_name": title, "uri": str(parsed.stored_raw_path),
                "version_label": version_label, "content_sha256": parsed.source_sha256, "parser_name": parsed.parser_name,
                "parser_version": parsed.parser_version, "page_count": parsed.page_count, "pages_passed_gates": parsed.pages_passed_gates,
                "quarantined_pages": parsed.quarantined_pages, "metadata": {"original_name": book_file.name, "title": title},
            }
            repo_db.upsert_source(conn, source_record)
            repo_db.insert_outline_nodes(conn, parsed.outline_nodes)
            repo_db.insert_units(conn, parsed.units)  # requirements are not extracted from a book

            concepts = extract_concepts(parsed.units)
            compiler = WikiCompiler(wiki_dir)
            compiler.write_source_card(source_record)
            outline_rel, req_rel = compiler.compile_brd_wiki(source_id, title, version_label, parsed.outline_nodes, [])
            (wiki_dir / req_rel).unlink(missing_ok=True)  # a book has no requirement table
            concept_units = compile_concept_pages(compiler, project_id, snapshot_id, source_id, book_slug, title, concepts)
            repo_db.insert_units(conn, concept_units)

            model_id, new_embs = None, 0
            all_units = parsed.units + concept_units
            if not skip_embeddings and all_units:
                model_id, new_embs, _hits = _embed_units_with_cache(repo_db, conn, project_id, all_units, registry, allow_offline_fallback=True)

            kinds: Dict[str, int] = {}
            for c in concepts:
                kinds[c["kind"]] = kinds.get(c["kind"], 0) + 1
            stats = {
                "file": book_file.name, "title": title, "source_id": source_id, "parser": parsed.parser_version, "page_count": parsed.page_count,
                "pages_passed_gates": parsed.pages_passed_gates, "quarantined_pages": parsed.quarantined_pages,
                "outline_sections": len(parsed.outline_nodes), "units_stored": len(parsed.units), "concepts": len(concepts), "concept_kinds": kinds,
                "worked_solutions": sum(1 for c in concepts if c.get("solution")), "outline_wiki": outline_rel, "embed_model": model_id, "new_embeddings": new_embs,
            }
            repo_db.publish_snapshot(conn, project_id, snapshot_id, model_id, None, stats, prev_snapshot_id=prev_snapshot_id,
                                     replaced_source_type="book", replaced_source_id=source_id)
            stats["lifecycle"] = record_publish(conn, project_id, "book", stats)
            compiler.append_log(f"Ingested book `{title}`: {parsed.page_count} pages, {len(concepts)} concepts, {stats['worked_solutions']} worked solutions")
            stats["wiki_commit"] = _git_commit_wiki(wiki_dir, f"Ingest book {title}")
            return stats
        except Exception as exc:
            _fail_snapshot(repo_db, conn, project_id, prev_snapshot_id, snapshot_id, "book", exc, replaced_source_id=source_id)
            raise
