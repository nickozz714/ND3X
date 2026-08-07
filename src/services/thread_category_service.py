# services/thread_category_service.py

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import HTTPException

from repository.assistant_project_repository import AssistantProjectRepository
from repository.thread_category_repository import ThreadCategoryRepository


class ThreadCategoryService:
    """Chat sub-categories within a project (multi-tenancy phase 7). All
    operations are scoped to the ACTIVE project: a category outside it is
    treated as not found."""

    def __init__(self):
        self.repository = ThreadCategoryRepository()
        self.project_repository = AssistantProjectRepository()

    async def list(self, *, project_id: Optional[str]) -> List[Dict[str, Any]]:
        if not project_id:
            return []
        return await self.repository.list_for_project(project_id)

    async def create(
        self,
        *,
        project_id: Optional[str],
        name: str,
        position: Optional[int] = None,
        created_by: Optional[int] = None,
    ) -> Dict[str, Any]:
        if not project_id:
            raise HTTPException(status_code=400, detail="No active project")
        if not (name or "").strip():
            raise HTTPException(status_code=400, detail="Category name is required")
        project = await self.project_repository.get(project_id)
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        return await self.repository.create(
            project_id=project_id,
            name=name.strip(),
            position=position,
            created_by=created_by,
        )

    async def update(
        self,
        *,
        category_id: str,
        project_id: Optional[str],
        name: Optional[str] = None,
        position: Optional[int] = None,
    ) -> Dict[str, Any]:
        await self._assert_in_project(category_id, project_id)
        if name is not None and not name.strip():
            raise HTTPException(status_code=400, detail="Category name is required")
        item = await self.repository.update(
            category_id=category_id,
            name=name.strip() if name is not None else None,
            position=position,
        )
        if not item:
            raise HTTPException(status_code=404, detail="Category not found")
        return item

    async def delete(self, *, category_id: str, project_id: Optional[str]) -> Dict[str, Any]:
        """Delete a category. Its threads are kept and become uncategorised."""
        await self._assert_in_project(category_id, project_id)
        counts = await self.repository.delete(category_id)
        if counts is None:
            raise HTTPException(status_code=404, detail="Category not found")
        return {"ok": True, **counts}

    async def _assert_in_project(self, category_id: str, project_id: Optional[str]) -> Dict[str, Any]:
        cat = await self.repository.get(category_id)
        if not cat or (project_id and cat["project_id"] != project_id):
            raise HTTPException(status_code=404, detail="Category not found")
        return cat
