"""
services/board_service.py

CRUD + selection for the agent's Kanban board. Used by three callers with the
same logic: the board__* builtin tools (agent), the board router (user GUI),
and the board_pull workflow operation (top-N selection for fan-out).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from component.logging import get_logger
from models.board import (
    BOARD_ORIGINS,
    BOARD_PRIORITIES,
    BOARD_STATUSES,
    PRIORITY_ORDER,
    BoardItem,
)
from schemas.board import BoardItemCreate, BoardItemUpdate

log = get_logger(__name__)

# Sentinel for "caller did not ask for tenant scoping" — lets internal callers
# (board__* tools, the board_pull/reconcile paths) keep the unscoped by-id lookup
# while the human router opts INTO project scoping. None is a real scope value
# ("org-shared / project_id IS NULL"), so it can't double as "unscoped".
_UNSCOPED = object()


def _validate_enum(value: Optional[str], allowed: tuple, field: str) -> Optional[str]:
    if value is None:
        return None
    v = str(value).strip().lower()
    if v not in allowed:
        raise ValueError(f"{field} must be one of {', '.join(allowed)} (got {value!r})")
    return v


class BoardService:
    def __init__(self, db: Session):
        self.db = db

    # ------------------------------------------------------------------ read

    def list_items(
        self,
        *,
        status: Optional[str] = None,
        limit: Optional[int] = None,
        ready_only: bool = False,
        project_id: Optional[str] = None,
    ) -> List[BoardItem]:
        """Items, ordered for a column: priority desc, then manual position, then
        oldest first. `ready_only` drops items whose dependencies aren't done.
        `project_id` scopes the board to the active project (phase 6: each project
        has its own board); None shows org-shared items (project_id IS NULL)."""
        q = self.db.query(BoardItem)
        if project_id:
            q = q.filter(BoardItem.project_id == project_id)
        else:
            q = q.filter(BoardItem.project_id.is_(None))
        if status:
            q = q.filter(BoardItem.status == _validate_enum(status, BOARD_STATUSES, "status"))
        items = q.all()
        items.sort(key=lambda it: (
            -PRIORITY_ORDER.get((it.priority or "medium"), 1),
            it.position if it.position is not None else 100,
            it.id,
        ))
        if ready_only:
            items = [it for it in items if self.is_ready(it)]
        if limit is not None and limit >= 0:
            items = items[:limit]
        return items

    def get_item(self, item_id: int, *, project_scope: Any = _UNSCOPED) -> Optional[BoardItem]:
        """Load a board item by id. Pass ``project_scope`` (the active project id,
        or None for the org-shared view) to enforce TENANT scoping: the item must
        belong to that project, else it is invisible (→ None → 404). Mirrors
        list_items so a cross-project/cross-org id can't be read/mutated by id.
        Omit project_scope for internal callers that are already project-scoped."""
        q = self.db.query(BoardItem).filter(BoardItem.id == item_id)
        if project_scope is not _UNSCOPED:
            if project_scope:
                q = q.filter(BoardItem.project_id == project_scope)
            else:
                q = q.filter(BoardItem.project_id.is_(None))
        return q.first()

    def is_ready(self, item: BoardItem) -> bool:
        """An item is ready when every dependency is done (or it has none)."""
        deps = list(item.depends_on or [])
        if not deps:
            return True
        done = {
            r.id for r in self.db.query(BoardItem)
            .filter(BoardItem.id.in_(deps), BoardItem.status == "done").all()
        }
        return all(d in done for d in deps)

    def to_dict(self, item: BoardItem) -> Dict[str, Any]:
        return {
            "id": item.id,
            "title": item.title,
            "description": item.description,
            "status": item.status,
            "priority": item.priority,
            "acceptance": item.acceptance,
            "depends_on": list(item.depends_on or []),
            "labels": list(item.labels or []),
            "origin": item.origin,
            "updated_by": item.updated_by,
            "result": item.result,
            "position": item.position,
            "workflow_run_id": item.workflow_run_id,
            "thread_id": item.thread_id,
            "playground_id": item.playground_id,
            "worker": item.worker,
            "ready": self.is_ready(item),
            "created_at": item.created_at.isoformat() if item.created_at else None,
            "updated_at": item.updated_at.isoformat() if item.updated_at else None,
        }

    # ----------------------------------------------------------------- write

    def create_item(self, data: BoardItemCreate, *, actor: str = "user", project_id: str | None = None) -> BoardItem:
        actor = _validate_enum(actor, BOARD_ORIGINS, "actor") or "user"
        item = BoardItem(
            project_id=project_id,
            title=data.title.strip(),
            description=data.description,
            status=_validate_enum(data.status, BOARD_STATUSES, "status") or "todo",
            priority=_validate_enum(data.priority, BOARD_PRIORITIES, "priority") or "medium",
            acceptance=data.acceptance,
            depends_on=list(data.depends_on or []),
            labels=[str(x) for x in (data.labels or [])],
            origin=_validate_enum(data.origin, BOARD_ORIGINS, "origin") or actor,
            updated_by=actor,
            playground_id=(data.playground_id or None),
            worker=(data.worker or None),
        )
        self.db.add(item)
        self.db.commit()
        self.db.refresh(item)
        log.infox("Board item aangemaakt", item_id=item.id, actor=actor, status=item.status)
        return item

    def update_item(self, item_id: int, data: BoardItemUpdate, *, actor: str = "user",
                    project_scope: Any = _UNSCOPED) -> Optional[BoardItem]:
        item = self.get_item(item_id, project_scope=project_scope)
        if item is None:
            return None
        actor = _validate_enum(actor, BOARD_ORIGINS, "actor") or "user"
        fields = data.model_dump(exclude_unset=True)
        if "status" in fields:
            fields["status"] = _validate_enum(fields["status"], BOARD_STATUSES, "status")
        if "priority" in fields:
            fields["priority"] = _validate_enum(fields["priority"], BOARD_PRIORITIES, "priority")
        if "labels" in fields and fields["labels"] is not None:
            fields["labels"] = [str(x) for x in fields["labels"]]
        for k, v in fields.items():
            if v is not None or k in ("description", "acceptance", "result",
                                      "playground_id", "worker"):
                setattr(item, k, v)
        item.updated_by = actor
        self.db.commit()
        self.db.refresh(item)
        log.infox("Board item bijgewerkt", item_id=item.id, actor=actor,
                  changed=list(fields.keys()))
        return item

    def move_item(self, item_id: int, status: str, *, result: Optional[str] = None,
                  actor: str = "user") -> Optional[BoardItem]:
        patch = BoardItemUpdate(status=status)
        if result is not None:
            patch.result = result
        return self.update_item(item_id, patch, actor=actor)

    def delete_item(self, item_id: int, *, project_scope: Any = _UNSCOPED) -> bool:
        item = self.get_item(item_id, project_scope=project_scope)
        if item is None:
            return False
        self.db.delete(item)
        self.db.commit()
        log.infox("Board item verwijderd", item_id=item_id)
        return True

    # ------------------------------------------------------ workflow support

    def pull(self, *, status: str = "todo", limit: int = 3, ready_only: bool = True) -> List[BoardItem]:
        """The board_pull selection: top-N of a column by priority, dependency-ready.

        This is the 'work the TODO / a subset' primitive — a workflow fans out
        over the returned items via For-Each. Binnen een run geldt het bord van
        het project van die run (contextvar); daarbuiten het org-brede bord."""
        try:
            from services.providers.routing_context import routing_project_id
            pid = routing_project_id()
        except Exception:  # noqa: BLE001
            pid = None
        return self.list_items(status=status, limit=max(0, int(limit)),
                               ready_only=ready_only, project_id=pid)
