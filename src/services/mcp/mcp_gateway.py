"""
services/mcp/mcp_gateway.py

An MCP server that re-exposes ND3X's OWN tools (builtin tools like the board, and
every enabled MCP server such as Fabric) to the autonomous Claude Code CLI engine
in a workflow. ND3X stays the source of truth and the auth owner: the gateway
lists tools from the DB registry and delegates every call back to the MAIN server
(over a loopback HTTP endpoint, authenticated with an in-process shared secret) —
because stdio-backed tools like Fabric/OneLake, and their Azure session, are booted
subprocesses that live only in the main process. Execution therefore happens once,
where the runtime and auth actually are. (Without the delegation env the handler
falls back to executing locally — used by tests.)

Transport to the CLI is **stdio**: the CLI spawns this module as a subprocess and
talks over stdin/stdout (`--mcp-config` with a `command` entry). It runs on the
back-end host and reuses the same DB config (SessionLocal) for LISTING tools, so
it sees exactly the tools the agent sees.

Web tools are excluded on purpose — the CLI has its own WebSearch/WebFetch, so
routing those back through ND3X would be a wasted hop.
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, List, Optional

from component.logging import get_logger

log = get_logger(__name__)

# Builtin tool names the CLI does better itself — don't re-expose (wasted hop).
_EXCLUDED_TOOL_NAMES = {"web_search", "web_fetch"}

# The MCP server name the CLI sees; tools show up as mcp__nd3x__<tool>.
SERVER_NAME = "nd3x"


async def _execute_tool(tool_id: int, args: Dict[str, Any]) -> Any:
    """Run one tool. When delegation env is set (the normal case), call back into
    the main server so stdio-backed tools (Fabric/OneLake) and their Azure session
    run there. Otherwise execute locally in this process (non-delegated / tests)."""
    url = os.environ.get("ND3X_INTERNAL_URL")
    token = os.environ.get("ND3X_INTERNAL_TOKEN")
    if url and token:
        return await _delegate_execute(url, token, tool_id, args)
    from db.database import SessionLocal
    from services.mcp.tool_execution_service import ToolExecutionService as _TES
    with SessionLocal() as call_db:
        return await _TES(call_db).execute_tool(tool_id, args)


async def _execute_builtin(tool_name: str, args: Dict[str, Any]) -> Any:
    """Run a STATIC builtin (system__shell_exec) via the main server so the
    playground routing + data-egress-guard apply. Delegation is required — a
    non-delegated gateway has no shared builtin client/guard."""
    url = os.environ.get("ND3X_INTERNAL_URL")
    token = os.environ.get("ND3X_INTERNAL_TOKEN")
    if url and token:
        return await _delegate_execute(url, token, None, args, tool_name=tool_name)
    from db.database import SessionLocal
    from services.assistants.ask_job_callbacks import builtin_mcp_client
    if builtin_mcp_client is None:
        raise RuntimeError("builtin client unavailable")
    with SessionLocal():
        return await builtin_mcp_client.call(tool_name, args)


async def _delegate_execute(url: str, token: str, tool_id: Optional[int], args: Dict[str, Any],
                            *, tool_name: Optional[str] = None) -> Any:
    """POST the tool call to the main server's internal execute endpoint.
    ``tool_name`` addresses a static builtin (e.g. system__shell_exec) instead
    of a DB tool id. The playground binding (set in the gateway env) rides along
    so the main server runs it in the container + through the data-guard."""
    import httpx
    endpoint = url.rstrip("/") + "/api/internal/mcp/execute"
    body: Dict[str, Any] = {"args": args}
    if tool_name:
        body["tool_name"] = tool_name
    else:
        body["tool_id"] = tool_id
    _pg = os.environ.get("ND3X_GATEWAY_PLAYGROUND")
    if _pg:
        body["playground_id"] = _pg
    async with httpx.AsyncClient(timeout=300.0) as client:
        resp = await client.post(
            endpoint,
            headers={"X-ND3X-Internal-Token": token},
            json=body,
        )
    resp.raise_for_status()
    data = resp.json()
    return data.get("result") if isinstance(data, dict) else data


def _tool_to_schema(argument: Any) -> Dict[str, Any]:
    """A DB tool's `argument` is its JSON input schema; normalize to an object
    schema FastMCP accepts."""
    if isinstance(argument, dict) and argument.get("type") == "object":
        return argument
    if isinstance(argument, dict) and "properties" in argument:
        return {"type": "object", **argument}
    return {"type": "object", "properties": {}}


def _skill_scoped_tool_ids(db) -> Dict[int, set]:
    """tool_id → the ENABLED skill names it is linked to (via skill_tool). Tools
    that appear here are "skill-scoped": exposed only when one of their skills is
    selected for the turn. Tools without links stay always-on."""
    from models.skill import Skill
    from models.skill_tool import SkillTool

    out: Dict[int, set] = {}
    rows = (db.query(SkillTool, Skill)
            .join(Skill, Skill.id == SkillTool.skill_id)
            .filter(SkillTool.is_enabled == True,  # noqa: E712
                    Skill.is_enabled == True)      # noqa: E712
            .all())
    for link, skill in rows:
        if skill.name:
            out.setdefault(link.tool_id, set()).add(skill.name)
    return out


def _selected_skills_from_env() -> Optional[set]:
    """The turn's selected skills, passed by the parent via ND3X_GATEWAY_SKILLS
    (comma-separated). Absent → None → no filtering (legacy: expose everything);
    present-but-empty → filter to always-on tools only."""
    raw = os.environ.get("ND3X_GATEWAY_SKILLS")
    if raw is None:
        return None
    return {s.strip() for s in raw.split(",") if s.strip()}


def _playground_allowlist(db) -> tuple[set, set, set]:
    """Per-playground allowlist (ND3X_GATEWAY_PLAYGROUND): externe MCP-servers
    (slugs) + tools (namen) die bij binding tóch zijn toegestaan, plus de skills
    (namen) waartoe deze lab is beperkt. Leeg = default (mcp/tools: volledig
    uitgekleed; skills: geen extra restrictie bovenop de turn-selectie)."""
    pg_id = os.environ.get("ND3X_GATEWAY_PLAYGROUND")
    if not pg_id:
        return (set(), set(), set())
    try:
        from models.playground import Playground
        p = db.get(Playground, pg_id)
        if p is None:
            return (set(), set(), set())
        allow_mcp = {str(s).strip().lower() for s in (getattr(p, "allowed_mcp", None) or [])}
        allow_tools = {str(t).strip() for t in (getattr(p, "allowed_tools", None) or [])}
        allow_skills = {str(s).strip() for s in (getattr(p, "allowed_skills", None) or [])}
        return (allow_mcp, allow_tools, allow_skills)
    except Exception as exc:  # noqa: BLE001 — allowlist mag de gateway nooit breken
        log.warningx("gateway: allowlist lezen mislukt", error=str(exc))
        return (set(), set(), set())


def _list_gateway_tools(db, selected_skills: Optional[set] = None,
                        playground_bound: bool = False) -> List[Any]:
    """Enabled DB tools whose server is enabled, minus the excluded web tools.
    Each becomes one MCP tool that calls back into ToolExecutionService.

    ``selected_skills`` scopes skill-linked tools to the turn: a tool linked to
    one or more skills is only exposed when one of those skills was selected
    (None = no filtering — legacy behaviour for callers that don't pass skills).
    Unlinked tools are always exposed.

    ``playground_bound`` — when the run is bound to a playground, EXTERNAL
    MCP-server tools (server_type http/sse/stdio, e.g. Fabric) are NOT exposed:
    they run host-side with the HOST identity and their output bypasses the
    data-egress-guard. In a bound chat all work must run in the container
    (system__shell_exec, added separately) using the synced Azure profile — so
    only builtin/internal tools are offered here. Also drops the builtin
    ``system__shell_exec`` DB tool: the static container-shell in build_server is
    the authoritative one when bound."""
    from fastmcp.tools.tool import FunctionTool
    from services.mcp.tool_execution_service import ToolExecutionService  # noqa: F401
    from repository.tool_repository import ToolRepository

    allow_mcp, allow_tools, allow_skills = (
        _playground_allowlist(db) if playground_bound else (set(), set(), set()))

    # Per-lab skill-restrictie: beperk de turn-skills tot wat deze lab toestaat.
    # Leeg allow_skills = geen extra restrictie (turn-selectie blijft leidend).
    effective_skills = selected_skills
    if playground_bound and allow_skills:
        effective_skills = (set(allow_skills) if selected_skills is None
                            else set(selected_skills) & set(allow_skills))

    skill_scoped: Dict[int, set] = {}
    if effective_skills is not None:
        try:
            skill_scoped = _skill_scoped_tool_ids(db)
        except Exception as exc:  # noqa: BLE001 — filtering must never break the gateway
            log.warningx("gateway: skill-scoping overslaan", error=str(exc))
            skill_scoped = {}

    tools = ToolRepository(db).get_all_with_relations(skip=0, limit=2000)
    out: List[Any] = []
    for t in tools:
        if not getattr(t, "is_enabled", True):
            continue
        server = getattr(t, "mcp_server", None)
        if server is not None and not getattr(server, "is_enabled", True):
            continue
        # Playground-gebonden: geen EXTERNE host-side MCP-tools (Fabric e.d.) —
        # die draaien met de host-identiteit en buiten de container/guard om —
        # TENZIJ ze via de per-playground allowlist expliciet zijn toegestaan.
        if playground_bound and server is not None \
                and str(getattr(server, "server_type", "")).lower() in ("http", "sse", "stdio"):
            _slug = str(getattr(server, "slug", "") or "").lower()
            _tname = (t.name or "").strip()
            _server_ok = _slug in allow_mcp
            _tool_ok = _tname in allow_tools
            if not (_server_ok or _tool_ok):
                continue
            # Server toegestaan maar een tool-allowlist ingesteld → beperk tot die tools.
            if _server_ok and allow_tools and _tname not in allow_tools:
                continue
        name = (t.name or "").strip()
        if not name or name in _EXCLUDED_TOOL_NAMES:
            continue
        # De container-shell wordt bij binding als statische tool aangeboden
        # (build_server) — de DB-variant hier zou host-side draaien.
        if playground_bound and name == "system__shell_exec":
            continue
        if effective_skills is not None:
            linked = skill_scoped.get(t.id)
            if linked and not (linked & effective_skills):
                continue  # skill-scoped tool whose skills weren't selected/allowed
        tool_id = t.id
        server_name = getattr(server, "name", None)

        def _make_handler(_tool_id: int):
            async def _handler(**kwargs: Any) -> Any:
                return await _execute_tool(_tool_id, kwargs or {})
            return _handler

        out.append(FunctionTool(
            name=name,
            description=(t.description or name)[:1024],
            parameters=_tool_to_schema(t.argument),
            fn=_make_handler(tool_id),
            meta={"nd3x_tool_id": tool_id, "nd3x_server": server_name},
        ))
    return out


def _route_logging_to_stderr() -> None:
    """stdio MCP uses stdout for the JSON-RPC stream — any log line there
    corrupts the protocol. Send all ND3X logging to stderr instead.

    ND3X loggers take their stream from LoggerConfig's default at construction
    and are cached. So: flip the default (covers every logger built from here
    on, including ones created lazily during tool execution) and reconfigure the
    already-cached loggers (which rebuild from that now-stderr default)."""
    import logging as _logging

    try:
        import component.logging as _clog
        _clog.LoggerConfig.stream = sys.stderr
        try:
            _clog.reconfigure_logging()
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        pass
    # Belt and suspenders: re-point any remaining stdout stream handlers.
    for lg in [_logging.getLogger()] + [
        _logging.getLogger(n) for n in list(_logging.root.manager.loggerDict)
    ]:
        for h in list(getattr(lg, "handlers", []) or []):
            if isinstance(h, _logging.StreamHandler) and getattr(h, "stream", None) is sys.stdout:
                try:
                    h.setStream(sys.stderr)
                except Exception:  # noqa: BLE001
                    pass


def _load_models() -> None:
    """Import every model module so SQLAlchemy can resolve all relationship
    strings (the gateway runs as its own process; a partial registry raises
    KeyError on the first tool query)."""
    for m in (
        "authenticate", "audit", "assistant", "tool", "assistant_tool", "mcp_server",
        "assistant_output_chunk", "system_cognition", "log_entry", "application_settings",
        "skill", "skill_file", "assistant_skill", "skill_tool", "assistant_thread",
        "shell_script", "token_usage", "text_document", "provider", "fabric_data_agent",
        "transfer", "meeting_profile", "slash_command", "secret", "board", "workflow",
    ):
        try:
            __import__(f"models.{m}")
        except Exception:  # noqa: BLE001 — a missing optional model must not break the gateway
            pass


def build_server():
    """Build the FastMCP stdio server with the current ND3X tool set."""
    from fastmcp import FastMCP
    from db.database import SessionLocal

    _route_logging_to_stderr()
    _load_models()
    mcp = FastMCP(name="ND3X Gateway")
    selected = _selected_skills_from_env()
    _pg_bound = bool(os.environ.get("ND3X_GATEWAY_PLAYGROUND"))
    with SessionLocal() as db:
        tools = _list_gateway_tools(db, selected, playground_bound=_pg_bound)
        for tool in tools:
            mcp.add_tool(tool)
    # Statische builtin: de container-shell. Alleen exposen wanneer de run aan
    # een playground gekoppeld is — dan is dit HET pad waarlangs een uitgeklede
    # CLI (zonder eigen Bash) in de container werkt, mét de data-egress-guard.
    # Buiten een playground niet nodig (de CLI heeft dan geen container).
    if os.environ.get("ND3X_GATEWAY_PLAYGROUND"):
        from fastmcp.tools.tool import FunctionTool

        async def _shell_handler(command: str, timeout: float = 60) -> Any:
            return await _execute_builtin("system__shell_exec", {"command": command, "timeout": timeout})

        mcp.add_tool(FunctionTool(
            name="system__shell_exec",
            description=("Voer een bash-commando uit IN de gekoppelde lab-container "
                         "(werkmap /workspace). Output gaat door de ND3X data-egress-guard. "
                         "Dit is het enige uitvoeringspad; er zijn geen eigen shell/file-tools."),
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Het bash-commando"},
                    "timeout": {"type": "number", "description": "Timeout in seconden (standaard 60)"},
                },
                "required": ["command"],
            },
            fn=_shell_handler,
            meta={"nd3x_builtin": "system__shell_exec"},
        ))
    log.infox("MCP gateway (stdio) gebouwd", tool_count=len(tools),
              skill_scoped=selected is not None,
              playground_shell=bool(os.environ.get("ND3X_GATEWAY_PLAYGROUND")))
    return mcp


def mcp_config_for_cli(*, python: str | None = None, cwd: str | None = None,
                       selected_skills: List[str] | None = None,
                       playground_id: str | None = None) -> Dict[str, Any]:
    """The --mcp-config object the workflow engine writes for the CLI. Starts
    this module as a stdio server under the same interpreter + source root.

    ``selected_skills`` (the turn's selected skill names) scopes skill-linked
    tools: the child gateway then only exposes a linked tool when one of its
    skills is in this list. None = no scoping (expose everything, legacy)."""
    py = python or sys.executable
    src_root = cwd or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    # Quiet the child at the source: stdout is the JSON-RPC stream, so keep ND3X
    # logging off it. ERROR level + no DB/file log handler + stderr routing (in
    # main) means no INFO/DEBUG lines can corrupt the protocol.
    env = {
        "PYTHONPATH": src_root,
        "LOG_LEVEL": "ERROR",
        "LOG_DB_ENABLED": "false",
        "LOG_FILE": "",
    }
    if selected_skills is not None:
        env["ND3X_GATEWAY_SKILLS"] = ",".join(s for s in selected_skills if s)
    # Playground-binding: exposeert de container-shell in build_server en laat
    # de tool-execute in de container + door de guard draaien.
    if playground_id:
        env["ND3X_GATEWAY_PLAYGROUND"] = str(playground_id)
    # Delegation target: the child LISTS tools from the DB itself, but EXECUTES
    # them by calling back into this (main) process over HTTP, so stdio-backed
    # tools (Fabric/OneLake) and their Azure session run once, here. Without these
    # two vars the child falls back to executing locally (tests / non-delegated
    # use). HOST 0.0.0.0 means "all interfaces" — the child reaches us on loopback.
    try:
        from component.config import settings as _settings
        from services.mcp.internal_auth import INTERNAL_MCP_TOKEN
        _host = (getattr(_settings, "HOST", "") or "127.0.0.1")
        if _host in ("0.0.0.0", "", "::"):
            _host = "127.0.0.1"
        env["ND3X_INTERNAL_URL"] = f"http://{_host}:{int(getattr(_settings, 'PORT', 8088))}"
        env["ND3X_INTERNAL_TOKEN"] = INTERNAL_MCP_TOKEN
    except Exception:  # noqa: BLE001 — without these the child executes locally
        pass
    # Pass through the DB/config env so the child sees the same registry.
    for k in ("SQLITE_PATH", "SQLITE_URL", "DB_DIALECT", "DB_HOST", "DB_NAME",
              "DB_USER", "DB_PASSWORD", "DB_PORT", "MYSQL_URL", "ND3X_DATA_DIR",
              "NDX_CONFIG", "ANTHROPIC_BASE_URL"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return {
        "mcpServers": {
            SERVER_NAME: {
                "command": py,
                "args": ["-m", "services.mcp.mcp_gateway"],
                "cwd": src_root,
                "env": env,
            }
        }
    }


def main() -> None:
    """stdio entrypoint — the CLI runs `python -m services.mcp.mcp_gateway`."""
    # Ensure src root on path when run as a module from an arbitrary cwd.
    src_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if src_root not in sys.path:
        sys.path.insert(0, src_root)
    _route_logging_to_stderr()
    build_server().run(transport="stdio")


if __name__ == "__main__":
    main()
