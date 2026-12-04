from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.config import AppSettings, get_settings
from src.db.connection import get_connection

VALID_TARGET_KINDS = {"symbol", "path", "table", "req"}
VALID_STATUSES = {"proposed", "approved", "rejected", "broken"}

# Doc 10 §2.6: generic words cannot be approved without false_friends or explicit disambiguation note
GENERIC_TERM_STOPLIST = {
    "order", "status", "user", "item", "data", "type", "value", "price",
    "payment", "product", "cart", "config", "admin", "api", "test", "error",
    "file", "model", "service", "view", "page", "form", "list", "detail",
    "login", "auth", "token", "session", "cache", "log", "report",
}


def normalize_term(term: str) -> str:
    return re.sub(r"\s+", " ", (term or "").strip().lower())


def parse_maps_to_specs(raw_specs: Sequence[str]) -> List[Dict[str, str]]:
    """
    Parse CLI `--maps-to` strings of the form `kind:value` (e.g. `symbol:CodWallet`,
    `path:apps/wallet/models.py`, `table:wallet_ledger`, `req:REQ-WAL-001`).
    """
    parsed: List[Dict[str, str]] = []
    for item in raw_specs:
        text = (item or "").strip()
        if not text:
            continue
        if ":" not in text:
            raise ValueError(
                f"Invalid --maps-to '{text}'. Expected format '<kind>:<value>' "
                f"where kind is one of {sorted(VALID_TARGET_KINDS)}."
            )
        kind, value = text.split(":", 1)
        kind = kind.strip().lower()
        value = value.strip()
        if kind not in VALID_TARGET_KINDS or not value:
            raise ValueError(
                f"Invalid --maps-to '{text}'. Kind must be one of {sorted(VALID_TARGET_KINDS)} "
                f"with a non-empty value."
            )
        parsed.append({"kind": kind, "value": value})
    return parsed


