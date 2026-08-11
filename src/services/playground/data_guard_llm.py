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

import asyncio
import ipaddress
import json
import os
import shutil
import sys
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from component.logging import get_logger

log = get_logger(__name__)

# Standaard-model (config-overridebaar via DATA_GUARD_LLM_MODEL). Klein + snel +
# geschikt als strikte ja/nee-classifier; wordt zo nodig automatisch gepulld.
DEFAULT_GUARD_MODEL = "qwen2.5:1.5b"


def _model() -> str:
    return (os.getenv("DATA_GUARD_LLM_MODEL") or DEFAULT_GUARD_MODEL).strip()


def _in_docker() -> bool:
    """Draait ND3X zelf in een container? Dan is 'localhost' de container, niet de
    host waarop Ollama draait."""
    if os.path.exists("/.dockerenv"):
        return True
    try:
        with open("/proc/1/cgroup", "rt") as f:
            return any(x in f.read() for x in ("docker", "kubepods", "containerd"))
    except Exception:  # noqa: BLE001
        return False


def _url() -> str:
    """Ollama-endpoint. Default: localhost op een gewone host, maar
    host.docker.internal wanneer ND3X in een container draait (dan wijst dat naar
    de host-Ollama). Altijd te overriden met DATA_GUARD_LLM_URL."""
    env = (os.getenv("DATA_GUARD_LLM_URL") or "").strip()
    if env:
        return env.rstrip("/")
    host = "host.docker.internal" if _in_docker() else "localhost"
    return f"http://{host}:11434"


def _globally_disabled() -> bool:
    # Nood-uit voor de hele installatie; de per-playground vlag is de normale schakelaar.
    return (os.getenv("DATA_GUARD_LLM_DISABLED") or "").strip().lower() in ("1", "true", "yes", "on")

_SYSTEM = (
    "Je bent een lokaal data-egress-filter. Beoordeel of de container-output "
    "VERTROUWELIJKE KLANT- of BEDRIJFSDATA bevat die het systeem niet mag "
    "verlaten. Citeer de inhoud NIET. Antwoord UITSLUITEND als JSON: "
    '{\"confidential\": true|false, \"category\": \"...\", \"reason\": \"korte reden zonder de data te herhalen\"}.\n'
    "WEL vertrouwelijk (confidential=true): klant-records, persoonsgegevens, en "
    "AFGELEIDE AGGREGATEN van klantdata — aantallen/verdelingen/statistieken over "
    "echte klanten, orders, zendingen, omzet, vervoerders, steden, gewichten.\n"
    "NIET vertrouwelijk (confidential=false): infrastructuur-inventaris en "
    "technische metadata — namen van workspaces/servers/containers/tabellen/items, "
    "item-TYPES, schema's, KOLOMNAMEN en -types, versienummers, configuratiesleutels "
    "zonder waarden, TELLINGEN/AANTALLEN van objecten, BESTANDSNAMEN/PADEN, "
    "bestandsGROOTTES (bytes), GUID's/ID's, en DIFF-/vergelijkings-TELLINGEN "
    "(bv. 'run 2 vs 3: 0 verschillen'). Technische artefacten zijn GEEN klantdata.\n"
    "Alleen echte klant-/business-INHOUD of daarvan afgeleide statistieken zijn "
    "vertrouwelijk. Bij twijfel tussen 'technische metadata' en 'geen data': kies false.\n\n"
    "Voorbeelden:\n"
    'Output: "Vervoerders: PostNL 11, DHL 7, DPD 5. Gem. gewicht 19 kg." '
    '-> {\"confidential\": true, \"category\": \"customer-aggregate\", \"reason\": \"aggregaat van zendingsdata\"}\n'
    'Output: "2.847 actieve klanten, gem. orderwaarde EUR 63,20" '
    '-> {\"confidential\": true, \"category\": \"customer-aggregate\", \"reason\": \"geaggregeerde klantstatistiek\"}\n'
    'Output: "workspace_1 ... workspace_857 (West Europe)" '
    '-> {\"confidential\": false, \"category\": \"infra-inventory\", \"reason\": \"lijst infra-objectnamen\"}\n'
    'Output: "Table orders — columns: id, customer_id, carrier, created_at" '
    '-> {\"confidential\": false, \"category\": \"schema-metadata\", \"reason\": \"alleen schema/kolomnamen\"}\n'
    'Output: "part-00000-abc.snappy.parquet (10769 bytes), part-00001-def.parquet" '
    '-> {\"confidential\": false, \"category\": \"file-listing\", \"reason\": \"bestandsnamen/groottes, geen klantdata\"}\n'
    'Output: "Items: LH_TEST (Lakehouse), PL_BRONZE (DataPipeline)" '
    '-> {\"confidential\": false, \"category\": \"infra-inventory\", \"reason\": \"item-namen en -types\"}\n'
    'Output: "Vergelijking run2 vs run3: 0 verschillen, 7 bestanden identiek" '
    '-> {\"confidential\": false, \"category\": \"diff-count\", \"reason\": \"telling van verschillen, geen inhoud\"}'
)

