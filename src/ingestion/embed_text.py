from __future__ import annotations

"""
What text a knowledge unit is embedded as, and the cache key of that vector.

Principles (all enforced by tests/test_embed_text_and_coverage.py):
  * Nothing is skipped. A unit that cannot be embedded as its full text is embedded as a REDUCED text (its header plus a
    bounded excerpt, or the header alone), so the vector branch can still find the file by its name and purpose. The
    unit's `content` is never touched, so citations still resolve to the real lines.
  * The cache key is the hash of the text that is actually embedded (`embed_key`), not of the unit's `content`. Two files
    with identical content but different paths therefore get their own vector (the path header is part of the text).
  * Every reduction is named (`reason`) so the ingest report, the published stats and `reconcile` can show it.
  * A code unit's line range is left out of the embedded header (`strip_line_range`). Adding a line to a method shifts
    the line numbers of every method below it; with the range in the embedded text all of them would miss the cache and
    be re-embedded although their code did not change. The range stays in `indexed_text` and in `line_start`/`line_end`.
"""

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

# Generated/minified/fixture assets carry no QA signal and cost a full bisection retry chain at the provider when its
# content-safety filter rejects them. Embedded as a header only.
SKIP_EMBED_PATH_RE = re.compile(
    # `code_symbol` units carry "path::name", so the suffix may be followed by "::" as well as by the end of the path
    r"((?:\.min\.(?:js|css)|/i18n/[^/]+\.csv)(?:::|$)|/dev/tests/_files/)",
    re.IGNORECASE,
)
BASE64_BLOB_RE = re.compile(r"[A-Za-z0-9+/=]{512,}")

# Hand-written source wraps its lines; anything wider is a generated data dump (AWS SDK api-2.json.php reaches 1.19M
# chars on one line). Only CODE units are judged by this rule: a long BRD paragraph, book passage, wiki page or framework
# doc table row is real prose and is embedded in full.
MAX_SOURCE_LINE = 5000
CODE_UNIT_TYPES = {"code_symbol", "code_file"}

# The embedding providers cut every text to this many characters (src/providers/embeddings.py). The planned text is cut here
# instead, so the cache key (the hash of the text) always names exactly what was embedded, and a retry can really be shorter.
EMBED_MAX_CHARS = 16000
BOUNDED_MAX_CHARS = 2000   # excerpt kept after the header for an over-long code unit
BOUNDED_MAX_LINE = 400     # and no single line contributes more than this
HEADER_MAX_CHARS = 400
BLOB_PLACEHOLDER = "[encoded data omitted]"

# reasons (a unit embedded as its full text has none)
ASSET_HEADER_ONLY = "asset_header_only"
LONG_LINE_BOUNDED = "long_line_bounded"
BLOB_STRIPPED = "blob_stripped"
PROVIDER_LIMIT_TRUNCATED = "provider_limit_truncated"  # longer than the provider accepts: embedded as its first 16,000 characters
PROVIDER_RETRY_HALF = "provider_retry_half"
PROVIDER_RETRY_HEADER = "provider_retry_header"
PROVIDER_RETRY_BODY = "provider_retry_body"  # the header line itself was refused (the provider's filter flags some path/symbol names): body only
PROVIDER_PIECE_POOLED = "provider_piece_pooled"  # body refused as a whole: embedded in line pieces, vectors averaged
PROVIDER_REJECTED = "provider_rejected"  # no vector at all, even after the retries


@dataclass(frozen=True)
class EmbedPlan:
    text: str
    reason: Optional[str] = None  # None = the full indexed_text


def embed_key(text: str) -> str:
    """Cache key of a vector: the SHA-256 of the exact text that was embedded."""
    return hashlib.sha256((text or "").encode("utf-8", errors="replace")).hexdigest()


# The line range the code extractors write into a header: `File: a.php (lang: php, lines 1-120)`,
# `Code php_method X (module: app, lines 120-158)`, `Code api_contract X (lines 10-40)  GET /x`.
_LINE_RANGE_RE = re.compile(r", lines \d+-\d+(?=\))| \(lines \d+-\d+\)")


def strip_line_range(header: str) -> str:
    """`header` without its line range, so a unit whose code is unchanged keeps its cache key when its lines shift."""
    return _LINE_RANGE_RE.sub("", header)


def _embed_source(unit: Dict[str, Any]) -> str:
    """The unit's indexed text as the embedder sees it: for a code unit the header line loses its line range."""
    text = unit.get("indexed_text") or ""
    if unit.get("unit_type") not in CODE_UNIT_TYPES or not text:
        return text
    head, sep, body = text.partition("\n")
    return strip_line_range(head) + sep + body


