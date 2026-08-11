"""
services/playground/governed_policy.py

Governed-tool-policy voor de data-egress-guard: classificeert een commando/query
als TELLING-VEILIG of WAARDE-ONTHULLEND. Dit is de deterministische, shape-
gebaseerde kern die het onderscheid maakt dat een tekst-scanner niet betrouwbaar
kan maken.

Principe (Nick): datakwaliteitswerk is grotendeels TELLINGEN en STRUCTUUR — die
onthullen geen individuele klant en mogen terug naar het cloud-model. Zodra een
query ECHTE WAARDEN of MAGNITUDES teruggeeft (kolominhoud, distinct-waarden,
min/max/sum/avg, groep-labels, samples), is dat klantdata en hoort het naar de
GEBRUIKER, niet naar het model.

- TELLING-VEILIG  → mag naar het model:
    * structuur/metadata: information_schema, DESCRIBE, SHOW, delta history,
      kolomnamen/types, table properties, partitionering
    * tellingen: COUNT(*), COUNT(col), COUNT(DISTINCT col), null-counts,
      duplicaat-count (PK-uniciteit), orphan-count (referentiële integriteit)
    * boolean/existence-checks (EXISTS, IS NULL count = 0?)
- WAARDE-ONTHULLEND → alleen naar de gebruiker (of via DP/tokenisatie):
    * SELECT van datakolommen / SELECT * / sample-rijen (head/tail/LIMIT n>0)
    * SELECT DISTINCT <col> (de daadwerkelijke waarden)
    * MIN/MAX/SUM/AVG/STDDEV/MEDIAN/PERCENTILE/MODE (echoot echte magnitudes)
    * GROUP BY op een waardekolom die de groep-KEYS (waarden) teruggeeft
    * dataframe-idioms: .unique(), .value_counts(), .head/.tail/.sample,
      .describe(), .min()/.max()/.mean()/.sum(), .mode(), .nlargest/.nsmallest,
      print(df[col]) / df[col].tolist()

Eerlijke grens: dit is een STERKENDE, shape-gebaseerde laag op het commando. Het
volledige twee-kanaal (waarde-output naar de UI, alleen tellingen naar het model)
is de vervolgstap; deze policy dwingt nu al deterministisch af dat waarde-
onthullende query-output niet stil naar het model glipt.
"""
from __future__ import annotations

import re
from typing import Tuple

# ── WAARDE-ONTHULLEND (blokkeer richting het model) ──────────────────────────
_VALUE_PATTERNS = [
    # SQL point/aggregate-stats die een echte waarde/magnitude teruggeven
    r"\b(MIN|MAX|SUM|AVG|MEAN|MEDIAN|MODE|STDDEV|STDEV|VAR|VARIANCE|PERCENTILE\w*|APPROX_PERCENTILE)\s*\(",
    # DISTINCT-WAARDEN (maar NIET COUNT(DISTINCT ...) — dat is telling-veilig)
    r"\bSELECT\s+DISTINCT\b",
    # GROUP BY dat groep-keys (waarden) teruggeeft
    r"\bGROUP\s+BY\b",
    r"\bORDER\s+BY\b.*\b(LIMIT|TOP)\b",     # top-N op waarde = outliers
    # pandas/duckdb/polars value-idioms
    r"\.value_counts\s*\(", r"\.unique\s*\(",
    r"\.head\s*\(", r"\.tail\s*\(", r"\.sample\s*\(", r"\.describe\s*\(",
    r"\.mode\s*\(", r"\.nlargest\s*\(", r"\.nsmallest\s*\(",
    r"\.(min|max|mean|median|sum|std|var|quantile)\s*\(",
    # NB: bewust GEEN generieke `print(x[...])` — dat matchte ook print(item[...]) /
    # print(row[...]) bij pure metadata (item-types, kolomnamen uit DESCRIBE) →
    # te veel false positives. Rauwe kolomwaarden worden gevangen via de expliciete
    # idioms hierboven + de SELECT-kolom-check.
    r"\.to_(csv|json|dict|markdown|string|records|numpy|list)\s*\(",
    r"\.tolist\s*\(",
]
_VALUE_RE = re.compile("|".join(_VALUE_PATTERNS), re.IGNORECASE)

