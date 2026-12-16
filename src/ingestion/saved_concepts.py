from __future__ import annotations

"""
Save a chat answer as a wiki concept (human-approved, evidence re-verified).

Lifecycle (same pattern as the business glossary):  proposed -> approved | rejected,  approved -> stale.

* `propose_concept` copies one grounded chat turn out of `chat_turn_log`. Only turns that carry real code or document
  citations qualify, so an answer with no evidence can never become a concept. The hash of every cited code span is stored.
* `approve_concept` is human-only (`--by` is required, agents never call it). Every cited span is read again from the
  pinned commit; if a span cannot be read, or its text no longer matches the stored hash, approval is refused. Only then is
  `concepts/<slug>.md` written, logged and committed to the wiki git.
* `check_concepts` re-reads approved concepts against the ACTIVE snapshot and marks a concept `stale` (and its page) when a
  cited span changed or disappeared, so an old answer never keeps looking current.

Chat never writes to the wiki on its own; nothing here runs unless a person asks for it.
"""

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.config import AppSettings, get_settings
from src.db.connection import get_connection
from src.ingestion.git_ingestor import read_repo_lines, resolve_mirror_dir
from src.ingestion.living_memory import _slug, _utc_now
from src.ingestion.wiki_compiler import WikiCompiler, _git_commit_wiki
from src.ingestion.concept_hygiene import partial_banner, relocate as relocate_span
from src.retrieval.evidence import ParsedCitation, extract_citations, parse_citation

GROUNDED_VERDICTS = {"grounded", "partial"}
MAX_ANSWER_CHARS = 20000


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _active_snapshot(conn: Any, project_id: str) -> Optional[int]:
    with conn.cursor() as cur:
        cur.execute("SELECT active_snapshot_id FROM projects WHERE project_id = %s", (project_id,))
        row = cur.fetchone()
    return int(row["active_snapshot_id"]) if row and row.get("active_snapshot_id") else None


def _mirror_dir(conn: Any, project_id: str, settings: AppSettings) -> Path:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT metadata FROM sources WHERE project_id = %s AND source_type = 'github_repo' ORDER BY ingested_at DESC LIMIT 1",
            (project_id,),
        )
        row = cur.fetchone()
    meta = (row or {}).get("metadata") or {}
    return resolve_mirror_dir(meta.get("mirror_dir"), settings.raw_dir, project_id)


def _active_commit(conn: Any, project_id: str, snapshot_id: int, path: str) -> Optional[str]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT commit_sha FROM knowledge_units
            WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL
              AND unit_type IN ('code_symbol', 'code_file') AND commit_sha IS NOT NULL
            ORDER BY (symbol_or_path = %s OR symbol_or_path LIKE %s) DESC
            LIMIT 1
            """,
            (project_id, snapshot_id, path, path + "::%"),
        )
        row = cur.fetchone()
    return row["commit_sha"] if row else None


def _span_text(mirror: Path, cite: ParsedCitation, commit: Optional[str]) -> str:
    return read_repo_lines(
        mirror, cite.key or "", cite.start, cite.end, commit_sha=commit, allow_worktree_fallback=False
    )


def _doc_page_exists(conn: Any, project_id: str, snapshot_id: int, cite: ParsedCitation) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT 1 FROM knowledge_units
            WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL
              AND (%s::text IS NULL OR source_id = %s)
              AND pdf_page_start IS NOT NULL
              AND pdf_page_start <= %s AND COALESCE(pdf_page_end, pdf_page_start) >= %s
            LIMIT 1
            """,
            (project_id, snapshot_id, cite.key, cite.key, cite.end, cite.start),
        )
        return cur.fetchone() is not None


def _citations_of(turn: Dict[str, Any]) -> List[ParsedCitation]:
    """Real evidence citations of a turn: from the answer text and the stored list; wiki pages never count."""
    found: Dict[str, ParsedCitation] = {c.raw: c for c in extract_citations(turn.get("answer") or "")}
    for raw in turn.get("citations") or []:
        parsed = parse_citation(str(raw).strip("[] "))
        if parsed and parsed.raw not in found:
            found[parsed.raw] = parsed
    return [c for c in found.values() if c.kind in {"code", "doc"}]


