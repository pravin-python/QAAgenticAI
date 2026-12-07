from __future__ import annotations

"""
Living-memory lifecycle in PostgreSQL: events, tasks, trace links and lessons.

* `events` is append-only: ingests, tasks, lessons, link changes.
* `trace_links` store the fingerprint of both ends when the link was accepted. After every ingest,
  `refresh_suspect_links` compares them with the current snapshot: a changed or missing end makes the link
  `suspect` (a person re-confirms it), and a requirement that depended on it falls back from `tested`.
* A requirement becomes `tested` only through a test file that carries the requirement id as a marker
  (`REQ-...` inside a test file). Declaring it in prose or in a task is not enough.
"""

import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

TEST_PATH = re.compile(r"(^|/)(tests?|spec|__tests__)/|(_test|\.test|\.spec)\.[A-Za-z0-9]+$|(^|/)test_[^/]+$", re.I)
REQ_MARKER = re.compile(r"\bREQ-[A-Za-z0-9][A-Za-z0-9_-]*")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _mirror_dir(project_id: str) -> Path:
    from src.config import get_settings

    return get_settings().raw_dir / project_id / "git_mirror"


def _git_text(project_id: str, commit: Optional[str], path: str) -> Optional[str]:
    """File content exactly as it was at the snapshot's commit (never the working tree)."""
    mirror = _mirror_dir(project_id)
    if not commit or not (mirror / ".git").exists():
        return None
    proc = subprocess.run(["git", "show", f"{commit}:{path.replace(chr(92), '/').lstrip('/')}"], cwd=str(mirror), capture_output=True)
    return proc.stdout.decode("utf-8", errors="replace") if proc.returncode == 0 else None


def _file_nodes(conn: Any, project_id: str, snapshot_id: int) -> List[Dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT source_path, commit_sha FROM kg_nodes WHERE project_id = %s AND snapshot_id = %s AND node_kind = 'file' AND source_path IS NOT NULL",
            (project_id, snapshot_id),
        )
        return list(cur.fetchall())


def link_id(src_kind: str, src_key: str, dst_kind: str, dst_key: str, link_type: str) -> str:
    return "lnk_" + _sha(f"{src_kind}|{src_key}|{dst_kind}|{dst_key}|{link_type}")[:20]


# ---------------------------------------------------------------------------
# events and tasks
# ---------------------------------------------------------------------------
def append_event(conn: Any, project_id: str, event_type: str, subject_key: Optional[str] = None, payload: Optional[Dict[str, Any]] = None) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO events (project_id, event_type, subject_key, payload) VALUES (%s, %s, %s, %s::jsonb) RETURNING event_id",
            (project_id, event_type, subject_key, json.dumps(payload or {}, default=str)),
        )
        eid = cur.fetchone()["event_id"]
    conn.commit()
    return int(eid)


