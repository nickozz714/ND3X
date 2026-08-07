"""Multi-tenancy phase 7: chat categories within a project — schema, CRUD,
thread assignment rules and delete-keeps-threads semantics."""
from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from db.database import Base


@pytest.fixture()
def db(monkeypatch):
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
              "prompt_log"):
        __import__(f"models.{m}")
    Base.metadata.create_all(eng)
    factory = sessionmaker(bind=eng)

    # Point every repository the category flow touches at this test database.
    import repository.assistant_thread_repository as thread_repo_mod
    import repository.thread_category_repository as cat_repo_mod
    import repository.assistant_project_repository as project_repo_mod
    monkeypatch.setattr(thread_repo_mod, "SessionLocal", factory)
    monkeypatch.setattr(cat_repo_mod, "SessionLocal", factory)
    monkeypatch.setattr(project_repo_mod, "SessionLocal", factory)

    s = factory()
    yield s
    s.close()


def _project(db, pid="p1", name="P1"):
    from models.assistant_thread import AssistantProjectModel
    p = AssistantProjectModel(id=pid, name=name,
                              created_at="2026-01-01", updated_at="2026-01-01")
    db.add(p); db.commit()
    return p


def _thread(db, tid="t1", project_id="p1", category_id=None):
    from models.assistant_thread import AssistantThreadModel
    t = AssistantThreadModel(id=tid, title=tid, project_id=project_id,
                             category_id=category_id,
                             created_at="2026-01-01", updated_at="2026-01-01")
    db.add(t); db.commit()
    return t


def test_category_crud_and_ordering(db):
    from services.thread_category_service import ThreadCategoryService
    _project(db)
    svc = ThreadCategoryService()

    c1 = asyncio.run(svc.create(project_id="p1", name="Werk"))
    c2 = asyncio.run(svc.create(project_id="p1", name="Privé"))
    assert (c1["position"], c2["position"]) == (0, 1)  # auto-appended

    cats = asyncio.run(svc.list(project_id="p1"))
    assert [c["name"] for c in cats] == ["Werk", "Privé"]

    asyncio.run(svc.update(category_id=c2["id"], project_id="p1",
                           name="Thuis", position=-1))
    cats = asyncio.run(svc.list(project_id="p1"))
    assert [c["name"] for c in cats] == ["Thuis", "Werk"]  # reordered + renamed

    with pytest.raises(HTTPException):  # empty name refused
        asyncio.run(svc.create(project_id="p1", name="  "))
    with pytest.raises(HTTPException):  # no active project refused
        asyncio.run(svc.create(project_id=None, name="X"))


def test_category_is_project_scoped(db):
    """A category from another project is invisible/unmanageable (404)."""
    from services.thread_category_service import ThreadCategoryService
    _project(db, "p1"); _project(db, "p2")
    svc = ThreadCategoryService()
    c = asyncio.run(svc.create(project_id="p1", name="Werk"))

    assert asyncio.run(svc.list(project_id="p2")) == []
    with pytest.raises(HTTPException):
        asyncio.run(svc.update(category_id=c["id"], project_id="p2", name="X"))
    with pytest.raises(HTTPException):
        asyncio.run(svc.delete(category_id=c["id"], project_id="p2"))


def test_thread_category_assignment_rules(db):
    """A thread can only carry a category of its OWN project; moving a thread to
    another project clears the (project-local) category."""
    from services.assistant_thread_service import AssistantThreadService
    from services.thread_category_service import ThreadCategoryService
    _project(db, "p1"); _project(db, "p2")
    _thread(db, "t1", project_id="p1")
    cat = asyncio.run(ThreadCategoryService().create(project_id="p1", name="Werk"))
    svc = AssistantThreadService()

    item = asyncio.run(svc.update_thread("t1", {"category_id": cat["id"]}))
    assert item["category_id"] == cat["id"]

    with pytest.raises(HTTPException):  # category of another project refused
        asyncio.run(svc.update_thread("t1", {"project_id": "p2", "category_id": cat["id"]}))

    item = asyncio.run(svc.update_thread("t1", {"project_id": "p2"}))
    assert item["project_id"] == "p2" and item["category_id"] is None  # cleared

    item = asyncio.run(svc.update_thread("t1", {"project_id": "p1", "category_id": cat["id"]}))
    assert item["category_id"] == cat["id"]
    item = asyncio.run(svc.update_thread("t1", {"category_id": None}))  # uncategorise
    assert item["category_id"] is None


