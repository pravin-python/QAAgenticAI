from __future__ import annotations

"""
Shared skill loader for QAAgenticAI Google ADK agents.

Every agent loads its role instructions from a version-controlled `SKILL.md`
(or `references/*.md`) under `src/skill/<skill-name>/`, giving a single source
of truth shared by the ADK runtime and `.claude-plugin/plugin.json`.
"""

import re
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import yaml

from src.config import ROOT_DIR

SKILLS_DIR = ROOT_DIR / "src" / "skill"

_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)

# Canonical mapping from every ADK agent name to the skill file(s) it loads
# relative to `src/skill/`.
AGENT_SKILLS: Dict[str, Tuple[str, ...]] = {
    "qa_knowledge_agent": ("qa-knowledge/SKILL.md",),
    "qa_coordinator_agent": ("qa-coordinator/SKILL.md",),
    "ba_specialist_agent": ("ba-analyst/SKILL.md",),
    "tech_lead_specialist_agent": ("tech-lead-architect/SKILL.md",),
    "qa_troubleshooter_agent": ("qa-troubleshooter/SKILL.md",),
    "solutions_architect_synthesizer": ("solutions-synthesizer/SKILL.md",),
    "teacher_agent": ("book-teacher/SKILL.md",),
    "framework_researcher": ("deep-research/references/researcher.md",),
    "report_writer": ("deep-research/references/report-writer.md",),
    "pack_synthesizer": ("framework-pack-synthesizer/SKILL.md",),
    "testgen_researcher": ("testgen-researcher/SKILL.md",),
    "testgen_explorer": ("testgen-explorer/SKILL.md",),
    "testgen_designer": ("testgen-designer/SKILL.md",),
    "testgen_judge": ("testgen-judge/SKILL.md",),
}


def strip_frontmatter(text: str) -> str:
    """Remove leading YAML frontmatter (`--- ... ---`) from a SKILL.md document."""
    return _FRONTMATTER_RE.sub("", text, count=1).lstrip("\r\n")


def parse_skill_frontmatter(skill_name: str, skills_dir: Optional[Path] = None) -> Dict[str, str]:
    """Parse YAML frontmatter (`name`, `description`, etc.) from `<skill_name>/SKILL.md`."""
    base = Path(skills_dir) if skills_dir else SKILLS_DIR
    path = base / skill_name / "SKILL.md"
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8")
    match = _FRONTMATTER_RE.match(raw)
    if not match:
        return {}
    parsed = yaml.safe_load(match.group(1)) or {}
    return parsed if isinstance(parsed, dict) else {}


def load_skill(
    skill_name: str,
    *subpath: str,
    strip_yaml: bool = True,
    fallback: str = "",
    skills_dir: Optional[Path] = None,
) -> str:
    """
    Load a skill file under `src/skill/<skill_name>/`.

    When `subpath` is omitted, loads `SKILL.md` (with YAML frontmatter stripped by default).
    When `subpath` is provided (e.g. `"references", "researcher.md"`), loads that nested file.
    """
    base = Path(skills_dir) if skills_dir else SKILLS_DIR
    rel_parts: Sequence[str] = subpath if subpath else ("SKILL.md",)
    path = base.joinpath(skill_name, *rel_parts)
    if not path.exists():
        return fallback
    text = path.read_text(encoding="utf-8")
    return strip_frontmatter(text) if strip_yaml else text


def load_skill_bundle(
    skill_name: str,
    references: Sequence[str] = (),
    *,
    strip_yaml: bool = True,
    fallback: str = "",
    skills_dir: Optional[Path] = None,
) -> str:
    """Load `SKILL.md` plus optional reference files from `<skill_name>/references/`."""
    parts: List[str] = []
    main = load_skill(skill_name, strip_yaml=strip_yaml, fallback=fallback, skills_dir=skills_dir)
    if main:
        parts.append(main.strip())
    for ref in references:
        ref_text = load_skill(skill_name, "references", ref, strip_yaml=False, skills_dir=skills_dir).strip()
        if ref_text:
            parts.append(ref_text)
    return "\n\n".join(parts)
