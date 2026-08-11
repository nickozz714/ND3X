# Cloud-agent op klantdata zonder egress — ontwerp & onderzoek

**Harde eis (Nick):** een CLOUD LLM-agent (Claude Code CLI) moet klantdata-taken in een
playground kunnen doen, terwijl klantdata — records én afgeleide aggregaten — de
cloud-LLM niet bereikt. De handhaving mag NIET afhangen van de welwillendheid van de
agent (een test toonde dat de agent de tekst-guard omzeilde door output te chunken en
kale aggregaten te printen).

Dit doc vat het diepgaande onderzoek samen (drie sporen) en legt de aanbevolen
ND3X-architectuur vast. Bouwen pas na richtingskeuze.

## Twee betekenissen van "geen lek" (bepalen de route)

1. **De cloud-LLM mag de ruwe klantdata niet ONTVANGEN** (data komt nooit in de
   modelcontext). → Oplosbaar met een architectuur, mét behoud van Claude.
2. **De cloud-PROVIDER mag de data niet kunnen ZIEN** (data mag versleuteld/attested
   wél de cloud raken). → Vereist attested confidential inference — bestaat GA, maar
   NIET voor Claude/GPT/Gemini (alleen open-weights in een GPU-TEE).

Voor "cloud-agent = Claude behouden" is **betekenis 1** de werkbare route.

## Kerninzicht: verschuif de handhaving van "output scannen" naar "toegang beheren"

De huidige data-guard scant de tekst die de agent *kiest* te printen — en de agent
bepaalt zelf wat hij print (chunken, parafraseren). Dat is niet te winnen. De oplossing
is de agent **geen rauwe toegang tot het klantdata-vlak** te geven: hij bereikt records
alleen via een governed laag die per definitie geen rauwe rijen/te-kleine aggregaten
teruggeeft. Dan is er niets rauws om te chunken of te lekken.

- **Control-plane (cloud Claude):** volwaardige agent voor code, infra, schema,
  orkestratie. Ziet metadata/schema's/niet-klantdata vrij.
- **Data-plane (klantrecords):** de agent leest géén rauwe rijen in zijn context. Hij
  bevraagt een **governed data-tool** die alleen teruggeeft: schema, tellingen,
  DP-geruiste aggregaten (met sessie-budget), of format-preserving getokeniseerde
  samples. Rauwe data blijft in de container/lokale store (trusted sink) en gaat naar
  de GEBRUIKER/UI, nooit naar Claude.

## De vier patronen (spoor A) + wetenschap (spoor B)

1. **Blind orchestrator / code-mode** — Anthropic *Code execution with MCP* (nov 2025),
   Cloudflare *Code Mode*, LangChain interpreters. De agent schrijft code die lokaal
   draait; hij ziet **alleen wat expliciet gelogd/gereturned wordt**; tussenresultaten
   blijven in de sandbox. ND3X heeft hiervan de botten al (playground + egress-guard).
   *Grens:* alles wat gelogd wordt lekt — de garantie hangt op de log/return-policy.
2. **Governed data-access-layer** — geen vrije SQL/shell op klantdata, maar een engine
   die alleen aggregaten met minimale groepsgrootte / gemaskeerde kolommen / DP-noise
   teruggeeft en ruwe rijen weigert (Noisegate/OPA/Cube). *Garantie hangt niet af van de
   agent.* *Grens:* compositie/differencing over veel queries → sessie-breed budget nodig.
3. **Tokenisatie / format-preserving encryption** — Presidio (OSS) of Skyflow/Protecto:
   deterministische, format-preserving tokens vóór egress; de-tokenize lokaal voor de
   gebruiker. Agent redeneert consistent over placeholders. *Grens:* detectie-misses,
   frequentie-/quasi-identifier-lek; pseudonimisatie ≠ anonimisatie.
4. **Taint/capability (CaMeL, Google DeepMind 2025; dual-LLM)** — bewijsbaar-maar-R&D:
   tag klantdata `CONFIDENTIAL`, propageer taint, definieer de cloud-context als sink
   met policy "geen CONFIDENTIAL". Het model dat de rauwe data leest moet dan **lokaal**
   zijn; de cloud doet de orchestrator-rol.

