from __future__ import annotations

import asyncio
import importlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.eval.harness import (
    GoldSpan,
    gold_recall,
    load_items,
    score_agent,
    score_retrieval,
    wilson_interval,
)
from src.ingestion.git_ingestor import read_repo_lines
from src.retrieval.citation_verifier import CitationCheckReport, verify_answer_citations
from src.retrieval.evidence import (
    EvidenceLedger,
    clear_ledger,
    code_citation,
    doc_citation,
    extract_citations,
    get_ledger,
    parse_citation,
    start_ledger,
)
# `src.retrieval` re-exports the hybrid_search function under the module's name, so load the module itself.
hs = importlib.import_module("src.retrieval.hybrid_search")

from src.retrieval.grounding import (
    ABSTAIN_TEXT,
    ABSTAINED,
    GROUNDED,
    NEEDS_RETRY,
    WITHHELD_TEXT,
    abstention_answer,
    build_retry_prompt,
    decide_grounding,
    is_abstention,
)


# ----------------------------------------------------------------------
# Citation parsing
# ----------------------------------------------------------------------
def test_parse_citation_canonical_and_legacy_forms():
    c = parse_citation("src/auth/login.py:10-45@abc1234567")
    assert (c.kind, c.key, c.start, c.end, c.commit) == ("code", "src/auth/login.py", 10, 45, "abc1234567")

    single = parse_citation("Dockerfile:3")
    assert (single.kind, single.start, single.end, single.commit) == ("code", 3, 3, None)

    d = parse_citation("doc:src_brd_ab12cd34ef56 p.12-14")
    assert (d.kind, d.key, d.start, d.end) == ("doc", "src_brd_ab12cd34ef56", 12, 14)

    for legacy in ("BRD p.12", "BRD:p12-13", "pp.12-14", "BRD pp. 12–14"):
        parsed = parse_citation(legacy)
        assert parsed is not None and parsed.kind == "doc" and parsed.key is None, legacy

    assert parse_citation("wiki:modules/auth.md").kind == "wiki"
    assert code_citation("./src\\a.py", 1, 2, "abcdef0123456789") == "src/a.py:1-2@abcdef0123"
    assert code_citation(".github/ci.yml", 1, 2, None) == ".github/ci.yml:1-2"
    assert doc_citation("src_brd_x", 5) == "doc:src_brd_x p.5-5"


def test_non_citation_brackets_are_ignored():
    text = (
        "See [1] and [the docs](https://host.example.com:8080/x) and [x] and [note:12]. "
        "Real: [src/a.py:1-3@abc1234; doc:src_brd_x p.2-2]."
    )
    assert [c.raw for c in extract_citations(text)] == ["src/a.py:1-3@abc1234", "doc:src_brd_x p.2-2"]


# ----------------------------------------------------------------------
# Ledger-backed verification
# ----------------------------------------------------------------------
def test_ledger_accepts_only_retrieved_spans():
    ledger = EvidenceLedger()
    ledger.add_code("src/pay.py", 10, 40, "abc1234567890")
    ledger.add_code("src/pay.py", 41, 60, "abc1234567890")
    ledger.add_doc("src_brd_x", 12, 13)

    ok = verify_answer_citations(
        "Charge logic [src/pay.py:20-50@abc1234567] per the BRD [doc:src_brd_x p.12-13].", ledger=ledger
    )
    assert ok.passed and len(ok.valid_citations) == 2

    # Real-looking file and range that no tool returned in this session
    never = verify_answer_citations("See [src/other.py:1-5@abc1234567].", ledger=ledger)
    assert not never.passed and "not_retrieved" in never.invalid_citations[0]

    # Range runs past what was retrieved
    past = verify_answer_citations("See [src/pay.py:55-70@abc1234567].", ledger=ledger)
    assert not past.passed

    # Same lines, different commit
    other_commit = verify_answer_citations("See [src/pay.py:20-30@fff0000111].", ledger=ledger)
    assert not other_commit.passed

    # Page not retrieved
    page = verify_answer_citations("See [doc:src_brd_x p.14-14].", ledger=ledger)
    assert not page.passed

    wiki = verify_answer_citations("See [wiki:modules/pay.md].", ledger=ledger)
    assert not wiki.passed and "wiki_not_evidence" in wiki.invalid_citations[0]


