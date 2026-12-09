from __future__ import annotations

"""Data model of stage 1 (Context) of the agentic test-generation pipeline: the context brief written as `requirements.json`.

The shape follows the plan (~/Desktop/agentic-testgen-plan.md, stage 1) and the hand-run diagnosis files: requirements with
code citations, what each page should contain and do, candidate URLs and the "not UI-testable" list. Everything an AI wrote is
re-checked by code (`context_checks.py`); the result of those checks is kept in `validation`.
"""

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

RequirementStatus = Literal["cited", "unclear"]
RequirementSource = Literal["task", "code", "change"]


class PageShould(BaseModel):
    model_config = ConfigDict(extra="ignore")

    contain: List[str] = Field(default_factory=list)  # text / elements the page must show
    do: List[str] = Field(default_factory=list)  # behaviour the page must have

    @field_validator("contain", "do", mode="before")
    @classmethod
    def _listify(cls, v: Any) -> List[str]:
        if v is None:
            return []
        if isinstance(v, str):
            return [v]
        return [str(x) for x in v if str(x).strip()]


class Requirement(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    text: str
    source: RequirementSource = "task"
    task_quote: Optional[str] = None  # the words of the task this requirement comes from (task mode)
    status: RequirementStatus = "cited"
    code: List[str] = Field(default_factory=list)  # citations `path:a-b@commit10`
    page_should: PageShould = Field(default_factory=PageShould)
    pages: List[str] = Field(default_factory=list)  # candidate URL paths for this requirement
    unclear_reason: Optional[str] = None
    # change mode only
    changed: Optional[Dict[str, Any]] = None  # file, symbol, kind, lines, diff excerpt
    trace: List[str] = Field(default_factory=list)  # how a page was reached from the change (graph path)

    @field_validator("code", "pages", mode="before")
    @classmethod
    def _listify(cls, v: Any) -> List[str]:
        if v is None:
            return []
        if isinstance(v, str):
            return [v]
        return [str(x).strip().strip("[]") for x in v if str(x).strip()]


class NotUiTestable(BaseModel):
    model_config = ConfigDict(extra="ignore")

    item: str
    reason: str
    code: List[str] = Field(default_factory=list)


class ResearcherOutput(BaseModel):
    """What the task-mode researcher must return (before code checks)."""

    model_config = ConfigDict(extra="ignore")

    requirements: List[Requirement]
    candidate_urls: List[str] = Field(default_factory=list)
    not_ui_testable: List[NotUiTestable] = Field(default_factory=list)


class ContextBrief(BaseModel):
    """`requirements.json`."""

    model_config = ConfigDict(extra="allow")

    run_id: str
    project: str
    mode: Literal["task", "change"]
    task: Optional[str] = None
    url: Optional[str] = None
    change: Optional[Dict[str, Any]] = None  # from / to commits, PR title and body, files changed
    kb: Dict[str, Any]
    stage: Dict[str, Any]
    requirements: List[Requirement]
    candidate_urls: List[str] = Field(default_factory=list)
    not_ui_testable: List[NotUiTestable] = Field(default_factory=list)
    done_when: Dict[str, Any] = Field(default_factory=dict)
    validation: Dict[str, Any] = Field(default_factory=dict)
    kb_calls: List[Dict[str, Any]] = Field(default_factory=list)
