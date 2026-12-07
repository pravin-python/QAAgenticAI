from __future__ import annotations

import hashlib
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from src.frameworks.detector import describe_value
from src.ingestion.api_contract_extractor import render_contract_sections
from src.ingestion.qa_wiki import build_qa_matrix, frontmatter_lines, module_qa_profile, render_extra_pages
from src.providers.llm import BaseLLMClient

_INLINE_OK = re.compile(r"[^A-Za-z0-9_.\-/@:+^~=<>, ()\[\]]")


def safe_inline(value: Any, limit: int = 80, words: int = 4) -> str:
    """One short line made only of name-like characters, at most `words` words: no backticks, markdown, newlines
    or sentences of prose survive, so text taken from a repository cannot carry an instruction into the
    always-loaded overview."""
    text = _INLINE_OK.sub("", re.sub(r"\s+", " ", str(value))).strip()
    return " ".join(text.split()[:words])[:limit]


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _ensure_git_repo(wiki_dir: Path) -> None:
    wiki_dir.mkdir(parents=True, exist_ok=True)
    if not (wiki_dir / ".git").exists():
        subprocess.run(["git", "init"], cwd=str(wiki_dir), capture_output=True, text=True)
        subprocess.run(["git", "config", "user.email", "kb-compiler@local"], cwd=str(wiki_dir), capture_output=True)
        subprocess.run(["git", "config", "user.name", "KB Wiki Compiler"], cwd=str(wiki_dir), capture_output=True)


def _git_commit_wiki(wiki_dir: Path, message: str) -> Optional[str]:
    _ensure_git_repo(wiki_dir)
    subprocess.run(["git", "add", "."], cwd=str(wiki_dir), capture_output=True, text=True)
    diff = subprocess.run(["git", "status", "--porcelain"], cwd=str(wiki_dir), capture_output=True, text=True)
    if diff.stdout.strip():
        subprocess.run(["git", "commit", "-m", message], cwd=str(wiki_dir), capture_output=True, text=True)
    rev = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(wiki_dir), capture_output=True, text=True)
    return rev.stdout.strip() if rev.returncode == 0 else None


def verify_entities_against_graph(markdown_text: str, known_entities: Set[str]) -> Tuple[bool, List[str]]:
    """
    Deterministic ETF-style entity-existence check:
    inspects backticked code identifiers (`FooService`, `src/auth.py`) and flags ungrounded ones.
    """
    candidates = re.findall(r"`([A-Za-z_][A-Za-z0-9_./:-]{2,})`", markdown_text)
    ungrounded: List[str] = []
    lowered_known = {e.lower() for e in known_entities}
    for cand in candidates:
        base = cand.split(":")[0].split("@")[0]
        if base.lower() in lowered_known:
            continue
        if any(base.lower() in k for k in lowered_known):
            continue
        if "/" in base or "." in base or "_" in base or (any(c.isupper() for c in base[1:])):
            ungrounded.append(cand)
    dedup = sorted(set(ungrounded))
    return len(dedup) == 0, dedup


