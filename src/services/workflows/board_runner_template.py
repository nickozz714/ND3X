"""
services/workflows/board_runner_template.py

Standardised "Board Runner" workflow: the LLM-driven loop that works the agent
board. It is not hand-built each time — this factory materialises it as two real
workflows so every run is a normal WorkflowRun (visible in workflow-runs, and
schedulable via CRON):

  Parent "Board Runner"
    1. board_pull(status=todo)         → claims the top-N ready items to 'doing'
    2. for_each(items) → child WF      → one child run per item

  Child "Board Runner — worker"
    1. assistant op, engine "board_worker"
         → resolves the worker per item (item.worker override → board.worker
           routing slot: an LLM model OR the Claude Code CLI),
         → runs IN the item's playground (data-egress-guard applies),
         → the agent works against the item's acceptance and MUST close the loop
           on the board itself (board__update status=done|blocked, board__create
           follow-ups) — nothing is left in 'doing'.

The per-item worker + playground travel in the board_pull payload; the executor's
"board_worker" engine reads them (see WorkflowExecutor._execute_assistant_operation).
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from component.logging import get_logger

log = get_logger(__name__)

CHILD_NAME = "Board Runner — worker"
PARENT_NAME = "Board Runner"


def _unique_name(svc, base: str) -> str:
    existing = {w.name for w in svc.get_all(limit=1000, include_disabled=True)}
    if base not in existing:
        return base
    n = 2
    while f"{base} ({n})" in existing:
        n += 1
    return f"{base} ({n})"


def _resolve_default_assistant_id(db: Session) -> int:
    """The assistant id an orchestrator-engine worker runs as. For the
    claude_code engine it is unused, but a valid id keeps the orchestrator path
    working when the worker resolves to an LLM model."""
    try:
        from services.assistants.assistant_service import AssistantService
        rows = AssistantService(db).get_all(limit=100) or []
    except Exception:  # noqa: BLE001
        rows = []
    planner = next((a for a in rows if (getattr(a, "assistant_type", "") or "").lower() == "planner"), None)
    a = planner or (rows[0] if rows else None)
    return int(getattr(a, "id", 0) or 0)


def create_board_runner(
    db: Session,
    *,
    status: str = "todo",
    limit: int = 3,
    schedule_cron: Optional[str] = None,
    ready_only: bool = True,
    max_concurrency: int = 1,
    org_id: Optional[int] = None,
    project_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Create the Board Runner parent + child workflows. Returns their ids/names.

    The parent is created DISABLED when a CRON is given only after review — no,
    we create it enabled=bool(no error) but leave scheduling to the caller: it is
    enabled so it can be triggered immediately; pass ``schedule_cron`` to also run
    it on a timer."""
    from schemas.workflow import WorkflowCreate, WorkflowOperationCreate
    from services.workflows.workflow_service import WorkflowService

    svc = WorkflowService(db)
    assistant_id = _resolve_default_assistant_id(db)

    # 1) Child workflow: the per-item worker.
    child_name = _unique_name(svc, CHILD_NAME)
    child = svc.create(
        WorkflowCreate(
            name=child_name,
            description=(
                "Per-item worker of the Board Runner. Resolves the worker (LLM "
                "model or Claude Code CLI) from the item's override or the "
                "board.worker slot, works the item in its playground, and closes "
                "the loop on the board (status + follow-ups)."
            ),
            is_enabled=True,
            operations=[
                WorkflowOperationCreate(
                    name="Work board item",
                    operation_type="assistant",
                    operation_ref_id=assistant_id,
                    position=1,
                    config={"execution": {"engine": "board_worker"}},
                )
            ],
        ),
        org_id=org_id,
        project_id=project_id,
    )

    # 2) Parent workflow: pull the column, fan out to the child per item.
    parent_name = _unique_name(svc, PARENT_NAME)
    parent = svc.create(
        WorkflowCreate(
            name=parent_name,
            description=(
                "Works the agent board: pulls the top ready items of a column and "
                "runs each through the Board Runner worker (in its playground, "
                "with its chosen worker). Schedulable via CRON."
            ),
            is_enabled=True,
            schedule_cron=schedule_cron,
            operations=[
                WorkflowOperationCreate(
                    name="Pull board items",
                    operation_type="board_pull",
                    operation_ref_id=0,
                    position=1,
                    config={
                        "status": status,
                        "limit": int(limit),
                        "ready_only": bool(ready_only),
                        "claim": True,
                        "iterable_name": "items",
                    },
                ),
                WorkflowOperationCreate(
                    name="Work each item",
                    operation_type="for_each",
                    operation_ref_id=int(child.id),
                    position=2,
                    depends_on=[1],
                    config={
                        "items_source": {
                            "source": "previous_operation_output",
                            "path": "downstream_handoff.iterables.items",
                            "name": "items",
                            "required": False,
                            "default": [],
                        },
                        "max_concurrency": int(max_concurrency),
                        "failure_strategy": "continue",
                    },
                ),
            ],
        ),
        org_id=org_id,
        project_id=project_id,
    )

    log.infox("Board Runner workflow aangemaakt", parent_id=parent.id,
              parent_name=parent_name, child_id=child.id, child_name=child_name,
              status=status, limit=limit, schedule_cron=schedule_cron,
              project_id=project_id)
    return {
        "parent": {"id": parent.id, "name": parent_name},
        "child": {"id": child.id, "name": child_name},
        "status": status,
        "limit": int(limit),
        "schedule_cron": schedule_cron,
    }