def _verify(conn: Any, project_id: str, snapshot_id: int, mirror: Path, entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Read every stored citation again. A code span must still hash to the stored value at its own pinned commit."""
    out: List[Dict[str, Any]] = []
    for entry in entries:
        cite = parse_citation(entry["citation"])
        result = {"citation": entry["citation"], "ok": False, "reason": ""}
        if cite is None:
            result["reason"] = "not a citation"
        elif cite.kind == "code":
            if not cite.commit:
                result["reason"] = "no commit pinned in the citation"
            else:
                try:
                    text = _span_text(mirror, cite, cite.commit)
                except Exception as exc:
                    text = ""
                    result["reason"] = f"cannot read the span: {type(exc).__name__}"
                if text:
                    if entry.get("sha256") and _sha(text) != entry["sha256"]:
                        result["reason"] = "span text differs from what was cited"
                    else:
                        result["ok"] = True
                elif not result["reason"]:
                    result["reason"] = "span is empty"
        else:
            if _doc_page_exists(conn, project_id, snapshot_id, cite):
                result["ok"] = True
            else:
                result["reason"] = "document pages not found in the active snapshot"
        out.append(result)
    return out


def _doc_text(conn: Any, project_id: str, snapshot_id: int, cite: ParsedCitation) -> str:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT content FROM knowledge_units
            WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL
              AND (%s::text IS NULL OR source_id = %s) AND pdf_page_start IS NOT NULL
              AND pdf_page_start <= %s AND COALESCE(pdf_page_end, pdf_page_start) >= %s
            ORDER BY pdf_page_start LIMIT 6
            """,
            (project_id, snapshot_id, cite.key, cite.key, cite.end, cite.start),
        )
        return "\n\n".join(r["content"] for r in cur.fetchall())[:6000]


def _cited_text(conn: Any, project_id: str, snapshot_id: int, mirror: Path, cite: ParsedCitation) -> Optional[str]:
    """Exactly what the citation points at: a code span at its own pinned commit, or the cited document pages."""
    try:
        if cite.kind == "code":
            return _span_text(mirror, cite, cite.commit) if cite.commit else None
        return _doc_text(conn, project_id, snapshot_id, cite) or None
    except Exception:
        return None


def _support(conn: Any, project_id: str, snapshot_id: int, mirror: Path, answer: str, settings: AppSettings) -> Dict[str, Any]:
    """Does each cited span really support the sentence that cites it? Deterministic (token overlap, no model call)."""
    from src.retrieval.support_check import check_support

    return check_support(
        answer,
        lambda c: _cited_text(conn, project_id, snapshot_id, mirror, c),
        min_overlap=settings.support_min_overlap,
        band=settings.support_dispute_band,
    )


def review_concept(
    project_id: str, slug: str, max_chars: int = 1500, settings: Optional[AppSettings] = None
) -> Dict[str, Any]:
    """Everything a person needs to decide: the saved answer, the TEXT each citation points at, whether it still verifies and
    whether it supports the claim next to it. Read-only."""
    settings = settings or get_settings()
    with get_connection(settings.database_url) as conn:
        snapshot_id = _active_snapshot(conn, project_id)
        if snapshot_id is None:
            raise ValueError(f"Project '{project_id}' has no active published snapshot.")
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM saved_concepts WHERE project_id = %s AND slug = %s", (project_id, slug))
            row = cur.fetchone()
        if not row:
            raise KeyError(f"Concept '{slug}' not found in project '{project_id}'.")
        row = dict(row)
        mirror = _mirror_dir(conn, project_id, settings)
        checks = {c["citation"]: c for c in _verify(conn, project_id, snapshot_id, mirror, row["citations"] or [])}
        evidence = []
        for entry in row["citations"] or []:
            cite = parse_citation(entry["citation"])
            text = _cited_text(conn, project_id, snapshot_id, mirror, cite) if cite else None
            evidence.append(
                {
                    "citation": entry["citation"],
                    "verifies": checks[entry["citation"]]["ok"],
                    "problem": checks[entry["citation"]]["reason"] or None,
                    "text": (text[:max_chars] + ("\n..." if len(text) > max_chars else "")) if text else None,
                }
            )
        support = _support(conn, project_id, snapshot_id, mirror, row["answer"], settings)
    ok = all(e["verifies"] for e in evidence) and bool(evidence)
    return {
        "slug": row["slug"],
        "status": row["status"],
        "question": row["question"],
        "answer": row["answer"],
        "evidence": evidence,
        "support": {
            "claims_checked": support["claims_checked"],
            "supported": support["supported"],
            "unsupported": support["unsupported"],
            "passed": support["passed"],
        },
        "can_approve": ok and support["passed"],
        "how_to_approve": f"qa_kb.py approve-concept -p {project_id} --slug {row['slug']} --by <name>"
        + ("" if support["passed"] else "   (add --accept-unsupported only if you read the evidence and the claims are right)"),
    }


