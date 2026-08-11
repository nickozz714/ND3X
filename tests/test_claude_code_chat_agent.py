"""Tests for the Claude Code chat agent (option A): runs a chat turn as an
autonomous agent with ND3X tools via the gateway, and the router helper that
detects when the planner slot is claude_code."""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# Full model registry so Skill's relationship strings (SkillTool, …) resolve.
for _m in (
    "authenticate", "audit", "assistant", "tool", "assistant_tool", "mcp_server",
    "assistant_output_chunk", "system_cognition", "log_entry", "application_settings",
    "skill", "skill_file", "assistant_skill", "skill_tool", "assistant_thread",
    "shell_script", "token_usage", "text_document", "provider", "fabric_data_agent",
    "transfer", "meeting_profile", "slash_command", "secret", "board", "workflow",
):
    __import__(f"models.{_m}")

import models.provider as pv
import models.skill as sk
import services.assistants.claude_code_chat_agent as cca
from db.database import Base
from services.providers.base import ChatResult
from services.assistants.claude_code_chat_agent import ClaudeCodeChatAgent


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    s = sessionmaker(bind=engine)()
    try:
        yield s
    finally:
        s.close()


def _add_skill(db, name, instructions):
    from datetime import datetime
    row = sk.Skill(name=name, description=f"{name} desc", instructions=instructions,
                   created_at=datetime.utcnow(), updated_at=datetime.utcnow())
    db.add(row); db.commit()
    return row


def _add_cc(db, config=None):
    p = pv.Provider(name="CC", provider_type="claude_code", enabled=True,
                    config_json=__import__("json").dumps(config) if config else None)
    db.add(p); db.commit()
    return p


def test_available(db):
    assert ClaudeCodeChatAgent(db).available() is False
    _add_cc(db)
    assert ClaudeCodeChatAgent(db).available() is True


def test_run_is_agentic_with_gateway(monkeypatch, db):
    _add_cc(db)
    capture: dict = {}

    async def fake_chat(self, user_input, **kwargs):
        capture["agentic"] = self._agentic
        capture["extra_args"] = list(self._extra_args)
        capture["instructions"] = kwargs.get("instructions")
        return ChatResult(text="Hier is je antwoord.", provider="claude_code", model="opus")

    import services.providers.claude_code_provider as ccp
    monkeypatch.setattr(ccp.ClaudeCodeChatProvider, "chat", fake_chat)
    monkeypatch.setattr(ClaudeCodeChatAgent, "write_gateway_config",
                        staticmethod(lambda *a, **k: "/tmp/fake-chat-mcp.json"))
    monkeypatch.setattr(cca.os, "unlink", lambda p: None)

    answer = asyncio.run(ClaudeCodeChatAgent(db).run(user_input="lijst mijn Fabric workspaces"))
    assert answer == "Hier is je antwoord."
    # Full agent, with the ND3X gateway attached and the agent instruction.
    assert capture["agentic"] is True
    assert "--mcp-config" in capture["extra_args"]
    assert "/tmp/fake-chat-mcp.json" in capture["extra_args"]
    assert "mcp__nd3x" in capture["instructions"]


def test_run_surfaces_all_domain_skill_guidance(monkeypatch, db):
    # Route 3 (deferred tools): every enabled domain skill's tools are reachable
    # via tool search, so ALL of their how-to guidance is surfaced — not just a
    # pre-selected subset. skill_names no longer gates which guidance appears.
    _add_cc(db)
    _add_skill(db, "fabric_query", "Always call fabric_list_workspaces before answering.")
    _add_skill(db, "serietracker", "Resolve a title with st_search before st_add_show.")
    capture: dict = {}

    async def fake_chat(self, user_input, **kwargs):
        capture["instructions"] = kwargs.get("instructions")
        return ChatResult(text="ok", provider="claude_code", model="opus")

    import services.providers.claude_code_provider as ccp
    monkeypatch.setattr(ccp.ClaudeCodeChatProvider, "chat", fake_chat)
    monkeypatch.setattr(ClaudeCodeChatAgent, "write_gateway_config", staticmethod(lambda *a, **k: None))

    # No skill_names passed: both enabled domain skills' guidance still shows.
    asyncio.run(ClaudeCodeChatAgent(db).run(user_input="q"))
    instr = capture["instructions"]
    assert "fabric_query" in instr and "fabric_list_workspaces" in instr
    assert "serietracker" in instr and "st_search" in instr


def test_gateway_config_is_not_skill_scoped(monkeypatch, db):
    # Route 3: the CLI gateway exposes ALL enabled tools; the chat agent must NOT
    # pass a skill scope (that would filter skill-linked tools back out and force
    # the ToolSearch-thrash / subagent detour this change removes).
    _add_cc(db)
    _add_skill(db, "serietracker", "Guidance.")
    seen: dict = {}

    def fake_write(prefix="nd3x-mcp-", skill_names=None, playground_id=None):
        seen["called"] = True
        seen["skill_names"] = skill_names
        return None

    async def fake_chat(self, user_input, **kwargs):
        return ChatResult(text="ok", provider="claude_code", model="opus")

    import services.providers.claude_code_provider as ccp
    monkeypatch.setattr(ccp.ClaudeCodeChatProvider, "chat", fake_chat)
    monkeypatch.setattr(ClaudeCodeChatAgent, "write_gateway_config", staticmethod(fake_write))

    # A skill is passed, but the gateway is still built unscoped (expose all).
    asyncio.run(ClaudeCodeChatAgent(db).run(user_input="q", skill_names=["serietracker"]))
    assert seen.get("called") is True
    assert not seen.get("skill_names")  # None/empty → expose everything (deferred)


