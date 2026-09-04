"""
utils/timestamps.py

The shared "now" for the string-timestamp tables (threads, projects, categories),
which store ISO-8601 UTC text rather than DATETIME columns.

Previously lived in the System Cognition package; it moved here when that feature
was removed, because the thread/project repositories still need it and must not
depend on a feature module.
"""
from __future__ import annotations

from datetime import datetime, timezone


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