def propose_concept(
    project_id: str,
    session_id: str,
    turn_no: int,
    title: Optional[str] = None,
    proposed_by: Optional[str] = None,
    settings: Optional[AppSettings] = None,
    allow_volatile: bool = False,
) -> Dict[str, Any]:
    """Copy one grounded chat turn into `saved_concepts` as `proposed`. Nothing is written to the wiki yet.

    A count or a structured listing is refused (it is out of date as soon as the code changes) unless `allow_volatile` is set;
    then it is saved with an expiry. A `partial` answer is saved with that verdict, and its page carries a visible label."""
    settings = settings or get_settings()
    with get_connection(settings.database_url) as conn:
        snapshot_id = _active_snapshot(conn, project_id)
        if snapshot_id is None:
            raise ValueError(f"Project '{project_id}' has no active published snapshot.")
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT question, answer, verdict, citations FROM chat_turn_log
                WHERE session_id = %s AND project_id = %s AND turn_no = %s
                ORDER BY turn_id DESC LIMIT 1
                """,
                (session_id, project_id, int(turn_no)),
            )
            turn = cur.fetchone()
        if not turn:
            raise KeyError(f"No turn {turn_no} in session '{session_id}' for project '{project_id}'.")
        if (turn["verdict"] or "").lower() not in GROUNDED_VERDICTS:
            raise ValueError(f"Only grounded answers can be saved (this turn was '{turn['verdict']}').")
        answer = (turn["answer"] or "").strip()
        if not answer or len(answer) > MAX_ANSWER_CHARS:
            raise ValueError("The answer is empty or too long to save as a concept.")
        cites = _citations_of(dict(turn))
        if not cites:
            raise ValueError("This answer has no code or document citations, so it cannot become a concept.")
        from src.ingestion.concept_hygiene import classify_volatility, expiry_for, span_anchor

        volatility = classify_volatility(turn["question"], answer)
        if volatility["volatile"] and not allow_volatile:
            raise ValueError(
                f"This is a {volatility['kind']} answer ({'; '.join(volatility['reasons'])}); it is out of date as soon as the code changes, "
                f"so it is not saved as a concept. Ask it again when needed, or pass --allow-volatile to save it with an expiry."
            )
        expires_at = expiry_for(volatility, settings)
        verdict = (turn["verdict"] or "").lower()

        mirror = _mirror_dir(conn, project_id, settings)
        entries: List[Dict[str, Any]] = []
        for cite in cites:
            digest, anchor = None, {}
            if cite.kind == "code" and cite.commit:
                try:
                    span = _span_text(mirror, cite, cite.commit)
                    digest, anchor = _sha(span), span_anchor(span)  # the anchor lets the check find the code again if it moves
                except Exception:
                    digest = None
            entries.append({"citation": cite.raw, "kind": cite.kind, "sha256": digest, **anchor})

        concept_title = (title or turn["question"]).strip().replace("\n", " ")[:120]
        slug = _slug(concept_title)[:80]
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status FROM saved_concepts WHERE project_id = %s AND slug = %s", (project_id, slug)
            )
            existing = cur.fetchone()
            if existing and existing["status"] == "approved":
                raise ValueError(f"Concept '{slug}' is already approved. Choose another title.")
            cur.execute(
                """
                INSERT INTO saved_concepts
                    (project_id, slug, title, status, question, answer, citations, source_session_id,
                     source_turn_no, snapshot_id, proposed_by)
                VALUES (%s, %s, %s, 'proposed', %s, %s, %s::jsonb, %s, %s, %s, %s)
                ON CONFLICT (project_id, slug) DO UPDATE SET
                    title = EXCLUDED.title, status = 'proposed', question = EXCLUDED.question,
                    answer = EXCLUDED.answer, citations = EXCLUDED.citations,
                    source_session_id = EXCLUDED.source_session_id, source_turn_no = EXCLUDED.source_turn_no,
                    snapshot_id = EXCLUDED.snapshot_id, proposed_by = EXCLUDED.proposed_by,
                    decided_by = NULL, decision_note = NULL, decided_at = NULL, updated_at = now()
                RETURNING concept_id
                """,
                (
                    project_id, slug, concept_title, turn["question"], answer, json.dumps(entries),
                    session_id, int(turn_no), snapshot_id, (proposed_by or "").strip() or None,
                ),
            )
            concept_id = cur.fetchone()["concept_id"]
            cur.execute(
                "UPDATE saved_concepts SET verdict = %s, volatility = %s, expires_at = %s WHERE concept_id = %s",
                (verdict, volatility["kind"], expires_at, concept_id),
            )
        conn.commit()
    return {
        "concept_id": int(concept_id),
        "slug": slug,
        "title": concept_title,
        "status": "proposed",
        "verdict": verdict,
        "volatility": volatility["kind"],
        "expires_at": expires_at.isoformat(timespec="seconds") if expires_at else None,
        "citations": len(entries),
        "next_step": (
            f"A person reads the evidence: qa_kb.py review-concept -p {project_id} --slug {slug}, "
            f"then approves it: qa_kb.py approve-concept -p {project_id} --slug {slug} --by <name>"
        ),
    }


def list_concepts(project_id: str, status: Optional[str] = None, settings: Optional[AppSettings] = None) -> List[Dict[str, Any]]:
    settings = settings or get_settings()
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT slug, title, status, verdict, volatility, expires_at, source_session_id, source_turn_no, decided_by, created_at,
                       decided_at, jsonb_array_length(citations) AS citations
                FROM saved_concepts WHERE project_id = %s AND (%s::text IS NULL OR status = %s)
                ORDER BY created_at DESC
                """,
                (project_id, status, status),
            )
            return [dict(r) for r in cur.fetchall()]


