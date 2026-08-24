"""Playground-API (docs/PLAYGROUND.md, fase 1): levenscyclus + exec +
bestandsbeheer van de Docker-werkruimtes van het ACTIEVE project. Toegang loopt
via require_project (org-scope, besloten projecten, effectief lidmaatschap);
een playground is alleen bereikbaar binnen zijn eigen project."""
from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect
from sqlalchemy.orm import Session

from authentication.dependencies import require_project, require_user
from component.config import settings
from db.database import get_db
from services.playground.playground_service import PlaygroundService

router = APIRouter(
    prefix="/labs",
    tags=["labs"],
    dependencies=[Depends(require_user)],
)

# Aparte router voor de interactieve terminal: WebSockets kunnen geen
# Authorization-header zetten vanuit de browser, dus auth loopt via een
# token-queryparam die het endpoint zelf valideert (require_user verwacht een
# HTTP Request en kan hier niet als router-dependency draaien).
ws_router = APIRouter(prefix="/labs", tags=["labs"])


def _service(db: Session) -> PlaygroundService:
    return PlaygroundService(db)


def _project_of(ctx) -> str:
    project_id = getattr(ctx, "project_id", None)
    if not project_id:
        raise HTTPException(status_code=400, detail="Geen actief project")
    return project_id


@router.get("")
def list_playgrounds(ctx=Depends(require_project), db: Session = Depends(get_db)):
    return _service(db).list_for_project(_project_of(ctx))


@router.get("/{playground_id}/guard-audit")
async def lab_guard_audit(
    playground_id: str,
    limit: int = Query(default=200, ge=1, le=2000),
    format: str = Query(default="json"),
    ctx=Depends(require_project),
    db: Session = Depends(get_db),
):
    """Auditbare Data Guard <-> lab I/O-log voor deze lab: per exec wát het LLM
    naar de lab stuurde (command) en wat de guard doorliet vs achterhield (naar de
    trusted sink). JSON, of ``format=csv`` voor een exporteerbaar bestand. De lab
    moet in het actieve project vallen (anders 404) — zo blijft de audit tenant-
    gescoped."""
    await _service(db).detail(playground_id, project_id=_project_of(ctx))
    from models.audit import AuditTraceEvent
    rows = (
        db.query(AuditTraceEvent)
        .filter(AuditTraceEvent.type == "lab_guard_exec")
        .filter(AuditTraceEvent.data_json.like(f"%{playground_id}%"))
        .order_by(AuditTraceEvent.ts.desc())
        .limit(limit)
        .all()
    )
    items = [r.to_dict() for r in rows]
    if format == "csv":
        import csv
        import io
        from fastapi import Response
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["ts", "level", "blocked", "gov_class", "provenance", "tainted",
                    "exit_code", "command", "guard_reason", "data_sink",
                    "model_output_bytes", "raw_output_bytes"])
        for it in items:
            d = it.get("data") or {}
            f = d.get("guard_facts") or {}
            w.writerow([it.get("ts"), it.get("level"), d.get("blocked"),
                        f.get("gov_class"), f.get("provenance"), f.get("tainted"),
                        d.get("exit_code"), d.get("command"), d.get("guard_reason"),
                        d.get("data_sink"), d.get("model_output_bytes"),
                        d.get("raw_output_bytes")])
        return Response(content=buf.getvalue(), media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="lab-guard-audit-{playground_id}.csv"'})
    return {"playground_id": playground_id, "total": len(items), "items": items}


@router.get("/images")
async def list_images(ctx=Depends(require_project), db: Session = Depends(get_db)):
    """Beschikbare omgevingen voor de aanmaak-dialoog: presets met rolling tags
    (altijd de nieuwste versie bij aanmaken) + lokaal aanwezige images."""
    from services.playground.playground_service import IMAGE_PRESETS, default_image
    svc = _service(db)
    try:
        local = await svc.runtime.local_images()
    except Exception:  # noqa: BLE001
        local = []
    return {"presets": IMAGE_PRESETS, "local_images": local, "default_image": default_image()}


@router.get("/images/search")
async def search_registry_images(q: str = Query(..., min_length=2), ctx=Depends(require_project)):
    """Zoek images in de Docker Hub-registry voor de aanmaak-dialoog (naam,
    omschrijving, sterren, official-vlag). Best-effort: zonder internet een
    lege lijst met een nette melding."""
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                "https://hub.docker.com/v2/search/repositories/",
                params={"query": q.strip(), "page_size": 12},
            )
            r.raise_for_status()
            data = r.json()
        results = [{
            "name": item.get("repo_name"),
            "description": (item.get("short_description") or "")[:300],
            "stars": int(item.get("star_count") or 0),
            "official": bool(item.get("is_official")),
            "pulls": item.get("pull_count"),
        } for item in (data.get("results") or []) if item.get("repo_name")]
        return {"ok": True, "results": results}
    except Exception as exc:  # noqa: BLE001 — registry onbereikbaar is geen fout
        return {"ok": False, "results": [], "error": f"Docker Hub niet bereikbaar: {str(exc)[:200]}"}