def upsert_task(conn: Any, project_id: str, task_id: str, title: str, status: str, requirement_ids: List[str]) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO tasks (task_id, project_id, title, status, requirement_ids)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (project_id, task_id) DO UPDATE
            SET title = EXCLUDED.title, status = EXCLUDED.status, requirement_ids = EXCLUDED.requirement_ids, updated_at = now()
            """,
            (task_id, project_id, title, status, requirement_ids),
        )
    conn.commit()


# ---------------------------------------------------------------------------
# fingerprints of link ends
# ---------------------------------------------------------------------------
def active_snapshot(conn: Any, project_id: str) -> Optional[int]:
    with conn.cursor() as cur:
        cur.execute("SELECT active_snapshot_id FROM projects WHERE project_id = %s", (project_id,))
        row = cur.fetchone()
    return int(row["active_snapshot_id"]) if row and row["active_snapshot_id"] else None


_LINE_COMMENT = {
    ".py": r"#", ".rb": r"#", ".sh": r"#", ".yml": r"#", ".yaml": r"#", ".toml": r"#", ".ini": r"#", ".php": r"//|#", ".js": r"//", ".ts": r"//", ".tsx": r"//",
    ".jsx": r"//", ".java": r"//", ".kt": r"//", ".go": r"//", ".cs": r"//", ".c": r"//", ".cpp": r"//", ".h": r"//", ".rs": r"//", ".sql": r"--", ".less": r"//", ".scss": r"//",
}
_BLOCK_COMMENT = {".php": ("/*", "*/"), ".js": ("/*", "*/"), ".ts": ("/*", "*/"), ".tsx": ("/*", "*/"), ".jsx": ("/*", "*/"), ".java": ("/*", "*/"), ".kt": ("/*", "*/"),
                  ".go": ("/*", "*/"), ".cs": ("/*", "*/"), ".c": ("/*", "*/"), ".cpp": ("/*", "*/"), ".h": ("/*", "*/"), ".rs": ("/*", "*/"), ".css": ("/*", "*/"),
                  ".less": ("/*", "*/"), ".scss": ("/*", "*/"), ".xml": ("<!--", "-->"), ".html": ("<!--", "-->"), ".phtml": ("<!--", "-->"), ".sql": ("/*", "*/")}
FINGERPRINT_PREFIX = "n1:"
_KEEP_TOKENS = re.compile(r"REQ-[A-Za-z0-9][A-Za-z0-9_-]*|testCaseId")


def normalized_code(text: str, path: str) -> str:
    """The code of a file without comments and layout. A comment-only or whitespace-only edit does not change it, but the
    requirement markers (`REQ-...`) found in comments are kept, so adding, removing or renaming one still does."""
    ext = Path(path).suffix.lower()
    markers = sorted(set(_KEEP_TOKENS.findall(text)))
    body = text
    block = _BLOCK_COMMENT.get(ext)
    if block:
        body = re.sub(re.escape(block[0]) + r".*?" + re.escape(block[1]), " ", body, flags=re.S)
    line = _LINE_COMMENT.get(ext)
    if line:
        body = re.sub(r"(?m)(^|[ \t;{}])(?:" + line + r").*$", r"\1", body)
    body = re.sub(r"\s+", " ", body).strip()
    return body + "\n" + " ".join(markers)


def _file_fingerprint(text: str, path: str, legacy: bool = False) -> str:
    return _sha(text) if legacy else FINGERPRINT_PREFIX + _sha(normalized_code(text, path))


def current_hash(conn: Any, project_id: str, snapshot_id: Optional[int], kind: str, key: str, legacy: bool = False) -> Optional[str]:
    """Fingerprint of one end as it is in the active snapshot; None when the end no longer exists.
    A whole file is fingerprinted by its code without comments (`n1:` prefix); `legacy=True` gives the older whole-text hash."""
    if kind == "commit":
        return _sha(key)
    if kind == "task":
        return None  # tasks are edited freely; they carry no fingerprint
    with conn.cursor() as cur:
        if kind == "requirement":
            cur.execute(
                "SELECT normative_sha256 FROM requirements WHERE project_id = %s AND req_uid = %s AND valid_until IS NULL ORDER BY valid_from DESC LIMIT 1",
                (project_id, key),
            )
            row = cur.fetchone()
            return row["normative_sha256"] if row else None
        if snapshot_id is None:
            return None
        # code or test: a symbol node first, then a whole file
        cur.execute(
            "SELECT body_sha256 FROM kg_nodes WHERE project_id = %s AND snapshot_id = %s AND (name = %s OR node_id = %s) AND body_sha256 IS NOT NULL LIMIT 1",
            (project_id, snapshot_id, key, key),
        )
        row = cur.fetchone()
        if row:
            return row["body_sha256"]
        cur.execute(
            "SELECT commit_sha FROM kg_nodes WHERE project_id = %s AND snapshot_id = %s AND node_kind = 'file' AND source_path = %s LIMIT 1",
            (project_id, snapshot_id, key),
        )
        node = cur.fetchone()
    if not node:
        return None
    text = _git_text(project_id, node["commit_sha"], key)
    return _file_fingerprint(text, key, legacy) if text is not None else None


def upsert_link(
    conn: Any, project_id: str, src: Tuple[str, str], dst: Tuple[str, str], link_type: str, origin: str,
    evidence_span: Optional[str] = None, status: str = "active", refresh_existing: bool = True,
) -> str:
    """Create or refresh a link, recording the current fingerprint of both ends.
    With refresh_existing=False an existing link is left alone, so a changed end stays visible as suspect until a person confirms it."""
    snap = active_snapshot(conn, project_id)
    lid = link_id(src[0], src[1], dst[0], dst[1], link_type)
    if not refresh_existing:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 AS ok FROM trace_links WHERE project_id = %s AND link_id = %s AND valid_until IS NULL", (project_id, lid))
            if cur.fetchone():
                return lid
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO trace_links (link_id, project_id, src_kind, src_key, dst_kind, dst_key, link_type, origin, status, src_hash, dst_hash, evidence_span)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (project_id, link_id) DO UPDATE
            SET status = EXCLUDED.status, src_hash = EXCLUDED.src_hash, dst_hash = EXCLUDED.dst_hash,
                evidence_span = COALESCE(EXCLUDED.evidence_span, trace_links.evidence_span), valid_until = NULL
            """,
            (lid, project_id, src[0], src[1], dst[0], dst[1], link_type, origin, status,
             current_hash(conn, project_id, snap, src[0], src[1]), current_hash(conn, project_id, snap, dst[0], dst[1]), evidence_span),
        )
    conn.commit()
    return lid


