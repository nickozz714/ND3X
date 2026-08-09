"""
models/azure_profile.py

Named, reusable Azure identities ("profiles"). Where the host az-login is a
SINGLE global session (~/.azure), a profile is one of MANY: each stores a full
`~/.azure` token bundle, a service-principal, or a bearer token — Fernet-encrypted
at rest — so several Azure identities (e.g. different tenants/customers) can live
side by side and be SYNCED on demand to the ND3X host or into a playground
container.

Secrets are never stored in plaintext, never logged, never returned by the API;
they are decrypted server-side only at the moment of a sync/verify. Org/project
scoped like the other tenant assets (project_id NULL = org-wide).
"""
from __future__ import annotations

from sqlalchemy import Column, DateTime, Integer, String, Text
from sqlalchemy.sql import func

from db.database import Base

# How the identity is carried:
#  - msal_bundle       → the ~/.azure files (msal_token_cache.json + azureProfile.json
#                        + optional service_principal_entries.json); a real login.
#  - service_principal → tenant_id + client_id + client_secret (client-credentials).
#  - bearer            → a raw access token (stored/used as-is; not a login).
AZURE_PROFILE_KINDS = ("msal_bundle", "service_principal", "bearer")

# Where a profile can be synced to.
AZURE_SYNC_TARGETS = ("host", "playground")


class AzureProfile(Base):
    __tablename__ = "azure_profile"

    id = Column(Integer, primary_key=True, index=True)
    org_id = Column(Integer, nullable=True, index=True)      # tenant scope
    project_id = Column(String(128), nullable=True, index=True)  # NULL = org-wide
    name = Column(String(255), nullable=False, index=True)
    kind = Column(String(32), nullable=False, default="msal_bundle")
    # Fernet-encrypted JSON payload; shape depends on kind:
    #   msal_bundle       → {"<az filename>": "<content>", ...}
    #   service_principal → {"tenant_id", "client_id", "client_secret"}
    #   bearer            → {"token": "<access token>"}
    secret_encrypted = Column(Text, nullable=True)
    # Non-secret identity metadata cached from a verify (tenant/upn/appid/subscription).
    identity_json = Column(Text, nullable=True)
    description = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
