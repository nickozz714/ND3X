"""Board Runner: the LLM-driven, playground-scoped workflow that works the agent
board. Covers the worker resolver (per-item override → board.worker slot), the
board_pull payload carrying the item's playground+worker, the "board_worker"
engine (resolves the engine/model, runs IN the item's playground, injects the
status contract), and the standardised template that materialises the workflows.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# Full model registry so relationship strings resolve when the executor imports.
for _m in (
    "authenticate", "audit", "assistant", "tool", "assistant_tool", "mcp_server",
    "assistant_output_chunk", "system_cognition", "log_entry", "application_settings",
    "skill", "skill_file", "assistant_skill", "skill_tool", "assistant_thread",
    "shell_script", "token_usage", "text_document", "provider", "fabric_data_agent",
    "transfer", "meeting_profile", "slash_command", "secret", "workflow", "board",
):
    __import__(f"models.{_m}")

import models.board as bm
from schemas.board import BoardItemCreate
from services.board_service import BoardService
from services.providers import capability_router
from services.providers.capability_router import (
    resolve_worker, CapabilityNotConfigured, ALL_SLOTS)
from services.workflows.workflow_executor import WorkflowExecutor
from services.playground.execution_context import active_playground_id


# ----------------------------------------------------------------- resolver

def test_board_worker_slot_registered():
    assert "board.worker" in ALL_SLOTS


def test_resolve_worker_item_override_claude_code():
    assert resolve_worker(None, "claude_code") == {
        "engine": "claude_code", "model": None, "source": "item"}
    assert resolve_worker(None, "claude_code:haiku") == {
        "engine": "claude_code", "model": "haiku", "source": "item"}


def test_resolve_worker_item_override_model():
    assert resolve_worker(None, "gpt-5.4-mini") == {
        "engine": "orchestrator", "model": "gpt-5.4-mini", "source": "item"}


def test_resolve_worker_falls_back_to_slot(monkeypatch):
    monkeypatch.setattr(capability_router, "resolved_models",
                        lambda db: {"board.worker": "claude_code:haiku"})
    assert resolve_worker(object()) == {
        "engine": "claude_code", "model": "haiku", "source": "slot"}
    monkeypatch.setattr(capability_router, "resolved_models",
                        lambda db: {"board.worker": "openai:gpt-x"})
    assert resolve_worker(object()) == {
        "engine": "orchestrator", "model": "gpt-x", "source": "slot"}


def test_resolve_worker_unconfigured_raises(monkeypatch):
    monkeypatch.setattr(capability_router, "resolved_models", lambda db: {"board.worker": None})
    with pytest.raises(CapabilityNotConfigured):
        resolve_worker(object())


# ------------------------------------------------------- model / service

@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:")
    bm.BoardItem.__table__.create(bind=engine)
    s = sessionmaker(bind=engine)()
    try:
        yield s
    finally:
        s.close()


def test_item_carries_playground_and_worker(db):
    svc = BoardService(db)
    item = svc.create_item(BoardItemCreate(
        title="Werk dit af", playground_id="pg-42", worker="claude_code"), actor="agent")
    assert item.playground_id == "pg-42"
    assert item.worker == "claude_code"
    d = svc.to_dict(item)
    assert d["playground_id"] == "pg-42" and d["worker"] == "claude_code"


# --------------------------------------------------- payload helpers

def test_board_item_from_payload_prefers_for_each_item():
    payload = {"workflow_input": {"board_item_id": 1, "for_each_item": {"board_item_id": 9, "title": "X"}}}
    assert WorkflowExecutor._board_item_from_payload(payload)["board_item_id"] == 9


def test_board_item_from_payload_top_level_and_raw():
    assert WorkflowExecutor._board_item_from_payload(
        {"workflow_input": {"board_item_id": 3, "title": "T"}})["board_item_id"] == 3
    assert WorkflowExecutor._board_item_from_payload(
        {"board_item_id": 5})["board_item_id"] == 5


def test_board_worker_question_has_item_and_status_contract():
    q = WorkflowExecutor._board_worker_question(
        {"board_item_id": 7, "title": "Fix login", "acceptance": "users can log in"},
        "Execute this workflow operation.")
    assert "Board item #7" in q and "Fix login" in q and "users can log in" in q
    assert "board__update(id=7, status='done'" in q
    assert "status='blocked'" in q and "board__create" in q
    assert "Never leave item #7 in 'doing'" in q


# --------------------------------------------- board_worker engine E2E

class _FakeRunRepo:
    def __init__(self):
        self.db = None
        self.runs = {}
        self.op_runs = {}
        self._r = 100
        self._o = 5000

    def create_run(self, *, workflow_id, trigger_type, input_payload=None, **kw):
        run = SimpleNamespace(id=self._r, workflow_id=workflow_id, status="queued",
                              input_payload=input_payload or {}, result_payload=None,
                              error=None, project_id=None, operation_runs=[])
        self._r += 1
        self.runs[run.id] = run
        return run

    def get_run(self, rid):
        return self.runs.get(rid)

    def get_run_with_operations(self, rid):
        return self.runs.get(rid)

    def mark_running(self, rid):
        self.runs[rid].status = "running"; return self.runs[rid]

    def mark_finished(self, rid, *, result_payload=None):
        self.runs[rid].status = "success"; self.runs[rid].result_payload = result_payload; return self.runs[rid]

    def mark_failed(self, rid, *, error, result_payload=None):
        self.runs[rid].status = "failed"; self.runs[rid].error = error; return self.runs[rid]

    def mark_waiting(self, rid, *, result_payload=None):
        self.runs[rid].status = "waiting"; return self.runs[rid]

    def create_operation_run(self, *, workflow_run_id, workflow_operation_id, input_payload=None):
        op = SimpleNamespace(id=self._o, workflow_run_id=workflow_run_id,
                             workflow_operation_id=workflow_operation_id, status="running",
                             input_payload=input_payload or {}, output_payload=None,
                             error=None, trace=[], progress_payload={})
        self._o += 1
        self.op_runs[op.id] = op
        self.runs[workflow_run_id].operation_runs.append(op)
        return op

    def finish_operation_run(self, oid, *, output_payload=None, trace=None):
        self.op_runs[oid].status = "success"; self.op_runs[oid].output_payload = output_payload; return self.op_runs[oid]

    def fail_operation_run(self, oid, *, error, output_payload=None, trace=None):
        self.op_runs[oid].status = "failed"; self.op_runs[oid].error = error; return self.op_runs[oid]

    def update_operation_run_progress(self, oid, payload):
        return self.op_runs.get(oid)

    def is_cancel_requested(self, rid):
        return False


class _FakeWorkflowRepo:
    def __init__(self, wfs):
        self.workflows = {w.id: w for w in wfs}

    def get_by_id(self, wid):
        return self.workflows.get(wid)

    def get_with_operations(self, wid):
        return self.workflows.get(wid)


def _op(op_id, op_type, config=None, *, depends_on=None, ref_id=None):
    return SimpleNamespace(id=op_id, name=f"op_{op_id}", operation_type=op_type,
                           operation_ref_id=ref_id, config=config or {},
                           depends_on=depends_on or [], on_failure_follow_up=None,
                           on_success_follow_up=None, timeout_seconds=None,
                           retry_policy=None, position=op_id)


def _wf(wid, ops):
    return SimpleNamespace(id=wid, name=f"wf_{wid}", is_enabled=True, operations=ops, project_id=None)


@pytest.fixture(autouse=True)
def _dummy_sessionlocal(monkeypatch):
    """resolve_worker opens a SessionLocal for the slot fallback; with an item
    override it never touches the session, so a dummy is enough here."""
    class _Ctx:
        def __enter__(self):
            return None

        def __exit__(self, *a):
            return False
    monkeypatch.setattr("db.database.SessionLocal", lambda: _Ctx())


class _Recorder:
    """Assistant runner that records the model + the ACTIVE playground at call time."""
    def __init__(self):
        self.calls = []

    async def run(self, **kwargs):
        self.calls.append({**kwargs, "_pg": active_playground_id()})
        return {"mode": "final", "answer": "ok", "trace": []}


def _item_payload():
    return {"board_item_id": 1, "title": "Fix X", "acceptance": "X works",
            "worker": "gpt-x", "playground_id": "pg-1"}


def test_board_worker_orchestrator_runs_in_playground_with_contract():
    recorder = _Recorder()
    child = _wf(7, [_op(1, "assistant", {"execution": {"engine": "board_worker"}}, ref_id=99)])
    ex = WorkflowExecutor(workflow_repository=_FakeWorkflowRepo([child]),
                          run_repository=_FakeRunRepo(), assistant_runner=recorder)
    run = ex.run_repository.create_run(workflow_id=7, trigger_type="manual", input_payload=_item_payload())
    result = asyncio.run(ex.execute_run(run.id))
    assert result["status"] == "success"
    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    # Worker resolved from the item override → orchestrator pinned to that model.
    assert call["model"] == "gpt-x"
    # Ran INSIDE the item's playground (contextvar set for the whole step).
    assert call["_pg"] == "pg-1"
    # The status contract + item context reached the worker.
    assert "Board item #1" in call["question"] and "board__update(id=1" in call["question"]
    # Context is cleaned up after the run.
    assert active_playground_id() is None


class _FakeClaudeCodeRunner:
    def __init__(self):
        self.calls = []

    async def run(self, **kwargs):
        self.calls.append({**kwargs, "_pg": active_playground_id()})
        return {"mode": "final", "answer": "done", "downstream_handoff": None, "trace": []}


def test_board_worker_claude_code_engine_runs_in_playground():
    cc = _FakeClaudeCodeRunner()
    child = _wf(7, [_op(1, "assistant", {"execution": {"engine": "board_worker"}}, ref_id=99)])
    ex = WorkflowExecutor(workflow_repository=_FakeWorkflowRepo([child]),
                          run_repository=_FakeRunRepo(), assistant_runner=_Recorder(),
                          claude_code_runner=cc)
    payload = {**_item_payload(), "worker": "claude_code"}
    run = ex.run_repository.create_run(workflow_id=7, trigger_type="manual", input_payload=payload)
    result = asyncio.run(ex.execute_run(run.id))
    assert result["status"] == "success"
    assert len(cc.calls) == 1
    assert cc.calls[0]["_pg"] == "pg-1"  # CLI step ran bound to the playground
    # The item context + contract reached the CLI worker's question too.
    assert "Board item #1" in cc.calls[0]["question"]


# ----------------------------------------------------- template factory

def test_create_board_runner_template(monkeypatch):
    import models.workflow as wfm
    from services.workflows import board_runner_template as brt

    engine = create_engine("sqlite:///:memory:")
    wfm.Workflow.__table__.create(bind=engine)
    wfm.WorkflowOperation.__table__.create(bind=engine)
    session = sessionmaker(bind=engine)()
    monkeypatch.setattr(brt, "_resolve_default_assistant_id", lambda db: 0)
    try:
        out = brt.create_board_runner(session, status="todo", limit=5,
                                      schedule_cron="0 * * * *", project_id="proj-1")
    finally:
        session.close()
    assert out["parent"]["name"] == "Board Runner"
    assert out["child"]["name"].startswith("Board Runner")
    assert out["schedule_cron"] == "0 * * * *"

    # Re-open to inspect the persisted definitions.
    s2 = sessionmaker(bind=engine)()
    try:
        parent = s2.get(wfm.Workflow, out["parent"]["id"])
        child = s2.get(wfm.Workflow, out["child"]["id"])
        ptypes = sorted(o.operation_type for o in parent.operations)
        assert ptypes == ["board_pull", "for_each"]
        assert parent.schedule_cron == "0 * * * *"
        # for_each targets the child workflow and reads board_pull's iterable.
        fe = next(o for o in parent.operations if o.operation_type == "for_each")
        assert fe.operation_ref_id == child.id
        assert fe.config["items_source"]["path"] == "downstream_handoff.iterables.items"
        # child runs the board_worker engine.
        cop = child.operations[0]
        assert cop.operation_type == "assistant"
        assert cop.config["execution"]["engine"] == "board_worker"
    finally:
        s2.close()


# ── orchestrator-worker shell policy (regressie: E2E vond policy_denied) ──────
def test_board_worker_shell_policy_requires_lab():
    # Zonder lab: geen policy -> shell blijft fail-closed (geen host-shell).
    assert WorkflowExecutor._board_worker_shell_policy(None) is None
    assert WorkflowExecutor._board_worker_shell_policy("") is None
    # Met lab: een auto-confirm policy voor de guarded shell.
    pol = WorkflowExecutor._board_worker_shell_policy("lab-123")
    assert pol["guarded_tools"]["system__shell_exec"]["auto_confirm"] is True


def test_board_worker_shell_policy_allows_shell_in_lab():
    # De geïnjecteerde policy laat een orchestrator-worker de shell draaien.
    from services.assistants.orchestration.guarded_tool_policy import (
        evaluate_workflow_guarded_tool_policy,
    )
    pol = WorkflowExecutor._board_worker_shell_policy("lab-123")
    d = evaluate_workflow_guarded_tool_policy(
        tool="system__shell_exec",
        tool_args={"command": "echo hello > /workspace/e2e.txt"},
        execution_policy=pol,
    )
    assert d.allowed is True and d.auto_confirmed is True


def test_board_worker_without_policy_is_denied():
    # Zonder policy (het oude gedrag) wordt de shell geweigerd — precies de
    # 'missing guarded tool workflow policy' die de E2E-run blootlegde.
    from services.assistants.orchestration.guarded_tool_policy import (
        evaluate_workflow_guarded_tool_policy,
    )
    d = evaluate_workflow_guarded_tool_policy(
        tool="system__shell_exec",
        tool_args={"command": "echo hi"},
        execution_policy={},  # board_worker op droeg geen execution_policy
    )
    assert d.allowed is False and d.reason == "missing guarded tool workflow policy"


# ── gestrande 'doing' reconcile (E2E-vondst: gefaalde worker liet item hangen) ─
def _seed_item(status):
    engine = create_engine("sqlite:///:memory:")
    bm.BoardItem.__table__.create(bind=engine)
    Session = sessionmaker(bind=engine)
    s = Session()
    svc = BoardService(s)
    item = svc.create_item(BoardItemCreate(title="stuck"), actor="agent")
    svc.move_item(item.id, status, actor="agent")
    item_id = item.id
    s.close()
    return Session, item_id


def test_reconcile_forces_stranded_doing_item_to_blocked(monkeypatch):
    Session, item_id = _seed_item("doing")
    monkeypatch.setattr("db.database.SessionLocal", Session)

    ex = WorkflowExecutor.__new__(WorkflowExecutor)
    op = SimpleNamespace(id=1, config={"execution": {"engine": "board_worker"}})
    ex._reconcile_board_worker_failure(op, {"input": {"board_item_id": item_id}},
                                       RuntimeError("boom: policy_denied"))

    s = Session()
    got = BoardService(s).get_item(item_id)
    assert got.status == "blocked"
    assert "worker faalde" in (got.result or "")
    s.close()


def test_reconcile_is_noop_for_nonboard_op_and_closed_item(monkeypatch):
    # Non-board op: laat het item met rust, ook al staat het op 'doing'.
    Session, doing_id = _seed_item("doing")
    monkeypatch.setattr("db.database.SessionLocal", Session)
    ex = WorkflowExecutor.__new__(WorkflowExecutor)
    ex._reconcile_board_worker_failure(
        SimpleNamespace(id=2, config={"execution": {"engine": "orchestrator"}}),
        {"input": {"board_item_id": doing_id}}, RuntimeError("x"))
    s = Session()
    assert BoardService(s).get_item(doing_id).status == "doing"
    s.close()

    # Board op maar het item is al gesloten (done): niet overschrijven.
    Session2, done_id = _seed_item("done")
    monkeypatch.setattr("db.database.SessionLocal", Session2)
    ex._reconcile_board_worker_failure(
        SimpleNamespace(id=3, config={"execution": {"engine": "board_worker"}}),
        {"input": {"board_item_id": done_id}}, RuntimeError("x"))
    s = Session2()
    assert BoardService(s).get_item(done_id).status == "done"
    s.close()
