from __future__ import annotations

"""
Tests for the merge of origin/master 75b73fd (streamed embedding slices, unembeddable-asset filter) and e064cd7
(over-long-line filter) with the Phase 5B resumable embedding, plus the follow-up fixes:
  - the long-line filter applies to CODE units only (BRD, book, wiki and framework prose stay embeddable)
  - skipped units are counted in a report and in the published stats, never hidden
  - an already-cached unit is never skipped
  - `indexed_text` is capped at insert (PostgreSQL tsvector limit), `content` stays verbatim and the cap is flagged
"""

import random
import string
import subprocess
from pathlib import Path

import pytest

import src.ingestion.pipeline as pipeline
from src.db.repository import MAX_INDEXED_TEXT_CHARS, KnowledgeRepository, _with_capped_index, cap_indexed_text
from src.ingestion.pipeline import _embed_units_with_cache, _is_embeddable, _not_embeddable_reason, ingest_repository
from src.providers.registry import get_provider_registry

LONG = "word " * 1200  # 6,000 characters on one line, with spaces (a contiguous alphanumeric run would count as an encoded blob)


def _unit(uid: str, text: str, unit_type: str = "code_file", path: str = "src/a.py", chash: str = "") -> dict:
    return {
        "unit_id": uid,
        "unit_type": unit_type,
        "symbol_or_path": path,
        "indexed_text": text,
        "content": text,
        "content_sha256": chash or f"h_{uid}",
    }


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


# ---------------------------------------------------------------- filter rules (no database)
def test_long_line_rule_is_code_only_and_reasons_are_reported():
    assert _not_embeddable_reason(_unit("a", "File: a (lang: py)\n" + LONG, "code_file")) == "long_line"
    assert _not_embeddable_reason(_unit("b", "File: b\n" + LONG, "code_symbol")) == "long_line"
    # Real prose must stay embeddable: a long BRD paragraph, a book passage, a wiki page, a framework doc table row
    for unit_type in ("brd_section", "brd_table", "wiki_chunk", "outline_node", "figure"):
        assert _not_embeddable_reason(_unit("c", "Header\n" + LONG, unit_type, path="docs/x.md")) is None
    assert _not_embeddable_reason(_unit("d", "ok", path="pub/static/app.min.js")) == "generated_asset_path"
    assert _not_embeddable_reason(_unit("e", "File: e\n" + "A" * 600, "code_file")) == "encoded_blob"
    assert _not_embeddable_reason(_unit("f", "File: f\nprint(1)\n" * 50)) is None
    assert _is_embeddable(_unit("g", "short")) is True and _is_embeddable(_unit("h", LONG)) is False


# ---------------------------------------------------------------- indexed_text cap (no database)
def test_indexed_text_cap_keeps_content_and_flags_the_unit():
    assert cap_indexed_text("short") == "short" and cap_indexed_text(None) is None
    big = "word " * 40000  # 200,000 chars
    capped = cap_indexed_text(big)
    assert len(capped) == MAX_INDEXED_TEXT_CHARS and big.startswith(capped)

    unit = {"unit_id": "u", "content": big, "indexed_text": big, "metadata": {"language": "py"}}
    out = _with_capped_index(unit)
    assert out["content"] == big  # verbatim, citations are checked against git or the PDF, not against indexed_text
    assert len(out["indexed_text"]) == MAX_INDEXED_TEXT_CHARS
    assert out["metadata"] == {"language": "py", "indexed_text_truncated": True, "indexed_text_original_chars": len(big)}
    assert unit["metadata"] == {"language": "py"}, "the caller's dict must not be mutated"
    small = {"unit_id": "s", "indexed_text": "ok"}
    assert _with_capped_index(small) is small


# ---------------------------------------------------------------- embedding merge (database + offline embedder)
class _Run:
    def __init__(self) -> None:
        self.events = []

    def progress(self, step, payload):
        self.events.append((step, payload))


def _ingest(kb_env, tmp_path: Path, pid: str) -> Path:
    repo = tmp_path / f"{pid}_repo"
    repo.mkdir()
    (repo / "app.py").write_text("def charge(amount):\n    return amount * 2\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "init")
    ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env)
    return repo


