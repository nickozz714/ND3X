"""
services/playground/docker_runtime.py

Dunne, dependency-vrije wrapper om de `docker`-CLI voor playgrounds
(docs/PLAYGROUND.md). Bewust CLI i.p.v. docker-py: geen extra dependency, en
elke aanroep is als los commando auditbaar. Alle methodes zijn async
(subprocess in de event loop) en gooien RuntimeError met de docker-stderr.

Veiligheidsregels zitten HIER, niet verspreid door de service:
- geen host-mounts (alleen het named volume op /workspace),
- resource-caps (--cpus/--memory/--pids-limit) en no-new-privileges altijd aan,
- netwerk: de gedeelde user-defined bridge (PLAYGROUND_DOCKER_NETWORK, default
  `nd3x-labs`) met een DNS-alias per playground, of `none`.

Sibling-modus (ND3X zelf in een container, host-socket gemount): playgrounds
draaien dan als broertjes op dezelfde daemon. Twee LabX-lessen zijn hier
ingebakken: containers op een user-defined bridge zodat de api ze via
`http://<alias>:<port>` bereikt (host-loopback-publicatie is vanuit een
container niet routeerbaar), en `docker ps --no-trunc` bij het listen — de
standaard 12-tekens-ids matchen nooit met de volle 64-tekens-ids die
`docker run` teruggeeft, waardoor een reconcile een LIVE container als wees
zou aanzien.
"""
from __future__ import annotations

import asyncio
import shutil
from typing import Any, Dict, List, Optional, Tuple

from component.logging import get_logger

log = get_logger(__name__)

_LABEL = "nd3x.playground"
_DEFAULT_EXEC_TIMEOUT_S = 120
_MAX_OUTPUT_CHARS = 60_000
_DEFAULT_NETWORK = "nd3x-labs"


