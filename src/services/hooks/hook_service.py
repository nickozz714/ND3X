"""
services/hooks/hook_service.py

CRUD for hooks plus the two dispatch entry points the orchestrator calls.

Dispatch rules that matter:
  - UserPromptSubmit is AWAITED, because its output has to be in the prompt.
    Hooks run in their configured order and their outputs are concatenated. A
    failing hook is skipped (on_error="ignore") unless it is marked "fail", in
    which case the turn is aborted — that is the only way a hook can stop a turn.
  - TurnEnd is FIRE-AND-FORGET. It is scheduled as a task and the caller moves
    on immediately; a slow memory backend must never make the user wait for an
    answer they already have.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from component.logging import get_logger
from models.hook import Hook, HOOK_EVENTS, HOOK_KINDS, HOOK_ON_ERROR
from repository.hook_repository import HookRepository
from schemas.hook import HookCreate, HookUpdate
from services.hooks.hook_runner import HookResult, run_hook

log = get_logger(__name__)

EVENT_USER_PROMPT_SUBMIT = "UserPromptSubmit"
EVENT_TURN_END = "TurnEnd"


class HookAborted(Exception):
    """A UserPromptSubmit hook with on_error="fail" did not succeed. The turn
    must not proceed — the operator declared this context non-optional."""

    def __init__(self, hook_name: str, error: str):
        self.hook_name = hook_name
        self.error = error
        super().__init__(f"Hook '{hook_name}' faalde en is als verplicht ingesteld: {error}")


class HookService:
    def __init__(self, db: Session, org_id: Optional[int] = None,
                 project_id: Optional[str] = None):
        self.db = db
        self.org_id = org_id
        self.project_id = project_id
        self.repository = HookRepository(db, org_id=org_id, project_id=project_id)

    # ── CRUD ────────────────────────────────────────────────────────────────
    @staticmethod
    def _validate(event: Optional[str], kind: Optional[str], on_error: Optional[str],
                  command: Optional[str], url: Optional[str]) -> None:
        if event is not None and event not in HOOK_EVENTS:
            raise HTTPException(status_code=400,
                                detail=f"event moet één van {list(HOOK_EVENTS)} zijn")
        if kind is not None and kind not in HOOK_KINDS:
            raise HTTPException(status_code=400,
                                detail=f"kind moet één van {list(HOOK_KINDS)} zijn")
        if on_error is not None and on_error not in HOOK_ON_ERROR:
            raise HTTPException(status_code=400,
                                detail=f"on_error moet één van {list(HOOK_ON_ERROR)} zijn")
        if kind == "command" and not (command or "").strip():
            raise HTTPException(status_code=400, detail="een command-hook heeft een commando nodig")
        if kind == "http" and not (url or "").strip():
            raise HTTPException(status_code=400, detail="een http-hook heeft een url nodig")

    def list(self) -> List[Hook]:
        return self.repository.get_all()

    def get(self, hook_id: int) -> Hook:
        item = self.repository.get_by_id(hook_id)
        if not item:
            raise HTTPException(status_code=404, detail="Hook not found")
        return item

    def create(self, data: HookCreate) -> Hook:
        self._validate(data.event, data.kind, data.on_error, data.command, data.url)
        hook = Hook(
            org_id=self.org_id,
            project_id=self.project_id,
            name=data.name,
            description=data.description,
            event=data.event,
            kind=data.kind,
            command=data.command,
            url=data.url,
            headers=data.headers,
            timeout_seconds=data.timeout_seconds,
            on_error=data.on_error,
            is_enabled=data.is_enabled,
            position=data.position,
        )
        created = self.repository.create(hook)
        log.infox("Hook aangemaakt", hook_id=created.id, event=created.event, kind=created.kind)
        return created

    def update(self, hook_id: int, data: HookUpdate) -> Hook:
        hook = self.get(hook_id)
        patch = data.model_dump(exclude_unset=True)
        self._validate(
            patch.get("event", hook.event) if "event" in patch else None,
            patch.get("kind", hook.kind),
            patch.get("on_error", hook.on_error) if "on_error" in patch else None,
            patch.get("command", hook.command),
            patch.get("url", hook.url),
        )
        for field, value in patch.items():
            setattr(hook, field, value)
        saved = self.repository.save(hook)
        log.infox("Hook bijgewerkt", hook_id=saved.id, fields=list(patch.keys()))
        return saved

    def delete(self, hook_id: int) -> None:
        hook = self.get(hook_id)
        self.repository.delete(hook)
        log.infox("Hook verwijderd", hook_id=hook_id)

    # ── Bookkeeping ─────────────────────────────────────────────────────────
    def _record(self, hook: Hook, result: HookResult) -> None:
        """Persist the outcome so the GUI can show a hook's health. Best-effort:
        a bookkeeping failure must not turn into a turn failure."""
        try:
            hook.last_run_at = datetime.now(timezone.utc)
            hook.last_status = result.status
            hook.last_error = (result.error or None)
            hook.last_duration_ms = result.duration_ms
            self.db.commit()
        except Exception as exc:  # noqa: BLE001
            self.db.rollback()
            log.warningx("Hook-status wegschrijven mislukt", hook_id=getattr(hook, "id", None),
                         error=str(exc)[:200])

    # ── Dispatch ────────────────────────────────────────────────────────────
    async def run_user_prompt_submit(self, payload: Dict[str, Any]) -> str:
        """Fire the UserPromptSubmit hooks and return the text to inject.

        Raises HookAborted when a hook marked on_error="fail" does not succeed.
        """
        hooks = self.repository.for_event(EVENT_USER_PROMPT_SUBMIT)
        if not hooks:
            return ""

        body = {"event": EVENT_USER_PROMPT_SUBMIT, **payload}
        blocks: List[str] = []
        for hook in hooks:
            result = await run_hook(hook, body)
            self._record(hook, result)
            if not result.ok:
                if (hook.on_error or "ignore") == "fail":
                    log.errorx("Verplichte hook faalde — turn afgebroken",
                               hook_id=hook.id, name=hook.name, error=result.error)
                    raise HookAborted(hook.name, result.error or result.status)
                log.warningx("Hook faalde; turn gaat door zonder die context",
                             hook_id=hook.id, name=hook.name,
                             status=result.status, error=result.error)
                continue
            if result.output.strip():
                blocks.append(result.output.strip())

        if not blocks:
            return ""
        log.infox("Hook-context geïnjecteerd", event=EVENT_USER_PROMPT_SUBMIT,
                  hook_count=len(hooks), block_count=len(blocks),
                  chars=sum(len(b) for b in blocks))
        return "\n\n".join(blocks)

    async def run_turn_end(self, payload: Dict[str, Any]) -> None:
        """Fire the TurnEnd hooks. Output is discarded on purpose: this event is
        the write half, and anything a backend wants to say back belongs in the
        NEXT turn's UserPromptSubmit."""
        hooks = self.repository.for_event(EVENT_TURN_END)
        if not hooks:
            return
        body = {"event": EVENT_TURN_END, **payload}
        for hook in hooks:
            result = await run_hook(hook, body)
            self._record(hook, result)
            if not result.ok:
                log.warningx("TurnEnd-hook faalde (genegeerd)", hook_id=hook.id,
                             name=hook.name, status=result.status, error=result.error)

    async def test(self, hook_id: int, payload: Dict[str, Any]) -> HookResult:
        """Run one hook on demand with a sample payload (the GUI's Test button)."""
        hook = self.get(hook_id)
        body = {"event": hook.event, **payload}
        result = await run_hook(hook, body)
        self._record(hook, result)
        return result


def dispatch_turn_end(payload: Dict[str, Any], *, org_id: Optional[int] = None,
                      project_id: Optional[str] = None) -> None:
    """Schedule the TurnEnd hooks without making the caller wait.

    Opens its own session: the caller's request-scoped session is usually closed
    by the time this runs. Never raises — a failed write-back must not surface
    as a failed turn to the user, who already has their answer.
    """
    async def _run() -> None:
        from db.database import SessionLocal
        db = SessionLocal()
        try:
            await HookService(db, org_id=org_id, project_id=project_id).run_turn_end(payload)
        except Exception as exc:  # noqa: BLE001
            log.warningx("TurnEnd-hooks uitvoeren mislukt (genegeerd)", error=str(exc)[:300])
        finally:
            db.close()

    try:
        asyncio.get_running_loop().create_task(_run())
    except RuntimeError:
        # No loop (sync context / tests) — running them is optional, skipping is safe.
        log.debugx("Geen event loop voor TurnEnd-hooks; overgeslagen")
