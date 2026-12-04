from __future__ import annotations

"""
Calibrate the CRAG low-confidence threshold (`CRAG_MIN_TOP3_SCORE`) on a golden file. Deterministic, no LLM.

Why: the cross-encoder returns model-specific logits, so the default threshold (0.0) is a placeholder. The threshold decides when
the agent is told "no evidence found": too low and weak answers get through, too high and good answers are withheld.

How: each golden question is searched once (top-k logged). For a candidate threshold T the loop would withhold a question when the
mean of its top-3 reranker scores is below T. Per candidate this reports

  * answerable questions whose gold span was in the results AND would still be shown   (hit retention, higher is better)
  * unanswerable questions (near-misses) that would be withheld                        (abstention rate, higher is better)

and picks the T that maximises their mean, among the T that keep at least `min_retention` of the hits (default 0.9). Ties go to
the T closest to the current setting, so a noisy file does not move the threshold for nothing.

Limits, stated plainly:
  * It needs real cross-encoder scores. With the no-op reranker or the RRF fallback it refuses (status `no_cross_encoder_scores`)
    instead of inventing a threshold.
  * The result is only as good as the golden file. With few questions the intervals are wide and the report says `too_few_questions`;
    run it on a real store and a real BRD before locking anything. A draft built by `golden-draft` is a baseline, not real traffic.
  * `--apply` writes a record (`<DATA_DIR>/crag_threshold.json`) and prints the `.env` line; the loop itself reads only the
    `CRAG_MIN_TOP3_SCORE` setting, so the operator sets it.
"""

import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from src.config import AppSettings, get_settings
from src.eval.harness import _rate, gold_recall, load_items
from src.retrieval.crag import CROSS_ENCODER, score_kind, top_scores

MIN_ANSWERABLE = 30
MIN_UNANSWERABLE = 10


def _mean_top3(result: Dict[str, Any]) -> Optional[float]:
    s = top_scores(result)
    return sum(s) / len(s) if s else None


def _candidates(means: List[float], current: float) -> List[float]:
    vals = sorted({round(m, 4) for m in means})
    out = {round(current, 4)}
    if vals:
        out.add(round(vals[0] - 1.0, 4))  # below everything: nothing is withheld
        out.add(round(vals[-1] + 1.0, 4))  # above everything: everything is withheld
        out.update(round((a + b) / 2, 4) for a, b in zip(vals, vals[1:]))
    return sorted(out)


def evaluate(rows: List[Dict[str, Any]], threshold: float) -> Dict[str, Any]:
    ans = [r for r in rows if r["answerable"]]
    hits = [r for r in ans if r["hit"]]
    unans = [r for r in rows if not r["answerable"]]

    def shown(r: Dict[str, Any]) -> bool:
        return r["mean"] is not None and r["mean"] >= threshold

    return {"threshold": threshold, "hit_retention": _rate(sum(1 for r in hits if shown(r)), len(hits)),
            "abstention": _rate(sum(1 for r in unans if not shown(r)), len(unans)),
            "answerable_withheld": sum(1 for r in ans if not shown(r)), "unanswerable_shown": sum(1 for r in unans if shown(r))}


def _objective(ev: Dict[str, Any]) -> float:
    a, b = ev["hit_retention"]["rate"], ev["abstention"]["rate"]
    return ((a if a is not None else 1.0) + (b if b is not None else 1.0)) / 2


def tune_crag(
    project_id: str,
    golden_file: Path,
    scope: str = "all",
    top_k: int = 8,
    min_retention: float = 0.9,
    holdout_every: int = 4,
    apply: bool = False,
    settings: Optional[AppSettings] = None,
    search_fn: Optional[Callable[[str], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    settings = settings or get_settings()
    items = load_items(golden_file)
    if not items:
        return {"status": "empty_golden_file"}
    if search_fn is None:
        from src.retrieval.hybrid_search import hybrid_search

        def search_fn(q: str) -> Dict[str, Any]:
            return hybrid_search(project_id, q, scope=scope, top_k=top_k)

    rows: List[Dict[str, Any]] = []
    kinds = set()
    for idx, it in enumerate(items):
        res = search_fn(it.question)
        kinds.add(res.get("score_kind") or score_kind(str(res.get("reranker") or "")))
        cites = [r["citation"] for r in (res.get("results") or []) if r.get("citable", True) and r.get("citation")]
        rows.append({"id": it.id, "answerable": bool(it.answerable and it.gold), "hit": bool(it.gold) and gold_recall(cites, it.gold) > 0,
                     "mean": _mean_top3(res), "held_out": holdout_every > 0 and idx % holdout_every == 0})
    if kinds != {CROSS_ENCODER}:
        return {"status": "no_cross_encoder_scores", "score_kinds": sorted(kinds),
                "message": "The reranker is the no-op or the RRF fallback, so the scores are not relevance scores. Enable a real cross-encoder first; no threshold is invented."}

    current = float(getattr(settings, "crag_min_top3_score", 0.0))
    fit = [r for r in rows if not r["held_out"]] or rows
    held = [r for r in rows if r["held_out"]]
    means = [r["mean"] for r in fit if r["mean"] is not None]
    table = [evaluate(fit, t) for t in _candidates(means, current)]
    ok = [e for e in table if (e["hit_retention"]["rate"] or 0.0) >= min_retention or e["hit_retention"]["n"] == 0]
    pool = ok or [min(table, key=lambda e: e["threshold"])]  # nobody keeps enough hits: do not withhold anything
    best = sorted(pool, key=lambda e: (-_objective(e), abs(e["threshold"] - current)))[0]
    baseline = evaluate(fit, current)
    n_ans, n_unans = sum(1 for r in fit if r["answerable"]), sum(1 for r in fit if not r["answerable"])
    warnings = []
    if n_ans < MIN_ANSWERABLE or n_unans < MIN_UNANSWERABLE:
        warnings.append(f"too_few_questions: {n_ans} answerable / {n_unans} unanswerable (want >= {MIN_ANSWERABLE} / {MIN_UNANSWERABLE}); the intervals are wide, do not lock this")
    if not ok:
        warnings.append(f"no threshold keeps {min_retention:.0%} of the answerable hits; the lowest threshold is suggested so nothing good is withheld")
    out: Dict[str, Any] = {
        "status": "ok", "questions": len(rows), "fit_questions": len(fit), "held_out_questions": len(held), "current": current,
        "baseline": baseline, "best": best, "held_out_at_best": evaluate(held, best["threshold"]) if held else None,
        "held_out_at_current": evaluate(held, current) if held else None, "grid": table, "warnings": warnings, "applied": False,
        "recommended_env": f"CRAG_MIN_TOP3_SCORE={best['threshold']}",
        "note": "Calibrated on the golden file only. Re-run on a real store and BRD; the best threshold on the fit set can be overfitting, check held_out_at_best.",
    }
    if apply and not warnings:
        target = settings.resolved_data_dir / "crag_threshold.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"crag_min_top3_score": best["threshold"], "tuned_on": str(golden_file), "questions": len(rows),
                                      "hit_retention": best["hit_retention"], "abstention": best["abstention"]}, indent=2), encoding="utf-8")
        out.update(applied=True, written_to=str(target), next_step="set CRAG_MIN_TOP3_SCORE in .env to the recommended value; the loop reads only that setting")
    elif apply:
        out["apply_skipped"] = "warnings present: nothing was written"
    return out
