from __future__ import annotations

"""
CRAG low-confidence loop (Phase 5A item 3). OFF by default (`ENABLE_CRAG=false`) until it is evaluated.

Corrective retrieval in four steps, around one search call:

  1. run the normal retrieval pass and LOG the cross-encoder reranker scores of the top results;
  2. if the mean relevance of the top 3 is below `CRAG_MIN_TOP3_SCORE`, run ONE more pass with a HyDE rewrite
     (a hypothetical passage, used only to find candidates, never shown or cited);
  3. keep the better pass; if it is now above the threshold the answer proceeds normally;
  4. if it is still low, the results are WITHHELD from the agent (and from the evidence ledger, so nothing in them can be
     cited) and the search result says to abstain, or to ask the user for clarification (`CRAG_ON_LOW=clarify`).

Limits, stated plainly:
  * The check needs real cross-encoder scores. With no reranker (the no-op or the RRF fallback) the scores are not
    relevance scores, so the loop is skipped and the result says so; it never invents a threshold for them.
  * Reranker scores are model-specific logits. The default threshold (0.0) is a placeholder: calibrate it on the golden set
    (including the vague / Hinglish questions) before turning the loop on. No recall gain is claimed here.
"""

import logging
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

TOP_N = 3
CROSS_ENCODER = "cross_encoder"


def score_kind(reranker_label: str) -> str:
    """`cross_encoder` only when a real reranker produced the scores (not the no-op or the RRF fallback)."""
    label = (reranker_label or "").lower()
    if label.startswith("noop") or label.startswith("none") or not label:
        return "noop"
    if label == "rrf_fallback":
        return "rrf"
    return CROSS_ENCODER


def top_scores(result: Dict[str, Any], n: int = TOP_N) -> List[float]:
    return [float(r["score"]) for r in (result.get("results") or [])[:n] if isinstance(r.get("score"), (int, float))]


def assess(result: Dict[str, Any], threshold: float) -> Dict[str, Any]:
    """Relevance of one retrieval pass: mean of the top-3 reranker scores (empty result = nothing found = low)."""
    kind = result.get("score_kind") or score_kind(str(result.get("reranker") or ""))
    scores = top_scores(result)
    mean: Optional[float] = round(sum(scores) / len(scores), 4) if scores else None
    low = (not scores) or (mean is not None and mean < threshold)
    return {"kind": kind, "top_scores": [round(s, 4) for s in scores], "top3_mean": mean, "threshold": threshold, "low": low}


def crag_search(
    run_once: Callable[[bool], Dict[str, Any]],
    settings: Any,
    already_hyde: bool = False,
    ledger: Any = None,
    query: str = "",
) -> Dict[str, Any]:
    """Run `run_once(use_hyde)` under the CRAG policy. `ledger` (optional) gets the retrieval events and is rolled back
    for withheld passes. Returns a search result with a `crag` block describing what happened."""
    threshold = float(getattr(settings, "crag_min_top3_score", 0.0))
    action = str(getattr(settings, "crag_on_low", "abstain") or "abstain").strip().lower()
    action = action if action in {"abstain", "clarify"} else "abstain"
    start = ledger.mark() if ledger is not None else 0

    def note(ev: Dict[str, Any], status: str, pass_no: int, **more: Any) -> None:
        event = {"query": query[:200], "pass": pass_no, "status": status, **{k: ev[k] for k in ("kind", "top_scores", "top3_mean", "threshold")}, **more}
        logger.info("crag: pass=%s status=%s kind=%s top3_mean=%s top_scores=%s threshold=%s", pass_no, status, ev["kind"], ev["top3_mean"], ev["top_scores"], threshold)
        if ledger is not None:
            ledger.note_retrieval(event)

    first = run_once(already_hyde)
    ev1 = assess(first, threshold)
    if ev1["kind"] != CROSS_ENCODER:
        note(ev1, "skipped", 1, reason="no cross-encoder scores")
        first["crag"] = {"status": "skipped", "reason": "no cross-encoder scores; the loop needs real relevance scores", **{k: ev1[k] for k in ("kind", "top_scores")}}
        return first
    if not ev1["low"]:
        note(ev1, "ok", 1)
        first["crag"] = {"status": "ok", "passes": 1, **{k: ev1[k] for k in ("top_scores", "top3_mean", "threshold")}}
        return first

    mid = ledger.mark() if ledger is not None else 0
    note(ev1, "low_first_pass", 1)
    second: Optional[Dict[str, Any]] = None
    ev2: Optional[Dict[str, Any]] = None
    if not already_hyde:  # a pass that already used HyDE has nothing more to add
        second = run_once(True)
        ev2 = assess(second, threshold)
        note(ev2, "second_pass_hyde", 2)

    best, best_ev, passes = first, ev1, 1
    def rel(ev: Dict[str, Any]) -> float:
        return ev["top3_mean"] if ev["top3_mean"] is not None else float("-inf")

    if second is not None and ev2 is not None and rel(ev2) > rel(ev1):
        best, best_ev, passes = second, ev2, 2
    if ledger is not None and second is not None:  # keep the spans of the kept pass only
        if passes == 2:
            ledger.rollback(start, mid)
        else:
            ledger.rollback(mid)

    if not best_ev["low"]:
        best["crag"] = {"status": "recovered", "passes": 2, "kept_pass": passes, **{k: best_ev[k] for k in ("top_scores", "top3_mean", "threshold")}}
        note(best_ev, "recovered", passes)
        return best

    # still low: withhold the results (and their spans) from the agent
    if ledger is not None:
        ledger.rollback(start)
    withheld = len(best.get("results") or [])
    note(best_ev, "low_confidence", passes, action=action, withheld=withheld)
    guidance = (
        "Ask the user ONE short clarifying question (start it with 'Clarification needed:'); do not answer from memory."
        if action == "clarify"
        else "Reply exactly: No evidence found in the knowledge base."
    )
    degraded = sorted(set((best.get("degraded") or []) + ["crag_low_confidence"]))
    return {
        **{k: v for k, v in best.items() if k not in {"results", "graph_context", "glossary_matches"}},
        "results": [],
        "degraded": degraded,
        "message": f"Retrieval confidence is too low after a second pass (top-3 relevance {best_ev['top3_mean']} < {threshold}); "
                   f"the {withheld} weak result(s) were withheld because they must not be cited. {guidance}",
        "crag": {"status": "low_confidence", "action": action, "passes": 2 if second is not None else 1, "withheld": withheld,
                 **{k: best_ev[k] for k in ("top_scores", "top3_mean", "threshold")}},
    }
