"""Team pipeline: per-agent tool budget (stops runaway read_source loops) and the handoff of the user's question
when the working-memory block is put in front of it."""
from google.adk.models.llm_request import LlmRequest
from google.genai import types

from qa_agent.team.budget import BUDGET_MESSAGE, ToolBudget
from qa_agent.team.ledger_handoff import question_from_prompt
from qa_agent.team.specialists import (
    build_ba_agent,
    build_qa_troubleshooter_agent,
    build_synthesizer_agent,
    build_tech_lead_agent,
)
from src.ingestion.agent_memory import MEMORY_CONTEXT_HEADER
from src.retrieval.sandbox import wrap_source_data


class _Ctx:
    def __init__(self, inv="inv1"):
        self.invocation_id = inv


class _Tool:
    name = "read_source"


def test_tool_budget_blocks_over_budget_calls_per_invocation():
    b = ToolBudget(2)
    assert [b.before_tool(_Tool(), {}, _Ctx()) is not None for _ in range(3)] == [False, False, True]
    assert b.before_tool(_Tool(), {}, _Ctx("other")) is None  # a new invocation starts from zero


def test_tool_budget_zero_disables_the_cap():
    b = ToolBudget(0)
    assert all(b.before_tool(_Tool(), {}, _Ctx()) is None for _ in range(100))
    assert not b.exhausted(_Ctx())


def test_tool_budget_removes_tools_from_the_next_model_request():
    b = ToolBudget(1)
    req = LlmRequest()
    req.config = types.GenerateContentConfig(tools=[types.Tool(function_declarations=[])])
    req.contents = []
    b.before_model(_Ctx(), req)  # under budget: untouched
    assert req.config.tools and not req.contents
    b.before_tool(_Tool(), {}, _Ctx())
    b.before_model(_Ctx(), req)
    assert req.config.tools is None
    assert req.contents[-1].parts[0].text == BUDGET_MESSAGE


def test_every_team_agent_is_budgeted():
    for build in (build_ba_agent, build_tech_lead_agent, build_qa_troubleshooter_agent, build_synthesizer_agent):
        agent = build("wpro")
        assert agent.before_tool_callback is not None and agent.before_model_callback is not None


def test_question_survives_the_working_memory_block():
    notes = "\n".join(f"- (status, system, 1d ago) note {i}: " + "x" * 150 for i in range(9))
    block = f"{MEMORY_CONTEXT_HEADER}\n{wrap_source_data(notes, 'agent_memory')}\n\n"
    q = "Create a QA test plan for Bss/CustomOptionCore"
    assert q in question_from_prompt(f"[project_id: wpro]\n{block}{q}")
    assert "note 3" not in question_from_prompt(f"[project_id: wpro]\n{block}{q}")
    assert question_from_prompt(f"[project_id: wpro]\n{block}restored\n\nCurrent question: {q}") == q
    assert question_from_prompt("") == ""
