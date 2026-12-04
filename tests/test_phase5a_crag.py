from __future__ import annotations

"""
Phase 5A item 3, offline: the CRAG low-confidence loop (reranker score logging, HyDE second pass, abstain / clarify) and the
eval-gated CAG tier. Passes are scripted: this tests the MECHANISM. It does not measure a recall lift on real Hinglish or
vague questions; that needs a live run on the golden set (`qa_kb.py eval`, with a real reranker) and is NOT done here.
"""

import importlib
import logging
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from src.eval.harness import EvalItem, GoldSpan, paired_comparison, top_k_hit
from src.retrieval.crag import assess, crag_search, score_kind
from src.retrieval.evidence import EvidenceLedger

HS = importlib.import_module("src.retrieval.hybrid_search")


def S(**kw) -> SimpleNamespace:
    base = dict(crag_min_top3_score=0.0, crag_on_low="abstain", enable_crag=True, enable_cag_tier=False, cag_token_threshold=100_000, database_url="")
    base.update(kw)
    return SimpleNamespace(**base)


def passage(path: str, score: float, line: int = 1) -> Dict[str, Any]:
    return {"citation": f"{path}:{line}-{line + 9}@abc1234567", "citable": True, "score": score, "excerpt": "x", "unit_id": f"u_{path}"}


def result(scores: List[float], reranker: str = "nvidia:rerank", paths=None) -> Dict[str, Any]:
    paths = paths or [f"src/f{i}.py" for i in range(len(scores))]
    return {
        "project_id": "p", "reranker": reranker, "score_kind": score_kind(reranker), "degraded": [], "engines": {},
        "results": [passage(p, s) for p, s in zip(paths, scores)], "rerank_scores": scores,
    }


def scripted(ledger: EvidenceLedger, passes: List[Dict[str, Any]]):
    """run_once(hyde) that serves the scripted passes in order and records spans in the ledger like a real pass does."""
    calls: List[bool] = []

    def run_once(hyde: bool) -> Dict[str, Any]:
        calls.append(hyde)
        res = passes[len(calls) - 1]
        for r in res["results"]:
            path = r["citation"].split(":")[0]
            ledger.add_code(path, 1, 10, "abc1234567")
        return res

    return run_once, calls


def test_score_kind_only_trusts_a_real_cross_encoder():
    assert score_kind("nvidia:nvidia/llama-3.2-nv-rerankqa-1b-v2") == "cross_encoder"
    assert score_kind("noop:passthrough") == "noop" and score_kind("rrf_fallback") == "rrf" and score_kind("") == "noop"


def test_assess_uses_the_mean_of_the_top_three_and_treats_nothing_as_low():
    ev = assess(result([3.0, 1.0, 2.0, -9.0]), threshold=1.5)
    assert ev["top_scores"] == [3.0, 1.0, 2.0] and ev["top3_mean"] == 2.0 and ev["low"] is False
    assert assess(result([0.2, 0.1, 0.0]), threshold=1.5)["low"] is True
    empty = assess({"results": [], "reranker": "nvidia:r"}, threshold=0.0)
    assert empty["low"] is True and empty["top3_mean"] is None


def test_confident_first_pass_runs_once_and_logs_the_scores(caplog):
    ledger = EvidenceLedger()
    run, calls = scripted(ledger, [result([4.0, 3.0, 2.0])])
    with caplog.at_level(logging.INFO, logger="src.retrieval.crag"):
        out = crag_search(run, S(crag_min_top3_score=1.0), ledger=ledger, query="refund window")
    assert calls == [False] and out["crag"]["status"] == "ok" and len(ledger.spans) == 3
    assert any("top_scores=[4.0, 3.0, 2.0]" in m for m in caplog.messages), caplog.messages  # scores are logged
    assert ledger.retrieval_events[-1]["status"] == "ok" and ledger.retrieval_events[-1]["top_scores"] == [4.0, 3.0, 2.0]