def test_legacy_document_citation_needs_exactly_one_source():
    one = EvidenceLedger()
    one.add_doc("src_brd_x", 12, 12)
    assert verify_answer_citations("Rule [BRD p.12].", ledger=one).passed

    two = EvidenceLedger()
    two.add_doc("src_brd_x", 12, 12)
    two.add_doc("src_book_y", 12, 12)
    rep = verify_answer_citations("Rule [BRD p.12].", ledger=two)
    assert not rep.passed and "ambiguous_source" in rep.invalid_citations[0]


def test_bounds_mode_without_ledger(tmp_path: Path):
    (tmp_path / "app.py").write_text("a\nb\nc\n", encoding="utf-8")
    assert verify_answer_citations("In [app.py:1-3@abc1234].", repo_dir=tmp_path).passed
    assert not verify_answer_citations("In [app.py:1-99@abc1234].", repo_dir=tmp_path).passed
    assert not verify_answer_citations("In [missing.py:1-2].", repo_dir=tmp_path).passed
    over = verify_answer_citations("Rule [doc:src_brd_x p.40-41].", doc_page_counts={"src_brd_x": 30})
    assert not over.passed
    assert verify_answer_citations("Rule [BRD p.5].", max_brd_pages=30).passed


# ----------------------------------------------------------------------
# Grounding decision
# ----------------------------------------------------------------------
def _report(valid=(), invalid=()):
    return CitationCheckReport(
        found_citations=list(valid) + list(invalid),
        valid_citations=list(valid),
        invalid_citations=list(invalid),
        passed=not invalid,
    )


def test_decide_grounding_matrix():
    assert decide_grounding("", _report(), ["search"])[0] == NEEDS_RETRY
    assert decide_grounding(ABSTAIN_TEXT, _report(), ["search"])[0] == ABSTAINED
    assert decide_grounding("x [a.py:1-2]", _report(invalid=["a.py:1-2 (not_retrieved)"]), ["search"]) == (
        NEEDS_RETRY,
        "invalid_citations",
    )
    assert decide_grounding("From memory.", _report(), []) == (NEEDS_RETRY, "no_tools_used")
    assert decide_grounding("Uncited.", _report(), ["search"]) == (NEEDS_RETRY, "no_citations")
    assert decide_grounding("12 requirements.", _report(), ["query_facts"])[0] == GROUNDED
    assert decide_grounding("x [a.py:1-2]", _report(valid=["a.py:1-2"]), ["search", "read_source"])[0] == GROUNDED


def test_retry_prompt_and_abstention_text():
    rep = _report(invalid=["ghost.py:1-2 (not_retrieved)"])
    assert "ghost.py:1-2" in build_retry_prompt("invalid_citations", rep)
    ledger = EvidenceLedger()
    ledger.note_search("refund flow")
    text = abstention_answer("invalid_citations", rep, ledger)
    assert text.startswith(ABSTAIN_TEXT) and "refund flow" in text and "ghost.py" in text


# ----------------------------------------------------------------------
# Search helpers
# ----------------------------------------------------------------------
def test_hinglish_detection_does_not_fire_on_plain_english():
    assert hs._looks_hinglish("login kaise hota hai") is True
    assert hs._looks_hinglish("payment flow samjhao") is True
    assert hs._looks_hinglish("show me the login code") is False
    assert hs._looks_hinglish("where is the kare module") is False


