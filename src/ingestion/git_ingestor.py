from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
from dataclasses import dataclass, field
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
    remote_uri: str  # always without credentials
    tree_sha256: str
    # files git could not write into the working tree on this OS (path too long, invalid name); they stay in the git objects
    checkout_warnings: List[str] = field(default_factory=list)


# ----------------------------------------------------------------------------------------------------------------------
# URLs that carry credentials (https://x-access-token:<token>@github.com/org/repo.git)
# ----------------------------------------------------------------------------------------------------------------------
_CRED_RE = re.compile(r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.\-]*://)(?P<userinfo>[^/@\s]+)@")


def redact_url(text: str) -> str:
    """Hide the credentials of every URL in `text`: a clone URL with a token, or a git error message that quotes it.
    `https://x-access-token:ghp_abc@github.com/o/r.git` -> `https://x-access-token:***@github.com/o/r.git`."""

    def _mask(m: "re.Match[str]") -> str:
        user = m.group("userinfo")
        name = user.split(":", 1)[0] if ":" in user else ""  # keep a user name, never the secret (a bare token is all secret)
        return f"{m.group('scheme')}{name + ':' if name else ''}***@"

    return _CRED_RE.sub(_mask, text or "")


def has_credentials(url: str) -> bool:
    return bool(_CRED_RE.search(url or ""))


def strip_credentials(url: str) -> str:
    """`url` without any user info at all: what is safe to leave in `.git/config` (a masked `***` password would be sent to the
    server as a real, wrong password and turn an anonymous read of a public repository into a 401)."""
    return _CRED_RE.sub(lambda m: m.group("scheme"), url or "")


def _github_token() -> Optional[str]:
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        try:
            from src.config import get_settings

            token = get_settings().github_token
        except Exception:
            token = None
    token = (token or "").strip()
    return token or None


def authenticated_url(repo_source: str, token: Optional[str] = None) -> str:
    """`repo_source` with a token in it, when it has none and is a https github.com URL and a token is configured
    (GITHUB_TOKEN in the environment or `.env`). Otherwise `repo_source` unchanged."""
    if has_credentials(repo_source):
        return repo_source
    tok = token if token is not None else _github_token()
    if tok and re.match(r"^https://(www\.)?github\.com/", repo_source or ""):
        return repo_source.replace("https://", f"https://x-access-token:{tok}@", 1)
    return repo_source


