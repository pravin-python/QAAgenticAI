from __future__ import annotations

"""
Phase 5A item 5: apply the 2-confirmation rule, contradictions and trust metadata to lessons.

Entry points
  * `hold_or_promote`        called by `living_memory.record_lesson` when the gate says "fix confirmed". One run is a
                             confirmation, not an admission: the lesson stays a hidden candidate until `required`
                             independent runs confirmed it, then it is written to `lessons/<module>.md`.
  * `record_contradiction`   quarantine (first contradiction) or retire (second) a lesson and take it out of
                             `lessons/<module>.md`. Sets `lessons.status`, `contradictions`, the trust metadata and an event.
  * `apply_run_observation`  look at a finished test run and contradict the lessons it disproves:
                               - `passed_without_fix`: the scenario a candidate claims fails passed again on the SAME
                                 commit (both commits known and equal), so the failure is not reproducible (flaky or
                                 environmental);
                               - `failed_after_fix`: the scenario failed again after a fix was confirmed.
  * `reinstate`              a named person puts a quarantined or retired lesson back to candidate.

The ledger (`lesson_trust.py`) is the source of truth; the database only mirrors it and is optional.
"""

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.config import AppSettings, get_settings
from src.ingestion import lesson_trust as lt
from src.ingestion.lesson_gate import ADMITTED, CANDIDATE, store_candidate

_RUN_IN_REF = re.compile(r"passed:([A-Za-z0-9_.:-]+)")
_FAILED_IN_REF = re.compile(r"failed:([A-Za-z0-9_.:-]+)")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _core_ref(test_ref: str) -> str:
    """The test reference without the trailing `(failed:<run> -> passed:<run>)` note added by the triage loop."""
    return re.sub(r"\s*\(failed:.*\)\s*$", "", test_ref or "").strip()


def ref_matches(ledger_ref: str, case_ref: str, case_name: str = "") -> bool:
    """Does a test reference stored with a lesson name the given JUnit case?"""
    a, b = _core_ref(ledger_ref).lower(), (case_ref or "").lower()
    if not a or not (b or case_name):
        return False
    if a == b:
        return True
    tail = a.split("::")[-1].strip()
    name = (case_name or "").lower().strip()
    return bool(tail) and bool(name) and (tail == name or name.startswith(tail + ":") or tail.startswith(name + ":"))


