"""Google ADK Multi-Agent Team (Group B: Agents 7, 8, 9, 10)."""

from qa_agent.team.orchestrator import (
    build_coordinator_agent,
    build_parallel_research_pipeline,
    classify_query_complexity,
)
from qa_agent.team.specialists import (
    build_ba_agent,
    build_qa_troubleshooter_agent,
    build_synthesizer_agent,
    build_tech_lead_agent,
)

__all__ = [
    "build_ba_agent",
    "build_tech_lead_agent",
    "build_qa_troubleshooter_agent",
    "build_synthesizer_agent",
    "build_parallel_research_pipeline",
    "build_coordinator_agent",
    "classify_query_complexity",
]
