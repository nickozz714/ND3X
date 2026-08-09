"""
services/azure_profile_service.py

CRUD + verify + sync for named Azure profiles (see models/azure_profile.py).
Secrets are Fernet-encrypted at rest and only decrypted at the moment of a
verify or a sync. Reuses the existing az-login machinery so a profile syncs the
same way the single host session does:
  - to the HOST     → AzLoginService.import_token_files / start_service_principal
  - to a PLAYGROUND  → PlaygroundService.az_login (tokens via exec-stdin)
"""
from __future__ import annotations

import base64
import json
from typing import Any, Dict, List, Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from component.logging import get_logger
from models.azure_profile import AZURE_PROFILE_KINDS, AzureProfile
from schemas.azure_profile import AzureProfileCreate, AzureProfileUpdate
from utils.crypto import decrypt_value, encrypt_value

log = get_logger(__name__)

# The az token files that make up a login bundle (same whitelist as the host
# az-login import and the playground az-login push).
AZ_BUNDLE_FILES = ("msal_token_cache.json", "azureProfile.json", "service_principal_entries.json")


def _decode_jwt_claims(token: str) -> Dict[str, Any]:
    """Decode (NOT validate) a JWT's claims — just to show whose token it is."""
    try:
        seg = token.split(".")[1]
        seg += "=" * (-len(seg) % 4)
        return json.loads(base64.urlsafe_b64decode(seg))
    except Exception as exc:  # noqa: BLE001
        return {"error": f"could not decode token: {exc}"}


