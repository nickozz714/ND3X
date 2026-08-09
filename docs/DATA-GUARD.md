# Data-egress-guard (v2)

De guard belet dat gegevens uit een playground-container ongefilterd naar het LLM
gaan. Hij zit op één chokepoint: de tekst-output van `system__shell_exec` op weg
terug naar het model (`builtin_mcp_client._playground_exec` →
`data_guard.guard_playground_output`).

**Kernonderscheid (v2):** infra-/metadata-**inventaris** mag door (workspace-namen,
schema's, kolomnamen, tellingen); klant-**records** (rijen met business-waarden)
niet. v1 miste dit — het blokkeerde een lijst van 857 workspace-namen (geen PII,
wél "bulk") en liet 29 parcel-records door (onder de 50-rijen-drempel).

## Drie regel-lagen (de harde vloer, geen model nodig)

1. **PII-vangnet, checksum-gevalideerd** — altijd blok, ongeacht herkomst:
   BSN (11-proef), IBAN (mod-97), creditcard (Luhn), e-mail. ≥5 treffers.
2. **Provenance/command-classificatie** (`classify_command`): kijk naar wát werd
   benaderd, niet alleen naar de output.
   - **control-plane → doorlaten** (metadata): `api.fabric.microsoft.com/.../workspaces|items`,
     `az … list/show`, `DESCRIBE`, `SHOW`, `information_schema`, `LIMIT 0`.
   - **data-plane → streng** (klantdata): `onelake.dfs.fabric.microsoft.com/.../Tables|Files`,
     `SELECT`-rijen, `cat/head` op datafiles, `pandas.read_*`, `value_counts`.
   - Fabric gebruikt **verschillende hostnames** voor control- vs data-plane — een
     hard signaal.
3. **Structurele record-detectie** (`record_rows`): een getypte resultset (≥2
   consistente kolommen met ≥1 kolom vol getallen/datums/valuta) = records → blok;
   een 1-koloms/homogene namen- of GUID-lijst = inventaris → door. Werkt ook
   zonder command-context. Drempel: 10 rijen normaal, 3 bij data-plane of een
   tainted sessie.

**Session-taint** (`execution_context`): zodra een data-plane read in een
playground is gezien, wordt die sessie strenger beoordeeld — mitigatie tegen
"lees tabel → aggregeer → print samenvatting" over meerdere stappen.

## De harde grens (eerlijk)

Leest + aggregeert de agent in **één** proces (`read → value_counts → print
"PostNL 11, DHL 7"`), dan is de output een onschuldig zinnetje dat **geen enkele
tekstregel** kan onderscheiden van legitieme tekst. De regel-lagen vangen dat
niet. Verdediging daartegen: de data-plane read bij de bron tegenhouden (laag 2/3)
en spoor B hieronder.

## Spoor B — optionele lokale-model-tweedecheck

`data_guard_llm.llm_second_opinion` draait een **klein, lokaal** model (via Ollama)
dat semantisch beoordeelt of output vertrouwelijke klant-/bedrijfsdata (incl.
afgeleide aggregaten) bevat — het gat dat regels niet zien. Eigenschappen:

- **Per playground aan/uit** via de kolom `Playground.llm_guard` — **default AAN**.
  De vlag is de normale schakelaar (naast `data_guard`); `DATA_GUARD_LLM_DISABLED=1`
  is een installatie-brede nood-uit.
- **Standaard-model** `qwen2.5:1.5b`, overridebaar via `DATA_GUARD_LLM_MODEL`.
- **Auto-provisioning** (`ensure_guard_model`, aangetrapt bij create van een
  playground met llm_guard): Ollama bereikbaar? model aanwezig? zo niet → pull;
  Ollama niet gestart maar wel geïnstalleerd → `ollama serve`; niet geïnstalleerd
  → best-effort install (brew op macOS, install-script op Linux) + pull. Alles
  best-effort en op de achtergrond; blokkeert create niet. Tot het model er is,
  faalt de check fail-open (de regels blijven de harde vloer).
- **Alleen lokaal**: niet-lokale/cloud-URL wordt geweigerd (dat zou zelf een lek
  zijn) → check valt stil weg.
- **Alleen als de regels toestaan** (het zekere is al geblokkeerd), op een sample
  (head+tail), met harde timeout.
- **Fail-open** standaard; `DATA_GUARD_LLM_FAIL_CLOSED=1` voor high-sensitivity.

Config (env): `DATA_GUARD_LLM_MODEL` (default `qwen2.5:1.5b`),
`DATA_GUARD_LLM_URL` (default `http://localhost:11434`), `DATA_GUARD_LLM_TIMEOUT`,
`DATA_GUARD_LLM_FAIL_CLOSED`, `DATA_GUARD_LLM_DISABLED`.

## Wat elke laag wel/niet vangt

| Geval | Laag 1 (PII) | Laag 2 (provenance) | Laag 3 (structuur) | Spoor B (model) |
|---|---|---|---|---|
| 857 workspace-namen (mag door) | door | door (control) | door (lijst) | door |
| 29 parcel-records (moet stop) | — | blok (data) | blok (resultset) | blok |
| BSN/IBAN/card-dump | **blok** | — | — | blok |
| in-proces aggregaat "PostNL 11" | — | — | — | **blok** (enige laag) |
| geobfusceerde read | — | omzeilbaar | soms | soms |

**Restrisico:** volledige garantie voor het redeneren óver klantrecords bestaat
niet met een cloud-agent die de rijen ziet. Voor die gevallen: routeer de
planner naar een **lokaal model** (de agent die de data leest verlaat het netwerk
dan niet). De guard is defense-in-depth, geen vervanging daarvan.