def sync_task_links(conn: Any, project_id: str, task_id: str, req_ids: List[str], commit_sha: Optional[str], test_ref: Optional[str]) -> int:
    n = 0
    for req in req_ids:
        upsert_link(conn, project_id, ("task", task_id), ("requirement", req), "implements", "declared")
        n += 1
    if commit_sha:
        upsert_link(conn, project_id, ("task", task_id), ("commit", commit_sha), "delivered_in", "declared")
        n += 1
    if test_ref:
        upsert_link(conn, project_id, ("task", task_id), ("test", test_ref), "verified_by", "declared")
        n += 1
    return n


# ---------------------------------------------------------------------------
# markers and the `tested` status
# ---------------------------------------------------------------------------
def find_requirement_markers(conn: Any, project_id: str, snapshot_id: int) -> Dict[str, List[Tuple[str, int]]]:
    """Requirement ids that appear in test files of the active snapshot: {REQ-1: [(path, line), ...]}."""
    found: Dict[str, List[Tuple[str, int]]] = {}
    for node in _file_nodes(conn, project_id, snapshot_id):
        path = node["source_path"] or ""
        if not TEST_PATH.search(path):
            continue
        text = _git_text(project_id, node["commit_sha"], path)
        for number, line in enumerate((text or "").splitlines(), start=1):
            for m in REQ_MARKER.finditer(line):
                found.setdefault(m.group(0), []).append((path, number))
    return found


MFTF_TEST_FILE = re.compile(r"(^|/)Test/Mftf/Test/[^/]+\.xml$")
TEST_CASE_ID = re.compile(r'<testCaseId\s+value="([^"]+)"')


def find_mftf_test_cases(conn: Any, project_id: str, snapshot_id: int) -> Dict[str, Tuple[str, int]]:
    """MFTF `<testCaseId value="..."/>` annotations of the snapshot: {testCaseId: (file, line)}."""
    found: Dict[str, Tuple[str, int]] = {}
    for node in _file_nodes(conn, project_id, snapshot_id):
        path = node["source_path"] or ""
        if not MFTF_TEST_FILE.search(path):
            continue
        text = _git_text(project_id, node["commit_sha"], path)
        for number, line in enumerate((text or "").splitlines(), start=1):
            for m in TEST_CASE_ID.finditer(line):
                found.setdefault(m.group(1), (path, number))
    return found


