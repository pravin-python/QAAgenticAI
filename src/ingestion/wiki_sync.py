from __future__ import annotations

"""Push a project's wiki (its own git repository) to a separate team KB repository, without touching the application's source repo."""

import re
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional

from src.config import AppSettings, get_settings
from src.ingestion.wiki_compiler import _ensure_git_repo, _git_commit_wiki

REMOTE_NAME = "kb"
# Keep candidates and local scratch out of the team repository.
IGNORED = [".candidates/"]


def _git(args, cwd: Path, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=timeout)


def mask(url: str) -> str:
    """Never print credentials embedded in a remote URL."""
    return re.sub(r"(https?://)[^/@\s]+@", r"\1***@", url or "")


def push_wiki(project_id: str, remote: str, branch: str = "main", settings: Optional[AppSettings] = None) -> Dict[str, Any]:
    settings = settings or get_settings()
    wiki_dir = settings.wiki_dir / project_id
    if not wiki_dir.exists():
        raise FileNotFoundError(f"No wiki for project '{project_id}' at {wiki_dir}. Ingest it first.")
    if not remote.strip():
        raise ValueError("a remote URL or path is required")
    if not re.fullmatch(r"[A-Za-z0-9._/\-]+", branch):
        raise ValueError(f"unsafe branch name: {branch!r}")
    _ensure_git_repo(wiki_dir)

    gi = wiki_dir / ".gitignore"
    existing = gi.read_text(encoding="utf-8").splitlines() if gi.exists() else []
    missing = [line for line in IGNORED if line not in existing]
    if missing:
        gi.write_text("\n".join(existing + missing) + "\n", encoding="utf-8")
        _git(["rm", "-r", "--cached", "--ignore-unmatch", "-q", ".candidates"], wiki_dir)
    commit = _git_commit_wiki(wiki_dir, f"Sync wiki of {project_id}")

    has = _git(["remote"], wiki_dir).stdout.split()
    _git(["remote", "set-url" if REMOTE_NAME in has else "add", REMOTE_NAME, remote], wiki_dir)
    proc = _git(["push", REMOTE_NAME, f"HEAD:refs/heads/{branch}"], wiki_dir)
    ok = proc.returncode == 0
    head = _git(["rev-parse", "HEAD"], wiki_dir).stdout.strip()
    return {
        "project_id": project_id, "remote": mask(remote), "branch": branch, "pushed": ok, "commit": head or commit,
        "message": (proc.stderr or proc.stdout).strip().replace(remote, mask(remote))[-600:],
    }
