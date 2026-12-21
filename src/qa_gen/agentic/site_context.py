"""Per-project site context: free text a person writes about the site under test (no length limit). The researcher
(stage 1, Context) reads it from here on every task run for that project. The file is read by the pipeline process
itself, so the text never travels on a command line (Linux caps one argument at 128 KiB)."""
from __future__ import annotations

from pathlib import Path

from src.config import get_settings

# A rough estimate only (about 4 characters per token for English text); the real limit depends on the researcher model.
CHARS_PER_TOKEN = 4
WARN_TOKENS = 150_000


def site_context_path(project: str) -> Path:
    return get_settings().data_dir / "site_context" / f"{project}.md"


def load_site_context(project: str) -> str:
    """The saved text, or "" when none was saved for this project."""
    path = site_context_path(project)
    return path.read_text(encoding="utf-8").strip() if path.is_file() else ""


def save_site_context(project: str, text: str) -> None:
    """Save the text as written (an empty text removes the file, so no context is injected)."""
    path = site_context_path(project)
    if not text.strip():
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def estimated_tokens(text: str) -> int:
    return len(text) // CHARS_PER_TOKEN