# ── STRUCTUUR-VEILIG (metadata; veilig ook als het een SELECT is) ────────────
_STRUCTURE_SAFE_PATTERNS = [
    r"\binformation_schema\b",
    # SQL DESCRIBE <table> / DESCRIBE HISTORY|DETAIL — NIET pandas .describe()
    # (dat is een value-idiom): vereis whitespace+identifier, geen punt ervoor.
    r"(?<!\.)\bDESCRIBE\s+\w",
    r"\bSHOW\s+(TABLES|COLUMNS|SCHEMAS|DATABASES|PARTITIONS|TBLPROPERTIES)\b",
    r"\bEXPLAIN\b", r"\bLIMIT\s+0\b",
    r"\.shape\b", r"\.columns\b", r"\.dtypes\b", r"\.info\s*\(",
    r"\.isnull\s*\(\s*\)\s*\.sum", r"\.isna\s*\(\s*\)\s*\.sum",
    r"\.nunique\s*\(", r"\blen\s*\(",
]
_STRUCTURE_SAFE_RE = re.compile("|".join(_STRUCTURE_SAFE_PATTERNS), re.IGNORECASE)

# COUNT-familie (telling-veilig): COUNT(*), COUNT(col), COUNT(DISTINCT col), .count(
_COUNT_RE = re.compile(r"\bCOUNT\s*\(|\.count\s*\(", re.IGNORECASE)

_SELECT_FROM_RE = re.compile(r"\bSELECT\b(?P<cols>.*?)\bFROM\b", re.IGNORECASE | re.DOTALL)


def _select_returns_values(command: str) -> bool:
    """True als een SELECT ruwe kolomwaarden teruggeeft (geen pure telling)."""
    m = _SELECT_FROM_RE.search(command)
    if not m:
        return False
    if "LIMIT 0" in command.upper():
        return False
    cols = m.group("cols")
    # Verwijder tellingen/exists uit de projectie.
    wo = re.sub(r"\b(COUNT|EXISTS)\s*\([^)]*\)", "", cols, flags=re.IGNORECASE)
    if "*" in wo:                                   # bare * buiten COUNT = SELECT *
        return True
    wo = re.sub(r"\bAS\s+\w+", " ", wo, flags=re.IGNORECASE)   # aliassen weg
    wo = re.sub(r"[-+*/%,()]", " ", wo)                        # operators weg
    wo = re.sub(r"\b\d+(\.\d+)?\b", " ", wo)                   # getallen weg
    # Overgebleven identifier = een echte kolom → waarden geretourneerd.
    return any(re.match(r"^[A-Za-z_]", t) for t in wo.split())


def classify_command(command: str | None) -> Tuple[str, str]:
    """Classificeer een shell/SQL-commando: ('counting_safe'|'value_revealing'|
    'unknown', reden). Waarde-onthullend wint bij twijfel."""
    if not command:
        return ("unknown", "geen commando")
    cmd = command

    # 0) Null-telling-idioms (df.isnull().sum(), .isna().sum(), .notnull().sum())
    #    zijn TELLINGEN, geen magnitudes — win van de generieke .sum(-regel.
    if re.search(r"\.(isnull|isna|notnull|notna)\s*\(\s*\)\s*\.sum\s*\(", cmd, re.IGNORECASE):
        return ("counting_safe", "null-telling (.isnull().sum())")

    # 1) Ondubbelzinnige structuur/metadata (DESCRIBE, information_schema, SHOW,
    #    LIMIT 0, .columns/.dtypes/.info) is telling-veilig — óók als de code de
    #    uitkomst met print(row[...]) doorloopt. Dit staat vóór de value-idioms
    #    zodat metadata niet ten onrechte wordt geblokkeerd.
    if _STRUCTURE_SAFE_RE.search(cmd):
        return ("counting_safe", "structuur/metadata (information_schema/DESCRIBE/shape/…)")

    # 2) Expliciete waarde-onthullende idioms (value_counts/describe/min/max/DISTINCT-
    #    waarden/GROUP BY/…) → waarde-onthullend.
    mv = _VALUE_RE.search(cmd)
    if mv:
        return ("value_revealing", f"waarde-onthullende operatie: {mv.group(0).strip()}")

    # 3) SELECT van echte kolommen (ruwe rijen) → waarde-onthullend.
    if _select_returns_values(cmd):
        return ("value_revealing", "SELECT geeft kolomwaarden/ruwe rijen terug")

    # 4) Ruwe bestand-/tabel-inhoud lezen → waarde-onthullend.
    if re.search(r"\b(cat|head|tail|less|more|xxd|strings|od)\b[^|]*\.(csv|parquet|json|jsonl|ndjson|tsv|avro|orc|xlsx?)",
                 cmd, re.IGNORECASE):
        return ("value_revealing", "leest ruwe bestandsinhoud van een datafile")

    # 5) Telling-familie (COUNT/…): telling-veilig.
    if _COUNT_RE.search(cmd):
        return ("counting_safe", "telling (COUNT-familie)")

    # 6) Data inladen zonder herkenbare uitkomst-vorm → onbekend (record-heuristiek).
    if re.search(r"\b(pd|pandas)\.read_\w+|\bpl\.read_\w+|\bduckdb\b|\bdeltalake\b|\bpyarrow\b", cmd, re.IGNORECASE):
        return ("unknown", "data ingeladen; uitkomst-vorm onbekend")

    return ("unknown", "geen data-query herkend")


