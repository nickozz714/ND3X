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

## Fase 5 (2026-08-08): Azure-login per container + RDP-onderzoek

### Azure-login doorgeven (GEBOUWD)
`POST /playgrounds/{id}/az-login` geeft een az-sessie aan de container. Het
hergebruikt exact het bestaande ND3X az-login-patroon: az bewaart zijn sessie
als bestanden in `~/.azure` (`msal_token_cache.json` + `azureProfile.json`,
optioneel `service_principal_entries.json`); de refresh-token daarin laat az
zelf nieuwe access-tokens ophalen. Het endpoint:
- **zonder body** → kopieert de HUIDIGE az-sessie van de ND3X-host
  (`AZURE_CONFIG_DIR`/`~/.azure`) naar de container-`~/.azure`;
- **met `files`** → schrijft meegegeven tokenbestanden (dezelfde namen), zodat
  een gebruiker zijn lokaal-gegenereerde `az login`-sessie kan doorgeven.
De tokens gaan via `exec`-stdin naar binnen (niet in argv, niet naar de LLM) en
worden nergens op de playground-rij bewaard. Voorwaarde: de `az` CLI moet in de
image staan (of door de agent geïnstalleerd worden) — de tokens werken los van
de CLI-installatie. FE: knop "Azure-login doorgeven" in het playground-detail.

Vervolg (op de plank): een gestandaardiseerde/getemplatede **Transfer** voor
az-token-sync (pc van de gebruiker of een andere machine → playground óf ND3X
zelf), met ondersteuning voor meerdere profielen — zodat token-sync een
herbruikbare route wordt i.p.v. een handmatige actie.

### Playground via RDP-sessie (ONDERZOEK — nog NIET bouwen)
Vraag: soms vereist toegang een interactieve RDP-login; kan een playground
daarachter draaien? Bevindingen/ontwerprichting:
- **Twee heel verschillende dingen.** (a) De playground zelf via RDP bedienen
  (grafische desktop i.p.v. terminal), of (b) de playground laten inloggen op
  een EXTERNE Windows/RDP-host om daar bij data/tools te komen. (b) is wat de
  use-case ("soms moeten we inloggen in een RDP-sessie voor toegang") suggereert.
- **Voor (a)** zou de container een desktop + RDP/VNC-server moeten draaien
  (xrdp of een Kasm/Guacamole-achtige stack) en de FE een web-RDP-client
  (Apache Guacamole `guacd` + guacamole-client, of noVNC). Zwaar: extra
  sidecar-container(s), veel geheugen, en het huidige harde beveiligingsmodel
  (no-new-privileges, caps, geen host-mounts) moet opnieuw tegen het licht.
- **Voor (b)** heeft de container een RDP-CLIENT nodig (`xfreerdp`) + credentials;
  dan is dit eerder een credential-/token-doorgeefprobleem (zie de az-login- en
  Transfer-aanpak hierboven) dan een nieuwe runtime. Interactieve MFA op de
  RDP-host blijft het lastige punt.
- **Voorstel volgorde als we dit oppakken:** eerst (b) met `xfreerdp` in een
  Fabric/Windows-toolimage + credentialdoorgifte via het bestaande
  secret-/Transfer-mechanisme (geen nieuwe infra). (a) pas als er echt een
  grafische desktop nodig is; dan Guacamole als aparte, apart-beveiligde dienst
  ontwerpen. Beide expliciet buiten de huidige scope gehouden.

## Host-isolatie bij een gekoppeld gesprek (2026-08-08)

Eis (Nick): zodra een chat-thread aan een playground hangt, moet ÁLLES in de
container draaien — niets op de host, ook geen CLI-agent. Audit van alle
uitvoeringspaden + de afgedwongen regels:

**Nu afgedwongen (geen host-uitvoering meer bij een binding):**
- `system__shell_exec` → routeert naar de container (bestond al; de normale
  ReAct-loop erft de contextvar via create_task, ook voor subagents/dispatch).
- `shell__*` (host-scripts) → geblokkeerd.
- `repo__*` (git op de host tegen host-clones) → geblokkeerd; de agent gebruikt
  git in /workspace via system__shell_exec + de publisher-sidecar om te pushen.
- Host-subprocess-tools `pdf__render`, `image__generate`, `transfer_run_route`,
  `transfer_test_endpoint`, `transfer_define_connector`, `system__az_login`
  → geblokkeerd (draaien pandoc/latex, connector-runtimes of `az` op de host).
- **CLI-agent (Claude Code) in agent-mode → geweigerd** in een gebonden gesprek
  (pipeline_runner): die start z'n eigen proces met host-werkmap en omzeilt de
  routering volledig. De gebruiker kiest een gewoon (niet-CLI) chat-planner-
  model; de agent draait dan z'n shell in de container. Tegelijk vervalt
  daarmee het gateway-context-lek (de MCP-gateway/HTTP-brug draait alleen bij
  een CLI-run).

**Bewust NIET geblokkeerd** (project-data/API, geen host-code-uitvoering):
text__*/file_* (ND3X-projectdocstore), board__*, workflow__*, secret__list,
fabric_data_agent_query, web_search, task__*. Deze raken de projectstore/DB,
niet de host-uitvoeringsomgeving.

**Geplande uitbreidingen (om de CLI-agent te ONDERSTEUNEN i.p.v. te weigeren):**
1. **Claude Code CLI ín de container draaien** — de CLI + MCP-gateway in de
   image, of via `docker exec` met /workspace als werkmap; inclusief OAuth-
   token-injectie in de container. Dan werkt agent-mode ook onder een binding.
2. **Gateway-context-propagatie** — het playground-id meesturen door
   `--mcp-config` env → gateway → HTTP-body naar `/api/internal/mcp/execute`,
   en daar via set_active_playground in de request-context zetten. Nodig zodra
   (1) er is, zodat mcp__nd3x__system__shell_exec ook vanuit de CLI de container
   raakt.
3. **git/pdf/transfer in de container** — vergt die runtimes in de image;
   voorlopig geblokkeerd i.p.v. gerouteerd (pragmatische keuze).
