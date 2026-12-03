from __future__ import annotations

"""
Approximate nearest-neighbour (HNSW) index on the embedding column, one per embedding model.

Vector search is an exact scan by default, which is fine for tens of thousands of units. For more, `create-ann-index` builds a
partial expression index `(embedding_halfvec::halfvec(N)) halfvec_cosine_ops WHERE model_id = '<model>'`; search uses it
automatically (engine `pgvector_hnsw`) and falls back to the exact scan if the index is missing or the query fails.

pgvector 0.8.3 and 0.8.4 fixed HNSW corruption and graph-repair bugs, so building an index on an older version is refused
unless `force=True` is given (tests and throwaway databases only).
"""

import hashlib
import re
from typing import Any, Dict, List, Optional, Tuple

from src.db.connection import get_connection

MIN_SAFE_VERSION = (0, 8, 4)
MAX_HALFVEC_DIMS = 4000
_cache: Dict[Tuple[str, str], Optional[int]] = {}


def index_name(model_id: str) -> str:
    return "idx_ue_hnsw_" + hashlib.sha256(model_id.encode()).hexdigest()[:14]


def _version(text: Optional[str]) -> Tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", text or "")[:3])


def ann_dims(conn: Any, model_id: str) -> Optional[int]:
    """Dimensions of the HNSW index for a model, or None when there is none. Cached per connection string and model."""
    key = (str(getattr(conn, "info", None) and conn.info.dbname), model_id)
    if key in _cache:
        return _cache[key]
    with conn.cursor() as cur:
        cur.execute("SELECT indexdef FROM pg_indexes WHERE indexname = %s OR indexname LIKE %s LIMIT 1", (index_name(model_id), index_name(model_id) + "%"))
        row = cur.fetchone()
    dims = None
    if row:
        m = re.search(r"halfvec\((\d+)\)", row["indexdef"] if isinstance(row, dict) else row[0])
        dims = int(m.group(1)) if m else None
    _cache[key] = dims
    return dims


def forget_cache() -> None:
    _cache.clear()


def ann_status(database_url: Optional[str] = None) -> Dict[str, Any]:
    with get_connection(database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT installed_version FROM pg_available_extensions WHERE name = 'vector'")
            ver = cur.fetchone()
            cur.execute("SELECT m.model_id, m.dimensions, (SELECT count(*) FROM unit_embeddings e WHERE e.model_id = m.model_id AND e.embed_status = 'ready') AS vectors FROM embedding_models m")
            models = list(cur.fetchall())
            cur.execute("SELECT indexname FROM pg_indexes WHERE indexname LIKE 'idx_ue_hnsw_%'")
            existing = {r["indexname"] for r in cur.fetchall()}
    installed = ver["installed_version"] if ver else None
    return {
        "pgvector": installed, "safe_for_hnsw": _version(installed) >= MIN_SAFE_VERSION,
        "models": [{"model_id": m["model_id"], "dimensions": m["dimensions"], "vectors": int(m["vectors"]), "hnsw_index": any(n.startswith(index_name(m["model_id"])) for n in existing)} for m in models],
    }


def create_ann_index(model_id: str, database_url: Optional[str] = None, force: bool = False, m: int = 16, ef_construction: int = 64) -> Dict[str, Any]:
    status = ann_status(database_url)
    if not status["pgvector"]:
        raise RuntimeError("pgvector is not installed in this database")
    if not status["safe_for_hnsw"] and not force:
        raise RuntimeError(
            f"pgvector {status['pgvector']} is older than 0.8.4, which fixed HNSW corruption and graph-repair bugs. Upgrade it first "
            f"(or pass force=True / --force on a throwaway database)."
        )
    with get_connection(database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT dimensions FROM embedding_models WHERE model_id = %s", (model_id,))
            row = cur.fetchone()
            if not row:
                raise ValueError(f"unknown embedding model '{model_id}'")
            dims = int(row["dimensions"])
            if dims > MAX_HALFVEC_DIMS:
                raise ValueError(f"halfvec HNSW supports at most {MAX_HALFVEC_DIMS} dimensions; this model has {dims}")
            name = index_name(model_id)
            cur.execute(
                f"CREATE INDEX IF NOT EXISTS {name} ON unit_embeddings USING hnsw ((embedding_halfvec::halfvec({dims})) halfvec_cosine_ops) "
                f"WITH (m = {int(m)}, ef_construction = {int(ef_construction)}) WHERE model_id = %s AND embedding_halfvec IS NOT NULL".replace("%s", "'" + model_id.replace("'", "''") + "'")
            )
        conn.commit()
    forget_cache()
    return {"model_id": model_id, "dimensions": dims, "index": name, "m": m, "ef_construction": ef_construction, "pgvector": status["pgvector"], "forced": bool(force and not status["safe_for_hnsw"])}


def drop_ann_index(model_id: str, database_url: Optional[str] = None) -> Dict[str, Any]:
    with get_connection(database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT indexname FROM pg_indexes WHERE indexname LIKE %s", (index_name(model_id) + "%",))
            names = [r["indexname"] for r in cur.fetchall()]
            for n in names:
                cur.execute(f'DROP INDEX IF EXISTS "{n}"')
        conn.commit()
    forget_cache()
    return {"model_id": model_id, "dropped": names}