def _run_git(args: List[str], cwd: Optional[Path] = None) -> str:
    # core.longpaths: Windows refuses paths over 260 characters unless git is told to use the long-path API (a Magento tree with
    # vendor/ has many). GIT_TERMINAL_PROMPT=0: a pipeline must fail with a message, never wait for a password on a terminal.
    proc = subprocess.run(
        ["git", "-c", "core.longpaths=true", *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if proc.returncode != 0:
        # the command line and git's own message both quote the URL: never let a token reach a log, a traceback or the database
        raise RuntimeError(redact_url(f"git {' '.join(args)} failed: {proc.stderr.strip()}"))
    return proc.stdout.strip()


_CHECKOUT_ERROR_RE = re.compile(r"error: (unable to create file|invalid path|cannot create|unable to checkout)[^\n]*", re.IGNORECASE)


def _checkout_warnings(stderr_text: str) -> List[str]:
    return [m.group(0).strip()[:600] for m in _CHECKOUT_ERROR_RE.finditer(stderr_text or "")]


def _clone(url: str, branch: Optional[str], target_dir: Path) -> List[str]:
    """`git clone --depth 50`. If the clone itself succeeded but git could not write some files into the working tree (the
    classic Windows case), keep the clone, retry the checkout once, and return what could still not be written."""
    cmd = ["clone", "--depth", "50"]
    if branch:
        cmd.extend(["--branch", branch])
    cmd.extend([url, str(target_dir)])
    try:
        _run_git(cmd)
        return []
    except RuntimeError as exc:
        cloned = (target_dir / ".git").exists()
        problems = _checkout_warnings(str(exc))
        if not (cloned and problems):
            raise
    # the objects are all there; only the working tree is incomplete
    try:
        _run_git(["checkout", "-f", "HEAD"], cwd=target_dir)
        return []
    except RuntimeError as exc:
        return _checkout_warnings(str(exc)) or problems


def _set_origin(target_dir: Path, url: str) -> None:
    try:
        _run_git(["remote", "set-url", "origin", url], cwd=target_dir)
    except RuntimeError:
        pass


def sync_git_repository(
    repo_source: str,
    target_dir: Path,
    branch: Optional[str] = None,
) -> RepoMirrorResult:
    """
    Clone or update a GitHub URL or local Git directory into immutable storage
    (data/raw/<project_id>/git_mirror/) and return the pinned commit SHA.

    Credentials: a URL may carry a token (`https://x-access-token:<token>@github.com/o/r.git`), and a plain github.com URL
    falls back to GITHUB_TOKEN when it cannot be read anonymously. The token is used only for the git command: it is removed
    from the mirror's `origin` afterwards, never returned in `remote_uri`, and redacted in every error message.
    """
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    source_path = Path(repo_source)
    is_local_dir = source_path.exists() and source_path.is_dir()
    safe_source = redact_url(repo_source)
    warnings: List[str] = []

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
        # candidate URLs, in order: as given, then (a plain github.com URL only) with the configured token
        candidates = [repo_source]
        auth = authenticated_url(repo_source)
        if auth != repo_source:
            candidates.append(auth)

        def _update(url: str) -> None:
            carries_secret = has_credentials(url)
            if carries_secret:
                _set_origin(target_dir, url)  # present only while git runs
            try:
                _run_git(["fetch", "--all", "--prune"], cwd=target_dir)
                if branch:
                    _run_git(["checkout", branch], cwd=target_dir)
                    _run_git(["pull", "--ff-only", "origin", branch], cwd=target_dir)
                else:
                    _run_git(["pull", "--ff-only"], cwd=target_dir)
            finally:
                if carries_secret:
                    _set_origin(target_dir, strip_credentials(url))

        last_error: Optional[Exception] = None
        for url in candidates:
            fresh_clone = not (target_dir / ".git").exists()
            try:
                if fresh_clone:
                    if target_dir.exists():
                        _rmtree_force(target_dir)
                    warnings = _clone(url, branch, target_dir)
                    if has_credentials(url):
                        _set_origin(target_dir, strip_credentials(url))  # the token never stays in .git/config
                else:
                    _update(url)
                last_error = None
                break
            except RuntimeError as exc:
                last_error = exc
                if fresh_clone and target_dir.exists():
                    _rmtree_force(target_dir)  # a failed first attempt must not look like a mirror to the next one
        if last_error is not None:
            raise last_error

    commit_sha = _run_git(["rev-parse", "HEAD"], cwd=target_dir)
    active_branch = branch or _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=target_dir)
    tree_sha256 = hashlib.sha256(f"{safe_source}:{commit_sha}".encode("utf-8")).hexdigest()

    return RepoMirrorResult(
        repo_dir=target_dir,
        commit_sha=commit_sha,
        branch=active_branch,
        remote_uri=safe_source,
        tree_sha256=tree_sha256,
        checkout_warnings=warnings,
    )


def diff_commits(repo_dir: Path, old: str, new: str, paths: Optional[List[str]] = None) -> str:
    """Unified diff (3 lines of context) between two commits of a mirror. Read-only: no checkout, no fetch."""
    args = ["diff", "--no-color", "--no-ext-diff", "-U3", "-M", f"{old}..{new}"]
    if paths:
        args += ["--", *paths]
    return _run_git(args, cwd=repo_dir)


def resolve_mirror_dir(stored: Optional[str], raw_dir: Path, project_id: str) -> Path:
    """The git mirror to read for a project on THIS machine.

    `sources.metadata.mirror_dir` is the absolute path on the machine that ran the ingest. The DB can be
    shared between machines, so that path may not exist here; then the local `<raw_dir>/<project>/git_mirror`
    is used instead. The stored path wins only when it exists.
    """
    local = raw_dir / project_id / "git_mirror"
    if stored:
        stored_path = Path(stored)
        if stored_path.exists() or not local.exists():
            return stored_path
    return local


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


# ----------------------------------------------------------------------
# Phase 5C, signal 5: bug-fix hotspot mining from git history (deterministic, local `git log` only)
# ----------------------------------------------------------------------
FIX_PREFIX = re.compile(r"^\s*(?:fix|bug|bugfix|hotfix)(?:\([^)]*\))?!?\s*:", re.I)
FIX_KEYWORD = re.compile(r"\b(?:fix(?:es|ed|ing)?|bug(?:fix(?:es)?)?|hotfix|regression|defect|crash)\b", re.I)
EXPOSURE_PATH = re.compile(r"(payment|checkout|order|cart|quote|billing|invoice|refund|tax|shipping|coupon|promo|price|auth|login|session|webhook|stripe|paypal)", re.I)
HOTSPOT_SKIP = re.compile(r"(^|/)(vendor|node_modules|dist|build|generated|var|\.git)/|\.lock$|package-lock\.json$|\.min\.(js|css)$|\.(png|jpe?g|gif|svg|ico|woff2?|ttf|map|pdf)$", re.I)


def _plain(text: str, limit: int = 140) -> str:
    """A commit subject is untrusted text: one short line, no backticks, markdown or control characters."""
    cleaned = re.sub(r"[`\x00-\x1f\x7f|<>\[\]]", " ", text or "")
    return re.sub(r"\s+", " ", cleaned).strip()[:limit]


def mine_bugfix_hotspots(repo_dir: Path, max_commits: int = 2000, top_files: int = 150) -> Dict[str, Any]:
    """
    Files that bug-fix commits keep touching (`fix:` / `bug:` prefixes weigh 1.0, a fix/bug keyword anywhere in the subject 0.6),
    with a 0-100 `risk_score`: 70% fix weight, 30% commit churn (both relative to the busiest file), plus an exposure bonus of
    up to 20 for payment / checkout / order / auth paths. The score ranks files for regression priority; it is not a probability.

    Also returns *candidate* lesson seeds (files with two or more fix commits). A seed is never a lesson: it stays hidden
    (`status: candidate`, `visible: false`) until the lesson gate admits one after a verified fail-then-pass run.
    A shallow clone only has the commits it has; `meta` says how many were read.
    """
    repo = Path(repo_dir)
    meta: Dict[str, Any] = {"commits_read": 0, "fix_commits": 0, "shallow": None, "reason": None, "max_commits": max_commits}
    if not (repo / ".git").exists():
        meta["reason"] = "no .git directory (history unavailable)"
        return {"hotspots": [], "lesson_seeds": [], "meta": meta}
    try:
        shallow = _run_git(["rev-parse", "--is-shallow-repository"], cwd=repo)
        meta["shallow"] = shallow.strip() == "true"
        raw = _run_git(["log", "--no-merges", f"-n{int(max_commits)}", "--numstat", "--date=short", "--pretty=format:@@%H%x1f%ad%x1f%an%x1f%s"], cwd=repo)
    except Exception as exc:
        meta["reason"] = f"git log failed: {_plain(str(exc), 120)}"
        return {"hotspots": [], "lesson_seeds": [], "meta": meta}

    per_file: Dict[str, Dict[str, Any]] = {}
    commit: Optional[Dict[str, Any]] = None
    for line in raw.splitlines():
        if line.startswith("@@"):
            sha, date, author, subject = (line[2:].split("\x1f") + ["", "", "", ""])[:4]
            weight = 1.0 if FIX_PREFIX.search(subject) else (0.6 if FIX_KEYWORD.search(subject) else 0.0)
            commit = {"sha": sha, "date": date, "author": author, "subject": _plain(subject), "weight": weight}
            meta["commits_read"] += 1
            if weight:
                meta["fix_commits"] += 1
            continue
        parts = line.split("\t")
        if commit is None or len(parts) != 3:
            continue
        added, deleted, path = parts
        if "=>" in path or HOTSPOT_SKIP.search(path) or not (repo / path).is_file():
            continue  # renamed, third-party, generated or no longer in the tree
        rec = per_file.setdefault(path, {"path": path, "commits": 0, "fix_weight": 0.0, "fix_commits": [], "lines": 0, "authors": set()})
        rec["commits"] += 1
        rec["lines"] += (int(added) if added.isdigit() else 0) + (int(deleted) if deleted.isdigit() else 0)
        rec["authors"].add(commit["author"])
        if commit["weight"]:
            rec["fix_weight"] += commit["weight"]
            rec["fix_commits"].append({"sha": commit["sha"], "date": commit["date"], "subject": commit["subject"], "match": "prefix" if commit["weight"] == 1.0 else "keyword"})

    max_fix = max((r["fix_weight"] for r in per_file.values()), default=0.0)
    max_commits_file = max((r["commits"] for r in per_file.values()), default=0)
    hotspots: List[Dict[str, Any]] = []
    for rec in per_file.values():
        exposure = 20 if EXPOSURE_PATH.search(rec["path"]) else 0
        base = 0.0
        if max_fix > 0 and rec["fix_weight"]:
            base = 70.0 * rec["fix_weight"] / max_fix + 30.0 * (rec["commits"] / max_commits_file if max_commits_file else 0.0)
        score = int(min(100, round(base + (exposure if rec["fix_weight"] else min(exposure, 15)))))
        if score <= 0:
            continue
        hotspots.append({
            "path": rec["path"], "risk_score": score, "fix_commits": len(rec["fix_commits"]), "fix_weight": round(rec["fix_weight"], 2), "commits": rec["commits"],
            "churn_lines": rec["lines"], "authors": len(rec["authors"]), "exposure": bool(exposure),
            "last_fix": rec["fix_commits"][0] if rec["fix_commits"] else None, "recent_fixes": rec["fix_commits"][:5],
            "basis": "fix-commit weight and churn" if rec["fix_weight"] else "payment/auth path exposure only (no fix commits in the history read)",
        })
    hotspots.sort(key=lambda h: (-h["risk_score"], -h["fix_commits"], h["path"]))
    hotspots = hotspots[:top_files]
    seeds = [{
        "file": h["path"], "status": "candidate", "visible": False, "requires": "verified fail-then-pass run through the lesson gate",
        "evidence_commits": [c["sha"][:10] for c in h["recent_fixes"]], "subjects": [c["subject"] for c in h["recent_fixes"][:3]],
        "hypothesis": f"{h['path']} was changed by {h['fix_commits']} bug-fix commit(s); regressions in this file are likely to recur",
    } for h in hotspots if h["fix_commits"] >= 2][:25]
    return {"hotspots": hotspots, "lesson_seeds": seeds, "meta": meta}


def hotspot_facts(result: Dict[str, Any], commit_sha: str) -> List[Dict[str, Any]]:
    """`bugfix_hotspot` facts (visible to the wiki) and `lesson_candidate` facts (scope `candidate`: hidden, never cited)."""
    facts: List[Dict[str, Any]] = []
    for h in result["hotspots"]:
        fid = hashlib.sha256(f"hotspot:{h['path']}".encode()).hexdigest()[:20]
        facts.append({"fact_id": f"fact_hs_{fid}", "fact_type": "bugfix_hotspot", "subject_key": h["path"], "predicate": "risk_score", "object_value": h,
                      "evidence_unit_id": None, "evidence_span": f"{h['path']}:1@{commit_sha[:10]}", "confidence_tag": "INFERRED", "scope": "repo"})
    for s in result["lesson_seeds"]:
        fid = hashlib.sha256(f"seed:{s['file']}".encode()).hexdigest()[:20]
        facts.append({"fact_id": f"fact_ls_{fid}", "fact_type": "lesson_candidate", "subject_key": s["file"], "predicate": "candidate_seed", "object_value": s,
                      "evidence_unit_id": None, "evidence_span": f"{s['file']}:1@{commit_sha[:10]}", "confidence_tag": "INFERRED", "scope": "candidate"})
    facts.append({"fact_id": "fact_hs_meta", "fact_type": "bugfix_hotspot_meta", "subject_key": "history", "predicate": "mined", "object_value": result["meta"],
                  "evidence_unit_id": None, "evidence_span": f".git:1@{commit_sha[:10]}", "confidence_tag": "EXTRACTED", "scope": "repo"})
    return facts
