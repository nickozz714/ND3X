"""
models/hook.py

Hooks: the pluggable extension points where ND3X hands a turn to something
OUTSIDE itself and (optionally) takes context back. This is what replaced the
built-in System Cognition — long-term memory is no longer embedded in ND3X, it
is whatever you hang on these hooks (HiveMind/Nectar, a vector store, a wiki, a
shell script).

Two events exist today:
  - UserPromptSubmit → fires BEFORE the turn is planned. Whatever a hook writes
    back is prepended to the agent's context for that turn. This is the recall
    half: "what does the outside world know that matters here?"
  - TurnEnd          → fires AFTER a turn is answered, fire-and-forget. It hands
    the question + answer to the outside so it can decide what to remember. This
    is the write half; ND3X never waits on it and never stores the result.

A hook is either a `command` (executed with the payload as JSON on stdin, stdout
is the answer) or an `url` (the payload is POSTed as JSON). Org/project scoped
like the other tenant assets — project_id NULL = org-wide.
"""
from __future__ import annotations

from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text
from sqlalchemy.types import JSON
from sqlalchemy.sql import func

from db.database import Base

# When a hook fires.
#  - UserPromptSubmit → context injection; ND3X WAITS for it (bounded by timeout).
#  - TurnEnd          → learning/write-back; fire-and-forget, never blocks a turn.
HOOK_EVENTS = ("UserPromptSubmit", "TurnEnd")

# How a hook is reached.
#  - command → a shell command; payload JSON on stdin, stdout is the reply.
#  - http    → an HTTP POST with the payload as a JSON body.
HOOK_KINDS = ("command", "http")

# What a FAILING UserPromptSubmit hook does to the turn. A memory backend being
# down must not take the chat down, so "ignore" is the default: the turn runs
# without that context. "fail" is for hooks that carry a hard requirement
# (policy, compliance) where answering without them is worse than not answering.
HOOK_ON_ERROR = ("ignore", "fail")


class Hook(Base):
    __tablename__ = "hooks"

    id = Column(Integer, primary_key=True, index=True)
    org_id = Column(Integer, nullable=True, index=True)          # tenant scope
    project_id = Column(String(128), nullable=True, index=True)  # NULL = org-wide

    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    event = Column(String(40), nullable=False, index=True)
    kind = Column(String(20), nullable=False, default="command")

    # kind == "command": the shell command. The payload arrives on stdin as JSON.
    command = Column(Text, nullable=True)
    # kind == "http": endpoint + optional headers (auth tokens live here).
    url = Column(String(1024), nullable=True)
    headers = Column(JSON, nullable=True)

    timeout_seconds = Column(Integer, nullable=False, default=10)
    on_error = Column(String(16), nullable=False, default="ignore")
    is_enabled = Column(Boolean, nullable=False, default=True)
    # Run order within one event; lower first. Ties broken by id.
    position = Column(Integer, nullable=False, default=100)

    # Last-run bookkeeping so the GUI can show a hook is actually working
    # without making the operator dig through logs.
    last_run_at = Column(DateTime(timezone=True), nullable=True)
    last_status = Column(String(20), nullable=True)   # ok | error | timeout
    last_error = Column(Text, nullable=True)
    last_duration_ms = Column(Integer, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