# ── Uitleg voor de planner-agent ─────────────────────────────────────────────
PLANNER_POLICY = (
    "### Governed data-policy — wat mag TERUG naar jou (het model)\n"
    "In een lab-gebonden run scheidt ND3X twee soorten output. TELLING-"
    "VEILIGE resultaten mogen terug in jouw context; WAARDE-ONTHULLENDE resultaten "
    "gaan naar de GEBRUIKER (UI), niet naar jou — die worden voor jou geblokkeerd.\n\n"
    "TELLING-VEILIG (vraag deze gerust op; komt terug):\n"
    "- Structuur/metadata: information_schema, DESCRIBE, SHOW COLUMNS/TABLES, "
    "kolomnamen/types, table properties, partitionering, DESCRIBE HISTORY/DETAIL.\n"
    "- Tellingen: COUNT(*), COUNT(col), COUNT(DISTINCT col), null-counts "
    "(COUNT(*)-COUNT(col)), duplicaat-count voor PK-uniciteit "
    "(COUNT(*) vs COUNT(DISTINCT pk)), orphan-count voor referentiële integriteit "
    "(LEFT JOIN ... WHERE fk IS NULL → COUNT), EXISTS/boolean-checks.\n\n"
    "WAARDE-ONTHULLEND (komt NIET bij jou terug; rapporteer dit aan de gebruiker "
    "of render het naar de UI):\n"
    "- SELECT van datakolommen, SELECT *, sample-rijen (head/tail/LIMIT n>0).\n"
    "- SELECT DISTINCT <col> (de echte waarden) — gebruik COUNT(DISTINCT col) als je "
    "alleen het AANTAL wilt.\n"
    "- MIN/MAX/SUM/AVG/STDDEV/MEDIAN/PERCENTILE/MODE (echte magnitudes).\n"
    "- GROUP BY op een waardekolom (de groep-labels + kleine groepen).\n"
    "- pandas/duckdb value-idioms: .value_counts(), .unique(), .head()/.sample(), "
    ".describe(), .min()/.max()/.mean()/.sum(), .to_csv/.to_dict/print(df[col]).\n\n"
    "Werk dus datakwaliteit metadata-gericht: profileer met TELLINGEN (nulls, "
    "uniciteit, integriteit, distinct-counts) en laat echte waarden/verdelingen "
    "aan de gebruiker zien i.p.v. ze zelf op te vragen. Probeer waarde-onthullende "
    "output NIET te omzeilen (chunken/coderen/parafraseren) — dat wordt geblokkeerd.\n"
    "Als output wordt tegengehouden, schrijft ND3X de VOLLEDIGE uitkomst automatisch "
    "naar een bestand in /workspace/nd3x-data/ dat de gebruiker kan openen. Verwijs "
    "de gebruiker naar dat bestand (dat pad krijg je terug als 'data_sink') in plaats "
    "van de inhoud alsnog te proberen tonen."
)
