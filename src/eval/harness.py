from __future__ import annotations

import json
import math
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from src.retrieval.evidence import normalize_path, parse_citation, spans_overlap
from src.retrieval.grounding import is_abstention

"""
Evaluation harness for the retrieval path.

It measures two things that need no LLM judge:
  1. Retrieval: do the top-k search results contain the gold evidence span?
  2. Grounding: does the agent cite the gold evidence when the answer exists, and does it
     abstain when the answer does not exist?

It does NOT judge whether the wording of an answer is correct. That needs a calibrated judge
and is out of scope here.

Golden file: JSON Lines, one question per line. Lines starting with `#` are ignored.
  {"id": "q1", "question": "...", "answerable": true, "category": "code",
   "gold": [{"path": "src/auth/login.py", "line_start": 10, "line_end": 48}]}
  {"id": "q2", "question": "...", "answerable": true, "category": "brd",
   "gold": [{"source_id": "src_brd_ab12cd34ef56", "page_start": 12, "page_end": 13}]}
  {"id": "q3", "question": "...", "answerable": false, "category": "near_miss"}
"""


@dataclass(frozen=True)
class GoldSpan:
    kind: str  # "code" | "doc"
    key: str  # repo path or source_id ("" = any document)
    start: int
    end: int


@dataclass
class EvalItem:
    id: str
    question: str
    answerable: bool = True
    category: str = "general"
    gold: List[GoldSpan] = field(default_factory=list)


def _parse_gold(raw: Dict[str, Any]) -> GoldSpan:
    if "path" in raw:
        start = int(raw.get("line_start", 1))
        return GoldSpan("code", normalize_path(raw["path"]), start, int(raw.get("line_end", start)))
    start = int(raw["page_start"])
    return GoldSpan("doc", str(raw.get("source_id") or ""), start, int(raw.get("page_end", start)))


def load_items(path: Path) -> List[EvalItem]:
    items: List[EvalItem] = []
    for line_no, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        try:
            raw = json.loads(text)
            items.append(
                EvalItem(
                    id=str(raw.get("id") or f"line{line_no}"),
                    question=str(raw["question"]),
                    answerable=bool(raw.get("answerable", True)),
                    category=str(raw.get("category") or "general"),
                    gold=[_parse_gold(g) for g in raw.get("gold") or []],
                )
            )
        except (KeyError, ValueError, TypeError) as exc:
            raise ValueError(f"{path}:{line_no}: invalid golden question ({exc})") from exc
    return items


def wilson_interval(successes: int, total: int, z: float = 1.96) -> Tuple[float, float]:
    """95% Wilson score interval. With small sets the interval is wide; report it, not just the rate."""
    if total <= 0:
        return 0.0, 0.0
    p = successes / total
    denom = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denom
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def _rate(successes: int, total: int) -> Dict[str, Any]:
    lo, hi = wilson_interval(successes, total)
    return {
        "n": total,
        "hits": successes,
        "rate": round(successes / total, 4) if total else None,
        "ci95": [round(lo, 4), round(hi, 4)] if total else None,
    }


def citation_hits_gold(citation: str, gold: GoldSpan) -> bool:
    parsed = parse_citation(citation.split(" (", 1)[0].strip().strip("[]"))
    if not parsed or parsed.kind != gold.kind:
        return False
    if gold.kind == "code":
        if parsed.key != gold.key:
            return False
    elif gold.key and parsed.key and parsed.key != gold.key:
        return False
    return spans_overlap(parsed.start, parsed.end, gold.start, gold.end)


def gold_recall(citations: Iterable[str], gold: List[GoldSpan]) -> float:
    """Share of gold spans touched by at least one citation."""
    if not gold:
        return 0.0
    cites = list(citations)
    hit = sum(1 for g in gold if any(citation_hits_gold(c, g) for c in cites))
    return hit / len(gold)


