from __future__ import annotations

"""
Run the Framework Knowledge Agent end to end:

  detect (code)  ->  pack reuse check (code)  ->  ADK research fan-out (LLM agents)
  ->  parse the synthesizer's proposal (code)  ->  verify quotes against stored pages (code)
  ->  write the pack (code)  ->  index it for search (code)

Rules stay `proposed` until a person approves them (`qa_kb.py framework-approve`).
"""

import asyncio
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from src.config import AppSettings, get_settings
from src.frameworks.detector import FrameworkFact, detect_frameworks
from src.frameworks.pack import parse_draft, pack_is_usable, verify_draft, write_pack
from src.frameworks.pack_index import index_pack
from src.frameworks.registry import get_seed, major_minor, pack_dir, pack_id, pages_dir
from src.frameworks.snapshots import Fetcher, SnapshotStore


def detect_for_repo(repo_dir: Path) -> List[FrameworkFact]:
    return detect_frameworks(Path(repo_dir))


def resolve_fact(framework: str, version: Optional[str], repo_dir: Optional[Path] = None) -> FrameworkFact:
    """Use the detector's fact when a repo is given; otherwise build one from the arguments."""
    if repo_dir:
        for f in detect_frameworks(Path(repo_dir)):
            if f.framework == framework and (version is None or major_minor(f.version) == major_minor(version)):
                return f
    seed = get_seed(framework)
    return FrameworkFact(framework=framework, display=seed.display_name if seed else framework, version=version)


async def _run_pipeline(pipeline: Any, brief: str) -> Dict[str, Any]:
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.genai import types

    service = InMemorySessionService()
    app_name, user_id, session_id = "qa_framework_research", "framework-agent", f"fw_{uuid.uuid4().hex[:10]}"
    await service.create_session(app_name=app_name, user_id=user_id, session_id=session_id)
    runner = Runner(agent=pipeline, app_name=app_name, session_service=service)
    authors: List[str] = []
    message = types.Content(role="user", parts=[types.Part(text=brief)])
    async for event in runner.run_async(user_id=user_id, session_id=session_id, new_message=message):
        author = getattr(event, "author", None)
        if author and author not in authors:
            authors.append(author)
    session = await service.get_session(app_name=app_name, user_id=user_id, session_id=session_id)
    return {"state": dict(session.state) if session else {}, "agents": authors}


def build_framework_pack(
    framework: str,
    version: Optional[str] = None,
    repo_dir: Optional[Path] = None,
    force: bool = False,
    provider_name: Optional[str] = None,
    researcher_model_name: Optional[str] = None,
    writer_model_name: Optional[str] = None,
    model_override: Any = None,
    fetcher: Optional[Fetcher] = None,
    topics: Optional[List[str]] = None,
    skip_embeddings: bool = False,
    settings: Optional[AppSettings] = None,
    max_age_days: int = 90,
) -> Dict[str, Any]:
    from qa_agent.framework_team.agents import build_framework_research_pipeline

    settings = settings or get_settings()
    seed = get_seed(framework, settings)
    if seed is None:
        raise ValueError(
            f"No seed list for framework '{framework}'. A person must add its official domains first "
            f"(registry.py or <DATA_DIR>/framework_seeds.yaml); research never discovers 'official' sites by itself."
        )
    fact = resolve_fact(framework, version, repo_dir)
    ver = major_minor(fact.version or version)
    pdir = pack_dir(framework, ver, settings)

    if not force and pack_is_usable(pdir, max_age_days=max_age_days):
        return {"status": "reused", "pack_dir": str(pdir), "pack_project_id": pack_id(framework, ver), "message": "A verified, fresh pack already exists; no research was run."}

    store = SnapshotStore(pages_dir(framework, ver, settings), seed, fetcher=fetcher)
    pipeline = build_framework_research_pipeline(
        fact, seed, store,
        provider_name=provider_name, researcher_model_name=researcher_model_name,
        writer_model_name=writer_model_name, model_override=model_override, topics=topics,
    )
    brief = f"Build the {seed.display_name} {ver} framework pack. Follow your instructions."
    outcome = asyncio.run(_run_pipeline(pipeline, brief))
    state = outcome["state"]

    draft, parse_errors = parse_draft(str(state.get("pack_draft_json", "")))
    report = verify_draft(draft, store)
    report.errors = parse_errors + report.errors
    report.ok = report.ok and not parse_errors
    write_pack(pdir, framework, ver, draft, report, store, model_note=",".join(outcome["agents"][:3]))
    (pdir / "report.md").write_text(str(state.get("framework_report", "")), encoding="utf-8")

    indexed = index_pack(framework, ver, store, skip_embeddings=skip_embeddings, settings=settings)
    return {
        "status": "verified" if report.ok else "draft",
        "pack_dir": str(pdir),
        "pack_project_id": pack_id(framework, ver),
        "agents_run": outcome["agents"],
        "pages_stored": len(store.snapshots()),
        "verify": report.counts,
        "errors": report.errors[:20],
        "indexed": indexed,
        "next": "Review rules.yaml, then approve each rule: qa_kb.py framework-approve <framework> <version> <rule_id> --by <name>",
    }
