"""Data-egress-guard v2: onderscheidt infra-/metadata-inventaris (mag door) van
klant-records (tegenhouden), met provenance-classificatie, structurele record-
detectie, checksums en session-taint. De twee echte gevallen:
  - 857 workspace-namen (control-plane / lijst) → doorlaten
  - parcel-records (data-plane / getypte resultset) → blokkeren
"""
from __future__ import annotations

import asyncio
import json

import pytest

from services.playground import data_guard as dg
from services.playground.execution_context import clear_data_plane_taint


# ---------------------------------------------------------- provenance
def test_classify_command_control_vs_data():
    assert dg.classify_command("az rest --url https://api.fabric.microsoft.com/v1/workspaces") == "control"
    assert dg.classify_command("az account show") == "control"
    assert dg.classify_command("DESCRIBE dbo.parcel") == "control"
    assert dg.classify_command("SELECT * FROM parcel LIMIT 0") == "control"
    assert dg.classify_command("SELECT parcel_id, carrier FROM parcel") == "data"
    assert dg.classify_command("python -c 'import pandas; pd.read_parquet(x)'") == "data"
    assert dg.classify_command("cat /workspace/parcels.csv") == "data"
    assert dg.classify_command("az storage blob download -f x") == "data"
    assert dg.classify_command("echo hoi") == "unknown"
    assert dg.classify_command(None) == "unknown"


# ---------------------------------------------------------- checksums
def test_iban_and_luhn_validation():
    assert dg._iban_ok("NL91ABNA0417164300")      # geldige test-IBAN
    assert not dg._iban_ok("NL00ABNA0417164300")
    assert dg._luhn_ok("4111111111111111")        # geldige test-creditcard
    assert not dg._luhn_ok("4111111111111112")


# ---------------------------------------------------------- record detectie
def _workspaces_list(n=857):
    # 1-koloms lijst van namen → GEEN records.
    return "\n".join(f"BYOM {i} Finance DEV" for i in range(n))


def _workspaces_json(n=857):
    return json.dumps({"value": [
        {"id": f"00000000-0000-0000-0000-{i:012d}", "displayName": f"WS {i}",
         "type": "Workspace"} for i in range(n)]})


def _parcel_csv(n=29):
    head = "parcel_id,tracking_code,carrier,city,weight_kg,status"
    rows = [f"{9000+i},NL{1000000+i},PostNL,Amsterdam,{10.0+i:.2f},Created" for i in range(n)]
    return head + "\n" + "\n".join(rows)


def test_workspace_list_is_not_records():
    assert dg.record_rows(_workspaces_list()) == 0
    assert dg.record_rows(_workspaces_json()) == 0  # metadata-objecten, geen waardevelden


def test_parcel_csv_is_records():
    assert dg.record_rows(_parcel_csv()) >= 20


# ---------------------------------------------------------- inspect_output
def test_workspaces_pass_records_block():
    # 857 namen — de false positive uit v1 — gaat nu DOOR.
    assert dg.inspect_output(_workspaces_list())["allowed"] is True
    assert dg.inspect_output(_workspaces_json())["allowed"] is True
    # parcel-records — de false negative uit v1 — wordt nu GEBLOKKEERD.
    v = dg.inspect_output(_parcel_csv())
    assert v["allowed"] is False and "records" in v["reason"]


def test_control_plane_provenance_allows_even_structured():
    # Zelfs als control-plane output structureel op records lijkt: doorlaten
    # (het PII-vangnet blijft wel gelden).
    assert dg.inspect_output(_parcel_csv(), provenance="control")["allowed"] is True


def test_data_plane_provenance_is_strict():
    # Onder de gewone drempel (10), maar data-plane → toch blok.
    small = "a,b,c\n1,2020-01-01,9.5\n2,2020-01-02,8.0\n3,2020-01-03,7.0"
    assert dg.inspect_output(small, provenance="data")["allowed"] is False


def test_bsn_pii_blocks_regardless():
    bsns = "\n".join(["111222333"] * 6)  # 111222333 haalt de 11-proef
    assert dg._is_valid_bsn("111222333")
    assert dg.inspect_output(bsns)["allowed"] is False


def test_plain_text_and_counts_pass():
    assert dg.inspect_output("Er zijn 857 workspaces, verdeeld over West Europe.")["allowed"] is True
    assert dg.inspect_output("Klaar. 3 bestanden verwerkt.")["allowed"] is True


# ---------------------------------------------------------- session-taint
def test_session_taint_lowers_threshold_and_marks_on_data_read():
    pg = "pg-taint-test"
    clear_data_plane_taint(pg)
    # Een data-plane commando markeert de sessie…
    dg.guard_playground_output({"output": "x", "exit_code": 0}, enabled=True,
                               command="SELECT * FROM parcel", playground_id=pg)
    from services.playground.execution_context import is_data_plane_tainted
    assert is_data_plane_tainted(pg) is True
    # …waarna een kleine resultset (onder de normale drempel) tóch blokkeert.
    small = "a,b,c\n1,2020-01-01,9.5\n2,2020-01-02,8.0\n3,2020-01-03,7.0"
    out = dg.guard_playground_output({"output": small, "exit_code": 0}, enabled=True,
                                     command="echo done", playground_id=pg)
    assert out.get("guarded") is True
    clear_data_plane_taint(pg)


def test_guard_disabled_passes_through():
    r = {"output": _parcel_csv(), "exit_code": 0}
    assert dg.guard_playground_output(r, enabled=False) == r


# ---------------------------------------------------------- spoor B (lokaal model)
def test_llm_module_defaults_and_local_only(monkeypatch):
    from services.playground import data_guard_llm as m
    monkeypatch.delenv("DATA_GUARD_LLM_MODEL", raising=False)
    monkeypatch.delenv("DATA_GUARD_LLM_URL", raising=False)
    monkeypatch.delenv("DATA_GUARD_LLM_DISABLED", raising=False)
    assert m._model() == m.DEFAULT_GUARD_MODEL          # standaard-model uit de doos
    assert m._is_local("http://localhost:11434")
    assert m._is_local("http://192.168.2.15:11434")     # LAN mag
    assert not m._is_local("https://api.openai.com")    # cloud niet


def test_llm_second_opinion_skips_on_nonlocal(monkeypatch):
    from services.playground import data_guard_llm as m
    monkeypatch.setenv("DATA_GUARD_LLM_URL", "https://evil.example.com")
    # Niet-lokale URL → check draait niet (None), lekt niets naar de cloud.
    assert asyncio.run(m.llm_second_opinion("PostNL 11, DHL 7")) is None


def test_llm_second_opinion_globally_disabled(monkeypatch):
    from services.playground import data_guard_llm as m
    monkeypatch.setenv("DATA_GUARD_LLM_DISABLED", "1")
    assert asyncio.run(m.llm_second_opinion("wat dan ook")) is None