class WikiCompiler:
    """
    Compiles deterministic + verified Markdown wiki pages under data/wiki/<project_id>/
    adopting the llm-wiki-compiler layout (PROJECT_OVERVIEW.md <=200 lines, INDEX.md, schema.md,
    log.md, sources/, outline/, modules/, requirements/).
    """

    def __init__(self, wiki_dir: Path, llm_client: Optional[BaseLLMClient] = None) -> None:
        self.wiki_dir = wiki_dir
        self.llm = llm_client
        _ensure_git_repo(self.wiki_dir)

    def _write_file(self, rel_path: str, content: str) -> Path:
        full = self.wiki_dir / rel_path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
        return full

    def ensure_schema(self) -> None:
        schema_path = self.wiki_dir / "schema.md"
        if schema_path.exists():
            return
        self._write_file(
            "schema.md",
            """# Knowledge Wiki Schema

## Grounding Rules
1. Wiki pages (`modules/`, `outline/`, `requirements/`) are **navigation aids**, never final citation authorities.
2. Final answers MUST cite raw spans (`[path:line_start-line_end@commit]` or `[BRD:pX-Y]`).
3. Sections carry provenance tags: `[EXTRACTED]`, `[INFERRED]`, or `[HUMAN_VERIFIED]`.
4. `PROJECT_OVERVIEW.md` stays strictly under 200 lines.

## Folder Map (14-Artifact Tri-Store Wiki)
- `PROJECT_OVERVIEW.md`: Compact entry point (stack, structure, tools; strictly <=200 lines)
- `INDEX.md`: 1-line catalog of every compiled article and status
- `schema.md`: Mandatory section rules, frontmatter conventions, provenance tags
- `log.md`: Append-only audit log of snapshot publishes, syncs, and QA events
- `sources/`: One metadata card per ingested Git repo, BRD, or book
- `outline/`: PageIndex ToC trees for BRDs/documents with page ranges
- `architecture/`: System topology, API catalog, tech stack, data models
- `modules/`: One article per code community with `derived_from` hashes
- `workflows/`: End-to-end execution flows (Endpoint -> Handler -> Callees)
- `requirements/`: Atomic BRD `REQ-*` specifications with page citations
- `concepts/`: Cross-module patterns, glossary, and book worked examples
- `tasks/`: Engineering/QA tasks linked to `REQ-*`, PRs, and commits
- `decisions/`: Architecture Decision Records (ADRs)
- `lessons/`: Scoped root-cause & fix learnings from QA runs (never auto-appended to overview)
""",
        )

    def ensure_living_memory_scaffolds(self) -> None:
        """Initialize Phase 1.5/2 living-memory folders cleanly without polluting PROJECT_OVERVIEW.md."""
        scaffolds = {
            "concepts/_README.md": (
                "# Concepts & Worked Examples\n\n"
                "Cross-module domain concepts and reference-book worked solutions.\n"
                "Every article MUST cite raw source pages or code spans.\n"
                "Approved chat answers land here too (`qa_kb.py approve-concept`); each was re-verified against source.\n"
            ),
            "tasks/_README.md": (
                "# Engineering & QA Tasks\n\n"
                "Managed by the deterministic living-memory pipeline (`qa_kb.py record-task`).\n"
                "Each file links a task ID to `REQ-*` IDs, commits, and verification status.\n"
            ),
            "decisions/_README.md": (
                "# Architecture Decision Records (ADRs)\n\n"
                "Managed via `qa_kb.py record-decision`. Captures context, decision, and consequences.\n"
            ),
            "lessons/_README.md": (
                "# QA Lessons Learned (Scoped by Module)\n\n"
                "Managed via `qa_kb.py record-lesson`. Loaded on demand when touching a module —\n"
                "never auto-appended to `PROJECT_OVERVIEW.md`.\n"
            ),
        }
        for rel, text in scaffolds.items():
            target = self.wiki_dir / rel
            if not target.exists():
                self._write_file(rel, text)

    def append_log(self, event_line: str) -> None:
        log_path = self.wiki_dir / "log.md"
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        header = "# Knowledge Base Event Log\n\n" if not log_path.exists() else ""
        with log_path.open("a", encoding="utf-8") as f:
            f.write(f"{header}- `{ts}` — {event_line}\n")

    def write_source_card(self, source: Dict[str, Any]) -> str:
        safe_id = re.sub(r"[^a-zA-Z0-9_-]+", "_", source["source_id"])
        rel = f"sources/{safe_id}.md"
        body = f"""---
id: {source['source_id']}
type: source
source_type: {source['source_type']}
version: {source['version_label']}
sha256: {source['content_sha256']}
parser: {source.get('parser_name') or 'n/a'} ({source.get('parser_version') or 'n/a'})
trust_tier: {source.get('trust_tier', 'raw_authoritative')}
---

# Source: {source['display_name']}

- **Type:** `{source['source_type']}`
- **URI:** `{source['uri']}`
- **Version / Commit:** `{source['version_label']}`
- **SHA-256:** `{source['content_sha256']}`
- **Pages:** {source.get('page_count') or 'N/A'} (Passed Gates: {source.get('pages_passed_gates') or 'N/A'})
- **Quarantined Pages:** {source.get('quarantined_pages') or []}
"""
        self._write_file(rel, body)
        return rel

    def compile_code_modules(
        self,
        project_id: str,
        snapshot_id: int,
        commit_sha: str,
        nodes: List[Dict[str, Any]],
        edges: List[Dict[str, Any]],
        communities: Dict[str, List[str]],
        use_llm: bool = False,
        only_communities: Optional[Set[str]] = None,
        max_llm_retries: int = 2,
    ) -> List[Dict[str, Any]]:
        """
        Compile one Markdown article per code community and verify entities deterministically.
        Implements Agent 4 <-> Agent 5 retry loop (max 2 retries) when ETF entity verification fails.
        When `only_communities` is provided (Agent 6 incremental sync), untouched module files are reused.
        """
        node_by_id = {n["node_id"]: n for n in nodes}
        known_entities: Set[str] = set()
        for n in nodes:
            known_entities.add(n["name"])
            if n.get("source_path"):
                known_entities.add(n["source_path"])
                known_entities.add(Path(n["source_path"]).name)

        wiki_chunks: List[Dict[str, Any]] = []
        for comm_slug, member_ids in sorted(communities.items()):
            if comm_slug == "external":
                continue  # stubs for classes outside the repository: not a module of this project
            safe_slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", comm_slug).strip("_") or "root"
            rel_path = f"modules/{safe_slug}.md"
            existing_file = self.wiki_dir / rel_path

            # Agent 6 incremental reuse: skip recompilation for unaffected communities
            if only_communities is not None and comm_slug not in only_communities and existing_file.exists():
                content = existing_file.read_text(encoding="utf-8", errors="replace")
                status = "verified" if "status: verified" in content[:500] else "draft"
                uid = f"u_wiki_{_sha256(f'{project_id}:{rel_path}')[:18]}"
                prefix = f"Wiki Module Article: {rel_path} (status: {status})"
                wiki_chunks.append(
                    {
                        "unit_id": uid,
                        "project_id": project_id,
                        "snapshot_id": snapshot_id,
                        "source_id": f"wiki:{project_id}",
                        "unit_type": "wiki_chunk",
                        "symbol_or_path": rel_path,
                        "heading_path": f"modules/{safe_slug}",
                        "content": content[:8000],
                        "context_prefix": prefix,
                        "indexed_text": f"{prefix}\n{content[:8000]}",
                        "content_sha256": _sha256(content),
                        "commit_sha": commit_sha,
                        "parser_version": "wiki-compiler:1.5",
                        "is_generated": True,
                        "trust_tier": "derived_verified" if status == "verified" else "derived_draft",
                        "metadata": {"wiki_file": rel_path, "module": comm_slug, "reused": True},
                    }
                )
                continue

            member_nodes = [node_by_id[m] for m in member_ids if m in node_by_id]
            files = sorted({n["source_path"] for n in member_nodes if n.get("source_path")})
            symbols = [n for n in member_nodes if n["node_kind"] != "file"]
            derived_hashes = [
                f"  - {{path: {n['source_path']}, symbol: {n['name']}, body_hash: {n['body_sha256'][:12]}, callers_hash: {n['callers_sha256'][:12]}, commit: {commit_sha[:10]}}}"
                for n in symbols[:25]
            ]

            outgoing = [
                e for e in edges
                if e["src_node_id"] in member_ids and e["dst_node_id"] not in member_ids
            ][:15]
            talks_to = [
                f"- `{node_by_id[e['src_node_id']]['name']}` --{e['edge_kind']} ({e['provenance_tag']})--> `{node_by_id[e['dst_node_id']]['name']}` [{e['evidence_span']}]"
                for e in outgoing
                if e["src_node_id"] in node_by_id and e["dst_node_id"] in node_by_id
            ]

            summary_section = f"[EXTRACTED] Contains {len(files)} files and {len(symbols)} parsed code symbols in `{comm_slug}`."
            status = "verified"

            if use_llm and self.llm and symbols:
                prompt_lines = "\n".join(
                    f"- {n['node_kind']} `{n['name']}` at `{n['source_path']}:{n['line_start']}-{n['line_end']}@{commit_sha[:10]}`"
                    for n in symbols[:25]
                )
                base_prompt = (
                    f"Write a concise 3-5 sentence architectural summary for module `{comm_slug}` "
                    f"using ONLY these verified symbols and file paths. Cite exact `path:line` spans.\n\n"
                    f"{prompt_lines}"
                )
                ungrounded: List[str] = []
                draft = ""
                for attempt in range(max_llm_retries + 1):
                    prompt = base_prompt
                    if attempt > 0 and ungrounded:
                        prompt += (
                            f"\n\nPREVIOUS DRAFT REJECTED BY VERIFIER. "
                            f"Remove these ungrounded identifiers not found in the code graph: {', '.join(ungrounded[:10])}. "
                            f"Use ONLY identifiers from the verified list above."
                        )
                    try:
                        draft = self.llm.complete(
                            prompt=prompt,
                            system_prompt="You are a strict technical documentation compiler. Never invent symbols or files.",
                            max_tokens=700,
                        )
                    except Exception:
                        draft = ""
                        break
                    if not draft:
                        break
                    passed, ungrounded = verify_entities_against_graph(draft, known_entities)
                    if passed:
                        summary_section = f"[INFERRED - ENTITY VERIFIED]\n{draft}"
                        status = "verified"
                        break
                else:
                    if draft:
                        status = "draft"
                        summary_section = (
                            f"[INFERRED - UNGROUNDED ENTITIES FLAGGED AFTER {max_llm_retries} RETRIES: "
                            f"{', '.join(ungrounded[:5])}]\n{draft}"
                        )

            sym_list_md = "\n".join(
                f"- `{n['node_kind']}` `{n['name']}` (`{n['source_path']}:{n['line_start']}-{n['line_end']}@{commit_sha[:10]}`)"
                for n in symbols[:40]
            ) or "- (File-level assets only)"
            file_list_md = "\n".join(f"- `{f}`" for f in files[:40]) or "- None"
            talks_md = "\n".join(talks_to) or "- No external module calls detected"
            front_hashes = "\n".join(derived_hashes) if derived_hashes else "  []"

            profile = module_qa_profile(member_nodes)
            _qa_rows, qa_section = build_qa_matrix(safe_slug, member_nodes, edges, node_by_id, commit_sha)
            content = f"""---
id: mod-{safe_slug}
project_id: {project_id}
snapshot_id: {snapshot_id}
type: module
status: {status}
commit: {commit_sha}
{frontmatter_lines(profile)}derived_from:
{front_hashes}
---

# Module: {comm_slug}

## Purpose
{summary_section}

## Key Symbols [EXTRACTED]
{sym_list_md}

## Talks To [EXTRACTED / INFERRED]
{talks_md}

## Source Files [EXTRACTED]
{file_list_md}

{qa_section}"""
            self._write_file(rel_path, content)
            uid = f"u_wiki_{_sha256(f'{project_id}:{rel_path}')[:18]}"
            prefix = f"Wiki Module Article: {rel_path} (status: {status})"
            wiki_chunks.append(
                {
                    "unit_id": uid,
                    "project_id": project_id,
                    "snapshot_id": snapshot_id,
                    "source_id": f"wiki:{project_id}",
                    "unit_type": "wiki_chunk",
                    "symbol_or_path": rel_path,
                    "heading_path": f"modules/{safe_slug}",
                    "content": content[:8000],
                    "context_prefix": prefix,
                    "indexed_text": f"{prefix}\n{content[:8000]}",
                    "content_sha256": _sha256(content),
                    "commit_sha": commit_sha,
                    "parser_version": "wiki-compiler:1.5",
                    "is_generated": True,
                    "trust_tier": "derived_verified" if status == "verified" else "derived_draft",
                    "metadata": {"wiki_file": rel_path, "module": comm_slug},
                }
            )
        return wiki_chunks

    def compile_architecture_and_workflows(
        self,
        project_id: str,
        snapshot_id: int,
        commit_sha: str,
        nodes: List[Dict[str, Any]],
        edges: List[Dict[str, Any]],
        facts: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """
        Deterministically compile Phase 1.5 `architecture/` and `workflows/` articles
        directly from extracted facts, classes, and call-graph edges (zero LLM tokens).
        """
        wiki_chunks: List[Dict[str, Any]] = []
        node_by_id = {n["node_id"]: n for n in nodes}

        def _emit_chunk(rel_path: str, heading: str, content: str) -> None:
            self._write_file(rel_path, content)
            uid = f"u_wiki_{_sha256(f'{project_id}:{rel_path}')[:18]}"
            prefix = f"Wiki Article: {rel_path} (status: verified)"
            wiki_chunks.append(
                {
                    "unit_id": uid,
                    "project_id": project_id,
                    "snapshot_id": snapshot_id,
                    "source_id": f"wiki:{project_id}",
                    "unit_type": "wiki_chunk",
                    "symbol_or_path": rel_path,
                    "heading_path": heading,
                    "content": content[:8000],
                    "context_prefix": prefix,
                    "indexed_text": f"{prefix}\n{content[:8000]}",
                    "content_sha256": _sha256(content),
                    "commit_sha": commit_sha,
                    "parser_version": "wiki-compiler:1.5",
                    "is_generated": True,
                    "trust_tier": "derived_verified",
                    "metadata": {"wiki_file": rel_path},
                }
            )

        # 1. architecture/TECH_STACK.md
        stack_facts = [f for f in facts if f.get("fact_type") in {"tech_stack", "build_test", "deployment", "framework"}]
        stack_rows = [
            f"| `{f['subject_key']}` | `{f['fact_type']}` | {str(f['object_value']).replace('|', '/')[:160]} | `{f['evidence_span']}` |"
            for f in stack_facts[:100]
        ] or ["| (none detected) | - | - | - |"]
        tech_md = (
            f"---\nid: arch-tech-stack\nproject_id: {project_id}\nsnapshot_id: {snapshot_id}\n"
            f"type: architecture\nstatus: verified\ncommit: {commit_sha}\n---\n\n"
            f"# Technology Stack & Manifests [EXTRACTED]\n\n"
            f"| Subject | Kind | Value | Evidence |\n| :--- | :--- | :--- | :--- |\n"
            + "\n".join(stack_rows)
            + "\n"
        )
        _emit_chunk("architecture/TECH_STACK.md", "architecture/TECH_STACK", tech_md)

        # 2. architecture/API_CATALOG.md
        ep_facts = [f for f in facts if f.get("fact_type") == "endpoint"]
        ep_rows = []
        for f in ep_facts[:200]:
            val = f.get("object_value") or {}
            handler = val.get("handler", "-") if isinstance(val, dict) else str(val)
            ep_rows.append(
                f"| `{f['subject_key']}` | `{handler}` | `{f['evidence_span']}` |"
            )
        if not ep_rows:
            ep_rows = ["| (no HTTP endpoints detected) | - | - |"]
        api_md = (
            f"---\nid: arch-api-catalog\nproject_id: {project_id}\nsnapshot_id: {snapshot_id}\n"
            f"type: architecture\nstatus: verified\ncommit: {commit_sha}\n---\n\n"
            f"# API Endpoint Catalog [EXTRACTED]\n\n"
            f"| Endpoint | Handler | Evidence |\n| :--- | :--- | :--- |\n"
            + "\n".join(ep_rows)
            + "\n"
            + "\n".join(render_contract_sections(facts))  # Phase 5C: OpenAPI / GraphQL / Postman contracts and returned status codes
            + "\n"
        )
        _emit_chunk("architecture/API_CATALOG.md", "architecture/API_CATALOG", api_md)

        # 3. architecture/DATA_MODELS.md
        classes = [n for n in nodes if n.get("node_kind") in {"class", "php_class", "php_interface", "php_trait", "php_enum"}]
        cls_rows = [
            f"| `{c['name']}` | `{c.get('community_id') or '-'}` | `{c['source_path']}:{c['line_start']}-{c['line_end']}@{commit_sha[:10]}` |"
            for c in sorted(classes, key=lambda x: (x.get("source_path") or "", x.get("line_start") or 0))[:200]
        ] or ["| (no classes extracted) | - | - |"]
        models_md = (
            f"---\nid: arch-data-models\nproject_id: {project_id}\nsnapshot_id: {snapshot_id}\n"
            f"type: architecture\nstatus: verified\ncommit: {commit_sha}\n---\n\n"
            f"# Classes & Data Models [EXTRACTED]\n\n"
            f"| Class / Type | Community | Span |\n| :--- | :--- | :--- |\n"
            + "\n".join(cls_rows)
            + "\n"
        )
        _emit_chunk("architecture/DATA_MODELS.md", "architecture/DATA_MODELS", models_md)

        # 4. workflows/EXECUTION_FLOWS.md (trace endpoint -> handler -> callees from kg_edges)
        outgoing_calls: Dict[str, List[Dict[str, Any]]] = {}
        for e in edges:
            if e.get("edge_kind") in {"calls", "imports"}:
                outgoing_calls.setdefault(e["src_node_id"], []).append(e)

        flow_lines = [
            f"---\nid: wf-execution-flows\nproject_id: {project_id}\nsnapshot_id: {snapshot_id}\n"
            f"type: workflow\nstatus: verified\ncommit: {commit_sha}\n---\n",
            "# Execution Flows [EXTRACTED / INFERRED]",
            "",
        ]
        # Prefer endpoint handlers; fall back to highest out-degree functions
        entry_nodes: List[Tuple[str, Dict[str, Any]]] = []
        if ep_facts:
            name_lookup = {n["name"]: n for n in nodes if n.get("node_kind") != "file"}
            for ef in ep_facts[:30]:
                val = ef.get("object_value") or {}
                h_str = val.get("handler", "") if isinstance(val, dict) else ""
                h_name = h_str.split("::")[-1] if "::" in h_str else h_str
                if h_name in name_lookup:
                    entry_nodes.append((ef["subject_key"], name_lookup[h_name]))
        if not entry_nodes:
            ranked = sorted(
                (n for n in nodes if n.get("node_kind") in {"function", "method", "php_method", "php_function"}),
                key=lambda n: len(outgoing_calls.get(n["node_id"], [])),
                reverse=True,
            )[:15]
            entry_nodes = [(n["name"], n) for n in ranked if outgoing_calls.get(n["node_id"])]

        if not entry_nodes:
            flow_lines.append("- No multi-hop execution call chains extracted yet.")
        else:
            for label, start_node in entry_nodes:
                flow_lines.append(
                    f"## Flow: `{label}` (`{start_node['source_path']}:{start_node['line_start']}-{start_node['line_end']}@{commit_sha[:10]}`)"
                )
                hop1 = outgoing_calls.get(start_node["node_id"], [])[:10]
                if not hop1:
                    flow_lines.append("- Leaf handler (no internal call edges recorded).")
                for e1 in hop1:
                    dst1 = node_by_id.get(e1["dst_node_id"])
                    if not dst1:
                        continue
                    flow_lines.append(
                        f"- `{start_node['name']}` --{e1['edge_kind']}--> `{dst1['name']}` [{e1['evidence_span']}]"
                    )
                    for e2 in outgoing_calls.get(dst1["node_id"], [])[:5]:
                        dst2 = node_by_id.get(e2["dst_node_id"])
                        if dst2 and dst2["node_id"] != start_node["node_id"]:
                            flow_lines.append(
                                f"  - `{dst1['name']}` --{e2['edge_kind']}--> `{dst2['name']}` [{e2['evidence_span']}]"
                            )
                flow_lines.append("")

        _emit_chunk("workflows/EXECUTION_FLOWS.md", "workflows/EXECUTION_FLOWS", "\n".join(flow_lines))

        # Phase 5C / 5E pages: schema and state machines, validation rules, test environment, hotspots, composer manifest and plugin docs
        for rel, content in sorted(render_extra_pages(project_id, snapshot_id, commit_sha, facts).items()):
            _emit_chunk(rel, rel[:-3], content)
        return wiki_chunks

    def compile_brd_wiki(
        self,
        source_id: str,
        brd_name: str,
        version_label: str,
        outline_nodes: List[Dict[str, Any]],
        requirements: List[Dict[str, Any]],
    ) -> Tuple[str, str]:
        """Write PageIndex outline/<brd>.md and requirements/<brd>_requirements.md."""
        safe_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", Path(brd_name).stem).strip("_") or "brd"
        outline_rel = f"outline/{safe_name}_{version_label}.md"
        outline_lines = [f"# Outline: {brd_name} ({version_label})\n"]
        for node in outline_nodes:
            indent = "  " * max(0, node["level"] - 1)
            prange = (
                f"p.{node['page_start']}"
                if node["page_start"] == node["page_end"]
                else f"pp.{node['page_start']}-{node['page_end']}"
            )
            outline_lines.append(f"{indent}- **{node['section_number']} {node['title']}** ({prange})")
        self._write_file(outline_rel, "\n".join(outline_lines) + "\n")

        req_rel = f"requirements/{safe_name}_{version_label}_reqs.md"
        req_lines = [
            f"# Requirements Extracted from {brd_name} ({version_label})\n",
            "| Requirement ID | Category | Pages | Section | Statement |",
            "| :--- | :--- | :--- | :--- | :--- |",
        ]
        for r in requirements[:500]:
            prange = (
                f"p.{r['pdf_page_start']}"
                if r["pdf_page_start"] == r["pdf_page_end"]
                else f"pp.{r['pdf_page_start']}-{r['pdf_page_end']}"
            )
            stmt = r["statement"].replace("|", "\\|").replace("\n", " ")[:220]
            req_lines.append(
                f"| `{r['req_uid']}` | {r['category']} | {prange} | {r['section_anchor']} | {stmt} |"
            )
        self._write_file(req_rel, "\n".join(req_lines) + "\n")
        return outline_rel, req_rel

    def rebuild_index_and_overview(
        self,
        project_id: str,
        snapshot_id: int,
        sources: List[Dict[str, Any]],
        facts: List[Dict[str, Any]],
        req_count: int,
        module_count: int,
    ) -> Optional[str]:
        """
        Deterministically rebuild INDEX.md and PROJECT_OVERVIEW.md (strictly <= 200 lines)
        and commit the wiki snapshot to Git.
        """
        self.ensure_schema()
        self.ensure_living_memory_scaffolds()

        # Build INDEX.md
        md_files = sorted(
            p.relative_to(self.wiki_dir).as_posix()
            for p in self.wiki_dir.rglob("*.md")
            if ".git" not in p.parts and p.name not in {"INDEX.md", "log.md"}
        )
        index_lines = [
            f"# Knowledge Index — `{project_id}` (Snapshot `{snapshot_id}`)\n",
            "| Path | Type |",
            "| :--- | :--- |",
        ]
        for rel in md_files:
            kind = rel.split("/")[0] if "/" in rel else "root"
            index_lines.append(f"| `{rel}` | {kind} |")
        self._write_file("INDEX.md", "\n".join(index_lines) + "\n")

        # Build compact PROJECT_OVERVIEW.md (strictly <= 200 lines)
        # The overview sits in the agents' system prompt, so it is built from facts only: names and
        # versions pass through `safe_inline`, and free text from the repository (npm script commands,
        # package descriptions, README lines) is never copied into it.
        source_bullets = [
            f"- `{safe_inline(s['source_type'], 20)}`: **{safe_inline(s['display_name'], 80)}** (`{safe_inline(s['version_label'], 20)}`)"
            for s in sources[:15]
        ] or ["- No sources ingested yet"]

        stack_bullets = []
        for f in facts:
            if f["fact_type"] in {"tech_stack", "build_test", "deployment"}:
                value = f["object_value"]
                if f["fact_type"] == "build_test" and isinstance(value, dict):
                    val = "scripts: " + ", ".join(safe_inline(k, 30) for k in list(value)[:12])  # script names only, never the commands
                elif isinstance(value, (list, tuple)):
                    val = ", ".join(safe_inline(v, 40) for v in value[:12])
                else:
                    val = safe_inline(value, 140)
                stack_bullets.append(f"- `{safe_inline(f['subject_key'], 60)}` ({safe_inline(f['predicate'], 40)}): {val} [{safe_inline(f['evidence_span'], 80)}]")

        framework_bullets = [
            describe_value(f["object_value"], f["evidence_span"])
            for f in facts
            if f["fact_type"] == "framework" and isinstance(f.get("object_value"), dict)
        ]

        overview_lines = [
            f"# Project Overview: {project_id}",
            "",
            f"- **Active Snapshot:** `{snapshot_id}`",
            f"- **Compiled Code Modules:** {module_count}",
            f"- **Extracted BRD Requirements:** {req_count}",
            "",
            "## Ingested Sources",
            *source_bullets,
            "",
            *(["## Framework [EXTRACTED]", *framework_bullets[:6], ""] if framework_bullets else []),
            "## Detected Stack & Config Facts [EXTRACTED]",
            *(stack_bullets[:20] or ["- Run `ingest-repo` to populate deterministic stack facts"]),
            "",
            "## Wiki Navigation",
            "- `INDEX.md` — Catalog of all compiled articles",
            "- `outline/` — BRD Table-of-Contents trees with page ranges",
            "- `architecture/` — API catalog, tech stack, data models",
            "- `modules/` — Code subsystem summaries (navigation aids only)",
            "- `workflows/` — End-to-end call chains (Endpoint -> Handler -> Callees)",
            "- `customizations/` — Framework wiring: overrides, plugins, observers, routes, templates, frontend",
            "- `requirements/` — Extracted `REQ-*` tables",
            "- `tasks/`, `decisions/`, `lessons/` — Living engineering memory (load on demand)",
            "",
            "## Agent Grounding Rules (Mandatory)",
            "1. Use `search` first (it internally runs BM25 + symbol + vector + reranking).",
            "2. Use `graph` for callers/callees/affected blast-radius queries.",
            "3. Use `query_facts` for exact counts or lists (endpoints, requirements, modules).",
            "4. Use `read_source` before making any factual claim; cite raw `file:line@commit` or `BRD p.X`.",
            "5. If evidence is missing, respond with `No evidence found in the knowledge base`.",
        ]
        # Hard cap at 200 lines per Anthropic/OpenAI context-engineering findings
        self._write_file("PROJECT_OVERVIEW.md", "\n".join(overview_lines[:195]) + "\n")

        return _git_commit_wiki(self.wiki_dir, f"Publish snapshot {snapshot_id} for {project_id}")
