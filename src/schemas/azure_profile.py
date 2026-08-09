from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field

from models.azure_profile import AZURE_PROFILE_KINDS, AZURE_SYNC_TARGETS


class AzureProfileCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    kind: str = "msal_bundle"
    description: Optional[str] = None
    # Secret inputs (write-only) — provide the set matching `kind`:
    #  msal_bundle       → files={"msal_token_cache.json": "...", "azureProfile.json": "..."}
    #  service_principal → tenant_id + client_id + client_secret
    #  bearer            → token
    files: Optional[Dict[str, str]] = None
    tenant_id: Optional[str] = None
    client_id: Optional[str] = None
    client_secret: Optional[str] = None
    token: Optional[str] = None


class AzureProfileUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = None
    # Re-set the secret (only when provided; otherwise the stored one is kept).
    files: Optional[Dict[str, str]] = None
    tenant_id: Optional[str] = None
    client_id: Optional[str] = None
    client_secret: Optional[str] = None
    token: Optional[str] = None


class AzureProfileRead(BaseModel):
    id: int
    name: str
    kind: str
    description: Optional[str] = None
    org_id: Optional[int] = None
    project_id: Optional[str] = None
    # True when an encrypted secret is stored — the value itself is never returned.
    has_secret: bool = False
    # Cached, non-secret identity (tenant/account/appid/subscription) from a verify.
    identity: Optional[Dict[str, Any]] = None
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class AzureProfileSyncRequest(BaseModel):
    target: str = Field(..., description=f"one of {AZURE_SYNC_TARGETS}")
    playground_id: Optional[str] = None          # required when target == "playground"
    az_dir: str = "/root/.azure"                  # container dir for a playground sync


VALID_KINDS = AZURE_PROFILE_KINDS
VALID_TARGETS = AZURE_SYNC_TARGETS
