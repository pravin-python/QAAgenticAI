from __future__ import annotations

"""
Embedding: slices, reduced texts instead of skips, retries of refused chunks, content-addressed cache, `indexed_text` cap,
vector coverage and the evaluation metrics that show what the vectors add.

Merge of origin/master 75b73fd (streamed slices) and e064cd7 (over-long-line filter) with the Phase 5B resumable embedding.
The follow-up rules, each enforced below:
  - NOTHING is skipped: a unit that cannot be embedded as its full text is embedded as a reduced text; a refused chunk is retried
  - the cache key is the hash of the text that was embedded, so identical content at different paths gets its own vector
  - every reduced or missing vector is counted (ingest report, published stats, reconcile) and low coverage shows in `search`
  - `indexed_text` is capped at insert (tsvector limit); `content` stays verbatim
"""

import json
import random
import string
import subprocess
from pathlib import Path

import pytest

import src.ingestion.pipeline as pipeline
from src.db.repository import MAX_INDEXED_TEXT_CHARS, KnowledgeRepository, _with_capped_index, cap_indexed_text
from src.ingestion import embed_text as et
from src.ingestion.pipeline import _embed_units_with_cache, count_capped_units, ingest_repository
from src.providers.registry import get_provider_registry

LONG = "word " * 1200  # 6,000 characters on one line, with spaces (a contiguous alphanumeric run would count as an encoded blob)


def _unit(uid: str, text: str, unit_type: str = "code_file", path: str = "src/a.py") -> dict:
    return {"unit_id": uid, "unit_type": unit_type, "symbol_or_path": path, "indexed_text": text, "content": text,
            "content_sha256": f"h_{uid}"}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def _init_repo(repo: Path) -> None:
    _git(repo, "init", "-q")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "init")


def _ingest(kb_env, tmp_path: Path, pid: str) -> Path:
    repo = tmp_path / f"{pid}_repo"
    repo.mkdir()
    (repo / "app.py").write_text("def charge(amount):\n    return amount * 2\n", encoding="utf-8")
    _init_repo(repo)
    ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env)
    return repo


class _Run:
    def __init__(self) -> None:
        self.events = []

    def progress(self, step, payload):
        self.events.append((step, payload))


def _stored(conn, pid: str, prefix: str) -> set:
    rows = conn.execute("SELECT unit_id FROM unit_embeddings WHERE project_id = %s AND unit_id LIKE %s", (pid, prefix + "%")).fetchall()
    return {r["unit_id"] for r in rows}


def _keys(conn, pid: str, prefix: str) -> dict:
    rows = conn.execute("SELECT unit_id, content_sha256 FROM unit_embeddings WHERE project_id = %s AND unit_id LIKE %s", (pid, prefix + "%")).fetchall()
    return {r["unit_id"]: r["content_sha256"] for r in rows}


# =====================================================================================================================
# What text a unit is embedded as (no database)
# =====================================================================================================================
def test_plan_full_text_for_normal_units_and_for_long_prose():
    normal = _unit("a", "File: a.py (lang: py)\ndef f():\n    return 1")
    assert et.plan_embed_text(normal) == et.EmbedPlan(normal["indexed_text"], None)
    # a long BRD paragraph, book passage, wiki page or framework table row is real prose: embedded in full
    for unit_type in ("brd_section", "brd_table", "wiki_chunk", "outline_node", "figure"):
        u = _unit("p", "Section 4\n" + LONG, unit_type, path="docs/x.md")
        assert et.plan_embed_text(u) == et.EmbedPlan(u["indexed_text"], None), unit_type


def test_plan_bounded_text_for_over_long_code_lines_keeps_the_header():
    u = _unit("c", "File: dump.py (lang: py, lines 1-3)\nDATA = '" + LONG + "'\nprint(DATA)", "code_file", path="dump.py")
    plan = et.plan_embed_text(u)
    assert plan.reason == et.LONG_LINE_BOUNDED
    assert plan.text.startswith("File: dump.py (lang: py)\n")  # the header is kept, without its line range
    assert len(plan.text) <= et.BOUNDED_MAX_CHARS
    assert et.embed_key(plan.text) != et.embed_key(u["indexed_text"])


def _php_method(lines: str, body: str) -> dict:
    prefix = f"Code php_method app/Model/Cart.php::Vendor\\Model\\Cart::customCartMethod (module: app, lines {lines})"
    return _unit("m", f"{prefix}\n{body}", "code_symbol", path="app/Model/Cart.php::Vendor\\Model\\Cart::customCartMethod")


def test_line_shift_alone_keeps_the_cache_key_of_a_code_unit():
    body = "public function customCartMethod()\n{\n    return $this->cart;\n}"
    before, after = et.plan_embed_text(_php_method("120-123", body)), et.plan_embed_text(_php_method("121-124", body))
    assert before == after and before.reason is None  # a line added ABOVE the method: same text, same key, no re-embed
    assert before.text.startswith("Code php_method app/Model/Cart.php::Vendor\\Model\\Cart::customCartMethod (module: app)\n")
    assert "lines 120" not in before.text

    changed = et.plan_embed_text(_php_method("120-124", body.replace("return", "$cart->delete();\n    return")))
    assert et.embed_key(changed.text) != et.embed_key(before.text)  # a change to the method's own code is re-embedded

    # file chunks, api contracts and the header-only asset plan lose the range too
    assert et.plan_embed_text(_unit("f", "File: etc/di.xml (lang: xml, lines 121-240)\n<config/>")).text == "File: etc/di.xml (lang: xml)\n<config/>"
    api = _unit("a", "Code api_contract api.yaml::GET /cart (lines 10-40)  GET /cart -> 200\nget: {}", "code_symbol", path="api.yaml::GET /cart")
    assert et.plan_embed_text(api).text == "Code api_contract api.yaml::GET /cart  GET /cart -> 200\nget: {}"
    asset = _unit("s", "File: pub/static/app.min.js (lang: js, lines 1-120)\nvar a=1;", path="pub/static/app.min.js")
    assert et.plan_embed_text(asset).text == "File: pub/static/app.min.js (lang: js)\n[generated asset, content omitted]"