def test_folder_project_migration_dry_run_and_apply(db, monkeypatch):
    """Legacy chat-folder projects (no workspace content) become categories in
    the org owner's personal project; real workspace projects stay. Dry-run by
    default; idempotent once applied."""
    from datetime import datetime as _dt
    from component.config import settings
    from db.bootstrap import (
        ensure_default_organization,
        ensure_personal_projects,
        migrate_folder_projects_to_categories,
    )
    from models.assistant_thread import (
        AssistantProjectModel,
        AssistantThreadModel,
        ThreadCategoryModel,
    )
    from models.board import BoardItem

    from models.authenticate import User
    owner = User(email="own@b.c", password_hash="x", roles=["Admin"])
    db.add(owner); db.commit()
    asyncio.run(ensure_default_organization(db))
    asyncio.run(ensure_personal_projects(db))
    db.expire_all()
    personal = db.query(AssistantProjectModel).filter(
        AssistantProjectModel.domain == "personal").one()

    org_id = personal.org_id
    folder = AssistantProjectModel(id="folder", name="Werkmap", org_id=org_id,
                                   created_at="2026-01-01", updated_at="2026-01-01")
    workspace = AssistantProjectModel(id="ws", name="WS", org_id=org_id,
                                      created_at="2026-01-01", updated_at="2026-01-01")
    db.add_all([folder, workspace]); db.commit()
    _thread(db, "ft1", project_id="folder")
    _thread(db, "ft2", project_id="folder")
    now = _dt.utcnow()
    db.add(BoardItem(title="content", project_id="ws", created_at=now, updated_at=now))
    db.commit()

    # Dry-run (default): nothing changes.
    monkeypatch.setattr(settings, "FOLDER_PROJECT_MIGRATION_APPLY", False)
    asyncio.run(migrate_folder_projects_to_categories(db))
    db.expire_all()
    assert db.get(AssistantProjectModel, "folder") is not None
    assert db.query(ThreadCategoryModel).count() == 0

    # Apply: folder → category, threads follow; workspace project untouched.
    monkeypatch.setattr(settings, "FOLDER_PROJECT_MIGRATION_APPLY", True)
    asyncio.run(migrate_folder_projects_to_categories(db))
    db.expire_all()
    assert db.get(AssistantProjectModel, "folder") is None
    assert db.get(AssistantProjectModel, "ws") is not None
    cat = db.query(ThreadCategoryModel).one()
    assert cat.name == "Werkmap" and cat.project_id == personal.id
    for tid in ("ft1", "ft2"):
        t = db.get(AssistantThreadModel, tid)
        assert t.project_id == personal.id and t.category_id == cat.id

    # Idempotent: a second apply-run changes nothing.
    asyncio.run(migrate_folder_projects_to_categories(db))
    db.expire_all()
    assert db.query(ThreadCategoryModel).count() == 1


def test_project_listing_visibility_and_counts(db):
    """Personal workspaces are NOT projects: /orgs/projects never lists them
    (for admins nor members) — otherwise the overview shows 'Persoonlijk' once
    per user. Real projects carry counts + owner_email."""
    from models.assistant_thread import AssistantProjectModel
    from models.tenancy import Organization, ProjectMember
    from routers.tenancy_router import list_projects

    class _Ctx:
        def __init__(self, user_id, org_id, org_role):
            self.user_id, self.org_id, self.org_role = user_id, org_id, org_role

    from models.authenticate import User
    org = Organization(name="A", slug="a")
    db.add(org)
    db.add_all([User(email="u1@a.io", password_hash="x", roles=["User"]),
                User(email="u2@a.io", password_hash="x", roles=["User"])])
    db.commit()
    shared = AssistantProjectModel(id="shared", name="Shared", org_id=org.id,
                                   created_at="2026-01-01", updated_at="2026-01-01")
    p_own = AssistantProjectModel(id="p-own", name="Persoonlijk", domain="personal",
                                  org_id=org.id, created_at="2026-01-01", updated_at="2026-01-01")
    p_other = AssistantProjectModel(id="p-other", name="Persoonlijk", domain="personal",
                                    org_id=org.id, created_at="2026-01-01", updated_at="2026-01-01")
    db.add_all([shared, p_own, p_other]); db.commit()
    db.add_all([ProjectMember(project_id="p-own", user_id=1, role="lead"),
                ProjectMember(project_id="p-other", user_id=2, role="lead"),
                ProjectMember(project_id="shared", user_id=1, role="lead")])
    _thread(db, "t1", project_id="shared")
    db.commit()

    # Persoonlijke werkruimtes verschijnen nooit — ook niet voor een admin.
    admin_rows = list_projects(_Ctx(1, org.id, "admin"), db)
    assert {p["id"] for p in admin_rows} == {"shared"}
    member_rows = list_projects(_Ctx(2, org.id, "member"), db)
    assert {p["id"] for p in member_rows} == {"shared"}

    shared_row = admin_rows[0]
    assert shared_row["thread_count"] == 1 and shared_row["domain"] is None
    assert shared_row["owner_email"] == "u1@a.io" and shared_row["is_member"] is True
    assert member_rows[0]["is_member"] is False  # user 2 is geen lid van 'shared'