def test_wiki_cap_keeps_raw_results_first():
    def unit(uid, kind):
        return {"unit_id": uid, "unit_type": kind}

    ranked = [
        (unit("w1", "wiki_chunk"), 0.99),
        (unit("w2", "wiki_chunk"), 0.98),
        (unit("w3", "wiki_chunk"), 0.97),
        (unit("c1", "code_symbol"), 0.90),
        (unit("c2", "code_symbol"), 0.80),
        (unit("b1", "brd_section"), 0.70),
    ]
    capped = [u["unit_id"] for u, _ in hs._select_with_wiki_cap(ranked, top_k=4, cap_wiki=True)]
    assert capped == ["w1", "c1", "c2", "b1"]
    uncapped = [u["unit_id"] for u, _ in hs._select_with_wiki_cap(ranked, top_k=4, cap_wiki=False)]
    assert uncapped == ["w1", "w2", "w3", "c1"]
    # When raw results run out, wiki chunks fill the remaining slots
    only_wiki = [u["unit_id"] for u, _ in hs._select_with_wiki_cap(ranked[:3], top_k=3, cap_wiki=True)]
    assert only_wiki == ["w1", "w2", "w3"]


class _FakeCursor:
    def __init__(self, results):
        self._results = results
        self._current = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        if "COUNT(ue.unit_id)" in str(sql):  # the vector-coverage figure is not part of the scripted query sequence
            self._current = [{"total": 1, "embedded": 1}]
            return
        self._current = self._results.pop(0)

    def fetchone(self):
        return self._current[0] if self._current else None

    def fetchall(self):
        return list(self._current)


class _FakeConn:
    def __init__(self, results):
        self._results = results

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _FakeCursor(self._results)

    def rollback(self):
        pass


def _unit(uid, kind, **extra):
    base = {
        "unit_id": uid, "source_id": "src_repo_1", "unit_type": kind, "parent_unit_id": None,
        "outline_node_id": None, "symbol_or_path": None, "heading_path": None, "content": "text",
        "context_prefix": None, "commit_sha": None, "line_start": None, "line_end": None,
        "pdf_page_start": None, "pdf_page_end": None, "printed_page_label": None,
        "is_generated": False, "trust_tier": "raw_authoritative", "metadata": {},
    }
    base.update(extra)
    return base


def test_hybrid_search_reports_degradation_and_records_evidence(monkeypatch):
    units = [
        _unit("u_code", "code_symbol", symbol_or_path="src/pay.py::charge",
              commit_sha="abc1234567890", line_start=10, line_end=40),
        _unit("u_brd", "brd_section", source_id="src_brd_x", symbol_or_path="5.2 Payments",
              pdf_page_start=12, pdf_page_end=13),
        _unit("u_wiki", "wiki_chunk", symbol_or_path="modules/pay.md", is_generated=True,
              trust_tier="generated"),
    ]
    conn_results = [
        [{"active_snapshot_id": 7, "active_embed_model": "nvidia:embed"}],
        units,
    ]
    monkeypatch.setattr(hs, "get_connection", lambda url: _FakeConn(conn_results))
    monkeypatch.setattr(hs, "detect_capabilities", lambda conn: SimpleNamespace())
    monkeypatch.setattr(hs, "maybe_rewrite_hinglish_query", lambda q, s, r: None)
    monkeypatch.setattr(
        hs, "_lexical_search",
        lambda *a, **k: ([("u_code", 1.0), ("u_brd", 0.9), ("u_wiki", 0.8)], "fts_or"),
    )
    monkeypatch.setattr(hs, "_symbol_search", lambda *a, **k: [])

    class _Reranker:
        provider_name, model_name = "noop", "noop"

        def rerank(self, query, passages, top_k):
            return [SimpleNamespace(index=i, score=1.0 - i / 10) for i in range(min(top_k, len(passages)))]

    class _Registry:
        def get_embedder(self, **kwargs):
            raise RuntimeError("embedding endpoint down")

        def get_reranker(self):
            return _Reranker()

    ledger = start_ledger()
    try:
        out = hs.hybrid_search(
            "proj", "payment charge", top_k=3,
            settings=SimpleNamespace(database_url="postgresql://x"), registry=_Registry(),
        )
    finally:
        clear_ledger()

    assert out["engines"] == {"lexical": "fts_or", "vector": "failed", "reranker": "noop:noop"}
    assert "vector_branch_failed:RuntimeError" in out["degraded"]
    assert "lexical_fallback:builtin_fts_ranking" in out["degraded"]

    by_id = {r["unit_id"]: r for r in out["results"]}
    assert by_id["u_code"]["citation"] == "src/pay.py:10-40@abc1234567" and by_id["u_code"]["citable"]
    assert by_id["u_brd"]["citation"] == "doc:src_brd_x p.12-13" and by_id["u_brd"]["citable"]
    assert by_id["u_wiki"]["citable"] is False and by_id["u_wiki"]["citation"].startswith("wiki:")

    assert ledger.searches == ["payment charge"]
    assert ledger.covers_code("src/pay.py", 15, 20, "abc1234567")
    assert ledger.covers_doc("src_brd_x", 12, 13)
    assert len(ledger.spans) == 2  # the wiki chunk is not evidence