def test_embedding_slices_resume_batches_skip_report_and_cache_precedence(kb_env, tmp_path: Path, monkeypatch):
    pid = "proj_embed_merge"
    _ingest(kb_env, tmp_path, pid)
    repo = KnowledgeRepository(kb_env.database_url)
    registry = get_provider_registry()

    units = [_unit(f"u{i}", f"File: f{i}\nvalue {i}") for i in range(8)]
    units.append(_unit("long_code", "File: dump\n" + LONG, "code_file", chash="h_long_code"))
    units.append(_unit("long_brd", "Section 4\n" + LONG, "brd_section", path="docs/brd.pdf", chash="h_long_brd"))
    units.append(_unit("blob", "File: b\n" + "Z" * 700, "code_file", chash="h_blob"))

    monkeypatch.setattr(pipeline, "EMBED_FLUSH_SIZE", 4)  # force several slices
    run = _Run()
    report: dict = {}
    with repo.connect() as conn:
        model_id, new, hits = _embed_units_with_cache(repo, conn, pid, units, registry, run=run, batch_size=2, skip_report=report)
        stored = {r["unit_id"] for r in conn.execute("SELECT unit_id FROM unit_embeddings WHERE project_id = %s", (pid,)).fetchall()}

    # 8 plain units and the long BRD paragraph are embedded; the long code line and the blob are not
    assert new == 9 and hits == 0
    assert {f"u{i}" for i in range(8)} | {"long_brd"} <= stored
    assert "long_code" not in stored and "blob" not in stored
    # the skip is counted, with reasons and examples, never silent
    assert report["count"] == 2 and report["reasons"] == {"long_line": 1, "encoded_blob": 1}
    assert {e["unit_id"] for e in report["examples"]} == {"long_code", "blob"}
    # resumable mode commits per batch (batch_size=2) across slices
    assert len(run.events) >= 4 and all(step == "embed" for step, _ in run.events)
    assert run.events[-1][1]["vectors_committed"] == 9

    # An already-cached vector is reused even when the same content now sits in a "long line" code unit
    with repo.connect() as conn:
        twin = _unit("long_code_twin", "File: dump\n" + LONG, "code_file", chash="h_long_brd")  # same hash as the embedded BRD unit
        report2: dict = {}
        _model, new2, hits2 = _embed_units_with_cache(repo, conn, pid, [twin], registry, skip_report=report2)
        row = conn.execute("SELECT 1 FROM unit_embeddings WHERE project_id = %s AND unit_id = 'long_code_twin'", (pid,)).fetchone()
    assert new2 == 0 and hits2 == 1 and report2["count"] == 0 and row is not None


def test_ingest_reports_skipped_embeddings_in_published_stats(kb_env, tmp_path: Path):
    pid = "proj_embed_stats"
    repo = tmp_path / "stats_repo"
    repo.mkdir()
    (repo / "ok.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    (repo / "dump.py").write_text("DATA = '" + ("abc " * 3000) + "'\n", encoding="utf-8")  # one 12,000-char line, far below the 512 KB gate
    _git(repo, "init", "-q")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "init")

    result = ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env)
    skipped = result.get("embedding_skipped") or {}
    assert skipped.get("count", 0) >= 1 and skipped["reasons"].get("long_line", 0) >= 1

    repo_db = KnowledgeRepository(kb_env.database_url)
    with repo_db.connect() as conn:
        # the skipped unit is still stored, so it stays searchable by lexical and trigram search
        n = conn.execute(
            "SELECT count(*) AS c FROM knowledge_units WHERE project_id = %s AND symbol_or_path = 'dump.py'", (pid,)
        ).fetchone()["c"]
        stats = conn.execute("SELECT stats_json FROM snapshots WHERE project_id = %s AND status = 'published'", (pid,)).fetchone()["stats_json"]
    assert n >= 1
    assert stats["embedding_skipped"]["count"] == skipped["count"]


