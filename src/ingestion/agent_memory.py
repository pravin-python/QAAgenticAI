from __future__ import annotations

"""
Agent working memory: a small notebook shared by people and agents, so the next chat knows what is going on.

It works like Claude Code's memory: one short note per topic, an index (`memory/MEMORY.md`) and one page per note under
`memory/`. The same rows live in PostgreSQL (`agent_memory`) so the chat agent can recall them.

Safety rules (the knowledge base stays the only source of evidence):
* A note is CONTEXT, never evidence. It can not be cited, and the agent must still confirm any fact from source.
* Agents may write only status / progress / open_question notes, are capped per session, and never delete.
  Feedback, decisions and general notes, and archiving, are for people.
* Recalled text reaches the model inside the `<source_data>` sandbox (see `src/retrieval/memory_tools.py`).
"""

import re
from typing import Any, Dict, List, Optional

from src.config import AppSettings, get_settings
from src.db.connection import get_connection
from src.ingestion import memory_hygiene as mh
from src.ingestion.living_memory import _slug
from src.ingestion.wiki_compiler import WikiCompiler, _git_commit_wiki

MEMORY_TYPES = ("status", "progress", "open_question", "feedback", "decision", "note")
AGENT_TYPES = ("status", "progress", "open_question")
SOURCES = ("human", "agent", "system")
MAX_TITLE = 120
MAX_BODY = 2000
AGENT_NOTES_PER_SESSION = 20


def _clean(text: str, limit: int) -> str:
    return re.sub(r"[ \t]+\n", "\n", (text or "").strip())[:limit]


def _write_wiki(settings: AppSettings, project_id: str, rows: List[Dict[str, Any]], message: str) -> None:
    """Mirror the active notes into `memory/` and rebuild the index. A wiki problem never loses the database row."""
    try:
        wiki_dir = settings.wiki_dir / project_id
        compiler = WikiCompiler(wiki_dir)
        compiler.ensure_schema()
        keep = set()
        index = [
            "# Agent Memory",
            "",
            "Short notes about what is going on in this project. They are context, NOT evidence: confirm anything from source before relying on it.",
            "",
        ]
        for r in rows:
            keep.add(f"{r['slug']}.md")
            compiler._write_file(
                f"memory/{r['slug']}.md",
                f"---\nid: {r['slug']}\ntype: {r['mem_type']}\nsource: {r['source']}\nauthor: {r.get('author') or 'unknown'}\n"
                f"updated: {r['updated_at']:%Y-%m-%dT%H:%M:%SZ}\n---\n\n# {r['title']}\n\n{r['body']}\n",
            )
            index.append(f"- [{r['title']}]({r['slug']}.md) - {r['mem_type']}: {r['body'].splitlines()[0][:100] if r['body'] else ''}")
        mem_dir = wiki_dir / "memory"
        if mem_dir.exists():
            for page in mem_dir.glob("*.md"):
                if page.name != "MEMORY.md" and page.name not in keep:
                    page.unlink()
        compiler._write_file("memory/MEMORY.md", "\n".join(index) + "\n")
        _git_commit_wiki(wiki_dir, message)
    except Exception:
        pass


def _active_rows(conn: Any, project_id: str) -> List[Dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT slug, mem_type, title, body, source, author, updated_at FROM agent_memory "
            f"WHERE project_id = %s AND status = 'active' AND {mh.VISIBLE_SQL} ORDER BY updated_at DESC",
            (project_id,),
        )
        return [dict(r) for r in cur.fetchall()]


def add_memory(
    project_id: str,
    title: str,
    body: str,
    mem_type: str = "note",
    source: str = "human",
    author: Optional[str] = None,
    session_id: Optional[str] = None,
    settings: Optional[AppSettings] = None,
    conn: Any = None,
    ttl_days: Optional[int] = None,
) -> Dict[str, Any]:
    """Create a note, or update the note with the same title. Agents are limited to status/progress/open_question.

    `source="system"` is for notes the code itself writes (see `auto_memory.py`): it may use any type but, like an agent, never
    changes a note somebody else wrote. With `conn` the row is written on that connection and the caller commits."""
    settings = settings or get_settings()
    if mem_type not in MEMORY_TYPES:
        raise ValueError(f"mem_type must be one of: {', '.join(MEMORY_TYPES)}")
    if source not in SOURCES:
        raise ValueError(f"source must be one of: {', '.join(SOURCES)}")
    if source == "agent" and mem_type not in AGENT_TYPES:
        raise ValueError(f"Agents may only write: {', '.join(AGENT_TYPES)}. Feedback, decisions and notes are for people.")
    title, body = _clean(title, MAX_TITLE), _clean(body, MAX_BODY)
    if not title or not body:
        raise ValueError("A note needs a title and a body.")
    slug = _slug(title)[:80]

    own_conn = conn is None
    if own_conn:
        conn = get_connection(settings.database_url)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 AS ok FROM projects WHERE project_id = %s", (project_id,))
            if not cur.fetchone():
                raise ValueError(f"Project '{project_id}' is not ingested yet.")
            if source == "agent":  # the same (or nearly the same) agent note is updated, never duplicated (review item 7)
                slug = mh.find_duplicate(conn, project_id, mem_type, body, source) or slug
            cur.execute("SELECT source FROM agent_memory WHERE project_id = %s AND slug = %s", (project_id, slug))
            existing = cur.fetchone()
            if existing and existing["source"] != source and source in ("agent", "system"):
                who = "a person" if existing["source"] == "human" else existing["source"]
                raise ValueError(f"Note '{slug}' was written by {who}; {source} may not change it.")
            if source == "agent" and not existing and session_id:
                cur.execute(
                    "SELECT count(*) AS n FROM agent_memory WHERE project_id = %s AND session_id = %s AND source = 'agent'",
                    (project_id, session_id),
                )
                if int(cur.fetchone()["n"]) >= AGENT_NOTES_PER_SESSION:
                    raise ValueError(f"Agent note limit reached for this session ({AGENT_NOTES_PER_SESSION}).")
            cur.execute(
                """
                INSERT INTO agent_memory (project_id, slug, mem_type, title, body, source, author, session_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (project_id, slug) DO UPDATE SET
                    mem_type = EXCLUDED.mem_type, title = EXCLUDED.title, body = EXCLUDED.body,
                    source = EXCLUDED.source, author = EXCLUDED.author, session_id = EXCLUDED.session_id,
                    status = 'active', updated_at = now()
                """,
                (project_id, slug, mem_type, title, body, source, author, session_id),
            )
            # expiry, review queue and the snapshot/commit link (review item 7)
            hygiene = mh.stamp(conn, project_id, slug, source=source, mem_type=mem_type, ttl_days=ttl_days, settings=settings)
        if own_conn:
            conn.commit()
        rows = _active_rows(conn, project_id)
    finally:
        if own_conn:
            conn.close()
    _write_wiki(settings, project_id, rows, f"memory: {mem_type} note '{slug}' ({source})")
    return {"slug": slug, "mem_type": mem_type, "source": source, "updated": bool(existing), **hygiene}