def sync_marker_links(conn: Any, project_id: str, snapshot_id: int) -> int:
    """Create `verified_by` links from every requirement that a test file names, and from every requirement whose text
    names the `testCaseId` of an MFTF test. Returns links written."""
    with conn.cursor() as cur:
        cur.execute("SELECT req_uid, title, statement FROM requirements WHERE project_id = %s AND valid_until IS NULL", (project_id,))
        req_rows = cur.fetchall()
    known = {r["req_uid"] for r in req_rows}
    count = 0
    for case_id, (path, line) in find_mftf_test_cases(conn, project_id, snapshot_id).items():
        pattern = re.compile(r"(?<![A-Za-z0-9-])" + re.escape(case_id) + r"(?![A-Za-z0-9-])")
        for r in req_rows:
            if pattern.search(f"{r['title']} {r['statement']}"):
                upsert_link(conn, project_id, ("requirement", r["req_uid"]), ("test", path), "verified_by", "marker",
                            evidence_span=f"{path}:{line} testCaseId={case_id}", refresh_existing=False)
                count += 1
    for req, spots in find_requirement_markers(conn, project_id, snapshot_id).items():
        if req not in known:
            continue
        path, line = spots[0]
        upsert_link(conn, project_id, ("requirement", req), ("test", path), "verified_by", "marker", evidence_span=f"{path}:{line}", refresh_existing=False)
        count += 1
    return count


def _set_requirement_status(conn: Any, project_id: str, req_uid: str, status: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE requirements SET status = %s WHERE project_id = %s AND req_uid = %s AND valid_until IS NULL",
            (status, project_id, req_uid),
        )


def refresh_suspect_links(conn: Any, project_id: str) -> Dict[str, int]:
    """Re-check every open link against the active snapshot, then recompute `tested` for requirements."""
    snap = active_snapshot(conn, project_id)
    if snap is None:
        return {"checked": 0, "suspect": 0, "marker_links": 0, "tested": 0}
    marker_links = sync_marker_links(conn, project_id, snap)
    checked = suspect = 0
    with conn.cursor() as cur:
        cur.execute(
            "SELECT link_id, src_kind, src_key, dst_kind, dst_key, status, src_hash, dst_hash FROM trace_links "
            "WHERE project_id = %s AND valid_until IS NULL AND status IN ('active', 'suspect')",
            (project_id,),
        )
        links = cur.fetchall()
    for lk in links:
        checked += 1
        problems = []
        for end, kind, key, stored in (("src", lk["src_kind"], lk["src_key"], lk["src_hash"]), ("dst", lk["dst_kind"], lk["dst_key"], lk["dst_hash"])):
            if stored is None:
                continue
            now = current_hash(conn, project_id, snap, kind, key)
            if now != stored and kind in {"code", "test"} and not stored.startswith(FINGERPRINT_PREFIX) and now is not None and now.startswith(FINGERPRINT_PREFIX):
                # a link written before comment-insensitive fingerprints: if the file is unchanged, upgrade it silently
                if current_hash(conn, project_id, snap, kind, key, legacy=True) == stored:
                    with conn.cursor() as cur:
                        cur.execute(f"UPDATE trace_links SET {end}_hash = %s WHERE project_id = %s AND link_id = %s", (now, project_id, lk["link_id"]))
                    conn.commit()
                    continue
            if now != stored:
                problems.append(f"{end} {'missing' if now is None else 'changed'}")
        new_status = "suspect" if problems else "active"
        if problems:
            suspect += 1
        if new_status != lk["status"]:
            with conn.cursor() as cur:
                cur.execute("UPDATE trace_links SET status = %s WHERE project_id = %s AND link_id = %s", (new_status, project_id, lk["link_id"]))
            conn.commit()
            append_event(conn, project_id, "link_" + new_status, lk["link_id"], {"ends": [lk["src_key"], lk["dst_key"]], "problems": problems})

    # `tested` only while an active marker link exists
    tested = 0
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT src_key FROM trace_links WHERE project_id = %s AND src_kind = 'requirement' AND link_type = 'verified_by' "
                    "AND origin = 'marker' AND status = 'active' AND valid_until IS NULL", (project_id,))
        good = {r["src_key"] for r in cur.fetchall()}
        cur.execute("SELECT req_uid, status FROM requirements WHERE project_id = %s AND valid_until IS NULL", (project_id,))
        reqs = cur.fetchall()
    for r in reqs:
        if r["req_uid"] in good and r["status"] in {"not_verified", "suspect"}:
            _set_requirement_status(conn, project_id, r["req_uid"], "tested")
            tested += 1
        elif r["req_uid"] not in good and r["status"] in {"tested", "verified", "failed"}:
            # the test that proved (or failed) this requirement changed or vanished: nothing vouches for the status any more
            _set_requirement_status(conn, project_id, r["req_uid"], "suspect")
    conn.commit()
    return {"checked": checked, "suspect": suspect, "marker_links": marker_links, "tested": tested}


