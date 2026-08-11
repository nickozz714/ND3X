"""Twee-kanaal / trusted sink: als de data-guard output tegenhoudt voor het model,
blijft de VOLLEDIGE uitkomst beschikbaar voor de gebruiker — weggeschreven naar een
bestand in de playground. Het model krijgt alleen de verwijzing, niet de inhoud."""
from __future__ import annotations

import asyncio
import types

import pytest

from services.mcp.builtin_mcp_client import BuiltinMCPClient


class _FakeSvc:
    def __init__(self):
        self.written = []

    def get(self, pid, **kw):
        # data_guard + llm_guard uit → we testen alleen de guard/sink-plumbing;
        # de guard wordt hier via monkeypatch geforceerd.
        return types.SimpleNamespace(id=pid, data_guard=True, llm_guard=False)

    async def exec_command(self, pid, command, timeout=60):
        # "rauwe" waarde-onthullende output
        return {"output": "carrier\nPostNL\nDHL\nDPD", "exit_code": 0}

    async def write_file(self, pid, path, content, **kw):
        self.written.append((path, content))
        return {"ok": True, "path": path, "bytes": len(content)}


@pytest.fixture()
def client(monkeypatch):
    svc = _FakeSvc()
    # PlaygroundService(db) → onze fake
    monkeypatch.setattr("services.playground.playground_service.PlaygroundService",
                        lambda db: svc)
    # SessionLocal → dummy contextloze db
    monkeypatch.setattr("db.database.SessionLocal", lambda: types.SimpleNamespace(close=lambda: None))
    c = BuiltinMCPClient(az_login_service=None, db_factory=lambda: None)
    return c, svc


def test_guarded_output_is_written_to_trusted_sink(client, monkeypatch):
    c, svc = client
    res = asyncio.run(c._playground_exec("pg-1", "SELECT DISTINCT carrier FROM parcel", timeout=60))
    # Het model krijgt de guard-melding + een verwijzing, NIET de rauwe waarden.
    assert "PostNL" not in res["stdout"]
    assert "nd3x-data/result_" in res["stdout"]
    assert res.get("data_sink", "").startswith("/workspace/nd3x-data/result_")
    # De VOLLEDIGE rauwe output is voor de gebruiker weggeschreven.
    assert svc.written and "PostNL" in svc.written[0][1]


def test_counting_safe_output_passes_and_is_not_sinked(client):
    c, svc = client
    # Een telling-veilige query komt gewoon door; geen sink.
    async def _count(pid, command, timeout=60):
        return {"output": "5", "exit_code": 0}
    svc.exec_command = _count
    res = asyncio.run(c._playground_exec("pg-1", "SELECT COUNT(DISTINCT carrier) FROM parcel", timeout=60))
    assert res["stdout"] == "5"
    assert "data_sink" not in res
    assert svc.written == []