def test_line_range_is_only_stripped_from_code_headers_and_indexed_text_is_untouched():
    prose = _unit("p", "Section 3 (lines 4-9)\nThe refund window is 14 days.", "brd_section", path="docs/brd.md")
    assert et.plan_embed_text(prose).text == prose["indexed_text"]  # not code: embedded as written
    code = _php_method("5-9", "lines 5-9 of the body stay")
    et.plan_embed_text(code)
    assert code["indexed_text"].startswith("Code php_method") and "(module: app, lines 5-9)" in code["indexed_text"]
    assert "lines 5-9 of the body stay" in et.plan_embed_text(code).text  # only the header line is rewritten


def test_plan_header_only_for_generated_assets_and_blob_stripping_keeps_the_prose():
    asset = et.plan_embed_text(_unit("m", "File: pub/static/app.min.js (lang: js)\nvar a=1;" * 5, path="pub/static/app.min.js"))
    assert asset.reason == et.ASSET_HEADER_ONLY and asset.text.startswith("File: pub/static/app.min.js (lang: js)") and "var a" not in asset.text

    blob = "A" * 700
    brd = et.plan_embed_text(_unit("b", f"Section 2\nThe logo is {blob} and the payment window is 14 days.", "brd_section", path="docs/brd.md"))
    assert brd.reason == et.BLOB_STRIPPED and et.BLOB_PLACEHOLDER in brd.text and blob not in brd.text
    assert "payment window is 14 days" in brd.text  # the prose around the blob survives


