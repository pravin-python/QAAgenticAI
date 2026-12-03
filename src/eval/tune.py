from __future__ import annotations

"""
Tune the fusion weights (symbol-branch weight and RRF k) on a golden file.

Search is run once per answerable question with top_k=20; the logged `branch_ranks` of each result are then re-fused
offline for every (weight, k) pair of a small grid, and the pair with the best hit rate wins (ties: mean gold recall,
then closeness to the current defaults, so a noisy golden file does not move weights for nothing). Nothing changes
until `--apply` writes `<DATA_DIR>/fusion_weights.json`; delete that file to go back to the defaults.
"""

import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.config import AppSettings, get_settings
from src.eval.harness import EvalItem, gold_recall, load_items
from src.retrieval.hybrid_search import DEFAULT_RRF_K, DEFAULT_SYMBOL_WEIGHT, fusion_params

WEIGHT_GRID = (0.6, 0.8, 1.0, 1.2, 1.5, 2.0)
K_GRID = (20.0, 40.0, 60.0, 100.0)


def refuse(results: List[Dict[str, Any]], weight: float, k: float, top_k: int = 8) -> List[Dict[str, Any]]:
    """Re-fuse logged branch ranks with new parameters and return the top results."""
    scored: List[Tuple[float, Dict[str, Any]]] = []
    for r in results:
        score = 0.0
        for branch, rank in (r.get("branch_ranks") or {}).items():
            w = weight if branch.startswith("symbol") else 1.0
            score += w / (k + rank)
        scored.append((score, r))
    scored.sort(key=lambda t: -t[0])
    return [r for _s, r in scored[:top_k]]


def tune_fusion(
    project_id: str,
    golden_file: Path,
    scope: str = "all",
    top_k: int = 8,
    apply: bool = False,
    settings: Optional[AppSettings] = None,
    search_fn: Optional[Callable[[str], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    settings = settings or get_settings()
    items: List[EvalItem] = [i for i in load_items(golden_file) if i.answerable and i.gold]
    if not items:
        return {"status": "no_answerable_questions", "message": "The golden file needs answerable questions with gold spans."}
    if search_fn is None:
        from src.retrieval.hybrid_search import hybrid_search

        def search_fn(q: str) -> Dict[str, Any]:
            return hybrid_search(project_id, q, scope=scope, top_k=20)

    pools = [(it, [r for r in search_fn(it.question).get("results", []) if r.get("citable", True)]) for it in items]
    current = fusion_params(settings)
    rows: List[Dict[str, Any]] = []
    for w in WEIGHT_GRID:
        for k in K_GRID:
            hits, recall = 0, 0.0
            for it, results in pools:
                top = refuse(results, w, k, top_k)
                rc = gold_recall([r["citation"] for r in top], it.gold)
                recall += rc
                hits += 1 if rc > 0 else 0
            rows.append({"symbol_weight": w, "rrf_k": k, "hits": hits, "hit_rate": round(hits / len(pools), 4), "mean_gold_recall": round(recall / len(pools), 4)})

    def distance(r: Dict[str, Any]) -> float:
        return abs(r["symbol_weight"] - current[0]) / 2 + abs(r["rrf_k"] - current[1]) / 100

    best = sorted(rows, key=lambda r: (-r["hit_rate"], -r["mean_gold_recall"], distance(r)))[0]
    baseline = next((r for r in rows if r["symbol_weight"] == min(WEIGHT_GRID, key=lambda x: abs(x - current[0]))
                     and r["rrf_k"] == min(K_GRID, key=lambda x: abs(x - current[1]))), rows[0])
    improved = best["hit_rate"] > baseline["hit_rate"] or (best["hit_rate"] == baseline["hit_rate"] and best["mean_gold_recall"] > baseline["mean_gold_recall"])
    out = {
        "status": "ok", "questions": len(pools), "current": {"symbol_weight": current[0], "rrf_k": current[1]},
        "defaults": {"symbol_weight": DEFAULT_SYMBOL_WEIGHT, "rrf_k": DEFAULT_RRF_K},
        "baseline_row": baseline, "best": best, "improves_on_current": bool(improved), "grid": rows, "applied": False,
        "note": "Tuned on the fused order before reranking. Keep a held-out set: a gain on the file you tuned on can be overfitting.",
    }
    if apply and improved:
        target = settings.resolved_data_dir / "fusion_weights.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"symbol_weight": best["symbol_weight"], "rrf_k": best["rrf_k"], "tuned_on": str(golden_file), "questions": len(pools)}, indent=2), encoding="utf-8")
        out["applied"] = True
        out["written_to"] = str(target)
    return out
