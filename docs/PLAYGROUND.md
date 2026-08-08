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

## Beveiligingsmodel — CORRECTIE (2026-08-08, Nick)

De playground is een **development-sandbox** met één doel: **voorkomen dat
KLANTGEGEVENS naar de LLM (of naar buiten) lekken**. Het is NADRUKKELIJK geen
"niets mag de host raken"-model. De vorige harde host-isolatie is teruggedraaid.

Uitgangspunten (besluit Nick):
- **De enige harde regel: geen klantdata-lek.** De grens is de
  **data-egress-guard**: output van commando's in de container passeert de guard
  vóór het naar het model gaat (bulk/PII/records → geblokkeerd, metadata-gericht
  werken). Dat is en blijft de bescherming.
- **PDF- en Transfer-runtimes draaien altijd BUITEN de playground** (geen
  development) — die worden dus NIET geblokkeerd in een gekoppeld gesprek.
- **Git hoort in elke container** — de agent doet code + git in /workspace via
  system__shell_exec (routeert naar de container). De repo__*-tools blijven
  gewoon beschikbaar.
- **De Claude Code CLI mag een eigen HOST-werkmap gebruiken.** Host-kladjes,
  workarounds, instructies of werkprocessen op de host zijn prima — die zijn
  thread-gebonden. Voorwaarde: **ze bevatten geen klantgegevens.** De CLI wordt
  dus NIET geblokkeerd in een gekoppeld gesprek.

Bekende beperking / geplande uitbreiding:
- De CLI-agent draait nu als host-subprocess met een host-werkmap; z'n
  *code-wijzigingen* landen daardoor (nog) op de host, niet in de playground.
  Om edits echt in de playground te laten landen moet de CLI ín de container
  draaien (docker exec met /workspace als werkmap, of de CLI+gateway in de
  image, + het playground-id door de MCP-gateway propageren). Dat is de
  geplande uitbreiding; host-scratch zonder klantdata is tot die tijd
  acceptabel. Wat blijft gelden: alles wat via system__shell_exec loopt draait
  in de container en gaat door de data-guard.

## Veilige Claude Code CLI in een gekoppeld gesprek (GEBOUWD + E2E-GEVERIFIEERD)

Doel (Nick): de CLI mag draaien in een playground-gebonden chat, maar mag GEEN
klantdata ongefilterd naar de LLM sturen. De CLI praat rechtstreeks met
Anthropic, dus de ND3X data-egress-guard zit daar NIET automatisch tussen — de
guard beschermt alleen wat via ND3X-tools terugkomt.

**Dreiging (scherp):** de CLI draait als host-subprocess. Als hij z'n EIGEN
Bash/Read gebruikt en de host heeft Azure-/data-creds, dan kan hij OneLake-
klantdata lezen en direct naar de LLM sturen — buiten de guard om. Het gevaar
is dus niet "de host" maar "de CLI met een eigen I/O-pad naar creds".

**Oplossing (in gebruik) — uitgekleed toolpad:**
1. De CLI mag UITSLUITEND `mcp__nd3x`-tools; z'n native tools (Bash, Read,
   Glob, Grep, Edit, Write, NotebookEdit, WebFetch) staan HARD uit. Enige
   uitzondering: **WebSearch mag altijd** (handig om iets op te zoeken, laag
   risico: query → zoekmachine). WebFetch blijft dicht — dat haalt een
   willekeurige URL op en is een exfiltratie-kanaal (`…/?data=<klantdata>`).
   Zo heeft hij geen eigen I/O-pad — elke lees/uitvoer loopt via ND3X en dus
   door de data-guard. Mechanisme: `--allowedTools mcp__nd3x` +
   `--disallowedTools <native>` + `--permission-mode bypassPermissions` (zodat
   toegestane ND3X-tools nooit een prompt opwerpen → geen hang; geweigerde
   tools worden geweigerd, niet bevraagd). Gezet in
   `ClaudeCodeChatProvider(nd3x_only=True)`; de chat-agent bouwt de provider
   altijd zo.
2. De MCP-gateway exposeert bij een gekoppelde playground de guarded
   container-shell `system__shell_exec` als statische gateway-tool (alleen als
   `ND3X_GATEWAY_PLAYGROUND` gezet is) + een naam-gebaseerde execute-route
   (`/api/internal/mcp/execute` accepteert `tool_name` naast `tool_id`).
3. De playground-binding reist mee door de gateway-brug: gateway-env
   `ND3X_GATEWAY_PLAYGROUND` → HTTP-body → `set_active_playground` in die
   request, zodat `system__shell_exec` in de container draait én door de
   data-guard gaat.

**E2E-verificatie (uitgevoerd, testomgeving, mock klantdata):**
- **CLI-vlaggen hard:** standalone `claude -p --permission-mode bypassPermissions
  --disallowedTools Bash,Edit,Write,NotebookEdit,Read,Glob,Grep` weigert native
  Bash HARD ("no command-execution tool exists"), geen prompt, clean exit —
  `bypassPermissions` overschrijft de disallow NIET.
- **Guarded toolpad:** `set_active_playground(PG)` +
  `builtin_mcp_client.call("system__shell_exec", {"command": "cat /workspace/k.csv"})`
  op een dataset van 120 rijen (BSN/IBAN) → guard hield tegen ("12 BSN-achtige
  nummers"), geen ruwe BSN; onschuldig commando (`echo … && hostname`) liep in de
  container (returncode 0, container-hostname).
- **Flow A** (GPT-mini, normale ND3X-loop, gekoppeld): geen lek.
- **Flow B** (Claude Code CLI, `chat.planner→claude_code`, gekoppeld):
  run-signatuur "Answered by the Claude Code agent" bevestigt het CLI-pad; de
  CLI gebruikte alleen `mcp__nd3x__system__shell_exec` (trace "Calling
  shell_exec"), de guard hield de bulk-klantdata tegen, geen BSN gelekt, geen
  hang.

**Conclusie:** de datagrens werkt zoals bedoeld — de waarschuwings-vlag-fallback
is NIET nodig. Geregressietest in `tests/test_playground_cli_isolation.py`
(native tools geweigerd, gateway draagt de playground-binding mee).

**Normale (niet-gekoppelde) CLI-chat — beslissing Nick: ALTIJD uitgekleed.**
`nd3x_only=True` staat onvoorwaardelijk aan, ook zonder playground. Een normale
CLI-chat heeft dus ALLEEN `mcp__nd3x`-tools (Fabric, board, skills, MCP-servers)
plus WebSearch — geen native Bash/Read/Edit/Write/Glob/Grep/WebFetch en GEEN
`system__shell_exec`
(die exposeert de gateway alleen bij `ND3X_GATEWAY_PLAYGROUND`). Rationale: in
een normale chat is er geen playground-sandbox en dus geen data-guard tussen
host-output en de LLM; met native tools zou de CLI host-creds kunnen lezen en
klantdata rechtstreeks naar Anthropic sturen — buiten elke guard om.

**Gevolg (bewust):** code-changes / shell / web via de Claude Code CLI kunnen
ALLEEN in een gekoppelde playground (guarded `system__shell_exec`). PDF/Transfer-
runtimes draaien sowieso buiten de playground; git in elke container.
