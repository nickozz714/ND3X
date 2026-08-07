# repository/thread_category_repository.py

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional
from uuid import uuid4

from sqlalchemy import func, select

from db.database import SessionLocal
from models.assistant_thread import AssistantThreadModel, ThreadCategoryModel
from services.system_cognition.models import utc_now_iso


class ThreadCategoryRepository:
    """Chat sub-categories within a project (multi-tenancy phase 7). Deleting a
    category keeps its threads: their category_id is cleared explicitly here,
    because legacy databases carry the column without the FK constraint."""

    async def list_for_project(self, project_id: str) -> List[Dict[str, Any]]:
        def _run():
            db = SessionLocal()
            try:
                rows = (
                    db.execute(
                        select(ThreadCategoryModel)
                        .where(ThreadCategoryModel.project_id == project_id)
                        .order_by(ThreadCategoryModel.position.asc(),
                                  ThreadCategoryModel.created_at.asc())
                    )
                    .scalars()
                    .all()
                )
                return [self._to_dict(r) for r in rows]
            finally:
                db.close()

        return await asyncio.to_thread(_run)

    async def get(self, category_id: str) -> Optional[Dict[str, Any]]:
        def _run():
            db = SessionLocal()
            try:
                row = db.get(ThreadCategoryModel, category_id)
                return self._to_dict(row) if row else None
            finally:
                db.close()

        return await asyncio.to_thread(_run)

    async def create(
        self,
        *,
        project_id: str,
        name: str,
        position: Optional[int] = None,
        created_by: Optional[int] = None,
    ) -> Dict[str, Any]:
        now = utc_now_iso()

        def _run():
            db = SessionLocal()
            try:
                pos = position
                if pos is None:
                    max_pos = db.execute(
                        select(func.max(ThreadCategoryModel.position))
                        .where(ThreadCategoryModel.project_id == project_id)
                    ).scalar()
                    pos = (int(max_pos) + 1) if max_pos is not None else 0
                row = ThreadCategoryModel(
                    id=str(uuid4()),
                    project_id=project_id,
                    name=name[:255],
                    position=pos,
                    created_by=created_by,
                    created_at=now,
                    updated_at=now,
                )
                db.add(row)
                db.commit()
                db.refresh(row)
                return self._to_dict(row)
            finally:
                db.close()

        return await asyncio.to_thread(_run)

    async def update(
        self,
        *,
        category_id: str,
        name: Optional[str] = None,
        position: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        now = utc_now_iso()

        def _run():
            db = SessionLocal()
            try:
                row = db.get(ThreadCategoryModel, category_id)
                if not row:
                    return None
                if name is not None:
                    row.name = name[:255]
                if position is not None:
                    row.position = int(position)
                row.updated_at = now
                db.commit()
                db.refresh(row)
                return self._to_dict(row)
            finally:
                db.close()

        return await asyncio.to_thread(_run)

    async def delete(self, category_id: str) -> Optional[Dict[str, int]]:
        """Delete a category; its threads survive with category_id cleared."""
        def _run():
            db = SessionLocal()
            try:
                row = db.get(ThreadCategoryModel, category_id)
                if not row:
                    return None
                cleared = (
                    db.query(AssistantThreadModel)
                    .filter(AssistantThreadModel.category_id == category_id)
                    .update({"category_id": None}, synchronize_session=False)
                )
                db.delete(row)
                db.commit()
                return {"threads_uncategorised": cleared}
            finally:
                db.close()

        return await asyncio.to_thread(_run)

    def _to_dict(self, row: ThreadCategoryModel) -> Dict[str, Any]:
        return {
            "id": row.id,
            "project_id": row.project_id,
            "name": row.name,
            "position": row.position,
            "created_by": row.created_by,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }
