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


def test_think_tag_stream_splitter_across_deltas():
    """Streaming: tags mogen over delta-grenzen heen gebroken zijn."""
    from services.providers.base import ThinkTagStreamSplitter

    s = ThinkTagStreamSplitter()
    chunks: list[tuple[str, str]] = []
    for delta in ["<thi", "nk>redeneer ", "stap 1</th", "ink>{\"antwoord\"", ": 4}"]:
        chunks.extend(s.feed(delta))
    chunks.extend(s.flush())
    reasoning = "".join(t for k, t in chunks if k == "reasoning")
    text = "".join(t for k, t in chunks if k == "text")
    assert reasoning == "redeneer stap 1"
    assert text == '{"antwoord": 4}'

    # Zonder tags: alles is tekst, ook met een '<' die geen tag blijkt.
    s2 = ThinkTagStreamSplitter()
    out = s2.feed("a < b en verder")
    out += s2.flush()
    assert "".join(t for k, t in out if k == "text") == "a < b en verder"
    assert all(k == "text" for k, _ in out)


def test_quota_exhausted_is_not_retried_as_rate_limit():
    """insufficient_quota is permanent — must be classified apart from transient
    rate limits, anders blijft de chat in 60s-retry-lussen hangen."""
    from services.openai_usage_control import is_quota_exhausted_error, is_rate_limit_error

    class _Err(Exception):
        status_code = 429
        code = "insufficient_quota"

    quota = _Err("Error code: 429 - You have no credits remaining (credit_balance_exhausted)")
    assert is_quota_exhausted_error(quota) is True
    assert is_rate_limit_error(quota) is True  # zonder de aparte check zou hij loopen

    class _Rate(Exception):
        status_code = 429
        code = "rate_limit_exceeded"

    transient = _Rate("Rate limit reached, retry after 2s")
    assert is_quota_exhausted_error(transient) is False
