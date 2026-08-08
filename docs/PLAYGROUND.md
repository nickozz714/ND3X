# Playground — design (v1, vastgesteld 2026-08-07)

Een **playground** is een uitvoeringsomgeving van een project: een geïsoleerde
Docker-container waarin de agent (en de gebruiker) veilig kan werken — repos
clonen, bestanden bewerken, commando's draaien — zonder de host te raken. De
playground is nadrukkelijk **géén aparte chat-wereld**: de bestaande chat
koppelt eraan en stuurt hem aan.

## Kernmodel (besluiten van Nick, 2026-08-07)

1. **Chat koppelt aan playground.** Eén chatsysteem; een gesprek kan aan een
   playground gebonden worden. Vanaf dat moment voeren de shell-, bestands- en
   git-tools van de agent uit BINNEN de container (zelfde gesprek, zelfde
   skills/grants, ander uitvoeringsdoel). Chats en cognition versnipperen dus
   niet over wegwerp-containers.
2. **Meerdere playgrounds per project, gedeeld.** Elk (effectief) projectlid
   ziet en gebruikt de playgrounds van het project — consistent met
   project = workspace en Teams v1. Naam + maker zichtbaar.
3. **v1-scope GUI:** agent-gedreven werken + bestandsbrowser van `/workspace`
   + commando-uitvoerlog, én een interactieve terminal (WebSocket), én de
   host-side **publish-naar-git**-actie.

## Entiteiten

```
playgrounds   id (uuid), org_id, project_id FK, name, status
              (creating|running|stopped|error|expired), image, container_id,
              created_by, cpu_limit, mem_limit_mb, allow_network (bool),
              ttl_hours, expires_at, repos (JSON: gecloonde repo-refs),
              created_at, updated_at, last_used_at
assistant_threads.playground_id   (nullable FK) — de chat-koppeling
```

## Levenscyclus

- **Create**: `docker run -d` met limieten (`--cpus`, `--memory`,
  `--pids-limit`, `--security-opt no-new-privileges`), een **named volume**
  per playground gemount op `/workspace` (stop/start verliest niets), geen
  host-mounts, netwerk `bridge` of `none` (instelling `allow_network`).
  Base-image: dev-image met git/python/node. Bij aanmaak worden gekozen
  repositories uit de project-Repositories-registry in `/workspace` gecloond.
- **TTL-reaper**: DynamicScheduler-taak stopt en ruimt verlopen playgrounds op
  (status `expired`; volume weg bij expliciet verwijderen).
- **Start/stop/verwijder** via de GUI en API; alles project-gescoped
  (require_project + effectief lidmaatschap; besloten projecten gelden ook hier).

## Uitvoering in de container

- **Toolrouting**: is een thread aan een playground gebonden, dan routeren de
  builtin shell/bestands-tools van de agent naar `docker exec` in die container
  (workdir `/workspace`, timeouts, output-cap). De host-varianten zijn dan NIET
  bereikbaar — de binding is een harde uitvoeringscontext, geen voorkeur.
- **Terminal**: WebSocket-endpoint ↔ `docker exec` met pty (xterm.js in de FE).
- **Bestands-API**: lijst/lees/schrijf onder `/workspace` via exec/tar — voedt
  de bestandsbrowser in het playground-scherm.

## Publish (credentials blijven buiten de agent-container)

Pushen gebeurt nooit vanuit de agent-container. De **publisher-sidecar**: een
kortlevende container (git-image) die het `/workspace`-volume mount, het
repo-token als ephemeral env krijgt, pusht en verdwijnt. De agent heeft geen
procesruimte in die sidecar → een gecompromitteerde playground kan geen
credentials lekken. API: `POST /playgrounds/{id}/publish {repo, branch}`.

## FE (onder "Gebruik")

Playgrounds-scherm: per actief project een lijst (naam, status, image, TTL,
maker) + detail met bestandsbrowser, terminal, uitvoerlog en publish-knop, en
een chatpaneel/koppeling ("werk in deze playground" zet de thread-binding).
In de chat zelf: een playground-picker naast de modelkeuze.

## Beveiliging & tenancy