def test_personal_project_cannot_be_deleted(db):
    from services.assistant_project_service import AssistantProjectService
    from models.assistant_thread import AssistantProjectModel
    p = AssistantProjectModel(id="pp", name="Persoonlijk", domain="personal",
                              created_at="2026-01-01", updated_at="2026-01-01")
    db.add(p); db.commit()
    with pytest.raises(HTTPException) as exc:
        asyncio.run(AssistantProjectService().delete("pp"))
    assert exc.value.status_code == 400
    assert db.get(AssistantProjectModel, "pp") is not None


def test_delete_category_keeps_threads(db):
    from models.assistant_thread import AssistantThreadModel
    from services.thread_category_service import ThreadCategoryService
    _project(db)
    svc = ThreadCategoryService()
    cat = asyncio.run(svc.create(project_id="p1", name="Werk"))
    _thread(db, "t1", project_id="p1", category_id=cat["id"])
    _thread(db, "t2", project_id="p1", category_id=cat["id"])

    res = asyncio.run(svc.delete(category_id=cat["id"], project_id="p1"))
    assert res["threads_uncategorised"] == 2
    db.expire_all()
    rows = db.query(AssistantThreadModel).all()
    assert {r.id for r in rows} == {"t1", "t2"}          # threads survive
    assert all(r.category_id is None for r in rows)       # uncategorised


def test_prompt_logging_gate_and_flag(db, monkeypatch):
    """Prompt/antwoord-logging is strikt opt-in per project: zonder vlag geen
    log-rij, mét vlag wél. De vlag reist mee in project-dict en orgs-listing."""
    import asyncio as _aio
    import repository.assistant_project_repository as proj_repo_mod
    from models.prompt_log import PromptLog
    from services.assistant_project_service import AssistantProjectService
    from services.assistants.ask_job_callbacks import maybe_log_prompt_turn

    factory = __import__("sqlalchemy.orm", fromlist=["sessionmaker"]).sessionmaker(bind=db.get_bind())
    import services.assistants.ask_job_callbacks as cb_mod
    import db.database as db_mod
    monkeypatch.setattr(db_mod, "SessionLocal", factory)

    _project(db, "pl", name="Logged")
    payload = {"project_id": "pl", "_org_id": 1, "model": "m1"}

    # Default UIT → niets gelogd.
    _aio.run(maybe_log_prompt_turn(thread_id="t-a", question="vraag?", answer="antwoord.",
                                   model="m1", payload=payload))
    assert db.query(PromptLog).count() == 0

    # Aanzetten via de service-update (PATCH-pad) en opnieuw.
    item = _aio.run(AssistantProjectService().update("pl", {"prompt_logging": True}))
    assert item["prompt_logging"] is True
    _aio.run(maybe_log_prompt_turn(thread_id="t-a", question="vraag?", answer="antwoord.",
                                   model="m1", payload=payload))
    row = db.query(PromptLog).one()
    assert row.question == "vraag?" and row.answer == "antwoord." and row.project_id == "pl"
    assert row.org_id == 1 and row.model == "m1"

    # Lege antwoorden worden nooit gelogd.
    _aio.run(maybe_log_prompt_turn(thread_id="t-a", question="x", answer="  ",
                                   model="m1", payload=payload))
    assert db.query(PromptLog).count() == 1