def _esc_like(value: str) -> str:
    """Escape LIKE/ILIKE wildcards so a user-typed `_` or `%` in an identifier is matched literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _get_active_snapshot(conn: Any, project_id: str) -> Optional[int]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT active_snapshot_id FROM projects WHERE project_id = %s",
            (project_id,),
        )
        row = cur.fetchone()
    if not row or not row.get("active_snapshot_id"):
        return None
    return int(row["active_snapshot_id"])


def validate_maps_to(
    conn: Any,
    project_id: str,
    snapshot_id: int,
    maps_to: Sequence[Dict[str, Any]],
) -> Tuple[bool, List[str]]:
    """
    Validate every `{kind, value}` mapping against the active snapshot.
    Returns `(all_valid, list_of_unresolved_errors)`.
    """
    if not maps_to:
        return False, ["maps_to cannot be empty"]

    errors: List[str] = []
    with conn.cursor() as cur:
        for entry in maps_to:
            if not isinstance(entry, dict):
                errors.append(f"invalid mapping object: {entry!r}")
                continue
            kind = str(entry.get("kind") or "").strip().lower()
            value = str(entry.get("value") or "").strip()
            if kind not in VALID_TARGET_KINDS or not value:
                errors.append(f"invalid kind/value: {entry!r}")
                continue

            found = False
            if kind == "path":
                norm_val = value.replace("\\", "/")
                cur.execute(
                    """
                    SELECT 1 FROM knowledge_units
                    WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL
                      AND (
                          symbol_or_path = %s
                          OR symbol_or_path LIKE %s
                          OR replace(symbol_or_path, '\\', '/') = %s
                          OR replace(symbol_or_path, '\\', '/') LIKE %s
                      )
                    LIMIT 1
                    """,
                    (project_id, snapshot_id, value, f"{_esc_like(value)}::%", norm_val, f"{_esc_like(norm_val)}::%"),
                )
                found = cur.fetchone() is not None
                if not found:
                    cur.execute(
                        """
                        SELECT 1 FROM kg_nodes
                        WHERE project_id = %s AND snapshot_id = %s
                          AND (source_path = %s OR replace(source_path, '\\', '/') = %s)
                        LIMIT 1
                        """,
                        (project_id, snapshot_id, value, norm_val),
                    )
                    found = cur.fetchone() is not None

            elif kind == "symbol":
                cur.execute(
                    """
                    SELECT 1 FROM kg_nodes
                    WHERE project_id = %s AND snapshot_id = %s
                      AND (
                          name = %s
                          OR node_id = %s
                          OR node_id LIKE %s
                          OR lower(name) = lower(%s)
                      )
                    LIMIT 1
                    """,
                    (project_id, snapshot_id, value, value, f"%::{_esc_like(value)}", value),
                )
                found = cur.fetchone() is not None
                if not found:
                    cur.execute(
                        """
                        SELECT 1 FROM knowledge_units
                        WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL
                          AND (symbol_or_path = %s OR symbol_or_path LIKE %s)
                        LIMIT 1
                        """,
                        (project_id, snapshot_id, value, f"%::{_esc_like(value)}"),
                    )
                    found = cur.fetchone() is not None

            elif kind == "req":
                cur.execute(
                    """
                    SELECT 1 FROM requirements
                    WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL
                      AND req_uid = %s
                    LIMIT 1
                    """,
                    (project_id, snapshot_id, value),
                )
                found = cur.fetchone() is not None

            elif kind == "table":
                cur.execute(
                    """
                    SELECT 1 FROM kg_nodes
                    WHERE project_id = %s AND snapshot_id = %s
                      AND (name = %s OR node_id ILIKE %s)
                    LIMIT 1
                    """,
                    (project_id, snapshot_id, value, f"%{_esc_like(value)}%"),
                )
                found = cur.fetchone() is not None
                if not found:
                    cur.execute(
                        """
                        SELECT 1 FROM facts
                        WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL
                          AND (subject_key ILIKE %s OR object_value::text ILIKE %s)
                        LIMIT 1
                        """,
                        (project_id, snapshot_id, f"%{_esc_like(value)}%", f"%{_esc_like(value)}%"),
                    )
                    found = cur.fetchone() is not None
                if not found:
                    cur.execute(
                        """
                        SELECT 1 FROM knowledge_units
                        WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL
                          AND unit_type IN ('code_symbol', 'code_file')
                          AND content ILIKE %s
                        LIMIT 1
                        """,
                        (project_id, snapshot_id, f"%{_esc_like(value)}%"),
                    )
                    found = cur.fetchone() is not None

            if not found:
                errors.append(f"{kind}:{value} not found in snapshot {snapshot_id}")

    return len(errors) == 0, errors


def add_glossary_entry(
    project_id: str,
    term: str,
    maps_to: Sequence[Dict[str, str]],
    aliases: Optional[Sequence[str]] = None,
    false_friends: Optional[Sequence[str]] = None,
    note: str = "",
    approved_by: Optional[str] = None,
    settings: Optional[AppSettings] = None,
) -> Dict[str, Any]:
    """
    Add (or update) a human-authored glossary entry.
    Validates every target in `maps_to` against the project's active snapshot immediately.
    """
    settings = settings or get_settings()
    norm_term = normalize_term(term)
    if not norm_term:
        raise ValueError("Term cannot be empty.")

    clean_aliases = sorted({normalize_term(a) for a in (aliases or []) if normalize_term(a) and normalize_term(a) != norm_term})
    clean_ff = sorted({(f or "").strip() for f in (false_friends or []) if (f or "").strip()})
    clean_note = (note or "").strip()

    with get_connection(settings.database_url) as conn:
        snapshot_id = _get_active_snapshot(conn, project_id)
        if snapshot_id is None:
            raise ValueError(f"Project '{project_id}' has no active published snapshot.")

        ok, errors = validate_maps_to(conn, project_id, snapshot_id, maps_to)
        if not ok:
            raise ValueError(
                f"Glossary validation failed against snapshot {snapshot_id}: {'; '.join(errors)}"
            )

        status = "proposed"
        approver = None
        if approved_by and approved_by.strip():
            if norm_term in GENERIC_TERM_STOPLIST and not clean_ff and not clean_note:
                raise ValueError(
                    f"Term '{norm_term}' is a generic stop-word. Provide --false-friend or --note before approval."
                )
            status = "approved"
            approver = approved_by.strip()

        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO business_glossary (
                    project_id, term, aliases, maps_to, false_friends, note,
                    status, approved_by, validated_snapshot_id, created_at, updated_at
                )
                VALUES (%s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, now(), now())
                ON CONFLICT (project_id, term) DO UPDATE SET
                    aliases = EXCLUDED.aliases,
                    maps_to = EXCLUDED.maps_to,
                    false_friends = EXCLUDED.false_friends,
                    note = EXCLUDED.note,
                    status = EXCLUDED.status,
                    approved_by = EXCLUDED.approved_by,
                    validated_snapshot_id = EXCLUDED.validated_snapshot_id,
                    updated_at = now()
                RETURNING project_id, term, aliases, maps_to, false_friends, note,
                          status, approved_by, validated_snapshot_id, updated_at
                """,
                (
                    project_id,
                    norm_term,
                    clean_aliases,
                    json.dumps(list(maps_to)),
                    clean_ff,
                    clean_note,
                    status,
                    approver,
                    snapshot_id,
                ),
            )
            row = dict(cur.fetchone())
        conn.commit()
    row["updated_at"] = row["updated_at"].isoformat() if row.get("updated_at") else None
    return row


