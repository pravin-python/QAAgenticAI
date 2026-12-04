from __future__ import annotations

"""
`glossary_candidates.md`: the review sheet for auto-drafted glossary terms (cold-start fix, no LLM).

`glossary.propose_glossary_entries` drafts candidates during ingest from Composer packages (`composer_analyzer`), DB tables and
state machines (`schema_extractor`), BRD headings / requirements and code symbols, and stores them as `status='proposed'`.
This page lists them grouped by where they came from, with the target each one maps to and the command that approves it, so a
person can review them in one place. It is a navigation aid (`citable: false`): nothing here is active until `glossary-approve`.
"""

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from src.config import AppSettings, get_settings

ORDER = (("composer", "Composer packages and custom modules"), ("schema", "Database tables and state machines"),
         ("brd", "BRD headings and requirements"), ("code", "Code symbols"), ("other", "Other"))


def source_of(note: Optional[str]) -> str:
    n = (note or "").lower()
    if "composer" in n:
        return "composer"
    if "schema" in n:
        return "schema"
    if "brd" in n:
        return "brd"
    if "from class" in n or "from model" in n or "from module" in n or "from function" in n or "from db_table" in n or "from state_machine" in n:
        return "code"
    return "other"


def _cell(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).replace("|", "\\|") or "-"


def render_candidates(project_id: str, rows: List[Dict[str, Any]]) -> str:
    groups: Dict[str, List[Dict[str, Any]]] = {k: [] for k, _ in ORDER}
    for r in rows:
        groups[source_of(r.get("note"))].append(r)
    lines = ["---", f"id: glossary-candidates-{project_id}", f"project_id: {project_id}", "type: glossary_candidates", "citable: false",
             f"proposed_entries: {len(rows)}", f"generated_at: {datetime.now(timezone.utc).isoformat()}", "---", "",
             f"# Glossary candidates for review — `{project_id}`", "",
             "> **Not active.** Drafted deterministically from Composer packages, DB schema, BRD headings and code symbols. A term only reaches "
             "retrieval after a person runs `qa_kb.py glossary-approve --project " + project_id + " --term \"<term>\"` (add aliases and false friends there). "
             "Reject what is noise; client-specific terms (a custom wallet, ERP codes) are the ones worth approving first.", ""]
    if not rows:
        lines.append("_No proposed terms. Run `qa_kb.py glossary-propose` after an ingest._")
    for key, title in ORDER:
        items = groups[key]
        if not items:
            continue
        lines += [f"## {title} ({len(items)})", "", "| Term | Maps to | Aliases | Drafted from |", "|---|---|---|---|"]
        for r in items:
            targets = ", ".join(f"`{m.get('kind')}:{m.get('value')}`" for m in (r.get("maps_to") or [])[:4])
            lines.append(f"| **{_cell(r.get('term'))}** | {targets or '-'} | {_cell(', '.join(r.get('aliases') or []))} | {_cell(r.get('note'))} |")
        lines.append("")
    return "\n".join(lines) + "\n"


def write_glossary_candidates(project_id: str, settings: Optional[AppSettings] = None, conn: Any = None) -> Dict[str, Any]:
    """Write `<wiki>/<project>/glossary_candidates.md` from the `proposed` rows. With `conn` the rows are read on that connection,
    so proposals an ingest has inserted but not yet committed are included."""
    settings = settings or get_settings()
    if conn is not None:
        with conn.cursor() as cur:
            cur.execute("SELECT term, aliases, maps_to, note FROM business_glossary WHERE project_id = %s AND status = 'proposed' ORDER BY term", (project_id,))
            rows = [dict(r) for r in cur.fetchall()]
    else:
        from src.ingestion.glossary import list_glossary_entries

        rows = list_glossary_entries(project_id, status="proposed", settings=settings)
    out_dir = settings.wiki_dir / project_id
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "glossary_candidates.md"
    path.write_text(render_candidates(project_id, rows), encoding="utf-8")
    return {"project_id": project_id, "proposed_count": len(rows), "path": str(path)}
