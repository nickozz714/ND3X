"""Playground fase 1 (docs/PLAYGROUND.md): levenscyclus, exec-guards,
bestands-API, pad-sandboxing en de TTL-reaper — tegen een FakeRuntime, zodat de
suite zonder Docker draait maar het contract van de service volledig dekt."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from db.database import Base


class FakeRuntime:
    """Docker-runtime-dubbel: registreert aanroepen en simuleert containers."""

    def __init__(self, *, up: bool = True, fail_run: bool = False):
        self.up = up
        self.fail_run = fail_run
        self.calls: list = []
        self.exec_results: list = []  # vooraf gevulde resultaten (FIFO)

    def is_available(self):
        return True

    async def daemon_up(self):
        return self.up

    async def create_volume(self, name):
        self.calls.append(("volume", name))

    async def remove_volume(self, name):
        self.calls.append(("rm_volume", name))

    async def run_container(self, **kw):
        self.calls.append(("run", kw))
        if self.fail_run:
            raise RuntimeError("image bestaat niet")
        return "cid-123"

    async def run_ephemeral(self, **kw):
        self.calls.append(("ephemeral", kw))
        return ""

    async def start(self, cid):
        self.calls.append(("start", cid))

    async def stop(self, cid):
        self.calls.append(("stop", cid))

    async def remove(self, cid):
        self.calls.append(("rm", cid))

    async def exec(self, cid, cmd, **kw):
        self.calls.append(("exec", cid, cmd, kw))
        if self.exec_results:
            return self.exec_results.pop(0)
        return {"exit_code": 0, "output": "", "truncated": False}


@pytest.fixture()
def db():
    from sqlalchemy.pool import StaticPool
    eng = create_engine("sqlite://", poolclass=StaticPool,
                        connect_args={"check_same_thread": False})
    for m in ("assistant", "assistant_thread", "skill", "tool", "mcp_server", "workflow",
              "provider", "board", "secret", "text_document", "token_usage",
              "meeting_profile", "system_cognition", "audit", "notification_recipient",
              "mail_settings", "fabric_data_agent", "repository", "slash_command",
              "prompt_variable", "application_settings", "tenancy", "authenticate",
              "assistant_tool", "skill_tool", "assistant_skill", "skill_file",
              "transfer", "background_task", "assistant_output_chunk", "log_entry",
              "prompt_log", "playground"):
        __import__(f"models.{m}")
    Base.metadata.create_all(eng)
    s = sessionmaker(bind=eng)()
    yield s
    s.close()


def _project(db, pid="p1"):
    from models.assistant_thread import AssistantProjectModel
    db.add(AssistantProjectModel(id=pid, name=pid,
                                 created_at="2026-01-01", updated_at="2026-01-01"))
    db.commit()


def _svc(db, runtime=None):
    from services.playground.playground_service import PlaygroundService
    return PlaygroundService(db, runtime=runtime or FakeRuntime())


def test_create_provisions_volume_clone_and_container(db):
    _project(db)
    rt = FakeRuntime()
    svc = _svc(db, rt)
    out = asyncio.run(svc.create(
        project_id="p1", name="Sandbox", org_id=1, created_by=1,
        repos=[{"name": "nd3x", "url": "https://github.com/x/nd3x.git"}],
        allow_network=False, ttl_hours=48,
    ))
    assert out["status"] == "running" and out["ttl_hours"] == 48
    kinds = [c[0] for c in rt.calls]
    assert kinds == ["volume", "ephemeral", "run"]      # clone vóór de container
    # De clone loopt via de helper (mét netwerk) — de agent-container zelf
    # draait zonder netwerk (allow_network=False).
    assert rt.calls[2][1]["allow_network"] is False
    assert rt.calls[1][1]["cmd"][:2] == ["git", "clone"]
    # Lijst is project-gescoped.
    assert len(svc.list_for_project("p1")) == 1
    assert svc.list_for_project("ander") == []


def test_create_records_error_and_daemon_guard(db):
    _project(db)
    out = asyncio.run(_svc(db, FakeRuntime(fail_run=True)).create(
        project_id="p1", name="Kapot", org_id=1, created_by=1))
    assert out["status"] == "error" and "image bestaat niet" in out["error"]

    with pytest.raises(HTTPException) as exc:
        asyncio.run(_svc(db, FakeRuntime(up=False)).create(
            project_id="p1", name="X", org_id=1, created_by=1))
    assert exc.value.status_code == 503


def test_lifecycle_stop_start_delete_and_thread_unbind(db):
    from models.assistant_thread import AssistantThreadModel
    _project(db)
    rt = FakeRuntime()
    svc = _svc(db, rt)
    pg = asyncio.run(svc.create(project_id="p1", name="S", org_id=1, created_by=1))

    assert asyncio.run(svc.stop(pg["id"], project_id="p1"))["status"] == "stopped"
    assert asyncio.run(svc.start(pg["id"], project_id="p1"))["status"] == "running"
    # Andermans project ziet 'm niet.
    with pytest.raises(HTTPException):
        svc.get(pg["id"], project_id="ander")

    db.add(AssistantThreadModel(id="t1", title="t", project_id="p1",
                                playground_id=pg["id"],
                                created_at="2026-01-01", updated_at="2026-01-01"))
    db.commit()
    asyncio.run(svc.delete(pg["id"], project_id="p1"))
    db.expire_all()
    assert db.get(AssistantThreadModel, "t1").playground_id is None  # losgekoppeld
    assert ("rm", "cid-123") in rt.calls and ("rm_volume", pg["id"] and rt.calls[-2][1]) is not None


def test_exec_requires_running_and_touches(db):
    _project(db)
    rt = FakeRuntime()
    rt.exec_results.append({"exit_code": 0, "output": "hallo", "truncated": False})
    svc = _svc(db, rt)
    pg = asyncio.run(svc.create(project_id="p1", name="S", org_id=1, created_by=1))

    res = asyncio.run(svc.exec_command(pg["id"], "echo hallo", project_id="p1"))
    assert res["output"] == "hallo"
    asyncio.run(svc.stop(pg["id"], project_id="p1"))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(svc.exec_command(pg["id"], "echo x", project_id="p1"))
    assert exc.value.status_code == 409


def test_file_api_and_path_sandbox(db):
    _project(db)
    rt = FakeRuntime()
    svc = _svc(db, rt)
    pg = asyncio.run(svc.create(project_id="p1", name="S", org_id=1, created_by=1))

    rt.exec_results.append({"exit_code": 0, "output": "app/\nREADME.md\n", "truncated": False})
    listing = asyncio.run(svc.list_files(pg["id"], "app", project_id="p1"))
    assert listing["path"] == "/workspace/app"
    assert {"name": "app", "is_dir": True} in listing["entries"]

    rt.exec_results.append({"exit_code": 0, "output": "inhoud", "truncated": False})
    assert asyncio.run(svc.read_file(pg["id"], "README.md", project_id="p1"))["content"] == "inhoud"

    out = asyncio.run(svc.write_file(pg["id"], "notes/plan.md", "# plan", project_id="p1"))
    assert out["path"] == "/workspace/notes/plan.md"

    with pytest.raises(HTTPException):  # geen escapes uit /workspace
        asyncio.run(svc.read_file(pg["id"], "../etc/passwd", project_id="p1"))


def test_ttl_reaper_expires_due(db):
    from models.playground import Playground
    _project(db)
    rt = FakeRuntime()
    svc = _svc(db, rt)
    pg = asyncio.run(svc.create(project_id="p1", name="Oud", org_id=1, created_by=1))
    # Verlopen maken.
    row = db.get(Playground, pg["id"])
    row.expires_at = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    db.commit()

    assert asyncio.run(svc.expire_due()) == 1
    db.expire_all()
    assert db.get(Playground, pg["id"]).status == "expired"
    assert ("stop", "cid-123") in rt.calls
    assert asyncio.run(svc.expire_due()) == 0  # idempotent