def approve_glossary_entry(
    project_id: str,
    term: str,
    approved_by: str,
    reject: bool = False,
    settings: Optional[AppSettings] = None,
) -> Dict[str, Any]:
    """
    Human-only approval (or rejection) of a glossary entry. Agents never call this.
    Re-validates all `maps_to` targets against the active snapshot before approving.
    """
    settings = settings or get_settings()
    norm_term = normalize_term(term)
    approver = (approved_by or "").strip()
    if not approver:
        raise ValueError("--by (person's name) is required.")

    with get_connection(settings.database_url) as conn:
        snapshot_id = _get_active_snapshot(conn, project_id)
        if snapshot_id is None:
            raise ValueError(f"Project '{project_id}' has no active published snapshot.")

        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT term, aliases, maps_to, false_friends, note, status
                FROM business_glossary
                WHERE project_id = %s AND term = %s
                """,
                (project_id, norm_term),
            )
            existing = cur.fetchone()
        if not existing:
            raise KeyError(f"Glossary term '{norm_term}' not found in project '{project_id}'.")

        if reject:
            new_status = "rejected"
        else:
            if (
                norm_term in GENERIC_TERM_STOPLIST
                and not (existing.get("false_friends") or [])
                and not (existing.get("note") or "").strip()
            ):
                raise ValueError(
                    f"Term '{norm_term}' is a generic stop-word. Add false_friends or a disambiguation note before approving."
                )
            ok, errors = validate_maps_to(conn, project_id, snapshot_id, existing["maps_to"] or [])
            if not ok:
                raise ValueError(
                    f"Cannot approve '{norm_term}'; targets do not resolve in snapshot {snapshot_id}: {'; '.join(errors)}"
                )
            new_status = "approved"

        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE business_glossary
                SET status = %s,
                    approved_by = %s,
                    validated_snapshot_id = %s,
                    updated_at = now()
                WHERE project_id = %s AND term = %s
                RETURNING project_id, term, aliases, maps_to, false_friends, note,
                          status, approved_by, validated_snapshot_id, updated_at
                """,
                (new_status, approver, snapshot_id, project_id, norm_term),
            )
            row = dict(cur.fetchone())
        conn.commit()
    row["updated_at"] = row["updated_at"].isoformat() if row.get("updated_at") else None
    return row


