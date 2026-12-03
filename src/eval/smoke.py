from __future__ import annotations

"""
Phase 1 live smoke gate (`qa_kb.py smoke-test`): does a real project, with the configured providers, behave as the plan says?

Steps (the roadmap's gate, automated):
  1. providers: an LLM, an embedder and a reranker are configured with keys
  2. search: answerable golden questions find their gold evidence; `degraded` is empty (BM25, vectors and reranker all ran)
  3. ask (needs the LLM): an answerable question returns verdict `grounded` with citations verified against the ledger
  4. ask: an out-of-scope question returns the abstention text
Steps 3 and 4 call the model; `--no-llm` skips them and says so. Nothing is written.
"""

from pathlib import Path
from typing import Any, Dict, List, Optional

from src.config import get_settings
from src.eval.harness import load_items, score_retrieval
from src.providers.registry import get_provider_registry
from src.retrieval.hybrid_search import hybrid_search

ABSTAIN = "no evidence found in the knowledge base"


def _step(name: str, ok: Optional[bool], detail: Any) -> Dict[str, Any]:
    return {"step": name, "status": "skipped" if ok is None else ("pass" if ok else "fail"), "detail": detail}


def run_smoke(project_id: str, golden_file: Optional[Path] = None, with_llm: bool = True, scope: str = "all", mode: str = "single") -> Dict[str, Any]:
    steps: List[Dict[str, Any]] = []
    try:
        summary = get_provider_registry(refresh=True).summary()
        keys = {k: summary[k].get("key_set") for k in ("llm", "embeddings", "reranker") if k in summary}
        steps.append(_step("providers configured", all(v for v in keys.values()) if keys else False, {k: summary[k] for k in keys}))
    except Exception as exc:  # an unknown provider name or a broken providers.yaml is exactly what this step should report
        steps.append(_step("providers configured", False, f"{type(exc).__name__}: {exc}"))

    items = [i for i in (load_items(golden_file) if golden_file else []) if i.answerable and i.gold][:15]
    degraded_runs: List[List[str]] = []
    if items:
        report = score_retrieval(items, lambda q: _capture(hybrid_search(project_id, q, scope=scope, top_k=8), degraded_runs))
        steps.append(_step("search finds gold evidence", (report["hit_rate"]["rate"] or 0) >= 0.5, {"hit_rate": report["hit_rate"], "missed": report["missed_ids"][:10]}))
        flat = sorted({d for run in degraded_runs for d in run})
        steps.append(_step("search is not degraded", not flat, {"degraded": flat or "none"}))
    else:
        steps.append(_step("search finds gold evidence", None, "pass --golden <file> (see `golden-draft`)"))

    if with_llm and items:
        from qa_agent.agent import ask_agent

        a = ask_agent(items[0].question, project_id=project_id, mode=mode)
        steps.append(_step("answerable question is grounded", a["verdict"] == "grounded" and bool(a["valid_citations"]) and a["verification_mode"] == "ledger",
                           {"verdict": a["verdict"], "reason": a["verdict_reason"], "citations": len(a["valid_citations"]), "verification": a["verification_mode"], "support": (a.get("support") or {}).get("passed")}))
        b = ask_agent("What is the recipe for sourdough bread and the weather in Lisbon tomorrow?", project_id=project_id, mode=mode)
        steps.append(_step("out-of-scope question abstains", ABSTAIN in b["answer"].lower(), {"verdict": b["verdict"], "answer": b["answer"][:160]}))
    else:
        steps.append(_step("answerable question is grounded", None, "skipped (--no-llm or no golden file)"))
        steps.append(_step("out-of-scope question abstains", None, "skipped (--no-llm or no golden file)"))

    failed = [s["step"] for s in steps if s["status"] == "fail"]
    return {"project_id": project_id, "passed": not failed, "failed_steps": failed, "steps": steps}


def _capture(res: Dict[str, Any], sink: List[List[str]]) -> Dict[str, Any]:
    sink.append(list(res.get("degraded") or []))
    return res
