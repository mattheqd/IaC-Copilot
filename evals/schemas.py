"""Pydantic models describing run artifacts.

Used for (a) serializing run logs to ``runs/*.json`` and (b) keeping the eval
output strongly-typed so a future eval harness can consume it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


Status = Literal["pending", "ok", "fail", "skipped"]


class CommandLog(BaseModel):
    """One entry in ``state['command_logs']``."""

    label: str = Field(description="Human-friendly name, e.g. 'terraform plan'.")
    command: str
    cwd: str
    return_code: int
    duration_seconds: float
    stdout_tail: str = Field(default="", description="Last ~2KB of stdout.")
    stderr_tail: str = Field(default="", description="Last ~2KB of stderr.")
    ok: bool


class StageStatus(BaseModel):
    """Coarse status for a logical stage in the LangGraph pipeline."""

    name: str
    status: Status = "pending"
    detail: str = ""


class EvalCheck(BaseModel):
    """A single pass/fail eval result."""

    name: str
    passed: bool
    detail: str = ""


class EvalReport(BaseModel):
    checks: list[EvalCheck] = Field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks) and len(self.checks) > 0

    @property
    def summary(self) -> str:
        passed = sum(1 for c in self.checks if c.passed)
        return f"{passed}/{len(self.checks)} checks passed"


class RunRecord(BaseModel):
    """Top-level run artifact persisted to ``runs/<timestamp>.json``."""

    run_id: str
    started_at: datetime
    finished_at: datetime | None = None
    user_intent: str
    parsed_intent: dict[str, Any] = Field(default_factory=dict)
    retrieved_docs: list[dict[str, Any]] = Field(default_factory=list)
    stages: list[StageStatus] = Field(default_factory=list)
    command_logs: list[CommandLog] = Field(default_factory=list)
    eval_report: EvalReport = Field(default_factory=EvalReport)
    final_summary: str = ""

    model_config = {"arbitrary_types_allowed": True}