def test_retry_ladder_is_body_then_half_then_header():
    plan = et.EmbedPlan("File: x.py (lang: py)\n" + "line of code\n" * 200)
    ladder = et.retry_plans(plan)
    assert [reason for reason, _ in ladder] == [et.PROVIDER_RETRY_BODY, et.PROVIDER_RETRY_HALF, et.PROVIDER_RETRY_HEADER]
    assert ladder[0][1] == ("line of code\n" * 200).strip()  # the body, without the header line the provider's filter often refuses
    assert ladder[1][1] == plan.text[: len(plan.text) // 2] and ladder[2][1] == "File: x.py (lang: py)"
    assert et.retry_plans(et.EmbedPlan("File: x.py (lang: py)")) == []  # a header-only text has nothing left to reduce


def test_embed_key_is_the_hash_of_the_embedded_text_so_paths_are_separate():
    import hashlib

    a = et.plan_embed_text(_unit("a", "File: one/util.py (lang: py)\nreturn 1", path="one/util.py"))
    b = et.plan_embed_text(_unit("b", "File: two/util.py (lang: py)\nreturn 1", path="two/util.py"))  # identical body, other path
    assert et.embed_key(a.text) != et.embed_key(b.text)
    assert et.embed_key(a.text) == hashlib.sha256(a.text.encode("utf-8")).hexdigest()


# =====================================================================================================================
# indexed_text cap (no database)
# =====================================================================================================================
def test_indexed_text_cap_keeps_content_and_flags_the_unit():
    assert cap_indexed_text("short") == "short" and cap_indexed_text(None) is None
    big = "word " * 40000  # 200,000 chars
    capped = cap_indexed_text(big)
    assert len(capped) == MAX_INDEXED_TEXT_CHARS and big.startswith(capped)

    unit = {"unit_id": "u", "content": big, "indexed_text": big, "metadata": {"language": "py"}}
    out = _with_capped_index(unit)
    assert out["content"] == big  # verbatim: citations are checked against git or the PDF, not against indexed_text
    assert len(out["indexed_text"]) == MAX_INDEXED_TEXT_CHARS
    assert out["metadata"] == {"language": "py", "indexed_text_truncated": True, "indexed_text_original_chars": len(big)}
    assert unit["metadata"] == {"language": "py"}, "the caller's dict must not be mutated"
    small = {"unit_id": "s", "indexed_text": "ok"}
    assert _with_capped_index(small) is small
    assert count_capped_units([unit, small, {"indexed_text": None}]) == 1


# =====================================================================================================================
# Completeness: every unit gets a vector, at every slice boundary, in both modes
# =====================================================================================================================
def test_every_unit_is_embedded_at_every_slice_boundary(kb_env, tmp_path: Path):
    """Slice size 7 against 0, 1, 6, 7, 8, 13, 14 and 15 units (just below, at and just above each boundary), in the plain
    and in the resumable (per-batch commit) mode: every unit gets exactly one vector, and a second run is all cache."""
    pid = "proj_slice_bounds"
    _ingest(kb_env, tmp_path, pid)
    repo = KnowledgeRepository(kb_env.database_url)
    registry = get_provider_registry()
    with repo.connect() as conn:
        for resumable in (False, True):
            for n in (0, 1, 6, 7, 8, 13, 14, 15):
                tag = f"b{int(resumable)}n{n}_"
                units = [_unit(f"{tag}{i}", f"File: {tag}{i}\nvalue {tag}{i}") for i in range(n)]
                rep: dict = {}
                _m, new, hits = _embed_units_with_cache(
                    repo, conn, pid, units, registry, run=_Run() if resumable else None,
                    batch_size=3 if resumable else None, skip_report=rep, flush_size=7,
                )
                assert (new, hits) == (n, 0), (resumable, n, new, hits)
                assert _stored(conn, pid, tag) == {u["unit_id"] for u in units}, (resumable, n)
                assert rep["count"] == 0
                _m, new2, hits2 = _embed_units_with_cache(repo, conn, pid, units, registry, flush_size=7)  # idempotent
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
    units = [_unit(f"d{i}", f"File: d{i}\nvalue d{i}") for i in range(5001)]
    with repo.connect() as conn:
        _m, new, hits = _embed_units_with_cache(repo, conn, pid, units, registry)
        assert (new, hits) == (5001, 0)
        assert len(_stored(conn, pid, "d")) == 5001
    assert calls == [5000, 1]


def test_duplicate_texts_across_slices_still_give_every_unit_a_vector(kb_env, tmp_path: Path):
    pid = "proj_slice_dupes"
    _ingest(kb_env, tmp_path, pid)
    repo = KnowledgeRepository(kb_env.database_url)
    units = [_unit(f"q{i}", f"File: same{i % 3}\nvalue {i % 3}") for i in range(10)]
    with repo.connect() as conn:
        _m, new, hits = _embed_units_with_cache(repo, conn, pid, units, get_provider_registry(), flush_size=4)
        assert new == 3 and hits == 6  # 3 distinct texts embedded once; slices 2 and 3 reuse them
        assert _stored(conn, pid, "q") == {u["unit_id"] for u in units}  # but all 10 units have a row


# =====================================================================================================================
# Nothing is skipped: reduced texts, counted
# =====================================================================================================================
def test_reduced_units_get_a_vector_and_are_counted_by_reason(kb_env, tmp_path: Path):
    pid = "proj_reduced"
    _ingest(kb_env, tmp_path, pid)
    repo = KnowledgeRepository(kb_env.database_url)
    registry = get_provider_registry()
    units = [
        _unit("ok", "File: ok.py\ndef ok():\n    return 1"),
        _unit("longcode", "File: dump.py\nDATA = '" + LONG + "'", "code_file", path="dump.py"),
        _unit("asset", "File: pub/app.min.js\nvar a=1;", "code_file", path="pub/app.min.js"),
        _unit("blobbrd", "Section 2\nThe key is " + "Q" * 700 + " rotate it yearly.", "brd_section", path="docs/brd.md"),
        _unit("longbrd", "Section 5\n" + LONG, "brd_section", path="docs/brd.md"),
    ]
    rep: dict = {}
    with repo.connect() as conn:
        _m, new, hits = _embed_units_with_cache(repo, conn, pid, units, registry, skip_report=rep)
        assert new == 5 and hits == 0
        assert _stored(conn, pid, "") >= {u["unit_id"] for u in units}  # every unit has a vector, none skipped
        keys = _keys(conn, pid, "")
    assert rep["missing"] == 0 and rep["reduced"] == 3 and rep["count"] == 3
    assert rep["reasons"] == {et.LONG_LINE_BOUNDED: 1, et.ASSET_HEADER_ONLY: 1, et.BLOB_STRIPPED: 1}
    # the long BRD paragraph is real prose: embedded in full and not reported
    assert keys["longbrd"] == et.embed_key(units[4]["indexed_text"])
    assert keys["longcode"] == et.embed_key(et.plan_embed_text(units[1]).text)

    # a second run reuses every vector (the reduced ones too) and still reports the same reductions
    rep2: dict = {}
    with repo.connect() as conn:
        _m, new2, hits2 = _embed_units_with_cache(repo, conn, pid, units, registry, skip_report=rep2)
    assert new2 == 0 and hits2 == 5 and rep2["reasons"] == rep["reasons"]


def test_identical_content_at_different_paths_gets_separate_vectors(kb_env, tmp_path: Path):
    pid = "proj_two_paths"
    _ingest(kb_env, tmp_path, pid)
    repo = KnowledgeRepository(kb_env.database_url)
    one = _unit("p1", "File: one/util.py (lang: py)\nreturn 1", path="one/util.py")
    two = _unit("p2", "File: two/util.py (lang: py)\nreturn 1", path="two/util.py")
    one["content_sha256"] = two["content_sha256"] = "same_content_hash"  # what the old cache key would have collided on
    with repo.connect() as conn:
        _m, new, hits = _embed_units_with_cache(repo, conn, pid, [one, two], get_provider_registry())
        keys = _keys(conn, pid, "p")
    assert new == 2 and hits == 0 and keys["p1"] != keys["p2"]


# =====================================================================================================================
# Refused chunks are retried, then reported
# =====================================================================================================================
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


def test_refused_chunks_are_retried_body_half_header_pieces_and_only_then_reported_missing(kb_env, tmp_path: Path):
    pid = "proj_retry"
    _ingest(kb_env, tmp_path, pid)
    repo = KnowledgeRepository(kb_env.database_url)
    body = "fine words here " * 100  # 1,600 characters, so a half text exists
    clean_lines = "\n".join(f"line {i} of clean code" for i in range(14))
    units = [
        _unit("r_ok", "File: r_ok\n" + body),
        _unit("r_body", "File: r_body REJECT\n" + body),                                   # only the header line is refused: the body stage recovers it
        _unit("r_half", "File: r_half\n" + body + "REJECT in the tail " + body),          # refused whole and as a body, the first half is clean
        _unit("r_head", "File: r_head\nREJECT at the start " + body),                       # refused whole, as a body and as a half, the header is clean
        _unit("r_pool", "File: r_pool REJECT\nREJECT first line\n" + clean_lines),         # header and body refused: embedded in line pieces and averaged
        _unit("r_none", "File: r_none REJECT\n" + "REJECT\n" * 30),                        # every part is refused
    ]
    rep: dict = {}
    registry = _FlakyRegistry(get_provider_registry())
    with repo.connect() as conn:
        _m, new, _h = _embed_units_with_cache(repo, conn, pid, units, registry, skip_report=rep)
        stored = _stored(conn, pid, "r_")
        keys = _keys(conn, pid, "r_")
    assert stored == {"r_ok", "r_body", "r_half", "r_head", "r_pool"}  # r_none has no vector at all
    assert rep["reasons"] == {et.PROVIDER_RETRY_BODY: 1, et.PROVIDER_RETRY_HALF: 1, et.PROVIDER_RETRY_HEADER: 1,
                              et.PROVIDER_PIECE_POOLED: 1, et.PROVIDER_REJECTED: 1}
    assert rep["reduced"] == 4 and rep["missing"] == 1 and rep["count"] == 5
    # the retry vectors are keyed by the text that was really embedded
    half_text = units[2]["indexed_text"][: len(units[2]["indexed_text"]) // 2]
    assert keys["r_body"] == et.embed_key(units[1]["indexed_text"].split("\n", 1)[1].strip())
    assert keys["r_half"] == et.embed_key(half_text) and keys["r_head"] == et.embed_key("File: r_head")
    assert {e["unit_id"] for e in rep["examples"]} == {"r_body", "r_half", "r_head", "r_pool", "r_none"}


def test_pool_vectors_is_a_unit_length_mean():
    pooled = et.pool_vectors([[1.0, 0.0], [0.0, 1.0]])
    assert abs(sum(x * x for x in pooled) - 1.0) < 1e-9 and abs(pooled[0] - pooled[1]) < 1e-9
    assert et.body_pieces("File: x\n" + "\n".join(f"l{i}" for i in range(13))) == ["l0\nl1\nl2\nl3\nl4\nl5", "l6\nl7\nl8\nl9\nl10\nl11", "l12"]


def test_resumable_mode_commits_each_batch_and_keeps_the_retry_accounting(kb_env, tmp_path: Path):
    pid = "proj_retry_run"
    _ingest(kb_env, tmp_path, pid)
    repo = KnowledgeRepository(kb_env.database_url)
    units = [_unit(f"s{i}", f"File: s{i}\nvalue {i}") for i in range(6)] + [_unit("s_bad", "File: s_bad REJECT\nREJECT body")]
    run, rep = _Run(), {}
    with repo.connect() as conn:
        _embed_units_with_cache(repo, conn, pid, units, _FlakyRegistry(get_provider_registry()), run=run, batch_size=2, flush_size=4, skip_report=rep)
        assert _stored(conn, pid, "s") == {f"s{i}" for i in range(6)}
    assert len(run.events) >= 3 and rep["missing"] == 1 and rep["reasons"] == {et.PROVIDER_REJECTED: 1}


# =====================================================================================================================
# Slicing changes nothing about vectors or search
# =====================================================================================================================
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
    _init_repo(repo)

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
    assert len([u for u in units if u["symbol_or_path"] == "NOTES.md"]) >= 4, "the file under test must be split into several units"
    assert set(small_vecs) == {u["unit_id"] for u in units}, "every unit has a vector after the small-slice ingest"

    with repo_db.connect() as conn:  # wipe every vector, then embed the very same units with the production slice size
        conn.execute("DELETE FROM unit_embeddings WHERE project_id = %s", (pid,))
        conn.commit()
        _embed_units_with_cache(repo_db, conn, pid, units, get_provider_registry(), flush_size=5000)
        big_vecs = vectors(conn)
    found_big = search_all()

    assert small_vecs == big_vecs        # bit-identical vector for every unit
    assert found_small == found_big      # identical ordered search results for every query


# =====================================================================================================================
# End to end: stats, search, coverage flag, vector toggle, reconcile
# =====================================================================================================================
def _dump_repo(tmp_path: Path, name: str) -> Path:
    repo = tmp_path / name
    repo.mkdir()
    (repo / "ok.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    (repo / "dump.py").write_text("DATA = 'zzrarelongtoken " + ("abc " * 3000) + "'\n", encoding="utf-8")  # one 12,000-char line
    _init_repo(repo)
    return repo


def test_ingest_reports_reductions_in_published_stats_and_the_unit_stays_findable(kb_env, tmp_path: Path):
    from src.retrieval.hybrid_search import hybrid_search

    pid = "proj_reduced_stats"
    result = ingest_repository(pid, str(_dump_repo(tmp_path, "stats_repo")), compile_wiki_with_llm=False, settings=kb_env)
    skipped = result["embedding_skipped"]
    assert skipped["reduced"] >= 1 and skipped["missing"] == 0 and skipped["reasons"].get(et.LONG_LINE_BOUNDED, 0) >= 1
    assert result["indexed_text_truncated"] == 0

    repo_db = KnowledgeRepository(kb_env.database_url)
    with repo_db.connect() as conn:
        stats = conn.execute("SELECT stats_json FROM snapshots WHERE project_id = %s AND status = 'published'", (pid,)).fetchone()["stats_json"]
        dump = conn.execute(
            "SELECT ku.unit_id, ue.unit_id AS vec FROM knowledge_units ku LEFT JOIN unit_embeddings ue "
            "ON ue.project_id = ku.project_id AND ue.unit_id = ku.unit_id WHERE ku.project_id = %s AND ku.symbol_or_path = 'dump.py'", (pid,)).fetchall()
    assert stats["embedding_skipped"]["reduced"] == skipped["reduced"]
    assert dump and all(r["vec"] for r in dump), "the over-long unit has a vector (of its bounded text)"

    res = hybrid_search(pid, "zzrarelongtoken", settings=kb_env)  # and the lexical branch finds it by its rare token
    assert any("dump.py" in (r.get("citation") or "") for r in res["results"])


def test_low_vector_coverage_is_reported_in_search_and_a_full_index_is_not(kb_env, tmp_path: Path):
    from src.retrieval.hybrid_search import clear_vector_coverage_cache, hybrid_search

    pid = "proj_coverage"
    ingest_repository(pid, str(_dump_repo(tmp_path, "coverage_repo")), compile_wiki_with_llm=False, settings=kb_env)
    settings = kb_env.model_copy(update={"vector_coverage_min_units": 1, "vector_coverage_warn": 0.9})

    clear_vector_coverage_cache()
    full = hybrid_search(pid, "charge refund", settings=settings)
    assert full["vector_coverage"]["ratio"] == 1.0
    assert not any(d.startswith("vector_coverage_low") for d in full["degraded"])

    repo_db = KnowledgeRepository(kb_env.database_url)
    with repo_db.connect() as conn:  # lose half of the vectors
        ids = [r["unit_id"] for r in conn.execute("SELECT unit_id FROM unit_embeddings WHERE project_id = %s ORDER BY unit_id", (pid,)).fetchall()]
        conn.execute("DELETE FROM unit_embeddings WHERE project_id = %s AND unit_id = ANY(%s)", (pid, ids[: len(ids) // 2 + 1]))
        conn.commit()
    clear_vector_coverage_cache()
    low = hybrid_search(pid, "charge refund", settings=settings)
    assert low["vector_coverage"]["ratio"] < 0.9 and low["vector_coverage"]["embedded"] < low["vector_coverage"]["units"]
    assert any(d.startswith("vector_coverage_low:") for d in low["degraded"])

    tiny = kb_env.model_copy(update={"vector_coverage_min_units": 10_000})  # a project below the minimum size stays quiet
    clear_vector_coverage_cache()
    assert not any(d.startswith("vector_coverage_low") for d in hybrid_search(pid, "charge refund", settings=tiny)["degraded"])


def test_vector_branch_can_be_switched_off_and_says_so(kb_env, tmp_path: Path):
    from src.retrieval.hybrid_search import hybrid_search

    pid = "proj_vector_off"
    ingest_repository(pid, str(_dump_repo(tmp_path, "off_repo")), compile_wiki_with_llm=False, settings=kb_env)
    on = hybrid_search(pid, "ok", settings=kb_env)
    off = hybrid_search(pid, "ok", settings=kb_env.model_copy(update={"enable_vector_branch": False}))
    assert on["engines"]["vector"] not in ("off", "failed")
    assert off["engines"]["vector"] == "off" and "vector_branch_off:disabled_by_setting" in off["degraded"]
    assert off["vector_coverage"] is None and off["results"], "lexical and trigram search still answer"


def test_reconcile_reports_missing_vectors_and_truncated_units_without_calling_them_drift(kb_env, tmp_path: Path):
    from src.ingestion.reconciler import reconcile_project

    pid = "proj_reconcile_counts"
    ingest_repository(pid, str(_dump_repo(tmp_path, "rc_repo")), compile_wiki_with_llm=False, settings=kb_env)
    repo = KnowledgeRepository(kb_env.database_url)
    rnd = random.Random(3)
    huge = " ".join("".join(rnd.choices(string.ascii_lowercase, k=rnd.randint(4, 9))) for _ in range(40000))  # ~300k characters
    with repo.connect() as conn:
        row = conn.execute("SELECT snapshot_id, source_id FROM knowledge_units WHERE project_id = %s LIMIT 1", (pid,)).fetchone()
        repo.insert_units(conn, [{"unit_id": "u_big", "project_id": pid, "snapshot_id": row["snapshot_id"], "source_id": row["source_id"],
                                  "unit_type": "brd_section", "content": huge, "indexed_text": huge, "content_sha256": "h_big",
                                  "parser_version": "test", "metadata": {}}])  # no vector for it, and its index copy is capped
    report = reconcile_project(pid, settings=kb_env)
    assert report["counts"]["units_without_embedding"] >= 1
    assert report["counts"]["units_without_embedding_by_type"].get("brd_section", 0) >= 1
    assert report["counts"]["units_indexed_text_truncated"] == 1
    assert report["status"] == "in-sync"  # information, not drift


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


# =====================================================================================================================
# Evaluation: what the vectors add, and whether the gold unit even has one
# =====================================================================================================================
def _golden(tmp_path: Path, items: list) -> Path:
    p = tmp_path / "golden.jsonl"
    p.write_text("\n".join(json.dumps(i) for i in items) + "\n", encoding="utf-8")
    return p


def test_gold_vector_coverage_separates_no_unit_from_no_vector(kb_env, tmp_path: Path):
    from src.eval.harness import gold_vector_coverage, load_items

    pid = "proj_gold_cov"
    _ingest(kb_env, tmp_path, pid)
    golden = _golden(tmp_path, [
        {"id": "g1", "question": "where is charge", "gold": [{"path": "app.py", "line_start": 1, "line_end": 2}]},
        {"id": "g2", "question": "where is refund", "gold": [{"path": "nope.py", "line_start": 1, "line_end": 2}]},
    ])
    items = load_items(golden)
    cov = gold_vector_coverage(pid, items, settings=kb_env)
    assert cov["gold_items"] == 2 and cov["gold_without_covering_unit"] == ["g2"] and cov["gold_without_vector"] == []

    repo = KnowledgeRepository(kb_env.database_url)
    with repo.connect() as conn:  # the vector of the gold unit goes missing
        conn.execute("DELETE FROM unit_embeddings WHERE project_id = %s AND unit_id IN (SELECT unit_id FROM knowledge_units WHERE project_id = %s AND symbol_or_path LIKE 'app.py%%')", (pid, pid))
        conn.commit()
    assert gold_vector_coverage(pid, items, settings=kb_env)["gold_without_vector"] == ["g1"]


def test_vector_on_off_paired_comparison_is_exact_mcnemar_and_runs_offline(tmp_path: Path):
    from src.eval.harness import run_vector_paired

    items = [{"id": f"q{i}", "question": f"question {i}", "gold": [{"path": "src/a.py", "line_start": 1, "line_end": 5}]} for i in range(10)]
    golden = _golden(tmp_path, items)

    def fake_search(question: str, vector_on: bool) -> dict:
        n = int(question.split()[-1])
        hit = vector_on or n < 4  # the vector branch rescues 6 questions the lexical branch misses
        return {"results": [{"citation": "src/a.py:1-5@abc1234567", "citable": True}] if hit else [{"citation": "src/b.py:1-5@abc1234567", "citable": True}]}

    out = run_vector_paired(None, golden, top_k=3, search_fn=fake_search)
    assert out["n"] == 10 and len(out["only_with"]) == 6 and out["only_without"] == []
    assert out["mcnemar_exact"]["p_value"] == 0.0312 and out["mcnemar_exact"]["significant_at_0.05"] is True
    assert out["reading"] == "with-feature is significantly better"


# =====================================================================================================================
# A query must never be encoded by a different model than the one that built the vectors
# =====================================================================================================================
def test_query_embedder_that_is_not_the_index_model_turns_the_vector_branch_off_and_says_so(kb_env, tmp_path: Path):
    from src.retrieval.hybrid_search import clear_vector_coverage_cache, hybrid_search

    pid = "proj_embedder_guard"
    ingest_repository(pid, str(_dump_repo(tmp_path, "guard_repo")), compile_wiki_with_llm=False, settings=kb_env)
    repo = KnowledgeRepository(kb_env.database_url)

    def set_model(model_id: str) -> None:
        with repo.connect() as conn:
            conn.execute("UPDATE projects SET active_embed_model = %s WHERE project_id = %s", (model_id, pid))
            conn.commit()

    with repo.connect() as conn:
        real = conn.execute("SELECT active_embed_model FROM projects WHERE project_id = %s", (pid,)).fetchone()["active_embed_model"]
    assert hybrid_search(pid, "ok", settings=kb_env)["engines"]["vector"] not in ("off", "failed")

    # 1. the index was built by NVIDIA, but with no key the query would be encoded by the offline fallback: never search with it
    set_model("nvidia:nvidia/nemotron-3.5-embed-1b:2048")
    out = hybrid_search(pid, "ok", settings=kb_env)
    assert out["engines"]["vector"] == "off" and out["results"], "lexical and trigram search still answer"
    assert any(d.startswith("vector_branch_off:embedder_mismatch") for d in out["degraded"]), out["degraded"]

    # 2. same provider and model name, different vector width
    provider, model, _dims = real.split(":")
    set_model(f"{provider}:{model}:999")
    out = hybrid_search(pid, "ok", settings=kb_env)
    assert out["engines"]["vector"] == "off" and out["results"]
    assert any(d.startswith("vector_branch_off:dimension_mismatch:query_") and d.endswith("_index_999") for d in out["degraded"]), out["degraded"]

    # 3. the real model id puts the vector branch back
    set_model(real)
    clear_vector_coverage_cache()
    assert hybrid_search(pid, "ok", settings=kb_env)["engines"]["vector"] not in ("off", "failed")


# =====================================================================================================================
# Fixes from the independent review
# =====================================================================================================================
def test_text_longer_than_the_provider_limit_is_cut_by_us_so_the_key_names_what_was_embedded():
    long_prose = ("Section 9 payment rules. " * 1000)  # 25,000 characters of real BRD prose
    plan = et.plan_embed_text(_unit("b", long_prose, "brd_section", path="docs/brd.md"))
    assert plan.reason == et.PROVIDER_LIMIT_TRUNCATED and len(plan.text) == et.EMBED_MAX_CHARS
    assert long_prose.startswith(plan.text) and et.embed_key(plan.text) != et.embed_key(long_prose)
    # a retry of such a text is really shorter than what the provider just refused
    half = dict(et.retry_plans(plan))[et.PROVIDER_RETRY_HALF]
    assert len(half) == et.EMBED_MAX_CHARS // 2
    # an earlier, more specific reason wins over the limit
    blob = et.plan_embed_text(_unit("c", "Intro " + "Z" * 700 + " " + long_prose, "brd_section", path="docs/brd.md"))
    assert blob.reason == et.BLOB_STRIPPED and len(blob.text) == et.EMBED_MAX_CHARS


def test_generated_asset_symbols_are_recognised_by_their_path_before_the_double_colon():
    sym = et.plan_embed_text(_unit("s", "File: static/app.min.js::init\nfunction init(){}", "code_symbol", path="static/app.min.js::init"))
    assert sym.reason == et.ASSET_HEADER_ONLY
    css = et.plan_embed_text(_unit("t", "File: a/b.min.css\nbody{}", "code_file", path="a/b.min.css"))
    assert css.reason == et.ASSET_HEADER_ONLY
    # a normal file that merely contains "min" is not an asset
    assert et.plan_embed_text(_unit("u", "File: admin.js\nx", "code_file", path="src/admin.js")).reason is None


def test_a_unit_whose_new_text_cannot_be_embedded_does_not_keep_the_vector_of_its_old_text(kb_env, tmp_path: Path):
    pid = "proj_stale_vector"
    _ingest(kb_env, tmp_path, pid)
    repo = KnowledgeRepository(kb_env.database_url)
    registry = get_provider_registry()
    with repo.connect() as conn:
        _embed_units_with_cache(repo, conn, pid, [_unit("sv_x", "File: x\nold text that embeds fine")], registry)
        assert _stored(conn, pid, "sv_") == {"sv_x"}
        rep: dict = {}
        changed = _unit("sv_x", "File: x REJECT\nREJECT new text the provider refuses")  # same unit id, new text, refused at every stage
        _embed_units_with_cache(repo, conn, pid, [changed], _FlakyRegistry(registry), skip_report=rep)
        assert rep["missing"] == 1
        assert _stored(conn, pid, "sv_") == set(), "no stale vector: search, coverage and reconcile agree with the report"


class _ShortReplyRegistry:
    """An embedder that drops the last vector of every reply."""

    def __init__(self, inner):
        self._inner = inner

    def get_embedder(self, allow_offline_fallback=True):
        inner = self._inner.get_embedder(allow_offline_fallback=allow_offline_fallback)

        class _E:
            def __getattr__(self, name):
                return getattr(inner, name)

            def embed_texts(self, texts, input_type="passage"):
                return inner.embed_texts(texts, input_type=input_type)[:-1]

        return _E()


def test_a_short_embedder_reply_never_shifts_vectors_onto_the_wrong_texts(kb_env, tmp_path: Path):
    pid = "proj_short_reply"
    _ingest(kb_env, tmp_path, pid)
    repo = KnowledgeRepository(kb_env.database_url)
    units = [_unit(f"sr{i}", f"File: sr{i}\nvalue {i}") for i in range(4)]
    rep: dict = {}
    with repo.connect() as conn:
        _embed_units_with_cache(repo, conn, pid, units, _ShortReplyRegistry(get_provider_registry()), skip_report=rep)
        assert _stored(conn, pid, "sr") == set()  # refused as a batch, never half-assigned
    assert rep["missing"] == 4


def test_openai_compatible_reply_is_mapped_by_item_index_with_gaps_as_none():
    from types import SimpleNamespace

    from src.providers.embeddings import OpenAICompatibleEmbedder

    emb = OpenAICompatibleEmbedder("nvidia", "m", 3, "http://x", "k")
    reply = SimpleNamespace(data=[SimpleNamespace(index=2, embedding=[0.0, 0.0, 1.0]), SimpleNamespace(index=0, embedding=[1.0, 0.0, 0.0])])
    client = SimpleNamespace(embeddings=SimpleNamespace(create=lambda **kw: reply))
    assert emb._call_batch(client, ["a", "b", "c"], {}) == [[1.0, 0.0, 0.0], None, [0.0, 0.0, 1.0]]  # reordered and one dropped


def test_systemic_failure_is_flagged_when_most_units_get_no_vector(kb_env, tmp_path: Path):
    pid = "proj_systemic"
    _ingest(kb_env, tmp_path, pid)
    repo = KnowledgeRepository(kb_env.database_url)
    units = [_unit(f"sy{i}", f"File: sy{i} REJECT\nREJECT body {i}") for i in range(12)]
    rep: dict = {}
    with repo.connect() as conn:
        _embed_units_with_cache(repo, conn, pid, units, _FlakyRegistry(get_provider_registry()), skip_report=rep)
    assert rep["missing"] == 12 and rep["systemic_failure"] is True
    ok: dict = {}
    with repo.connect() as conn:
        _embed_units_with_cache(repo, conn, pid, [_unit(f"sz{i}", f"File: sz{i}\nbody {i}") for i in range(12)], get_provider_registry(), skip_report=ok)
    assert "systemic_failure" not in ok


def test_embedder_with_the_same_provider_but_another_model_name_is_refused(kb_env, tmp_path: Path):
    from src.retrieval.hybrid_search import hybrid_search

    pid = "proj_model_name_guard"
    ingest_repository(pid, str(_dump_repo(tmp_path, "mn_repo")), compile_wiki_with_llm=False, settings=kb_env)
    repo = KnowledgeRepository(kb_env.database_url)
    with repo.connect() as conn:
        real = conn.execute("SELECT active_embed_model FROM projects WHERE project_id = %s", (pid,)).fetchone()["active_embed_model"]
        provider, _model, dims = real.split(":")
        conn.execute("UPDATE projects SET active_embed_model = %s WHERE project_id = %s", (f"{provider}:another-model:{dims}", pid))
        conn.commit()
    out = hybrid_search(pid, "ok", settings=kb_env)  # same provider, same width, but a different model built the index
    assert out["engines"]["vector"] == "off" and out["results"]
    assert any(d.startswith("vector_branch_off:embedder_model_mismatch") for d in out["degraded"]), out["degraded"]


def test_coverage_counts_only_vectors_that_search_can_use(kb_env, tmp_path: Path):
    from src.ingestion.reconciler import reconcile_project
    from src.retrieval.hybrid_search import clear_vector_coverage_cache, hybrid_search

    pid = "proj_coverage_ready"
    ingest_repository(pid, str(_dump_repo(tmp_path, "ready_repo")), compile_wiki_with_llm=False, settings=kb_env)
    clear_vector_coverage_cache()
    full = hybrid_search(pid, "ok", settings=kb_env)["vector_coverage"]
    assert full["ratio"] == 1.0
    repo = KnowledgeRepository(kb_env.database_url)
    with repo.connect() as conn:  # a row that is not 'ready' is invisible to vector search, so it must not count as covered
        conn.execute(
            "UPDATE unit_embeddings SET embed_status = 'pending' WHERE project_id = %s AND unit_id = "
            "(SELECT min(unit_id) FROM unit_embeddings WHERE project_id = %s)", (pid, pid))
        conn.commit()
    clear_vector_coverage_cache()
    part = hybrid_search(pid, "ok", settings=kb_env)["vector_coverage"]
    assert part["embedded"] == full["embedded"] - 1
    assert reconcile_project(pid, settings=kb_env)["counts"]["units_without_embedding"] == 1


def test_vector_paired_comparison_is_marked_invalid_when_the_vector_arm_never_ran(tmp_path: Path):
    from src.eval.harness import run_vector_paired

    items = [{"id": f"q{i}", "question": f"question {i}", "gold": [{"path": "src/a.py", "line_start": 1, "line_end": 5}]} for i in range(6)]
    golden = _golden(tmp_path, items)
    hit = {"results": [{"citation": "src/a.py:1-5@abc1234567", "citable": True}], "engines": {"vector": "off"}}  # both arms lexical-only
    out = run_vector_paired(None, golden, top_k=3, search_fn=lambda q, on: hit)
    assert out["vector_arm_not_run"] == 6 and out["reading"].startswith("INVALID")


def test_resumed_ingest_still_counts_units_whose_index_copy_was_capped():
    capped_on_a_previous_run = {"indexed_text": "x" * 10, "metadata": {"indexed_text_truncated": True}}
    assert count_capped_units([capped_on_a_previous_run, {"indexed_text": "short", "metadata": {}}]) == 1


# =====================================================================================================================
# If embedding stops half way, a restart continues from the last committed batch
# =====================================================================================================================
class _DiesOnCallRegistry:
    """An embedder that raises on its Nth embed_texts call: a network or rate-limit error (not a content-safety 400/422)."""

    def __init__(self, inner, die_on: int):
        self._inner = inner
        self._die_on = die_on
        self.calls = 0

    def get_embedder(self, allow_offline_fallback=True):
        inner = self._inner.get_embedder(allow_offline_fallback=allow_offline_fallback)
        outer = self

        class _E:
            def __getattr__(self, name):
                return getattr(inner, name)

            def embed_texts(self, texts, input_type="passage"):
                outer.calls += 1
                if outer.calls == outer._die_on:
                    raise RuntimeError("simulated network outage")
                return inner.embed_texts(texts, input_type=input_type)

        return _E()


@pytest.mark.parametrize("flush, batch, die_on, committed", [
    (5000, 3, 3, 6),   # one slice, third batch dies: two batches of 3 are already in the database
    (4, 3, 3, 4),      # slices of 4 and batches of 3: calls are 3, 1, then the third call (slice 2) dies, so 4 are committed
    (5000, 3, 1, 0),   # the very first call dies: nothing is committed and nothing is half written
])
@pytest.mark.parametrize("resumable", [False, True])
def test_a_crash_while_embedding_loses_at_most_the_batch_in_flight_for_every_caller(kb_env, tmp_path: Path, flush, batch, die_on, committed, resumable):
    """`run=None` is what book ingestion and framework-pack indexing use, `run` is the resumable repository ingest. Both commit
    every batch, and a restart finds the finished batches in the cache by the hash of their text."""
    pid = f"proj_crash_{flush}_{die_on}_{int(resumable)}"
    _ingest(kb_env, tmp_path, pid)
    repo = KnowledgeRepository(kb_env.database_url)
    units = [_unit(f"cr{i}", f"File: cr{i}\nvalue {i}") for i in range(10)]
    dying = _DiesOnCallRegistry(get_provider_registry(), die_on)
    with repo.connect() as conn:
        with pytest.raises(RuntimeError, match="simulated network outage"):
            _embed_units_with_cache(repo, conn, pid, units, dying, run=_Run() if resumable else None, batch_size=batch, flush_size=flush)
    with repo.connect() as conn:
        assert len(_stored(conn, pid, "cr")) == committed  # what was finished before the crash is in the database

    with repo.connect() as conn:  # the restart: same units, a working embedder
        _m, new, hits = _embed_units_with_cache(repo, conn, pid, units, get_provider_registry(), run=_Run() if resumable else None, batch_size=batch, flush_size=flush)
        assert (new, hits) == (10 - committed, committed)  # only the missing ones are embedded, the finished ones are cache hits
        assert _stored(conn, pid, "cr") == {u["unit_id"] for u in units}


# =====================================================================================================================
# Line ranges out of the embed text: re-keying the stored vectors, then a sync after a one-line change
# =====================================================================================================================
class _RecordingRegistry:
    """Wraps the offline registry and records every text sent to the embedder."""

    def __init__(self, inner) -> None:
        self.inner, self.texts = inner, []

    def get_embedder(self, *a, **k):
        emb, texts = self.inner.get_embedder(*a, **k), self.texts

        class _E:
            model_id, provider_name, model_name, dimensions = emb.model_id, emb.provider_name, emb.model_name, emb.dimensions

            def embed_texts(self, batch, input_type="passage"):
                texts.extend(batch)
                return emb.embed_texts(batch, input_type=input_type)

        return _E()

    def __getattr__(self, name):
        return getattr(self.inner, name)


def test_rekey_moves_old_keys_and_a_line_shift_no_longer_re_embeds_the_code_below(kb_env, tmp_path: Path):
    from src.ingestion.pipeline import sync_repository
    from src.ingestion.rekey_embeddings import rekey_embeddings

    pid = "proj_rekey"
    repo_dir = tmp_path / "rekey_repo"
    repo_dir.mkdir()
    funcs = ["def first(a):\n    return a + 1\n", "def second(b):\n    return b * 2\n", "def third(c):\n    return c - 3\n"]
    (repo_dir / "app.py").write_text("\n".join(funcs), encoding="utf-8")
    _init_repo(repo_dir)
    ingest_repository(pid, str(repo_dir), compile_wiki_with_llm=False, settings=kb_env)

    repo = KnowledgeRepository(kb_env.database_url)
    with repo.connect() as conn:
        sid = conn.execute("SELECT active_snapshot_id FROM projects WHERE project_id = %s", (pid,)).fetchone()["active_snapshot_id"]
        code = [u for u in repo.get_snapshot_units(conn, pid, sid) if u["unit_type"] in et.CODE_UNIT_TYPES]
        shifted = [u for u in code if et.embed_key(et.legacy_plan_embed_text(u).text) != et.embed_key(et.plan_embed_text(u).text)]
        assert shifted, "the code units of this repository carry a line range in their header"
        # put the database in the state it had BEFORE the change: every code vector under the key of its old text
        for u in code:
            conn.execute("UPDATE unit_embeddings SET content_sha256 = %s WHERE project_id = %s AND unit_id = %s",
                         (et.embed_key(et.legacy_plan_embed_text(u).text), pid, u["unit_id"]))
        conn.commit()
        before = conn.execute("SELECT unit_id, embedding_arr FROM unit_embeddings WHERE project_id = %s", (pid,)).fetchall()

    dry = rekey_embeddings([pid], dry_run=True, settings=kb_env)[0]
    assert dry["vectors_on_old_key"] == len(shifted) and dry["vectors_moved"] == 0
    done = rekey_embeddings([pid], settings=kb_env)[0]
    assert done["vectors_moved"] == len(shifted)
    assert rekey_embeddings([pid], settings=kb_env)[0]["vectors_moved"] == 0  # running it again changes nothing
    with repo.connect() as conn:
        after = conn.execute("SELECT unit_id, embedding_arr FROM unit_embeddings WHERE project_id = %s", (pid,)).fetchall()
        for u in code:
            key = conn.execute("SELECT content_sha256 FROM unit_embeddings WHERE project_id = %s AND unit_id = %s", (pid, u["unit_id"])).fetchone()
            assert key["content_sha256"] == et.embed_key(et.plan_embed_text(u).text)
    assert {r["unit_id"]: list(r["embedding_arr"]) for r in before} == {r["unit_id"]: list(r["embedding_arr"]) for r in after}  # vectors untouched

    # one new line inside `first`: `second` and `third` move down a line but their code is the same
    funcs[0] = "def first(a):\n    a = abs(a)\n    return a + 1\n"
    (repo_dir / "app.py").write_text("\n".join(funcs), encoding="utf-8")
    _git(repo_dir, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "one line")
    recording = _RecordingRegistry(get_provider_registry())
    sync_repository(pid, compile_wiki_with_llm=False, settings=kb_env, registry=recording)
    code_texts = [t for t in recording.texts if t.startswith(("Code ", "File: app.py"))]
    assert any("a = abs(a)" in t for t in code_texts)  # the changed function is re-embedded
    assert not any("def second" in t or "def third" in t for t in code_texts), code_texts  # the shifted ones are cache hits
