"""Azure Profiles: encrypted multi-profile store + verify + sync to host/playground.
Secrets are Fernet-encrypted at rest, never returned; sync reuses the az-login
machinery (host import / playground exec-stdin)."""
from __future__ import annotations

import asyncio
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# Provide a Fernet key for utils.crypto before it is used.
from component.config import settings as _settings
if not getattr(_settings, "MAIL_SECRET_KEY", None):
    from cryptography.fernet import Fernet
    _settings.MAIL_SECRET_KEY = Fernet.generate_key().decode()

import models.azure_profile as apm
from schemas.azure_profile import AzureProfileCreate, AzureProfileUpdate
from services.azure_profile_service import AzureProfileService


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:")
    apm.AzureProfile.__table__.create(bind=engine)
    s = sessionmaker(bind=engine)()
    try:
        yield s
    finally:
        s.close()


def _bundle(**over):
    return {"msal_token_cache.json": "{\"cache\":1}", "azureProfile.json":
            json.dumps({"subscriptions": [{"isDefault": True, "name": "Sub", "id": "sub-1",
                                           "tenantId": "tid-1", "user": {"name": "me@corp.com"}}]}), **over}


def test_create_encrypts_and_hides_secret(db):
    svc = AzureProfileService(db)
    row = svc.create(AzureProfileCreate(name="Klant A", kind="msal_bundle", files=_bundle()),
                     org_id=1, project_id="proj-1")
    # Stored encrypted, not plaintext.
    assert row.secret_encrypted and "msal_token_cache" not in row.secret_encrypted
    d = svc.to_dict(row)
    assert d["has_secret"] is True and "secret" not in d and "files" not in d
    # Round-trips on decrypt.
    assert svc._decrypt(row)["azureProfile.json"]


def test_bundle_requires_core_files(db):
    svc = AzureProfileService(db)
    with pytest.raises(Exception):
        svc.create(AzureProfileCreate(name="X", kind="msal_bundle",
                                      files={"azureProfile.json": "{}"}), org_id=1, project_id="p")


def test_service_principal_and_bearer_kinds(db):
    svc = AzureProfileService(db)
    sp = svc.create(AzureProfileCreate(name="SP", kind="service_principal",
                    tenant_id="t", client_id="c", client_secret="s"), org_id=1, project_id="p")
    assert svc._decrypt(sp) == {"tenant_id": "t", "client_id": "c", "client_secret": "s"}
    with pytest.raises(Exception):
        svc.create(AzureProfileCreate(name="bad-sp", kind="service_principal", tenant_id="t"),
                   org_id=1, project_id="p")
    br = svc.create(AzureProfileCreate(name="B", kind="bearer", token="abc"), org_id=1, project_id="p")
    assert svc._decrypt(br) == {"token": "abc"}


def test_list_default_open_inheritance(db):
    svc = AzureProfileService(db)
    svc.create(AzureProfileCreate(name="org-wide", kind="bearer", token="x"), org_id=1, project_id=None)
    svc.create(AzureProfileCreate(name="proj", kind="bearer", token="y"), org_id=1, project_id="p1")
    svc.create(AzureProfileCreate(name="other", kind="bearer", token="z"), org_id=1, project_id="p2")
    names = {p.name for p in svc.list(org_id=1, project_id="p1")}
    assert names == {"org-wide", "proj"}  # p2's row is not visible in p1


def test_update_reencrypts_only_when_secret_given(db):
    svc = AzureProfileService(db)
    row = svc.create(AzureProfileCreate(name="B", kind="bearer", token="one"), org_id=1, project_id="p")
    before = row.secret_encrypted
    row = svc.update(row.id, AzureProfileUpdate(description="note"))
    assert row.secret_encrypted == before and row.description == "note"
    row = svc.update(row.id, AzureProfileUpdate(token="two"))
    assert row.secret_encrypted != before and svc._decrypt(row) == {"token": "two"}


def test_verify_bearer_decodes_identity(db):
    svc = AzureProfileService(db)
    # Minimal JWT: header.payload.sig with tid+upn claims.
    import base64
    def b64(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    tok = f"{b64({'alg':'none'})}.{b64({'tid':'tid-9','upn':'user@corp.com','appid':'app-1'})}.sig"
    row = svc.create(AzureProfileCreate(name="B", kind="bearer", token=tok), org_id=1, project_id="p")
    ident = asyncio.run(svc.verify(row.id))
    assert ident["tid"] == "tid-9" and ident["upn"] == "user@corp.com"
    # Cached on the row.
    assert json.loads(svc.get(row.id).identity_json)["appid"] == "app-1"


def test_verify_msal_bundle_reads_profile(db):
    svc = AzureProfileService(db)
    row = svc.create(AzureProfileCreate(name="A", kind="msal_bundle", files=_bundle()), org_id=1, project_id="p")
    ident = asyncio.run(svc.verify(row.id))
    assert ident["account"] == "me@corp.com" and ident["tenant_id"] == "tid-1"
    assert ident["subscription"] == "Sub"


def test_sync_to_host_msal_bundle_imports(db, monkeypatch):
    svc = AzureProfileService(db)
    row = svc.create(AzureProfileCreate(name="A", kind="msal_bundle", files=_bundle()), org_id=1, project_id="p")
    captured = {}
    import services.assistants.ask_job_callbacks as cb
    monkeypatch.setattr(cb.az_login_service, "import_token_files",
                        lambda **kw: captured.update(kw) or {"ok": True, "written": list(kw)})
    res = asyncio.run(svc.sync(row.id, target="host"))
    assert res["ok"] and res["target"] == "host"
    assert captured["msal_token_cache"] and captured["azure_profile"]


def test_bearer_cannot_sync_to_host(db):
    svc = AzureProfileService(db)
    row = svc.create(AzureProfileCreate(name="B", kind="bearer", token="t"), org_id=1, project_id="p")
    with pytest.raises(Exception):
        asyncio.run(svc.sync(row.id, target="host"))


def test_sync_to_playground_pushes_bundle(db, monkeypatch):
    svc = AzureProfileService(db)
    row = svc.create(AzureProfileCreate(name="A", kind="msal_bundle", files=_bundle()), org_id=1, project_id="p")
    seen = {}

    async def fake_az_login(self, playground_id, *, project_id=None, az_dir="/root/.azure", files=None):
        seen.update({"pg": playground_id, "az_dir": az_dir, "files": files})
        return {"ok": True, "az_dir": az_dir, "written": list(files or {})}

    import services.playground.playground_service as pgs
    monkeypatch.setattr(pgs.PlaygroundService, "az_login", fake_az_login)
    res = asyncio.run(svc.sync(row.id, target="playground", playground_id="pg-1", az_dir="/root/.azure", project_id="p"))
    assert res["ok"] and res["target"] == "playground"
    assert seen["pg"] == "pg-1" and "msal_token_cache.json" in seen["files"]


def test_sp_cannot_sync_to_playground(db):
    svc = AzureProfileService(db)
    row = svc.create(AzureProfileCreate(name="SP", kind="service_principal",
                    tenant_id="t", client_id="c", client_secret="s"), org_id=1, project_id="p")
    with pytest.raises(Exception):
        asyncio.run(svc.sync(row.id, target="playground", playground_id="pg-1"))