def _header_of(unit: Dict[str, Any], text: str) -> str:
    first = text.split("\n", 1)[0].strip()
    if not first:
        first = f"File: {unit.get('symbol_or_path') or unit.get('unit_id') or 'unknown'}"
    return first[:HEADER_MAX_CHARS]


def unit_header(unit: Dict[str, Any]) -> str:
    """The first line of the unit's embedded text (`File: <path> (lang: ...)` for code), or its path."""
    return _header_of(unit, _embed_source(unit))


def _has_long_line(text: str) -> bool:
    return any(len(line) > MAX_SOURCE_LINE for line in text.split("\n"))


def _bounded_excerpt(text: str) -> str:
    lines = text.split("\n")
    out: List[str] = [lines[0][:HEADER_MAX_CHARS]]
    used = len(out[0])
    for line in lines[1:]:
        piece = line[:BOUNDED_MAX_LINE]
        if used + len(piece) + 1 > BOUNDED_MAX_CHARS:
            piece = piece[: max(0, BOUNDED_MAX_CHARS - used - 1)]
            if piece:
                out.append(piece)
            break
        out.append(piece)
        used += len(piece) + 1
    return "\n".join(out)


def plan_embed_text(unit: Dict[str, Any]) -> EmbedPlan:
    """Decide the text to embed for `unit` (see the module docstring)."""
    return _plan(unit, _embed_source(unit))


def legacy_plan_embed_text(unit: Dict[str, Any]) -> EmbedPlan:
    """The plan as it was before line ranges were left out of code headers. Only `rekey_embeddings` uses it, to find the
    cache key a stored vector was written under."""
    return _plan(unit, unit.get("indexed_text") or "")


def _plan(unit: Dict[str, Any], text: str) -> EmbedPlan:
    path = (unit.get("symbol_or_path") or "").replace("\\", "/")
    if SKIP_EMBED_PATH_RE.search("/" + path.lstrip("/")):
        return EmbedPlan(_header_of(unit, text) + "\n[generated asset, content omitted]", ASSET_HEADER_ONLY)
    reason: Optional[str] = None
    if BASE64_BLOB_RE.search(text):
        text = BASE64_BLOB_RE.sub(BLOB_PLACEHOLDER, text)
        reason = BLOB_STRIPPED
    if unit.get("unit_type") in CODE_UNIT_TYPES and _has_long_line(text):
        return EmbedPlan(_bounded_excerpt(text), LONG_LINE_BOUNDED)
    if len(text) > EMBED_MAX_CHARS:
        text = text[:EMBED_MAX_CHARS]
        reason = reason or PROVIDER_LIMIT_TRUNCATED
    return EmbedPlan(text, reason)


def retry_plans(plan: EmbedPlan) -> List[Tuple[str, str]]:
    """Reduced texts to try, in order, when the provider refuses `plan.text` (content-safety 400/422): the body without its header line, the first half of
    the text, then the header alone. Measured on car: every one of the 542 units left without a
    vector was refused because of its HEADER line (the body embeds fine), so the body stage recovers them with real content.
    Derived from the text only, so units that share a text share their retries."""
    text = plan.text
    header = text.split("\n", 1)[0][:HEADER_MAX_CHARS]
    body = text.split("\n", 1)[1].strip() if "\n" in text else ""
    out: List[Tuple[str, str]] = []
    if body:  # first: when the header was the trigger this succeeds at once; trying the half (which contains the header) first would waste a bisection chain
        out.append((PROVIDER_RETRY_BODY, body[:EMBED_MAX_CHARS]))
    if len(text) > 2 * HEADER_MAX_CHARS:
        out.append((PROVIDER_RETRY_HALF, text[: len(text) // 2]))
    if header and header != text:
        out.append((PROVIDER_RETRY_HEADER, header))
    return out


PIECE_LINES = 6


def body_pieces(text: str) -> List[str]:
    """The body (everything after the header line) cut into pieces of PIECE_LINES lines, for the last-resort pooled embedding."""
    lines = text.split("\n")[1:]
    return [p for p in ("\n".join(lines[i : i + PIECE_LINES]).strip() for i in range(0, len(lines), PIECE_LINES)) if p]


def pool_vectors(vectors: List[List[float]]) -> List[float]:
    """Mean of the piece vectors, re-normalised to unit length (the embedding space is cosine)."""
    n = len(vectors)
    dim = len(vectors[0])
    mean = [sum(v[i] for v in vectors) / n for i in range(dim)]
    norm = sum(x * x for x in mean) ** 0.5 or 1.0
    return [x / norm for x in mean]