def get_concept(project_id: str, slug: str, settings: Optional[AppSettings] = None) -> Dict[str, Any]:
    settings = settings or get_settings()
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM saved_concepts WHERE project_id = %s AND slug = %s", (project_id, slug))
            row = cur.fetchone()
    if not row:
        raise KeyError(f"Concept '{slug}' not found in project '{project_id}'.")
    return dict(row)


def _page(row: Dict[str, Any], status: str, approver: str, overridden: bool = False) -> str:
    lines = [
        "---",
        f"id: {row['slug']}",
        f"project_id: {row['project_id']}",
        "type: concept",
        f"status: {status}",
        "origin: chat_answer",
        f"approved_by: {approver}",
        f"approved_at: {_utc_now()}",
        f"snapshot_id: {row.get('snapshot_id')}",
        f"support_check: {'overridden by approver' if overridden else 'passed'}",
        f"evidence_verdict: {row.get('verdict') or 'grounded'}",
        f"expires_at: {row['expires_at'].strftime('%Y-%m-%dT%H:%M:%SZ') if row.get('expires_at') else 'never'}",
        "---",
        "",
        f"# {row['title']}",
        "",
        f"> Saved from a chat answer and approved by {approver}. Every citation below was read again from source when it was approved.",
        "",
    ]
    banner = partial_banner(row.get("verdict"))
    if banner:
        lines += [banner, ""]
    if row.get("expires_at"):
        lines += [f"> Short-lived: this concept expires on {row['expires_at']:%Y-%m-%d} ({row.get('volatility') or 'volatile'} answer).", ""]
    lines += [
        "## Question",
        "",
        row["question"].strip(),
        "",
        "## Answer",
        "",
        row["answer"].strip(),
        "",
        "## Evidence",
        "",
    ]
    lines += [f"- `{c['citation']}`" for c in (row.get("citations") or [])]
    return "\n".join(lines) + "\n"


