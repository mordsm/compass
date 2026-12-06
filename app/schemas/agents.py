from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


AgentId = Literal[
    "rules_engine",
    "self_manage",
    "assessment",
    "mail_manager",
    "economic_manager",
    "task_commander",
    "administrative",
    "self_trainer",
    "accountability_coach",
    "health_tracking",
]


OperationType = Literal["read", "create", "update", "delete", "execute", "write", "admin", "external"]


class InvokeAgentRequest(BaseModel):
    agent_id: AgentId
    task: str
    user_id: str = "moshe"
    context: dict[str, Any] = Field(default_factory=dict)
    expected_output: str | None = None
    require_approval: bool = False
    risk_level: str = "medium"
    operation_type: OperationType | None = None
    action: str | None = None
    caller_channel: str | None = None
