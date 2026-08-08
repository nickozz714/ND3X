"""Playground-isolatie: in een aan een playground GEKOPPELD gesprek mag geen
enkele uitvoering op de host gebeuren. shell__* en repo__* (host-git) worden
geblokkeerd met een verwijzing naar de container; system__shell_exec routeert
naar de container. Buiten een binding gedragen ze zich normaal."""
import asyncio

from services.mcp.builtin_mcp_client import BuiltinMCPClient
from services.playground.execution_context import set_active_playground, reset_active_playground


class _FakeAz:
    def get_status(self):
        return {"status": "idle"}


def _client():
    # db_factory wordt niet geraakt door de blokkade-paden.
    return BuiltinMCPClient(_FakeAz(), db_factory=lambda: None)


def test_repo_and_shell_blocked_when_bound():
    client = _client()
    tok = set_active_playground("pg-123")
    try:
        r = asyncio.run(client.call("repo__push", {"repo": "x"}))
        assert r.get("isError") or "error" in r or r.get("ok") is False or "geblokkeerd" in str(r)
        # De melding verwijst naar de container-shell.
        assert "container" in str(r).lower() or "system__shell_exec" in str(r)

        s = asyncio.run(client.call("shell__whatever", {}))
        assert "container" in str(s).lower() or "system__shell_exec" in str(s)
    finally:
        reset_active_playground(tok)


def test_repo_not_blocked_without_binding():
    client = _client()
    set_active_playground(None)
    # Zonder binding valt repo__ door naar de internal registry; onbekende/niet-
    # geregistreerde tool geeft geen "geblokkeerd in playground"-melding.
    r = asyncio.run(client.call("repo__list", {}))
    assert "geblokkeerd" not in str(r).lower()
