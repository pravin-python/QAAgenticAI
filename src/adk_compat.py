from __future__ import annotations

"""
One place for how agents are composed, so ADK's move from `ParallelAgent` / `SequentialAgent` to `Workflow` touches this file only.

ADK 2.x marks `ParallelAgent` and `SequentialAgent` as deprecated in favour of `Workflow`, and says a Workflow cannot yet be an
LlmAgent sub-agent. So:

  * a pipeline that is a ROOT agent (the framework research pipeline) can run as a `Workflow`: set `ADK_USE_WORKFLOW=true`;
  * a pipeline that is a SUB-agent of the coordinator (the BA / Tech Lead / QA team) must stay a legacy `SequentialAgent`
    until ADK allows otherwise;
  * the deprecation warning of the legacy classes is silenced here, because it is known and handled.

Both compositions give the same session state (`output_key` values) and the same sequence of authors; the tests run the
research pipeline both ways.
"""

import warnings
from typing import Any, List, Optional, Sequence

from google.adk.agents import ParallelAgent, SequentialAgent

from src.config import get_settings


def use_workflow() -> bool:
    try:
        return bool(get_settings().adk_use_workflow)
    except Exception:
        return False


def _legacy(cls: Any, **kwargs: Any) -> Any:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        return cls(**kwargs)


def sequential(name: str, description: str, sub_agents: Sequence[Any]) -> Any:
    return _legacy(SequentialAgent, name=name, description=description, sub_agents=list(sub_agents))


def parallel(name: str, description: str, sub_agents: Sequence[Any]) -> Any:
    return _legacy(ParallelAgent, name=name, description=description, sub_agents=list(sub_agents))


def fan_out_then_chain(name: str, description: str, fanout_name: str, fanout_description: str, fanout: Sequence[Any], then: Sequence[Any],
                       as_workflow: Optional[bool] = None) -> Any:
    """Run `fanout` agents concurrently, wait for all of them, then run `then` agents one after another.
    As a Workflow when asked (root agents only); otherwise the legacy Sequential(Parallel, ...)."""
    as_workflow = use_workflow() if as_workflow is None else as_workflow
    if not as_workflow:
        return sequential(name, description, [parallel(fanout_name, fanout_description, fanout), *then])
    from google.adk.workflow import Workflow

    fan = tuple(fanout)
    edges: List[Any] = [("START", fan), (fan, then[0])]
    for a, b in zip(then, then[1:]):
        edges.append((a, b))
    return Workflow(name=name, description=description, edges=edges)
