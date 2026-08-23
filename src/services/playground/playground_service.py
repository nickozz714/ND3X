"""
services/playground/playground_service.py

Levenscyclus + uitvoering van playgrounds (docs/PLAYGROUND.md): create met
named volume + repo-clone via een helper-container, start/stop/delete,
exec/bestands-API en de TTL-reaper. De router bewaakt org/project-toegang;
deze service bewaakt de container-invarianten.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy.orm import Session

from component.config import settings
from component.logging import get_logger
from models.playground import Playground
from services.playground.data_guard_llm import _in_docker
from services.playground.docker_runtime import DockerRuntime

log = get_logger(__name__)

_STATUSES = {"creating", "running", "stopped", "error", "expired"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def default_image() -> str:
    return str(getattr(settings, "PLAYGROUND_DEFAULT_IMAGE", "") or "python:3-bookworm")


# Omgevings-presets met ROLLING tags: geen versienummers, dus een pull bij
# aanmaken levert altijd de nieuwste release van het ecosysteem. "Aangepast"
# blijft mogelijk via een vrij image-veld; lokale images worden apart getoond.
# Elke playground krijgt bij het aanmaken standaard git + de Azure CLI
# geprovisioneerd (zie _provision_base_tools), dus de omschrijvingen noemen die
# als altijd-aanwezig.
IMAGE_PRESETS: List[Dict[str, str]] = [
    {"key": "python", "label": "Python (nieuwste 3.x)", "image": "python:3-bookworm",
     "description": "Python + pip — algemeen ontwikkelwerk, data en scripts. git + Azure CLI standaard."},
    {"key": "node", "label": "Node.js (LTS)", "image": "node:lts-bookworm",
     "description": "Node + npm — front-end en JavaScript/TypeScript-projecten. git + Azure CLI standaard."},
    {"key": "java", "label": "Java (Temurin, nieuwste)", "image": "eclipse-temurin:latest",
     "description": "OpenJDK (Eclipse Temurin) — Java/JVM-projecten. git + Azure CLI standaard."},
    {"key": "fabric", "label": "Fabric / Azure (Python)", "image": "python:3-bookworm",
     "description": "Python-basis voor Fabric/OneLake-werk met git + Azure CLI standaard; laat de "
                    "agent azure-identity, azure-storage-file-datalake e.d. installeren; API's/MCP-servers "
                    "draaien geïsoleerd via de poort-instellingen."},
    {"key": "debian", "label": "Kaal Debian (stable)", "image": "debian:stable-slim",
     "description": "Minimale basis; git + Azure CLI worden standaard geprovisioneerd."},
]


class PlaygroundService:
    def __init__(self, db: Session, runtime: Optional[DockerRuntime] = None) -> None:
        self.db = db
        self.runtime = runtime or DockerRuntime(
            docker_bin=getattr(settings, "PLAYGROUND_DOCKER_BIN", None) or "docker",
            network=getattr(settings, "PLAYGROUND_DOCKER_NETWORK", None))

    # ── queries ───────────────────────────────────────────────────────────────

    def list_for_project(self, project_id: str) -> List[Dict[str, Any]]:
        rows = (self.db.query(Playground)
                .filter(Playground.project_id == project_id)
                .order_by(Playground.created_at.desc()).all())
        return [self._to_dict(p) for p in rows]

    def get(self, playground_id: str, *, project_id: Optional[str] = None) -> Playground:
        p = self.db.get(Playground, playground_id)
        if not p or (project_id and p.project_id != project_id):
            raise HTTPException(status_code=404, detail="Playground not found")
        return p

    # ── levenscyclus ──────────────────────────────────────────────────────────

    def _resolve_repo_specs(
        self, repos: Optional[List[Dict[str, Any]]], *, project_id: str,
    ) -> List[Dict[str, Any]]:
        """Normaliseer de gevraagde repos naar clone-specs. Twee vormen:
        {repository_id} — een bekende repo uit de Repositories-registry (URL +
        eventueel token via diens Secret), of {url, name?, token?} — een losse
        clone-URL met optionele PAT. Tokens blijven in de spec voor de clone-
        helper maar worden NOOIT op de playground-rij opgeslagen."""
        specs: List[Dict[str, Any]] = []
        for entry in (repos or []):
            if entry.get("repository_id"):
                from models.repository import Repository
                row = self.db.get(Repository, int(entry["repository_id"]))
                if not row:
                    raise HTTPException(status_code=404, detail="Repository niet gevonden in de registry")
                token = None
                if row.credential_secret:
                    try:
                        from services.secret_service import SecretService
                        token = SecretService(self.db).get_value(row.credential_secret)
                    except Exception:  # noqa: BLE001 — clone probeert het dan anoniem
                        token = None
                specs.append({"name": row.name, "url": row.remote_url,
                              "token": token, "source": "registry"})
            elif (entry.get("url") or "").strip():
                url = entry["url"].strip()
                specs.append({
                    "name": (entry.get("name") or url.rstrip("/").split("/")[-1]).removesuffix(".git"),
                    "url": url,
                    "token": (entry.get("token") or "").strip() or None,
                    "source": "url",
                })
        return specs

    async def _clone_into_volume(self, p: Playground, spec: Dict[str, Any]) -> None:
        """Clone via de kortlevende helper mét netwerk. Authenticatie gaat als
        git http.extraHeader uit een env-var (zelfde conventie als
        git_service): het token staat nooit in argv of in de agent-container."""
        import base64 as _b64
        env = {"REPO_URL": spec["url"], "DEST": spec["name"]}
        if spec.get("token"):
            env["GIT_AUTH"] = _b64.b64encode(
                f"x-access-token:{spec['token']}".encode()).decode()
        cmd = ["sh", "-c",
               'git ${GIT_AUTH:+-c "http.extraHeader=AUTHORIZATION: basic $GIT_AUTH"} '
               'clone --depth 1 "$REPO_URL" "$DEST"']
        await self.runtime.run_ephemeral(
            image=p.image, volume=p.volume_name, cmd=cmd, env=env)

    async def _provision_base_tools(self, container_id: str) -> None:
        """Zorg dat elke playground standaard git + de Azure CLI heeft (net als
        een dev-werkstation). Best-effort: elke stap faalt stil (gelogd) zodat een
        offline/andere-distro-image de playground niet laat mislukken. Idempotent
        — al aanwezige tools worden overgeslagen. Debian/Ubuntu-basis (alle
        presets); daarbuiten worden de apt-stappen simpelweg no-ops."""
        # git eerst (snel, en de publish-flow leunt erop).
        steps = [
            ("git", "command -v git >/dev/null 2>&1 || "
                    "(apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git)"),
        ]
        if bool(getattr(settings, "PLAYGROUND_PROVISION_AZ", True)):
            # Officiële Microsoft-installer (Debian/Ubuntu). Zwaarder, daarom apart
            # geschakeld; curl wordt meegenomen als het ontbreekt.
            steps.append((
                "az",
                "command -v az >/dev/null 2>&1 || ("
                "apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq curl ca-certificates && "
                "curl -sL https://aka.ms/InstallAzureCLIDeb | bash)"))
        for tool, script in steps:
            try:
                res = await self.runtime.exec(
                    container_id, ["sh", "-c", script], timeout=600)
                if res.get("exit_code") == 0:
                    log.infox("Playground-provisioning ok", tool=tool, container=container_id[:12])
                else:
                    log.warningx("Playground-provisioning niet gelukt (overgeslagen)",
                                 tool=tool, exit_code=res.get("exit_code"),
                                 output=(res.get("output") or "")[-300:])
            except Exception as exc:  # noqa: BLE001 — nooit de create laten falen
                log.warningx("Playground-provisioning fout (overgeslagen)", tool=tool, error=str(exc))

    async def create(
        self,
        *,
        project_id: str,
        name: str,
        org_id: Optional[int],
        created_by: Optional[int],
        image: Optional[str] = None,
        repos: Optional[List[Dict[str, Any]]] = None,
        cpu_limit: float = 1.0,
        mem_limit_mb: int = 2048,
        allow_network: bool = True,
        ttl_hours: int = 24,
        ports: Optional[List[int]] = None,
        data_guard: bool = True,
        llm_guard: bool = True,
        allowed_mcp: Optional[List[str]] = None,
        allowed_tools: Optional[List[str]] = None,
        allowed_skills: Optional[List[str]] = None,
        environment: Optional[str] = None,
    ) -> Dict[str, Any]:
        name = (name or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="Naam is verplicht")
        if not self.runtime.is_available() or not await self.runtime.daemon_up():
            # Diagnose-rijke melding i.p.v. een blinde 503: precies vertellen
            # wélke schakel ontbreekt (zie ook GET /playgrounds/docker/status).
            diag = await self.docker_status()
            raise HTTPException(status_code=503, detail=(
                "Docker is niet beschikbaar op de server — "
                f"cli_present={diag['cli_present']}, daemon_up={diag['daemon_up']}, "
                f"in_container={diag['in_container']}, socket_mounted={diag['socket_mounted']}. "
                f"{diag['hint'] or ''}").strip())
        # Omgevings-preset (python/node/java/fabric/…) wint boven een expliciete
        # image; beide leeg → default. Presets gebruiken rolling tags, dus de
        # pull hieronder levert altijd de nieuwste versie van het ecosysteem.
        if environment:
            preset = next((p for p in IMAGE_PRESETS if p["key"] == environment), None)
            if not preset:
                raise HTTPException(status_code=400, detail=f"Onbekende omgeving '{environment}'")
            image = preset["image"]
        specs = self._resolve_repo_specs(repos, project_id=project_id)

        pid = str(uuid4())
        now = _now_iso()
        ttl_hours = max(1, min(int(ttl_hours or 24), 24 * 14))
        expires = (datetime.now(timezone.utc) + timedelta(hours=ttl_hours)).isoformat()
        p = Playground(
            id=pid, org_id=org_id, project_id=project_id, name=name[:255],
            status="creating", image=(image or default_image())[:255],
            volume_name=f"nd3x_pg_{pid[:12]}", created_by=created_by,
            cpu_limit=float(cpu_limit or 1.0), mem_limit_mb=int(mem_limit_mb or 2048),
            allow_network=bool(allow_network), ttl_hours=ttl_hours, expires_at=expires,
            # Tokens gestript — alleen herkomst-metadata wordt bewaard.
            repos=[{"name": s["name"], "url": s["url"], "source": s["source"],
                    "authenticated": bool(s.get("token"))} for s in specs],
            ports=[int(x) for x in (ports or [])][:8],
            data_guard=bool(data_guard),
            llm_guard=bool(llm_guard),
            allowed_mcp=[str(x) for x in (allowed_mcp or [])],
            allowed_tools=[str(x) for x in (allowed_tools or [])],
            allowed_skills=[str(x) for x in (allowed_skills or [])],
            created_at=now, updated_at=now,
        )
        self.db.add(p)
        self.db.commit()

        try:
            if bool(getattr(settings, "PLAYGROUND_PULL_ON_CREATE", True)):
                try:
                    await self.runtime.pull(p.image)
                except Exception as exc:  # noqa: BLE001 — offline? lokale image volstaat
                    log.warningx("Image-pull overgeslagen", image=p.image, error=str(exc)[:200])
            await self.runtime.create_volume(p.volume_name)
            for spec in specs:
                await self._clone_into_volume(p, spec)
            container_id = await self.runtime.run_container(
                name=f"nd3x-pg-{pid[:12]}", image=p.image, volume=p.volume_name,
                cpu_limit=p.cpu_limit, mem_limit_mb=p.mem_limit_mb,
                allow_network=p.allow_network, ports=p.ports or [],
            )
            p.container_id = container_id
            p.status = "running"
            # Standaard-gereedschap in elke playground: git + Azure CLI. Best-
            # effort — een provisioning-hik mag de playground niet laten falen.
            if p.allow_network:
                await self._provision_base_tools(container_id)
            # Spoor B staat standaard aan: zorg dat het lokale guard-model klaar is
            # (Ollama draait + model gepulld). Best-effort, blokkeert create niet.
            if p.llm_guard:
                try:
                    from services.playground.data_guard_llm import ensure_guard_model
                    await ensure_guard_model()
                except Exception as exc:  # noqa: BLE001 — nooit create laten falen
                    log.warningx("Guard-model ensure overgeslagen", error=str(exc)[:200])
        except Exception as exc:  # noqa: BLE001 — record the failure on the row
            p.status = "error"
            p.error = str(exc)[:2000]
            log.warningx("Playground aanmaken mislukt", playground_id=pid, error=str(exc))
        p.updated_at = _now_iso()
        self.db.commit()
        return self._to_dict(p)

    async def start(self, playground_id: str, *, project_id: Optional[str] = None) -> Dict[str, Any]:
        p = self.get(playground_id, project_id=project_id)
        if p.status == "running":
            return self._to_dict(p)
        if not p.container_id:
            raise HTTPException(status_code=409, detail="Playground heeft geen container (status error?)")
        await self.runtime.start(p.container_id)
        p.status = "running"
        p.updated_at = p.last_used_at = _now_iso()
        self.db.commit()
        return self._to_dict(p)

    async def update_settings(self, playground_id: str, *, project_id: Optional[str] = None,
                              data_guard: Optional[bool] = None,
                              llm_guard: Optional[bool] = None,
                              allowed_mcp: Optional[List[str]] = None,
                              allowed_tools: Optional[List[str]] = None,
                              allowed_skills: Optional[List[str]] = None) -> Dict[str, Any]:
        """Wijzig de guard-vlaggen + per-playground allowlist op een (ook lopende)
        playground. Zet llm_guard aan, dan wordt het lokale guard-model best-effort
        geregeld."""
        p = self.get(playground_id, project_id=project_id)
        if data_guard is not None:
            p.data_guard = bool(data_guard)
        if llm_guard is not None:
            p.llm_guard = bool(llm_guard)
        if allowed_mcp is not None:
            p.allowed_mcp = [str(x) for x in allowed_mcp]
        if allowed_tools is not None:
            p.allowed_tools = [str(x) for x in allowed_tools]
        if allowed_skills is not None:
            p.allowed_skills = [str(x) for x in allowed_skills]
        p.updated_at = _now_iso()
        self.db.commit()
        if llm_guard:
            try:
                from services.playground.data_guard_llm import ensure_guard_model
                await ensure_guard_model()
            except Exception as exc:  # noqa: BLE001 — nooit de update laten falen
                log.warningx("Guard-model ensure overgeslagen (update)", error=str(exc)[:200])
        return self._to_dict(p)

    async def stop(self, playground_id: str, *, project_id: Optional[str] = None) -> Dict[str, Any]:
        p = self.get(playground_id, project_id=project_id)
        if p.container_id and p.status == "running":
            await self.runtime.stop(p.container_id)
        p.status = "stopped"
        p.updated_at = _now_iso()
        self.db.commit()
        return self._to_dict(p)

    async def delete(self, playground_id: str, *, project_id: Optional[str] = None) -> Dict[str, Any]:
        """Container + volume weg; gebonden threads worden losgekoppeld."""
        p = self.get(playground_id, project_id=project_id)
        for op, ref in (("container", p.container_id), ("volume", p.volume_name)):
            if not ref:
                continue
            try:
                if op == "container":
                    await self.runtime.remove(ref)
                else:
                    await self.runtime.remove_volume(ref)
            except Exception as exc:  # noqa: BLE001 — best-effort cleanup
                log.warningx("Playground-cleanup deels mislukt", playground_id=p.id,
                             resource=op, error=str(exc))
        from models.assistant_thread import AssistantThreadModel
        (self.db.query(AssistantThreadModel)
         .filter(AssistantThreadModel.playground_id == p.id)
         .update({"playground_id": None}, synchronize_session=False))
        self.db.delete(p)
        self.db.commit()
        return {"ok": True}

    async def docker_status(self) -> Dict[str, Any]:
        """Echte diagnose i.p.v. een blinde 503 — welke schakel van de
        sibling-runtime ontbreekt er? (patroon: guard-model/status)"""
        import os
        cli_present = self.runtime.is_available()
        daemon_up = cli_present and await self.runtime.daemon_up()
        in_container = _in_docker()
        socket_mounted = os.path.exists("/var/run/docker.sock")
        hint = None
        if not cli_present:
            hint = ("docker-CLI ontbreekt in dit image — herbouw met de statische "
                    "docker-binary (zie Dockerfile).")
        elif not daemon_up and in_container and not socket_mounted:
            hint = ("ND3X draait in een container zonder /var/run/docker.sock-mount — "
                    "voeg de socket-mount toe aan docker-compose (sibling-runtime).")
        elif not daemon_up:
            hint = "Docker-daemon niet bereikbaar — draait Docker (Desktop) wel?"
        return {
            "cli_present": cli_present, "daemon_up": daemon_up,
            "in_container": in_container, "socket_mounted": socket_mounted,
            "docker_host": os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock"),
            "network": getattr(self.runtime, "_network", "nd3x-labs"),
            "hint": hint,
        }

    async def reconcile_on_start(self) -> int:
        """DB↔daemon-verzoening bij opstart: de sibling-daemon overleeft de
        ND3X-container, dus na een herstart kan de DB uit de pas lopen.
        Twee kanten op: (a) DB-rijen met status 'running' waarvan de container
        weg of gestopt is → status bijwerken; (b) gelabelde containers zonder
        DB-rij: een DRAAIENDE wees alleen LOGGEN, nooit auto-verwijderen
        (LabX-les: agressieve wees-opruiming verwijderde een live lab);
        gestopte wezen worden wél opgeruimd."""
        if not self.runtime.is_available() or not await self.runtime.daemon_up():
            return 0
        fixed = 0
        try:
            managed = await self.runtime.list_managed()
        except Exception as exc:  # noqa: BLE001 — reconcile mag de start nooit breken
            log.warningx("Reconcile: docker ps mislukt", error=str(exc)[:200])
            return 0
        by_id = {c["id"]: c for c in managed}
        rows = (self.db.query(Playground)
                .filter(Playground.status.in_(("running", "creating"))).all())
        for p in rows:
            c = by_id.get(p.container_id or "")
            if c is None:
                p.status = "stopped" if p.container_id else "error"
                p.updated_at = _now_iso()
                fixed += 1
                log.infox("Reconcile: container weg, status bijgewerkt",
                          playground_id=p.id, new_status=p.status)
            elif c["state"] != "running":
                p.status = "stopped"
                p.updated_at = _now_iso()
                fixed += 1
        known_ids = {p.container_id for p in self.db.query(Playground).all() if p.container_id}
        for c in managed:
            if c["id"] in known_ids:
                continue
            if c["state"] == "running":
                log.warningx("Reconcile: draaiende wees-container gevonden — NIET verwijderd",
                             container=c["name"])
            else:
                try:
                    await self.runtime.remove(c["id"])
                    fixed += 1
                    log.infox("Reconcile: gestopte wees-container opgeruimd", container=c["name"])
                except Exception as exc:  # noqa: BLE001
                    log.warningx("Reconcile: wees opruimen mislukt",
                                 container=c["name"], error=str(exc)[:200])
        if fixed:
            self.db.commit()
        return fixed

    async def expire_due(self) -> int:
        """TTL-reaper (DynamicScheduler): stop en markeer verlopen playgrounds.
        Het volume blijft tot expliciet verwijderen — werk raakt nooit stil kwijt."""
        now = _now_iso()
        due = (self.db.query(Playground)
               .filter(Playground.expires_at.isnot(None),
                       Playground.expires_at < now,
                       Playground.status.in_(("running", "stopped", "creating")))
               .all())
        for p in due:
            try:
                if p.container_id and p.status == "running":
                    await self.runtime.stop(p.container_id)
            except Exception as exc:  # noqa: BLE001
                log.warningx("Playground stoppen bij expiry mislukt",
                             playground_id=p.id, error=str(exc))
            p.status = "expired"
            p.updated_at = _now_iso()
        if due:
            self.db.commit()
            log.infox("Playgrounds verlopen", count=len(due))
        return len(due)

    # ── uitvoering & bestanden ────────────────────────────────────────────────

    def _require_running(self, p: Playground) -> str:
        if p.status != "running" or not p.container_id:
            raise HTTPException(status_code=409, detail="Playground draait niet (start hem eerst)")
        return p.container_id

    def _touch(self, p: Playground) -> None:
        p.last_used_at = _now_iso()
        self.db.commit()

    @staticmethod
    def _safe_path(path: str) -> str:
        """Alle paden blijven onder /workspace — geen escapes naar de container-root."""
        clean = "/" + (path or "").strip().lstrip("/")
        candidate = clean if clean.startswith("/workspace") else f"/workspace{clean}"
        if ".." in candidate.split("/"):
            raise HTTPException(status_code=400, detail="Ongeldig pad")
        return candidate.rstrip("/") or "/workspace"

    async def exec_command(
        self, playground_id: str, command: str, *,
        project_id: Optional[str] = None, timeout: float = 120.0,
    ) -> Dict[str, Any]:
        p = self.get(playground_id, project_id=project_id)
        cid = self._require_running(p)
        if not (command or "").strip():
            raise HTTPException(status_code=400, detail="Leeg commando")
        result = await self.runtime.exec(
            cid, ["sh", "-lc", command], timeout=max(5.0, min(timeout, 600.0)))
        self._touch(p)
        return result

    async def list_files(
        self, playground_id: str, path: str = "/workspace", *,
        project_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        p = self.get(playground_id, project_id=project_id)
        cid = self._require_running(p)
        target = self._safe_path(path)
        result = await self.runtime.exec(cid, ["ls", "-Ap", "--", target], timeout=20)
        if result["exit_code"] != 0:
            raise HTTPException(status_code=404, detail=result["output"][:300])
        entries = []
        for line in result["output"].splitlines():
            n = line.strip()
            if not n:
                continue
            entries.append({"name": n.rstrip("/"), "is_dir": n.endswith("/")})
        return {"path": target, "entries": entries}

    async def read_file(
        self, playground_id: str, path: str, *,
        project_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        p = self.get(playground_id, project_id=project_id)
        cid = self._require_running(p)
        target = self._safe_path(path)
        result = await self.runtime.exec(cid, ["head", "-c", "200000", "--", target], timeout=30)
        if result["exit_code"] != 0:
            raise HTTPException(status_code=404, detail=result["output"][:300])
        return {"path": target, "content": result["output"], "truncated": result["truncated"]}

    async def write_file(
        self, playground_id: str, path: str, content: str, *,
        project_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        p = self.get(playground_id, project_id=project_id)
        cid = self._require_running(p)
        target = self._safe_path(path)
        parent = target.rsplit("/", 1)[0] or "/workspace"
        result = await self.runtime.exec(
            cid, ["sh", "-c", f"mkdir -p '{parent}' && cat > '{target}'"],
            stdin=(content or "").encode("utf-8"), timeout=30)
        if result["exit_code"] != 0:
            raise HTTPException(status_code=500, detail=result["output"][:300])
        self._touch(p)
        return {"ok": True, "path": target, "bytes": len((content or "").encode('utf-8'))}

    async def az_login(
        self, playground_id: str, *,
        project_id: Optional[str] = None,
        az_dir: str = "/root/.azure",
        files: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Azure-login in de container: schrijf de az-tokenbestanden naar
        ``~/.azure`` (msal_token_cache.json + azureProfile.json, optioneel
        service_principal_entries.json) — exact hetzelfde patroon als ND3X'
        eigen az-login-import. Zonder ``files`` wordt de HUIDIGE az-sessie van
        de ND3X-host doorgegeven. De az CLI moet in de image aanwezig zijn
        (of door de agent geïnstalleerd worden); de tokens werken los daarvan.

        Beveiliging: de tokens gaan via exec-stdin de container in — niet in
        argv en niet naar de LLM; ze worden niet op de playground-rij bewaard."""
        p = self.get(playground_id, project_id=project_id)
        cid = self._require_running(p)

        payload: Dict[str, str] = {}
        if files:
            # Alleen de bekende az-bestandsnamen toestaan.
            for name in ("msal_token_cache.json", "azureProfile.json", "service_principal_entries.json"):
                if files.get(name):
                    payload[name] = files[name]
        else:
            import os as _os
            from pathlib import Path as _Path
            host_dir = _Path(_os.environ.get("AZURE_CONFIG_DIR", _Path.home() / ".azure"))
            for name in ("msal_token_cache.json", "azureProfile.json", "service_principal_entries.json"):
                fp = host_dir / name
                if fp.exists():
                    try:
                        payload[name] = fp.read_text(encoding="utf-8")
                    except Exception:  # noqa: BLE001
                        pass
        if not payload.get("msal_token_cache.json") or not payload.get("azureProfile.json"):
            raise HTTPException(
                status_code=400,
                detail="Geen az-sessie beschikbaar: log eerst in op de ND3X-host (Azure Login) of geef de tokenbestanden mee.")

        safe_dir = az_dir if az_dir.startswith("/") and ".." not in az_dir.split("/") else "/root/.azure"
        await self.runtime.exec(cid, ["sh", "-c", f"mkdir -p '{safe_dir}'"], timeout=15)
        written = []
        for name, content in payload.items():
            res = await self.runtime.exec(
                cid, ["sh", "-c", f"cat > '{safe_dir}/{name}'"],
                stdin=content.encode("utf-8"), timeout=20)
            if res["exit_code"] == 0:
                written.append(name)
        self._touch(p)
        return {
            "ok": bool(written),
            "az_dir": safe_dir,
            "written": written,
            "hint": f"Zet in de container AZURE_CONFIG_DIR={safe_dir} als je een ander pad gebruikt; controleer met 'az account show'.",
        }

    async def publish(
        self, playground_id: str, *,
        project_id: Optional[str] = None,
        repo_name: str,
        branch: Optional[str] = None,
        message: Optional[str] = None,
        token: Optional[str] = None,
        token_secret: Optional[str] = None,
        remote_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Publisher-sidecar (fase 4): commit + push van een repo in /workspace
        via een KORTLEVENDE helper-container mét netwerk. Het token (direct, of
        uit de KeyVault via `token_secret`) gaat als git http.extraHeader uit
        een env-var — het komt nooit in de agent-container, nooit in argv en
        wordt nooit opgeslagen."""
        import base64 as _b64
        import re as _re
        p = self.get(playground_id, project_id=project_id)
        name = (repo_name or "").strip().strip("/")
        if not name or not _re.fullmatch(r"[A-Za-z0-9._-]+", name):
            raise HTTPException(status_code=400, detail="Ongeldige repo-naam")
        if not token and token_secret:
            try:
                from services.providers.routing_context import routing_project_id
                from services.secret_service import SecretService
                token = SecretService(
                    self.db, project_id=project_id or routing_project_id()
                ).get_value(token_secret.strip())
            except Exception:  # noqa: BLE001
                token = None
            if not token:
                raise HTTPException(status_code=404, detail=f"Secret '{token_secret}' niet gevonden of leeg")
        env: Dict[str, str] = {"DEST": name}
        if branch and branch.strip():
            if not _re.fullmatch(r"[A-Za-z0-9._/-]+", branch.strip()):
                raise HTTPException(status_code=400, detail="Ongeldige branchnaam")
            env["BRANCH"] = branch.strip()
        if message and message.strip():
            env["COMMIT_MSG"] = message.strip()[:500]
        if remote_url and remote_url.strip():
            env["PUSH_URL"] = remote_url.strip()
        if token:
            env["GIT_AUTH"] = _b64.b64encode(f"x-access-token:{token}".encode()).decode()
        script = (
            'set -e; cd "/workspace/$DEST"; '
            'git config user.email "playground@nd3x.local"; '
            'git config user.name "ND3X Playground"; '
            'if [ -n "$COMMIT_MSG" ]; then git add -A; '
            '  git diff --cached --quiet || git commit -m "$COMMIT_MSG"; fi; '
            'git ${GIT_AUTH:+-c "http.extraHeader=AUTHORIZATION: basic $GIT_AUTH"} '
            'push "${PUSH_URL:-origin}" "HEAD:${BRANCH:-$(git rev-parse --abbrev-ref HEAD)}"'
        )
        try:
            out = await self.runtime.run_ephemeral(
                image=p.image, volume=p.volume_name,
                cmd=["sh", "-c", script], env=env, timeout=300)
        except Exception as exc:  # noqa: BLE001 — pushfout netjes terugmelden
            raise HTTPException(status_code=502, detail=f"Push mislukt: {str(exc)[:500]}")
        self._touch(p)
        return {"ok": True, "repo": name, "branch": env.get("BRANCH"), "output": (out or "")[:2000]}

    # ── serialisatie ──────────────────────────────────────────────────────────

    async def detail(self, playground_id: str, *, project_id: Optional[str] = None) -> Dict[str, Any]:
        """Dict + live poort-mapping (container-poort → localhost-poort) wanneer
        de playground draait — zo is een API/MCP-server in de container bereikbaar."""
        p = self.get(playground_id, project_id=project_id)
        out = self._to_dict(p)
        if p.status == "running" and p.container_id and (p.ports or []):
            try:
                out["port_map"] = await self.runtime.port_map(p.container_id)
            except Exception:  # noqa: BLE001
                out["port_map"] = {}
        return out

    def _to_dict(self, p: Playground) -> Dict[str, Any]:
        return {
            "id": p.id, "project_id": p.project_id, "name": p.name,
            "status": p.status, "image": p.image,
            "cpu_limit": p.cpu_limit, "mem_limit_mb": p.mem_limit_mb,
            "allow_network": bool(p.allow_network),
            "ttl_hours": p.ttl_hours, "expires_at": p.expires_at,
            "repos": p.repos or [], "ports": p.ports or [],
            "data_guard": bool(getattr(p, "data_guard", True)),
            "llm_guard": bool(getattr(p, "llm_guard", True)),
            "allowed_mcp": list(getattr(p, "allowed_mcp", None) or []),
            "allowed_tools": list(getattr(p, "allowed_tools", None) or []),
            "allowed_skills": list(getattr(p, "allowed_skills", None) or []),
            "error": p.error,
            "created_by": p.created_by,
            "created_at": p.created_at, "updated_at": p.updated_at,
            "last_used_at": p.last_used_at,
        }
