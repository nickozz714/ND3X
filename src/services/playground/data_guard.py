"""
services/playground/data_guard.py

Data-egress-guard (v2, regelgebaseerd + optionele lokale classifier): gegevens in
een playground mogen de container niet verlaten — ook niet richting het LLM.
Tool-output die vanuit de container terug de pipeline in gaat, passeert deze guard.

v2 maakt het wezenlijke onderscheid dat v1 miste: **infra-/metadata-inventaris**
(workspace-namen, schema's, tellingen — mag door) versus **klant-records** (rijen
met business-waarden — moet tegengehouden). Drie lagen, oplopend in zekerheid:

1. Harde PII-vangnet (checksum-gevalideerd: BSN 11-proef, IBAN mod-97, creditcard
   Luhn, e-mail) — blokkeert altijd, ongeacht herkomst.
2. Provenance/command-classificatie: control-plane (Fabric mgmt REST, `az … list`,
   DESCRIBE, LIMIT 0) = metadata → doorlaten; data-plane (OneLake DFS Tables/Files,
   SELECT-rijen, datafile lezen, pandas.read_*) = klantdata → streng.
3. Structurele record-detectie: getypte resultset (≥2 consistente kolommen met
   ≥1 numerieke/datum/valuta-kolom) = records → blok; 1-koloms homogene lijst
   (namen/GUID's) = inventaris → door.

Harde grens (bewust): in-container-aggregatie (lees + `value_counts` + print in één
proces) levert onschuldig ogende output die geen tekstregel kan onderscheiden van
legitieme tekst. Daarvoor is er (a) session-taint — na een data-plane read wordt
de sessie strenger — en (b) de optionele lokale-model-classifier (spoor B), die
lokaal draait zodat er niets lekt. De regels hier blijven de harde ondergrens.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

# ── PII-patronen (checksum-gevalideerd waar mogelijk) ────────────────────────
_NINE_DIGITS = re.compile(r"\b\d{9}\b")                       # NL BSN-kandidaat
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{10,30}\b")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]{2,}")
# Creditcard: 13-19 aaneengesloten cijfers, of 4-4-4-4 gegroepeerd. Bewust GEEN
# willekeurige koppelteken-runs (anders matchen GUID's/IBAN-segmenten mee).
_CARD = re.compile(r"\b\d{13,19}\b|\b\d{4}(?:[ -]\d{4}){3}\b")

MAX_EGRESS_CHARS = 20_000
_PII_HIT_THRESHOLD = 5          # zoveel gevalideerde PII-treffers = persoonsgegevens
_RECORD_ROW_THRESHOLD = 10      # zoveel getypte record-rijen = dataset
_RECORD_ROW_THRESHOLD_STRICT = 3  # strenger bij data-plane herkomst of tainted sessie

GUARD_MESSAGE = (
    "[Lab data-guard] De output is TEGENGEHOUDEN: hij lijkt klant- of "
    "recorddata te bevatten ({reason}). Gegevens mogen de playground niet "
    "verlaten. Werk metadata-gericht: vraag schema's, kolomnamen en aantallen "
    "op (bijv. LIMIT 0, DESCRIBE, `head -c` op configbestanden) en rapporteer "
    "geaggregeerde resultaten alleen als die geen klantgegevens prijsgeven."
)

# ── Provenance: control-plane (metadata) vs data-plane (records) ──────────────
# Control-plane = inventaris/metadata → mag naar het model.
_CONTROL_PLANE = [
    r"api\.fabric\.microsoft\.com/v1/[^ ]*(workspaces|items|capacities|connections|gateways)",
    r"api\.powerbi\.com/v1\.0/",
    r"management\.azure\.com/[^ ]*(providers|resourceGroups|subscriptions)",
    r"\baz\s+\S+(\s+\S+)?\s+(list|show)\b",              # az … list / show = inventaris
    r"\baz\s+account\b",
    r"\binformation_schema\b",
    r"\bDESCRIBE\b", r"\bSHOW\s+(TABLES|COLUMNS|SCHEMAS|DATABASES|PARTITIONS)\b",
    r"\bLIMIT\s+0\b",
    r"\baz\s+storage\s+fs\s+(file\s+)?list\b",           # paden listen, geen inhoud
]
# Data-plane = tabel-/bestandsinhoud lezen → klantdata.
_DATA_PLANE = [
    r"onelake\.dfs\.fabric\.microsoft\.com/[^ ]+/(Tables|Files)/",   # OneLake data-inhoud
    r"\baz\s+storage\s+(fs\s+file|blob)\s+download\b",
    r"\bSELECT\b(?![^;]*\bLIMIT\s+0\b)[^;]*\bFROM\b",
    r"\b(cat|head|tail|less|more|xxd|strings|od)\b[^|]*\.(csv|parquet|json|jsonl|ndjson|tsv|avro|orc|xlsx?)",
    r"\bpd\.read_\w+|\bpandas\.read_\w+",
    r"\.to_(csv|json|dict|string|markdown|records)\(",
    r"\bvalue_counts\(|\.head\(|\.sample\(|\.describe\(|\.groupby\(",
    r"\b(duckdb|pyarrow|deltalake|polars)\b",
]
_CONTROL_RE = re.compile("|".join(_CONTROL_PLANE), re.IGNORECASE)
_DATA_RE = re.compile("|".join(_DATA_PLANE), re.IGNORECASE)


def classify_command(command: Optional[str]) -> str:
    """Provenance van een shell-commando: 'data' (leest records), 'control'
    (metadata/inventaris) of 'unknown'. Data wint van control bij twijfel."""
    if not command:
        return "unknown"
    if _DATA_RE.search(command):
        return "data"
    if _CONTROL_RE.search(command):
        return "control"
    return "unknown"


# ── Checksums ────────────────────────────────────────────────────────────────
def _is_valid_bsn(value: str) -> bool:
    digits = [int(c) for c in value]
    total = sum(d * w for d, w in zip(digits, (9, 8, 7, 6, 5, 4, 3, 2, -1)))
    return total % 11 == 0 and any(digits)


def _iban_ok(value: str) -> bool:
    """IBAN mod-97-validatie (ISO 13616)."""
    v = value.upper()
    v = v[4:] + v[:4]
    try:
        num = "".join(str(int(c, 36)) for c in v)
        return int(num) % 97 == 1
    except ValueError:
        return False


def _luhn_ok(value: str) -> bool:
    digits = [int(c) for c in re.sub(r"[ -]", "", value)]
    if len(digits) < 13:
        return False
    total, alt = 0, False
    for d in reversed(digits):
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


# ── Structurele record-detectie ──────────────────────────────────────────────
_NUM_RE = re.compile(r"^[-+]?(\d{1,3}([.,]\d{3})*|\d+)([.,]\d+)?$")
_CURRENCY_RE = re.compile(r"^[€$£]\s?\d|\d+[.,]\d{2}\s?(kg|g|eur|usd)?$", re.IGNORECASE)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2})?|^\d{2}[-/]\d{2}[-/]\d{4}")


def _is_value_cell(s: str) -> bool:
    """Een 'waarde'-cel: getal, valuta/gewicht of datum (business-waarde),
    niet een pure identifier/naam."""
    s = s.strip().strip('"')
    if not s:
        return False
    return bool(_NUM_RE.match(s) or _CURRENCY_RE.match(s) or _DATE_RE.match(s))


def _delimited_record_rows(lines: List[str]) -> Tuple[int, int]:
    """(#record-rijen, #kolommen) voor delimiter-tabellen. Een resultset heeft
    ≥2 consistente kolommen met ≥1 kolom vol business-waarden (getal/datum/valuta).
    Een 1-koloms of homogene namen-/GUID-lijst telt NIET als records."""
    best = (0, 0)
    for delim in (",", ";", "\t", "|"):
        rows = [ln for ln in lines if ln.count(delim) >= 1]
        if len(rows) < 3:
            continue
        counts = [ln.count(delim) + 1 for ln in rows]
        ncols = max(set(counts), key=counts.count)
        if ncols < 2:
            continue
        consistent = [r for r, c in zip(rows, counts) if c == ncols]
        if len(consistent) < 0.8 * len(rows):
            continue
        # Heeft minstens één kolom overwegend business-waarden?
        cells = [[c.strip() for c in r.split(delim)] for r in consistent]
        typed_col = False
        for col in range(ncols):
            vals = [row[col] for row in cells if col < len(row)]
            if vals and sum(_is_value_cell(v) for v in vals) >= 0.6 * len(vals):
                typed_col = True
                break
        if typed_col and len(consistent) > best[0]:
            best = (len(consistent), ncols)
    return best


def _json_record_rows(text: str) -> int:
    """#record-objecten in een JSON-array/dict-met-lijst: objecten met ≥1
    business-waardeveld (getal/datum/valuta). Een lijst van metadata-objecten
    (alleen strings/GUID's zoals workspace-namen) telt NIET."""
    t = text.strip()
    if not (t.startswith("[") or t.startswith("{")):
        return 0
    try:
        data = json.loads(t)
    except (ValueError, TypeError):
        return 0
    if isinstance(data, dict):
        data = next((v for v in data.values() if isinstance(v, list)), None)
    if not isinstance(data, list) or len(data) < 3:
        return 0
    objs = [o for o in data if isinstance(o, dict)]
    if len(objs) < 3:
        return 0
    def _has_value_field(o: dict) -> bool:
        for v in o.values():
            if isinstance(v, bool):
                continue
            if isinstance(v, (int, float)):
                return True
            if isinstance(v, str) and _is_value_cell(v):
                return True
        return False
    hits = sum(1 for o in objs if _has_value_field(o))
    return hits if hits >= 0.6 * len(objs) else 0


def record_rows(text: str) -> int:
    """Aantal herkende klant-record-rijen (delimited of JSON). 0 = geen records
    (bijv. een namenlijst of vrije tekst)."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    delim_rows, _ = _delimited_record_rows(lines)
    return max(delim_rows, _json_record_rows(text))


# ── Kern-inspectie ───────────────────────────────────────────────────────────
def inspect_output(text: str, *, provenance: str = "unknown",
                   tainted: bool = False) -> Dict[str, Any]:
    """Beoordeel container-output vóór die naar het model gaat.
    Returns {allowed, reason} — reason alleen gezet bij een block."""
    sample = text[:200_000]

    # Laag 1 — harde PII-vangnet (altijd, ongeacht herkomst).
    bsn = sum(1 for m in _NINE_DIGITS.finditer(sample) if _is_valid_bsn(m.group()))
    if bsn >= _PII_HIT_THRESHOLD:
        return {"allowed": False, "reason": f"{bsn} BSN-nummers"}
    iban = sum(1 for m in _IBAN.finditer(sample) if _iban_ok(m.group()))
    if iban >= _PII_HIT_THRESHOLD:
        return {"allowed": False, "reason": f"{iban} IBAN-rekeningnummers"}
    card = sum(1 for m in _CARD.finditer(sample) if _luhn_ok(m.group()))
    if card >= _PII_HIT_THRESHOLD:
        return {"allowed": False, "reason": f"{card} creditcardnummers"}
    email = len(set(_EMAIL.findall(sample)))
    if email >= _PII_HIT_THRESHOLD * 3:
        return {"allowed": False, "reason": f"{email} e-mailadressen"}

    # Laag 2 — control-plane/metadata mag door (skip record-detectie); alleen het
    # PII-vangnet hierboven geldt nog.
    if provenance == "control":
        return {"allowed": True, "reason": None}

    # Laag 3 — structurele record-detectie. Strenger bij data-plane herkomst of
    # een reeds-tainted sessie (eerdere data-plane read → aggregatie-lek plausibel).
    rows = record_rows(sample)
    threshold = (_RECORD_ROW_THRESHOLD_STRICT
                 if provenance == "data" or tainted else _RECORD_ROW_THRESHOLD)
    if rows >= threshold:
        return {"allowed": False, "reason": f"~{rows} klant-records (dataset)"}

    # Data-plane read die tóch weinig herkenbare records opleverde: nog steeds
    # verdacht (kan een enkel record of een net-niet-herkende vorm zijn).
    if provenance == "data" and rows >= 1:
        return {"allowed": False, "reason": "data-plane read met recordinhoud"}

    return {"allowed": True, "reason": None}


def guard_playground_output(result: Dict[str, Any], *, enabled: bool,
                            command: Optional[str] = None,
                            playground_id: Optional[str] = None) -> Dict[str, Any]:
    """Pas de guard toe op een exec-resultaat {exit_code, output, truncated}.

    ``command`` levert de provenance (metadata vs klantdata). ``playground_id``
    stuurt de session-taint: een data-plane read markeert de sessie zodat latere
    (mogelijk geaggregeerde) output strenger wordt beoordeeld."""
    if not enabled:
        return result
    text = result.get("output") or ""

    # Governed-policy: deterministische shape-classificatie van de query.
    # Waarde-onthullend (SELECT col, DISTINCT-waarden, MIN/MAX/GROUP BY, samples)
    # → nooit naar het model; telling-veilig (COUNT/DESCRIBE/structuur) → toestaan.
    try:
        from services.playground.governed_policy import classify_command as _gov
        gov_class, gov_reason = _gov(command)
    except Exception:  # noqa: BLE001 — policy mag de guard nooit breken
        gov_class, gov_reason = ("unknown", "")

    # Telling-veilig (COUNT/structuur) → behandel als control-plane: doorlaten,
    # alleen het harde PII-vangnet blijft gelden. Anders de eigen provenance.
    provenance = "control" if gov_class == "counting_safe" else classify_command(command)

    # Session-taint: een data-plane read OF een waarde-onthullende query markeert
    # de sessie, zodat latere (mogelijk geaggregeerde) output strenger wordt.
    tainted = False
    if playground_id:
        try:
            from services.playground.execution_context import (
                is_data_plane_tainted, mark_data_plane_touched)
            tainted = is_data_plane_tainted(playground_id)
            if provenance == "data" or gov_class == "value_revealing":
                mark_data_plane_touched(playground_id)
        except Exception:  # noqa: BLE001 — taint mag de guard nooit breken
            pass

    # Beslissingsfeiten voor de audit-log (stromen NIET naar het model: de mcp-
    # client leest alleen output/exit_code/guarded/guard_reason). Zo is per exec
    # traceerbaar wát de guard besloot en waarom.
    facts = {
        "gov_class": gov_class,
        "gov_reason": gov_reason,
        "provenance": provenance,
        "tainted": tainted,
        "output_bytes": len(text),
    }

    # Waarde-onthullende query: deterministisch blokkeren (route naar de gebruiker).
    if gov_class == "value_revealing":
        return {
            **result,
            "output": GUARD_MESSAGE.format(reason=f"waarde-onthullende query ({gov_reason})"),
            "guarded": True,
            "guard_reason": f"value_revealing: {gov_reason}",
            "guard_facts": facts,
        }

    verdict = inspect_output(text, provenance=provenance, tainted=tainted)
    if not verdict["allowed"]:
        return {
            **result,
            "output": GUARD_MESSAGE.format(reason=verdict["reason"]),
            "guarded": True,
            "guard_reason": verdict["reason"],
            "guard_facts": {**facts, "verdict_reason": verdict["reason"]},
        }
    if len(text) > MAX_EGRESS_CHARS:
        return {**result, "output": text[:MAX_EGRESS_CHARS] + "\n… [afgekapt door data-guard]",
                "truncated": True, "guard_facts": {**facts, "egress_truncated": True}}
    return {**result, "guard_facts": facts}
