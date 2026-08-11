"""Governed-tool-policy: telling-veilig (mag naar het model) vs waarde-onthullend
(alleen naar de gebruiker). Deterministische shape-classificatie + integratie in
de data-guard."""
from __future__ import annotations

from services.playground.governed_policy import classify_command, PLANNER_POLICY
from services.playground import data_guard as dg


def _cls(cmd):
    return classify_command(cmd)[0]


# ---------------------------------------------------------- telling-veilig
def test_counting_safe_structure_and_counts():
    assert _cls("DESCRIBE dbo.parcel") == "counting_safe"
    assert _cls("SELECT COUNT(*) FROM parcel") == "counting_safe"
    assert _cls("SELECT COUNT(*)-COUNT(parcel_id) AS nulls FROM parcel") == "counting_safe"
    # PK-uniciteit: twee tellingen.
    assert _cls("SELECT COUNT(*), COUNT(DISTINCT parcel_id) FROM parcel") == "counting_safe"
    # Referentiële integriteit: orphan-count.
    assert _cls("SELECT COUNT(*) FROM a LEFT JOIN b ON a.fk=b.id WHERE b.id IS NULL") == "counting_safe"
    assert _cls("SELECT column_name, data_type FROM information_schema.columns") == "counting_safe"
    assert _cls("DESCRIBE HISTORY dbo.parcel") == "counting_safe"
    assert _cls("df.isnull().sum()") == "counting_safe"
    assert _cls("print(df.shape); print(df.columns)") == "counting_safe"


# ---------------------------------------------------------- waarde-onthullend
def test_value_revealing_values_and_magnitudes():
    assert _cls("SELECT * FROM parcel") == "value_revealing"
    assert _cls("SELECT parcel_id, carrier FROM parcel") == "value_revealing"
    assert _cls("SELECT DISTINCT carrier FROM parcel") == "value_revealing"
    assert _cls("SELECT MIN(weight_kg), MAX(weight_kg) FROM parcel") == "value_revealing"
    assert _cls("SELECT AVG(weight_kg) FROM parcel") == "value_revealing"
    assert _cls("SELECT carrier, COUNT(*) FROM parcel GROUP BY carrier") == "value_revealing"
    assert _cls("df['carrier'].value_counts()") == "value_revealing"
    assert _cls("df.describe()") == "value_revealing"
    assert _cls("print(df.head(10))") == "value_revealing"
    assert _cls("cat /workspace/parcel.csv") == "value_revealing"
    assert _cls("df['carrier'].unique()") == "value_revealing"


def test_count_distinct_is_safe_but_distinct_values_not():
    # Het aantal distinct waarden mag; de waarden zelf niet.
    assert _cls("SELECT COUNT(DISTINCT status) FROM parcel") == "counting_safe"
    assert _cls("SELECT DISTINCT status FROM parcel") == "value_revealing"


# ---------------------------------------------------------- guard-integratie
def test_guard_blocks_value_revealing_output_regardless_of_size():
    # Kleine output (5 labels) die de record-heuristiek zou missen, maar de query
    # is waarde-onthullend → deterministisch geblokkeerd.
    out = "PostNL 11\nDHL 7\nDPD 5\nUPS 4\nGLS 2"
    r = dg.guard_playground_output({"output": out, "exit_code": 0}, enabled=True,
                                   command="SELECT carrier, COUNT(*) FROM parcel GROUP BY carrier",
                                   playground_id=None)
    assert r.get("guarded") is True and "value_revealing" in r["guard_reason"]


def test_guard_allows_counting_safe_output():
    # Een DESCRIBE HISTORY-achtige tabel: ziet er tabellarisch uit maar is
    # telling-veilig → doorgelaten (alleen PII-vangnet blijft).
    out = "version,operation,rows\n0,WRITE,25\n1,SETPROPS,\n2,MERGE,10"
    r = dg.guard_playground_output({"output": out, "exit_code": 0}, enabled=True,
                                   command="DESCRIBE HISTORY dbo.parcel", playground_id=None)
    assert not r.get("guarded")


def test_planner_policy_mentions_key_rules():
    assert "TELLING-VEILIG" in PLANNER_POLICY
    assert "COUNT(DISTINCT" in PLANNER_POLICY
    assert "WAARDE-ONTHULLEND" in PLANNER_POLICY
    assert "value_counts" in PLANNER_POLICY


# ── audit-facts (Fase 1: auditbare guard-beslissing per exec) ────────────────
def test_guard_output_carries_audit_facts():
    # Telling-veilig → doorgelaten, met facts voor de audit-log.
    r = dg.guard_playground_output({"output": "version,rows\n0,25", "exit_code": 0},
                                   enabled=True, command="DESCRIBE HISTORY dbo.parcel",
                                   playground_id=None)
    assert not r.get("guarded")
    assert r["guard_facts"]["gov_class"] == "counting_safe"
    assert "provenance" in r["guard_facts"] and "output_bytes" in r["guard_facts"]

    # Waarde-onthullend → geblokkeerd, met facts + reden.
    r2 = dg.guard_playground_output({"output": "PostNL 11\nDHL 7", "exit_code": 0},
                                    enabled=True,
                                    command="SELECT carrier, COUNT(*) FROM parcel GROUP BY carrier",
                                    playground_id=None)
    assert r2.get("guarded") is True
    assert r2["guard_facts"]["gov_class"] == "value_revealing"

    # Guard uit → geen facts (audit legt 'guard_enabled' apart vast).
    r3 = dg.guard_playground_output({"output": "x", "exit_code": 0}, enabled=False,
                                    command="SELECT * FROM parcel", playground_id=None)
    assert "guard_facts" not in r3


# ---------------------------------------------------------- false-positive regressies (run 3)
def test_describe_with_print_row_is_safe():
    # DESCRIBE doorlopen met print(r[...]) is metadata → telling-veilig (was FP).
    assert _cls("for r in con.sql('DESCRIBE dbo.parcel').fetchall(): print(r[0], r[1])") == "counting_safe"


def test_print_subscript_of_metadata_not_blocked():
    # Item-types/kolomnamen printen met print(i[...]) mag (geen kolomwaarden-idioom).
    assert _cls("for i in items: print(i['displayName'], i['type'])") != "value_revealing"
    assert _cls("cols = con.sql('DESCRIBE t').fetchall(); print(cols[0])") == "counting_safe"


def test_real_value_idioms_still_blocked():
    # De echte waarde-idioms blijven wél geblokkeerd.
    assert _cls("df['carrier'].value_counts()") == "value_revealing"
    assert _cls("SELECT DISTINCT carrier FROM parcel") == "value_revealing"
    assert _cls("SELECT MIN(weight_kg) FROM parcel") == "value_revealing"