def _mirror(settings: Any, project_id: str, module: str, rec: Dict[str, Any], status: str, state: Dict[str, Any], event: str,
            payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    from src.ingestion import lifecycle as lc
    from src.ingestion.living_memory import _db_sync

    def run(conn: Any) -> Dict[str, Any]:
        origin = "fix_confirmed" if state.get("confirmations", 0) or status == ADMITTED else "failure_only"
        lid, confirmations = lc.upsert_lesson(
            conn, project_id, module, rec.get("symptom", ""), rec.get("root_cause", ""), rec.get("fix", "") or "", origin, status,
            [e for e in (rec.get("evidence_span"), rec.get("test_ref")) if e], state={**state}, lesson_id=rec["lesson_key"])
        eid = lc.append_event(conn, project_id, event, lid, {"module": module, **(payload or {})})
        return {"lesson_id": lid, "confirmations": confirmations, "event_id": eid}

    return _db_sync(settings, project_id, run)


def hold_or_promote(project_id: str, module: str, *, symptom: str, root_cause: str, fix: str, evidence_span: str, test_ref: str,
                    run_id: str = "", commit_sha: str = "", observed_at: str = "", settings: Optional[AppSettings] = None) -> Dict[str, Any]:
    from src.ingestion.living_memory import record_lesson

    settings = settings or get_settings()
    wiki_dir = settings.wiki_dir / project_id
    required = lt.required_confirmations(settings)
    when = observed_at or _now().isoformat(timespec="seconds")
    run_id = (run_id or (_RUN_IN_REF.search(test_ref or "") or [None, ""])[1] or f"manual:{_now().isoformat()}").strip()
    commit = commit_sha or lt.parse_evidence_commit(evidence_span)
    failed_run = (_FAILED_IN_REF.search(test_ref or "") or [None, ""])[1]

    records = lt.read_ledger(wiki_dir)
    key = lt.find_lesson_key(records, module, root_cause.strip())
    before = lt.lesson_state(records, key, required)
    base = {"project_id": project_id, "module": module, "lesson_id": key, "required_confirmations": required}
    if before["status"] in (lt.QUARANTINED, lt.RETIRED):
        return {**base, "status": before["status"], "reasons": [f"the lesson is {before['status']} after a contradiction; a person must reinstate it first"],
                "wiki_file": None, "confirmation_count": before["confirmations"], **{k: before[k] for k in ("confidence_score", "trust_tier", "contradiction_count")}}

    rec = {"kind": "confirmation", "lesson_key": key, "module": module, "root_cause": root_cause.strip(), "symptom": symptom.strip(),
           "fix": (fix or "").strip(), "evidence_span": evidence_span, "test_ref": test_ref, "run_id": run_id, "commit_sha": commit,
           "day": when[:10], "observed_at": when, "failed_run_id": failed_run}
    lt.append_ledger(wiki_dir, rec)
    after = lt.lesson_state(lt.read_ledger(wiki_dir), key, required)
    counted = after["confirmations"] > before["confirmations"]

    if before["status"] == ADMITTED:
        if not counted:
            return {**base, "status": ADMITTED, "deduplicated": True, "counted": False, "wiki_file": f"lessons/{module}.md", "confirmation_count": before["confirmations"],
                    "reasons": ["this run is not independent of the earlier confirmations (same run, or same commit on the same day)"]}
        res = record_lesson(project_id, module, symptom=symptom, root_cause=root_cause, fix=fix, evidence_span=evidence_span, test_ref=test_ref,
                            verified_by_test=True, settings=settings, _promotion_checked=True, _trust_state={**after, "lesson_id": key, "status": ADMITTED, **lt.trust_metadata(after["confirmations"], after["contradictions"], ADMITTED)})
        return {**base, **res, "counted": True}

    if after["ready_to_promote"]:
        lt.append_ledger(wiki_dir, {"kind": "promoted", "lesson_key": key, "module": module, "root_cause": root_cause.strip()})
        final = lt.lesson_state(lt.read_ledger(wiki_dir), key, required)
        res = record_lesson(project_id, module, symptom=symptom, root_cause=root_cause, fix=fix, evidence_span=evidence_span, test_ref=test_ref,
                            verified_by_test=True, settings=settings, _promotion_checked=True, _trust_state={**final, "lesson_id": key})
        _sync_page_count(wiki_dir, module, final["confirmations"], res)
        return {**base, **res, "confirmation_count": max(int(res.get("confirmation_count", 1)), final["confirmations"]), "promoted": True,
                "confirming_runs": final["runs"], "confidence_score": final["confidence_score"], "trust_tier": final["trust_tier"]}

    reasons = [f"awaiting independent confirmation {after['confirmations']}/{required}: a second run with a different run id and a different commit or day must repeat the fail-then-pass"]
    if not counted:
        reasons.insert(0, "this run was not counted (same run id, or same commit on the same day as an earlier confirmation)")
    stored = store_candidate(wiki_dir, module, {"symptom": symptom.strip(), "root_cause": root_cause.strip(), "fix": (fix or "").strip(), "evidence": evidence_span,
                                                "test_ref": test_ref, "verified_by_test": True, "run_id": run_id, "commit_sha": commit, "reasons": reasons})
    return {**base, "status": CANDIDATE, "reasons": reasons, "wiki_file": None, "candidate_file": stored, "confirmation_count": after["confirmations"],
            "confidence_score": after["confidence_score"], "trust_tier": after["trust_tier"], "contradiction_count": after["contradictions"],
            "database": _mirror(settings, project_id, module, rec, CANDIDATE, {**after}, "lesson_candidate", {"reasons": reasons})}


def _sync_page_count(wiki_dir: Path, module: str, confirmations: int, res: Dict[str, Any]) -> None:
    """A page that was just created by the promotion starts at `confirmation_count: 1`; record the real count."""
    try:
        if res.get("deduplicated") or confirmations <= 1:
            return
        page = Path(wiki_dir) / "lessons" / f"{module}.md"
        text = page.read_text(encoding="utf-8")
        new = re.sub(r"confirmation_count:\s*\d+", f"confirmation_count: {confirmations}", text, count=1)
        if new != text:
            from src.ingestion.wiki_compiler import WikiCompiler, _git_commit_wiki

            WikiCompiler(Path(wiki_dir))._write_file(f"lessons/{module}.md", new)
            _git_commit_wiki(Path(wiki_dir), f"Lesson for {module} confirmed by {confirmations} independent runs")
    except Exception:
        pass


def record_contradiction(project_id: str, module: str, root_cause: str, *, kind: str, run_id: str = "", commit_sha: str = "", observed_at: str = "",
                         test_ref: str = "", settings: Optional[AppSettings] = None) -> Dict[str, Any]:
    if kind not in lt.CONTRADICTION_KINDS:
        raise ValueError(f"kind must be one of {lt.CONTRADICTION_KINDS}")
    settings = settings or get_settings()
    wiki_dir = settings.wiki_dir / project_id
    required = lt.required_confirmations(settings)
    records = lt.read_ledger(wiki_dir)
    key = lt.find_lesson_key(records, module, root_cause.strip())
    mine = [r for r in records if r.get("lesson_key") == key]
    if not mine:
        return {"status": "unknown_lesson", "lesson_id": key}
    before = lt.lesson_state(records, key, required)
    if before["status"] == lt.RETIRED:
        return {"status": lt.RETIRED, "lesson_id": key, "changed": False}
    when = observed_at or _now().isoformat(timespec="seconds")
    first = next((r for r in mine if r.get("kind") == "confirmation"), mine[0])
    lt.append_ledger(wiki_dir, {"kind": "contradiction", "lesson_key": key, "module": module, "root_cause": first.get("root_cause", root_cause),
                                "contradiction_kind": kind, "run_id": run_id, "commit_sha": commit_sha, "day": when[:10], "observed_at": when, "test_ref": test_ref})
    after = lt.lesson_state(lt.read_ledger(wiki_dir), key, required)
    if after["contradictions"] == before["contradictions"]:
        return {"status": before["status"], "lesson_id": key, "changed": False, "reason": "this contradiction was already recorded"}

    removed = False
    page = wiki_dir / "lessons" / f"{module}.md"
    if before["status"] == ADMITTED and page.exists():
        new_text, removed = lt.remove_lesson_block(page.read_text(encoding="utf-8"), first.get("root_cause", root_cause))
        if removed:
            from src.ingestion.wiki_compiler import WikiCompiler, _git_commit_wiki

            WikiCompiler(wiki_dir)._write_file(f"lessons/{module}.md", new_text)
            _git_commit_wiki(wiki_dir, f"Take lesson out of {module} ({after['status']}: {kind})")
    new_status = after["status"]
    rec = {**first, "lesson_key": key}
    db = _mirror(settings, project_id, module, rec, new_status, {**after}, f"lesson_{new_status}",
                 {"contradiction_kind": kind, "run_id": run_id, "test_ref": test_ref, "contradictions": after["contradictions"]})
    return {"status": new_status, "lesson_id": key, "changed": True, "contradiction_kind": kind, "removed_from_wiki": removed, "database": db,
            **{k: after[k] for k in ("confirmations", "contradictions", "confidence_score", "trust_tier", "contradiction_count")}}


def apply_run_observation(project_id: str, *, test_ref: str, test_name: str = "", status: str, run_id: str = "", commit_sha: str = "",
                          observed_at: str = "", flaky: bool = False, settings: Optional[AppSettings] = None) -> List[Dict[str, Any]]:
    """Contradict the lessons that a finished test run disproves (see the module docstring). Flaky runs never count."""
    if flaky or status not in {"passed", "failed"}:
        return []
    settings = settings or get_settings()
    wiki_dir = settings.wiki_dir / project_id
    required = lt.required_confirmations(settings)
    records = lt.read_ledger(wiki_dir)
    keys: Dict[str, str] = {}
    for r in records:
        if r.get("kind") in {"claim", "confirmation"} and r.get("lesson_key") and ref_matches(r.get("test_ref", ""), test_ref, test_name):
            keys[r["lesson_key"]] = r.get("module", "")
    actions: List[Dict[str, Any]] = []
    for key, module in keys.items():
        st = lt.lesson_state(records, key, required)
        if st["status"] == lt.RETIRED:  # a quarantined lesson can still be contradicted again, which retires it
            continue
        mine = [r for r in records if r.get("lesson_key") == key]
        root = next((r.get("root_cause") for r in mine if r.get("root_cause")), "")
        kind = ""
        if status == "failed" and st["confirmations"] >= 1:
            failed_before = {r.get("failed_run_id") for r in mine if r.get("failed_run_id")} | {r.get("run_id") for r in mine if r.get("kind") == "claim"}
            confirming = {r.get("run_id") for r in mine if r.get("kind") == "confirmation"}
            if run_id and run_id not in failed_before and run_id not in confirming:
                kind = "failed_after_fix"
        elif status == "passed" and st["confirmations"] == 0:
            claims = [r for r in mine if r.get("kind") == "claim"]
            same_code = any(c.get("commit_sha") and commit_sha and c["commit_sha"] == commit_sha and c.get("run_id") != run_id for c in claims)
            if same_code:
                kind = "passed_without_fix"
        elif (
            status == "passed"
            and st["status"] == CANDIDATE
            and st["confirmations"] >= 1
            and bool(getattr(settings, "auto_promote_lessons", True))
        ):
            # Post-test-run auto-promotion hook: a fix-confirmed candidate (1/2) automatically receives
            # an independent confirmation when a later test run on the matching test passes on a different
            # commit or different day.
            latest_conf = next(
                (r for r in reversed(mine) if r.get("kind") == "confirmation" and r.get("fix") and r.get("evidence_span")),
                None,
            )
            if latest_conf is not None:
                when = observed_at or _now().isoformat(timespec="seconds")
                cand_run = {"run_id": run_id, "commit_sha": commit_sha or lt.parse_evidence_commit(latest_conf.get("evidence_span", "")), "day": when[:10]}
                existing_confs = [r for r in mine if r.get("kind") == "confirmation"]
                if cand_run["run_id"] and all(lt.are_independent(cand_run, c) for c in existing_confs):
                    promoted = hold_or_promote(
                        project_id,
                        module,
                        symptom=latest_conf.get("symptom") or root,
                        root_cause=root,
                        fix=latest_conf["fix"],
                        evidence_span=latest_conf["evidence_span"],
                        test_ref=f"{test_ref or latest_conf.get('test_ref', '')} (auto-confirmed:{run_id})",
                        run_id=run_id,
                        commit_sha=cand_run["commit_sha"],
                        observed_at=when,
                        settings=settings,
                    )
                    actions.append({**promoted, "changed": promoted.get("status") != CANDIDATE or bool(promoted.get("promoted")), "action": "auto_promoted"})
                    continue
        if kind:
            actions.append(record_contradiction(project_id, module, root, kind=kind, run_id=run_id, commit_sha=commit_sha, observed_at=observed_at,
                                                test_ref=test_ref, settings=settings))
    return actions


def reinstate(project_id: str, lesson_id: str, by: str, settings: Optional[AppSettings] = None) -> Dict[str, Any]:
    """A named person puts a quarantined or retired lesson back to candidate (the ledger restarts its confirmations)."""
    settings = settings or get_settings()
    wiki_dir = settings.wiki_dir / project_id
    mine = [r for r in lt.read_ledger(wiki_dir) if r.get("lesson_key") == lesson_id]
    if not mine:
        return {"status": "unknown_lesson", "lesson_id": lesson_id}
    st = lt.lesson_state(lt.read_ledger(wiki_dir), lesson_id, lt.required_confirmations(settings))
    if st["status"] not in (lt.QUARANTINED, lt.RETIRED):
        return {"status": st["status"], "lesson_id": lesson_id, "changed": False}
    lt.append_ledger(wiki_dir, {"kind": "reinstated", "lesson_key": lesson_id, "module": mine[0].get("module"), "by": by})
    after = lt.lesson_state(lt.read_ledger(wiki_dir), lesson_id, lt.required_confirmations(settings))
    rec = {**mine[0], "lesson_key": lesson_id}
    return {"status": CANDIDATE, "lesson_id": lesson_id, "changed": True, "reinstated_by": by,
            "database": _mirror(settings, project_id, mine[0].get("module", ""), rec, CANDIDATE, {**after}, "lesson_reinstated", {"by": by})}
