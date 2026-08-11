from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query

from authentication.dependencies import require_org, require_project, require_user
from services.assistant_project_service import AssistantProjectService
from services.assistant_thread_service import AssistantThreadService
from services.thread_category_service import ThreadCategoryService


router = APIRouter(
    prefix="/threads",
    tags=["Assistant threads"],
    dependencies=[Depends(require_user)],
)


@router.post("/projects")
async def create_project(payload: Dict[str, Any]):
    return await AssistantProjectService().create(payload)


@router.get("/projects")
async def list_projects(
    q: Optional[str] = None,
    include_archived: bool = False,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    ctx=Depends(require_org),
):
    # Gescoped op de kijker: alleen de EIGEN "Persoonlijk" (nooit die van
    # anderen), org-projecten van de eigen organisatie, en restricted projecten
    # alleen voor effectieve leden (org owners/admins zien alles behalve
    # andermans personal).
    return await AssistantProjectService().list(
        q=q,
        include_archived=include_archived,
        limit=limit,
        offset=offset,
        for_user_id=ctx.user_id,
        org_id=ctx.org_id,
        is_org_admin=ctx.org_role in ("owner", "admin"),
    )


@router.get("/projects/{project_id}")
async def get_project(project_id: str):
    return await AssistantProjectService().get(project_id)


@router.patch("/projects/{project_id}")
async def update_project(project_id: str, payload: Dict[str, Any]):
    return await AssistantProjectService().update(project_id, payload)


@router.delete("/projects/{project_id}")
async def delete_project(
    project_id: str,
    delete_threads: bool = Query(default=True),
    delete_memories: bool = Query(default=False),
):
    """Delete a project (and by default its threads + messages). Set
    delete_memories=true to also remove thread/project-scoped memories, beliefs
    and curiosity jobs — the front-end asks the user which they want."""
    return await AssistantProjectService().delete(
        project_id, delete_threads=delete_threads, delete_memories=delete_memories
    )


@router.get("/categories")
async def list_categories(ctx=Depends(require_project)):
    """Chat categories of the ACTIVE project (phase 7)."""
    return await ThreadCategoryService().list(project_id=ctx.project_id)


@router.post("/categories")
async def create_category(payload: Dict[str, Any], ctx=Depends(require_project)):
    return await ThreadCategoryService().create(
        project_id=ctx.project_id,
        name=str(payload.get("name") or ""),
        position=payload.get("position"),
        created_by=ctx.user_id,
    )


@router.patch("/categories/{category_id}")
async def update_category(category_id: str, payload: Dict[str, Any], ctx=Depends(require_project)):
    return await ThreadCategoryService().update(
        category_id=category_id,
        project_id=ctx.project_id,
        name=payload.get("name"),
        position=payload.get("position"),
    )


@router.delete("/categories/{category_id}")
async def delete_category(category_id: str, ctx=Depends(require_project)):
    """Delete a category; its threads are kept and become uncategorised."""
    return await ThreadCategoryService().delete(
        category_id=category_id, project_id=ctx.project_id
    )


@router.get("/threads")
async def list_threads(
    project_id: Optional[str] = None,
    include_archived: bool = False,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    ctx=Depends(require_project),
):
    # Phase 7: the sidebar shows ONLY the active project's threads — the active
    # project (X-ND3X-Project header, personal fallback) is the default filter;
    # an explicit query param still overrides (e.g. admin/project screens).
    return await AssistantThreadService().list_threads(
        project_id=project_id or ctx.project_id,
        include_archived=include_archived,
        limit=limit,
        offset=offset,
        org_id=ctx.org_id,
    )


@router.get("/threads/{thread_id}")
async def get_thread(thread_id: str, ctx=Depends(require_project)):
    svc = AssistantThreadService()
    await svc.assert_thread_visible(thread_id, org_id=ctx.org_id, project_id=ctx.project_id)
    return await svc.get_thread(thread_id)

@router.patch("/threads/{thread_id}")
async def update_thread(thread_id: str, payload: Dict[str, Any], ctx=Depends(require_project)):
    svc = AssistantThreadService()
    await svc.assert_thread_visible(thread_id, org_id=ctx.org_id, project_id=ctx.project_id)
    return await svc.update_thread(thread_id, payload)


@router.delete("/threads/{thread_id}")
async def delete_thread(
    thread_id: str,
    delete_memories: bool = Query(default=False),
    ctx=Depends(require_project),
):
    """Delete a thread + its messages. Set delete_memories=true to also remove
    the thread's memories, beliefs and curiosity jobs (the front-end asks)."""
    svc = AssistantThreadService()
    await svc.assert_thread_visible(thread_id, org_id=ctx.org_id, project_id=ctx.project_id)
    return await svc.delete_thread(thread_id, delete_memories=delete_memories)

@router.post("/threads/{thread_id}/messages/{message_id}/important")
async def set_message_important(thread_id: str, message_id: str, payload: Dict[str, Any], ctx=Depends(require_project)):
    """Flag/unflag a message as important. Flagging forces it into the cognition
    pipeline (memory/belief/curiosity), bypassing the triviality router."""
    svc = AssistantThreadService()
    await svc.assert_thread_visible(thread_id, org_id=ctx.org_id, project_id=ctx.project_id)
    important = bool(payload.get("important", True))
    return await svc.mark_message_important(
        thread_id=thread_id, message_id=message_id, important=important
    )


@router.get("/threads/{thread_id}/messages")
async def list_thread_messages(
    thread_id: str,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    ctx=Depends(require_project),
):
    svc = AssistantThreadService()
    await svc.assert_thread_visible(thread_id, org_id=ctx.org_id, project_id=ctx.project_id)
    return await svc.list_messages(
        thread_id=thread_id,
        limit=limit,
        offset=offset,
    )