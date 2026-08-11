"""
services/playground/execution_context.py

Uitvoeringscontext voor playground-gebonden runs (fase 2). De ask-runner zet
hier het playground-id van de gebonden thread; de builtin tools raadplegen het
en routeren hun uitvoering naar de container. Contextvar zodat parallelle runs
elkaar nooit kruisen (elke asyncio-task erft z'n eigen kopie)."""
from __future__ import annotations

from contextvars import ContextVar, Token
from typing import Optional

_active_playground: ContextVar[Optional[str]] = ContextVar("nd3x_active_playground", default=None)


def set_active_playground(playground_id: Optional[str]) -> Token:
    return _active_playground.set(playground_id)


def reset_active_playground(token: Token) -> None:
    _active_playground.reset(token)


def active_playground_id() -> Optional[str]:
    return _active_playground.get()


# ── Data-egress session-taint ────────────────────────────────────────────────
# Zodra een data-plane read (klantdata) in een playground is gedetecteerd, wordt
# die playground gemarkeerd zodat de data-guard latere — mogelijk geaggregeerde —
# output uit dezelfde sessie strenger beoordeelt. Proces-globaal: de guard draait
# in het hoofdproces, alle exec-calls van een sessie delen deze staat.
_data_plane_tainted: set[str] = set()


def mark_data_plane_touched(playground_id: Optional[str]) -> None:
    if playground_id:
        _data_plane_tainted.add(str(playground_id))


def is_data_plane_tainted(playground_id: Optional[str]) -> bool:
    return bool(playground_id) and str(playground_id) in _data_plane_tainted


def clear_data_plane_taint(playground_id: Optional[str]) -> None:
    _data_plane_tainted.discard(str(playground_id or ""))
