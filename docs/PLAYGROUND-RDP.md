# Playground via RDP — ontwerp (ONDERZOEK, nog NIET bouwen)

Dit is een ontwerp-doc, geen implementatie. Het legt de twee varianten vast, wat
er al herbruikbaar is, en — cruciaal — de beveiligingsimpact t.o.v. de
data-egress-guard. Besluit over bouwen/volgorde ligt bij Nick.

## Twee varianten

### (b) De playground logt in op een EXTERNE RDP-host  — voorkeur: dit eerst
De container krijgt een **RDP-client** (`xfreerdp`) en verbindt met een externe
Windows/RDP-host om daar bij data/tools te komen. Dit is vooral een
**credential-doorgeefprobleem**, geen nieuwe runtime.

- **Image**: een tool-image met `xfreerdp` (+ evt. een Fabric/Windows-toolset).
- **Credentials**: hergebruik het bestaande az-login/secret-patroon —
  `playground_service.az_login()` (`src/services/playground/playground_service.py:346`)
  pusht tokens/bestanden **via exec-stdin** de container in (niet in argv, niet
  naar de LLM, niet op de rij bewaard). RDP-credentials kunnen exact zo, of via
  de nieuwe **Azure Profielen** / het `Secret`-model.
- **Knelpunt**: interactieve **MFA** op de RDP-host. Een niet-interactieve login
  vergt of een service-account zonder MFA, of een vooraf-goedgekeurde sessie.
- **Runtime-hook**: geen nieuwe infra nodig; de agent/gebruiker start `xfreerdp`
  via de bestaande shell/terminal. Voor een grafische weergave in de browser is
  alsnog variant (a)-infra nodig (zie onder) — anders is (b) puur "de container
  praat RDP naar buiten", zonder desktop-UI in ND3X.

### (a) De playground ZELF als grafische desktop via RDP/VNC
De container draait een lightweight desktop + een remote-desktop-server, en de
browser toont die.

- **In de container**: een desktop-environment (bv. XFCE) + `xrdp` **of** een
  VNC-server. Nu bestaat er geen enkel image hiervoor — alle presets zijn
  CLI-only Debian (`playground_service.py:39`).
- **Web-client**: **noVNC + websockify** (VNC → WebSocket) of **Apache
  Guacamole** (`guacd` + client) als **sidecar-container**.
- **Zwaar**: extra image(s), een persistente sidecar, en meer geheugen/CPU.

## Wat er al herbruikbaar is (referentie-infra)

| Bouwsteen | Waar | Nut voor RDP |
|---|---|---|
| Poort-publicatie op **127.0.0.1** (willekeurige host-poort) | `docker_runtime.py:114` (`-p 127.0.0.1:0:<port>`), `port_map()` `:119` | Een VNC/RDP-poort lokaal exposen (nooit extern) |
| **WebSocket + JWT-query-auth** (browser-WS kan geen Authorization-header) | `playground_router.py:196` (`WS /{id}/terminal`), auth `:214`; Vite ws-proxy `vite.config.ts:18` | Blauwdruk voor een noVNC/guacd-WS-tunnel, exact zoals de terminal |
| **pty/interactieve stream** | `playground_router.py:258` (`pty.openpty` + `docker exec -it`) | Bewijs dat interactieve toegang al werkt; RDP breidt dit uit van tekst naar desktop |
| **Sidecar-patroon** (kortlevende container mét netwerk op hetzelfde volume) | `docker_runtime.py:134` (`run_ephemeral`), publisher `playground_service.py:403` | Blauwdruk voor een `guacd`/RDP-client-sidecar |
| **Credential-doorgifte via exec-stdin** | `playground_service.py:346` (`az_login`) | RDP-creds veilig de container in |
| **Azure Profielen** (nieuw) | `services/azure_profile_service.py` | Named, versleutelde identiteiten om naar de container te syncen |

## Beveiliging — KRITIEK

De **data-egress-guard** (`src/services/playground/data_guard.py`) inspecteert
**alleen tekst** die via `system__shell_exec` terug naar de LLM stroomt (regels op
BSN/IBAN/e-mail/bulk-records). De guard ziet **geen pixels/framebuffer en geen
bestandsoverdracht**.

