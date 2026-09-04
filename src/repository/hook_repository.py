"""
repository/hook_repository.py

DB access for hooks. Scoping is INCLUSIVE, like the other tenant assets: a
project sees its own hooks plus the org-wide ones (project_id NULL), so an
operator can hang one memory backend on the whole org and let a single project
add its own on top.
"""
from __future__ import annotations

from typing import List, Optional

from sqlalchemy import or_
from sqlalchemy.orm import Session

from component.logging import get_logger
from models.hook import Hook

log = get_logger(__name__)


class HookRepository:
    def __init__(self, db: Session, org_id: Optional[int] = None,
                 project_id: Optional[str] = None):
        self.db = db
        self.org_id = org_id
        self.project_id = project_id

    def _scoped(self):
        q = self.db.query(Hook)
        if self.org_id is not None:
            q = q.filter(or_(Hook.org_id == self.org_id, Hook.org_id.is_(None)))
        if self.project_id is not None:
            q = q.filter(or_(Hook.project_id == self.project_id, Hook.project_id.is_(None)))
        return q

    def get_all(self) -> List[Hook]:
        return self._scoped().order_by(Hook.event, Hook.position, Hook.id).all()

    def get_by_id(self, hook_id: int) -> Optional[Hook]:
        return self._scoped().filter(Hook.id == hook_id).first()

    def for_event(self, event: str) -> List[Hook]:
        """The enabled hooks that should fire for one event, in run order."""
        return (
            self._scoped()
            .filter(Hook.event == event, Hook.is_enabled.is_(True))
            .order_by(Hook.position, Hook.id)
            .all()
        )

    def create(self, hook: Hook) -> Hook:
        self.db.add(hook)
        self.db.commit()
        self.db.refresh(hook)
        return hook

    def save(self, hook: Hook) -> Hook:
        self.db.commit()
        self.db.refresh(hook)
        return hook

    def delete(self, hook: Hook) -> None:
        self.db.delete(hook)
        self.db.commit()
