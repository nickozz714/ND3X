"""Regressie (multi-tenant E2E): GET /api/workflows/{id} was niet tenant-gescoped —
een gestempelde workflow van een andere org/project was leesbaar by-id. _wf_visible
spiegelt nu de lijst-zichtbaarheid: cross-project/cross-org → onzichtbaar (404)."""
from __future__ import annotations

from types import SimpleNamespace

for _m in (
    "authenticate", "audit", "assistant", "tool", "assistant_tool", "mcp_server",
    "assistant_output_chunk", "system_cognition", "log_entry", "application_settings",
    "skill", "skill_file", "assistant_skill", "skill_tool", "assistant_thread",
    "shell_script", "token_usage", "text_document", "provider", "fabric_data_agent",
    "transfer", "meeting_profile", "slash_command", "secret", "workflow", "board",
    "playground",
):
    __import__(f"models.{_m}")

from routers.workflow_router import _wf_visible


def _ctx(org, proj):
    return SimpleNamespace(org_id=org, project_id=proj)


def _wf(org, proj):
    return SimpleNamespace(org_id=org, project_id=proj)


def test_cross_org_workflow_hidden():
    assert _wf_visible(_ctx(1, "projA"), _wf(2, "projB")) is False


def test_cross_project_same_org_hidden():
    assert _wf_visible(_ctx(1, "projA"), _wf(1, "projB")) is False


def test_same_tenant_visible():
    assert _wf_visible(_ctx(1, "projA"), _wf(1, "projA")) is True


def test_legacy_null_only_visible_without_active_project():
    # Met actief project is een NULL-project (legacy) workflow niet zichtbaar.
    assert _wf_visible(_ctx(1, "projA"), _wf(None, None)) is False
    # Zonder actief project (org-gedeelde weergave) wel.
    assert _wf_visible(_ctx(1, None), _wf(None, None)) is True


def test_null_org_is_shared_when_project_matches():
    assert _wf_visible(_ctx(1, "projA"), _wf(None, "projA")) is True
