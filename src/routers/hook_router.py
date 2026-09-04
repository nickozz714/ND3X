"""
routers/hook_router.py

CRUD + test endpoint for hooks. Writing a hook means defining a command or an
endpoint ND3X will execute, so every write is admin-only; reading is allowed for
any signed-in user so the GUI can show what is wired up.
"""
from __future__ import annotations

from typing import List

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from authentication.dependencies import require_admin_user, require_project, require_user
from component.logging import get_logger
from db.database import get_db
from models.hook import HOOK_EVENTS, HOOK_KINDS, HOOK_ON_ERROR
from schemas.hook import (
    HookCreate,
    HookRead,
    HookTestRequest,
    HookTestResult,
    HookUpdate,
)
from services.hooks.hook_service import HookService

log = get_logger(__name__)

router = APIRouter(prefix="/hooks", tags=["hooks"], dependencies=[Depends(require_user)])


def get_hook_service(db: Session = Depends(get_db), ctx=Depends(require_project)) -> HookService:
    return HookService(db, org_id=ctx.org_id, project_id=ctx.project_id)


@router.get("/events")
def list_hook_events():
    """The vocabulary the GUI builds its form from — kept server-side so a new
    event never needs a front-end release to become selectable."""
    return {
        "events": [
            {
                "id": "UserPromptSubmit",
                "label": "User Prompt Submit",
                "description": (
                    "Vuurt vóór elke chat-turn. Wat de hook terugschrijft wordt vóór de "
                    "prompt geplakt — dit is waar je een extern geheugen (HiveMind/Nectar, "
                    "een vector store, een wiki) aan hangt. ND3X wacht op deze hook."
                ),
                "blocking": True,
            },
            {
                "id": "TurnEnd",
                "label": "Turn End",
                "description": (
                    "Vuurt ná een afgeronde turn met vraag én antwoord, zodat een extern "
                    "geheugen zelf kan bepalen wat het onthoudt. ND3X wacht hier NIET op "
                    "en gebruikt de output niet."
                ),
                "blocking": False,
            },
        ],
        "kinds": list(HOOK_KINDS),
        "on_error": list(HOOK_ON_ERROR),
        "valid_events": list(HOOK_EVENTS),
    }


@router.get("", response_model=List[HookRead])
def list_hooks(service: HookService = Depends(get_hook_service)):
    return service.list()


@router.get("/{hook_id}", response_model=HookRead)
def get_hook(hook_id: int, service: HookService = Depends(get_hook_service)):
    return service.get(hook_id)


@router.post("", response_model=HookRead, dependencies=[Depends(require_admin_user)])
def create_hook(data: HookCreate, service: HookService = Depends(get_hook_service)):
    log.infox("Hook aanmaken gestart", name=data.name, event=data.event, kind=data.kind)
    return service.create(data)


@router.put("/{hook_id}", response_model=HookRead, dependencies=[Depends(require_admin_user)])
def update_hook(hook_id: int, data: HookUpdate,
                service: HookService = Depends(get_hook_service)):
    return service.update(hook_id, data)


@router.delete("/{hook_id}", dependencies=[Depends(require_admin_user)])
def delete_hook(hook_id: int, service: HookService = Depends(get_hook_service)):
    service.delete(hook_id)
    return {"ok": True}


@router.post("/{hook_id}/test", response_model=HookTestResult,
             dependencies=[Depends(require_admin_user)])
async def test_hook(hook_id: int, body: HookTestRequest,
                    service: HookService = Depends(get_hook_service)):
    """Fire the hook with a sample payload and show exactly what came back, so an
    operator can verify a script before it runs in a live turn."""
    result = await service.test(hook_id, {
        "prompt": body.prompt,
        "thread_id": body.thread_id,
        "project_id": service.project_id,
        "org_id": service.org_id,
        "test": True,
    })
    return HookTestResult(
        ok=result.ok,
        status=result.status,
        duration_ms=result.duration_ms,
        output=result.output,
        error=result.error,
        sent_payload=result.payload,
    )