def confirm_link(conn: Any, project_id: str, link_id_value: str, by: str) -> Dict[str, Any]:
    """A person re-validates a suspect link: its fingerprints are renewed from the current snapshot."""
    if not (by or "").strip():
        raise ValueError("a named person is required to confirm a link")
    snap = active_snapshot(conn, project_id)
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM trace_links WHERE project_id = %s AND link_id = %s", (project_id, link_id_value))
        lk = cur.fetchone()
    if not lk:
        raise KeyError(f"no link {link_id_value}")
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE trace_links SET status = 'active', src_hash = %s, dst_hash = %s WHERE project_id = %s AND link_id = %s",
            (current_hash(conn, project_id, snap, lk["src_kind"], lk["src_key"]), current_hash(conn, project_id, snap, lk["dst_kind"], lk["dst_key"]), project_id, link_id_value),
        )
    conn.commit()
    append_event(conn, project_id, "link_confirmed", link_id_value, {"by": by})
    return {"link_id": link_id_value, "status": "active", "confirmed_by": by}


# ---------------------------------------------------------------------------
# lessons
# ---------------------------------------------------------------------------
def upsert_lesson(
    conn: Any, project_id: str, module: str, symptom: str, root_cause: str, fix: str, origin: str, status: str,
    evidence: List[str], scope: str = "project", *, state: Optional[Dict[str, Any]] = None, lesson_id: Optional[str] = None,
) -> Tuple[str, int]:
    """Insert a lesson, or add a confirmation when the same root cause was already recorded for the module.

    `state` (Phase 5A item 5) is the replayed ledger state from `lesson_trust.lesson_state`: when given, the row
    mirrors it exactly (status, confirmations, contradictions, trust metadata, the confirming runs). Without it the
    legacy behaviour applies, except that a quarantined or retired lesson is never silently revived."""
    from src.ingestion.lesson_trust import trust_metadata

    lid = lesson_id or "les_" + _sha(f"{module}|{root_cause.strip().lower()}")[:16]
    with conn.cursor() as cur:
        cur.execute("SELECT confirmations, contradictions, status FROM lessons WHERE project_id = %s AND lesson_id = %s", (project_id, lid))
        row = cur.fetchone()
        if state is not None:
            confirmations = int(state.get("confirmations", 0))
            vals = (confirmations, int(state.get("contradictions", 0)), status, float(state.get("confidence_score", 0)),
                    str(state.get("trust_tier", "candidate")), json.dumps(state.get("runs", [])))
            if row:
                cur.execute(
                    "UPDATE lessons SET confirmations = %s, contradictions = %s, status = %s, confidence_score = %s, trust_tier = %s, "
                    "confirmation_runs = %s::jsonb, origin = CASE WHEN %s = 'fix_confirmed' THEN 'fix_confirmed' ELSE origin END, "
                    "evidence = evidence || %s::jsonb, updated_at = now() WHERE project_id = %s AND lesson_id = %s",
                    (*vals, origin, json.dumps(evidence), project_id, lid),
                )
            else:
                cur.execute(
                    "INSERT INTO lessons (lesson_id, project_id, module, scope, symptom, root_cause, fix, origin, evidence, "
                    "confirmations, contradictions, status, confidence_score, trust_tier, confirmation_runs) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s::jsonb)",
                    (lid, project_id, module, scope, symptom, root_cause, fix, origin, json.dumps(evidence), *vals),
                )
            conn.commit()
            return lid, confirmations
        if row and row["status"] in ("quarantined", "retired"):
            conn.commit()  # a contradicted lesson stays out until a person reinstates it
            return lid, int(row["confirmations"])
        if row:
            confirmations = int(row["confirmations"]) + (1 if status == "admitted" else 0)
            new_status = "admitted" if status == "admitted" or row["status"] == "admitted" else row["status"]
            cur.execute(
                "UPDATE lessons SET confirmations = %s, status = %s, origin = CASE WHEN %s = 'fix_confirmed' THEN 'fix_confirmed' ELSE origin END, "
                "evidence = evidence || %s::jsonb, updated_at = now() WHERE project_id = %s AND lesson_id = %s",
                (confirmations, new_status, origin, json.dumps(evidence), project_id, lid),
            )
        else:
            confirmations = 1 if status == "admitted" else 0
            new_status = status
            cur.execute(
                "INSERT INTO lessons (lesson_id, project_id, module, scope, symptom, root_cause, fix, origin, evidence, confirmations, status) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)",
                (lid, project_id, module, scope, symptom, root_cause, fix, origin, json.dumps(evidence), confirmations, status),
            )
        meta = trust_metadata(confirmations, int(row["contradictions"]) if row else 0, new_status)
        cur.execute("UPDATE lessons SET confidence_score = %s, trust_tier = %s WHERE project_id = %s AND lesson_id = %s",
                    (meta["confidence_score"], meta["trust_tier"], project_id, lid))
    conn.commit()
    return lid, confirmations


