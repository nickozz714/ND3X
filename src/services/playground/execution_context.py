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
