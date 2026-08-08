"""Playground-API (docs/PLAYGROUND.md, fase 1): levenscyclus + exec +
bestandsbeheer van de Docker-werkruimtes van het ACTIEVE project. Toegang loopt
via require_project (org-scope, besloten projecten, effectief lidmaatschap);
een playground is alleen bereikbaar binnen zijn eigen project."""
from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from authentication.dependencies import require_project, require_user
from db.database import get_db
from services.playground.playground_service import PlaygroundService

router = APIRouter(
    prefix="/playgrounds",
    tags=["playgrounds"],
    dependencies=[Depends(require_user)],
)


def _service(db: Session) -> PlaygroundService:
    return PlaygroundService(db)


def _project_of(ctx) -> str:
    project_id = getattr(ctx, "project_id", None)
    if not project_id:
        raise HTTPException(status_code=400, detail="Geen actief project")
    return project_id


@router.get("")
def list_playgrounds(ctx=Depends(require_project), db: Session = Depends(get_db)):
    return _service(db).list_for_project(_project_of(ctx))


@router.get("/images")
async def list_images(ctx=Depends(require_project), db: Session = Depends(get_db)):
    """Beschikbare omgevingen voor de aanmaak-dialoog: presets met rolling tags
    (altijd de nieuwste versie bij aanmaken) + lokaal aanwezige images."""
    from services.playground.playground_service import IMAGE_PRESETS, default_image
    svc = _service(db)
    try:
        local = await svc.runtime.local_images()
    except Exception:  # noqa: BLE001
        local = []
    return {"presets": IMAGE_PRESETS, "local_images": local, "default_image": default_image()}


@router.post("")
async def create_playground(payload: Dict[str, Any], ctx=Depends(require_project), db: Session = Depends(get_db)):
    return await _service(db).create(
        project_id=_project_of(ctx),
        org_id=ctx.org_id,
        created_by=ctx.user_id,
        name=str(payload.get("name") or ""),
        image=payload.get("image"),
        repos=payload.get("repos"),
        cpu_limit=float(payload.get("cpu_limit") or 1.0),
        mem_limit_mb=int(payload.get("mem_limit_mb") or 2048),
        allow_network=bool(payload.get("allow_network", True)),
        ttl_hours=int(payload.get("ttl_hours") or 24),
        ports=payload.get("ports"),
        data_guard=bool(payload.get("data_guard", True)),
        environment=(payload.get("environment") or "").strip() or None,
    )


@router.get("/{playground_id}")
async def get_playground(playground_id: str, ctx=Depends(require_project), db: Session = Depends(get_db)):
    return await _service(db).detail(playground_id, project_id=_project_of(ctx))


@router.post("/{playground_id}/start")
async def start_playground(playground_id: str, ctx=Depends(require_project), db: Session = Depends(get_db)):
    return await _service(db).start(playground_id, project_id=_project_of(ctx))


@router.post("/{playground_id}/stop")
async def stop_playground(playground_id: str, ctx=Depends(require_project), db: Session = Depends(get_db)):
    return await _service(db).stop(playground_id, project_id=_project_of(ctx))


@router.delete("/{playground_id}")
async def delete_playground(playground_id: str, ctx=Depends(require_project), db: Session = Depends(get_db)):
    return await _service(db).delete(playground_id, project_id=_project_of(ctx))


@router.post("/{playground_id}/exec")
async def exec_in_playground(playground_id: str, payload: Dict[str, Any], ctx=Depends(require_project), db: Session = Depends(get_db)):
    return await _service(db).exec_command(
        playground_id,
        str(payload.get("command") or ""),
        project_id=_project_of(ctx),
        timeout=float(payload.get("timeout") or 120),
    )


@router.get("/{playground_id}/files")
async def list_playground_files(
    playground_id: str,
    path: str = Query(default="/workspace"),
    ctx=Depends(require_project),
    db: Session = Depends(get_db),
):
    return await _service(db).list_files(playground_id, path, project_id=_project_of(ctx))


@router.get("/{playground_id}/file")
async def read_playground_file(
    playground_id: str,
    path: str = Query(...),
    ctx=Depends(require_project),
    db: Session = Depends(get_db),
):
    return await _service(db).read_file(playground_id, path, project_id=_project_of(ctx))


@router.put("/{playground_id}/file")
async def write_playground_file(playground_id: str, payload: Dict[str, Any], ctx=Depends(require_project), db: Session = Depends(get_db)):
    path: Optional[str] = payload.get("path")
    if not path:
        raise HTTPException(status_code=400, detail="path is verplicht")
    return await _service(db).write_file(
        playground_id, path, str(payload.get("content") or ""),
        project_id=_project_of(ctx),
    )