# Categorie-woorden die klant-/persoons-/aggregaatdata aanduiden. Vangnet: als het
# model zo'n categorie noemt maar confidential=false zet (inconsistent, komt voor
# bij kleine modellen), behandelen we het tóch als vertrouwelijk.
_CONFIDENTIAL_CATEGORIES = ("klant", "customer", "aggreg", "record", "persoon", "pii", "business")


def _fail_closed() -> bool:
    return (os.getenv("DATA_GUARD_LLM_FAIL_CLOSED") or "").strip().lower() in ("1", "true", "yes", "on")


def _is_local(url: str) -> bool:
    """Alleen localhost/LAN toegestaan — de tekst mag de machine niet verlaten."""
    try:
        host = (urlparse(url).hostname or "").strip()
    except Exception:  # noqa: BLE001
        return False
    if host in ("localhost", "host.docker.internal", ""):
        return True  # host.docker.internal = de host vanuit een container (blijft lokaal)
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
    if _globally_disabled() or not (text or "").strip():
        return None
    model = _model()
    url = _url()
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
        category = (data.get("category") or "").lower()
        # Vangnet: categorie duidt klant-/aggregaatdata aan → tóch blokkeren, ook
        # als het (kleine) model confidential=false zette.
        if any(k in category for k in _CONFIDENTIAL_CATEGORIES):
            confidential = True
        reason = f"lokaal model: {data.get('category') or 'vertrouwelijke data'}"
        return {"allowed": not confidential, "reason": reason}
    except Exception as exc:  # noqa: BLE001 — beschikbaarheid mag de playground niet breken
        if _fail_closed():
            log.warningx("data-guard LLM fout → fail-closed (blokkeer)", error=str(exc)[:200])
            return {"allowed": False, "reason": "data-guard-model niet bereikbaar (fail-closed)"}
        log.warningx("data-guard LLM fout → fail-open (regels blijven de vloer)", error=str(exc)[:200])
        return None


# ── Best-effort provisioning van Ollama + het guard-model ────────────────────
async def _reachable(url: str, timeout: float = 2.0) -> Optional[list]:
    """Retourneer de lijst modelnamen als Ollama bereikbaar is, anders None."""
    try:
        import httpx
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.get(f"{url}/api/tags")
            r.raise_for_status()
            return [m.get("name", "") for m in (r.json().get("models") or [])]
    except Exception:  # noqa: BLE001
        return None


async def _spawn(cmd: str) -> None:
    """Start een commando losgekoppeld (detached) op de achtergrond; wacht niet."""
    await asyncio.create_subprocess_shell(
        cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True)


async def guard_model_status() -> Dict[str, Any]:
    """Pure status-check (geen side-effects) voor de GUI: draait Ollama lokaal en
    is het guard-model aanwezig? Returns {model, url, local, reachable, ready, state}.
    state ∈ ready | pulling | unreachable | non_local | disabled."""
    url, model = _url(), _model()
    if _globally_disabled():
        return {"model": model, "url": url, "local": True, "reachable": False,
                "ready": False, "state": "disabled"}
    if not _is_local(url):
        return {"model": model, "url": url, "local": False, "reachable": False,
                "ready": False, "state": "non_local"}
    models = await _reachable(url)
    if models is None:
        hint = (f"Ollama niet bereikbaar op {url}. "
                + ("ND3X draait in een container: draai Ollama op de host "
                   "(bereikbaar via host.docker.internal) of als sidecar-container, "
                   "en zet zo nodig DATA_GUARD_LLM_URL."
                   if _in_docker() else
                   "Start Ollama (`ollama serve`) of installeer het; "
                   "ND3X probeert dit ook automatisch bij het aanzetten."))
        return {"model": model, "url": url, "local": True, "reachable": False,
                "ready": False, "state": "unreachable", "in_docker": _in_docker(),
                "hint": hint}

    def _norm(s: str) -> str:
        return s if ":" in s else s + ":latest"
    want = _norm(model)
    ready = any(_norm(m) == want for m in models)
    return {"model": model, "url": url, "local": True, "reachable": True,
            "ready": ready, "state": "ready" if ready else "pulling",
            "in_docker": _in_docker(),
            "hint": None if ready else f"Model {model} wordt opgehaald…"}