Container per playground; geen host-mounts; resource-caps; non-root; egress
instelbaar; org/project-scoping op elke route; capability-grants van het
project bepalen de skills/tools van de agent — exact het bestaande
enforcement-mechanisme (fase 4/6/7 + Teams v1).

## Fasering

1. **BE-fundament** — model + PlaygroundService (docker-CLI runtime, create/
   start/stop/delete, TTL-reaper) + routes + exec/bestands-API; tests met
   gemockte docker-laag.
2. **Toolrouting** — thread-binding + builtin shell/file-tools in de container.
3. **FE** — scherm (lijst/detail/bestanden/publish) + chat-koppeling.
4. **Terminal** (WebSocket/pty) + publisher-sidecar.

## Addendum v1.1 (2026-08-07, na review Nick)

- **Repos bij aanmaken**: kies bekende repositories uit de project-registry
  (URL + token via diens Secret) óf geef een losse clone-URL met optioneel
  token. Auth gaat als git http.extraHeader uit een env-var in de kortlevende
  clone-helper; tokens worden nooit in argv gezet en NOOIT opgeslagen — de
  playground-rij bewaart alleen {name, url, source, authenticated}.
- **Services in de playground** (API's/scripts/MCP-servers, bijv. voor Fabric):
  containers blijven draaien, dus achtergrondprocessen kunnen. Per playground
  zijn `ports` op te geven; die worden op willekeurige localhost-poorten
  gepubliceerd (poortmap zichtbaar in het detail). Alles blijft geïsoleerd —
  bereikbaar op 127.0.0.1, nooit extern.
- **Data-egress-guard** (per playground, default AAN): output die vanuit de
  container richting het LLM gaat passeert services/playground/data_guard.py —
  regelgebaseerd v1: bulk-records (CSV/JSON-lines), BSN's (11-proef), IBAN's,
  e-mailbulk → INHOUD geblokkeerd met een instructie om metadata-gericht te
  werken (schema's, kolomnamen, aantallen). Bewust géén cloud-LLM-classifier
  (dat zou zelf een lek zijn); een lokale-model-classifier kan later als extra
  laag bovenop deze harde ondergrens.
- **Fase 2 gerealiseerd**: threads binden via PATCH (playground_id, gevalideerd
  op het project), de ask-runner zet de uitvoeringscontext (contextvar), en
  system__shell_exec routeert dan naar de container (host-scripts shell__* zijn
  in een gebonden gesprek bewust onbereikbaar).

## Fase 4 (2026-08-08): publisher-sidecar, interactieve terminal, hardening

- **Publisher-sidecar** — `POST /playgrounds/{id}/publish` {repo, branch?,
  message?, token? | token_secret?}: commit (optioneel) + push draait in een
  KORTLEVENDE helper-container (`run_ephemeral`, mét netwerk) op hetzelfde
  volume. Auth gaat als git `http.extraHeader` uit een env-var; het token
  (direct meegegeven of server-side geresolved uit de KeyVault via
  `token_secret`) komt nooit in de agent-container, nooit in argv en wordt
  nergens opgeslagen.
- **Interactieve terminal** — `WS /playgrounds/{id}/terminal?token=<jwt>`:
  een echte pty (stdlib `pty` + `docker exec -it`) gepompt over de WebSocket;
  tekstframes zijn toetsaanslagen, `{"resize":[cols,rows]}` zet de pty-grootte.
  FE: xterm.js (+fit-addon) in het playground-detail. Auth via query-token
  (browser-WS kan geen Authorization-header zetten), gevalideerd met dezelfde
  JWT-decoder; org-check tegen de playground.
- **Hardening-notitie (non-root)**: de agent-container draait nu als de
  default-user van de image (meestal root binnen de container-namespace) met
  `--security-opt no-new-privileges`, cpu/mem/pids-caps en zonder host-mounts.
  Een verdere stap is `--user 1000:1000` + een tmpfs-home; dat breekt echter
  `apt/pip install` in de python/node/java-presets (root nodig voor
  systeempakketten). Besluit: no-new-privileges + caps + geïsoleerd volume is
  de v1-hardening; non-root wordt heroverwogen zodra er per-preset non-root
  images zijn (bv. met pre-installed toolchains).