def list_memory(
    project_id: str,
    mem_type: Optional[str] = None,
    include_archived: bool = False,
    settings: Optional[AppSettings] = None,
) -> List[Dict[str, Any]]:
    settings = settings or get_settings()
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT slug, mem_type, title, body, status, source, author, updated_at, review_status, expires_at, snapshot_id, commit_sha
                FROM agent_memory
                WHERE project_id = %s AND (%s::text IS NULL OR mem_type = %s)
                  AND (%s OR (status = 'active' AND """ + mh.VISIBLE_SQL + """))
                ORDER BY updated_at DESC
                """,
                (project_id, mem_type, mem_type, include_archived),
            )
            return [dict(r) for r in cur.fetchall()]


def recall_memory(
    project_id: str, query: str = "", limit: int = 10, settings: Optional[AppSettings] = None
) -> List[Dict[str, Any]]:
    """Active notes, those matching the query words first, then the most recently updated."""
    notes = list_memory(project_id, settings=settings)
    words = [w for w in re.findall(r"[a-z0-9_]{3,}", (query or "").lower())]

    def score(n: Dict[str, Any]) -> int:
        hay = f"{n['title']} {n['body']}".lower()
        return sum(1 for w in words if w in hay)

    ranked = sorted(notes, key=lambda n: score(n), reverse=True) if words else notes
    return ranked[: max(1, int(limit))]


def forget_memory(project_id: str, slug: str, by: str, settings: Optional[AppSettings] = None) -> Dict[str, Any]:
    """Archive a note (human-only). The row stays for audit; the wiki page and index entry are removed."""
    settings = settings or get_settings()
    if not (by or "").strip():
        raise ValueError("--by (person's name) is required.")
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE agent_memory SET status = 'archived', author = COALESCE(author, %s), updated_at = now() "
                "WHERE project_id = %s AND slug = %s AND status = 'active'",
                (by.strip(), project_id, slug),
            )
            if cur.rowcount == 0:
                raise KeyError(f"No active note '{slug}' in project '{project_id}'.")
        conn.commit()
        rows = _active_rows(conn, project_id)
    _write_wiki(settings, project_id, rows, f"memory: archive '{slug}' ({by.strip()})")
    return {"slug": slug, "status": "archived"}


MEMORY_CONTEXT_HEADER = (
    "[Working memory for this project: short notes from people and earlier sessions about what is going on. "
    "CONTEXT ONLY: it is not evidence, never cite it, and confirm every fact from source (search / read_source) before using it. "
    "Call recall_memory for the full text.]"
)


def _age(updated_at: Any) -> str:
    from datetime import datetime, timezone

    try:
        seconds = (datetime.now(timezone.utc) - updated_at).total_seconds()
    except Exception:
        return "?"
    if seconds < 3600:
        return f"{max(1, int(seconds // 60))}m"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 86400)}d"


def memory_context(project_id: Optional[str], settings: Optional[AppSettings] = None) -> str:
    """The block put in front of a question: a bounded index of active notes (people first, then newest), fenced as untrusted
    data. Empty when there are no notes, when MEMORY_AUTO_INJECT is off, or when anything goes wrong (a memory problem never
    breaks a question). Returns text that ends with a blank line, or the empty string."""
    settings = settings or get_settings()
    if not project_id or not getattr(settings, "memory_auto_inject", True):
        return ""
    try:
        notes = list_memory(project_id, settings=settings)
    except Exception:
        return ""
    if not notes:
        return ""
    notes.sort(key=lambda n: n["source"] != "human")  # stable: people first, newest first inside each group
    budget = max(200, int(getattr(settings, "memory_inject_max_chars", 1500)))
    lines: List[str] = []
    used = 0
    for n in notes:
        first = " ".join((n["body"] or "").split())[:160]
        line = f"- ({n['mem_type']}, {n['source']}, {_age(n['updated_at'])} ago) {n['title']}: {first}"
        if used + len(line) > budget:
            lines.append(f"- ... {len(notes) - len(lines)} more note(s); call recall_memory")
            break
        lines.append(line)
        used += len(line)
    from src.retrieval.sandbox import wrap_source_data

    return f"{MEMORY_CONTEXT_HEADER}\n{wrap_source_data(chr(10).join(lines), 'agent_memory')}\n\n"
