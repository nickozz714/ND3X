"""
services/providers/routing_context.py

Actief project van de lopende run, voor project-niveau routing (contextvar —
elke asyncio-task erft z'n eigen kopie, parallelle runs kruisen nooit). De
ask-runner zet 'm; registry_service.resolve_slot geeft een project-override
voorrang boven de org-toewijzing.
"""
from __future__ import annotations

from contextvars import ContextVar
from typing import Optional

_active_project: ContextVar[Optional[str]] = ContextVar("nd3x_routing_project", default=None)


def set_routing_project(project_id: Optional[str]) -> None:
    _active_project.set(str(project_id) if project_id else None)


def routing_project_id() -> Optional[str]:
    return _active_project.get()