@router.get("/docker/status")
async def docker_status(ctx=Depends(require_project), db: Session = Depends(get_db)):
    """Sibling-runtime-diagnose: cli aanwezig, daemon bereikbaar, socket
    gemount, in-container — mét concrete hint. De GUI toont dit i.p.v. een
    blinde 'Docker is niet beschikbaar'-503."""
    return await _service(db).docker_status()


@router.get("/guard-model/status")
async def guard_model_status(ctx=Depends(require_project)):
    """Live status van het lokale LLM-guard-model: draait Ollama (lokaal) en is het
    model aanwezig? Geeft de GUI zekerheid i.p.v. 'wordt zo nodig geregeld'."""
    from services.playground.data_guard_llm import guard_model_status as _st
    return await _st()


@router.post("/guard-model/ensure")
async def guard_model_ensure(ctx=Depends(require_project)):
    """Trap de provisioning van het guard-model aan (pull/serve/install best-effort)
    en geef de daaropvolgende status terug."""
    from services.playground.data_guard_llm import ensure_guard_model, guard_model_status as _st
    await ensure_guard_model()
    return await _st()


@router.post("")
async def create_playground(payload: Dict[str, Any], ctx=Depends(require_project), db: Session = Depends(get_db)):
    return await _service(db).create(
        project_id=_project_of(ctx),
        org_id=ctx.org_id,
        created_by=ctx.user_id,
        name=str(payload.get("name") or ""),
        image=payload.get("image"),
        repos=payload.get("repos"),
        cpu_limit=float(payload.get("cpu_limit") or 1.0),
        mem_limit_mb=int(payload.get("mem_limit_mb") or 2048),
        allow_network=bool(payload.get("allow_network", True)),
        ttl_hours=int(payload.get("ttl_hours") or 24),
        ports=payload.get("ports"),
        data_guard=bool(payload.get("data_guard", True)),
        llm_guard=bool(payload.get("llm_guard", True)),
        allowed_mcp=payload.get("allowed_mcp"),
        allowed_tools=payload.get("allowed_tools"),
        allowed_skills=payload.get("allowed_skills"),
        environment=(payload.get("environment") or "").strip() or None,
    )


@router.get("/{playground_id}")
async def get_playground(playground_id: str, ctx=Depends(require_project), db: Session = Depends(get_db)):
    return await _service(db).detail(playground_id, project_id=_project_of(ctx))


@router.patch("/{playground_id}")
async def update_playground(playground_id: str, payload: Dict[str, Any], ctx=Depends(require_project), db: Session = Depends(get_db)):
    """Guard-vlaggen bijwerken op een (ook lopende) playground: data_guard / llm_guard."""
    return await _service(db).update_settings(
        playground_id, project_id=_project_of(ctx),
        data_guard=payload.get("data_guard") if "data_guard" in payload else None,
        llm_guard=payload.get("llm_guard") if "llm_guard" in payload else None,
        allowed_mcp=payload.get("allowed_mcp") if "allowed_mcp" in payload else None,
        allowed_tools=payload.get("allowed_tools") if "allowed_tools" in payload else None,
        allowed_skills=payload.get("allowed_skills") if "allowed_skills" in payload else None,
    )


