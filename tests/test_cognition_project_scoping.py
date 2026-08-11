"""Phase 7 follow-up: cognition ↔ projecten. Thread-scope stampt het
herkomst-project, de boot-backfill vult legacy rijen via de owning thread, en
de GUI-lijst toont project-rijen + project-loze (global/legacy) rijen."""
from __future__ import annotations

import asyncio

import pytest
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

    import services.system_cognition.system_cognition_query_service as q_mod
    monkeypatch.setattr(q_mod, "SessionLocal", factory)

    s = factory()
    yield s
    s.close()


def _memory(db, mid, *, scope, thread_id=None, project_id=None):
    from models.system_cognition import MemoryModel
    db.add(MemoryModel(id=mid, type="note", content=f"inhoud {mid}", scope=scope,
                       thread_id=thread_id, project_id=project_id,
                       created_at="2026-01-01", updated_at="2026-01-01"))
    db.commit()


def _thread(db, tid, project_id):
    from models.assistant_thread import AssistantThreadModel
    db.add(AssistantThreadModel(id=tid, title=tid, project_id=project_id,
                                created_at="2026-01-01", updated_at="2026-01-01"))
    db.commit()


def _project(db, pid):
    from models.assistant_thread import AssistantProjectModel
    db.add(AssistantProjectModel(id=pid, name=pid,
                                 created_at="2026-01-01", updated_at="2026-01-01"))
    db.commit()


def test_thread_scope_stamps_origin_project():
    """Thread-scoped cognition draagt voortaan het herkomst-project (attributie
    voor de GUI); de retrieval-semantiek van thread-scope blijft ongewijzigd."""
    from services.system_cognition.system_cognition_service import SystemCognitionService

    # Zonder expliciete scope en mét project → project-scope (default).
    tgt = SystemCognitionService._resolve_scoped_target(
        None, requested_scope=None, fallback_scope=None,
        thread_id="t1", project_id="p1",
    )
    assert tgt == {"scope": "project", "thread_id": None, "project_id": "p1"}
    # Expliciete thread-scope: blijft thread-lokaal, maar stampt het herkomst-project.
    tgt = SystemCognitionService._resolve_scoped_target(
        None, requested_scope="thread", fallback_scope=None,
        thread_id="t1", project_id="p1",
    )
    assert tgt == {"scope": "thread", "thread_id": "t1", "project_id": "p1"}
    # Global blijft bewust project-loos (geldt org-breed).
    tgt = SystemCognitionService._resolve_scoped_target(
        None, requested_scope="global", fallback_scope=None,
        thread_id="t1", project_id="p1",
    )
    assert tgt["scope"] == "global" and tgt["project_id"] is None


def test_backfill_fills_origin_from_thread(db):
    """Legacy rijen (project NULL) krijgen het project van hun thread — ook met
    de 'cognition_'-prefix; globals en wezen blijven ongemoeid. Idempotent."""
    from db.bootstrap import backfill_cognition_project_ids
    from models.system_cognition import MemoryModel

    _project(db, "p1")
    _thread(db, "t1", "p1")
    _memory(db, "m-plain", scope="thread", thread_id="t1")                 # directe id
    _memory(db, "m-prefixed", scope="thread", thread_id="cognition_t1")    # geprefixte id
    _memory(db, "m-global", scope="global")                                # blijft NULL
    _memory(db, "m-orphan", scope="thread", thread_id="cognition_weg")     # thread bestaat niet

    asyncio.run(backfill_cognition_project_ids(db))
    db.expire_all()

    assert db.get(MemoryModel, "m-plain").project_id == "p1"
    assert db.get(MemoryModel, "m-prefixed").project_id == "p1"
    assert db.get(MemoryModel, "m-global").project_id is None
    assert db.get(MemoryModel, "m-orphan").project_id is None

    asyncio.run(backfill_cognition_project_ids(db))  # idempotent
    assert db.get(MemoryModel, "m-plain").project_id == "p1"


def test_project_listing_shows_project_plus_unattributed(db):
    """De cognition-GUI met projectfilter toont: rijen van dat project + alle
    project-loze rijen (global/legacy) — en verbergt andermans projectrijen."""
    from services.system_cognition.system_cognition_query_service import (
        SystemCognitionQueryService,
    )

    _project(db, "pA"); _project(db, "pB")
    _memory(db, "m-a", scope="thread", thread_id="tA", project_id="pA")
    _memory(db, "m-b", scope="thread", thread_id="tB", project_id="pB")
    _memory(db, "m-global", scope="global")

    res = asyncio.run(SystemCognitionQueryService().list_memories(project_id="pA"))
    ids = {m["id"] for m in res["items"]}
    assert ids == {"m-a", "m-global"}          # eigen project + global; pB niet
    total_all = asyncio.run(SystemCognitionQueryService().list_memories())
    assert total_all["total"] == 3             # zonder filter blijft alles zichtbaar


def test_orphan_adoption_and_project_only_filter(db):
    """Niet-attribueerbare legacy rijen worden geadopteerd in het persoonlijke
    project van de org-owner; met project_only verdwijnen project-loze (globale)
    rijen uit de projectweergave — projectwissel verandert dan echt het beeld."""
    from db.bootstrap import (
        backfill_cognition_project_ids,
        ensure_default_organization,
        ensure_personal_projects,
    )
    from models.authenticate import User
    from models.system_cognition import MemoryModel
    from models.assistant_thread import AssistantProjectModel
    from services.system_cognition.system_cognition_query_service import (
        SystemCognitionQueryService,
    )

    owner = User(email="own@b.c", password_hash="x", roles=["Admin"])
    db.add(owner); db.commit()
    asyncio.run(ensure_default_organization(db))
    asyncio.run(ensure_personal_projects(db))
    db.expire_all()
    personal = db.query(AssistantProjectModel).filter(
        AssistantProjectModel.domain == "personal").one()

    _memory(db, "m-orphan", scope="thread", thread_id="cognition_weg")  # thread weg
    _memory(db, "m-global", scope="global")

    asyncio.run(backfill_cognition_project_ids(db))
    db.expire_all()
    assert db.get(MemoryModel, "m-orphan").project_id == personal.id  # geadopteerd
    assert db.get(MemoryModel, "m-global").project_id is None         # global blijft

    svc = SystemCognitionQueryService()
    _project(db, "ander")
    # Strikte projectweergave: 'ander' is leeg (global verborgen), Persoonlijk vol.
    res = asyncio.run(svc.list_memories(project_id="ander", project_only=True))
    assert res["total"] == 0
    res = asyncio.run(svc.list_memories(project_id=personal.id, project_only=True))
    assert {m["id"] for m in res["items"]} == {"m-orphan"}
    # Met globale kennis erbij verschijnt m-global in elke projectweergave.
    res = asyncio.run(svc.list_memories(project_id="ander", project_only=False))
    assert {m["id"] for m in res["items"]} == {"m-global"}