class DockerRuntime:
    """Container-levenscyclus + exec voor playgrounds via de lokale daemon."""

    def __init__(self, docker_bin: str = "docker", network: Optional[str] = None) -> None:
        import os
        self._bin = docker_bin
        self._network = (network or os.environ.get("PLAYGROUND_DOCKER_NETWORK")
                         or _DEFAULT_NETWORK)

    async def _run_cli(
        self, *args: str, stdin: Optional[bytes] = None, timeout: float = 60.0,
    ) -> Tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            self._bin, *args,
            stdin=asyncio.subprocess.PIPE if stdin is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(stdin), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            raise RuntimeError(f"docker {' '.join(args[:2])} time-out na {timeout}s")
        return proc.returncode or 0, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    async def _cli_ok(self, *args: str, timeout: float = 60.0, stdin: Optional[bytes] = None) -> str:
        code, out, err = await self._run_cli(*args, stdin=stdin, timeout=timeout)
        if code != 0:
            raise RuntimeError((err or out).strip()[:800] or f"docker {args[0]} faalde ({code})")
        return out.strip()

    def is_available(self) -> bool:
        return shutil.which(self._bin) is not None

    async def daemon_up(self) -> bool:
        try:
            code, _, _ = await self._run_cli("info", "--format", "{{.ServerVersion}}", timeout=10)
            return code == 0
        except Exception:  # noqa: BLE001
            return False

    async def pull(self, image: str, *, timeout: float = 600.0) -> None:
        """Pull (best-effort door de caller af te vangen). Rolling tags zoals
        python:3-bookworm of node:lts verversen zo naar de nieuwste versie."""
        await self._cli_ok("pull", image, timeout=timeout)

    async def local_images(self) -> List[str]:
        """Lokaal aanwezige image-tags (zonder <none>)."""
        code, out, _ = await self._run_cli(
            "image", "ls", "--format", "{{.Repository}}:{{.Tag}}", timeout=20)
        if code != 0:
            return []
        return sorted({l.strip() for l in out.splitlines()
                       if l.strip() and "<none>" not in l})

    async def ensure_network(self) -> None:
        """Maak het gedeelde playground-netwerk aan als het nog niet bestaat
        (idempotent). Compose maakt het al aan; dit dekt de kale-host-run."""
        code, _, _ = await self._run_cli("network", "inspect", self._network, timeout=10)
        if code == 0:
            return
        try:
            await self._cli_ok("network", "create", "--driver", "bridge", self._network, timeout=20)
        except RuntimeError as exc:  # race met een parallelle create is oké
            if "already exists" not in str(exc):
                raise

    async def list_managed(self) -> List[Dict[str, str]]:
        """Alle door ND3X gelabelde playground-containers op de daemon, met
        VOLLE container-ids: `--no-trunc` is verplicht — de standaard
        12-tekens-ids matchen nooit met de 64-tekens-ids uit `docker run`,
        waardoor een reconcile elke live container als wees zou aanzien
        (LabX-incident: live lab verwijderd)."""
        code, out, _ = await self._run_cli(
            "ps", "-a", "--no-trunc",
            "--filter", f"label={_LABEL}",
            "--format", "{{.ID}}\t{{.Names}}\t{{.State}}",
            timeout=20)
        rows: List[Dict[str, str]] = []
        if code != 0:
            return rows
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3:
                rows.append({"id": parts[0].strip(), "name": parts[1].strip(),
                             "state": parts[2].strip()})
        return rows

    async def create_volume(self, name: str) -> None:
        await self._cli_ok("volume", "create", "--label", _LABEL, name)

    async def remove_volume(self, name: str) -> None:
        await self._cli_ok("volume", "rm", "-f", name)

    async def run_container(
        self,
        *,
        name: str,
        image: str,
        volume: str,
        cpu_limit: float,
        mem_limit_mb: int,
        allow_network: bool,
        ports: Optional[List[int]] = None,
    ) -> str:
        """Start de playground-container: idle proces, /workspace op het volume,
        caps + no-new-privileges, GEEN host-mounts. `ports` publiceert
        container-poorten op willekeurige localhost-poorten (API's/MCP-servers
        die geïsoleerd in de playground draaien). Geeft de container-id terug."""
        args = [
            "run", "-d",
            "--name", name,
            "--label", _LABEL,
            "--cpus", str(cpu_limit),
            "--memory", f"{int(mem_limit_mb)}m",
            "--pids-limit", "512",
            "--security-opt", "no-new-privileges",
        ]
        if allow_network:
            # User-defined bridge met de containernaam als DNS-alias: de api
            # bereikt een gepubliceerde playground-poort dan als
            # http://<name>:<port>, óók wanneer de api zelf in een container
            # draait (waar 127.0.0.1-publicaties op de host onbereikbaar zijn).
            await self.ensure_network()
            args += ["--network", self._network, "--network-alias", name]
        else:
            args += ["--network", "none"]
        args += [
            "-v", f"{volume}:/workspace",
            "-w", "/workspace",
        ]
        for port in (ports or []):
            args += ["-p", f"127.0.0.1:0:{int(port)}"]
        args += [image, "sleep", "infinity"]
        return await self._cli_ok(*args, timeout=180)

    async def port_map(self, container_id: str) -> Dict[int, int]:
        """{container_poort: host_poort} van de gepubliceerde poorten."""
        code, out, _ = await self._run_cli("port", container_id, timeout=15)
        mapping: Dict[int, int] = {}
        if code != 0:
            return mapping
        for line in out.splitlines():
            # "8000/tcp -> 127.0.0.1:55001"
            try:
                left, right = line.split("->")
                mapping[int(left.split("/")[0].strip())] = int(right.rsplit(":", 1)[1])
            except Exception:  # noqa: BLE001 — één rare regel is geen ramp
                continue
        return mapping

    async def run_ephemeral(
        self,
        *,
        image: str,
        volume: str,
        cmd: List[str],
        env: Optional[Dict[str, str]] = None,
        timeout: float = 300.0,
    ) -> str:
        """Kortlevende helper-container mét netwerk op hetzelfde volume — voor
        repo-clones (en straks de publisher-sidecar). Credentials komen zo nooit
        in de agent-container; de helper wordt met --rm direct opgeruimd."""
        await self.ensure_network()
        args = ["run", "--rm", "--label", _LABEL,
                "--security-opt", "no-new-privileges",
                "--network", self._network,
                "-v", f"{volume}:/workspace", "-w", "/workspace"]
        for key, value in (env or {}).items():
            args += ["-e", f"{key}={value}"]
        args += [image, *cmd]
        return await self._cli_ok(*args, timeout=timeout)

    async def start(self, container_id: str) -> None:
        await self._cli_ok("start", container_id)

    async def stop(self, container_id: str) -> None:
        await self._cli_ok("stop", "-t", "5", container_id)

    async def remove(self, container_id: str) -> None:
        await self._cli_ok("rm", "-f", container_id)

    async def state(self, container_id: str) -> Optional[str]:
        """running | exited | … of None wanneer de container niet (meer) bestaat."""
        code, out, _ = await self._run_cli(
            "inspect", "--format", "{{.State.Status}}", container_id, timeout=15)
        return out.strip() if code == 0 else None

    async def exec(
        self,
        container_id: str,
        cmd: List[str],
        *,
        workdir: str = "/workspace",
        stdin: Optional[bytes] = None,
        timeout: float = _DEFAULT_EXEC_TIMEOUT_S,
    ) -> Dict[str, Any]:
        """Voer een commando uit in de container; output gecapt zodat een
        `cat` van een groot bestand nooit een turn opblaast."""
        args = ["exec", "-w", workdir]
        if stdin is not None:
            args.append("-i")
        args += [container_id, *cmd]
        code, out, err = await self._run_cli(*args, stdin=stdin, timeout=timeout)
        combined = out if not err else (out + ("\n" if out else "") + err)
        truncated = len(combined) > _MAX_OUTPUT_CHARS
        if truncated:
            combined = combined[:_MAX_OUTPUT_CHARS] + "\n… [output afgekapt]"
        return {"exit_code": code, "output": combined, "truncated": truncated}
