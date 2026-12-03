from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.skill_loader import (
    AGENT_SKILLS,
    SKILLS_DIR,
    load_skill,
    load_skill_bundle,
    parse_skill_frontmatter,
    strip_frontmatter,
)

ADK_AGENT_SKILL_DIRS = (
    "qa-knowledge",
    "qa-coordinator",
    "ba-analyst",
    "tech-lead-architect",
    "qa-troubleshooter",
    "solutions-synthesizer",
    "book-teacher",
    "framework-pack-synthesizer",
)

PLAIN_STRING_INSTRUCTION_SKILLS = (
    "qa-knowledge",
    "qa-coordinator",
    "ba-analyst",
    "tech-lead-architect",
    "qa-troubleshooter",
    "solutions-synthesizer",
    "book-teacher",
)

# ADK interprets `{identifier}` in plain string instructions as session state variables.
_ADK_TEMPLATE_VAR_RE = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\??\}")


def test_every_registered_agent_skill_file_exists_and_is_nonempty():
    for agent_name, rel_paths in AGENT_SKILLS.items():
        assert rel_paths, f"{agent_name} has no registered skill paths"
        for rel in rel_paths:
            path = SKILLS_DIR / rel
            assert path.is_file(), f"Missing skill file for {agent_name}: {path}"
            assert path.read_text(encoding="utf-8").strip(), f"Empty skill file for {agent_name}: {path}"


@pytest.mark.parametrize("skill_name", ADK_AGENT_SKILL_DIRS)
def test_agent_skills_have_valid_frontmatter_and_clean_body(skill_name: str):
    meta = parse_skill_frontmatter(skill_name)
    assert meta.get("name") == skill_name
    assert isinstance(meta.get("description"), str) and len(meta["description"]) >= 40

    body = load_skill(skill_name)
    assert body.startswith("# ")
    assert not body.startswith("---")


@pytest.mark.parametrize("skill_name", PLAIN_STRING_INSTRUCTION_SKILLS)
def test_plain_string_skills_have_no_accidental_adk_template_vars(skill_name: str):
    body = load_skill(skill_name)
    found = _ADK_TEMPLATE_VAR_RE.findall(body)
    assert found == [], f"{skill_name}/SKILL.md contains stray ADK template variable(s): {found}"


def test_skill_loader_helpers_strip_frontmatter_and_handle_fallback(tmp_path: Path):
    raw = "---\nname: demo\ndescription: demo skill\n---\n\n# Demo\nHello"
    assert strip_frontmatter(raw) == "# Demo\nHello"
    assert load_skill("nonexistent-skill", fallback="FALLBACK", skills_dir=tmp_path) == "FALLBACK"

    skill_dir = tmp_path / "demo"
    (skill_dir / "references").mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(raw, encoding="utf-8")
    (skill_dir / "references" / "extra.md").write_text("## Extra\nDetails", encoding="utf-8")
    bundled = load_skill_bundle("demo", references=("extra.md",), skills_dir=tmp_path)
    assert "# Demo" in bundled and "## Extra" in bundled and "name: demo" not in bundled


def test_all_adk_agents_load_their_assigned_skills(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-dummy-test")

    from qa_agent.agent import build_qa_agent
    from qa_agent.framework_team.agents import build_framework_research_pipeline
    from qa_agent.team.orchestrator import build_coordinator_agent
    from qa_agent.team.specialists import (
        build_ba_agent,
        build_qa_troubleshooter_agent,
        build_synthesizer_agent,
        build_tech_lead_agent,
    )
    from qa_agent.team.teacher import build_teacher_agent
    from src.frameworks.detector import FrameworkFact
    from src.frameworks.pack import ARTICLE_DIRS
    from src.frameworks.registry import FrameworkSeed
    from src.frameworks.snapshots import SnapshotStore

    qa = build_qa_agent(project_id="demo", provider_name="nvidia")
    assert "Grounded Project & BRD Knowledge Assistant" in qa.instruction
    assert not qa.instruction.startswith("---")

    coord = build_coordinator_agent(single_agent=qa, project_id="demo", provider_name="nvidia")
    assert "Project Coordinator & PM Agent" in coord.instruction
    assert "Routing Decision Matrix" in coord.instruction

    ba = build_ba_agent(project_id="demo", provider_name="nvidia")
    assert "Business Analyst (BA) Specialist" in ba.instruction
    assert "No evidence found in BRD." in ba.instruction

    tl = build_tech_lead_agent(project_id="demo", provider_name="nvidia")
    assert "Solutions Architect & Tech Lead Specialist" in tl.instruction
    assert "declared wiring" in tl.instruction

    qa_t = build_qa_troubleshooter_agent(project_id="demo", provider_name="nvidia")
    assert "Troubleshooter & QA Specialist" in qa_t.instruction
    assert "read-only proposal" in qa_t.instruction

    synth = build_synthesizer_agent(project_id="demo", provider_name="nvidia")
    assert "Solutions Architect Synthesizer" in synth.instruction
    assert "{ba_findings?}" in synth.instruction
    assert "{tech_lead_findings?}" in synth.instruction
    assert "{qa_findings?}" in synth.instruction

    teacher = build_teacher_agent(project_id="demo", provider_name="nvidia")
    assert "Reference Book Teacher" in teacher.instruction
    assert "Own Reasoning (not in book)" in teacher.instruction

    # Framework Knowledge Agent pipeline (researcher + report_writer + pack_synthesizer)
    seed = FrameworkSeed("magento2", "Magento 2", ["https://developer.adobe.com/"], ["developer.adobe.com"])
    store = SnapshotStore(tmp_path / "pages", seed)
    pipe = build_framework_research_pipeline(
        FrameworkFact("magento2", "Magento 2", version="2.4.7"),
        seed,
        store,
        provider_name="nvidia",
        topics=["customization"],
    )
    fanout, writer, pack_synth = pipe.sub_agents
    ctx = SimpleNamespace(state={"notes_customization": "note", "framework_report": "report"})

    researcher_instr = fanout.sub_agents[0].instruction(ctx)
    assert "Executing Research" in researcher_instr

    writer_instr = writer.instruction(ctx)
    assert "Writing a Research Report" in writer_instr

    pack_synth_instr = pack_synth.instruction(ctx)
    assert "Pack Synthesizer" in pack_synth_instr
    assert "Non-Negotiable Grounding & Verification Rules" in pack_synth_instr
    assert "<ARTICLE_DIRS>" not in pack_synth_instr
    for d in ARTICLE_DIRS:
        assert d in pack_synth_instr
