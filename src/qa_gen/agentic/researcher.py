from __future__ import annotations

"""Stage 1 (Context), task mode: an ADK agent with the read-only KB tools turns a task into requirements with code citations.

Flow: research -> parse JSON (one repair turn) -> code checks (`context_checks.validate_brief`) -> if the checks found
problems, ONE revision turn in the same session with the list of problems -> code checks again. Whatever still fails after
that is kept visible in `validation` (citations removed, requirements left `unclear`), never silently passed.
"""

import asyncio
import json
import os
import re
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

from pydantic import ValidationError

from src.qa_gen.agentic.models import ResearcherOutput

AGENT_NAME = "testgen_researcher"
_FENCE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.S)


def _env_int(name: str, default: int, low: int) -> int:
    try:
        return max(low, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def researcher_budget() -> int:
    """Tool calls for the whole first answer (all turns until the first JSON)."""
    return _env_int("QA_RESEARCHER_TOOL_BUDGET", 40, 5)


def revision_allowance() -> int:
    """Extra tool calls for the one revision round (the budget is for the run, not per turn)."""
    return _env_int("QA_RESEARCHER_REVISION_CALLS", 10, 0)


def call_timeout() -> int:
    """Seconds one model request may take. LiteLLM waits 6000 s by default: a stuck request hung a live run for 20 min."""
    return _env_int("QA_RESEARCHER_CALL_TIMEOUT", 180, 30)


def run_seconds() -> int:
    """Wall-clock limit for the researcher. When it is reached the best answer so far is kept."""
    return _env_int("QA_RESEARCHER_SECONDS", 900, 60)


def run_budget(max_calls: int) -> Any:
    """A ToolBudget counted over the whole run, not per invocation. Each turn (answer, JSON repair, revision) is a new ADK
    invocation, and the per-invocation counter let one live run make 84 calls on a 40-call budget.
    Raise `max_calls` to give a later turn more calls."""
    from qa_agent.team.budget import ToolBudget

    class RunBudget(ToolBudget):
        def _key(self, ctx: Any) -> str:  # noqa: ARG002 - one counter for the run
            return "run"

        def used(self) -> int:
            with self._lock:
                return self._counts.get("run", 0)

    return RunBudget(max_calls)


def extract_json(text: str) -> Dict[str, Any]:
    """The JSON object in a model reply: a ```json fence, else the outermost {...}. Raises ValueError."""
    t = (text or "").strip()
    m = _FENCE.search(t)
    if m:
        t = m.group(1)
    else:
        start, end = t.find("{"), t.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("no JSON object in the reply")
        t = t[start:end + 1]
    data = json.loads(t)
    if not isinstance(data, dict):
        raise ValueError("the reply is not a JSON object")
    return data


def parse_output(text: str) -> ResearcherOutput:
    data = extract_json(text)
    return ResearcherOutput.model_validate(data)


# ----------------------------------------------------------------------------------------------------------------------
# tool-call log (kb_calls in requirements.json)
# ----------------------------------------------------------------------------------------------------------------------
def summarize_call(name: str, args: Dict[str, Any], result: Any) -> Dict[str, Any]:
    entry: Dict[str, Any] = {"tool": name}
    args = {k: v for k, v in (args or {}).items() if k != "project_id"}
    entry["args"] = args
    if not isinstance(result, dict):
        return entry
    if result.get("error"):
        entry["error"] = str(result["error"])[:200]
    if name == "search":
        entry["top_hits"] = [h.get("citation") or h.get("symbol_or_path") for h in (result.get("results") or [])[:6]]
    elif name == "read_source":
        entry["citation"] = result.get("citation")
    elif name == "query_facts":
        entry["count"] = result.get("count")
    elif name == "graph":
        entry["keys"] = [k for k, v in result.items() if isinstance(v, list) and v][:6]
    elif name == "form_rules":
        entry["messages"] = [r.get("message_citation") for r in (result.get("rules") or []) if r.get("message_citation")]
    elif name == "customizations":
        entry["files"] = len(result.get("files") or result.get("items") or [])
    return entry


class ReadOnce:
    """before_tool callback: a read_source of a range this run already read gets a short reminder instead of the text again.
    It runs before the budget counter, so the first `free_repeats` repeats cost no budget (models re-read the same lines
    many times otherwise). Later repeats still get the reminder but are charged to the budget: seen live, a model called
    the same read 171 times in a row, and a free reminder never ended that loop."""

    def __init__(self, free_repeats: Optional[int] = None, charge: Any = None) -> None:
        self.read: Dict[str, List[Tuple[int, int, str]]] = {}
        self.repeats = 0
        self.free_repeats = _env_int("QA_RESEARCHER_FREE_REPEATS", 6, 0) if free_repeats is None else free_repeats
        self.charge = charge  # the budget's before_tool: counts the call, returns its error once the budget is spent
        self._same: Dict[Tuple[str, int, int], int] = {}

    def before_tool(self, tool: Any, args: Dict[str, Any], tool_context: Any) -> Optional[Dict[str, Any]]:
        if getattr(tool, "name", "") != "read_source":
            return None
        ref = str(args.get("ref") or "")
        start = int(args.get("start_line") or 1)
        end = int(args.get("end_line") or start + 299)
        for a, b, citation in self.read.get(ref, []):
            if a <= start and end <= b:
                self.repeats += 1
                if self.repeats > self.free_repeats and self.charge is not None:
                    spent = self.charge(tool, args, tool_context)
                    if spent is not None:
                        return spent
                times = self._same[(ref, start, end)] = self._same.get((ref, start, end), 0) + 1
                note = (f"You already read {ref} lines {a}-{b} in this run; the text is earlier in this conversation. "
                        "Cite inside that range (narrow it if you need), or read a different range.")
                if times >= 3:
                    note = (f"STOP: this is call {times + 1} of the same read. You have this text already. "
                            "Do not call read_source for it again; write the final JSON object now.")
                return {"already_read": True, "citation": citation, "note": note}
        return None

    def after_tool(self, tool: Any, args: Dict[str, Any], tool_context: Any, tool_response: Any) -> None:
        if getattr(tool, "name", "") != "read_source" or not isinstance(tool_response, dict):
            return None
        m = re.search(r":(\d+)-(\d+)@", str(tool_response.get("citation") or ""))
        if m:
            self.read.setdefault(str(args.get("ref") or ""), []).append((int(m.group(1)), int(m.group(2)), tool_response["citation"]))
        return None


class CallLog:
    def __init__(self, progress: Optional[bool] = None) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.read_once: Optional[ReadOnce] = None
        self.budget: Any = None
        self.progress = (os.getenv("QA_RESEARCHER_PROGRESS", "1") != "0") if progress is None else progress
        self._t0 = time.perf_counter()

    def after_tool(self, tool: Any, args: Dict[str, Any], tool_context: Any, tool_response: Any) -> None:
        try:
            entry = summarize_call(getattr(tool, "name", str(tool)), args, tool_response)
            self.calls.append(entry)
            if self.progress:  # one line per call on stderr: a stalled run shows where it stopped
                print(f"[researcher {time.perf_counter() - self._t0:6.0f}s] #{len(self.calls)} "
                      f"{json.dumps(entry, ensure_ascii=False)[:160]}", file=sys.stderr, flush=True)
        except Exception:  # the log must never break the run
            pass
        return None


# ----------------------------------------------------------------------------------------------------------------------
# agent
# ----------------------------------------------------------------------------------------------------------------------
def build_researcher(project_id: str, log: CallLog, provider_name: Optional[str] = None, model_name: Optional[str] = None) -> Any:
    from google.adk.agents import LlmAgent

    from src.mcp_config import with_mcp
    from src.providers.registry import get_provider_registry
    from src.providers.temperature import factual_generate_config
    from src.retrieval.customizations import customizations
    from src.retrieval.sandbox import SOURCE_DATA_RULE
    from src.qa_gen.agentic.form_rules import form_rules
    from src.retrieval.tools import graph, query_facts, read_source, search
    from src.skill_loader import load_skill

    model = get_provider_registry().get_adk_model(provider_name=provider_name, model_name=model_name)
    extra = getattr(model, "_additional_args", None)
    if isinstance(extra, dict):  # LiteLLM: bound each request (default 6000 s); a timeout raises, the run keeps its best answer
        extra.setdefault("timeout", call_timeout())
    instruction = load_skill("testgen-researcher", fallback="Turn the task into requirements with code citations; reply with JSON only.")
    instruction += f"\n\nActive project_id: `{project_id}`. Pass it to every tool.\n\n{SOURCE_DATA_RULE}"
    tools, instruction = with_mcp(AGENT_NAME, [search, read_source, graph, query_facts, customizations, form_rules], instruction)
    budget = run_budget(researcher_budget())
    once = ReadOnce(charge=budget.before_tool)
    log.read_once = once
    log.budget = budget
    return LlmAgent(
        name=AGENT_NAME,
        model=model,
        description="Stage 1 of test generation: requirements and the code behind them, from the KB only.",
        # A callable instruction is not templated by ADK: `{product_url}` and JSON braces in the skill stay literal.
        instruction=lambda _ctx, _text=instruction: _text,
        tools=tools,
        before_tool_callback=[once.before_tool, budget.before_tool],  # first non-None result wins: repeats skip the budget
        before_model_callback=budget.before_model,
        after_tool_callback=[once.after_tool, log.after_tool],
        generate_content_config=factual_generate_config(),
    )


def task_prompt(task: str, url: Optional[str], kb: Dict[str, Any]) -> str:
    return (
        f"TASK (written by a person):\n<<<\n{task}\n>>>\n\n"
        f"Site under test: {url or '(not given)'}\n"
        + (f"Live storefront theme: {kb['theme']}. A template in this theme (or its parent themes) wins over the same "
           "template in a parent theme or a module: cite the file this theme renders.\n" if kb.get("theme") else "")
        + f"KB snapshot {kb.get('snapshot')} at commit {str(kb.get('commit') or '')[:10]}: copy citations from tool results only.\n\n"
        "Find every requirement in the task and the code behind each one, then reply with the JSON object only."
    )


def revision_prompt(issues: List[str]) -> str:
    return (
        "The code checker found these problems in your JSON:\n- " + "\n- ".join(issues) +
        "\n\nFix them: read the code you need with the tools, then reply with the COMPLETE corrected JSON object only "
        "(all requirements, not just the changed ones). If a problem cannot be fixed from the code, set that requirement to "
        "\"unclear\" with unclear_reason."
    )


async def _run(agent: Any, prompts_then: Any) -> Any:  # pragma: no cover - thin ADK glue, exercised by live runs
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.genai import types

    service = InMemorySessionService()
    await service.create_session(app_name="qa_testgen", user_id="testgen", session_id="ctx")
    runner = Runner(agent=agent, app_name="qa_testgen", session_service=service)

    async def turn(text: str) -> str:
        answer = ""
        async for event in runner.run_async(user_id="testgen", session_id="ctx",
                                            new_message=types.Content(role="user", parts=[types.Part(text=text)])):
            if event.content and event.content.parts and event.is_final_response():
                texts = [p.text for p in event.content.parts if getattr(p, "text", None) and not getattr(p, "thought", False)]
                if texts:
                    answer = "\n".join(texts).strip()
        return answer

    return await prompts_then(turn)


def research_task(project_id: str, task: str, url: Optional[str], kb: Dict[str, Any], validate: Any,
                  provider_name: Optional[str] = None, model_name: Optional[str] = None) -> Tuple[Optional[ResearcherOutput], Dict[str, Any]]:
    """Run the researcher. `validate(output) -> list of issues` is the code check; it decides whether to ask for one revision.
    Returns (final output or None, run info: kb_calls, rounds, timings, raw replies, errors)."""
    log = CallLog()
    agent = build_researcher(project_id, log, provider_name, model_name)
    info: Dict[str, Any] = {"rounds": [], "errors": []}
    t0 = time.perf_counter()

    best: Dict[str, Optional[ResearcherOutput]] = {"out": None}  # survives a timeout or a failed turn

    async def flow(turn: Any) -> Optional[ResearcherOutput]:
        reply = await turn(task_prompt(task, url, kb))
        out = _parse_or_none(reply, info)
        if out is None:  # one repair turn for unparseable output
            reply = await turn("Your reply was not the JSON object described. Reply with ONLY that JSON object now, no tool calls.")
            out = _parse_or_none(reply, info)
        if out is None:
            return None
        best["out"] = out
        issues = validate(out)
        info["rounds"].append({"round": 1, "requirements": len(out.requirements), "issues": issues})
        if issues:
            if log.budget is not None:  # the revision may read a little more code, on top of what round 1 used
                log.budget.max_calls = max(log.budget.max_calls, log.budget.used()) + revision_allowance()
            reply = await turn(revision_prompt(issues))
            revised = _parse_or_none(reply, info)
            if revised is not None:
                out = revised
                best["out"] = out
                info["rounds"].append({"round": 2, "requirements": len(out.requirements), "issues": validate(out)})
        return out

    async def bounded() -> Optional[ResearcherOutput]:
        return await asyncio.wait_for(_run(agent, flow), timeout=run_seconds())

    try:
        out = asyncio.run(bounded())
    except asyncio.TimeoutError:
        out = best["out"]
        info["errors"].append({"error": f"researcher stopped at the {run_seconds()} s time limit "
                                        f"(QA_RESEARCHER_SECONDS); kept {'the last answer' if out else 'no answer'}"})
    except Exception as exc:  # noqa: BLE001 - a model/API failure ends the run but keeps what was found
        out = best["out"]
        info["errors"].append({"error": f"researcher failed: {type(exc).__name__}: {str(exc)[:300]}"})
    info["kb_calls"] = log.calls
    info["repeat_reads_skipped"] = log.read_once.repeats if log.read_once else 0
    info["seconds"] = round(time.perf_counter() - t0, 1)
    return out, info


def _parse_or_none(reply: str, info: Dict[str, Any]) -> Optional[ResearcherOutput]:
    try:
        return parse_output(reply)
    except (ValueError, ValidationError, json.JSONDecodeError) as exc:
        info["errors"].append({"error": f"{type(exc).__name__}: {str(exc)[:300]}", "reply_head": (reply or "")[:400]})
        return None