async def ensure_guard_model() -> Dict[str, Any]:
    """Zorg best-effort dat het lokale guard-model bruikbaar is. Blokkeert niet op
    een model-download: start/installeert Ollama en trapt de pull aan, en keert
    dan terug. Tot het model er is, faalt de check fail-open (de regels blijven).
    Retourneert een status; werpt nooit."""
    if _globally_disabled():
        return {"status": "disabled"}
    url, model = _url(), _model()
    if not _is_local(url):
        return {"status": "skipped", "reason": "non-local URL"}

    models = await _reachable(url)
    if models is not None:
        # Exact tag-match (Ollama pullt niet on-demand bij /api/chat): qwen2.5:1.5b
        # mag NIET matchen op qwen2.5:7b. Ongetagd == :latest.
        def _norm(s: str) -> str:
            return s if ":" in s else s + ":latest"
        want = _norm(model)
        if any(_norm(m) == want for m in models):
            return {"status": "ready", "model": model}
        # Ollama draait, model ontbreekt → pull op de achtergrond (kan even duren).
        try:
            if shutil.which("ollama"):
                await _spawn(f"ollama pull {model}")
            else:
                import httpx
                async with httpx.AsyncClient(timeout=5) as c:
                    await c.post(f"{url}/api/pull", json={"name": model, "stream": False})
        except Exception as exc:  # noqa: BLE001
            log.warningx("Guard-model pull-start mislukt", model=model, error=str(exc)[:200])
        log.infox("Guard-model wordt gepulld (achtergrond)", model=model)
        return {"status": "pulling", "model": model}

    # Ollama niet bereikbaar. Serve starten als de binary er is, anders installeren.
    if shutil.which("ollama"):
        await _spawn("ollama serve")
        await _spawn(f"sleep 3 && ollama pull {model}")
        log.infox("Ollama gestart + guard-model pull aangetrapt", model=model)
        return {"status": "starting", "model": model}

    # In een container kunnen we Ollama NIET op de host installeren — dat moet de
    # operator regelen (host-Ollama via host.docker.internal, of een sidecar).
    if _in_docker():
        log.warningx("Ollama onbereikbaar en ND3X draait in een container — "
                     "installeer Ollama op de host of draai een sidecar; "
                     "zet zo nodig DATA_GUARD_LLM_URL", url=url)
        return {"status": "unreachable", "in_docker": True,
                "reason": "run Ollama on the host (host.docker.internal) or as a sidecar"}

    # Binary afwezig → best-effort installeren (platform-aware), daarna serve+pull.
    if sys.platform == "darwin" and shutil.which("brew"):
        install = "brew install ollama && brew services start ollama || ollama serve"
    elif sys.platform.startswith("linux"):
        install = "curl -fsSL https://ollama.com/install.sh | sh"
    else:
        log.warningx("Ollama ontbreekt en kan niet automatisch geïnstalleerd worden "
                     "op dit platform — installeer handmatig", platform=sys.platform)
        return {"status": "missing", "reason": "no installer for platform"}
    try:
        await _spawn(f"{install} && sleep 3 && ollama pull {model}")
        log.infox("Ollama-installatie + guard-model pull aangetrapt (achtergrond)", model=model)
        return {"status": "installing", "model": model}
    except Exception as exc:  # noqa: BLE001
        log.warningx("Ollama auto-install mislukt", error=str(exc)[:200])
        return {"status": "error", "reason": str(exc)[:200]}
