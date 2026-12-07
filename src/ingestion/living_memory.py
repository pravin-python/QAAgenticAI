from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.config import AppSettings, get_settings
from src.ingestion.lesson_gate import (
    ADMITTED,
    CANDIDATE,
    DEFAULT_DEDUP_COSINE,
    REJECTED,
    evaluate_lesson,
    extract_recorded_root_causes,
    find_semantic_duplicate,
    store_candidate,
)
from src.ingestion.wiki_compiler import WikiCompiler, _git_commit_wiki


def _slug(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", text.strip()).strip("_").lower() or "general"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _db_sync(settings: Any, project_id: str, fn: Any) -> Dict[str, Any]:
    """Mirror a wiki write into PostgreSQL. The wiki file is already written; a database problem is reported, never raised."""
    url = getattr(settings, "database_url", None)
    if not url:
        return {"skipped": "no database configured"}
    try:
        from src.db.repository import KnowledgeRepository

        with KnowledgeRepository(url).connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 AS ok FROM projects WHERE project_id = %s", (project_id,))
                if not cur.fetchone():
                    return {"skipped": "project is not ingested yet"}
            return fn(conn)
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


def record_task(
    project_id: str,
    task_id: str,
    title: str,
    status: str = "planned",
    req_ids: Optional[List[str]] = None,
    commit_sha: Optional[str] = None,
    test_result: Optional[str] = None,
    notes: str = "",
    settings: Optional[AppSettings] = None,
) -> Dict[str, Any]:
    """
    Workflow 3 Event 1/3A: Deterministically record/update an engineering or QA task
    under `tasks/TASK-*.md`, linked to `REQ-*` IDs, commit SHA, and test results.
    """
    settings = settings or get_settings()
    wiki_dir = settings.wiki_dir / project_id
    compiler = WikiCompiler(wiki_dir)
    compiler.ensure_schema()
    compiler.ensure_living_memory_scaffolds()

    safe_id = re.sub(r"[^a-zA-Z0-9_-]+", "-", task_id.strip()).upper()
    rel_path = f"tasks/{safe_id}.md"
    reqs = [r.strip() for r in (req_ids or []) if r.strip()]
    req_yaml = "[" + ", ".join(reqs) + "]"

    content = f"""---
id: {safe_id}
project_id: {project_id}
type: task
status: {status}
requirements: {req_yaml}
commit: {commit_sha or 'unlinked'}
updated_at: {_utc_now()}
---

# {safe_id}: {title}

- **Status:** `{status}`
- **Linked Requirements:** {', '.join(f'`{r}`' for r in reqs) if reqs else 'None'}
- **Commit / PR:** `{commit_sha or 'N/A'}`
- **QA Test Result:** `{test_result or 'pending'}`

## Notes
{notes.strip() or 'No additional notes recorded.'}
"""
    compiler._write_file(rel_path, content)
    compiler.append_log(f"Recorded task `{safe_id}` (`{status}`) -> `{rel_path}`")
    wiki_commit = _git_commit_wiki(wiki_dir, f"Record task {safe_id} ({status})")

    def _mirror(conn: Any) -> Dict[str, Any]:
        from src.ingestion import lifecycle as lc

        lc.upsert_task(conn, project_id, safe_id, title, status, reqs)
        links = lc.sync_task_links(conn, project_id, safe_id, reqs, commit_sha, None)
        eid = lc.append_event(conn, project_id, "task_recorded", safe_id, {"status": status, "requirements": reqs, "commit": commit_sha, "test_result": test_result})
        return {"event_id": eid, "links": links}

    db_result = _db_sync(settings, project_id, _mirror)
    try:  # the system keeps the working-memory notebook: one progress note per task (best effort)
        from src.ingestion.auto_memory import note_task

        note_task(project_id, safe_id, title, status, reqs, test_result, settings)
    except Exception:
        pass
    return {
        "project_id": project_id,
        "task_id": safe_id,
        "status": status,
        "wiki_file": rel_path,
        "wiki_commit": wiki_commit,
        "database": db_result,
    }


def record_lesson(
    project_id: str,
    module_slug: str,
    symptom: str,
    root_cause: str,
    fix: str,
    evidence_span: str = "",
    test_ref: str = "",
    verified_by_test: bool = False,
    settings: Optional[AppSettings] = None,
    run_id: str = "",
    commit_sha: str = "",
    observed_at: str = "",
    _promotion_checked: bool = False,
    _trust_state: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Workflow 3 Event 3B: record a scoped QA root-cause & fix learning in `lessons/<module>.md`
    with a confirmation counter, but only through the admission gate (see lesson_gate.py):

    * admitted  : fix confirmed by a test that failed before and passed after (`test_ref` + `verified_by_test`)
                  and a code evidence span, AND (Phase 5A item 5, the default) confirmed by at least 2 independent
                  runs (see lesson_trust.py) -> written to `lessons/`. One run alone only keeps the lesson a candidate.
                  `LESSON_PROMOTION_MODE=single_run` restores the old one-run admission.
    * candidate : anything weaker -> kept in `.candidates/lessons.jsonl`, never shown to agents.
    * rejected  : no real root cause -> nothing is written ("no lesson").
    Strictly NEVER modifies `PROJECT_OVERVIEW.md` (Rule 3).

    `run_id`, `commit_sha` and `observed_at` identify the confirming run (used for the independence rule);
    `_promotion_checked` and `_trust_state` are internal (set by lesson_promotion after the rule was applied).
    """
    settings = settings or get_settings()
    wiki_dir = settings.wiki_dir / project_id
    compiler = WikiCompiler(wiki_dir)
    compiler.ensure_schema()
    compiler.ensure_living_memory_scaffolds()

    safe_mod = _slug(module_slug)
    decision = evaluate_lesson(symptom, root_cause, fix, evidence_span, test_ref, verified_by_test)
    def _mirror_lesson(status: str, origin: str):
        def run(conn: Any) -> Dict[str, Any]:
            from src.ingestion import lifecycle as lc

            lid, confirmations = lc.upsert_lesson(
                conn, project_id, safe_mod, symptom.strip(), root_cause.strip(), (fix or "").strip(), origin, status,
                [e for e in (evidence_span, test_ref) if e],
                state=_trust_state, lesson_id=(_trust_state or {}).get("lesson_id"),
            )
            eid = lc.append_event(conn, project_id, f"lesson_{status}", lid, {"module": safe_mod, "reasons": decision.reasons})
            return {"lesson_id": lid, "confirmations": confirmations, "event_id": eid}

        return run

    if decision.status == REJECTED:
        eid_info = _db_sync(settings, project_id, lambda conn: {"event_id": __import__("src.ingestion.lifecycle", fromlist=["x"]).append_event(
            conn, project_id, "lesson_rejected", safe_mod, {"reasons": decision.reasons})})
        return {"project_id": project_id, "module": safe_mod, "status": REJECTED, "reasons": decision.reasons, "wiki_file": None, "database": eid_info}
    if decision.status == CANDIDATE:
        stored = store_candidate(
            wiki_dir, safe_mod,
            {"symptom": symptom.strip(), "root_cause": root_cause.strip(), "fix": (fix or "").strip(),
             "evidence": evidence_span, "test_ref": test_ref, "verified_by_test": verified_by_test, "reasons": decision.reasons},
        )
        compiler.append_log(f"Lesson for `{safe_mod}` kept as a candidate: {'; '.join(decision.reasons)}")
        try:  # remember which scenario this candidate claims fails, so a later passing run can contradict it (lesson_trust.py)
            from src.ingestion import lesson_trust as lt

            lt.append_ledger(wiki_dir, {"kind": "claim", "lesson_key": lt.find_lesson_key(lt.read_ledger(wiki_dir), safe_mod, root_cause.strip()),
                                        "module": safe_mod, "root_cause": root_cause.strip(), "symptom": symptom.strip(), "test_ref": test_ref,
                                        "run_id": run_id, "commit_sha": commit_sha or lt.parse_evidence_commit(evidence_span)})
        except Exception:
            pass
        return {"project_id": project_id, "module": safe_mod, "status": CANDIDATE, "reasons": decision.reasons, "wiki_file": None, "candidate_file": stored,
                "database": _db_sync(settings, project_id, _mirror_lesson("candidate", "failure_only"))}

    if not _promotion_checked:
        from src.ingestion import lesson_trust as lt

        if lt.promotion_mode(settings) == lt.TWO_CONFIRMATIONS:
            from src.ingestion.lesson_promotion import hold_or_promote

            return hold_or_promote(project_id, safe_mod, symptom=symptom, root_cause=root_cause, fix=fix, evidence_span=evidence_span,
                                   test_ref=test_ref, run_id=run_id, commit_sha=commit_sha, observed_at=observed_at, settings=settings)

    evidence_span = f"{evidence_span}" + (f" | test: {test_ref}" if test_ref else "")
    rel_path = f"lessons/{safe_mod}.md"
    full_path = wiki_dir / rel_path
    now = _utc_now()

    if full_path.exists():
        existing = full_path.read_text(encoding="utf-8", errors="replace")
        # If same or semantically duplicate root_cause (cosine >= 0.85) already recorded,
        # increment confirmation_count instead of duplicating (deterministic gate, no LLM rewrite).
        norm_rc = root_cause.strip().lower()
        exact_hit = bool(norm_rc and norm_rc in existing.lower())
        sem_hit = None if exact_hit else find_semantic_duplicate(
            root_cause.strip(),
            extract_recorded_root_causes(existing),
            threshold=DEFAULT_DEDUP_COSINE,
        )
        if exact_hit or sem_hit is not None:
            m = re.search(r"confirmation_count:\s*(\d+)", existing)
            new_count = (int(m.group(1)) + 1) if m else 2
            updated = (
                re.sub(r"confirmation_count:\s*\d+", f"confirmation_count: {new_count}", existing, count=1)
                if m
                else existing
            )
            sim_note = f", semantic_similarity: {sem_hit[1]}" if sem_hit else ""
            updated += f"\n- Confirmed again on `{now}` (evidence: `{evidence_span or 'n/a'}`{sim_note}).\n"
            compiler._write_file(rel_path, updated)
            compiler.append_log(f"Confirmed lesson in `{rel_path}` (count={new_count}{sim_note})")
            wiki_commit = _git_commit_wiki(wiki_dir, f"Confirm lesson for {safe_mod} (count={new_count})")
            return {
                "project_id": project_id,
                "module": safe_mod,
                "status": ADMITTED,
                "deduplicated": True,
                "semantic_similarity": sem_hit[1] if sem_hit else 1.0,
                "database": _db_sync(settings, project_id, _mirror_lesson("admitted", "fix_confirmed")),
                "wiki_file": rel_path,
                "confirmation_count": new_count,
                "wiki_commit": wiki_commit,
            }
        entry = (
            f"\n## Lesson ({now})\n"
            f"- **Symptom:** {symptom.strip()}\n"
            f"- **Root Cause:** {root_cause.strip()}\n"
            f"- **Fix:** {fix.strip()}\n"
            f"- **Evidence:** `{evidence_span or 'n/a'}`\n"
        )
        m = re.search(r"confirmation_count:\s*(\d+)", existing)
        count = int(m.group(1)) if m else 1
        compiler._write_file(rel_path, existing.rstrip() + "\n" + entry)
        compiler.append_log(f"Appended QA lesson to `{rel_path}`")
        wiki_commit = _git_commit_wiki(wiki_dir, f"Append QA lesson for {safe_mod}")
        return {
            "project_id": project_id,
            "module": safe_mod,
            "status": ADMITTED,
                "database": _db_sync(settings, project_id, _mirror_lesson("admitted", "fix_confirmed")),
            "wiki_file": rel_path,
            "confirmation_count": count,
            "wiki_commit": wiki_commit,
        }

    content = f"""---
id: lesson-{safe_mod}
project_id: {project_id}
type: lesson
module: {safe_mod}
confirmation_count: 1
updated_at: {now}
---

# QA Lessons Learned — `{safe_mod}`

## Lesson ({now})
- **Symptom:** {symptom.strip()}
- **Root Cause:** {root_cause.strip()}
- **Fix:** {fix.strip()}
- **Evidence:** `{evidence_span or 'n/a'}`
"""
    compiler._write_file(rel_path, content)
    compiler.append_log(f"Created scoped QA lesson `{rel_path}`")
    wiki_commit = _git_commit_wiki(wiki_dir, f"Create QA lesson for {safe_mod}")
    return {
        "project_id": project_id,
        "module": safe_mod,
        "status": ADMITTED,
                "database": _db_sync(settings, project_id, _mirror_lesson("admitted", "fix_confirmed")),
        "wiki_file": rel_path,
        "confirmation_count": 1,
        "wiki_commit": wiki_commit,
    }


def record_decision(
    project_id: str,
    adr_id: str,
    title: str,
    context: str,
    decision: str,
    consequences: str = "",
    status: str = "accepted",
    settings: Optional[AppSettings] = None,
) -> Dict[str, Any]:
    """Deterministically record an Architecture Decision Record under `decisions/ADR-*.md`."""
    settings = settings or get_settings()
    wiki_dir = settings.wiki_dir / project_id
    compiler = WikiCompiler(wiki_dir)
    compiler.ensure_schema()
    compiler.ensure_living_memory_scaffolds()

    safe_id = re.sub(r"[^a-zA-Z0-9_-]+", "-", adr_id.strip()).upper()
    rel_path = f"decisions/{safe_id}.md"
    content = f"""---
id: {safe_id}
project_id: {project_id}
type: decision
status: {status}
updated_at: {_utc_now()}
---

# {safe_id}: {title}

## Context
{context.strip()}

## Decision
{decision.strip()}

## Consequences
{consequences.strip() or 'Not specified.'}
"""
    compiler._write_file(rel_path, content)
    compiler.append_log(f"Recorded ADR `{safe_id}` (`{status}`) -> `{rel_path}`")
    wiki_commit = _git_commit_wiki(wiki_dir, f"Record ADR {safe_id}")
    return {
        "project_id": project_id,
        "adr_id": safe_id,
        "status": status,
        "wiki_file": rel_path,
        "wiki_commit": wiki_commit,
    }