def approve_concept(
    project_id: str,
    slug: str,
    approved_by: str,
    reject: bool = False,
    note: str = "",
    accept_unsupported: bool = False,
    settings: Optional[AppSettings] = None,
) -> Dict[str, Any]:
    """Human-only approval (or rejection). Approval re-verifies every citation, checks that each cited span supports the claim
    next to it, then writes `concepts/<slug>.md` and makes the concept searchable. `accept_unsupported` is the person's explicit
    override of the support check; it is recorded."""
    settings = settings or get_settings()
    approver = (approved_by or "").strip()
    if not approver:
        raise ValueError("--by (person's name) is required.")
    with get_connection(settings.database_url) as conn:
        snapshot_id = _active_snapshot(conn, project_id)
        if snapshot_id is None:
            raise ValueError(f"Project '{project_id}' has no active published snapshot.")
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM saved_concepts WHERE project_id = %s AND slug = %s", (project_id, slug))
            row = cur.fetchone()
        if not row:
            raise KeyError(f"Concept '{slug}' not found in project '{project_id}'.")
        row = dict(row)

        overridden = False
        if reject:
            new_status, wiki_path, checks = "rejected", None, []
        else:
            mirror = _mirror_dir(conn, project_id, settings)
            checks = _verify(conn, project_id, snapshot_id, mirror, row["citations"] or [])
            bad = [c for c in checks if not c["ok"]]
            if bad or not checks:
                detail = "; ".join(f"{c['citation']}: {c['reason']}" for c in bad) or "no citations"
                raise ValueError(f"Cannot approve '{slug}'; evidence did not verify: {detail}")
            support = _support(conn, project_id, snapshot_id, mirror, row["answer"], settings)
            if not support["passed"]:
                if not accept_unsupported:
                    claims = "; ".join(f"{u['claim'][:90]} [{u['citation']}]" for u in support["unsupported"][:3])
                    raise ValueError(
                        f"Cannot approve '{slug}'; {len(support['unsupported'])} claim(s) are not supported by the cited text: {claims}. "
                        f"Read it with `review-concept`; use --accept-unsupported only if you checked it yourself."
                    )
                overridden = True
                note = (note + " " if note else "") + f"[support check overridden by {approver}]"
            new_status = "approved"
            wiki_dir = settings.wiki_dir / project_id
            compiler = WikiCompiler(wiki_dir)
            compiler.ensure_schema()
            compiler.ensure_living_memory_scaffolds()
            wiki_path = f"concepts/{row['slug']}.md"
            compiler._write_file(wiki_path, _page(row, "approved", approver, overridden))
            compiler.append_log(f"Concept approved from chat by {approver}: `{wiki_path}`")
            _git_commit_wiki(wiki_dir, f"concept: approve {row['slug']} ({approver})")

        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE saved_concepts SET status = %s, decided_by = %s, decision_note = %s, wiki_path = %s,
                       decided_at = now(), updated_at = now()
                WHERE project_id = %s AND slug = %s
                """,
                (new_status, approver, note or None, wiki_path, project_id, slug),
            )
        conn.commit()
    searchable = materialize_concepts(project_id, snapshot_id, settings)
    if new_status == "approved":
        try:  # the system keeps the working-memory notebook (best effort)
            from src.ingestion.auto_memory import note_concept

            note_concept(project_id, row["title"], "approved", f"approved by {approver}" + (" (support check overridden)" if overridden else ""), settings)
        except Exception:
            pass
    return {
        "slug": slug, "status": new_status, "wiki_path": wiki_path, "verified_citations": len(checks),
        "searchable": searchable,
    }


def check_concepts(project_id: str, settings: Optional[AppSettings] = None) -> Dict[str, Any]:
    """Re-read approved concepts against the ACTIVE snapshot; mark one `stale` when a cited code span changed or vanished."""
    settings = settings or get_settings()
    stale: List[Dict[str, Any]] = []
    relocated: List[Dict[str, Any]] = []
    checked = 0
    with get_connection(settings.database_url) as conn:
        snapshot_id = _active_snapshot(conn, project_id)
        if snapshot_id is None:
            return {"checked": 0, "stale": [], "note": "no active snapshot"}
        mirror = _mirror_dir(conn, project_id, settings)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT slug, citations, wiki_path, expires_at, (expires_at IS NOT NULL AND expires_at < now()) AS expired "
                "FROM saved_concepts WHERE project_id = %s AND status = 'approved'",
                (project_id,),
            )
            rows = [dict(r) for r in cur.fetchall()]
        for row in rows:
            checked += 1
            reasons: List[str] = []
            moved: List[Dict[str, Any]] = []
            if row.get("expired"):
                reasons.append(f"expired on {row['expires_at']:%Y-%m-%d}: a count or listing is only trusted for a short time")
            for entry in row["citations"] or []:
                cite = parse_citation(entry["citation"])
                if cite is None:
                    continue
                if cite.kind == "doc":
                    if not _doc_page_exists(conn, project_id, snapshot_id, cite):
                        reasons.append(f"{cite.raw}: document pages are gone")
                    continue
                current = _active_commit(conn, project_id, snapshot_id, cite.key or "")
                if not current:
                    reasons.append(f"{cite.raw}: file is no longer in the snapshot")
                    continue
                try:
                    text = _span_text(mirror, cite, current)
                except Exception:
                    reasons.append(f"{cite.raw}: span cannot be read at the current commit")
                    continue
                if entry.get("sha256") and _sha(text) != entry["sha256"]:
                    # the same line numbers now hold other text: look for the cited text by CONTENT before calling it stale
                    # (two lines added above the span move it but do not change it)
                    where = None
                    try:
                        try:
                            pinned = _span_text(mirror, cite, cite.commit) if cite.commit else ""
                        except Exception:
                            pinned = ""  # the pinned commit is gone from the mirror: the normalized lines stored with the citation take over
                        where = relocate_span(
                            entry, pinned,
                            read_repo_lines(mirror, cite.key or "", 1, 10_000_000, commit_sha=current, allow_worktree_fallback=False),
                            cite.start,
                        )
                    except Exception:
                        where = None
                    if where:
                        moved.append({"citation": cite.raw, "now_at": f"{cite.key}:{where['start']}-{where['end']}@{current[:10]}"})
                        entry["relocated_to"] = {**where, "commit": current}
                    else:
                        reasons.append(f"{cite.raw}: the cited lines changed")
            if moved and not reasons:
                with conn.cursor() as cur:
                    cur.execute("UPDATE saved_concepts SET citations = %s::jsonb, updated_at = now() WHERE project_id = %s AND slug = %s",
                                (json.dumps(row["citations"]), project_id, row["slug"]))
                conn.commit()
                relocated.append({"slug": row["slug"], "moved": moved})
            if reasons:
                stale.append({"slug": row["slug"], "reasons": reasons})
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE saved_concepts SET status = 'stale', decision_note = %s, updated_at = now() "
                        "WHERE project_id = %s AND slug = %s",
                        ("; ".join(reasons)[:1000], project_id, row["slug"]),
                    )
                conn.commit()
                try:  # the system keeps the working-memory notebook (best effort)
                    from src.ingestion.auto_memory import note_concept

                    with conn.cursor() as _c:  # same note title as the "approved" note, so one note per concept
                        _c.execute("SELECT title FROM saved_concepts WHERE project_id = %s AND slug = %s", (project_id, row["slug"]))
                        _t = _c.fetchone()
                    note_concept(project_id, (_t or {}).get("title") or row["slug"], "stale", "; ".join(reasons)[:300], settings)
                except Exception:
                    pass
                if row.get("wiki_path"):
                    page = settings.wiki_dir / project_id / row["wiki_path"]
                    if page.exists():
                        text = page.read_text(encoding="utf-8")
                        page.write_text(text.replace("status: approved", "status: stale", 1), encoding="utf-8")
        if stale:
            wiki_dir = settings.wiki_dir / project_id
            WikiCompiler(wiki_dir).append_log(f"Concept check: {len(stale)} concept(s) marked stale")
            _git_commit_wiki(wiki_dir, f"concept: mark {len(stale)} stale")
    return {"checked": checked, "stale": stale, **({"relocated": relocated} if relocated else {})}


def concept_unit(row: Dict[str, Any], project_id: str, snapshot_id: int) -> Dict[str, Any]:
    """The search unit of one approved concept. It is a generated navigation aid (never citable); it carries the saved citations
    so the agent can read those spans again and cite what it read."""
    rel = "concepts/" + row["slug"] + ".md"
    cites = [c["citation"] for c in (row.get("citations") or [])]
    content = (
        "Approved concept: " + row["title"] + "\n\nQuestion: " + row["question"].strip()
        + "\n\nSaved answer:\n" + row["answer"].strip()
        + "\n\nSaved evidence (read these again before citing):\n" + "\n".join("- " + c for c in cites)
    )[:8000]
    if (row.get("verdict") or "").lower() == "partial":
        content = "PARTIAL ANSWER: only part of this answer was backed by the cited evidence. Treat it as incomplete.\n\n" + content
    prefix = f"Approved Concept: {row['title']} (approved by {row.get('decided_by') or 'a person'}; shortcut, confirm from source)"
    if (row.get("verdict") or "").lower() == "partial":
        prefix = "[PARTIAL] " + prefix
    return {
        "unit_id": "u_concept_" + _sha(project_id + ":" + row["slug"])[:18],
        "project_id": project_id,
        "snapshot_id": snapshot_id,
        "source_id": "wiki:" + project_id,
        "unit_type": "wiki_chunk",
        "symbol_or_path": rel,
        "heading_path": ("concepts > " + row["title"])[:200],
        "content": content,
        "context_prefix": prefix,
        "indexed_text": prefix + "\n" + content,
        "content_sha256": _sha(content),
        "parser_version": "saved_concept:1.0",
        "is_generated": True,
        "trust_tier": "derived_verified",
        "metadata": {
            "wiki_file": rel, "concept": row["slug"], "approved_by": row.get("decided_by"), "saved_citations": cites,
        },
    }


def materialize_concepts(project_id: str, snapshot_id: Optional[int] = None, settings: Optional[AppSettings] = None) -> Dict[str, Any]:
    """Make the approved concepts searchable in a snapshot (the active one by default) and take stale / rejected ones out.
    Idempotent. A new snapshot does not carry these units over by itself, so every ingest calls `sync_concepts`."""
    from src.db.repository import KnowledgeRepository

    settings = settings or get_settings()
    try:
        repo = KnowledgeRepository(settings.database_url)
        with repo.connect() as conn:
            snapshot_id = snapshot_id or _active_snapshot(conn, project_id)
            if snapshot_id is None:
                return {"indexed": 0, "removed": 0, "note": "no active snapshot"}
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM saved_concepts WHERE project_id = %s", (project_id,))
                rows = [dict(r) for r in cur.fetchall()]
            live = [r for r in rows if r["status"] == "approved"]
            dead = [r for r in rows if r["status"] != "approved"]
            if live:
                repo.insert_units(conn, [concept_unit(r, project_id, snapshot_id) for r in live])
            removed = 0
            if dead:
                ids = [concept_unit(r, project_id, snapshot_id)["unit_id"] for r in dead]
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE knowledge_units SET valid_until = now() WHERE project_id = %s AND snapshot_id = %s "
                        "AND unit_id = ANY(%s) AND valid_until IS NULL",
                        (project_id, snapshot_id, ids),
                    )
                    removed = cur.rowcount
                conn.commit()
            return {"indexed": len(live), "removed": removed, "snapshot_id": snapshot_id}
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


def sync_concepts(project_id: str, snapshot_id: Optional[int] = None, settings: Optional[AppSettings] = None) -> Dict[str, Any]:
    """After an ingest: re-check approved concepts against the new snapshot (changed evidence -> stale), then make the rest
    searchable in it. Never raises; the ingest must not fail because of a concept."""
    settings = settings or get_settings()
    try:
        checked = check_concepts(project_id, settings)
    except Exception as exc:
        checked = {"error": f"{type(exc).__name__}: {exc}"}
    return {"check": checked, "search": materialize_concepts(project_id, snapshot_id, settings)}
