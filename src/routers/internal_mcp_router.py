"""Internal endpoint the Claude Code MCP gateway calls to execute a tool.

The gateway subprocess delegates tool execution here (see services/mcp/
internal_auth.py for why) so stdio-backed tools (Fabric/OneLake) and their Azure
session run once, in the main server process. Auth is the in-process shared
secret — NOT user JWT — because the caller is our own gateway child, not a user.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from component.logging import get_logger
from db.database import get_db
from services.mcp.internal_auth import verify_internal_token

log = get_logger(__name__)

router = APIRouter(prefix="/internal/mcp", tags=["internal"])


class InternalToolExecuteRequest(BaseModel):
    # DB-tool op id, OF een statische builtin op naam (bv. system__shell_exec).
    tool_id: Optional[int] = None
    tool_name: Optional[str] = None
    args: Dict[str, Any] = {}
    # Playground-binding van de CLI-run: zet de uitvoeringscontext zodat
    # system__shell_exec in de container draait én door de data-egress-guard gaat.
    playground_id: Optional[str] = None


def require_internal_token(x_nd3x_internal_token: Optional[str] = Header(default=None)) -> None:
    if not verify_internal_token(x_nd3x_internal_token):
        log.warningx("Interne MCP-execute geweigerd: ongeldig token")
        raise HTTPException(status_code=401, detail="invalid internal token")


@router.post("/execute", dependencies=[Depends(require_internal_token)])
async def internal_mcp_execute(
    payload: InternalToolExecuteRequest,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Execute one enabled tool by id in the main-server runtime and return its
    result. Mirrors what the gateway would have done locally, but here the stdio
    process manager + Azure session are actually available."""
    from services.mcp.tool_execution_service import ToolExecutionService
    from services.playground.execution_context import set_active_playground, reset_active_playground

    log.infox("Interne MCP-execute", tool_id=payload.tool_id, tool_name=payload.tool_name,
              arg_keys=list((payload.args or {}).keys()), playground_id=payload.playground_id)

    # Playground-context voor deze request (de gateway-child heeft de contextvar
    # niet): zo draait system__shell_exec in de container + door de data-guard.
    _tok = set_active_playground(payload.playground_id) if payload.playground_id else None
    try:
        if payload.tool_name:
            # Statische builtin (bv. system__shell_exec) — via de gedeelde
            # builtin-client, die de playground-routering + data-guard toepast.
            from services.assistants.ask_job_callbacks import builtin_mcp_client
            if builtin_mcp_client is None:
                raise HTTPException(status_code=503, detail="builtin client unavailable")
            import json as _json
            envelope = await builtin_mcp_client.call(payload.tool_name, payload.args or {})
            if isinstance(envelope, dict) and envelope.get("isError"):
                text = ""
                for part in envelope.get("content") or []:
                    if isinstance(part, dict) and part.get("type") == "text":
                        text = part.get("text") or ""
                        break
                raise HTTPException(status_code=400, detail=text or "tool error")
            # Envelope → binnenste JSON/text als result.
            result: Any = envelope
            if isinstance(envelope, dict):
                for part in envelope.get("content") or []:
                    if isinstance(part, dict) and part.get("type") == "text":
                        try:
                            result = _json.loads(part.get("text") or "")
                        except Exception:  # noqa: BLE001 — geen JSON → ruwe tekst
                            result = part.get("text")
                        break
            return {"ok": True, "result": result}
        result = await ToolExecutionService(db).execute_tool(payload.tool_id, payload.args or {})
    finally:
        if _tok is not None:
            reset_active_playground(_tok)
    return {"ok": True, "result": result}