def test_low_first_pass_triggers_one_hyde_pass_and_keeps_only_the_better_pass():
    ledger = EvidenceLedger()
    ledger.add_code("src/earlier.py", 1, 5, "abc1234567")  # a span from an earlier search of the same question
    weak = result([0.1, 0.0, -0.2], paths=["src/w1.py", "src/w2.py", "src/w3.py"])
    strong = result([3.0, 2.5, 2.0], paths=["src/s1.py", "src/s2.py", "src/s3.py"])
    run, calls = scripted(ledger, [weak, strong])
    out = crag_search(run, S(crag_min_top3_score=1.0), ledger=ledger, query="vague question")
    assert calls == [False, True]  # exactly one extra pass, with HyDE
    assert out["crag"]["status"] == "recovered" and out["crag"]["kept_pass"] == 2 and out["results"][0]["citation"].startswith("src/s1.py")
    keys = {s.key for s in ledger.spans}
    assert keys == {"src/earlier.py", "src/s1.py", "src/s2.py", "src/s3.py"}  # the weak pass's spans are forgotten


def test_still_low_after_the_second_pass_withholds_results_and_spans_and_says_abstain():
    ledger = EvidenceLedger()
    run, calls = scripted(ledger, [result([0.1, 0.0, 0.0]), result([0.2, 0.1, 0.0])])
    out = crag_search(run, S(crag_min_top3_score=1.0), ledger=ledger, query="q")
    assert calls == [False, True] and out["results"] == [] and ledger.spans == []  # nothing left that could be cited
    assert out["crag"]["status"] == "low_confidence" and out["crag"]["action"] == "abstain" and out["crag"]["withheld"] == 3
    assert "No evidence found in the knowledge base." in out["message"] and "crag_low_confidence" in out["degraded"]
    assert ledger.retrieval_events[-1]["status"] == "low_confidence" and not ledger.clarification_requested()


def test_clarify_action_asks_the_user_instead_of_abstaining():
    ledger = EvidenceLedger()
    run, _ = scripted(ledger, [result([0.0, 0.0, 0.0]), result([0.0, 0.0, 0.0])])
    out = crag_search(run, S(crag_min_top3_score=1.0, crag_on_low="clarify"), ledger=ledger)
    assert out["results"] == [] and "Clarification needed:" in out["message"] and out["crag"]["action"] == "clarify"
    assert ledger.clarification_requested() is True
    assert crag_search(scripted(EvidenceLedger(), [result([0] * 3), result([0] * 3)])[0], S(crag_min_top3_score=1.0, crag_on_low="whatever"))["crag"]["action"] == "abstain"


def test_without_a_real_reranker_the_loop_is_skipped_and_says_so():
    ledger = EvidenceLedger()
    run, calls = scripted(ledger, [result([1.0, 0.5, 0.33], reranker="noop:passthrough")])
    out = crag_search(run, S(crag_min_top3_score=99.0), ledger=ledger)
    assert calls == [False] and out["crag"]["status"] == "skipped" and out["results"]  # results are NOT withheld on made-up scores


def test_a_pass_that_already_used_hyde_gets_no_second_pass():
    ledger = EvidenceLedger()
    run, calls = scripted(ledger, [result([0.0, 0.0, 0.0])])
    out = crag_search(run, S(crag_min_top3_score=1.0), already_hyde=True, ledger=ledger)
    assert calls == [True] and out["crag"]["status"] == "low_confidence" and out["crag"]["passes"] == 1


def test_an_empty_first_pass_is_low_and_hyde_can_rescue_it():
    ledger = EvidenceLedger()
    run, calls = scripted(ledger, [{**result([]), "results": []}, result([2.0, 2.0, 2.0])])
    out = crag_search(run, S(crag_min_top3_score=1.0), ledger=ledger)
    assert calls == [False, True] and out["crag"]["status"] == "recovered" and len(out["results"]) == 3


def test_hybrid_search_is_unchanged_with_crag_off_and_routes_through_it_when_on(monkeypatch):
    seen = []

    def once(project_id, query, scope="all", top_k=8, merge_siblings=False, settings=None, registry=None, source_ids=None,
             expand_parent=False, use_hyde=False, expand_graph=False, use_cag=False):
        seen.append(use_hyde)
        return result([0.0, 0.0, 0.0]) if not use_hyde else result([0.0, 0.0, 0.0])

    monkeypatch.setattr(HS, "_hybrid_search_once", once)
    off = HS.hybrid_search("p", "q", settings=S(enable_crag=False, crag_min_top3_score=1.0))
    assert seen == [False] and "crag" not in off and off["results"]  # exactly one pass, result untouched
    seen.clear()
    on = HS.hybrid_search("p", "q", settings=S(enable_crag=True, crag_min_top3_score=1.0))
    assert seen == [False, True] and on["results"] == [] and on["crag"]["status"] == "low_confidence"