@router.post("/{playground_id}/start")
async def start_playground(playground_id: str, ctx=Depends(require_project), db: Session = Depends(get_db)):
    return await _service(db).start(playground_id, project_id=_project_of(ctx))


@router.post("/{playground_id}/stop")
async def stop_playground(playground_id: str, ctx=Depends(require_project), db: Session = Depends(get_db)):
    return await _service(db).stop(playground_id, project_id=_project_of(ctx))


@router.delete("/{playground_id}")
async def delete_playground(playground_id: str, ctx=Depends(require_project), db: Session = Depends(get_db)):
    return await _service(db).delete(playground_id, project_id=_project_of(ctx))


@router.post("/{playground_id}/exec")
async def exec_in_playground(playground_id: str, payload: Dict[str, Any], ctx=Depends(require_project), db: Session = Depends(get_db)):
    return await _service(db).exec_command(
        playground_id,
        str(payload.get("command") or ""),
        project_id=_project_of(ctx),
        timeout=float(payload.get("timeout") or 120),
    )


@router.get("/{playground_id}/files")
async def list_playground_files(
    playground_id: str,
    path: str = Query(default="/workspace"),
    ctx=Depends(require_project),
    db: Session = Depends(get_db),
):
    return await _service(db).list_files(playground_id, path, project_id=_project_of(ctx))


@router.get("/{playground_id}/file")
async def read_playground_file(
    playground_id: str,
    path: str = Query(...),
    ctx=Depends(require_project),
    db: Session = Depends(get_db),
):
    return await _service(db).read_file(playground_id, path, project_id=_project_of(ctx))


@router.put("/{playground_id}/file")
async def write_playground_file(playground_id: str, payload: Dict[str, Any], ctx=Depends(require_project), db: Session = Depends(get_db)):
    path: Optional[str] = payload.get("path")
    if not path:
        raise HTTPException(status_code=400, detail="path is verplicht")
    return await _service(db).write_file(
        playground_id, path, str(payload.get("content") or ""),
        project_id=_project_of(ctx),
    )


@router.post("/{playground_id}/publish")
async def publish_playground_repo(playground_id: str, payload: Dict[str, Any], ctx=Depends(require_project), db: Session = Depends(get_db)):
    """Publisher-sidecar (fase 4): commit + push van een repo in de playground
    via een kortlevende helper. Token direct meegeven of via een KeyVault-
    secretnaam (token_secret) — het wordt nooit opgeslagen en komt nooit in de
    agent-container."""
    return await _service(db).publish(
        playground_id,
        project_id=_project_of(ctx),
        repo_name=str(payload.get("repo") or payload.get("repo_name") or ""),
        branch=payload.get("branch"),
        message=payload.get("message"),
        token=(payload.get("token") or "").strip() or None,
        token_secret=(payload.get("token_secret") or "").strip() or None,
        remote_url=(payload.get("remote_url") or "").strip() or None,
    )


@router.post("/{playground_id}/az-login")
async def az_login_playground(playground_id: str, payload: Dict[str, Any], ctx=Depends(require_project), db: Session = Depends(get_db)):
    """Azure-login in de playground-container: geef de az-sessie van de
    ND3X-host door (of expliciete tokenbestanden in `files`). Hergebruikt het
    ND3X az-login-patroon (~/.azure tokenbestanden)."""
    files = payload.get("files") if isinstance(payload.get("files"), dict) else None
    return await _service(db).az_login(
        playground_id,
        project_id=_project_of(ctx),
        az_dir=(payload.get("az_dir") or "/root/.azure"),
        files=files,
    )