def check_glossary(
    project_id: str,
    conn: Any = None,
    snapshot_id: Optional[int] = None,
    settings: Optional[AppSettings] = None,
) -> Dict[str, Any]:
    """
    Re-resolve every approved (and previously broken) glossary entry against the active snapshot.
    Any approved entry whose target no longer resolves is marked `broken` and skipped at query time.
    """
    settings = settings or get_settings()
    owns_conn = conn is None
    if owns_conn:
        conn = get_connection(settings.database_url)
    try:
        snap_id = snapshot_id or _get_active_snapshot(conn, project_id)
        if snap_id is None:
            return {"project_id": project_id, "snapshot_id": None, "checked": 0, "valid": 0, "broken": []}

        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT term, maps_to, status
                FROM business_glossary
                WHERE project_id = %s AND status IN ('approved', 'broken')
                ORDER BY term
                """,
                (project_id,),
            )
            rows = list(cur.fetchall())

        valid_count = 0
        broken_list: List[Dict[str, Any]] = []
        with conn.cursor() as cur:
            for r in rows:
                ok, errors = validate_maps_to(conn, project_id, snap_id, r["maps_to"] or [])
                if ok:
                    valid_count += 1
                    cur.execute(
                        """
                        UPDATE business_glossary
                        SET validated_snapshot_id = %s
                        WHERE project_id = %s AND term = %s
                        """,
                        (snap_id, project_id, r["term"]),
                    )
                else:
                    broken_list.append({"term": r["term"], "errors": errors})
                    if r["status"] != "broken":
                        cur.execute(
                            """
                            UPDATE business_glossary
                            SET status = 'broken', updated_at = now()
                            WHERE project_id = %s AND term = %s
                            """,
                            (project_id, r["term"]),
                        )
        if owns_conn:
            conn.commit()
        return {
            "project_id": project_id,
            "snapshot_id": snap_id,
            "checked": len(rows),
            "valid": valid_count,
            "broken_count": len(broken_list),
            "broken": broken_list,
        }
    except Exception:
        # A caller-owned connection (the ingest pipeline) must not be left in an aborted transaction,
        # or every later statement on it fails with InFailedSqlTransaction.
        if not owns_conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if owns_conn:
            conn.close()


def _humanize_identifier(raw: str) -> str:
    """Convert CamelCase / snake_case / kebab-case / Vendor_Module identifiers into normalized domain phrases."""
    s = (raw or "").strip()
    if "/" in s:
        s = s.rsplit("/", 1)[-1]
    if "\\" in s:
        s = s.rsplit("\\", 1)[-1]
    s = re.sub(r"^(?:module|plugin|magento2?)[_-]", "", s, flags=re.I)
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", s)
    s = re.sub(r"[_.-]+", " ", s)
    return normalize_term(s)


def _strip_heading_number(title: str) -> str:
    cleaned = re.sub(r"^\s*(?:\d+(?:\.\d+)*|[A-Z]\.\d+)\s*[-:.)]?\s*", "", (title or "").strip())
    return normalize_term(cleaned)


def propose_glossary_entries(
    project_id: str,
    limit: int = 40,
    conn: Any = None,
    snapshot_id: Optional[int] = None,
    settings: Optional[AppSettings] = None,
) -> Dict[str, Any]:
    """
    Deterministically auto-draft candidate glossary entries during ingestion to eliminate cold-start
    gaps. Pulls candidates from:
      1. `composer_analyzer.py` facts (`composer_package`: custom_module, paid_plugin, free_plugin)
      2. `schema_extractor.py` facts & nodes (`db_table`, `state_machine`, `validation_rules`)
      3. BRD headings (`outline_nodes`) & requirements (`requirements`)
      4. AST code symbols (`kg_nodes`: class, model, module, function)

    Every proposal is validated against the active snapshot (`validate_maps_to`), inserted with
    `status='proposed'`, and NEVER activated without human approval (`glossary-approve`).
    Safe to run automatically after every repo/BRD ingest (`ON CONFLICT DO NOTHING`, zero LLM calls).
    """
    settings = settings or get_settings()
    owns_conn = conn is None
    if owns_conn:
        conn = get_connection(settings.database_url)
    try:
        snap_id = snapshot_id or _get_active_snapshot(conn, project_id)
        if snap_id is None:
            raise ValueError(f"Project '{project_id}' has no active published snapshot.")

        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT name, node_kind, source_path
                FROM kg_nodes
                WHERE project_id = %s AND snapshot_id = %s
                  AND node_kind IN ('class', 'model', 'module', 'function', 'db_table', 'mg_db_table', 'state_machine')
                ORDER BY node_kind, name
                LIMIT 250
                """,
                (project_id, snap_id),
            )
            nodes = list(cur.fetchall())

            cur.execute(
                """
                SELECT fact_type, subject_key, predicate, object_value, evidence_span
                FROM facts
                WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL
                  AND fact_type IN ('composer_package', 'db_table', 'state_machine', 'validation_rules')
                ORDER BY fact_type, subject_key
                LIMIT 250
                """,
                (project_id, snap_id),
            )
            rich_facts = list(cur.fetchall())

            cur.execute(
                """
                SELECT req_uid, title, section_anchor
                FROM requirements
                WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL
                ORDER BY req_uid
                LIMIT 120
                """,
                (project_id, snap_id),
            )
            reqs = list(cur.fetchall())

            cur.execute(
                """
                SELECT node_id, title, section_number, level
                FROM outline_nodes
                WHERE project_id = %s AND snapshot_id = %s AND is_generated = FALSE
                  AND level <= 3
                ORDER BY COALESCE(page_start, 0), node_id
                LIMIT 120
                """,
                (project_id, snap_id),
            )
            headings = list(cur.fetchall())

        # Index known tables/symbols by token for cross-linking BRD headings to code targets
        token_targets: Dict[str, List[Dict[str, str]]] = {}
        for f in rich_facts:
            if f["fact_type"] in {"db_table", "state_machine"}:
                tbl = (f.get("subject_key") or "").strip()
                kind = "table" if f["fact_type"] == "db_table" else "symbol"
                for tok in _humanize_identifier(tbl).split():
                    if len(tok) >= 4 and tok not in GENERIC_TERM_STOPLIST:
                        token_targets.setdefault(tok, []).append({"kind": kind, "value": tbl})
        for n in nodes:
            nm = (n.get("name") or "").strip()
            for tok in _humanize_identifier(nm).split():
                if len(tok) >= 4 and tok not in GENERIC_TERM_STOPLIST:
                    token_targets.setdefault(tok, []).append({"kind": "symbol", "value": nm})

        proposals: List[Tuple[str, str, List[Dict[str, str]], List[str], str]] = []
        seen_terms = set()

        def _queue(src_tag: str, term: str, maps: List[Dict[str, str]], aliases: List[str], note: str) -> None:
            if (
                not term
                or term in seen_terms
                or term in GENERIC_TERM_STOPLIST
                or len(term) < 4
                or len(term) > 70
            ):
                return
            seen_terms.add(term)
            clean_aliases = sorted({normalize_term(a) for a in aliases if normalize_term(a) and normalize_term(a) != term})
            proposals.append((src_tag, term, maps, clean_aliases, note))

        # 1. Composer packages & custom modules (custom_module, paid_plugin, free_plugin)
        for f in rich_facts:
            if f["fact_type"] != "composer_package":
                continue
            pred = (f.get("predicate") or "").strip().lower()
            if pred not in {"custom_module", "paid_plugin", "free_plugin"}:
                continue
            obj = f.get("object_value") if isinstance(f.get("object_value"), dict) else {}
            mod_name = str(obj.get("module") or f.get("subject_key") or "").strip()
            term = _humanize_identifier(mod_name)
            if len(term.split()) < 2:
                continue
            maps: List[Dict[str, str]] = []
            span_path = str(f.get("evidence_span") or "").split(":", 1)[0].split("@", 1)[0].strip()
            if obj.get("path"):
                maps.append({"kind": "path", "value": str(obj["path"])})
            elif span_path:
                maps.append({"kind": "path", "value": span_path})
            if obj.get("module"):
                maps.append({"kind": "symbol", "value": str(obj["module"])})
            if maps:
                _queue(
                    "composer",
                    term,
                    maps,
                    [mod_name.lower(), str(f.get("subject_key") or "").lower()],
                    f"Auto-drafted from Composer {pred} `{f['subject_key']}`",
                )

        # 2. Schema Extractor DB tables & state machines
        for f in rich_facts:
            if f["fact_type"] not in {"db_table", "state_machine"}:
                continue
            subj = (f.get("subject_key") or "").strip()
            obj = f.get("object_value") if isinstance(f.get("object_value"), dict) else {}
            t_raw = str(obj.get("table") or subj).strip()
            term = _humanize_identifier(t_raw)
            if len(term.split()) < 2:
                continue
            kind = "table" if f["fact_type"] == "db_table" else "symbol"
            maps = [{"kind": kind, "value": t_raw}]
            span_path = str(f.get("evidence_span") or "").split(":", 1)[0].split("@", 1)[0].strip()
            if span_path:
                maps.append({"kind": "path", "value": span_path})
            _queue(
                "schema",
                term,
                maps,
                [t_raw.lower()],
                f"Auto-drafted from schema {f['fact_type']} `{t_raw}`",
            )

        # 3. BRD headings (outline_nodes) + BRD requirements (REQ-*)
        req_by_anchor: Dict[str, List[str]] = {}
        for req in reqs:
            anc = normalize_term(req.get("section_anchor") or "")
            if anc:
                req_by_anchor.setdefault(anc, []).append(req["req_uid"])

        for h in headings:
            hterm = _strip_heading_number(h.get("title") or "")
            if not hterm or len(hterm.split()) < 2:
                continue
            maps = []
            # Link to matching requirement by section anchor/number first
            sec_num = normalize_term(h.get("section_number") or "")
            for uid in req_by_anchor.get(hterm, [])[:2]:
                maps.append({"kind": "req", "value": uid})
            if not maps and sec_num:
                for req in reqs:
                    if sec_num in normalize_term(req.get("section_anchor") or ""):
                        maps.append({"kind": "req", "value": req["req_uid"]})
                        break
            # Cross-link distinctive heading tokens to code symbols / DB tables
            for tok in hterm.split():
                if len(tok) >= 4 and tok not in GENERIC_TERM_STOPLIST and tok in token_targets:
                    for tgt in token_targets[tok][:2]:
                        if tgt not in maps:
                            maps.append(tgt)
            if maps:
                _queue(
                    "brd",
                    hterm,
                    maps[:4],
                    [],
                    f"Auto-drafted from BRD heading `{h.get('title', '').strip()[:60]}`",
                )

        for req in reqs:
            title = normalize_term(req.get("title") or "")
            if len(title.split()) >= 2:
                _queue(
                    "brd",
                    title,
                    [{"kind": "req", "value": req["req_uid"]}],
                    [],
                    f"Auto-proposed from BRD {req['req_uid']}",
                )

        # 4. AST code symbols & classes
        for n in nodes:
            name = (n.get("name") or "").strip()
            if not name or name.startswith("_") or len(name) < 4:
                continue
            term = _humanize_identifier(name)
            if len(term.split()) < 2:
                continue
            kind = "table" if n["node_kind"] in {"db_table", "mg_db_table"} else "symbol"
            maps = [{"kind": kind, "value": name}]
            if n.get("source_path"):
                maps.append({"kind": "path", "value": n["source_path"]})
            _queue(
                "code",
                term,
                maps,
                [],
                f"Auto-proposed from {n['node_kind']} `{name}`",
            )

        inserted = 0
        skipped_existing = 0
        by_source: Dict[str, int] = {"composer": 0, "schema": 0, "brd": 0, "code": 0}
        with conn.cursor() as cur:
            for src_tag, term, maps, aliases, note in proposals:
                if inserted + skipped_existing >= limit:
                    break
                ok, _ = validate_maps_to(conn, project_id, snap_id, maps)
                if not ok:
                    # Retry with just targets that individually resolve
                    valid_subset = []
                    for m in maps:
                        m_ok, _ = validate_maps_to(conn, project_id, snap_id, [m])
                        if m_ok:
                            valid_subset.append(m)
                    if not valid_subset:
                        continue
                    maps = valid_subset
                cur.execute(
                    """
                    INSERT INTO business_glossary (
                        project_id, term, aliases, maps_to, false_friends, note,
                        status, approved_by, validated_snapshot_id, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s::jsonb, '{}', %s, 'proposed', NULL, %s, now(), now())
                    ON CONFLICT (project_id, term) DO NOTHING
                    RETURNING term
                    """,
                    (project_id, term, aliases, json.dumps(maps), note, snap_id),
                )
                if cur.fetchone():
                    inserted += 1
                    by_source[src_tag] = by_source.get(src_tag, 0) + 1
                else:
                    skipped_existing += 1
        review_sheet: Dict[str, Any] = {}
        try:  # glossary_candidates.md: one page to review every auto-drafted term (best effort)
            from src.ingestion.glossary_review import write_glossary_candidates

            review_sheet = write_glossary_candidates(project_id, settings, conn=conn)
        except Exception as exc:  # pragma: no cover
            review_sheet = {"error": f"{type(exc).__name__}: {exc}"}
        if owns_conn:
            conn.commit()
        return {
            "project_id": project_id,
            "snapshot_id": snap_id,
            "proposed_added": inserted,
            "skipped_existing": skipped_existing,
            "by_source": by_source,
            "review_sheet": review_sheet,
            "note": "Proposals stay inactive (status='proposed') until approved by a person via `glossary-approve`.",
        }
    finally:
        if owns_conn:
            conn.close()


