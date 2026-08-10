"""Regressie (E2E-vondst): een workflow verwijderen is een soft-delete, maar de
naam-kolom is globaal UNIQUE. De actieve-only naamchecks zien soft-deleted rows
niet, dus zonder naam-vrijgave blokkeert een delete het opnieuw aanmaken van een
workflow met dezelfde (vaste) naam — precies wat de Board Runner-recreate brak
met een IntegrityError. delete() geeft de naam nu vrij door de id te suffixen."""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

for _m in (
    "authenticate", "audit", "assistant", "tool", "assistant_tool", "mcp_server",
    "assistant_output_chunk", "system_cognition", "log_entry", "application_settings",
    "skill", "skill_file", "assistant_skill", "skill_tool", "assistant_thread",
    "shell_script", "token_usage", "text_document", "provider", "fabric_data_agent",
    "transfer", "meeting_profile", "slash_command", "secret", "board", "workflow",
):
    __import__(f"models.{_m}")

from db.database import Base
from schemas.workflow import WorkflowCreate
from services.workflows.workflow_service import WorkflowService


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    s = sessionmaker(bind=engine)()
    try:
        yield s
    finally:
        s.close()


def test_deleting_a_workflow_frees_its_name_for_recreate(db):
    svc = WorkflowService(db)
    first = svc.create(WorkflowCreate(name="Board Runner", is_enabled=True, operations=[]))
    svc.delete(first.id)

    # Zonder de fix zou dit knallen op UNIQUE constraint failed: workflow.name.
    second = svc.create(WorkflowCreate(name="Board Runner", is_enabled=True, operations=[]))
    assert second.id != first.id
    assert second.name == "Board Runner"

    # De soft-deleted row draagt nu een vrijgegeven, gemarkeerde naam.
    import models.workflow as wf_model
    deleted = db.get(wf_model.Workflow, first.id)
    assert deleted.deleted_at is not None
    assert deleted.name.endswith(f"#{first.id} (deleted)")
