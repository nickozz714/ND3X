# app/routers/mail_router.py

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy.orm import Session

from authentication.dependencies import require_project
from db.database import get_db  # pas aan naar jouw dependency
from repository.mail_settings_repository import MailSettingsRepository
from schemas.mail import (
    MailSettingsCreate,
    MailSettingsResponse,
    MailSettingsUpdate,
    SendMailRequest, SendTestMailRequest,
)
from services.mail.mail_service import MailService


router = APIRouter(
    prefix="/mail",
    tags=["Mail"],
)


@router.get("/settings", response_model=list[MailSettingsResponse])
def get_mail_settings(db: Session = Depends(get_db), ctx=Depends(require_project)):
    repository = MailSettingsRepository(db, org_id=ctx.org_id, project_id=ctx.project_id)
    return repository.get_all()


@router.get("/settings/active", response_model=MailSettingsResponse)
def get_active_mail_settings(db: Session = Depends(get_db), ctx=Depends(require_project)):
    repository = MailSettingsRepository(db, org_id=ctx.org_id, project_id=ctx.project_id)
    settings = repository.get_active()

    if not settings:
        raise HTTPException(
            status_code=404,
            detail="Geen actieve mailinstellingen gevonden.",
        )

    return settings


@router.post("/settings", response_model=MailSettingsResponse)
def create_mail_settings(
    data: MailSettingsCreate,
    db: Session = Depends(get_db),
    ctx=Depends(require_project),
):
    repository = MailSettingsRepository(db, org_id=ctx.org_id, project_id=ctx.project_id)
    return repository.create(data)


@router.patch("/settings/{settings_id}", response_model=MailSettingsResponse)
def update_mail_settings(
    settings_id: int,
    data: MailSettingsUpdate,
    db: Session = Depends(get_db),
    ctx=Depends(require_project),
):
    repository = MailSettingsRepository(db, org_id=ctx.org_id, project_id=ctx.project_id)
    _existing = repository.get_by_id(settings_id)
    if _existing is not None:
        from services.tenancy_service import assert_asset_manageable
        assert_asset_manageable(ctx, getattr(_existing, "project_id", None), what="mailinstellingen")
    settings = repository.update(settings_id, data)

    if not settings:
        raise HTTPException(
            status_code=404,
            detail="Mailinstellingen niet gevonden.",
        )

    return settings


@router.delete("/settings/{settings_id}")
def delete_mail_settings(
    settings_id: int,
    db: Session = Depends(get_db),
    ctx=Depends(require_project),
):
    repository = MailSettingsRepository(db, org_id=ctx.org_id, project_id=ctx.project_id)
    _existing = repository.get_by_id(settings_id)
    if _existing is not None:
        from services.tenancy_service import assert_asset_manageable
        assert_asset_manageable(ctx, getattr(_existing, "project_id", None), what="mailinstellingen")
    deleted = repository.delete(settings_id)

    if not deleted:
        raise HTTPException(
            status_code=404,
            detail="Mailinstellingen niet gevonden.",
        )

    return {"message": "Mailinstellingen verwijderd."}


@router.post("/send")
def send_mail(
    data: SendMailRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    ctx=Depends(require_project),
):
    service = MailService(db)

    background_tasks.add_task(service.send_mail, data)

    return {
        "message": "Mail wordt op de achtergrond verzonden.",
    }

@router.post("/settings/{settings_id}/test")
def send_test_mail(
    settings_id: int,
    data: SendTestMailRequest,
    db: Session = Depends(get_db),
    ctx=Depends(require_project),
):
    repository = MailSettingsRepository(db, org_id=ctx.org_id, project_id=ctx.project_id)
    settings = repository.get_by_id(settings_id)

    if not settings:
        raise HTTPException(
            status_code=404,
            detail="Mailinstellingen niet gevonden.",
        )

    service = MailService(db)
    service.send_test_mail(
        settings=settings,
        to_email=str(data.to_email),
    )

    return {
        "message": "Testmail succesvol verzonden.",
    }