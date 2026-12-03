from __future__ import annotations

"""Minimal GitHub client: webhook signature check, pull request files, and posting one review comment. Token from GITHUB_TOKEN only."""

import hashlib
import hmac
import re
from typing import Any, Dict, List, Optional

API = "https://api.github.com"
_REPO = re.compile(r"^[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+$")


def verify_signature(secret: str, body: bytes, header: Optional[str]) -> bool:
    """X-Hub-Signature-256 is `sha256=<hex hmac of the raw body>`; compared in constant time."""
    if not secret or not header or not header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.strip())


def _headers(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "QAAgenticAI-review-bot"}


def _check(repo: str, number: int) -> None:
    if not _REPO.match(repo or ""):
        raise ValueError(f"invalid repository name: {repo!r}")
    if int(number) <= 0:
        raise ValueError("invalid pull request number")


def pull_request_files(repo: str, number: int, token: str, client: Any = None) -> List[Dict[str, Any]]:
    """Changed files of a pull request: [{filename, status, additions, deletions}]."""
    import httpx

    _check(repo, number)
    out: List[Dict[str, Any]] = []
    own = client is None
    client = client or httpx.Client(timeout=30.0)
    try:
        for page in range(1, 11):  # at most 1000 files
            r = client.get(f"{API}/repos/{repo}/pulls/{int(number)}/files", params={"per_page": 100, "page": page}, headers=_headers(token))
            r.raise_for_status()
            batch = r.json()
            out += [{k: f.get(k) for k in ("filename", "status", "additions", "deletions")} for f in batch]
            if len(batch) < 100:
                break
    finally:
        if own:
            client.close()
    return out


def post_comment(repo: str, number: int, body: str, token: str, client: Any = None) -> Dict[str, Any]:
    """Post one comment on a pull request (issue comment API). Called only when a person asked for it."""
    import httpx

    _check(repo, number)
    own = client is None
    client = client or httpx.Client(timeout=30.0)
    try:
        r = client.post(f"{API}/repos/{repo}/issues/{int(number)}/comments", json={"body": body[:60000]}, headers=_headers(token))
        r.raise_for_status()
        data = r.json()
        return {"id": data.get("id"), "url": data.get("html_url")}
    finally:
        if own:
            client.close()