Gevolg: **béide RDP-varianten omzeilen de guard volledig** — net zoals eerder
vastgesteld voor de Claude Code CLI (zie PLAYGROUND.md: "eigen I/O-pad, buiten de
guard om"). Een RDP-desktop opent bovendien een klantdata-kanaal naar de
**mens/host** (kijken, kopiëren, downloaden) dat het huidige model niet afdekt.
Ook de bestaande interactieve terminal valt al buiten de tekst-guard; RDP
vergroot dat gat van tekst naar volledige desktop + file-transfer.

**Consequentie voor het ontwerp** (consistent met de CLI-beslissing):
- RDP mag pas achter een **expliciete waarschuwings-vlag** waarmee de gebruiker
  bevestigt dat klantdata via de RDP-sessie kan lekken (dezelfde lijn als de
  CLI+playground-vlag). Zonder die bevestiging: niet toestaan.
- Voor variant (a) geldt bovendien dat het huidige hardening-model
  (`--security-opt no-new-privileges`, cap-drops, geen host-mounts;
  `docker_runtime.py:102`, docs/PLAYGROUND.md hardening-sectie) **opnieuw**
  beoordeeld moet worden — een desktop + xrdp vergt vaak meer rechten.
- Poorten blijven **127.0.0.1-only** + WS-proxy achter JWT-auth; nooit extern
  exposen.

## Voorgestelde volgorde (indien gebouwd)

1. **Variant (b) eerst**: `xfreerdp` in een tool-image + RDP-credentials via het
   exec-stdin/secret/Azure-Profiel-patroon. Lichtst, geen nieuwe infra, geen
   guard-model-herziening (de sessie is de container die naar buiten praat).
   Achter de waarschuwings-vlag.
2. **Variant (a) daarna, apart beveiligd**: desktop-image + `guacd`/noVNC-sidecar
   + WS-tunnel (naar analogie van de terminal-WS). Alleen als er echt een
   grafische desktop-in-container nodig is; ontwerp dit als een **aparte,
   apart-beveiligde dienst** met de hardening opnieuw tegen het licht.

## Diepgaand onderzoek (vervolg) — technische feasibility

Aanvullend, dieper onderzoek (code-ankers + online geverifieerde tech). Dit
corrigeert en verscherpt het bovenstaande op drie punten.

### Correcties op de eerste inschatting
1. **De hardening is LICHTER dan gedacht.** `docker_runtime.py:102-116` doet
   `--security-opt no-new-privileges` + resource-caps, maar **géén `--cap-drop`**
   en **geen `--user`**. De container houdt dus de Docker-default caps. Online
   geverifieerd: xrdp/VNC/Xvfb + een DE vereisen **geen extra caps en geen
   privileged mode** (danchitnis/container-xrdp: *"No privilege or sys_cap is
   required"*). Variant (a) botst dus NIET met het huidige model — mits je
   **VNC (tigervnc/x11vnc) kiest i.p.v. xrdp** (xrdp's PAM/root-sessie is lastiger
   onder een strikte `--user`). Enige mogelijke run-flag: `--shm-size` voor een DE.
2. **Variant (b) kán écht headless** — genuanceerd:
   - `xfreerdp ... +auth-only` verbindt niet met een X-server en doet alleen een
     **credential/bereikbaarheids-check** → triviaal headless, **nul data-egress**.
   - `/drive:data,/workspace` (file-transfer) en `+clipboard` vereisen een lopende
     X11-sessie → een **Xvfb** (virtueel display) in de container volstaat (geen
     zichtbare desktop, geen ND3X-UI). Data landt op `/workspace` en gaat daarna
     door de bestaande guard.
   - **`/p:<password>` op de command line LEKT** (zichtbaar in `ps`/args) → creds
     MOETEN via exec-stdin / een `.rdp`- of env-file (az-login-patroon).
3. **noVNC + websockify > Apache Guacamole voor ND3X.** noVNC is exact het
   bestaande WS-terminal-patroon (één FastAPI-WS + JWT-query-auth), VNC-only, geen
   JVM/DB. Guacamole voegt 2-3 containers (guacd :4822 + Tomcat + DB) en een eigen
   auth-stack toe naast ND3X' JWT/tenancy — **niet aanbevolen**. Guacamole's enige
   meerwaarde (native RDP-gateway) is alleen nodig als je (a)+(b) combineert.

### De bestaande plumbing die (a) grotendeels "gratis" maakt
De keten browser→desktop bestaat al conceptueel: poort-publicatie op
`127.0.0.1` (`docker_runtime.py:114`, `port_map()` `:119`) + de WS-terminal als
blauwdruk (`playground_router.py:196-308`, JWT-query-auth `:214-244`) + de
Vite-proxy met `ws:true` (`vite.config.ts:18-24`, **geen wijziging nodig**). Een
`WS /playgrounds/{id}/desktop` is een kopie van de terminal, maar met een
**TCP-passthrough naar `127.0.0.1:<host_port>`** (websockify/VNC) i.p.v. een pty.
FE: een `PlaygroundDesktop.tsx` met de noVNC RFB-client (kopie van
`PlaygroundTerminal.tsx:30-37`).

### Implementatie-schetsen (exacte bestanden)

**(b) externe RDP-host — KLEIN, geen nieuwe infra:**
- `playground_service.py:39-52` — optioneel preset met `freerdp2-x11` (+ `xvfb`
  als `/drive:` nodig is); anders on-the-fly `apt install`.
- `playground_service.py` — nieuwe `rdp_login()` (creds via exec-stdin, patroon
  `az_login` `:346-401`; nooit `/p` op argv).
- `playground_router.py` — `POST /playgrounds/{id}/rdp-login` naast `az-login`
  (`:182`), **waarschuwingsvlag verplicht**.
- `playgrounds.ts:107` + FE-detail — knop + creds-form; bron = `Secret`/`AzureProfile`.
- **Eerste stap**: `freerdp2-x11` on-the-fly + `+auth-only` als connectiviteits-
  check (nul data-egress, geen Xvfb, geen guard-implicatie). Daarna `/drive:`+Xvfb
  achter de vlag.

**(a) desktop-in-browser — MIDDEL (noVNC) / GROOT (Guacamole):**
- Nieuw **apart desktop-preset-image** (Debian + xfce4 + tigervnc/x11vnc + noVNC +
  websockify, ~500 MB) → `playground_service.py:39-52`. NIET de generieke
  CLI-presets verzwaren.
- `docker_runtime.py:87-117` — desktop-poort via bestaand `ports`-pad; evt.
  `--shm-size`. Let op het **namespace-probleem**: een VNC-server toont de desktop
  van z'n eigen container; een `run_ephemeral`-sidecar (`:134-152`) deelt wél het
  volume maar niet het display/PID → óf desktop-ín-de-playground-container óf een
  nieuwe gedeelde-namespace run-modus.
- `playground_router.py` — `WS /playgrounds/{id}/desktop?token=` (kopie terminal,
  TCP-passthrough). FE `PlaygroundDesktop.tsx` + URL-helper. Vite ongewijzigd.

### Waarschuwingsvlag — concreet handhavingspunt
Dwing de vlag af op de **sessie-startende endpoints** (az-login-patroon): de
nieuwe `rdp-login` (b) en `desktop`-WS (a) weigeren zonder expliciete
`acknowledge=true`. Persisteer/toon 'm als boolean op de playground-rij naast
`Playground.data_guard` (`playground.py:48`), bv. `rdp_ack`. Reden: beide kanalen
lopen **buiten** `system__shell_exec` → `data_guard.inspect_output`
(`builtin_mcp_client.py:194`, `data_guard.py:56-92`) draait er nooit op; pixels +
clipboard/drive-redirect zijn binair en onzichtbaar voor de tekst-guard.

### Eindoordeel
- **(b)**: complexiteit **klein**, geen nieuwe infra/proxy, image +tientallen MB.
  Knelpunt = **MFA/NLA** (non-interactief alleen met service-account zonder MFA of
  een vooraf-goedgekeurde sessie — organisatorisch, geen code).
- **(a)**: complexiteit **middel** met noVNC (1 WS-endpoint + zwaar image + een DE
  per playground = honderden MB RAM extra); **groot** met Guacamole (afgeraden).
  Kies **VNC (niet xrdp)**; past binnen de huidige hardening.
- **Advies**: (b) eerst, beginnend bij `+auth-only` (nul egress). (a) alleen als
  een echte desktop nodig is, met noVNC + VNC + een apart image, als aparte,
  apart-beveiligde dienst. Beide strikt **127.0.0.1-only + JWT-WS + expliciete
  waarschuwingsvlag**.

### Bronnen (online geverifieerd)
- xfreerdp man page (`+auth-only`, `/drive:`, `+clipboard`, `/u`/`/p`);
  headless FreeRDP credential-check build; FreeRDP NLA-issues #2907 / #7174
  (NLA vereist volledige creds vooraf).
- noVNC/websockify (WS↔TCP-bridge, VNC-only, token-targets) vs Apache Guacamole
  (guacd :4822 + Tomcat + DB, protocol-agnostisch).
- danchitnis/container-xrdp ("no privilege or sys_cap required"); linuxserver
  webtop / kasmweb/desktop; minimaal xfce4+x11vnc+noVNC-image ~519 MB.

## Openstaande vragen voor Nick
- Is de use-case primair (b) "inloggen op een externe RDP-host vanuit de
  playground", of (a) "de playground zelf als desktop in de browser"?
- Akkoord dat RDP — net als de CLI — alleen achter een expliciete
  waarschuwings-vlag mag, gezien de guard-bypass?
- Voor (b): bestaat er een service-account zonder interactieve MFA, of moet het
  MFA-knelpunt eerst opgelost worden?
