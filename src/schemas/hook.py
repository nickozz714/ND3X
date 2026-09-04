from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field

from models.hook import HOOK_EVENTS, HOOK_KINDS, HOOK_ON_ERROR


class HookBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = None
    event: str = Field(..., description=f"one of {HOOK_EVENTS}")
    kind: str = Field("command", description=f"one of {HOOK_KINDS}")
    command: Optional[str] = None
    url: Optional[str] = None
    headers: Optional[Dict[str, str]] = None
    timeout_seconds: int = Field(10, ge=1, le=300)
    on_error: str = Field("ignore", description=f"one of {HOOK_ON_ERROR}")
    is_enabled: bool = True
    position: int = 100


class HookCreate(HookBase):
    pass


class HookUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = None
    event: Optional[str] = None
    kind: Optional[str] = None
    command: Optional[str] = None
    url: Optional[str] = None
    headers: Optional[Dict[str, str]] = None
    timeout_seconds: Optional[int] = Field(None, ge=1, le=300)
    on_error: Optional[str] = None
    is_enabled: Optional[bool] = None
    position: Optional[int] = None


class HookRead(HookBase):
    id: int
    org_id: Optional[int] = None
    project_id: Optional[str] = None
    last_run_at: Optional[datetime] = None
    last_status: Optional[str] = None
    last_error: Optional[str] = None
    last_duration_ms: Optional[int] = None
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class HookTestRequest(BaseModel):
    """Fire one hook with a sample payload so the operator can see what it
    returns before trusting it in a live turn."""
    prompt: str = "Dit is een testbericht vanuit ND3X."
    thread_id: Optional[str] = None


class HookTestResult(BaseModel):
    ok: bool
    status: str                    # ok | error | timeout
    duration_ms: int
    # What the hook wrote back (the text that WOULD be injected). Empty is valid.
    output: str = ""
    error: Optional[str] = None
    # The exact payload the hook was handed — makes debugging a script trivial.
    sent_payload: Dict[str, Any] = Field(default_factory=dict)


VALID_EVENTS = HOOK_EVENTS
VALID_KINDS = HOOK_KINDS
VALID_ON_ERROR = HOOK_ON_ERROR