@ws_router.websocket("/{playground_id}/terminal")
async def playground_terminal(websocket: WebSocket, playground_id: str, token: str = Query(default="")):
    """Interactieve terminal (fase 4): een echte pty naar `docker exec -it` in
    de playground-container, gepompt over de WebSocket. Tekstframes = toets-
    aanslagen; een JSON-frame {"resize":[cols,rows]} past de pty-grootte aan.
    Auth: JWT via ?token= (gevalideerd met dezelfde decoder als require_user);
    de gebruiker moet in de org van de playground zitten."""
    import asyncio
    import fcntl
    import json
    import os
    import pty
    import struct
    import subprocess
    import termios

    await websocket.accept()

    from services.auth_service import decode_access_token
    try:
        claims = decode_access_token(token)
    except Exception:  # noqa: BLE001
        await websocket.send_text("\r\n[Authenticatie mislukt]\r\n")
        await websocket.close(code=4401)
        return

    from db.database import SessionLocal
    from models.playground import Playground
    db = SessionLocal()
    try:
        p = db.get(Playground, playground_id)
        org_claim = claims.get("org")
        if p is None or (p.org_id is not None and org_claim is not None and int(org_claim) != int(p.org_id)):
            await websocket.send_text("\r\n[Playground niet gevonden]\r\n")
            await websocket.close(code=4404)
            return
        # Projectniveau (de WS valt buiten de X-ND3X-Project-header): voor een
        # BESLOTEN project moet de gebruiker effectief lid zijn (admins niet).
        try:
            from models.assistant_thread import AssistantProjectModel
            from services.tenancy_service import is_effective_member
            proj = db.get(AssistantProjectModel, p.project_id) if p.project_id else None
            is_admin = any(str(r).lower() == "admin" for r in (claims.get("roles") or []))
            if (proj is not None and getattr(proj, "visibility", "org") == "restricted"
                    and not is_admin
                    and not is_effective_member(db, proj.id, int(claims.get("sub", 0)))):
                await websocket.send_text("\r\n[Geen toegang tot dit project]\r\n")
                await websocket.close(code=4403)
                return
        except Exception:  # noqa: BLE001 — check mag de terminal niet slopen bij schemadrift
            pass
        if p.status != "running" or not p.container_id:
            await websocket.send_text("\r\n[Playground draait niet — start hem eerst]\r\n")
            await websocket.close(code=4409)
            return
        cid = p.container_id
    finally:
        db.close()

    master, slave = pty.openpty()
    _docker_bin = getattr(settings, "PLAYGROUND_DOCKER_BIN", None) or "docker"
    proc = subprocess.Popen(
        [_docker_bin, "exec", "-it", "-w", "/workspace", cid,
         "sh", "-lc", "exec ${SHELL:-sh}"],
        stdin=slave, stdout=slave, stderr=slave,
        close_fds=True, start_new_session=True,
    )
    os.close(slave)
    loop = asyncio.get_running_loop()

    async def _pump_output() -> None:
        try:
            while True:
                data = await loop.run_in_executor(None, os.read, master, 4096)
                if not data:
                    break
                await websocket.send_text(data.decode("utf-8", "replace"))
        except OSError:
            pass  # pty dicht: shell/container is gestopt
        except Exception:  # noqa: BLE001 — WS al dicht
            pass
        try:
            await websocket.close()
        except Exception:  # noqa: BLE001
            pass

    reader = asyncio.create_task(_pump_output())
    try:
        while True:
            msg = await websocket.receive_text()
            if msg.startswith('{"resize"'):
                try:
                    cols, rows = (json.loads(msg).get("resize") or [80, 24])[:2]
                    fcntl.ioctl(master, termios.TIOCSWINSZ,
                                struct.pack("HHHH", int(rows), int(cols), 0, 0))
                    continue
                except Exception:  # noqa: BLE001 — dan maar als input
                    pass
            os.write(master, msg.encode("utf-8", "replace"))
    except WebSocketDisconnect:
        pass
    except OSError:
        pass
    finally:
        reader.cancel()
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
        try:
            os.close(master)
        except OSError:
            pass
