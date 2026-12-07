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
            "WHERE project_id = %s AND status = 'active' ORDER BY updated_at DESC",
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
) -> Dict[str, Any]:
    """Create a note, or update the note with the same title. Agents are limited to status/progress/open_question."""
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

    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 AS ok FROM projects WHERE project_id = %s", (project_id,))
            if not cur.fetchone():
                raise ValueError(f"Project '{project_id}' is not ingested yet.")
            cur.execute("SELECT source FROM agent_memory WHERE project_id = %s AND slug = %s", (project_id, slug))
            existing = cur.fetchone()
            if existing and existing["source"] != "agent" and source == "agent":
                raise ValueError(f"Note '{slug}' was written by a person; an agent may not change it.")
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
        conn.commit()
        rows = _active_rows(conn, project_id)
    _write_wiki(settings, project_id, rows, f"memory: {mem_type} note '{slug}' ({source})")
    return {"slug": slug, "mem_type": mem_type, "source": source, "updated": bool(existing)}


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
                SELECT slug, mem_type, title, body, status, source, author, updated_at FROM agent_memory
                WHERE project_id = %s AND (%s::text IS NULL OR mem_type = %s) AND (%s OR status = 'active')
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