def test_insert_units_caps_indexed_text_so_the_tsvector_limit_cannot_abort_an_ingest(kb_env, tmp_path: Path):
    pid = "proj_index_cap"
    _ingest(kb_env, tmp_path, pid)
    repo = KnowledgeRepository(kb_env.database_url)
    rnd = random.Random(7)
    # distinct words: 1.2M characters give a ~1.7 MB tsvector, which PostgreSQL rejects ("string is too long for tsvector")
    huge = " ".join("".join(rnd.choices(string.ascii_lowercase, k=rnd.randint(4, 9))) for _ in range(160000))
    with repo.connect() as conn:
        row = conn.execute("SELECT snapshot_id, source_id FROM knowledge_units WHERE project_id = %s LIMIT 1", (pid,)).fetchone()
        unit = {
            "unit_id": "u_huge", "project_id": pid, "snapshot_id": row["snapshot_id"], "source_id": row["source_id"],
            "unit_type": "brd_section", "content": huge, "indexed_text": huge, "content_sha256": "h_huge",
            "parser_version": "test", "metadata": {},
        }
        repo.insert_units(conn, [unit])  # would raise without the cap
        got = conn.execute(
            "SELECT length(content) AS clen, length(indexed_text) AS ilen, metadata FROM knowledge_units WHERE project_id = %s AND unit_id = 'u_huge'",
            (pid,),
        ).fetchone()
    assert got["clen"] == len(huge) and got["ilen"] == MAX_INDEXED_TEXT_CHARS
    assert got["metadata"]["indexed_text_truncated"] is True and got["metadata"]["indexed_text_original_chars"] == len(huge)


# ---------------------------------------------------------------- completeness: nothing may be silently missed
class _FlakyEmbedder:
    """Wraps the real offline embedder and refuses any text containing REJECT, like a provider content-safety 422."""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def embed_texts(self, texts, input_type="passage"):
        vecs = self._inner.embed_texts(texts, input_type=input_type)
        return [None if "REJECT" in t else v for t, v in zip(texts, vecs)]


class _FlakyRegistry:
    def __init__(self, inner):
        self._inner = inner

    def get_embedder(self, allow_offline_fallback=True):
        return _FlakyEmbedder(self._inner.get_embedder(allow_offline_fallback=allow_offline_fallback))


def _stored(conn, pid: str, prefix: str) -> set:
    rows = conn.execute("SELECT unit_id FROM unit_embeddings WHERE project_id = %s AND unit_id LIKE %s", (pid, prefix + "%")).fetchall()
    return {r["unit_id"] for r in rows}


def test_every_embeddable_unit_is_embedded_at_every_slice_boundary(kb_env, tmp_path: Path):
    """Slice size 7 against 0, 1, 6, 7, 8, 13, 14 and 15 units (just below, at and just above each boundary), in the
    plain and in the resumable (per-batch commit) mode: every unit gets exactly one vector, and a second run is all cache."""
    pid = "proj_slice_bounds"
    _ingest(kb_env, tmp_path, pid)
    repo = KnowledgeRepository(kb_env.database_url)
    registry = get_provider_registry()
    with repo.connect() as conn:
        for resumable in (False, True):
            for n in (0, 1, 6, 7, 8, 13, 14, 15):
                tag = f"b{int(resumable)}n{n}_"
                units = [_unit(f"{tag}{i}", f"File: {tag}{i}\nvalue {tag}{i}", chash=f"h_{tag}{i}") for i in range(n)]
                rep: dict = {}
                _m, new, hits = _embed_units_with_cache(
                    repo, conn, pid, units, registry, run=_Run() if resumable else None,
                    batch_size=3 if resumable else None, skip_report=rep, flush_size=7,
                )
                assert (new, hits) == (n, 0), (resumable, n, new, hits)
                assert _stored(conn, pid, tag) == {u["unit_id"] for u in units}, (resumable, n)
                assert rep["count"] == 0
                # idempotent: the second run reuses every vector and adds nothing
                _m, new2, hits2 = _embed_units_with_cache(repo, conn, pid, units, registry, flush_size=7)
                assert (new2, hits2) == (0, n), (resumable, n, new2, hits2)
                assert len(_stored(conn, pid, tag)) == n


