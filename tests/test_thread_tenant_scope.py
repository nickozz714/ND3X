"""Regressie (multi-tenant E2E-vondst): by-id thread-endpoints waren niet tenant-
gescoped — Org A kon een Org B-thread lezen/muteren/verwijderen. assert_thread_visible
dwingt nu de actieve tenant-scope af (spiegelt list_threads): een cross-project/
cross-org id → 404."""
from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException

for _m in (
    "authenticate", "audit", "assistant", "tool", "assistant_tool", "mcp_server",
    "assistant_output_chunk", "system_cognition", "log_entry", "application_settings",
    "skill", "skill_file", "assistant_skill", "skill_tool", "assistant_thread",
    "shell_script", "token_usage", "text_document", "provider", "fabric_data_agent",
    "transfer", "meeting_profile", "slash_command", "secret", "workflow", "board",
):
    __import__(f"models.{_m}")

from services.assistant_thread_service import AssistantThreadService


class _FakeRepo:
    def __init__(self, item):
        self._item = item

    async def get_thread(self, thread_id):
        return self._item


def _svc(item):
    svc = AssistantThreadService()
    svc.repository = _FakeRepo(item)
    return svc


ORG_B_THREAD = {"id": "t", "org_id": 2, "project_id": "projB"}


def test_cross_org_thread_is_hidden():
    svc = _svc(ORG_B_THREAD)
    with pytest.raises(HTTPException) as e:
        asyncio.run(svc.assert_thread_visible("t", org_id=1, project_id="projA"))
    assert e.value.status_code == 404


def test_cross_project_same_org_is_hidden():
    svc = _svc(ORG_B_THREAD)
    with pytest.raises(HTTPException) as e:
        asyncio.run(svc.assert_thread_visible("t", org_id=2, project_id="projA"))
    assert e.value.status_code == 404


def test_same_tenant_is_visible():
    svc = _svc(ORG_B_THREAD)
    item = asyncio.run(svc.assert_thread_visible("t", org_id=2, project_id="projB"))
    assert item["id"] == "t"


def test_missing_thread_is_404():
    svc = _svc(None)
    with pytest.raises(HTTPException) as e:
        asyncio.run(svc.assert_thread_visible("nope", org_id=2, project_id="projB"))
    assert e.value.status_code == 404


def test_legacy_null_project_only_visible_without_active_project():
    legacy = {"id": "t", "org_id": None, "project_id": None}
    # Met een actief project is een NULL-project (legacy) thread niet zichtbaar.
    with pytest.raises(HTTPException):
        asyncio.run(_svc(legacy).assert_thread_visible("t", org_id=1, project_id="projA"))
    # Zonder actief project (org-gedeelde weergave) wel.
    item = asyncio.run(_svc(legacy).assert_thread_visible("t", org_id=1, project_id=None))
    assert item["id"] == "t"