# ----------------------------------------------------------------------
# read_source version pinning
# ----------------------------------------------------------------------
def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


def test_read_repo_lines_never_falls_back_to_a_newer_worktree(tmp_path: Path):
    try:
        _git(tmp_path, "init", "-q")
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("git not available")
    (tmp_path / "a.py").write_text("old line\n", encoding="utf-8")
    _git(tmp_path, "add", "a.py")
    _git(tmp_path, "commit", "-q", "-m", "first")
    commit = _git(tmp_path, "rev-parse", "HEAD")

    # Working tree moves ahead of the pinned commit
    (tmp_path / "a.py").write_text("new line\n", encoding="utf-8")
    (tmp_path / "later.py").write_text("added after the commit\n", encoding="utf-8")

    assert read_repo_lines(tmp_path, "a.py", 1, 5, commit_sha=commit) == "1: old line"
    with pytest.raises(FileNotFoundError):
        read_repo_lines(tmp_path, "later.py", 1, 5, commit_sha=commit, allow_worktree_fallback=False)
    # Default behaviour is unchanged for existing callers
    assert "added after" in read_repo_lines(tmp_path, "later.py", 1, 5, commit_sha=commit)


# ----------------------------------------------------------------------
# Agent gate: retry once, then abstain
# ----------------------------------------------------------------------
def _event(text=None, tool=None, final=False):
    parts = []
    if tool:
        parts.append(SimpleNamespace(function_call=SimpleNamespace(name=tool), text=None))
    if text is not None:
        parts.append(SimpleNamespace(function_call=None, text=text))
    return SimpleNamespace(content=SimpleNamespace(parts=parts), is_final_response=lambda: final)


def _run_agent_with_script(monkeypatch, script):
    """script: list of turns; each turn is a list of (kind, value) steps."""
    import google.adk.runners as adk_runners

    from qa_agent import agent as agent_mod

    turns = list(script)

    class _FakeRunner:
        def __init__(self, **kwargs):
            pass

        async def run_async(self, user_id, session_id, new_message):
            for kind, value in turns.pop(0):
                if kind == "search":
                    ledger = get_ledger()
                    ledger.note_search(value)
                    ledger.add_code("src/pay.py", 10, 40, "abc1234567890")
                    yield _event(tool="search")
                elif kind == "final":
                    yield _event(text=value, final=True)

    monkeypatch.setattr(adk_runners, "Runner", _FakeRunner)
    monkeypatch.setattr(agent_mod, "build_qa_agent", lambda **kwargs: object())
    return asyncio.run(agent_mod.ask_agent_async("How is a charge made?", project_id=None))


def test_agent_passes_verified_answer(monkeypatch):
    res = _run_agent_with_script(
        monkeypatch,
        [[("search", "charge"), ("final", "Charges go through `charge` [src/pay.py:10-40@abc1234567].")]],
    )
    assert res["grounded"] and res["verdict"] == GROUNDED and res["attempts"] == 1
    assert res["verification_mode"] == "ledger" and res["searched"] == ["charge"]


