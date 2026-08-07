"""
services/providers/reasoning_effort.py

Per-model reasoning-effort resolution (AI Models → per model "Reasoning effort").
Providers call `configured_reasoning_effort(model_id)` at request-build time:
None → send nothing (provider default / adaptive). The value is only ever sent
for models the operator explicitly configured, so a wrong level can never leak
to a model that does not support reasoning parameters.
"""
from __future__ import annotations

from typing import Optional

from component.logging import get_logger

log = get_logger(__name__)

VALID_EFFORTS = ("minimal", "low", "medium", "high", "xhigh")


def configured_reasoning_effort(model_id: Optional[str]) -> Optional[str]:
    """The configured effort for this model id, or None (auto). Best-effort:
    a lookup hiccup must never break a chat turn."""
    mid = (model_id or "").strip()
    if not mid:
        return None
    try:
        from db.database import SessionLocal
        from models.provider import ProviderModel
        db = SessionLocal()
        try:
            rows = db.query(ProviderModel.reasoning_effort).filter(
                ProviderModel.model_id == mid).all()
        finally:
            db.close()
        for (val,) in rows:
            eff = (val or "").strip().lower()
            if eff in VALID_EFFORTS:
                return eff
        return None
    except Exception:  # noqa: BLE001
        return None
