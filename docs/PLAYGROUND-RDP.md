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

## Openstaande vragen voor Nick
- Is de use-case primair (b) "inloggen op een externe RDP-host vanuit de
  playground", of (a) "de playground zelf als desktop in de browser"?
- Akkoord dat RDP — net als de CLI — alleen achter een expliciete
  waarschuwings-vlag mag, gezien de guard-bypass?
- Voor (b): bestaat er een service-account zonder interactieve MFA, of moet het
  MFA-knelpunt eerst opgelost worden?