def test_agent_retries_then_recovers(monkeypatch):
    res = _run_agent_with_script(
        monkeypatch,
        [
            [("search", "charge"), ("final", "It is in [src/ghost.py:1-9@abc1234567].")],
            [("final", "It is in [src/pay.py:12-20@abc1234567].")],
        ],
    )
    assert res["grounded"] and res["attempts"] == 2 and res["invalid_citations"] == []


def test_agent_abstains_when_citations_stay_invalid(monkeypatch):
    res = _run_agent_with_script(
        monkeypatch,
        [
            [("search", "charge"), ("final", "It is in [src/ghost.py:1-9@abc1234567].")],
            [("final", "Definitely [src/ghost.py:1-9@abc1234567].")],
        ],
    )
    assert res["grounded"] is False and res["verdict"] == "rejected"
    # evidence was retrieved (the search returned spans), so the message names the real cause instead of "No evidence found"
    assert res["answer"].startswith(WITHHELD_TEXT) and "ghost.py" in res["answer"] and "not retrieved" in res["answer"]
    assert is_abstention(res["answer"])
    assert res["rejected_draft"].startswith("Definitely")


def test_agent_rejects_answer_from_memory(monkeypatch):
    res = _run_agent_with_script(
        monkeypatch,
        [[("final", "Django handles that.")], [("final", "Still from memory.")]],
    )
    assert res["verdict"] == "rejected" and res["answer"].startswith(ABSTAIN_TEXT)


# ----------------------------------------------------------------------
# Evaluation harness
# ----------------------------------------------------------------------
def test_eval_loading_and_scoring(tmp_path: Path):
    golden = tmp_path / "golden.jsonl"
    golden.write_text(
        "\n".join(
            [
                "# comment line",
                json.dumps({"id": "q1", "question": "charge?", "category": "code",
                            "gold": [{"path": "src/pay.py", "line_start": 10, "line_end": 40}]}),
                json.dumps({"id": "q2", "question": "refund rule?", "category": "brd",
                            "gold": [{"source_id": "src_brd_x", "page_start": 12, "page_end": 13}]}),
                json.dumps({"id": "q3", "question": "mars base?", "answerable": False, "category": "near_miss"}),
            ]
        ),
        encoding="utf-8",
    )
    items = load_items(golden)
    assert [it.id for it in items] == ["q1", "q2", "q3"] and items[2].answerable is False

    assert gold_recall(["src/pay.py:30-35@abc1234"], [GoldSpan("code", "src/pay.py", 10, 40)]) == 1.0
    assert gold_recall(["src/pay.py:50-55@abc1234"], [GoldSpan("code", "src/pay.py", 10, 40)]) == 0.0
    assert gold_recall(["doc:src_brd_x p.13-14"], [GoldSpan("doc", "src_brd_x", 12, 13)]) == 1.0

    def fake_search(q):
        if q == "charge?":
            return {"results": [{"citation": "src/pay.py:10-40@abc1234567", "citable": True}], "degraded": []}
        return {"results": [{"citation": "wiki:modules/x.md", "citable": False}], "degraded": ["vector_branch_off"]}

    retrieval = score_retrieval(items, fake_search)
    assert retrieval["hit_rate"]["hits"] == 1 and retrieval["hit_rate"]["n"] == 2
    assert retrieval["missed_ids"] == ["q2"] and retrieval["degraded_runs"] == 1

    answers = {
        "charge?": {"answer": "x", "verdict": "grounded", "valid_citations": ["src/pay.py:12-20@abc1234"], "attempts": 1},
        "refund rule?": {"answer": ABSTAIN_TEXT, "verdict": "abstained", "valid_citations": [], "attempts": 2},
        "mars base?": {"answer": "It is on Mars.", "verdict": "grounded", "valid_citations": [], "attempts": 1},
    }
    agent = score_agent(items, lambda q: answers[q])
    assert agent["evidence_hit"]["hits"] == 1
    assert agent["false_abstention"]["hits"] == 1 and agent["false_abstention"]["n"] == 2
    assert agent["abstention_recall"]["hits"] == 0 and agent["answered_unanswerable_ids"] == ["q3"]
    assert agent["runs_needing_retry"] == 1


