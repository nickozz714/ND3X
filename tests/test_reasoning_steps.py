"""Reasoning surfacing: <think>-tag splitting in providers and the
model_reasoning trace event → chat step mapping."""
from __future__ import annotations

from services.providers.base import split_reasoning_tags
from services.assistants.ask_job_callbacks import steps_from_trace


def test_split_reasoning_tags_basic():
    text, reasoning = split_reasoning_tags("<think>eerst nadenken</think>Het antwoord is 4.")
    assert text == "Het antwoord is 4."
    assert reasoning == "eerst nadenken"


def test_split_reasoning_tags_passthrough_and_edge_cases():
    # Geen tags → ongewijzigd.
    assert split_reasoning_tags("gewoon antwoord") == ("gewoon antwoord", "")
    assert split_reasoning_tags("") == ("", "")
    # Meerdere blokken worden samengevoegd.
    text, reasoning = split_reasoning_tags("<think>a</think>X<think>b</think>Y")
    assert text == "XY" and reasoning == "a\n\nb"
    # Afgekapte (ongesloten) think aan het begin → alles is reasoning, geen tekst.
    text, reasoning = split_reasoning_tags("<think>nooit afgemaakt…")
    assert text == "" and reasoning == "nooit afgemaakt…"


def test_steps_from_trace_maps_model_reasoning():
    trace = [
        {"type": "agent_narration", "say": "Ik zoek het op."},
        {"type": "model_reasoning", "summary": "Model reasoning (12 tekens)",
         "reasoning": "stap 1: lees de vraag"},
        {"type": "tool_call", "tool": "web_search", "summary": "Using web_search"},
    ]
    steps = steps_from_trace(trace)
    assert steps == [
        {"kind": "say", "text": "Ik zoek het op."},
        {"kind": "reasoning", "text": "stap 1: lees de vraag"},
        {"kind": "tool", "text": "Using web_search"},
    ]
    # Leeg reasoning-veld levert géén stap op.
    assert steps_from_trace([{"type": "model_reasoning", "reasoning": "  "}]) == []