def score_retrieval(
    items: List[EvalItem],
    search_fn: Callable[[str], Dict[str, Any]],
) -> Dict[str, Any]:
    """Retrieval-only arm: no LLM answer, just whether search surfaces the gold spans."""
    scored = [it for it in items if it.answerable and it.gold]
    hits = 0
    recalls: List[float] = []
    degraded_runs = 0
    by_cat: Dict[str, List[int]] = defaultdict(lambda: [0, 0])
    misses: List[str] = []
    for it in scored:
        res = search_fn(it.question)
        if res.get("degraded"):
            degraded_runs += 1
        cites = [r["citation"] for r in res.get("results", []) if r.get("citable", True)]
        recall = gold_recall(cites, it.gold)
        recalls.append(recall)
        by_cat[it.category][1] += 1
        if recall > 0:
            hits += 1
            by_cat[it.category][0] += 1
        else:
            misses.append(it.id)
    return {
        "hit_rate": _rate(hits, len(scored)),
        "mean_gold_recall": round(sum(recalls) / len(recalls), 4) if recalls else None,
        "degraded_runs": degraded_runs,
        "by_category": {c: _rate(h, n) for c, (h, n) in sorted(by_cat.items())},
        "missed_ids": misses,
    }


def score_agent(
    items: List[EvalItem],
    ask_fn: Callable[[str], Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Agent arm. Wrong answers and wrong refusals are reported separately:
      - abstention_recall: unanswerable questions the agent refused (higher is better)
      - false_abstention: answerable questions the agent refused (lower is better)
      - evidence_hit: answerable questions whose verified citations touch the gold span
      - answered_without_gold_evidence: answered, but no verified citation touches the gold span
    """
    answerable = [it for it in items if it.answerable]
    unanswerable = [it for it in items if not it.answerable]
    correct_abstain = 0
    false_abstain = 0
    evidence_hit = 0
    with_gold = 0
    answered_no_gold: List[str] = []
    leaked: List[str] = []
    invalid_runs = 0
    retries = 0

    for it in items:
        res = ask_fn(it.question)
        abstained = res.get("verdict") in {"abstained", "rejected"} or is_abstention(res.get("answer", ""))
        if res.get("invalid_citations"):
            invalid_runs += 1
        if int(res.get("attempts", 1)) > 1:
            retries += 1
        if not it.answerable:
            if abstained:
                correct_abstain += 1
            else:
                leaked.append(it.id)
            continue
        if abstained:
            false_abstain += 1
            continue
        if it.gold:
            with_gold += 1
            if gold_recall(res.get("valid_citations", []), it.gold) > 0:
                evidence_hit += 1
            else:
                answered_no_gold.append(it.id)

    return {
        "abstention_recall": _rate(correct_abstain, len(unanswerable)),
        "false_abstention": _rate(false_abstain, len(answerable)),
        "evidence_hit": _rate(evidence_hit, with_gold),
        "runs_with_invalid_citations": invalid_runs,
        "runs_needing_retry": retries,
        "answered_unanswerable_ids": leaked,
        "answered_without_gold_evidence_ids": answered_no_gold,
    }


def run_eval(
    project_id: str,
    golden_file: Path,
    with_agent: bool = False,
    scope: str = "all",
    top_k: int = 8,
    provider_name: Optional[str] = None,
    model_name: Optional[str] = None,
    mode: str = "single",
) -> Dict[str, Any]:
    from src.retrieval.tools import search

    items = load_items(golden_file)
    report: Dict[str, Any] = {
        "project_id": project_id,
        "golden_file": str(golden_file),
        "questions": len(items),
        "answerable": sum(1 for it in items if it.answerable),
        "unanswerable": sum(1 for it in items if not it.answerable),
        "top_k": top_k,
        "scope": scope,
        "retrieval": score_retrieval(
            items, lambda q: search(project_id=project_id, query=q, scope=scope, top_k=top_k)
        ),
    }
    if with_agent:
        from qa_agent.agent import ask_agent

        report["agent_mode"] = mode
        report["agent"] = score_agent(
            items,
            lambda q: ask_agent(
                question=q,
                project_id=project_id,
                provider_name=provider_name,
                model_name=model_name,
                mode=mode,
            ),
        )
    return report