def test_wilson_interval_is_wide_for_small_sets():
    lo, hi = wilson_interval(90, 100)
    assert 0.82 < lo < 0.84 and 0.94 < hi < 0.95
    lo20, hi20 = wilson_interval(18, 20)
    assert lo20 < 0.72 and hi20 > 0.96
    assert wilson_interval(0, 0) == (0.0, 0.0)


def test_crag_empty_first_pass_with_real_reranker_triggers_hyde_second_pass(monkeypatch):
    """When pass 1 finds zero RRF candidates but a real cross-encoder is configured, CRAG must still trigger HyDE."""
    units = [
        _unit("u_code", "code_symbol", symbol_or_path="src/refund.py::process_refund",
              commit_sha="abc1234567890", line_start=10, line_end=40),
    ]
    call_no = {"n": 0}

    def fake_conn(_url):
        call_no["n"] += 1
        if call_no["n"] == 1:
            return _FakeConn([[{"active_snapshot_id": 7, "active_embed_model": "nvidia:embed"}]])
        return _FakeConn([[{"active_snapshot_id": 7, "active_embed_model": "nvidia:embed"}], units])

    monkeypatch.setattr(hs, "get_connection", fake_conn)
    monkeypatch.setattr(hs, "detect_capabilities", lambda conn: SimpleNamespace(has_pg_textsearch=True, has_pg_trgm=True, has_pgvector=False))
    monkeypatch.setattr(hs, "maybe_rewrite_hinglish_query", lambda q, s, r: None)
    monkeypatch.setattr(hs, "maybe_generate_hyde_snippet", lambda q, r: "def process_refund(order): return refund_window_days")
    monkeypatch.setattr(hs, "_lexical_search", lambda *a, **k: ([], "bm25"))
    monkeypatch.setattr(hs, "_symbol_search", lambda *a, **k: [])

    def fake_vec(conn, caps, project_id, snapshot_id, model_id, qvec, *a, **k):
        # Pass 1 misses vague Hinglish phrasing; pass 2 (with HyDE vector) hits the gold unit
        if qvec == [1.0, 0.0]:
            return ([("u_code", 0.95)], "numpy_scan")
        return ([], "numpy_scan")

    monkeypatch.setattr(hs, "_vector_search", fake_vec)

    class _Embedder:
        def embed_query(self, text):
            return [1.0, 0.0] if "process_refund" in text else [0.0, 1.0]

    class _RealReranker:
        provider_name, model_name = "nvidia", "nvidia/nemotron-3.5-rerank-1b"

        def rerank(self, query, passages, top_k):
            return [SimpleNamespace(index=i, score=2.5) for i in range(min(top_k, len(passages)))]

    class _Registry:
        def get_embedder(self, **kwargs):
            return _Embedder()

        def get_reranker(self):
            return _RealReranker()

    settings = SimpleNamespace(
        database_url="postgresql://x",
        enable_crag=True,
        crag_min_top3_score=1.0,
        crag_on_low="abstain",
        enable_cag_tier=False,
        enable_glossary_expansion=False,
        enable_hinglish_rewrite=False,
    )
    ledger = start_ledger()
    try:
        out = hs.hybrid_search("proj", "paisa wapas kab aata hai", top_k=3, settings=settings, registry=_Registry())
    finally:
        clear_ledger()

    assert out["crag"]["status"] == "recovered" and out["crag"]["passes"] == 2
    assert len(out["results"]) == 1 and out["results"][0]["citation"] == "src/refund.py:10-40@abc1234567"
    assert ledger.covers_code("src/refund.py", 10, 40, "abc1234567")


def test_backticked_citation_with_commit_is_a_citation_but_plain_code_span_is_not():
    from src.retrieval.evidence import extract_citations

    text = "Disabled at `app/etc/config.php:368-368@b429e727de`, see also `config.php:63` and `foo.php:12-20`."
    assert [c.raw for c in extract_citations(text)] == ["app/etc/config.php:368-368@b429e727de"]