def test_run_stream_events_separates_thinking_from_answer(monkeypatch, db):
    _add_cc(db)

    async def fake_events(self, user_input, **kwargs):
        yield {"kind": "thinking", "text": "Ik zoek het even op"}
        yield {"kind": "tool", "name": "board__list", "input": {}}
        yield {"kind": "answer", "text": "Je hebt 4 items."}

    import services.providers.claude_code_provider as ccp
    monkeypatch.setattr(ccp.ClaudeCodeChatProvider, "chat_stream_events", fake_events)
    monkeypatch.setattr(ClaudeCodeChatAgent, "write_gateway_config", staticmethod(lambda *a, **k: None))

    async def collect():
        return [ev async for ev in ClaudeCodeChatAgent(db).run_stream_events(user_input="q")]

    events = asyncio.run(collect())
    kinds = [e["kind"] for e in events]
    assert kinds == ["thinking", "tool", "answer"]
    assert next(e for e in events if e["kind"] == "answer")["text"] == "Je hebt 4 items."


def test_run_without_provider_raises(db):
    with pytest.raises(RuntimeError, match="No enabled Claude Code provider"):
        asyncio.run(ClaudeCodeChatAgent(db).run(user_input="x"))


def test_final_plan_wrapper_is_schema_valid():
    # The pipeline wraps the agent's answer as a final plan; it must satisfy the
    # planner schema in full (all fields required) or plan validation loops into
    # plan_validation_failed. This mirrors the dict built in pipeline_runner.
    import json
    from services.assistants.plan_validator import validate_plan

    schema = json.load(open(
        "src/services/assistants/runtime/system_specs/planner.schema.json"))
    plan = {
        "action": "final",
        "reason": "Answered by the Claude Code agent.",
        "say": "",
        "tool_calls": [],
        "response_mode": "synthesize_answer",
        "search_keywords": [],
        "final_answer": "Het antwoord van de agent.",
        "downstream_handoff": None,
    }
    assert validate_plan(plan, schema) == []


def test_router_chat_provider_type():
    from services.providers.llm_router import LLMRouter

    class _P:
        provider_type = "claude_code"

    # Resolver returns (provider, eff_model) like the real one.
    r = LLMRouter(None, resolve_chat_provider=lambda model, role: (_P(), "opus"))
    assert r.chat_provider_type(None, "chat.planner") == "claude_code"
    # None resolution → OpenAI base path.
    r2 = LLMRouter(None, resolve_chat_provider=lambda model, role: None)
    assert r2.chat_provider_type(None, "chat.planner") is None


def test_to_prompt_fences_history_and_marks_current_turn():
    """Multi-turn: earlier turns are fenced as already-handled context and only
    the last user message is the current request (so the agent won't re-run past
    actions). Single turn / plain string pass through unchanged."""
    out = ClaudeCodeChatAgent._to_prompt([
        {"role": "user", "content": "zet de woonkamer lampen uit"},
        {"role": "assistant", "content": "Done ✅"},
        {"role": "user", "content": "zet het tv-volume 2 omhoog"},
    ])
    assert "## Current request" in out
    assert "ALREADY" in out  # history fenced as handled
    assert out.rstrip().endswith("zet het tv-volume 2 omhoog")
    # the past instruction is present as context but AFTER the fence header, not
    # as the standalone task
    assert out.index("woonkamer lampen uit") < out.index("## Current request")
    # single user turn → no fencing; plain string → verbatim
    assert ClaudeCodeChatAgent._to_prompt([{"role": "user", "content": "hoi"}]) == "hoi"
    assert ClaudeCodeChatAgent._to_prompt("plain") == "plain"


def test_run_stream_events_forwards_resume_session_id(monkeypatch, db):
    _add_cc(db)
    captured: dict = {}

    async def fake_stream(self, user_input, **kwargs):
        captured["resume"] = kwargs.get("resume_session_id")
        captured["prompt"] = user_input
        yield {"kind": "session", "id": "sess-out"}
        yield {"kind": "answer", "text": "ok"}

    import services.providers.claude_code_provider as ccp
    monkeypatch.setattr(ccp.ClaudeCodeChatProvider, "chat_stream_events", fake_stream)
    monkeypatch.setattr(ClaudeCodeChatAgent, "write_gateway_config",
                        staticmethod(lambda *a, **k: "/tmp/fake-chat-mcp.json"))
    monkeypatch.setattr(cca.os, "unlink", lambda p: None)

    async def go():
        return [ev async for ev in ClaudeCodeChatAgent(db).run_stream_events(
            user_input="zet volume +2", resume_session_id="sess-9")]

    evs = asyncio.run(go())
    assert captured["resume"] == "sess-9"
    assert captured["prompt"] == "zet volume +2"  # only the new turn on resume
    assert any(e.get("kind") == "session" and e.get("id") == "sess-out" for e in evs)
    assert any(e.get("kind") == "answer" for e in evs)


def test_chat_agent_turn_budget_supports_many_hop_skills(db):
    """A skill run can burn dozens-to-hundreds of tool hops (each = a CLI turn);
    the default budget must not clip it at 40, and config still overrides."""
    _add_cc(db)
    provider = ClaudeCodeChatAgent(db)._build_provider("opus", None)
    assert provider._max_turns >= 250
    assert provider._timeout >= 7200  # agentic default: hours, not 10 min

    db.query(pv.Provider).delete(); db.commit()
    _add_cc(db, config={"chat_max_turns": 12, "timeout": 300})
    provider2 = ClaudeCodeChatAgent(db)._build_provider("opus", None)
    assert provider2._max_turns == 12 and provider2._timeout == 300
