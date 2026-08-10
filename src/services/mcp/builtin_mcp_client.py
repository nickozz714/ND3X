"""
services/mcp/builtin_mcp_client.py  (uitgebreid met internal tools)
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from fastapi.encoders import jsonable_encoder

from component.logging import get_logger
from services.shell.az_login_service import AzLoginService
from services.shell.shell_exec_service import exec_command, exec_script
from services.builtin.internal_tool_registry import internal_tool_registry

log = get_logger(__name__)

_STATIC_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "system__az_login",
        "title": "Azure Login",
        "description": (
            "Start een Azure device code login flow. Retourneert een URL en code. "
            "Poll daarna system__az_login_status om te controleren of de login geslaagd is."
        ),
        "inputSchema": {"type": "object", "properties": {}, "required": []},
        "outputSchema": None, "annotations": {}, "meta": {},
        "tags": ["system", "auth"], "fastmcp": {},
    },
    {
        "name": "system__az_login_status",
        "title": "Azure Login Status",
        "description": "Controleer de status van een lopende az login flow. Retourneert status: idle | pending | authenticated | failed.",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
        "outputSchema": None, "annotations": {}, "meta": {},
        "tags": ["system", "auth"], "fastmcp": {},
    },
    {
        "name": "system__shell_exec",
        "title": "Shell Exec",
        "description": "Voer een los bash commando uit in de container en retourneer stdout, stderr en exit_code.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Het bash commando om uit te voeren"},
                "timeout": {"type": "number", "description": "Timeout in seconden (standaard 60)"},
            },
            "required": ["command"],
        },
        "outputSchema": None, "annotations": {}, "meta": {},
        "tags": ["system", "shell"], "fastmcp": {},
    },
]


def _script_to_tool(script) -> Dict[str, Any]:
    parameters = script.parameters or []
    return {
        "name": f"shell__{script.slug}",
        "title": script.name,
        "description": script.description or f"Voer script '{script.slug}' uit",
        "inputSchema": {
            "type": "object",
            "properties": {p: {"type": "string", "description": p} for p in parameters},
            "required": parameters,
        },
        "outputSchema": None, "annotations": {}, "meta": {"slug": script.slug},
        "tags": ["shell"], "fastmcp": {},
        "raw": {"slug": script.slug, "parameters": parameters},
    }


def _ok(data: Any) -> Dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(jsonable_encoder(data), ensure_ascii=False)}],
        "isError": False,
    }


def _err(message: str) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


class BuiltinMCPClient:
    def __init__(self, az_login_service: AzLoginService, db_factory):
        self._az = az_login_service
        self._db_factory = db_factory
        log.debugx("BuiltinMCPClient aangemaakt")

    def _load_script_tools(self) -> List[Dict[str, Any]]:
        from repository.shell_script_repository import ShellScriptRepository
        db = self._db_factory()
        try:
            return [_script_to_tool(s) for s in ShellScriptRepository(db).get_all(only_enabled=True)]
        finally:
            db.close()

    def _all_tools(self) -> List[Dict[str, Any]]:
        return (
            _STATIC_TOOLS
            + self._load_script_tools()
            + internal_tool_registry.list_tools()
        )

    async def list_tools(self) -> List[Dict[str, Any]]:
        return self._all_tools()

    async def list_tools_listing(
        self,
        *,
        name_contains: Optional[str] = None,
        tag: Optional[str] = None,
    ) -> Dict[str, Any]:
        items = self._all_tools()
        if name_contains:
            needle = name_contains.lower().strip()
            items = [t for t in items if needle in (t.get("name") or "").lower()]
        if tag:
            items = [t for t in items if tag in (t.get("tags") or [])]
        return {
            "count": len(items),
            "tools": items,
            "tool_names": [t["name"] for t in items if t.get("name")],
            "by_name": {t["name"]: t for t in items if t.get("name")},
        }

    async def get_tool(self, name: str) -> Optional[Dict[str, Any]]:
        listing = await self.list_tools_listing()
        return listing.get("by_name", {}).get(name)

    async def call(self, tool: str, args: Dict[str, Any]) -> Any:
        log.infox("BuiltinMCPClient call", tool=tool, arg_keys=list(args.keys()) if isinstance(args, dict) else None)

        if tool == "system__az_login":
            try:
                return _ok(await self._az.start_device_code())
            except Exception as err:
                return _err(str(err))

        if tool == "system__az_login_status":
            return _ok(self._az.get_status())

        if tool == "system__shell_exec":
            command = (args or {}).get("command")
            if not command:
                return _err("`command` is verplicht")
            # Playground-gebonden run (fase 2): het commando draait IN de
            # container — de host is dan bewust onbereikbaar. Output passeert de
            # data-egress-guard voordat het richting het model gaat.
            from services.playground.execution_context import active_playground_id
            pg_id = active_playground_id()
            if pg_id:
                try:
                    return _ok(await self._playground_exec(
                        pg_id, command, timeout=float((args or {}).get("timeout") or 60)))
                except Exception as err:
                    return _err(str(err))
            try:
                return _ok(await exec_command(command, timeout=float((args or {}).get("timeout") or 60)))
            except Exception as err:
                return _err(str(err))

        if tool.startswith("shell__"):
            # Host-specifieke scripts zijn in een playground-gebonden run bewust
            # onbereikbaar — de uitvoeringscontext is de container.
            from services.playground.execution_context import active_playground_id as _apid
            if _apid():
                return _err("Dit gesprek is aan een playground gekoppeld: host-scripts zijn "
                            "hier niet beschikbaar. Gebruik system__shell_exec — dat draait "
                            "in de lab-container.")
            return await self._run_script(tool[len("shell__"):], args or {})

        if internal_tool_registry.has_tool(tool):
            try:
                result = await internal_tool_registry.call(tool, args or {})
                return _ok(result)
            except Exception as err:
                log.errorx("Internal tool fout", tool=tool, error=str(err))
                return _err(str(err))

        return _err(f"Onbekende builtin tool: '{tool}'")

    async def _playground_exec(self, playground_id: str, command: str, *, timeout: float) -> Dict[str, Any]:
        """Voer het shell-commando uit in de gebonden playground-container en
        haal de output door de data-guard (klant-/bulkdata blijft binnen)."""
        from db.database import SessionLocal
        from services.playground.data_guard import guard_playground_output
        from services.playground.playground_service import PlaygroundService
        db = SessionLocal()
        try:
            svc = PlaygroundService(db)
            p = svc.get(playground_id)
            result = await svc.exec_command(playground_id, command, timeout=timeout)
            guard_on = bool(getattr(p, "data_guard", True))
            # Laag 1-3 (regels + provenance + record-detectie + taint): harde vloer.
            guarded = guard_playground_output(
                result, enabled=guard_on, command=command, playground_id=playground_id)
            # Spoor B — lokale-model-tweedecheck: alleen als de regels toestaan
            # (het zekere is al geblokkeerd) én deze playground llm_guard aan heeft
            # (default aan). Vangt de subtiele aggregatie-staart die tekstregels
            # niet zien. Lokaal → geen lek.
            if guard_on and bool(getattr(p, "llm_guard", True)) and not guarded.get("guarded"):
                from services.playground.data_guard_llm import llm_second_opinion
                verdict = await llm_second_opinion(guarded.get("output") or "", db=db)
                if verdict is not None and not verdict.get("allowed", True):
                    from services.playground.data_guard import GUARD_MESSAGE
                    reason = verdict.get("reason") or "lokaal model: vertrouwelijke data"
                    guarded = {**result, "output": GUARD_MESSAGE.format(reason=reason),
                               "guarded": True, "guard_reason": reason,
                               "guard_facts": {**(guarded.get("guard_facts") or {}),
                                               "llm_blocked": True, "llm_reason": reason}}
            # Twee-kanaal / trusted sink: is er output tegengehouden voor het model,
            # dan blijft de VOLLEDIGE uitkomst wél beschikbaar voor de GEBRUIKER —
            # weggeschreven naar een bestand in de playground (blijft in de container,
            # gaat niet naar het model). Het model krijgt alleen de verwijzing.
            data_sink = None
            if guard_on and guarded.get("guarded"):
                raw = result.get("output") or ""
                if raw:
                    from uuid import uuid4
                    data_sink = f"/workspace/nd3x-data/result_{uuid4().hex[:12]}.txt"
                    try:
                        await svc.write_file(playground_id, data_sink, raw)
                        guarded = {**guarded, "output": (guarded.get("output") or "") + (
                            f"\n\nDe volledige uitkomst is voor de GEBRUIKER opgeslagen in "
                            f"{data_sink} (zichtbaar via de lab-bestanden); de inhoud "
                            f"gaat niet naar het model. Verwijs de gebruiker daarheen i.p.v. "
                            f"te proberen de inhoud alsnog te tonen.")}
                    except Exception as werr:  # noqa: BLE001 — sink is best-effort
                        log.warningx("Trusted-sink schrijven mislukt", error=str(werr)[:200])
                        data_sink = None
            # Audit-log (auditbaar, admin-only): leg per exec vast wat het LLM naar
            # de lab stuurde (command) én wat de guard naar het LLM liet vs
            # achterhield. De audit-store is niet model-zichtbaar, dus dit lekt geen
            # klantdata; best-effort — mag de exec nooit breken.
            try:
                import time as _time
                from services.builtin.tools.background_tasks import current_run_thread
                from services.audit_service import AuditService
                _blocked = bool(guarded.get("guarded"))
                _model_out = guarded.get("output") or ""
                _facts = guarded.get("guard_facts") or {}
                _thread = current_run_thread.get() or f"lab-{playground_id}"
                _now = _time.time()
                AuditService().append_event(
                    thread_id=_thread, turn_id=0, seq=int((_now % 1) * 1_000_000),
                    type="lab_guard_exec",
                    level="warn" if _blocked else "info",
                    summary=(f"lab {'BLOCKED' if _blocked else 'allowed'} "
                             f"[{_facts.get('gov_class', '?')}]: {command[:80]}"),
                    data={
                        "playground_id": playground_id,
                        "org_id": getattr(p, "org_id", None),
                        "project_id": getattr(p, "project_id", None),
                        "guard_enabled": guard_on,
                        "command": command,                        # LLM -> lab
                        "exit_code": result.get("exit_code"),
                        "blocked": _blocked,
                        "guard_reason": guarded.get("guard_reason"),
                        "guard_facts": _facts,                     # provenance/class/taint/bytes
                        "data_sink": data_sink,                    # pointer naar achtergehouden output
                        "model_output_bytes": len(_model_out),     # Guard -> LLM (grootte)
                        "model_output_preview": _model_out[:2000], # Guard -> LLM (preview)
                        "raw_output_bytes": len(result.get("output") or ""),
                    },
                    ts=_now,
                )
            except Exception as _aerr:  # noqa: BLE001 — audit mag exec nooit breken
                log.warningx("Lab guard-audit schrijven mislukt", error=str(_aerr)[:200])
            # Zelfde vorm als de host-executor zodat de agent niets merkt.
            return {
                "stdout": guarded.get("output") or "",
                "stderr": "",
                "returncode": guarded.get("exit_code", 0),
                "playground_id": playground_id,
                **({"data_guard": guarded.get("guard_reason")} if guarded.get("guarded") else {}),
                **({"data_sink": data_sink} if data_sink else {}),
            }
        finally:
            db.close()

    async def _run_script(self, slug: str, args: Dict[str, str]) -> Dict[str, Any]:
        from repository.shell_script_repository import ShellScriptRepository
        db = self._db_factory()
        try:
            script = ShellScriptRepository(db).get_by_slug(slug)
            if not script:
                return _err(f"Script '{slug}' niet gevonden")
            if not script.is_enabled:
                return _err(f"Script '{slug}' is uitgeschakeld")
            try:
                return _ok(await exec_script(
                    script=script.script,
                    parameters=script.parameters or [],
                    env_defaults=script.env or {},
                    args=args,
                ))
            except ValueError as err:
                return _err(str(err))
            except Exception as err:
                log.errorx("Script uitvoering mislukt", slug=slug, error=str(err))
                return _err(f"Script uitvoering mislukt: {err}")
        finally:
            db.close()