def list_glossary_entries(
    project_id: str,
    status: Optional[str] = None,
    settings: Optional[AppSettings] = None,
) -> List[Dict[str, Any]]:
    settings = settings or get_settings()
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            sql = """
                SELECT term, aliases, maps_to, false_friends, note, status,
                       approved_by, validated_snapshot_id, updated_at
                FROM business_glossary
                WHERE project_id = %s
            """
            params: List[Any] = [project_id]
            if status:
                sql += " AND status = %s"
                params.append(status.strip().lower())
            sql += " ORDER BY status, term"
            cur.execute(sql, params)
            rows = []
            for r in cur.fetchall():
                d = dict(r)
                d["updated_at"] = d["updated_at"].isoformat() if d.get("updated_at") else None
                rows.append(d)
    return rows


def sync_glossary_wiki(
    project_id: str,
    settings: Optional[AppSettings] = None,
) -> Dict[str, Any]:
    """
    Generate `data/wiki/<project>/glossary.md` strictly from APPROVED rows in `business_glossary`.
    The wiki file is a navigation aid only (`citable: false`).
    """
    settings = settings or get_settings()
    rows = list_glossary_entries(project_id, status="approved", settings=settings)
    wiki_dir = settings.wiki_dir / project_id
    wiki_dir.mkdir(parents=True, exist_ok=True)
    out_path = wiki_dir / "glossary.md"

    now_iso = datetime.now(timezone.utc).isoformat()
    lines = [
        "---",
        f"id: glossary-{project_id}",
        f"project_id: {project_id}",
        "type: glossary",
        "citable: false",
        f"approved_entries: {len(rows)}",
        f"generated_at: {now_iso}",
        "---",
        "",
        f"# Business Glossary — `{project_id}`",
        "",
        "> **Navigation aid only (`citable: false`).** Generated automatically from human-approved rows in PostgreSQL `business_glossary`. "
        "Used for lexical/symbol query expansion; never cite this file as factual evidence.",
        "",
    ]
    if not rows:
        lines.append("_No approved glossary terms yet. Use `qa_kb.py glossary-add` + `glossary-approve`._")
    else:
        lines.append("| Business Term | Aliases | Mapped Targets | False Friends | Approved By | Note |")
        lines.append("|---|---|---|---|---|---|")
        for r in rows:
            aliases = ", ".join(r.get("aliases") or []) or "—"
            targets = ", ".join(f"`{m['kind']}:{m['value']}`" for m in (r.get("maps_to") or []))
            ff = ", ".join(f"`{x}`" for x in (r.get("false_friends") or [])) or "—"
            approver = r.get("approved_by") or "—"
            note = (r.get("note") or "—").replace("|", "\\|")
            lines.append(f"| **{r['term']}** | {aliases} | {targets} | {ff} | {approver} | {note} |")

    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    result: Dict[str, Any] = {"project_id": project_id, "approved_count": len(rows), "path": str(out_path)}
    try:  # review sheet for the auto-drafted terms; best effort, never blocks the sync
        from src.ingestion.glossary_review import write_glossary_candidates

        result["candidates"] = write_glossary_candidates(project_id, settings)
    except Exception as exc:  # pragma: no cover
        result["candidates_error"] = f"{type(exc).__name__}: {exc}"
    return result


