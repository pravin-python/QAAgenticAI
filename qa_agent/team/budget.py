from __future__ import annotations

"""
Per-agent tool-call budget for the team pipeline.

Why: ADK counts every LLM call of one question (all parallel specialists together) against RunConfig.max_llm_calls
(default 500, env ADK_MAX_LLM_CALLS). An open-ended question ("QA plan for modules A, B and C") let each specialist
search and read in a loop until that shared cap was hit, which aborted the whole run with LlmCallsLimitExceededError and
produced no answer at all.

How: `before_tool_callback` counts the tool calls of one agent in one invocation. Once the budget is spent, the tool is
NOT run; the model gets a message telling it to stop retrieving and emit its final output from what it already has. The
run then ends normally with a (possibly partial) answer instead of crashing. Raising ADK_MAX_LLM_CALLS only postpones the
crash, so it is left alone.

Env: QA_SPECIALIST_TOOL_BUDGET (default 40), QA_SYNTHESIZER_TOOL_BUDGET (default 15) and QA_SINGLE_TOOL_BUDGET (default 60,
the single-mode agent). 0 disables the cap. An agent that hits its budget is recorded on the evidence ledger and the answer
is labelled partial.
"""

import os
import threading
from typing import Any, Callable, Dict, Optional

DEFAULT_SPECIALIST_BUDGET = 40
DEFAULT_SYNTHESIZER_BUDGET = 15
DEFAULT_SINGLE_BUDGET = 60

BUDGET_MESSAGE = (
    "TOOL BUDGET EXHAUSTED: you have used all the tool calls allowed for this question. Do not call any more tools. "
    "Write your final output now, using only evidence your earlier tool calls already returned. If that evidence does "
    "not cover part of the question, say so explicitly instead of searching further."
)


def _env_budget(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def _note_exhausted(ctx: Any) -> None:
    """Record on the question's evidence ledger that this agent was cut off, so the answer is labelled partial."""
    try:
        from src.retrieval.evidence import get_ledger

        ledger = get_ledger()
        if ledger is not None:
            ledger.note_budget_exhausted(str(getattr(ctx, "agent_name", "") or "agent"))
    except Exception:
        pass


def single_budget() -> int:
    """Single-mode agent (qa_agent/agent.py). Larger than a specialist's: one agent does the whole question."""
    return _env_budget("QA_SINGLE_TOOL_BUDGET", DEFAULT_SINGLE_BUDGET)


def specialist_budget() -> int:
    return _env_budget("QA_SPECIALIST_TOOL_BUDGET", DEFAULT_SPECIALIST_BUDGET)


def synthesizer_budget() -> int:
    return _env_budget("QA_SYNTHESIZER_TOOL_BUDGET", DEFAULT_SYNTHESIZER_BUDGET)


class ToolBudget:
    """Counts the tool calls of one agent per invocation and enforces the cap in two layers.

    1. `before_tool`: a tool call over budget is not run and returns BUDGET_MESSAGE.
    2. `before_model`: once the budget is spent, the model's next step gets NO tools in the request, plus a
       "write your final output now" turn. Layer 1 alone was not enough: models ignored the message and kept
       calling `read_source` (then 120 lines per call, now 300) for hundreds of steps.
    The counter is keyed by invocation id, so an agent object reused across chat turns starts from zero each turn.
    """

    def __init__(self, max_calls: Optional[int]) -> None:
        self.max_calls = int(max_calls or 0)
        self._lock = threading.Lock()
        self._counts: Dict[str, int] = {}

    def _key(self, ctx: Any) -> str:
        return str(getattr(ctx, "invocation_id", "") or "")

    def exhausted(self, ctx: Any) -> bool:
        if self.max_calls <= 0:
            return False
        with self._lock:
            return self._counts.get(self._key(ctx), 0) >= self.max_calls

    def before_tool(self, tool: Any, args: Dict[str, Any], tool_context: Any) -> Optional[Dict[str, Any]]:
        if self.max_calls <= 0:
            return None
        key = self._key(tool_context)
        with self._lock:
            if len(self._counts) > 64:  # old invocations are never needed again
                self._counts.clear()
            self._counts[key] = self._counts.get(key, 0) + 1
            used = self._counts[key]
        if used > self.max_calls:
            _note_exhausted(tool_context)
            return {"error": BUDGET_MESSAGE, "budget": self.max_calls, "tool": getattr(tool, "name", "")}
        return None

    def before_model(self, callback_context: Any, llm_request: Any) -> None:
        if not self.exhausted(callback_context):
            return None
        _note_exhausted(callback_context)
        from google.genai import types

        cfg = getattr(llm_request, "config", None)
        if cfg is not None:
            cfg.tools = None  # the model can no longer ask for a tool
            if hasattr(cfg, "tool_config"):
                cfg.tool_config = None
        llm_request.contents.append(types.Content(role="user", parts=[types.Part(text=BUDGET_MESSAGE)]))
        return None


def make_tool_budget_callback(max_calls: Optional[int]) -> Callable[..., Optional[Dict[str, Any]]]:
    """before_tool_callback only (layer 1). Prefer `ToolBudget` and wire both callbacks."""
    return ToolBudget(max_calls).before_tool
