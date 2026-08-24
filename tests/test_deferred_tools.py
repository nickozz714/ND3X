"""Deferred tools (PLANNER_DEFERRED_TOOLS) — Claude Code CLI-gedrag in de planner.

De agent ziet ALLE enabled tools als compacte index (naam+beschrijving per
MCP-server), laadt volledige schema's on demand via action='load_tools', en
skills zijn guidance in plaats van poortwachter (de guard krijgt de volledige
catalogus als extra allowlist).
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from services.assistants.plan_validator import validate_plan
from services.assistants.prompt_builder import PromptBuilder
from services.assistants.runtime_config import AssistantConfig
from services.assistants.tool_guard import AssistantToolGuard


def _tool(tool_id: int, name: str):
    return SimpleNamespace(
        id=tool_id,
        name=name,
        description=f"{name} description",
        argument={"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]},
        tool_instructions="",
        is_enabled=True,
    )


def _skill(name: str, *, is_system: bool = False, tools=None):
    return SimpleNamespace(
        name=name,
        description=f"{name} desc",
        instructions=f"{name} instructions",
        is_enabled=True,
        is_system=is_system,
        is_runtime=False,
        tools=tools or [],
        skill_files=None,
    )


# ----------------------------------------------------------------------
# plan_validator: action='load_tools'
# ----------------------------------------------------------------------
def test_load_tools_requires_ids():
    plan = {"action": "load_tools", "reason": "r", "load_tool_ids": []}
    assert validate_plan(plan, None)


def test_load_tools_with_ids_passes_semantic_check():
    plan = {"action": "load_tools", "reason": "r", "load_tool_ids": [7, 12]}
    assert validate_plan(plan, None) == []


def test_load_tools_booleans_do_not_count_as_ids():
    plan = {"action": "load_tools", "reason": "r", "load_tool_ids": [True]}
    assert validate_plan(plan, None)


# ----------------------------------------------------------------------
# tool_guard: extra allowlist (de volledige catalogus in deferred mode)
# ----------------------------------------------------------------------
def _assistant_with_skill_tool():
    cfg = AssistantConfig(id=1, name="Agent")
    cfg.tools = []
    cfg.skills = [_skill("domain", tools=[_tool(10, "domain__tool")])]
    return cfg


def test_guard_blocks_unselected_skill_tool_without_extra():
    guard = AssistantToolGuard()
    cfg = _assistant_with_skill_tool()
    with pytest.raises(ValueError):
        guard.assert_tools_allowed(
            cfg,
            [{"tool": "nectar__search", "tool_id": 99}],
            selected_skill_names=[],
        )


def test_guard_allows_catalog_tool_via_extra_allowlist():
    guard = AssistantToolGuard()
    cfg = _assistant_with_skill_tool()
    guard.assert_tools_allowed(
        cfg,
        [{"tool": "nectar__search", "tool_id": 99}],
        selected_skill_names=[],
        extra_allowed_ids={99},
        extra_allowed_names={"nectar__search"},
    )


def test_guard_extra_allowlist_still_rejects_unknown_id():
    guard = AssistantToolGuard()
    cfg = _assistant_with_skill_tool()
    with pytest.raises(ValueError):
        guard.assert_tools_allowed(
            cfg,
            [{"tool": "ghost__tool", "tool_id": 12345}],
            selected_skill_names=[],
            extra_allowed_ids={99},
            extra_allowed_names={"nectar__search"},
        )


# ----------------------------------------------------------------------
# prompt_builder: index-blok + loaded-blok + guidance-formulering
# ----------------------------------------------------------------------
def _index_cache():
    # Prefilled payload-cache zodat de renderer geen DB nodig heeft.
    return [
        {"id": 99, "name": "nectar__search", "description": "Search the org mind",
         "args_brief": "query*", "server": "Nectar"},
        {"id": 100, "name": "nectar__get", "description": "Fetch one memory",
         "args_brief": "uid*", "server": "Nectar"},
        {"id": 10, "name": "domain__tool", "description": "Domain tool",
         "args_brief": "q*", "server": "Builtin"},
    ]


def test_deferred_index_grouped_and_excludes():
    pb = PromptBuilder()
    payload = {"_tool_index_cache": _index_cache()}
    block = pb.render_deferred_tool_index(payload, exclude_ids={10})
    assert "### Nectar" in block
    assert "tool_id=99 nectar__search" in block
    assert "(args: query*)" in block
    assert "domain__tool" not in block  # excluded (al in het manifest)
    assert "NEVER a precondition" in block


def test_deferred_index_skips_loaded_tools():
    pb = PromptBuilder()
    payload = {"_tool_index_cache": _index_cache(), "_loaded_tool_ids": [99]}
    block = pb.render_deferred_tool_index(payload, exclude_ids=set())
    assert "nectar__search" not in block
    assert "nectar__get" in block


def test_planner_prompt_deferred_mode_blocks_and_rules():
    cfg = AssistantConfig(id=None, name="Agent")
    cfg.schema = {}
    cfg.tools = []
    cfg.skills = [_skill("domain", tools=[_tool(10, "domain__tool")])]
    pb = PromptBuilder()
    payload = {
        "_deferred_tools": True,
        "_tool_index_cache": _index_cache(),
        "_needs_skill_selection": True,
    }
    prompt = pb.build_planner_prompt(assistant=cfg, question="q", payload=payload)
    # Index aanwezig; skills als guidance geformuleerd; oude gate-regel weg.
    assert "## Tool index" in prompt
    assert "never a" in prompt.lower() and "permission gate" in prompt
    assert "Do not use tools from inactive or unselected skills." not in prompt
    assert "action='load_tools'" in prompt
    # Cache mag niet in de payload-dump lekken.
    assert "_tool_index_cache" not in prompt


def test_planner_prompt_non_deferred_keeps_old_rules():
    cfg = AssistantConfig(id=None, name="Agent")
    cfg.schema = {}
    cfg.tools = []
    cfg.skills = []
    pb = PromptBuilder()
    prompt = pb.build_planner_prompt(
        assistant=cfg, question="q", payload={"_deferred_tools": False},
    )
    assert "## Tool index" not in prompt
    assert "Do not use tools from inactive or unselected skills." in prompt


def test_loaded_tools_block_uses_payload_cache():
    pb = PromptBuilder()
    payload = {
        "_loaded_tool_ids": [99],
        "_loaded_tools_cache": {"key": "99", "block": "## Loaded tools\n- tool_id=99"},
    }
    assert pb.render_loaded_tools_block(payload) == "## Loaded tools\n- tool_id=99"