def get_glossary_version(conn: Any, project_id: str) -> str:
    """
    Deterministic version string of the approved glossary (max `updated_at` + count).
    Included in the exact-match `query_cache` key so any glossary edit invalidates cached answers.
    """
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*) AS c, MAX(updated_at) AS max_u
                FROM business_glossary
                WHERE project_id = %s AND status = 'approved'
                """,
                (project_id,),
            )
            row = cur.fetchone()
        if not row or not row["c"]:
            return "v0"
        max_u = row["max_u"].isoformat() if row.get("max_u") else "0"
        return f"v{row['c']}@{max_u}"
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return "v0"


def _phrase_in_text(phrase: str, haystack: str) -> bool:
    """Exact normalised token/phrase boundary match."""
    if not phrase or not haystack:
        return False
    pattern = r"(?<![a-z0-9_])" + re.escape(phrase) + r"(?![a-z0-9_])"
    return re.search(pattern, haystack) is not None


def expand_query_with_glossary(
    conn: Any,
    project_id: str,
    query: str,
    rewritten_query: Optional[str] = None,
    max_identifiers: int = 8,
) -> Dict[str, Any]:
    """
    Doc 10 §2.4: Exact normalised match on approved `business_glossary` terms & aliases.
    Returns mapped identifiers to add ONLY to lexical & symbol branches (capped at `max_identifiers`).
    Never removes the original query and never alters the vector branch.
    """
    norm_q = normalize_term(query)
    norm_rw = normalize_term(rewritten_query or "")
    haystacks = [norm_q] + ([norm_rw] if norm_rw and norm_rw != norm_q else [])

    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT term, aliases, maps_to, false_friends, note, status, updated_at
                FROM business_glossary
                WHERE project_id = %s AND status IN ('approved', 'broken')
                ORDER BY length(term) DESC, term
                """,
                (project_id,),
            )
            rows = list(cur.fetchall())
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return {
            "identifiers": [],
            "matched_entries": [],
            "broken_count": 0,
            "glossary_version": "v0",
        }

    approved_rows = [r for r in rows if isinstance(r, dict) and r.get("status") == "approved"]
    broken_rows = [r for r in rows if isinstance(r, dict) and r.get("status") == "broken"]

    if approved_rows:
        max_u = max((r["updated_at"] for r in approved_rows if r.get("updated_at")), default=None)
        version = f"v{len(approved_rows)}@{max_u.isoformat() if max_u else '0'}"
    else:
        version = "v0"

    identifiers: List[str] = []
    seen_ids = set()
    matched_entries: List[Dict[str, Any]] = []

    for r in approved_rows:
        candidates = [normalize_term(r["term"])] + [normalize_term(a) for a in (r.get("aliases") or [])]
        matched_via = None
        for cand in candidates:
            if not cand:
                continue
            if any(_phrase_in_text(cand, h) for h in haystacks):
                matched_via = cand
                break
        if matched_via is None:
            continue

        entry_targets: List[str] = []
        for m in (r.get("maps_to") or []):
            val = str(m.get("value") or "").strip()
            if not val:
                continue
            entry_targets.append(f"{m.get('kind', '')}:{val}")
            if val not in seen_ids and len(identifiers) < max_identifiers:
                seen_ids.add(val)
                identifiers.append(val)

        matched_entries.append(
            {
                "term": r["term"],
                "matched_via": matched_via,
                "targets": entry_targets,
                "false_friends": list(r.get("false_friends") or []),
                "note": r.get("note") or "",
                "citable": False,
            }
        )

    return {
        "identifiers": identifiers,
        "matched_entries": matched_entries,
        "broken_count": len(broken_rows),
        "glossary_version": version,
    }