def test_real_default_slice_size_covers_a_project_just_over_one_slice(kb_env, tmp_path: Path, monkeypatch):
    """The production default (5000): 5001 units must give two slices and 5001 vectors, none lost in the last partial slice."""
    pid = "proj_slice_default"
    _ingest(kb_env, tmp_path, pid)
    repo = KnowledgeRepository(kb_env.database_url)
    registry = get_provider_registry()
    assert pipeline.EMBED_FLUSH_SIZE == 5000
    calls = []
    real = repo.get_cached_embeddings
    monkeypatch.setattr(repo, "get_cached_embeddings", lambda *a, **k: (calls.append(len(a[3])), real(*a, **k))[1])
    units = [_unit(f"d{i}", f"File: d{i}\nvalue d{i}", chash=f"h_d{i}") for i in range(5001)]
    with repo.connect() as conn:
        _m, new, hits = _embed_units_with_cache(repo, conn, pid, units, registry)
        assert (new, hits) == (5001, 0)
        assert len(_stored(conn, pid, "d")) == 5001
    assert calls == [5000, 1]


def test_duplicate_content_across_slices_still_gets_every_unit_a_vector(kb_env, tmp_path: Path):
    pid = "proj_slice_dupes"
    _ingest(kb_env, tmp_path, pid)
    repo = KnowledgeRepository(kb_env.database_url)
    registry = get_provider_registry()
    units = [_unit(f"q{i}", f"File: same{i % 3}\nvalue {i % 3}", chash=f"h_same{i % 3}") for i in range(10)]
    with repo.connect() as conn:
        _m, new, hits = _embed_units_with_cache(repo, conn, pid, units, registry, flush_size=4)
        assert new == 3 and hits == 6  # 3 distinct contents embedded once; slices 2 and 3 reuse them
        assert _stored(conn, pid, "q") == {u["unit_id"] for u in units}  # but all 10 units have a row


def test_twin_of_a_filtered_unit_is_embedded_and_not_reported_as_skipped(kb_env, tmp_path: Path):
    pid = "proj_slice_twin"
    _ingest(kb_env, tmp_path, pid)
    repo = KnowledgeRepository(kb_env.database_url)
    registry = get_provider_registry()
    code = _unit("t_code", "File: dump\n" + LONG, "code_file", chash="h_twin")  # filtered by the long-line rule
    prose = _unit("t_brd", "Section\n" + LONG, "brd_section", path="docs/brd.pdf", chash="h_twin")  # same content, embeddable
    rep: dict = {}
    with repo.connect() as conn:
        _m, new, _h = _embed_units_with_cache(repo, conn, pid, [code, prose], registry, skip_report=rep)
        assert new == 1 and _stored(conn, pid, "t_") == {"t_code", "t_brd"}
    assert rep["count"] == 0


def test_provider_refusals_are_counted_as_missing_vectors(kb_env, tmp_path: Path):
    pid = "proj_slice_reject"
    _ingest(kb_env, tmp_path, pid)
    repo = KnowledgeRepository(kb_env.database_url)
    units = [_unit(f"r{i}", f"File: r{i}\n{'REJECT' if i in (1, 3) else 'fine'} {i}", chash=f"h_r{i}") for i in range(5)]
    rep: dict = {}
    with repo.connect() as conn:
        _m, new, _h = _embed_units_with_cache(repo, conn, pid, units, _FlakyRegistry(get_provider_registry()), skip_report=rep, flush_size=2)
        assert new == 3 and _stored(conn, pid, "r") == {"r0", "r2", "r4"}
    assert rep["count"] == 2 and rep["reasons"] == {"provider_rejected": 2}
    assert {e["unit_id"] for e in rep["examples"]} == {"r1", "r3"}


