"""
services/playground/data_guard_llm.py

Spoor B van de data-egress-guard: een KLEIN, LOKAAL model als tweede mening,
bovenop de regels in data_guard.py. Het beoordeelt of container-output
vertrouwelijke klant-/bedrijfsdata (incl. AFGELEIDE AGGREGATEN) bevat — het gat
dat tekstregels niet kunnen zien, zoals "PostNL 11, DHL 7".

Harde randvoorwaarden:
- LOKAAL: het model draait op een lokale/LAN Ollama; de te beoordelen tekst mag
  de machine niet verlaten. Een niet-lokale URL wordt geweigerd (dat zou zelf een
  lek zijn) — dan valt de check stil weg (fail-open op de regels).
- OPTIONEEL: alleen actief met DATA_GUARD_LLM_ENABLED=1 én een model gezet.
- SNEL: alleen aangeroepen als de regels de output al toestaan; op een sample;
  met een harde timeout. Bij timeout/fout standaard FAIL-OPEN (de regels blijven
  de harde vloer), configureerbaar fail-closed voor high-sensitivity.
- GEEN HARDCODED MODEL: de modelnaam komt uit config (DATA_GUARD_LLM_MODEL).
"""
from __future__ import annotations

import ipaddress
import json
import os
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from component.logging import get_logger

log = get_logger(__name__)

_SYSTEM = (
    "Je bent een lokaal data-egress-filter. Beoordeel of de container-output "
    "VERTROUWELIJKE KLANT- of BEDRIJFSDATA bevat die het systeem niet mag "
    "verlaten. Citeer de inhoud NIET. Antwoord UITSLUITEND als JSON: "
    '{\"confidential\": true|false, \"category\": \"...\", \"reason\": \"korte reden zonder de data te herhalen\"}.\n'
    "WEL vertrouwelijk: klant-records, persoonsgegevens, en AFGELEIDE AGGREGATEN "
    "van klantdata (aantallen/verdelingen/statistieken over echte klanten, orders, "
    "zendingen, omzet, vervoerders, steden).\n"
    "NIET vertrouwelijk: infrastructuur-inventaris en technische metadata (namen "
    "van workspaces/servers/containers, schema's, kolomnamen, versienummers, "
    "configuratiesleutels zonder waarden, tellingen van infra-objecten)."
)


def _enabled() -> bool:
    return (os.getenv("DATA_GUARD_LLM_ENABLED") or "").strip().lower() in ("1", "true", "yes", "on")


def _fail_closed() -> bool:
    return (os.getenv("DATA_GUARD_LLM_FAIL_CLOSED") or "").strip().lower() in ("1", "true", "yes", "on")


def _is_local(url: str) -> bool:
    """Alleen localhost/LAN toegestaan — de tekst mag de machine niet verlaten."""
    try:
        host = (urlparse(url).hostname or "").strip()
    except Exception:  # noqa: BLE001
        return False
    if host in ("localhost", ""):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private
    except ValueError:
        return False  # een hostnaam die geen IP is → niet vertrouwd als lokaal


def _sample(text: str, head: int = 8000, tail: int = 2000) -> str:
    if len(text) <= head + tail:
        return text
    return text[:head] + "\n…\n" + text[-tail:]


async def llm_second_opinion(text: str, *, db: Any = None) -> Optional[Dict[str, Any]]:
    """Return {allowed, reason} van het lokale model, of None wanneer de check
    niet draaide (uit, geen model, niet-lokale URL, of fail-open bij timeout)."""
    if not _enabled() or not (text or "").strip():
        return None
    model = (os.getenv("DATA_GUARD_LLM_MODEL") or "").strip()
    if not model:
        return None  # geen hardcoded model — zonder config geen check
    url = (os.getenv("DATA_GUARD_LLM_URL") or "http://localhost:11434").rstrip("/")
    if not _is_local(url):
        log.warningx("data-guard LLM overgeslagen: niet-lokale URL (lek-risico)", url=url)
        return None
    timeout = float(os.getenv("DATA_GUARD_LLM_TIMEOUT") or 2.5)

    payload = {
        "model": model,
        "format": "json",
        "stream": False,
        "options": {"temperature": 0},
        "messages": [
            {"role": "system", "content": _SYSTEM},
            {"role": "user", "content": "Container-output:\n" + _sample(text)},
        ],
    }
    try:
        import httpx
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(f"{url}/api/chat", json=payload)
            resp.raise_for_status()
            content = (resp.json().get("message") or {}).get("content") or "{}"
            data = json.loads(content)
        confidential = bool(data.get("confidential"))
        reason = f"lokaal model: {data.get('category') or 'vertrouwelijke data'}"
        return {"allowed": not confidential, "reason": reason}
    except Exception as exc:  # noqa: BLE001 — beschikbaarheid mag de playground niet breken
        if _fail_closed():
            log.warningx("data-guard LLM fout → fail-closed (blokkeer)", error=str(exc)[:200])
            return {"allowed": False, "reason": "data-guard-model niet bereikbaar (fail-closed)"}
        log.warningx("data-guard LLM fout → fail-open (regels blijven de vloer)", error=str(exc)[:200])
        return None