def test_scripted_vague_questions_show_the_mechanism_with_a_paired_test(monkeypatch):
    """Six vague / Hinglish-style questions whose first pass misses the gold and whose HyDE pass finds it. Scripted, so the
    6-0 outcome is built in: it shows how the harness would report a real effect, it is not a measurement."""
    questions = [f"vague-{i}" for i in range(6)]
    items = [EvalItem(id=q, question=q, gold=[GoldSpan("code", f"src/g{i}.py", 1, 10)]) for i, q in enumerate(questions)]

    def once_for(item_index: int):
        def once(project_id, query, scope="all", top_k=8, merge_siblings=False, settings=None, registry=None, source_ids=None,
                 expand_parent=False, use_hyde=False, expand_graph=False, use_cag=False):
            if use_hyde:
                return result([3.0, 2.0, 1.0], paths=[f"src/g{item_index}.py", "src/x.py", "src/y.py"])
            return result([0.1, 0.0, 0.0], paths=["src/n1.py", "src/n2.py", "src/n3.py"])
        return once

    with_hits, without_hits = {}, {}
    for i, it in enumerate(items):
        monkeypatch.setattr(HS, "_hybrid_search_once", once_for(i))
        without_hits[it.id] = top_k_hit(HS.hybrid_search("p", it.question, settings=S(enable_crag=False, crag_min_top3_score=1.0)), it.gold)
        with_hits[it.id] = top_k_hit(HS.hybrid_search("p", it.question, settings=S(enable_crag=True, crag_min_top3_score=1.0)), it.gold)
    paired = paired_comparison(items, with_hits, without_hits)
    assert paired["with"]["hits"] == 6 and paired["without"]["hits"] == 0
    assert paired["mcnemar_exact"]["p_value"] == 0.0312 and paired["mcnemar_exact"]["significant_at_0.05"] is True


# ----------------------------------------------------------------------------- tiered CAG (eval-gated)
def test_cag_tier_is_off_by_default_and_never_touches_the_database():
    from src.config import AppSettings
    from src.retrieval.context_router import choose_retrieval_mode, should_use_cag

    assert AppSettings(_env_file=None).enable_cag_tier is False
    assert choose_retrieval_mode(50_000) == "rag"  # cag_enabled defaults to False
    assert should_use_cag("p", "all", None, S(enable_cag_tier=False)) is False


class _Cur:
    def __init__(self, rows):
        self.rows = list(rows)

    def execute(self, *a, **k):
        pass

    def fetchone(self):
        return self.rows.pop(0)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _fake_conn(monkeypatch, rows):
    from src.retrieval import context_router

    class Conn:
        def cursor(self):
            return _Cur(rows)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    @contextmanager
    def get_connection(url):
        yield Conn()

    monkeypatch.setattr(context_router, "get_connection", get_connection)
    return context_router


def test_cag_tier_picks_cag_only_for_one_small_source(monkeypatch):
    cr = _fake_conn(monkeypatch, [{"active_snapshot_id": 1}, {"sources": 1, "chars": 40_000}])  # ~10K tokens, one source
    assert cr.should_use_cag("p", "code", None, S(enable_cag_tier=True)) is True
    cr = _fake_conn(monkeypatch, [{"active_snapshot_id": 1}, {"sources": 3, "chars": 40_000}])  # multi-repo: hybrid search
    assert cr.should_use_cag("p", "code", None, S(enable_cag_tier=True)) is False
    cr = _fake_conn(monkeypatch, [{"active_snapshot_id": 1}, {"sources": 1, "chars": 900_000}])  # ~225K tokens: too big
    assert cr.should_use_cag("p", "code", None, S(enable_cag_tier=True)) is False
    cr = _fake_conn(monkeypatch, [{"active_snapshot_id": 1}, {"sources": 1, "chars": 40_000}])  # threshold is configurable
    assert cr.should_use_cag("p", "code", None, S(enable_cag_tier=True, cag_token_threshold=5_000)) is False
    cr = _fake_conn(monkeypatch, [])  # any error means "no"
    assert cr.should_use_cag("p", "code", None, S(enable_cag_tier=True)) is False