**Wetenschappelijke ondergrens (B):** Differential Privacy is de enige met een
wiskundig bewijsbare garantie (aggregaten, met ε-budget; reconstructiestelling
Dinur–Nissim verklaart waarom budget nodig is). "Toon de exacte rij" met garantie is
fundamenteel onmogelijk → daar is tokenisatie het antwoord. Vrije-tekst-analyse blijft
best-effort.

## Confidential compute (spoor C) — kort

Attested GPU-TEE (Azure NCC H100 GA, Google Confidential Space, Tinfoil/Phala) geeft een
verifieerbare "provider kan niet meelezen"-garantie — **maar alleen voor open-weights
modellen die je zelf draait**, niet voor Claude/GPT/Gemini. FHE/MPC voor een agentische
frontier-LLM is 3-5 ordes te traag. Anthropic ZDR/DPA/HIPAA zijn contractueel (sterk,
geaudit) maar trust-based: Anthropic kán de prompt technisch zien. Anthropic's eigen
confidential-inference is research zonder timeline.

→ Wil je Claude behouden, dan is confidential-compute niet de route; de architectuur
(patronen 1-3) is dat wel. Wil je een technische no-read-garantie mét attestatie, dan
betaal je met open-weights (geen frontier) in een eigen TEE — een aparte, zwaardere weg.

## Aanbevolen ND3X-architectuur (behoudt Claude, geen ruwe-data-egress)

Gelaagd, met per laag een bewuste keuze wat Claude wél ziet:

1. **Code-mode default op de egress-guard** — standaard krijgt Claude géén
   tussenresultaten terug; alleen een expliciete, policy-gefilterde preview (schema +
   N rijen + stats + eindantwoord voor de gebruiker). Rauwe resultaten → lokale
   store/UI (trusted sink).
2. **Governed data-tool** — vervang rauwe DB/az-datatoegang door een MCP-tool die alleen
   metadata + in-policy aggregaten (min-groepsgrootte, optioneel DP-noise + sessie-budget)
   teruggeeft. Rauwe rijen worden geweigerd aan de bron.
3. **Tokenisatie-proxy (Presidio + eigen token-map)** — voor de gevallen waar Claude tóch
   tekst over de data moet zien: tokeniseren vóór egress, de-tokenize lokaal.
4. **(Toekomst) taint-capability** voor een bewijsbare garantie, met een lokaal model
   voor het data-lezende deel.

**Eerlijke grens:** "nul afgeleiden naar de cloud" én "bruikbare agent" staan in
spanning — om te plannen moet Claude *iets* zien (schema, shapes, in-policy aggregaten).
De patronen geven geen nul-informatie, maar **controle over precies welke minimale,
niet-identificerende afgeleiden de grens over gaan, met handhaving die niet op de agent
vertrouwt.** Onopgeloste restrisico's om bewust te aanvaarden/mitigeren: detectie-misses
(tokenisatie), compositie/differencing over lange sessies (governed layer), semantische
lekkage in samenvattingen (geen taint-systeem meet dit volledig).

## Bronnen (selectie)
- Anthropic — Code execution with MCP; Confidential Inference via Trusted VMs (research);
  API & data retention / ZDR.
- Cloudflare Code Mode; LangChain DeepAgents interpreters.
- Simon Willison — Dual-LLM pattern; CaMeL (arXiv:2503.18813, Google DeepMind/ETH).
- Dwork et al. — Differential Privacy; Dinur–Nissim reconstruction (2003); OpenDP/Tumult/
  Google DP/PipelineDP; Noisegate (DP LLM gateway).
- NIST SP 800-38G (FF1/FF3-1); Microsoft Presidio; Skyflow/Protecto/Private AI.
- Confidential compute: Azure NCC H100 (GA); Google Confidential Space; NVIDIA CC-mode/
  Blackwell TEE-I/O; Tinfoil/Phala/Edgeless Continuum; Apple Private Cloud Compute.