def test_skipped_units_stay_searchable_and_are_visible_in_reconcile(kb_env, tmp_path: Path):
    from src.ingestion.reconciler import reconcile_project
    from src.retrieval.hybrid_search import hybrid_search

    pid = "proj_skip_visible"
    repo = tmp_path / "skip_repo"
    repo.mkdir()
    (repo / "ok.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    (repo / "dump.py").write_text("DATA = 'zzrarelongtoken " + ("abc " * 3000) + "'\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "init")
    ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env)

    # not embedded, but still found by the lexical branch: the KB does not lose the file
    res = hybrid_search(pid, "zzrarelongtoken", settings=kb_env)
    assert any("dump.py" in (r.get("citation") or "") for r in res["results"])

    # and the gap is visible, not hidden
    report = reconcile_project(pid, settings=kb_env)
    assert report["counts"]["units_without_embedding"] >= 1
    assert report["counts"]["units_without_embedding_by_type"].get("code_file", 0) >= 1
    assert report["status"] == "in-sync"  # a lexical-only unit is information, not drift


# ---------------------------------------------------------------- slicing must not change what is stored or found
def test_slice_size_changes_nothing_about_vectors_or_search_results(kb_env, tmp_path: Path, monkeypatch):
    """A file is cut into units by the chunker BEFORE embedding; a slice is only a batch of units. So splitting the units of
    one file across slices (slice size 2 against a 5-chunk markdown file) must give identical vectors and identical search.
    Proven on ONE project (same unit ids, same everything): embed with slice size 2, search, delete every vector, re-embed
    with slice size 5000, search again. Vectors and the full ordered result lists must be identical."""
    from src.config import get_settings
    from src.retrieval.hybrid_search import hybrid_search

    repo = tmp_path / "slice_equiv_repo"
    repo.mkdir()
    for i in range(6):
        (repo / f"mod{i}.py").write_text(
            f"def handler_{i}(order):\n    \"\"\"Handle refund window rule {i}.\"\"\"\n    return order * {i}\n\n"
            f"def helper_{i}(x):\n    return x + {i}\n", encoding="utf-8")
    (repo / "NOTES.md").write_text("\n".join(f"line {n}: the settlement ledger rule {n % 7} applies to wallet {n}" for n in range(600)), encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "init")

    pid = "proj_slice_equiv"
    monkeypatch.setenv("INGEST_EMBED_FLUSH_SIZE", "2")  # tiny slices: the 5-chunk NOTES.md is split across slices
    get_settings.cache_clear()
    settings = get_settings()
    ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=settings)

    queries = ("handler_3 refund window", "settlement ledger rule 4 wallet", "helper_5", "order refund")

    def search_all():
        return {q: [r["citation"] for r in hybrid_search(pid, q, settings=settings, top_k=8)["results"]] for q in queries}

    def vectors(conn):
        return {r["unit_id"]: list(r["embedding_arr"]) for r in conn.execute(
            "SELECT unit_id, embedding_arr FROM unit_embeddings WHERE project_id = %s", (pid,)).fetchall()}

    repo_db = KnowledgeRepository(settings.database_url)
    with repo_db.connect() as conn:
        units = [dict(r) for r in conn.execute(
            "SELECT unit_id, unit_type, symbol_or_path, indexed_text, content_sha256 FROM knowledge_units "
            "WHERE project_id = %s AND valid_until IS NULL", (pid,)).fetchall()]
        small_vecs = vectors(conn)
    found_small = search_all()
    assert len(units) >= 12 and all(found_small.values())
    notes_chunks = [u for u in units if u["symbol_or_path"] == "NOTES.md"]
    assert len(notes_chunks) >= 4, "the file under test must be split into several units"
    assert set(small_vecs) == {u["unit_id"] for u in units}, "every unit has a vector after the small-slice ingest"

    with repo_db.connect() as conn:  # wipe every vector, then embed the very same units with the production slice size
        conn.execute("DELETE FROM unit_embeddings WHERE project_id = %s", (pid,))
        conn.commit()
        _embed_units_with_cache(repo_db, conn, pid, units, get_provider_registry(), flush_size=5000)
        big_vecs = vectors(conn)
    found_big = search_all()

    assert small_vecs == big_vecs        # bit-identical vector for every unit
    assert found_small == found_big      # identical ordered search results for every query
