from __future__ import annotations

import os
import re

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.config import get_settings
from src.db.connection import get_connection
from src.db.repository import KnowledgeRepository
from src.ingestion.git_ingestor import read_repo_lines, resolve_mirror_dir
from src.retrieval.evidence import code_citation, doc_citation, get_ledger, normalize_path
from src.retrieval.hybrid_search import hybrid_search
from src.retrieval.area_resolution import apply_area_resolution
from src.retrieval.sandbox import sandboxed
from src.retrieval.wiring_lists import WIRING_LIST_KINDS, wiring_list


def _count(cur: Any, sql: str, params: tuple) -> int:
    cur.execute(sql, params)
    return int(cur.fetchone()["cnt"])


def list_projects() -> Dict[str, Any]:
    """
    List all ingested projects in the Knowledge Base along with their active snapshot IDs
    and source counts. Call this first if the user did not specify a project_id.
    """
    repo = KnowledgeRepository()
    rows = repo.list_projects()
    return {
        "projects": [
            {
                "project_id": r["project_id"],
                "name": r["name"],
                "active_snapshot_id": r["active_snapshot_id"],
                "source_count": int(r["source_count"]),
                "wiki_path": r["wiki_path"],
            }
            for r in rows
        ]
    }


@sandboxed("search")
def search(
    project_id: str,
    query: str,
    scope: str = "all",
    top_k: int = 8,
    merge_siblings: bool = False,
    source_ids: Optional[List[str]] = None,
    frameworks: Optional[List[str]] = None,
    expand_parent: bool = False,
    use_hyde: bool = False,
    expand_graph: bool = False,
    use_cag: bool = False,
) -> Dict[str, Any]:
    """
    Unified hybrid search over the project's active knowledge snapshot.
    Automatically handles Hinglish-to-English rewriting, BM25/FTS keyword search,
    symbol trigram matching, dense vector search, RRF fusion, and cross-encoder reranking.

    Args:
        project_id: Project slug (e.g. 'demo-project').
        query: Natural language, Hinglish, requirement ID, or code symbol query.
        scope: Filter results to 'all', 'code', 'brd', 'book', 'wiki', or 'framework'.
        top_k: Number of top passages to return (1-20).
        merge_siblings: Set True for dense multi-paragraph BRD questions to merge sibling chunks (>=2 hits).
        source_ids: Optional list of source_ids to restrict search (NotebookLM-style source checkboxes).
        frameworks: Optional list of framework names (e.g. ['magento2']) when `scope='framework'`.
        expand_parent: Set True to expand even a single child hit to its parent outline section.
        use_hyde: Optional HyDE query expansion inside the vector branch only (never citable).
        expand_graph: Set True to attach 1-hop graph wiring, cross-repo links, and admitted module lessons.
        use_cag: Optional CAG preload for small repos/modules (<100K tokens) returned as citable tool_result spans.
    """
    bounded_k = max(1, min(int(top_k), 20))
    if (scope or "").lower().strip() == "framework":
        return framework_search(project_id, query, top_k=bounded_k, frameworks=frameworks)
    return hybrid_search(
        project_id=project_id,
        query=query,
        scope=scope,
        top_k=bounded_k,
        merge_siblings=bool(merge_siblings),
        source_ids=source_ids,
        expand_parent=bool(expand_parent),
        use_hyde=bool(use_hyde),
        expand_graph=bool(expand_graph),
        use_cag=bool(use_cag),
    )


