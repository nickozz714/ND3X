"""
services/playground/data_guard.py

Data-egress-guard (v1, regelgebaseerd): gegevens in een playground mogen de
container niet verlaten — ook niet richting het LLM. Tool-output die vanuit de
container terug de pipeline in gaat, passeert deze guard. Bij vermoedelijke
klant-/bulkdata (PII-patronen, veel records) wordt de INHOUD tegengehouden en
krijgt de agent een instructieve melding om metadata-gericht te werken
(schema's, kolomnamen, aantallen) in plaats van records op te halen.

Bewust géén LLM-classifier in v1: output naar een cloudmodel sturen om te
beoordelen zou zelf al een lek zijn. Een lokale-model-classifier (Ollama) kan
later als extra laag; de regels hier zijn de harde ondergrens.
"""
from __future__ import annotations

import re
from typing import Any, Dict

# Nederlandse BSN: 9 cijfers die de 11-proef halen.
_NINE_DIGITS = re.compile(r"\b\d{9}\b")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{10,30}\b")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]{2,}")

MAX_EGRESS_CHARS = 20_000
_BULK_ROW_THRESHOLD = 50        # zoveel gelijkvormige delimiter-regels = dataset
_PII_HIT_THRESHOLD = 5          # zoveel PII-treffers = persoonsgegevens

GUARD_MESSAGE = (
    "[Playground data-guard] De output is TEGENGEHOUDEN: hij lijkt klant- of "
    "bulkdata te bevatten ({reason}). Gegevens mogen de playground niet "
    "verlaten. Werk metadata-gericht: vraag schema's, kolomnamen en aantallen "
    "op (bijv. LIMIT 0, DESCRIBE, `head -c` op configbestanden) en rapporteer "
    "geaggregeerde resultaten in plaats van records."
)


def _is_valid_bsn(value: str) -> bool:
    digits = [int(c) for c in value]
    total = sum(d * w for d, w in zip(digits, (9, 8, 7, 6, 5, 4, 3, 2, -1)))
    return total % 11 == 0 and any(digits)


def _bulk_rows(text: str) -> int:
    """Aantal gelijkvormige 'record-achtige' regels (CSV/TSV/JSON-lines)."""
    rows = 0
    for line in text.splitlines():
        s = line.strip()
        if len(s) > 10 and (s.count(",") >= 3 or s.count(";") >= 3
                            or s.count("\t") >= 3 or s.count("|") >= 3
                            or (s.startswith("{") and s.endswith("}"))):
            rows += 1
    return rows


def inspect_output(text: str) -> Dict[str, Any]:
    """Beoordeel container-output vóór die naar het model gaat.
    Returns {allowed, reason} — reason alleen gezet bij een block."""
    sample = text[:200_000]

    bsn_hits = sum(1 for m in _NINE_DIGITS.finditer(sample) if _is_valid_bsn(m.group()))
    if bsn_hits >= _PII_HIT_THRESHOLD:
        return {"allowed": False, "reason": f"{bsn_hits} BSN-achtige nummers"}
    iban_hits = len(_IBAN.findall(sample))
    if iban_hits >= _PII_HIT_THRESHOLD:
        return {"allowed": False, "reason": f"{iban_hits} IBAN-patronen"}
    email_hits = len(set(_EMAIL.findall(sample)))
    if email_hits >= _PII_HIT_THRESHOLD * 3:
        return {"allowed": False, "reason": f"{email_hits} e-mailadressen"}
    rows = _bulk_rows(sample)
    if rows >= _BULK_ROW_THRESHOLD:
        return {"allowed": False, "reason": f"~{rows} data-records (bulkextract)"}
    return {"allowed": True, "reason": None}


def guard_playground_output(result: Dict[str, Any], *, enabled: bool) -> Dict[str, Any]:
    """Pas de guard toe op een exec-resultaat {exit_code, output, truncated}."""
    if not enabled:
        return result
    text = result.get("output") or ""
    verdict = inspect_output(text)
    if not verdict["allowed"]:
        return {
            **result,
            "output": GUARD_MESSAGE.format(reason=verdict["reason"]),
            "guarded": True,
            "guard_reason": verdict["reason"],
        }
    if len(text) > MAX_EGRESS_CHARS:
        return {**result, "output": text[:MAX_EGRESS_CHARS] + "\n… [afgekapt door data-guard]",
                "truncated": True}
    return result