def reinstate_lesson(conn: Any, project_id: str, lesson_id: str, by: str) -> Dict[str, Any]:
    """A named person puts a quarantined or retired lesson back to `candidate` (confirmations restart from zero;
    the contradiction count stays, so one more contradiction retires it again)."""
    with conn.cursor() as cur:
        cur.execute("UPDATE lessons SET status = 'candidate', confirmations = 0, confirmation_runs = '[]'::jsonb, trust_tier = 'candidate', "
                    "confidence_score = 0, updated_at = now() WHERE project_id = %s AND lesson_id = %s AND status IN ('quarantined','retired') "
                    "RETURNING lesson_id", (project_id, lesson_id))
        done = cur.fetchone()
    conn.commit()
    if not done:
        return {"lesson_id": lesson_id, "status": "unchanged", "reason": "not quarantined or retired"}
    append_event(conn, project_id, "lesson_reinstated", lesson_id, {"by": by})
    return {"lesson_id": lesson_id, "status": "candidate", "reinstated_by": by}


def record_publish(conn: Any, project_id: str, kind: str, stats: Dict[str, Any]) -> Dict[str, Any]:
    """Called after a snapshot is published: log the event, then re-check links. Never fails an ingest."""
    try:
        summary = {k: stats.get(k) for k in ("commit_sha", "incremental", "frameworks", "units_stored", "file", "version") if k in stats}
        eid = append_event(conn, project_id, f"{kind}_ingested", stats.get("commit_sha") or stats.get("file"), summary)
        result = refresh_suspect_links(conn, project_id)
        try:  # the system writes the "Last ingest" working-memory note itself (best effort, never fails the ingest)
            from src.ingestion.auto_memory import note_ingest

            note_ingest(project_id, kind, stats, conn=conn)
        except Exception:
            pass
        return {"event_id": eid, **result}
    except Exception as exc:  # the ingest itself already succeeded
        try:
            conn.rollback()
        except Exception:
            pass
        return {"error": f"{type(exc).__name__}: {exc}"}