class AzureProfileService:
    def __init__(self, db: Session):
        self.db = db

    # ------------------------------------------------------------------ read
    def list(self, *, org_id: Optional[int] = None, project_id: Optional[str] = None) -> List[AzureProfile]:
        """Profiles visible in the active project: the project's own rows PLUS the
        org-wide ones (project_id NULL) — default-open inheritance like the other
        tenant assets."""
        q = self.db.query(AzureProfile)
        if org_id is not None:
            q = q.filter((AzureProfile.org_id == org_id) | (AzureProfile.org_id.is_(None)))
        q = q.filter((AzureProfile.project_id == project_id) | (AzureProfile.project_id.is_(None)))
        return q.order_by(AzureProfile.name.asc()).all()

    def get(self, profile_id: int) -> Optional[AzureProfile]:
        return self.db.query(AzureProfile).filter(AzureProfile.id == profile_id).first()

    def get_or_404(self, profile_id: int) -> AzureProfile:
        row = self.get(profile_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Azure profile not found")
        return row

    def to_dict(self, p: AzureProfile) -> Dict[str, Any]:
        identity = None
        if p.identity_json:
            try:
                identity = json.loads(p.identity_json)
            except Exception:  # noqa: BLE001
                identity = None
        return {
            "id": p.id, "name": p.name, "kind": p.kind, "description": p.description,
            "org_id": p.org_id, "project_id": p.project_id,
            "has_secret": bool(p.secret_encrypted),
            "identity": identity,
            "created_at": p.created_at, "updated_at": p.updated_at,
        }

    # --------------------------------------------------------------- secrets
    def _payload_from_input(self, kind: str, data: Any) -> Dict[str, Any]:
        """Build the secret payload for a kind from create/update input."""
        if kind == "msal_bundle":
            files = {k: v for k, v in (data.files or {}).items()
                     if k in AZ_BUNDLE_FILES and v}
            if not files.get("msal_token_cache.json") or not files.get("azureProfile.json"):
                raise HTTPException(status_code=400, detail=(
                    "msal_bundle requires at least msal_token_cache.json and "
                    "azureProfile.json (from `az login` on the source machine)."))
            return files
        if kind == "service_principal":
            if not (data.tenant_id and data.client_id and data.client_secret):
                raise HTTPException(status_code=400, detail=(
                    "service_principal requires tenant_id, client_id and client_secret."))
            return {"tenant_id": data.tenant_id, "client_id": data.client_id,
                    "client_secret": data.client_secret}
        if kind == "bearer":
            if not data.token:
                raise HTTPException(status_code=400, detail="bearer requires a token.")
            return {"token": data.token}
        raise HTTPException(status_code=400, detail=f"kind must be one of {AZURE_PROFILE_KINDS}")

    def _decrypt(self, p: AzureProfile) -> Dict[str, Any]:
        if not p.secret_encrypted:
            raise HTTPException(status_code=400, detail="This profile has no stored secret.")
        try:
            return json.loads(decrypt_value(p.secret_encrypted))
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"Could not decrypt profile secret: {exc}")

    # ----------------------------------------------------------------- write
    def create(self, data: AzureProfileCreate, *, org_id: Optional[int] = None,
               project_id: Optional[str] = None) -> AzureProfile:
        kind = (data.kind or "msal_bundle").strip().lower()
        if kind not in AZURE_PROFILE_KINDS:
            raise HTTPException(status_code=400, detail=f"kind must be one of {AZURE_PROFILE_KINDS}")
        payload = self._payload_from_input(kind, data)
        row = AzureProfile(
            org_id=org_id, project_id=project_id,
            name=data.name.strip(), kind=kind, description=data.description,
            secret_encrypted=encrypt_value(json.dumps(payload)),
        )
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        log.infox("Azure profile aangemaakt", profile_id=row.id, kind=kind, project_id=project_id)
        return row

    def update(self, profile_id: int, data: AzureProfileUpdate) -> AzureProfile:
        row = self.get_or_404(profile_id)
        if data.name is not None:
            row.name = data.name.strip()
        if data.description is not None:
            row.description = data.description
        # Re-set the secret only when new secret input is supplied.
        if any(v is not None for v in (data.files, data.tenant_id, data.client_id,
                                       data.client_secret, data.token)):
            payload = self._payload_from_input(row.kind, data)
            row.secret_encrypted = encrypt_value(json.dumps(payload))
            row.identity_json = None  # stale after a secret change
        self.db.commit()
        self.db.refresh(row)
        log.infox("Azure profile bijgewerkt", profile_id=row.id)
        return row

    def delete(self, profile_id: int) -> None:
        row = self.get_or_404(profile_id)
        self.db.delete(row)
        self.db.commit()
        log.infox("Azure profile verwijderd", profile_id=profile_id)

    # ------------------------------------------------------- capture / verify
    def capture_from_host(self, *, name: str, description: Optional[str] = None,
                          org_id: Optional[int] = None, project_id: Optional[str] = None) -> AzureProfile:
        """Snapshot the CURRENT host az-login (~/.azure) into a new msal_bundle
        profile, so the active `az login` becomes a reusable, encrypted profile."""
        import os
        from pathlib import Path
        host_dir = Path(os.environ.get("AZURE_CONFIG_DIR", Path.home() / ".azure"))
        files: Dict[str, str] = {}
        for fname in AZ_BUNDLE_FILES:
            fp = host_dir / fname
            if fp.exists():
                try:
                    files[fname] = fp.read_text(encoding="utf-8")
                except Exception:  # noqa: BLE001
                    pass
        if not files.get("msal_token_cache.json") or not files.get("azureProfile.json"):
            raise HTTPException(status_code=400, detail=(
                "No host az-session found. Log in on the host (Azure Login) first."))
        data = AzureProfileCreate(name=name, kind="msal_bundle", description=description, files=files)
        return self.create(data, org_id=org_id, project_id=project_id)

    async def verify(self, profile_id: int) -> Dict[str, Any]:
        """Resolve the profile's identity (tenant/account/appid) without exposing
        the secret. Caches the result on the row."""
        row = self.get_or_404(profile_id)
        payload = self._decrypt(row)
        identity: Dict[str, Any] = {"kind": row.kind}
        if row.kind == "bearer":
            claims = _decode_jwt_claims(payload.get("token") or "")
            identity.update({k: claims.get(k) for k in ("tid", "upn", "appid", "aud", "name") if claims.get(k)})
            if claims.get("error"):
                identity["error"] = claims["error"]
        elif row.kind == "service_principal":
            identity.update({"tenant_id": payload.get("tenant_id"), "client_id": payload.get("client_id")})
            try:
                from services.transfer.onelake_fabric import identity as az_identity
                res = az_identity(payload)  # mints a storage-scope token + decodes it
                identity.update({k: v for k, v in res.items() if k != "ok"})
            except Exception as exc:  # noqa: BLE001 — verify is best-effort
                identity["error"] = f"could not mint SP token: {exc}"
        else:  # msal_bundle → read azureProfile.json (no token minting needed)
            try:
                prof = json.loads(payload.get("azureProfile.json") or "{}")
                subs = prof.get("subscriptions") or []
                active = next((s for s in subs if s.get("isDefault")), (subs[0] if subs else {}))
                user = (active.get("user") or {})
                identity.update({
                    "account": user.get("name"), "tenant_id": active.get("tenantId"),
                    "subscription": active.get("name"), "subscription_id": active.get("id"),
                })
            except Exception as exc:  # noqa: BLE001
                identity["error"] = f"could not parse azureProfile.json: {exc}"
        row.identity_json = json.dumps(identity)
        self.db.commit()
        return identity

    # ------------------------------------------------------------------ sync
    async def sync(self, profile_id: int, *, target: str, playground_id: Optional[str] = None,
                   az_dir: str = "/root/.azure", project_id: Optional[str] = None) -> Dict[str, Any]:
        row = self.get_or_404(profile_id)
        payload = self._decrypt(row)
        if target == "host":
            return await self._sync_to_host(row, payload)
        if target == "playground":
            if not playground_id:
                raise HTTPException(status_code=400, detail="playground_id is required for a playground sync.")
            return await self._sync_to_playground(row, payload, playground_id, az_dir, project_id)
        raise HTTPException(status_code=400, detail="target must be 'host' or 'playground'.")

    async def _sync_to_host(self, row: AzureProfile, payload: Dict[str, Any]) -> Dict[str, Any]:
        from services.assistants.ask_job_callbacks import az_login_service
        if row.kind == "msal_bundle":
            res = az_login_service.import_token_files(
                msal_token_cache=payload["msal_token_cache.json"],
                azure_profile=payload["azureProfile.json"],
                service_principal_entries=payload.get("service_principal_entries.json"),
            )
            return {"ok": True, "target": "host", "detail": res}
        if row.kind == "service_principal":
            res = await az_login_service.start_service_principal(
                tenant_id=payload["tenant_id"], client_id=payload["client_id"],
                client_secret=payload["client_secret"])
            return {"ok": True, "target": "host", "detail": res}
        raise HTTPException(status_code=400, detail=(
            "A 'bearer' profile cannot be synced to the host az-session (it is not "
            "a login). Use it as a stored credential instead."))

    async def _sync_to_playground(self, row: AzureProfile, payload: Dict[str, Any],
                                  playground_id: str, az_dir: str,
                                  project_id: Optional[str]) -> Dict[str, Any]:
        if row.kind != "msal_bundle":
            raise HTTPException(status_code=400, detail=(
                "Only an 'msal_bundle' profile can be synced into a playground "
                "(the ~/.azure token files). For a service principal, run "
                "`az login --service-principal` inside the playground instead."))
        from services.playground.playground_service import PlaygroundService
        files = {k: v for k, v in payload.items() if k in AZ_BUNDLE_FILES}
        res = await PlaygroundService(self.db).az_login(
            playground_id, project_id=project_id, az_dir=az_dir, files=files)
        return {"ok": bool(res.get("ok")), "target": "playground", "detail": res}
