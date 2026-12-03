from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional


def _rmtree_force(path: Path) -> None:
    """Windows-safe rmtree that clears read-only flags on `.git/objects/*`."""
    def _on_err(func, p, _exc_info):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except Exception:
            raise

    shutil.rmtree(path, onerror=_on_err)


@dataclass
class RepoMirrorResult:
    repo_dir: Path
    commit_sha: str
    branch: str
    remote_uri: str
    tree_sha256: str


def _run_git(args: List[str], cwd: Optional[Path] = None) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def sync_git_repository(
    repo_source: str,
    target_dir: Path,
    branch: Optional[str] = None,
) -> RepoMirrorResult:
    """
    Clone or update a GitHub URL or local Git directory into immutable storage
    (data/raw/<project_id>/git_mirror/) and return the pinned commit SHA.
    """
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    source_path = Path(repo_source)
    is_local_dir = source_path.exists() and source_path.is_dir()

    if is_local_dir and not (source_path / ".git").exists():
        # Plain local folder (not yet a git repo): mirror cleanly and init local git commit for deterministic @commit provenance
        if target_dir.exists():
            _rmtree_force(target_dir)
        shutil.copytree(
            source_path,
            target_dir,
            ignore=shutil.ignore_patterns(".git", "node_modules", ".venv", "venv", "__pycache__"),
        )
        _run_git(["init"], cwd=target_dir)
        _run_git(["config", "user.email", "kb-ingestor@local"], cwd=target_dir)
        _run_git(["config", "user.name", "KB Ingestor"], cwd=target_dir)
        _run_git(["add", "."], cwd=target_dir)
        _run_git(["commit", "-m", "Initial immutable snapshot"], cwd=target_dir)
    else:
        if (target_dir / ".git").exists():
            _run_git(["fetch", "--all", "--prune"], cwd=target_dir)
            if branch:
                _run_git(["checkout", branch], cwd=target_dir)
                _run_git(["pull", "--ff-only", "origin", branch], cwd=target_dir)
            else:
                _run_git(["pull", "--ff-only"], cwd=target_dir)
        else:
            if target_dir.exists():
                _rmtree_force(target_dir)
            cmd = ["clone", "--depth", "50"]
            if branch:
                cmd.extend(["--branch", branch])
            cmd.extend([repo_source, str(target_dir)])
            _run_git(cmd)

    commit_sha = _run_git(["rev-parse", "HEAD"], cwd=target_dir)
    active_branch = branch or _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=target_dir)
    tree_sha256 = hashlib.sha256(f"{repo_source}:{commit_sha}".encode("utf-8")).hexdigest()

    return RepoMirrorResult(
        repo_dir=target_dir,
        commit_sha=commit_sha,
        branch=active_branch,
        remote_uri=repo_source,
        tree_sha256=tree_sha256,
    )


def read_repo_lines(
    repo_dir: Path,
    rel_path: str,
    start_line: int = 1,
    end_line: Optional[int] = None,
    commit_sha: Optional[str] = None,
    allow_worktree_fallback: bool = True,
) -> str:
    """
    Return exact numbered lines from the Git mirror at a specific commit (or working tree).

    With allow_worktree_fallback=False, a file that cannot be read at `commit_sha` raises
    FileNotFoundError instead of silently returning the working-tree version, which may belong
    to a newer commit than the one being cited.
    """
    posix_path = rel_path.replace("\\", "/").lstrip("/")
    text: Optional[str] = None
    if commit_sha and (repo_dir / ".git").exists():
        try:
            text = _run_git(["show", f"{commit_sha}:{posix_path}"], cwd=repo_dir)
        except Exception:
            text = None
        if text is None and not allow_worktree_fallback:
            raise FileNotFoundError(f"Source file not found at commit {commit_sha[:10]}: {posix_path}")
    if text is None:
        full_path = (repo_dir / posix_path).resolve()
        if not str(full_path).startswith(str(repo_dir.resolve())) or not full_path.exists():
            raise FileNotFoundError(f"Source file not found in mirror: {posix_path}")
        text = full_path.read_text(encoding="utf-8", errors="replace")

    lines = text.splitlines()
    s = max(1, start_line)
    e = min(len(lines), end_line if end_line is not None else min(len(lines), s + 120))
    return "\n".join(f"{idx}: {lines[idx - 1]}" for idx in range(s, e + 1))


def extract_repo_manifests(repo_dir: Path, commit_sha: str) -> List[Dict[str, Any]]:
    """Deterministically extract tech stack, dependencies, and config facts without LLM calls."""
    facts: List[Dict[str, Any]] = []

    def _add(fact_type: str, subject: str, predicate: str, value: Any, rel_path: str) -> None:
        fid = hashlib.sha256(f"{fact_type}:{subject}:{predicate}:{rel_path}".encode()).hexdigest()[:24]
        facts.append(
            {
                "fact_id": f"fact_{fid}",
                "fact_type": fact_type,
                "subject_key": subject,
                "predicate": predicate,
                "object_value": value,
                "evidence_unit_id": None,
                "evidence_span": f"{rel_path}:1@{commit_sha[:10]}",
                "confidence_tag": "EXTRACTED",
                "scope": "repo",
            }
        )

    # package.json
    pkg = repo_dir / "package.json"
    if pkg.exists():
        try:
            data = json.loads(pkg.read_text(encoding="utf-8", errors="replace"))
            deps = sorted(list((data.get("dependencies") or {}).keys()))
            dev_deps = sorted(list((data.get("devDependencies") or {}).keys()))
            _add("tech_stack", data.get("name", "node_app"), "node_dependencies", deps[:60], "package.json")
            if dev_deps:
                _add("tech_stack", data.get("name", "node_app"), "node_dev_dependencies", dev_deps[:40], "package.json")
            if data.get("scripts"):
                _add("build_test", data.get("name", "node_app"), "npm_scripts", data["scripts"], "package.json")
        except Exception:
            pass

    # requirements.txt
    req = repo_dir / "requirements.txt"
    if req.exists():
        pkgs = [
            re.split(r"[=<>!~\[]", line.strip())[0].strip()
            for line in req.read_text(encoding="utf-8", errors="replace").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        _add("tech_stack", "python", "pip_requirements", [p for p in pkgs if p][:80], "requirements.txt")

    # pyproject.toml
    pyproj = repo_dir / "pyproject.toml"
    if pyproj.exists():
        txt = pyproj.read_text(encoding="utf-8", errors="replace")
        m_name = re.search(r'name\s*=\s*"([^"]+)"', txt)
        _add(
            "tech_stack",
            m_name.group(1) if m_name else "python_project",
            "pyproject_detected",
            True,
            "pyproject.toml",
        )

    # manage.py -> Django
    if (repo_dir / "manage.py").exists():
        _add("tech_stack", "framework", "uses_framework", "Django", "manage.py")

    # Dockerfile / docker-compose
    for df in ("Dockerfile", "docker-compose.yml", "docker-compose.yaml"):
        if (repo_dir / df).exists():
            _add("deployment", "containers", "has_config", df, df)

    return facts
