"""
services/hooks/hook_runner.py

Runs a single hook and returns what it wrote back.

The contract is deliberately the same one Claude Code uses, so a script written
for one works for the other:

  command hooks — the payload is written to the process's STDIN as one JSON
    object; whatever the process writes to STDOUT is the answer. A non-zero exit
    code is a failure and STDERR is kept as the error. Plain text out is used
    as-is; if the output happens to be a JSON object with a "context" key we use
    that instead, so an endpoint-shaped script works unchanged.

  http hooks — the payload is POSTed as a JSON body. A JSON object response is
    read the same way ("context", else "output"/"text"); anything else is used
    as raw text.

Failures never raise out of here. A hook is by definition foreign code talking
to a foreign system, so the runner always returns a HookResult and lets the
CALLER decide what a failure means (see Hook.on_error).
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from component.logging import get_logger

log = get_logger(__name__)

# Hard ceiling on what a hook may inject, whatever it claims. Context is charged
# per token on every turn, so a runaway backend must not be able to blow up the
# prompt (or the bill) — we truncate and say so rather than refuse the content.
MAX_OUTPUT_CHARS = 100_000


@dataclass
class HookResult:
    ok: bool
    status: str                       # ok | error | timeout
    output: str = ""
    error: Optional[str] = None
    duration_ms: int = 0
    payload: Dict[str, Any] = field(default_factory=dict)


def _extract_text(raw: Any) -> str:
    """Pull the injectable text out of whatever a hook returned."""
    if raw is None:
        return ""
    if isinstance(raw, dict):
        for key in ("context", "output", "text", "content"):
            v = raw.get(key)
            if isinstance(v, str):
                return v
        # A dict without a known key: hand it over verbatim rather than drop it.
        return json.dumps(raw, ensure_ascii=False)
    if isinstance(raw, str):
        text = raw.strip()
        # A script that curls a JSON endpoint prints JSON; read it like a body.
        if text.startswith("{"):
            try:
                return _extract_text(json.loads(text))
            except Exception:  # noqa: BLE001 — not JSON after all; use the text
                return text
        return text
    return str(raw)


def _truncate(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return text[:MAX_OUTPUT_CHARS] + "\n\n[… afgekapt door ND3X: hook-output boven de limiet]"


async def run_hook(hook: Any, payload: Dict[str, Any]) -> HookResult:
    """Fire one hook. Never raises."""
    started = time.monotonic()
    kind = (getattr(hook, "kind", None) or "command").strip().lower()
    timeout = float(getattr(hook, "timeout_seconds", None) or 10)

    def _done(ok: bool, status: str, output: str = "", error: Optional[str] = None) -> HookResult:
        return HookResult(
            ok=ok, status=status,
            output=_truncate(output or ""),
            error=(error or None),
            duration_ms=int((time.monotonic() - started) * 1000),
            payload=payload,
        )

    try:
        if kind == "http":
            return await _run_http(hook, payload, timeout, _done)
        return await _run_command(hook, payload, timeout, _done)
    except asyncio.TimeoutError:
        return _done(False, "timeout", error=f"hook overschreed de timeout van {timeout:g}s")
    except Exception as exc:  # noqa: BLE001 — a hook must never break a turn
        log.warningx("Hook uitvoeren mislukt", hook_id=getattr(hook, "id", None),
                     kind=kind, error=str(exc)[:300])
        return _done(False, "error", error=str(exc)[:1000])


async def _run_command(hook: Any, payload: Dict[str, Any], timeout: float, _done) -> HookResult:
    command = (getattr(hook, "command", None) or "").strip()
    if not command:
        return _done(False, "error", error="hook heeft geen commando")

    proc = await asyncio.create_subprocess_shell(
        command,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(body), timeout=timeout)
    except asyncio.TimeoutError:
        # Leave no orphan: a hung hook keeps a process (and its FDs) alive.
        try:
            proc.kill()
            await proc.wait()
        except Exception:  # noqa: BLE001
            pass
        raise

    out = (stdout or b"").decode("utf-8", errors="replace")
    err = (stderr or b"").decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        return _done(False, "error",
                     error=(err or f"hook eindigde met exitcode {proc.returncode}")[:1000])
    return _done(True, "ok", output=_extract_text(out))


async def _run_http(hook: Any, payload: Dict[str, Any], timeout: float, _done) -> HookResult:
    url = (getattr(hook, "url", None) or "").strip()
    if not url:
        return _done(False, "error", error="hook heeft geen url")

    import httpx

    headers = {"Content-Type": "application/json"}
    for k, v in (getattr(hook, "headers", None) or {}).items():
        if isinstance(k, str) and isinstance(v, str):
            headers[k] = v

    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(url, json=payload, headers=headers)

    if resp.status_code >= 400:
        return _done(False, "error",
                     error=f"HTTP {resp.status_code}: {resp.text[:500]}")
    try:
        return _done(True, "ok", output=_extract_text(resp.json()))
    except Exception:  # noqa: BLE001 — not JSON; the body itself is the answer
        return _done(True, "ok", output=_extract_text(resp.text))
