"""The checklists a run can test section by section: the Markdown files in checklists/.

The text before the first "# " heading holds rules for every section; each "# " heading starts one
section, which is tested in its own browser and conversation.
"""

import re
from pathlib import Path

CHECKLIST_DIR = Path(__file__).parent / "checklists"


def checklist_names() -> list[str]:
    return sorted(p.stem for p in CHECKLIST_DIR.glob("*.md"))


def load_checklist(name: str) -> tuple[str, list[str]]:
    """(preamble, sections) of a bundled checklist name or an explicit Markdown file path."""
    path = Path(name)
    if path.is_file():
        text = path.read_text(encoding="utf-8")
    else:
        if name not in checklist_names():
            raise ValueError(f"Checklist not found: {name}")
        text = (CHECKLIST_DIR / f"{name}.md").read_text(encoding="utf-8")
    preamble, *sections = re.split(r"^(?=# )", text, flags=re.M)
    return preamble.strip(), [s.strip() for s in sections]

def section_title(section: str) -> str:
    return section.splitlines()[0].lstrip("# ")


def list_checklists() -> list[dict]:
    """Every checklist with its first preamble line as the description and its section titles."""
    out = []
    for name in checklist_names():
        preamble, sections = load_checklist(name)
        out.append(
            {
                "name": name,
                "description": preamble.splitlines()[0] if preamble else "",
                "sections": [section_title(s) for s in sections],
            }
        )
    return out
