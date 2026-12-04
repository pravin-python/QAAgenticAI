from __future__ import annotations

import re
from pathlib import Path
from typing import List, Tuple


EXCLUDED_DIR_NAMES = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    "target",
    ".next",
    ".nuxt",
    "coverage",
    "vendor",
    ".idea",
    ".vscode",
    "migrations",
}

EXCLUDED_FILE_PATTERNS = [
    re.compile(r"(^|/)\.env(\..+)?$", re.IGNORECASE),
    re.compile(r"\.(pem|key|p12|pfx|jks|keystore|crt|cer|der)$", re.IGNORECASE),
    re.compile(r"(^|/)(id_rsa|id_ed25519|credentials\.json|secrets\.ya?ml|secrets\.json)$", re.IGNORECASE),
    re.compile(r"(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|poetry\.lock|uv\.lock|Cargo\.lock)$", re.IGNORECASE),
    re.compile(r"\.(min\.js|min\.css|map|pyc|pyo|so|dll|exe|bin|png|jpg|jpeg|gif|ico|svg|woff2?|ttf|eot|zip|tar|gz|pdf|docx|xlsx|pptx|sqlite3?|db)$", re.IGNORECASE),
]

SECRET_CONTENT_PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("nvidia_api_key", re.compile(r"\bnvapi-[A-Za-z0-9_\-]{20,}\b")),
    ("openai_api_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{20,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----")),
]


def is_path_excluded(rel_posix_path: str, allow_dirs: frozenset = frozenset()) -> Tuple[bool, str]:
    """`allow_dirs` (Phase 5E) lifts the directory rule for named directories, for example `vendor` for the files of a classified
    paid/free plugin that deep indexing selected. The file-name patterns and the content scan still apply."""
    parts = [p for p in rel_posix_path.split("/") if p]
    for part in parts[:-1]:
        if part in EXCLUDED_DIR_NAMES and part not in allow_dirs:
            return True, f"excluded_dir:{part}"
    for pat in EXCLUDED_FILE_PATTERNS:
        if pat.search(rel_posix_path):
            return True, f"excluded_pattern:{pat.pattern}"
    return False, ""


def scan_text_for_secrets(text: str) -> List[str]:
    """Return names of matched secret patterns if any exist in text."""
    hits: List[str] = []
    for label, pat in SECRET_CONTENT_PATTERNS:
        if pat.search(text):
            hits.append(label)
    return hits


def should_quarantine_file(rel_posix_path: str, abs_path: Path, max_bytes: int = 512_000, allow_dirs: frozenset = frozenset()) -> Tuple[bool, str]:
    excluded, reason = is_path_excluded(rel_posix_path, allow_dirs)
    if excluded:
        return True, reason
    try:
        size = abs_path.stat().st_size
    except OSError:
        return True, "unreadable"
    if size == 0:
        return True, "empty_file"
    if size > max_bytes:
        return True, f"file_too_large:{size}"
    try:
        sample = abs_path.read_text(encoding="utf-8", errors="strict")
    except UnicodeDecodeError:
        return True, "binary_or_non_utf8"
    secret_hits = scan_text_for_secrets(sample)
    if secret_hits:
        return True, "secret_detected:" + ",".join(secret_hits)
    return False, ""
