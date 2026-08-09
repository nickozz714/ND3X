"""
routers/azure_profile_router.py

Named Azure profiles: multiple encrypted Azure identities that can be synced to
the ND3X host or into a playground. Project-scoped like the other tenant assets;
non-admin members manage only their project's own rows (assert_asset_manageable).
Secrets are write-only — the value is never returned.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from component.logging import get_logger
from db.database import get_db
from authentication.dependencies import require_user, require_project
from schemas.azure_profile import (
    AzureProfileCreate, AzureProfileRead, AzureProfileSyncRequest, AzureProfileUpdate,
)
from services.azure_profile_service import AzureProfileService

log = get_logger(__name__)

router = APIRouter(prefix="/azure-profiles", tags=["azure-profiles"],
                   dependencies=[Depends(require_user)])


def _svc(db: Session) -> AzureProfileService:
    return AzureProfileService(db)


def _gate(ctx, row):
    from services.tenancy_service import assert_asset_manageable
    assert_asset_manageable(ctx, row.project_id, what="Azure-profielen")


@router.get("", response_model=list[AzureProfileRead])
def list_profiles(db: Session = Depends(get_db), ctx=Depends(require_project)):
    svc = _svc(db)
    return [svc.to_dict(p) for p in svc.list(org_id=ctx.org_id, project_id=ctx.project_id)]


@router.post("", response_model=AzureProfileRead)
def create_profile(data: AzureProfileCreate, db: Session = Depends(get_db), ctx=Depends(require_project)):
    svc = _svc(db)
    row = svc.create(data, org_id=ctx.org_id, project_id=ctx.project_id)
    return svc.to_dict(row)


@router.post("/capture-host", response_model=AzureProfileRead)
def capture_host_profile(body: dict, db: Session = Depends(get_db), ctx=Depends(require_project)):
    """Snapshot the current host `az login` (~/.azure) into a new profile."""
    svc = _svc(db)
    row = svc.capture_from_host(
        name=str((body or {}).get("name") or "Host az-login"),
        description=(body or {}).get("description"),
        org_id=ctx.org_id, project_id=ctx.project_id)
    return svc.to_dict(row)


@router.put("/{profile_id}", response_model=AzureProfileRead)
def update_profile(profile_id: int, data: AzureProfileUpdate, db: Session = Depends(get_db), ctx=Depends(require_project)):
    svc = _svc(db)
    _gate(ctx, svc.get_or_404(profile_id))
    return svc.to_dict(svc.update(profile_id, data))


@router.delete("/{profile_id}")
def delete_profile(profile_id: int, db: Session = Depends(get_db), ctx=Depends(require_project)):
    svc = _svc(db)
    _gate(ctx, svc.get_or_404(profile_id))
    svc.delete(profile_id)
    return {"ok": True}


@router.post("/{profile_id}/verify")
async def verify_profile(profile_id: int, db: Session = Depends(get_db), ctx=Depends(require_project)):
    """Resolve the profile's identity (tenant/account/appid) without exposing the secret."""
    return {"ok": True, "identity": await _svc(db).verify(profile_id)}


@router.post("/{profile_id}/sync")
async def sync_profile(profile_id: int, body: AzureProfileSyncRequest, db: Session = Depends(get_db), ctx=Depends(require_project)):
    """Sync the profile to the host az-session or into a playground container."""
    return await _svc(db).sync(
        profile_id, target=body.target, playground_id=body.playground_id,
        az_dir=body.az_dir, project_id=ctx.project_id)