@sandboxed("framework_search")
def framework_search(
    project_id: str,
    query: str,
    top_k: int = 6,
    frameworks: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Search the stored official documentation (framework pack) of the framework(s) this project uses.
    A statement about how the framework works must cite one of these results; a statement about what
    this project does must cite project code. Results carry `framework_pack`: pass it as `project_id`
    to `read_source` to read the full stored page.
    """
    from src.frameworks.pack_index import packs_for_project

    packs = packs_for_project(project_id)
    if frameworks:
        wanted_fw = {f.strip().lower() for f in frameworks if f and f.strip()}
        packs = [p for p in packs if (p.get("framework") or "").lower() in wanted_fw]
    indexed = [p for p in packs if p["indexed"]]
    if not indexed:
        return {
            "results": [], "packs": packs, "degraded": ["no_framework_pack"],
            "message": "No framework pack is indexed for this project. Say that framework behaviour is not in the knowledge base instead of answering from memory.",
        }
    merged: List[Dict[str, Any]] = []
    degraded: List[str] = []
    for p in indexed:
        res = hybrid_search(project_id=p["pack_project_id"], query=query, scope="all", top_k=top_k)
        degraded.extend(res.get("degraded") or [])
        for r in res.get("results", []):
            merged.append({**r, "framework_pack": p["pack_project_id"], "framework": p["framework"], "framework_version": p["version"]})
    return {"results": merged[: max(1, top_k)], "packs": packs, "degraded": sorted(set(degraded)),
            "citation_rule": "Copy a result's `citation` verbatim. Only citable=true results are evidence; pack articles are navigation aids."}


# One read_source call returns at most this many lines. The old 120-line default made a 1,000-line file cost ~9 calls; 300 is the
# default window now, and the cap keeps one call from flooding the model's context.
READ_DEFAULT_LINES = 300
READ_MAX_LINES = int(os.getenv("READ_SOURCE_MAX_LINES", "600") or 600)

_REF_RANGE = re.compile(r"^(?P<path>.+?)(?::|#L?)(?P<a>\d+)(?:\s*-\s*L?(?P<b>\d+))?$")


def _as_line(value: Any) -> Optional[int]:
    """A line number from an int or a string like '298' / 'L298'; None for None, '', 0 or text without a number."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value) if int(value) > 0 else None
    m = re.search(r"\d+", str(value))
    return int(m.group(0)) or None if m else None


def resolve_read_range(start: Any = None, end: Any = None) -> Tuple[int, int]:
    """The line range one read_source call returns, before clipping to the file: (first, last).

    `end` None means the default window (start + READ_DEFAULT_LINES - 1), not a fixed line: with the old fixed default of
    300, `start_line=298` silently returned 3 lines, and the repeat cache computed a different default, so 15 identical
    calls were never recognised (2026-12-09 designer log). A reversed range is swapped; a range wider than READ_MAX_LINES
    is cut to READ_MAX_LINES lines. Shared by read_source and the agents' repeat cache so both always agree."""
    a = _as_line(start) or 1
    b = _as_line(end)
    if b is None:
        b = a + READ_DEFAULT_LINES - 1
    if b < a:
        a, b = b, a
    if b - a + 1 > READ_MAX_LINES:
        b = a + READ_MAX_LINES - 1
    return a, b


def split_ref_range(ref: str) -> Tuple[str, Optional[int], Optional[int]]:
    """'path:12-40@abc' / 'path:12' / 'path#L12-L40' -> (path, 12, 40); a ref without a range -> (path, None, None).
    The '@commit' part is dropped. Unit ids, wiki paths and BRD refs come back unchanged with no range."""
    body = (ref or "").strip().strip("`[]")
    if body.lower().startswith(("u_", "brd_page:", "doc:", "wiki:")):
        return body, None, None
    body = body.split("@")[0].strip()
    m = _REF_RANGE.match(body)
    if not m:
        return body, None, None
    a = int(m.group("a"))
    return m.group("path"), a, int(m.group("b") or a)


def _read_code_lines(mirror_dir: Path, clean_path: str, commit_sha: str, start_line: Any = 1,
                     end_line: Any = None) -> Dict[str, Any]:
    """The raw-code part of read_source, without the database (tests call this): numbered lines at the pinned commit.

    Always reports `file_lines`. A start past the end of the file is an error that names the file length, so the model can
    correct itself instead of retrying the same range."""
    first, last = resolve_read_range(start_line, end_line)
    requested_end = _as_line(end_line)
    capped = requested_end is not None and abs(requested_end - (_as_line(start_line) or 1)) + 1 > READ_MAX_LINES
    try:
        everything = read_repo_lines(
            mirror_dir,
            clean_path,
            start_line=1,
            end_line=10 ** 9,
            commit_sha=commit_sha,
            allow_worktree_fallback=False,
        )
    except FileNotFoundError as exc:
        return {"error": str(exc)}
    numbered_lines = everything.split("\n") if everything else []
    total = len(numbered_lines)
    if first > total:
        return {"error": f"{clean_path} has {total} lines; start_line {first} is past the end", "file_lines": total}
    actual_last = min(last, total)
    numbered = "\n".join(numbered_lines[first - 1:actual_last])

    # Record the range actually returned (the file may be shorter than requested).
    ledger = get_ledger()
    if ledger is not None:
        ledger.add_code(clean_path, first, actual_last, commit_sha, origin="read_source")
    out_code: Dict[str, Any] = {
        "source_type": "raw_code",
        "citation": code_citation(clean_path, first, actual_last, commit_sha),
        "citable": True,
        "commit_sha": commit_sha,
        "file_lines": total,
        "content": numbered,
    }
    if capped and actual_last == last and last < total:
        out_code["truncated"] = True
        out_code["next_start_line"] = last + 1
        out_code["note"] = f"Only {READ_MAX_LINES} lines per call: continue with start_line={last + 1} if you need more."
    return out_code


@sandboxed("read_source")
def read_source(
    project_id: str,
    ref: str,
    start_line: int = 1,
    end_line: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Read exact verbatim source evidence from the immutable raw store or active snapshot.
    Always call this before making factual claims so you can cite exact `file:line@commit`
    or exact BRD pages rather than relying on wiki summaries.

    Args:
        project_id: Project slug.
        ref: Either a `unit_id` (starts with 'u_'), a wiki path ('PROJECT_OVERVIEW.md', 'INDEX.md', 'modules/...'),
             a code file path ('src/auth/login.py'), or a BRD page reference ('brd_page:12').
        start_line: 1-based starting line number (for code files).
        end_line: 1-based ending line number (for code files). Leave it out for start_line + 299. One call returns at most
            READ_MAX_LINES (600) lines; a wider range is cut and the result says `truncated` and where to continue
            (`next_start_line`). The result's `file_lines` is the length of the file.
    """
    settings = get_settings()
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT active_snapshot_id, wiki_path FROM projects WHERE project_id = %s", (project_id,))
            proj = cur.fetchone()
            if not proj or not proj["active_snapshot_id"]:
                return {"error": f"No active snapshot for project '{project_id}'."}
            snap_id = int(proj["active_snapshot_id"])

            # 1. Exact unit_id lookup
            if ref.startswith("u_"):
                cur.execute(
                    """
                    SELECT unit_id, source_id, unit_type, symbol_or_path, heading_path,
                           content, commit_sha, line_start, line_end, pdf_page_start, pdf_page_end,
                           is_generated, trust_tier, metadata
                    FROM knowledge_units
                    WHERE project_id = %s AND unit_id = %s
                      AND snapshot_id = %s AND valid_until IS NULL
                    """,
                    (project_id, ref, snap_id),
                )
                row = cur.fetchone()
                if not row:
                    return {"error": f"Unit '{ref}' not found in the active snapshot of project '{project_id}'."}
                ledger = get_ledger()
                citation = None
                citable = False
                if row["unit_type"] in {"code_symbol", "code_file"} and row["commit_sha"] and row["line_start"]:
                    path_only = (row["symbol_or_path"] or "").split("::")[0]
                    l_end = row["line_end"] or row["line_start"]
                    citation = code_citation(path_only, row["line_start"], l_end, row["commit_sha"])
                    citable = not row["is_generated"]
                    if citable and ledger is not None:
                        ledger.add_code(path_only, row["line_start"], l_end, row["commit_sha"], origin="read_source")
                elif row["pdf_page_start"] and row["unit_type"] != "wiki_chunk":
                    p_end = row["pdf_page_end"] or row["pdf_page_start"]
                    citation = doc_citation(row["source_id"], row["pdf_page_start"], p_end)
                    citable = not row["is_generated"]
                    if citable and ledger is not None:
                        ledger.add_doc(row["source_id"], row["pdf_page_start"], p_end, origin="read_source")
                rmeta = row.get("metadata") or {}
                out_unit: Dict[str, Any] = {
                    "source_type": row["unit_type"],
                    "ref": row["symbol_or_path"] or row["unit_id"],
                    "citation": citation,
                    "citable": citable,
                    "commit_sha": row["commit_sha"],
                    "line_start": row["line_start"],
                    "line_end": row["line_end"],
                    "pdf_page_start": row["pdf_page_start"],
                    "pdf_page_end": row["pdf_page_end"],
                    "is_generated": row["is_generated"],
                    "trust_tier": row.get("trust_tier"),
                    "content": row["content"],
                }
                if rmeta.get("quarantined"):
                    out_unit["quarantined"] = True
                    if rmeta.get("quarantined_pages"):
                        out_unit["quarantined_pages"] = list(rmeta["quarantined_pages"])
                if rmeta.get("ocr"):
                    out_unit["ocr"] = True
                return out_unit

            # 2. BRD / Document page lookup (accepts 'brd_page:12', 'doc:<source_id> p.12-13',
            #    or 'brd_page:<source_id> p.12-13')
            ref_clean = ref.strip().strip("[]")
            if ref_clean.lower().startswith(("brd_page:", "doc:")):
                import re as _re

                body = ref_clean.split(":", 1)[1].strip()
                m_src_page = _re.match(r"^([A-Za-z0-9_.-]+)\s+p\.?\s*(\d+)(?:\s*-\s*(\d+))?$", body, _re.I)
                m_num = _re.match(r"^(?:p\.?\s*)?(\d+)(?:\s*-\s*(\d+))?$", body, _re.I)
                source_filter: Optional[str] = None
                if m_src_page:
                    source_filter = m_src_page.group(1)
                    page_start = int(m_src_page.group(2))
                    page_end = int(m_src_page.group(3) or page_start)
                elif m_num:
                    page_start = int(m_num.group(1))
                    page_end = int(m_num.group(2) or page_start)
                else:
                    return {
                        "error": f"Invalid BRD/document ref '{ref}'. Use 'brd_page:<page>' or 'doc:<source_id> p.<page>'."
                    }

                sql_params: List[Any] = [project_id, snap_id, page_end, page_start]
                src_clause = ""
                if source_filter:
                    src_clause = "AND source_id = %s"
                    sql_params.append(source_filter)
                cur.execute(
                    f"""
                    SELECT unit_id, source_id, symbol_or_path, heading_path, content,
                           pdf_page_start, pdf_page_end, is_generated, trust_tier, metadata
                    FROM knowledge_units
                    WHERE project_id = %s
                      AND snapshot_id = %s
                      AND valid_until IS NULL
                      AND unit_type IN ('brd_section', 'brd_table')
                      AND pdf_page_start <= %s AND pdf_page_end >= %s
                      {src_clause}
                    ORDER BY unit_id
                    """,
                    sql_params,
                )
                rows = cur.fetchall()
                if not rows:
                    return {"error": f"No BRD units found covering pages {page_start}-{page_end}."}
                ledger = get_ledger()
                sections = []
                for r in rows:
                    if ledger is not None and not r["is_generated"]:
                        ledger.add_doc(r["source_id"], r["pdf_page_start"], r["pdf_page_end"], origin="read_source")
                    rmeta = r.get("metadata") or {}
                    sec_item: Dict[str, Any] = {
                        "unit_id": r["unit_id"],
                        "source_id": r["source_id"],
                        "heading_path": r["heading_path"],
                        "pages": f"{r['pdf_page_start']}-{r['pdf_page_end']}",
                        "citation": doc_citation(r["source_id"], r["pdf_page_start"], r["pdf_page_end"]),
                        "citable": not r["is_generated"],
                        "trust_tier": r.get("trust_tier"),
                        "content": r["content"],
                    }
                    if rmeta.get("quarantined"):
                        sec_item["quarantined"] = True
                        if rmeta.get("quarantined_pages"):
                            sec_item["quarantined_pages"] = list(rmeta["quarantined_pages"])
                    if rmeta.get("ocr"):
                        sec_item["ocr"] = True
                    sections.append(sec_item)
                return {
                    "source_type": "brd_page",
                    "page_start": page_start,
                    "page_end": page_end,
                    "sections": sections,
                }

            # 3. Wiki file lookup (PROJECT_OVERVIEW.md, INDEX.md, outline/..., modules/...)
            wiki_dir = Path(proj["wiki_path"]) if proj.get("wiki_path") else (settings.wiki_dir / project_id)
            wiki_candidate = (wiki_dir / ref.lstrip("/")).resolve()
            if (
                str(wiki_candidate).startswith(str(wiki_dir.resolve()))
                and wiki_candidate.is_file()
            ):
                return {
                    "source_type": "wiki_navigation_aid",
                    "warning": "Navigation aid only — cite raw code/BRD spans in final answers.",
                    "ref": ref,
                    "content": wiki_candidate.read_text(encoding="utf-8", errors="replace")[:12000],
                }

            # 4. Raw code file lookup from the Git mirror, pinned to the commit the ACTIVE snapshot
            #    was built from. The newest ingested commit is not used: while a new snapshot is
            #    building, search still serves the old one, and both tools must agree on a version.
            ref_path, ref_a, ref_b = split_ref_range(ref)
            clean_path = normalize_path(ref_path.split(":")[0])
            if ref_a is not None and _as_line(start_line) in (None, 1) and end_line is None:
                start_line, end_line = ref_a, ref_b  # 'path:12-40' with no explicit range: read what the ref names
            cur.execute(
                """
                SELECT source_id, commit_sha
                FROM knowledge_units
                WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL
                  AND unit_type IN ('code_symbol', 'code_file')
                  AND commit_sha IS NOT NULL
                ORDER BY (symbol_or_path = %s OR symbol_or_path LIKE %s) DESC
                LIMIT 1
                """,
                (project_id, snap_id, clean_path, clean_path + "::%"),
            )
            pinned = cur.fetchone()
            if not pinned:
                return {"error": f"No repository code in the active snapshot of project '{project_id}'."}

            commit_sha = pinned["commit_sha"]
            cur.execute("SELECT metadata FROM sources WHERE source_id = %s", (pinned["source_id"],))
            src = cur.fetchone() or {}
            mirror_dir = resolve_mirror_dir((src.get("metadata") or {}).get("mirror_dir"), settings.raw_dir, project_id)
            return _read_code_lines(mirror_dir, clean_path, commit_sha, start_line, end_line)


def _embedding_status(cur: Any, project_id: str, snap_id: int, model_id: str, unit_count: int) -> Dict[str, Any]:
    """Units with and without a vector in the active model. A unit without one is invisible to the vector branch."""
    cur.execute(
        """
        SELECT COUNT(*) AS cnt FROM knowledge_units u
        JOIN unit_embeddings e ON e.unit_id = u.unit_id AND e.project_id = u.project_id AND e.model_id = %s AND e.embed_status = 'ready'
        WHERE u.project_id = %s AND u.snapshot_id = %s AND u.valid_until IS NULL
        """,
        (model_id, project_id, snap_id),
    )
    with_vec = int(cur.fetchone()["cnt"])
    pending = max(0, int(unit_count) - with_vec)
    out: Dict[str, Any] = {"model": model_id, "units_with_vector": with_vec, "pending": pending}
    if pending:
        out["note"] = f"{pending} units have no vector (refused by the provider or not embedded yet). Run: qa_kb.py embed-missing --project {project_id}"
    return out


def _repo_file_coverage(cur: Any, project_id: str, snap_id: int, folder: str, indexed: set, indexed_total: int) -> Dict[str, Any]:
    """Files in the repository under `folder` at the snapshot commit that the index does not hold (composer.json, images, ...).
    'How many files does module X have' was answered 7 where the repository has 8, because composer.json is not indexed."""
    from src.ingestion.git_ingestor import _run_git

    try:
        cur.execute("SELECT commit_sha FROM knowledge_units WHERE project_id = %s AND snapshot_id = %s AND commit_sha IS NOT NULL LIMIT 1",
                    (project_id, snap_id))
        row = cur.fetchone()
        mirror = get_settings().raw_dir / project_id / "git_mirror"
        if not row or not (mirror / ".git").exists() and not (mirror / "HEAD").exists():
            return {}
        listing = _run_git(["ls-tree", "-r", "--name-only", row["commit_sha"], "--", folder.strip().rstrip("/")], cwd=mirror)
        repo_files = [f for f in listing.splitlines() if f.strip()]
    except Exception:
        return {}
    if not repo_files:
        return {}
    missing = sorted(f for f in repo_files if f not in indexed)
    if indexed_total > len(indexed):  # only part of the index was listed: cannot tell which repo files are missing
        return {"repo_files_at_commit": len(repo_files)}
    return {
        "repo_files_at_commit": len(repo_files),
        "not_indexed": missing[:50],
        "count_note": (
            f"The repository has {len(repo_files)} files under {folder} at commit {row['commit_sha'][:10]}; {indexed_total} are indexed"
            + (f" (not indexed: {', '.join(m.rsplit('/', 1)[-1] for m in missing[:6])})" if missing else "")
            + ". Say which number you report, e.g. 'excluding composer.json'."
        ),
    }


def _like(text: str) -> str:
    """Escape a value for use inside LIKE / ILIKE. PHP names contain backslashes, which LIKE treats as an escape."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


WIRING_OPERATIONS = ("plugins_for", "preference_for", "observers_for", "route_trace", "template_chain", "mixins_for", "wiring")
# Enumeration by name prefix ("all checkout_* events", "every Dolphin cron job"): exact SQL lists from wiring_lists, never search.
LIST_OPERATIONS = {
    "list_events": "events", "list_observers": "observers", "list_cron": "cron_jobs", "list_plugins": "di_plugins",
    "list_preferences": "preferences", "list_routes": "routes",
}


def _drop_inactive_rows(result: Any, keep: bool = False) -> Any:
    """Remove rows that come from leftover copies (dot / old / backup folders) from a graph result, and say how many.

    Magento never loads those folders, but the graph of an older ingest still holds their edges (wpro: 4,270). `keep=True`
    (the target itself names such a folder) returns the result unchanged."""
    from src.retrieval.path_state import is_inactive_path, path_of

    if keep or not isinstance(result, dict):
        return result
    dropped = 0
    for key, rows in list(result.items()):
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            continue
        kept = []
        for r in rows:
            paths = [r.get("source_path"), path_of(r.get("evidence_span"))]
            if any(p and is_inactive_path(p) for p in paths):
                dropped += 1
            else:
                kept.append(r)
        result[key] = kept
    if dropped:
        result["excluded_inactive"] = {
            "rows": dropped,
            "note": "Rows from leftover copies (dot-prefixed, old/, backup or view--- folders) were removed: Magento never loads them. "
                    "Name the folder in the target to see them.",
        }
    return result
ROUTE_TRACE_KINDS = [
    "routes_to", "uses_handle", "includes_handle", "declares_block", "references_block", "block_class",
    "uses_template", "view_model", "initializes_js", "renders_template", "calls_block_method",
    "declares_ui_component", "defined_in",
]
EDGE_COLUMNS = """
    e.edge_kind, e.scope, e.provenance_tag, e.confidence, e.evidence_span, e.properties,
    s.name AS src_name, s.node_kind AS src_kind, d.name AS dst_name, d.node_kind AS dst_kind
"""
EDGE_JOINS = """
    FROM kg_edges e
    JOIN kg_nodes s ON s.project_id = e.project_id AND s.snapshot_id = e.snapshot_id AND s.node_id = e.src_node_id
    JOIN kg_nodes d ON d.project_id = e.project_id AND d.snapshot_id = e.snapshot_id AND d.node_id = e.dst_node_id
"""


def _read_hint(span: Optional[str]) -> Optional[Dict[str, Any]]:
    """`path:line@commit` -> arguments for read_source, so the agent can read the declaring lines before citing them."""
    if not span or ":" not in span:
        return None
    path, _, rest = span.rpartition(":")
    line = rest.split("@")[0]
    return {"ref": path, "start_line": max(1, int(line) - 2), "end_line": int(line) + 12} if line.isdigit() else None


def _with_hints(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for r in rows:
        r = dict(r)
        r["read_with"] = _read_hint(r.get("evidence_span"))
        out.append(r)
    return out


def _match_wiring_nodes(cur: Any, project_id: str, snap_id: int, target: str, kinds: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """Nodes whose name or id matches `target` (names only, never file paths), exact matches first."""
    params: List[Any] = [project_id, snap_id, target, f"%{_like(target)}%"]
    kind_clause = ""
    if kinds:
        kind_clause = "AND node_kind = ANY(%s)"
        params.append(kinds)
    params.append(target)  # placeholder order: the exact-match sort comes after the kind filter
    cur.execute(
        f"""
        SELECT node_id, node_kind, name, source_path, line_start
        FROM kg_nodes
        WHERE project_id = %s AND snapshot_id = %s
          AND (node_id = %s OR name ILIKE %s)
          {kind_clause}
        ORDER BY (name = %s) DESC, length(name)
        LIMIT 12
        """,
        params,
    )
    return list(cur.fetchall())


def _wiring_operation(
    cur: Any, op: str, project_id: str, snap_id: int, target: str, depth: int, area: str = "",
) -> Dict[str, Any]:
    """Framework wiring queries over kg_edges. Rows carry scope (area), provenance and the declaring file:line."""
    php = ["php_class", "php_interface", "php_trait", "php_enum", "php_method", "php_external", "php_external_method", "mg_virtual_type"]
    base = {"operation": op, "target": target, "note": "Declared wiring only: module load order, plugin execution order and runtime state are not resolved. Read the cited lines with read_source before citing them."}
    wanted_area = (area or "").strip().lower()
    allowed_scopes = sorted({wanted_area, "global"}) if wanted_area else None

    def edges_where(condition: str, params: List[Any], limit: int = 80) -> List[Dict[str, Any]]:
        scope_clause = "AND e.scope = ANY(%s)" if allowed_scopes is not None else ""
        sql_params: List[Any] = [project_id, snap_id, *params]
        if allowed_scopes is not None:
            sql_params.append(allowed_scopes)
        cur.execute(
            f"SELECT {EDGE_COLUMNS} {EDGE_JOINS} WHERE e.project_id = %s AND e.snapshot_id = %s AND {condition} {scope_clause} ORDER BY e.scope, e.edge_kind, s.name LIMIT {limit}",
            sql_params,
        )
        return _with_hints(list(cur.fetchall()))

    if op == "plugins_for":
        nodes = _match_wiring_nodes(cur, project_id, snap_id, target, php)
        if not nodes:
            return {**base, "matches": [], "message": "No matching class or method."}
        ids = [n["node_id"] for n in nodes]
        class_nodes = [n for n in nodes if n["node_kind"] not in {"php_method", "php_external_method"}]
        patterns = [_like(n["node_id"]) + "::%" for n in class_nodes]
        declared_on = [n["name"] for n in class_nodes]
        # also the rows where a plugin declared on this class (usually an interface) reaches an implementation
        rows = edges_where(
            "e.edge_kind IN ('plugin_before','plugin_after','plugin_around','plugin_of') "
            "AND (e.dst_node_id = ANY(%s) OR e.dst_node_id LIKE ANY(%s) OR e.properties->>'inherited_from' = ANY(%s))",
            [ids, patterns or ["\\0"], declared_on or [""]],
        )
        return {**base, "matched_nodes": nodes, "plugins": rows}

    if op == "preference_for":
        nodes = _match_wiring_nodes(cur, project_id, snap_id, target, php)
        if not nodes:
            return {**base, "matches": [], "message": "No matching class."}
        ids = [n["node_id"] for n in nodes]
        return {**base, "matched_nodes": nodes, "preferences": edges_where("e.edge_kind IN ('prefers','virtual_of') AND (e.src_node_id = ANY(%s) OR e.dst_node_id = ANY(%s))", [ids, ids])}

    if op == "observers_for":
        nodes = _match_wiring_nodes(cur, project_id, snap_id, target, ["mg_event"] + php)
        if not nodes:
            return {**base, "matches": [], "message": "No matching event or class."}
        ids = [n["node_id"] for n in nodes]
        return {**base, "matched_nodes": nodes, "events": edges_where("e.edge_kind IN ('observes','dispatches') AND (e.src_node_id = ANY(%s) OR e.dst_node_id = ANY(%s))", [ids, ids])}

    if op == "mixins_for":
        nodes = _match_wiring_nodes(cur, project_id, snap_id, target, ["js_module", "js_external"])
        if not nodes:
            return {**base, "matches": [], "message": "No matching JavaScript module."}
        ids = [n["node_id"] for n in nodes]
        return {**base, "matched_nodes": nodes, "mixins": edges_where("e.edge_kind IN ('mixin_of','alias_of') AND (e.src_node_id = ANY(%s) OR e.dst_node_id = ANY(%s))", [ids, ids])}

    if op == "template_chain":
        nodes = _match_wiring_nodes(cur, project_id, snap_id, target, ["mg_template"])
        if not nodes:
            return {**base, "matches": [], "message": "No matching template."}
        ids = [n["node_id"] for n in nodes]
        return {**base, "matched_nodes": nodes, "chain": edges_where(
            "(e.src_node_id = ANY(%s) AND e.edge_kind IN ('defined_in','calls_block_method','initializes_js','amd_requires')) OR (e.dst_node_id = ANY(%s) AND e.edge_kind = 'uses_template')", [ids, ids])}

    if op == "route_trace":
        starts = _match_wiring_nodes(cur, project_id, snap_id, target, ["mg_route", "mg_layout_handle", "php_class"])
        if not starts:
            cur.execute(
                "SELECT node_id, node_kind, name, source_path, line_start FROM kg_nodes WHERE project_id = %s AND snapshot_id = %s AND node_kind = 'mg_route' AND properties->>'front_name' = %s LIMIT 12",
                (project_id, snap_id, target),
            )
            starts = list(cur.fetchall())
        if not starts:
            return {**base, "matches": [], "message": "No matching route, controller or layout handle. Try a route id, a front name or a controller class."}
        hops = min(int(depth), 8) if depth and int(depth) > 2 else 6  # the default depth of 2 is too shallow for a request path
        scope_clause = "AND e.scope = ANY(%s)" if allowed_scopes is not None else ""
        rt_params: List[Any] = [project_id, snap_id, [n["node_id"] for n in starts], ROUTE_TRACE_KINDS]
        if allowed_scopes is not None:
            rt_params.append(allowed_scopes)
        rt_params.extend([project_id, snap_id, ROUTE_TRACE_KINDS, hops])
        if allowed_scopes is not None:
            rt_params.append(allowed_scopes)
        rt_params.extend([project_id, snap_id, project_id, snap_id])
        cur.execute(
            f"""
            WITH RECURSIVE walk(src, dst, kind, scope, tag, ev, props, hop) AS (
                SELECT e.src_node_id, e.dst_node_id, e.edge_kind, e.scope, e.provenance_tag, e.evidence_span, e.properties, 1
                FROM kg_edges e
                WHERE e.project_id = %s AND e.snapshot_id = %s AND e.src_node_id = ANY(%s) AND e.edge_kind = ANY(%s) {scope_clause}
              UNION
                SELECT e.src_node_id, e.dst_node_id, e.edge_kind, e.scope, e.provenance_tag, e.evidence_span, e.properties, w.hop + 1
                FROM kg_edges e JOIN walk w ON e.src_node_id = w.dst
                WHERE e.project_id = %s AND e.snapshot_id = %s AND e.edge_kind = ANY(%s) AND w.hop < %s {scope_clause}
            )
            SELECT DISTINCT ON (w.src, w.dst, w.kind, w.scope) w.hop, w.kind AS edge_kind, w.scope, w.tag AS provenance_tag,
                   w.ev AS evidence_span, w.props AS properties, s.name AS src_name, d.name AS dst_name
            FROM walk w
            JOIN kg_nodes s ON s.project_id = %s AND s.snapshot_id = %s AND s.node_id = w.src
            JOIN kg_nodes d ON d.project_id = %s AND d.snapshot_id = %s AND d.node_id = w.dst
            ORDER BY w.src, w.dst, w.kind, w.scope, w.hop
            LIMIT 200
            """,
            rt_params,
        )
        steps = sorted(_with_hints(list(cur.fetchall())), key=lambda r: (r["hop"], r["src_name"]))
        return {**base, "matched_nodes": starts, "steps": steps}

    # generic: every edge except structural containment, both directions
    nodes = _match_wiring_nodes(cur, project_id, snap_id, target)
    if not nodes:
        return {**base, "matches": [], "message": "No matching node."}
    ids = [n["node_id"] for n in nodes]
    return {**base, "matched_nodes": nodes, "edges": edges_where("e.edge_kind <> 'contains' AND (e.src_node_id = ANY(%s) OR e.dst_node_id = ANY(%s))", [ids, ids])}


@sandboxed("graph")
def graph(
    project_id: str,
    operation: str,
    target: str = "",
    depth: int = 2,
    area: str = "",
) -> Dict[str, Any]:
    """
    Query the deterministic code knowledge graph for structural dependencies and framework wiring.

    Args:
        project_id: Project slug.
        operation: Structural: 'callers', 'callees', 'affected', 'community_members', 'communities'.
            Framework wiring (Magento 2 and similar): 'plugins_for' (class or Class::method),
            'preference_for' (interface or class), 'observers_for' (event name or observer class),
            'route_trace' (route id, front name or controller: route -> controller -> layout handle ->
            blocks -> templates -> JS), 'template_chain' (template id), 'mixins_for' (JS module id),
            'wiring' (every non-structural edge of a node).
            Enumeration (exact, use these for "list all / how many"): 'list_events', 'list_observers', 'list_cron',
            'list_plugins' (di.xml plugins), 'list_preferences', 'list_routes'. `target` is a name PREFIX
            ('checkout_', 'sales_order', 'Dolphin_'; '' or '*' = everything); `area` narrows to one area. Each row carries
            its area (`scope`) and citation; disabled modules are excluded and named in `disabled_modules`.
            Rows from leftover copies (dot / old / backup folders) are left out unless the target names such a folder.
        target: Symbol name, fully qualified class name, file path, node_id, or community slug.
        depth: Traversal hops (1-4) for 'affected'; up to 8 for 'route_trace'.
        area: Optional configuration area for wiring ('frontend', 'adminhtml', 'graphql', ...). Without it, every area is
            returned with `(area=<scope>)` qualifiers and `area_ambiguity: true` when one class is configured in several
            areas; the result is never silently read as 'global'. State the qualifier when you cite a row.
    """
    settings = get_settings()
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT active_snapshot_id FROM projects WHERE project_id = %s", (project_id,))
            proj = cur.fetchone()
            if not proj or not proj["active_snapshot_id"]:
                return {"error": f"No active snapshot for project '{project_id}'."}
            snap_id = int(proj["active_snapshot_id"])

            op = operation.lower().strip()
            from src.retrieval.path_state import is_inactive_path

            keep_inactive = is_inactive_path((target or "").split("::")[0] + "/x")
            if op in LIST_OPERATIONS:
                flt = " ".join(t for t in ((f"prefix:{target.strip()}" if (target or "").strip() not in ("", "*") else ""),
                                           (f"scope:{area.strip().lower()}" if (area or "").strip() else "")) if t)
                out = wiring_list(cur, project_id, snap_id, LIST_OPERATIONS[op], flt)
                out["operation"] = op
                out["how_to_read"] = (
                    "Exact list from the wiring graph: copy `count` verbatim. `scope` is the area (frontend, adminhtml, global, ...). "
                    "Only enabled modules are listed; `disabled_modules` names the ones config.php switches off."
                )
                return out
            if op in WIRING_OPERATIONS:
                return _drop_inactive_rows(
                    apply_area_resolution(_wiring_operation(cur, op, project_id, snap_id, target, int(depth), area=area), area), keep_inactive)
            if op == "communities":
                cur.execute(
                    """
                    SELECT community_id, COUNT(*) AS node_count
                    FROM kg_nodes
                    WHERE project_id = %s AND snapshot_id = %s
                    GROUP BY community_id
                    ORDER BY node_count DESC
                    """,
                    (project_id, snap_id),
                )
                return {"project_id": project_id, "snapshot_id": snap_id, "communities": list(cur.fetchall())}

            if op == "community_members":
                cur.execute(
                    """
                    SELECT node_id, node_kind, name, source_path, line_start, line_end, commit_sha
                    FROM kg_nodes
                    WHERE project_id = %s AND snapshot_id = %s AND community_id ILIKE %s
                    ORDER BY source_path, line_start
                    LIMIT 60
                    """,
                    (project_id, snap_id, f"%{_like(target)}%"),
                )
                return _drop_inactive_rows({"community": target, "members": list(cur.fetchall())}, keep_inactive)

            # Resolve target node(s)
            cur.execute(
                """
                SELECT node_id, node_kind, name, source_path, line_start, line_end, community_id
                FROM kg_nodes
                WHERE project_id = %s AND snapshot_id = %s
                  AND (node_id = %s OR name ILIKE %s OR source_path ILIKE %s)
                LIMIT 10
                """,
                (project_id, snap_id, target, f"%{_like(target)}%", f"%{_like(target)}%"),
            )
            matched_nodes = list(cur.fetchall())
            if not matched_nodes:
                return {"operation": op, "target": target, "matches": [], "message": "No matching code node found."}

            node_ids = [n["node_id"] for n in matched_nodes]

            if op == "callers":
                cur.execute(
                    """
                    SELECT e.edge_kind, e.scope, e.provenance_tag, e.confidence, e.evidence_span, e.properties,
                           n.node_id, n.name, n.source_path, n.line_start, n.line_end
                    FROM kg_edges e
                    JOIN kg_nodes n
                      ON n.project_id = e.project_id AND n.snapshot_id = e.snapshot_id AND n.node_id = e.src_node_id
                    WHERE e.project_id = %s AND e.snapshot_id = %s AND e.dst_node_id = ANY(%s)
                    LIMIT 40
                    """,
                    (project_id, snap_id, node_ids),
                )
                return _drop_inactive_rows({"operation": op, "matched_nodes": matched_nodes, "callers": list(cur.fetchall())}, keep_inactive)

            if op == "callees":
                cur.execute(
                    """
                    SELECT e.edge_kind, e.scope, e.provenance_tag, e.confidence, e.evidence_span, e.properties,
                           n.node_id, n.name, n.source_path, n.line_start, n.line_end
                    FROM kg_edges e
                    JOIN kg_nodes n
                      ON n.project_id = e.project_id AND n.snapshot_id = e.snapshot_id AND n.node_id = e.dst_node_id
                    WHERE e.project_id = %s AND e.snapshot_id = %s AND e.src_node_id = ANY(%s)
                    LIMIT 40
                    """,
                    (project_id, snap_id, node_ids),
                )
                return _drop_inactive_rows({"operation": op, "matched_nodes": matched_nodes, "callees": list(cur.fetchall())}, keep_inactive)

            if op == "affected":
                hops = max(1, min(int(depth), 4))
                cur.execute(
                    """
                    WITH RECURSIVE impacted(node_id, hop) AS (
                        SELECT unnest(%s::text[]), 0
                        UNION
                        SELECT e.src_node_id, i.hop + 1
                        FROM kg_edges e
                        JOIN impacted i ON e.dst_node_id = i.node_id
                        WHERE e.project_id = %s AND e.snapshot_id = %s AND i.hop < %s
                    )
                    SELECT DISTINCT n.node_id, n.node_kind, n.name, n.source_path,
                                    n.line_start, n.line_end, n.community_id, MIN(i.hop) AS min_hop
                    FROM impacted i
                    JOIN kg_nodes n
                      ON n.project_id = %s AND n.snapshot_id = %s AND n.node_id = i.node_id
                    WHERE i.hop > 0
                    GROUP BY n.node_id, n.node_kind, n.name, n.source_path, n.line_start, n.line_end, n.community_id
                    ORDER BY min_hop, n.source_path
                    LIMIT 60
                    """,
                    (node_ids, project_id, snap_id, hops, project_id, snap_id),
                )
                return _drop_inactive_rows({"operation": op, "matched_nodes": matched_nodes, "affected": list(cur.fetchall())}, keep_inactive)

            return {
                "error": (
                    f"Unknown graph operation '{operation}'. Use callers|callees|affected|community_members|communities"
                    f"|{'|'.join(WIRING_OPERATIONS)}|{'|'.join(LIST_OPERATIONS)}."
                )
            }


@sandboxed("query_facts")
def query_facts(
    project_id: str,
    query_type: str,
    filter_value: str = "",
    as_of_snapshot: int = 0,
) -> Dict[str, Any]:
    """
    Execute exact deterministic SQL queries for counting, listing, and structured lookups
    (never approximate counts with vector search).

    Args:
        project_id: Project slug.
        query_type: One of 'summary', 'sources', 'requirements', 'outline', 'endpoints', 'tech_stack', 'frameworks', 'conformance' (findings against approved framework rules), 'lint' (deterministic Magento defects:
            duplicate cron names, cron jobs with no default schedule, module-name case mismatches, plugin-name collisions with
            vendor plugins, no-op plugins, duplicated modules), 'files', 'modules', 'custom_modules', 'plugins', 'packages'.
            HOW MANY MODULES / PLUGINS / PACKAGES: use 'custom_modules' (code in app/code and app/design, with a per-vendor count),
            'plugins' (paid and free third-party composer plugins) or 'packages' (every composer package, with counts per tier).
            'modules' is NOT that: it lists graph clusters (communities of the code graph), which include framework and system groups.
            EXACT MAGENTO WIRING LISTS (use these for "how many" / "list all" / "which are disabled"; never count passages by hand):
            'observers' (events.xml <observer>), 'events' (distinct event names), 'di_plugins' (di.xml <plugin> declarations; NOT the
            composer 'plugins' above), 'preferences', 'cron_jobs', 'routes', 'webapi_routes', 'module_state' (the installed modules = every
            module app/etc/config.php lists, each with its state and config.php line, tier `not_indexed` when its vendor code is
            not in the KB; names seen in code but not installed are apart under `not_installed`, never list those as installed.
            Filter `vendor:Amasty` for one vendor. NOT the graph-cluster 'modules'),
            'disabled_modules' (modules set to 0 in app/etc/config.php, each with its config.php line). The result carries an exact
            `count`, `by_tier` (custom_module = project code vs vendor code), `by_module`, `items` with citations and the
            `disabled_modules` that were left out. filter_value accepts `tier:custom_module`, `module:Vendor_Module`, `scope:frontend`.
        filter_value: Optional substring filter (e.g., requirement ID 'REQ-001', category, or file path filter).
        as_of_snapshot: 0 (default) answers from the active snapshot. A snapshot id answers from that archived snapshot
            ("what did the endpoints look like then?"); supported for summary, endpoints, tech_stack, frameworks, conformance,
            requirements, files and modules.
    """
    if as_of_snapshot:
        from src.db.snapshot_archive import query_as_of

        try:
            return query_as_of(project_id, int(as_of_snapshot), query_type, filter_value)
        except FileNotFoundError as exc:
            return {"error": str(exc)}

    settings = get_settings()
    with get_connection(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT active_snapshot_id, active_embed_model FROM projects WHERE project_id = %s", (project_id,))
            proj = cur.fetchone()
            if not proj or not proj["active_snapshot_id"]:
                return {"error": f"No active snapshot for project '{project_id}'."}
            snap_id = int(proj["active_snapshot_id"])
            qt = query_type.lower().strip()
            flt = filter_value.strip()

            if qt == "summary":
                cur.execute("SELECT COUNT(*) AS cnt FROM sources WHERE project_id = %s", (project_id,))
                src_cnt = int(cur.fetchone()["cnt"])
                cur.execute(
                    "SELECT COUNT(*) AS cnt FROM knowledge_units WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL",
                    (project_id, snap_id),
                )
                unit_cnt = int(cur.fetchone()["cnt"])
                cur.execute(
                    "SELECT COUNT(*) AS cnt FROM requirements WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL",
                    (project_id, snap_id),
                )
                req_cnt = int(cur.fetchone()["cnt"])
                cur.execute(
                    "SELECT COUNT(*) AS cnt FROM kg_nodes WHERE project_id = %s AND snapshot_id = %s AND node_kind = 'file'",
                    (project_id, snap_id),
                )
                file_cnt = int(cur.fetchone()["cnt"])
                cur.execute(
                    "SELECT COUNT(DISTINCT community_id) AS cnt FROM kg_nodes WHERE project_id = %s AND snapshot_id = %s",
                    (project_id, snap_id),
                )
                mod_cnt = int(cur.fetchone()["cnt"])
                cur.execute(
                    "SELECT object_value FROM facts WHERE project_id = %s AND snapshot_id = %s AND fact_type = 'composer_manifest' AND valid_until IS NULL LIMIT 1",
                    (project_id, snap_id),
                )
                manifest = cur.fetchone()
                out = {
                    "project_id": project_id,
                    "active_snapshot_id": snap_id,
                    "active_embed_model": proj["active_embed_model"],
                    "counts": {
                        "sources": src_cnt,
                        "files": file_cnt,
                        "modules": mod_cnt,
                        "requirements": req_cnt,
                        "knowledge_units": unit_cnt,
                    },
                    "note": "counts.modules is the number of code-graph clusters, not Magento/composer modules.",
                }
                if manifest and isinstance(manifest["object_value"], dict):
                    out["composer_packages_by_tier"] = (manifest["object_value"].get("counts") or {})
                if proj.get("active_embed_model"):
                    out["embeddings"] = _embedding_status(cur, project_id, snap_id, proj["active_embed_model"], unit_cnt)
                return out

            if qt in {"custom_modules", "plugins", "packages"}:
                tiers = {"custom_modules": ("custom_module",), "plugins": ("paid_plugin", "free_plugin"), "packages": ()}[qt]
                where = """
                    FROM facts
                    WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL AND fact_type = 'composer_package'
                      AND (cardinality(%s::text[]) = 0 OR predicate = ANY(%s::text[]))
                      AND (%s = '' OR subject_key ILIKE %s OR predicate ILIKE %s)
                """
                params = (project_id, snap_id, list(tiers), list(tiers), flt, f"%{flt}%", f"%{flt}%")
                total = _count(cur, "SELECT COUNT(*) AS cnt " + where, params)
                cur.execute("SELECT predicate AS tier, COUNT(*) AS n " + where + " GROUP BY predicate ORDER BY n DESC", params)
                by_tier = {r["tier"]: int(r["n"]) for r in cur.fetchall()}
                cur.execute(
                    "SELECT subject_key, predicate, object_value, evidence_span, confidence_tag " + where + " ORDER BY subject_key LIMIT 300",
                    params,
                )
                rows = list(cur.fetchall())
                ledger = get_ledger()
                items = []
                by_vendor: Dict[str, int] = {}
                for r in rows:
                    ov = r["object_value"] if isinstance(r["object_value"], dict) else {}
                    name = r["subject_key"]
                    parts = name.split("/")
                    if ov.get("kind") in {"theme", "package"} and len(parts) > 1:
                        vendor = parts[1] if ov.get("kind") == "theme" else parts[0]  # theme: area/Vendor/theme; composer package: vendor/name
                    else:
                        vendor = name.split("_", 1)[0]
                    vendor = vendor.lower()  # Amasty_Checkout (app/code) and amasty/module-x (composer) are the same vendor
                    by_vendor[vendor] = by_vendor.get(vendor, 0) + 1
                    items.append({"name": name, "tier": r["predicate"], "kind": ov.get("kind"), "path": ov.get("path"), "enabled": ov.get("enabled"),
                                  "duplicate_paths": ov.get("duplicate_paths"), "evidence_span": r["evidence_span"]})
                    if ledger is not None:
                        ledger.add_citation_string(r.get("evidence_span"), origin="facts")
                result: Dict[str, Any] = {"count": total, "returned": len(items), "truncated": total > len(items), "by_tier": by_tier, qt: items}
                if qt == "custom_modules":
                    result["by_vendor"] = dict(sorted(by_vendor.items(), key=lambda kv: -kv[1]))
                    result["by_kind"] = {k: sum(1 for i in items if i["kind"] == k) for k in {i["kind"] for i in items}}
                    result["definition"] = (
                        "Custom = code that lives inside the project itself (app/code modules, app/design themes, composer path repositories). "
                        "It includes third-party extensions that were copied into app/code (Amasty, MageWorx, Bss...); use by_vendor to separate "
                        "the in-house vendor. Backup copies in dot-prefixed folders are counted once (see duplicate_paths)."
                    )
                return result

            if qt == "sources":
                cur.execute(
                    """
                    SELECT source_id, source_type, display_name, version_label,
                           parser_version, page_count, pages_passed_gates, quarantined_pages
                    FROM sources WHERE project_id = %s ORDER BY ingested_at DESC
                    """,
                    (project_id,),
                )
                return {"sources": list(cur.fetchall())}

            if qt == "requirements":
                like = f"%{flt}%"
                where = """
                    FROM requirements
                    WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL
                      AND (%s = '' OR req_uid ILIKE %s OR statement ILIKE %s OR title ILIKE %s OR category ILIKE %s)
                """
                params = (project_id, snap_id, flt, like, like, like, like)
                total = _count(cur, "SELECT COUNT(*) AS cnt " + where, params)
                cur.execute(
                    """
                    SELECT req_uid, source_id, category, status, title, statement,
                           section_anchor, pdf_page_start, pdf_page_end, evidence_unit_id
                    """
                    + where
                    + " ORDER BY req_uid LIMIT 60",
                    params,
                )
                rows = [dict(r) for r in cur.fetchall()]
                ledger = get_ledger()
                for r in rows:
                    if r.get("pdf_page_start"):
                        p_end = r.get("pdf_page_end") or r["pdf_page_start"]
                        r["citation"] = doc_citation(r["source_id"], r["pdf_page_start"], p_end)
                        if ledger is not None:
                            ledger.add_doc(r["source_id"], r["pdf_page_start"], p_end, origin="facts")
                return {
                    "count": total,
                    "returned": len(rows),
                    "truncated": total > len(rows),
                    "requirements": rows,
                }

            if qt == "outline":
                cur.execute(
                    """
                    SELECT node_id, section_number, title, level, page_start, page_end, summary
                    FROM outline_nodes
                    WHERE project_id = %s AND snapshot_id = %s
                      AND (%s = '' OR title ILIKE %s OR section_number ILIKE %s)
                    ORDER BY page_start, node_id
                    LIMIT 100
                    """,
                    (project_id, snap_id, flt, f"%{flt}%", f"%{flt}%"),
                )
                return {"outline": list(cur.fetchall())}

            if qt in {"endpoints", "tech_stack", "frameworks", "conformance", "lint"}:
                fts = {"endpoints": ["endpoint"], "tech_stack": ["tech_stack"], "frameworks": ["framework"],
                       "conformance": ["conformance_finding"], "lint": ["lint_finding"]}[qt]
                where = """
                    FROM facts
                    WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL AND fact_type = ANY(%s)
                      AND (%s = '' OR subject_key ILIKE %s OR predicate ILIKE %s OR evidence_span ILIKE %s)
                """
                params = (project_id, snap_id, fts, flt, f"%{flt}%", flt, f"%{flt}%")
                total = _count(cur, "SELECT COUNT(*) AS cnt " + where, params)
                cur.execute(
                    "SELECT subject_key, predicate, object_value, evidence_span, confidence_tag "
                    + where
                    + " ORDER BY subject_key LIMIT 100",
                    params,
                )
                rows = list(cur.fetchall())
                ledger = get_ledger()
                if ledger is not None:
                    for r in rows:
                        # evidence_span is a parser-written `path:line@commit` pointer
                        ledger.add_citation_string(r.get("evidence_span"), origin="facts")
                out_f: Dict[str, Any] = {"count": total, "returned": len(rows), "truncated": total > len(rows), qt: rows}
                if qt == "conformance":
                    cur.execute("SELECT COUNT(*) AS cnt FROM facts WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL AND fact_type = 'lint_finding'",
                                (project_id, snap_id))
                    n_lint = int(cur.fetchone()["cnt"])
                    if n_lint:
                        out_f["wiring_lint"] = f"{n_lint} deterministic wiring defects are listed separately: query_facts(project_id, 'lint')."
                if qt == "lint":
                    by_rule: Dict[str, int] = {}
                    cur.execute("SELECT subject_key, COUNT(*) AS n " + where + " GROUP BY subject_key ORDER BY n DESC", params)
                    for r in cur.fetchall():
                        by_rule[r["subject_key"]] = int(r["n"])
                    out_f["by_rule"] = by_rule
                    out_f["how_to_read"] = (
                        "lint.* rows are deterministic checks of the repository (src/ingestion/magento_lint.py): duplicate cron names, jobs "
                        "with no default schedule, module-name case mismatches, plugins that replace a vendor plugin by name, no-op plugins. "
                        "`predicate` is the severity. Report them as defects with their citation; filter_value takes a rule id, a "
                        "severity (error / warning / info) or a path."
                    )
                return out_f

            if qt == "files":
                where = """
                    FROM kg_nodes
                    WHERE project_id = %s AND snapshot_id = %s AND node_kind = 'file'
                      AND (%s = '' OR source_path ILIKE %s)
                """
                params = (project_id, snap_id, flt, f"%{flt}%")
                total = _count(cur, "SELECT COUNT(*) AS cnt " + where, params)
                cur.execute(
                    "SELECT source_path, community_id, line_end AS line_count, commit_sha "
                    + where
                    + " ORDER BY source_path LIMIT 200",
                    params,
                )
                rows = list(cur.fetchall())
                out_files: Dict[str, Any] = {"count": total, "returned": len(rows), "truncated": total > len(rows), "files": rows,
                                             "definition": "Indexed files (kg_nodes 'file'). Composer manifests and binary/asset files are not indexed."}
                if "/" in flt:  # a folder or module path: compare with the repository tree at the snapshot's commit
                    out_files.update(_repo_file_coverage(cur, project_id, snap_id, flt, {r["source_path"] for r in rows}, total))
                return out_files

            if qt == "modules":
                cur.execute(
                    """
                    SELECT community_id AS module,
                           COUNT(*) FILTER (WHERE node_kind = 'file') AS file_count,
                           COUNT(*) FILTER (WHERE node_kind <> 'file') AS symbol_count
                    FROM kg_nodes
                    WHERE project_id = %s AND snapshot_id = %s
                    GROUP BY community_id
                    ORDER BY symbol_count DESC
                    """,
                    (project_id, snap_id),
                )
                rows = list(cur.fetchall())
                return {"count": len(rows), "modules": rows}

            if qt in WIRING_LIST_KINDS:
                return wiring_list(cur, project_id, snap_id, qt, flt)

            return {
                "error": (
                    f"Unknown query_type '{query_type}'. "
                    "Use: summary | sources | requirements | outline | endpoints | tech_stack | frameworks | conformance | lint | files | modules | custom_modules | plugins | packages | "
                    + " | ".join(WIRING_LIST_KINDS) + ". "
                    "For any other exact count or list, call ask_data(project_id, question)."
                )
            }
