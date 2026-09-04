"""Hooks — the pluggable replacement for the removed System Cognition.

Covers the two things that actually matter operationally: a hook's output really
reaches the turn, and a broken hook never takes the chat down with it.
"""
from __future__ import annotations

import asyncio
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models.hook as hm
from db.database import Base
from models.hook import Hook
from schemas.hook import HookCreate, HookUpdate
from services.hooks.hook_service import HookAborted, HookService


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:")
    hm.Hook.__table__.create(bind=engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def _cmd_hook(db, command, *, event="UserPromptSubmit", on_error="ignore",
              timeout=10, position=100, enabled=True, name="h"):
    h = Hook(name=name, event=event, kind="command", command=command,
             on_error=on_error, timeout_seconds=timeout, position=position,
             is_enabled=enabled)
    db.add(h); db.commit(); db.refresh(h)
    return h


# ── the happy path: a hook's text reaches the turn ──────────────────────────

def test_command_hook_output_is_returned(db):
    _cmd_hook(db, "echo 'Nick werkt aan ND3X'")
    out = asyncio.run(HookService(db).run_user_prompt_submit({"prompt": "hi"}))
    assert out == "Nick werkt aan ND3X"


def test_hook_receives_the_payload_on_stdin(db):
    # The contract: the event + prompt arrive as JSON on stdin. Echo it back so
    # we can assert on exactly what a hook script would see.
    _cmd_hook(db, "cat")
    out = asyncio.run(HookService(db).run_user_prompt_submit(
        {"prompt": "wat is de deploy?", "thread_id": "t1", "project_id": "p1"}))
    sent = json.loads(out)
    assert sent["event"] == "UserPromptSubmit"
    assert sent["prompt"] == "wat is de deploy?"
    assert sent["thread_id"] == "t1" and sent["project_id"] == "p1"


def test_json_response_context_key_is_unwrapped(db):
    """A hook that curls a JSON endpoint (like the Nectar recall hook) prints
    JSON; we take its `context` rather than injecting the raw envelope."""
    _cmd_hook(db, """echo '{"context": "uit het geheugen", "extra": 1}'""")
    out = asyncio.run(HookService(db).run_user_prompt_submit({"prompt": "hi"}))
    assert out == "uit het geheugen"


def test_multiple_hooks_run_in_position_order_and_concatenate(db):
    _cmd_hook(db, "echo tweede", position=20, name="b")
    _cmd_hook(db, "echo eerste", position=10, name="a")
    out = asyncio.run(HookService(db).run_user_prompt_submit({"prompt": "hi"}))
    assert out == "eerste\n\ntweede"


def test_disabled_and_other_event_hooks_do_not_fire(db):
    _cmd_hook(db, "echo uit", enabled=False, name="off")
    _cmd_hook(db, "echo turnend", event="TurnEnd", name="te")
    _cmd_hook(db, "echo aan", name="on")
    out = asyncio.run(HookService(db).run_user_prompt_submit({"prompt": "hi"}))
    assert out == "aan"


# ── failure handling: a broken backend must not break the chat ──────────────

def test_failing_hook_is_skipped_by_default(db):
    _cmd_hook(db, "exit 3", name="stuk")
    _cmd_hook(db, "echo overleeft", position=200, name="ok")
    out = asyncio.run(HookService(db).run_user_prompt_submit({"prompt": "hi"}))
    assert out == "overleeft"


def test_failing_hook_records_its_error(db):
    h = _cmd_hook(db, "echo kapot >&2; exit 1", name="stuk")
    asyncio.run(HookService(db).run_user_prompt_submit({"prompt": "hi"}))
    db.refresh(h)
    assert h.last_status == "error"
    assert "kapot" in (h.last_error or "")


def test_required_hook_aborts_the_turn(db):
    """on_error="fail" is the ONE way a hook may stop a turn — for context the
    operator declared non-optional."""
    _cmd_hook(db, "exit 1", on_error="fail", name="verplicht")
    with pytest.raises(HookAborted):
        asyncio.run(HookService(db).run_user_prompt_submit({"prompt": "hi"}))


def test_timeout_is_bounded_and_reported(db):
    h = _cmd_hook(db, "sleep 5", timeout=1, name="traag")
    out = asyncio.run(HookService(db).run_user_prompt_submit({"prompt": "hi"}))
    assert out == ""                      # turn continues without the context
    db.refresh(h)
    assert h.last_status == "timeout"


def test_no_hooks_configured_is_empty_not_an_error(db):
    assert asyncio.run(HookService(db).run_user_prompt_submit({"prompt": "hi"})) == ""


def test_oversized_output_is_truncated(db):
    """A runaway backend must not be able to blow up the prompt (or the bill)."""
    from services.hooks.hook_runner import MAX_OUTPUT_CHARS
    _cmd_hook(db, f"python3 -c \"print('x' * {MAX_OUTPUT_CHARS + 5000})\"")
    out = asyncio.run(HookService(db).run_user_prompt_submit({"prompt": "hi"}))
    assert len(out) < MAX_OUTPUT_CHARS + 200
    assert "afgekapt" in out


# ── TurnEnd ─────────────────────────────────────────────────────────────────

def test_turn_end_hook_receives_question_and_answer(db, tmp_path):
    sink = tmp_path / "out.json"
    _cmd_hook(db, f"cat > {sink}", event="TurnEnd", name="schrijver")
    asyncio.run(HookService(db).run_turn_end(
        {"question": "hoe deploy ik?", "answer": "flux update", "thread_id": "t9"}))
    sent = json.loads(sink.read_text())
    assert sent["event"] == "TurnEnd"
    assert sent["question"] == "hoe deploy ik?" and sent["answer"] == "flux update"


def test_turn_end_failure_is_swallowed(db):
    """The user already has their answer; a failed write-back is not their problem."""
    _cmd_hook(db, "exit 9", event="TurnEnd", name="stuk")
    asyncio.run(HookService(db).run_turn_end({"question": "q", "answer": "a"}))  # no raise


# ── CRUD validation ─────────────────────────────────────────────────────────

def test_create_rejects_unknown_event(db):
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        HookService(db).create(HookCreate(name="x", event="Nope", kind="command", command="echo"))


def test_create_rejects_command_hook_without_command(db):
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        HookService(db).create(HookCreate(name="x", event="TurnEnd", kind="command"))


def test_create_rejects_http_hook_without_url(db):
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        HookService(db).create(HookCreate(name="x", event="TurnEnd", kind="http"))


def test_project_scoping_is_inclusive(db):
    """A project sees its own hooks PLUS the org-wide ones."""
    db.add(Hook(name="org-wide", event="UserPromptSubmit", kind="command",
                command="echo org", org_id=1, project_id=None))
    db.add(Hook(name="proj", event="UserPromptSubmit", kind="command",
                command="echo proj", org_id=1, project_id="p1"))
    db.add(Hook(name="ander", event="UserPromptSubmit", kind="command",
                command="echo ander", org_id=1, project_id="p2"))
    db.commit()
    names = {h.name for h in HookService(db, org_id=1, project_id="p1").list()}
    assert names == {"org-wide", "proj"}


# ── end-to-end: the hook's text must actually reach the model's prompt ──────
# The unit tests above prove the runner returns text. These prove the two prompt
# paths (orchestrator loop and CLI-agent path) actually render it — the whole
# feature is worthless if the context stops at the payload.

def test_hook_context_is_rendered_into_the_planner_prompt():
    from services.assistants.prompt_builder import PromptBuilder

    from services.assistants.runtime_config import AssistantConfig

    builder = PromptBuilder()
    prompt = builder.build_planner_prompt(
        assistant=AssistantConfig(id=1, name="planner", instruction="Base."),
        question="wat weet je van mij?",
        payload={"_hook_context": "NECTAR-GEHEUGEN: Nick deployt via flux update."},
    )
    assert "NECTAR-GEHEUGEN: Nick deployt via flux update." in prompt
    # And it is labelled, not smuggled in as if the user said it.
    assert "External context" in prompt


def test_hook_context_is_not_dumped_twice_into_the_payload_block():
    """It is rendered as its own block, so it must be filtered out of the raw
    payload dump — otherwise every turn pays for the same tokens twice."""
    from services.assistants.prompt_builder import PromptBuilder

    from services.assistants.runtime_config import AssistantConfig

    prompt = PromptBuilder().build_planner_prompt(
        assistant=AssistantConfig(id=1, name="planner", instruction="Base."),
        question="hi",
        payload={"_hook_context": "UNIEKE-MARKER-42", "_hook_context_injected": True},
    )
    assert prompt.count("UNIEKE-MARKER-42") == 1
