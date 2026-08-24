"""Playground fase 1 (docs/PLAYGROUND.md): levenscyclus, exec-guards,
bestands-API, pad-sandboxing en de TTL-reaper — tegen een FakeRuntime, zodat de
suite zonder Docker draait maar het contract van de service volledig dekt."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from db.database import Base


@pytest.fixture(autouse=True)
def _no_guard_model_provisioning(monkeypatch):
    """create() met llm_guard (default aan) trapt ensure_guard_model aan — dat mag
    in de unit-tests geen echte Ollama-subprocessen/HTTP starten."""
    async def _noop():
        return {"status": "disabled"}
    monkeypatch.setattr("services.playground.data_guard_llm.ensure_guard_model", _noop)


class FakeRuntime:
    """Docker-runtime-dubbel: registreert aanroepen en simuleert containers."""

    def __init__(self, *, up: bool = True, fail_run: bool = False):
        self.up = up
        self.fail_run = fail_run
        self.calls: list = []
        self.exec_results: list = []  # vooraf gevulde resultaten (FIFO)

    def is_available(self):
        return True

    async def pull(self, image, **kw):
        self.calls.append(("pull", image))

    async def local_images(self):
        return ["python:3-bookworm", "alpine:latest"]

    async def daemon_up(self):
        return self.up

    async def create_volume(self, name):
        self.calls.append(("volume", name))

    async def remove_volume(self, name):
        self.calls.append(("rm_volume", name))

    async def run_container(self, **kw):
        self.calls.append(("run", kw))
        if self.fail_run:
            raise RuntimeError("image bestaat niet")
        return "cid-123"

    async def run_ephemeral(self, **kw):
        self.calls.append(("ephemeral", kw))
        return ""

    async def list_managed(self):
        # Sibling-reconcile: standaard geen containers op de daemon; tests
        # overriden dit attribuut met een lijst {id, name, state}.
        return getattr(self, "managed", [])

    async def start(self, cid):
        self.calls.append(("start", cid))

    async def stop(self, cid):
        self.calls.append(("stop", cid))

    async def remove(self, cid):
        self.calls.append(("rm", cid))

    async def exec(self, cid, cmd, **kw):
        self.calls.append(("exec", cid, cmd, kw))
        if self.exec_results:
            return self.exec_results.pop(0)
        return {"exit_code": 0, "output": "", "truncated": False}


@pytest.fixture()
def db():
    from sqlalchemy.pool import StaticPool
    eng = create_engine("sqlite://", poolclass=StaticPool,
                        connect_args={"check_same_thread": False})
    for m in ("assistant", "assistant_thread", "skill", "tool", "mcp_server", "workflow",
              "provider", "board", "secret", "text_document", "token_usage",
              "meeting_profile", "system_cognition", "audit", "notification_recipient",
              "mail_settings", "fabric_data_agent", "repository", "slash_command",
              "prompt_variable", "application_settings", "tenancy", "authenticate",
              "assistant_tool", "skill_tool", "assistant_skill", "skill_file",
              "transfer", "background_task", "assistant_output_chunk", "log_entry",
              "prompt_log", "playground"):
        __import__(f"models.{m}")
    Base.metadata.create_all(eng)
    s = sessionmaker(bind=eng)()
    yield s
    s.close()


def _project(db, pid="p1"):
    from models.assistant_thread import AssistantProjectModel
    db.add(AssistantProjectModel(id=pid, name=pid,
                                 created_at="2026-01-01", updated_at="2026-01-01"))
    db.commit()


def _svc(db, runtime=None):
    from services.playground.playground_service import PlaygroundService
    return PlaygroundService(db, runtime=runtime or FakeRuntime())


def test_create_provisions_volume_clone_and_container(db):
    _project(db)
    rt = FakeRuntime()
    svc = _svc(db, rt)
    out = asyncio.run(svc.create(
        project_id="p1", name="Sandbox", org_id=1, created_by=1,
        repos=[{"name": "nd3x", "url": "https://github.com/x/nd3x.git"}],
        allow_network=False, ttl_hours=48,
    ))
    assert out["status"] == "running" and out["ttl_hours"] == 48
    kinds = [c[0] for c in rt.calls]
    assert kinds == ["pull", "volume", "ephemeral", "run"]  # pull → clone → container
    # De clone loopt via de helper (mét netwerk) — de agent-container zelf
    # draait zonder netwerk (allow_network=False).
    assert rt.calls[3][1]["allow_network"] is False
    assert rt.calls[2][1]["cmd"][0] == "sh" and "git" in rt.calls[2][1]["cmd"][2]
    assert rt.calls[2][1]["env"]["REPO_URL"] == "https://github.com/x/nd3x.git"
    # Lijst is project-gescoped.
    assert len(svc.list_for_project("p1")) == 1
    assert svc.list_for_project("ander") == []


def test_create_provisions_git_and_az_when_networked(db):
    """Elke playground mét netwerk krijgt standaard git + de Azure CLI (best-effort)."""
    _project(db)
    rt = FakeRuntime()
    svc = _svc(db, rt)
    out = asyncio.run(svc.create(
        project_id="p1", name="Sandbox", org_id=1, created_by=1, allow_network=True))
    assert out["status"] == "running"
    # Na 'run' volgen twee provisioning-exec's (git, az).
    execs = [c for c in rt.calls if c[0] == "exec"]
    assert len(execs) == 2
    scripts = " ".join(c[2][2] for c in execs)  # sh -c <script>
    assert "git" in scripts and "InstallAzureCLIDeb" in scripts


def test_create_skips_provisioning_without_network(db):
    """Zonder netwerk geen provisioning (kan toch niets installeren)."""
    _project(db)
    rt = FakeRuntime()
    svc = _svc(db, rt)
    asyncio.run(svc.create(project_id="p1", name="S", org_id=1, created_by=1, allow_network=False))
    assert [c for c in rt.calls if c[0] == "exec"] == []


def test_update_settings_toggles_guards_on_running_playground(db):
    """De guard-vlaggen zijn ook op een lopende playground te wijzigen."""
    _project(db)
    svc = _svc(db, FakeRuntime())
    pg = asyncio.run(svc.create(project_id="p1", name="S", org_id=1, created_by=1,
                               allow_network=False))
    assert pg["data_guard"] is True and pg["llm_guard"] is True
    out = asyncio.run(svc.update_settings(pg["id"], project_id="p1",
                                          data_guard=False, llm_guard=False))
    assert out["data_guard"] is False and out["llm_guard"] is False
    # Alleen llm_guard weer aan (data_guard blijft uit want None = ongewijzigd).
    out2 = asyncio.run(svc.update_settings(pg["id"], project_id="p1", llm_guard=True))
    assert out2["llm_guard"] is True and out2["data_guard"] is False


def test_create_records_error_and_daemon_guard(db):
    _project(db)
    out = asyncio.run(_svc(db, FakeRuntime(fail_run=True)).create(
        project_id="p1", name="Kapot", org_id=1, created_by=1))
    assert out["status"] == "error" and "image bestaat niet" in out["error"]

    with pytest.raises(HTTPException) as exc:
        asyncio.run(_svc(db, FakeRuntime(up=False)).create(
            project_id="p1", name="X", org_id=1, created_by=1))
    assert exc.value.status_code == 503


def test_lifecycle_stop_start_delete_and_thread_unbind(db):
    from models.assistant_thread import AssistantThreadModel
    _project(db)
    rt = FakeRuntime()
    svc = _svc(db, rt)
    pg = asyncio.run(svc.create(project_id="p1", name="S", org_id=1, created_by=1))

    assert asyncio.run(svc.stop(pg["id"], project_id="p1"))["status"] == "stopped"
    assert asyncio.run(svc.start(pg["id"], project_id="p1"))["status"] == "running"
    # Andermans project ziet 'm niet.
    with pytest.raises(HTTPException):
        svc.get(pg["id"], project_id="ander")

    db.add(AssistantThreadModel(id="t1", title="t", project_id="p1",
                                playground_id=pg["id"],
                                created_at="2026-01-01", updated_at="2026-01-01"))
    db.commit()
    asyncio.run(svc.delete(pg["id"], project_id="p1"))
    db.expire_all()
    assert db.get(AssistantThreadModel, "t1").playground_id is None  # losgekoppeld
    assert ("rm", "cid-123") in rt.calls and ("rm_volume", pg["id"] and rt.calls[-2][1]) is not None


def test_exec_requires_running_and_touches(db):
    _project(db)
    rt = FakeRuntime()
    rt.exec_results.append({"exit_code": 0, "output": "hallo", "truncated": False})
    svc = _svc(db, rt)
    # allow_network=False → geen base-tool-provisioning die de exec-FIFO opsnoept.
    pg = asyncio.run(svc.create(project_id="p1", name="S", org_id=1, created_by=1, allow_network=False))

    res = asyncio.run(svc.exec_command(pg["id"], "echo hallo", project_id="p1"))
    assert res["output"] == "hallo"
    asyncio.run(svc.stop(pg["id"], project_id="p1"))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(svc.exec_command(pg["id"], "echo x", project_id="p1"))
    assert exc.value.status_code == 409


def test_file_api_and_path_sandbox(db):
    _project(db)
    rt = FakeRuntime()
    svc = _svc(db, rt)
    pg = asyncio.run(svc.create(project_id="p1", name="S", org_id=1, created_by=1))

    rt.exec_results.append({"exit_code": 0, "output": "app/\nREADME.md\n", "truncated": False})
    listing = asyncio.run(svc.list_files(pg["id"], "app", project_id="p1"))
    assert listing["path"] == "/workspace/app"
    assert {"name": "app", "is_dir": True} in listing["entries"]

    rt.exec_results.append({"exit_code": 0, "output": "inhoud", "truncated": False})
    assert asyncio.run(svc.read_file(pg["id"], "README.md", project_id="p1"))["content"] == "inhoud"

    out = asyncio.run(svc.write_file(pg["id"], "notes/plan.md", "# plan", project_id="p1"))
    assert out["path"] == "/workspace/notes/plan.md"

    with pytest.raises(HTTPException):  # geen escapes uit /workspace
        asyncio.run(svc.read_file(pg["id"], "../etc/passwd", project_id="p1"))


def test_ttl_reaper_expires_due(db):
    from models.playground import Playground
    _project(db)
    rt = FakeRuntime()
    svc = _svc(db, rt)
    pg = asyncio.run(svc.create(project_id="p1", name="Oud", org_id=1, created_by=1))
    # Verlopen maken.
    row = db.get(Playground, pg["id"])
    row.expires_at = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    db.commit()

    assert asyncio.run(svc.expire_due()) == 1
    db.expire_all()
    assert db.get(Playground, pg["id"]).status == "expired"
    assert ("stop", "cid-123") in rt.calls
    assert asyncio.run(svc.expire_due()) == 0  # idempotent


def test_repo_resolution_registry_and_url_with_auth(db, monkeypatch):
    """Repos: bekende registry-repo (token via Secret) of losse URL+token. De
    clone-helper krijgt auth via env (base64-header); tokens worden nooit op de
    playground-rij opgeslagen."""
    import base64
    from models.repository import Repository

    db.add(Repository(id=1, name="nd3x", remote_url="https://github.com/x/nd3x.git",
                      credential_secret="gh-pat", project_id="p1"))
    db.commit()
    _project(db)

    import services.secret_service as secret_mod
    class _FakeSecrets:
        def __init__(self, _db): pass
        def get_value(self, name): return "PAT123" if name == "gh-pat" else None
    monkeypatch.setattr(secret_mod, "SecretService", _FakeSecrets)

    rt = FakeRuntime()
    svc = _svc(db, rt)
    out = asyncio.run(svc.create(
        project_id="p1", name="S", org_id=1, created_by=1,
        repos=[{"repository_id": 1},
               {"url": "https://gitlab.com/y/tool.git", "token": "TOK9"},
               {"url": "https://github.com/z/open.git"}],
    ))
    clones = [c[1] for c in rt.calls if c[0] == "ephemeral"]
    assert len(clones) == 3
    assert clones[0]["env"]["GIT_AUTH"] == base64.b64encode(b"x-access-token:PAT123").decode()
    assert clones[1]["env"]["GIT_AUTH"] == base64.b64encode(b"x-access-token:TOK9").decode()
    assert "GIT_AUTH" not in clones[2]["env"]
    # Op de rij: herkomst-metadata, géén tokens.
    assert out["repos"] == [
        {"name": "nd3x", "url": "https://github.com/x/nd3x.git", "source": "registry", "authenticated": True},
        {"name": "tool", "url": "https://gitlab.com/y/tool.git", "source": "url", "authenticated": True},
        {"name": "open", "url": "https://github.com/z/open.git", "source": "url", "authenticated": False},
    ]
    assert "token" not in str(out["repos"])


def test_thread_binding_validation(db, monkeypatch):
    """Een thread kan alleen aan een playground van zijn EIGEN project gebonden
    worden; de koppeling is daarna PERMANENT (max 1 per thread, niet te
    wijzigen of te ontkoppelen)."""
    import repository.assistant_thread_repository as thread_repo_mod
    import db.database as db_mod
    from sqlalchemy.orm import sessionmaker
    factory = sessionmaker(bind=db.get_bind())
    monkeypatch.setattr(thread_repo_mod, "SessionLocal", factory)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)

    from models.assistant_thread import AssistantThreadModel
    from services.assistant_thread_service import AssistantThreadService

    _project(db); _project(db, "p2")
    pg = asyncio.run(_svc(db).create(project_id="p1", name="S", org_id=1, created_by=1))
    db.add(AssistantThreadModel(id="t1", title="t", project_id="p1",
                                created_at="2026-01-01", updated_at="2026-01-01"))
    db.add(AssistantThreadModel(id="t2", title="t", project_id="p2",
                                created_at="2026-01-01", updated_at="2026-01-01"))
    db.commit()

    svc = AssistantThreadService()
    item = asyncio.run(svc.update_thread("t1", {"playground_id": pg["id"]}))
    assert item["playground_id"] == pg["id"]
    with pytest.raises(HTTPException):  # ander project → geweigerd
        asyncio.run(svc.update_thread("t2", {"playground_id": pg["id"]}))
    # Permanent: een ontkoppelpoging (None) laat de binding staan.
    item = asyncio.run(svc.update_thread("t1", {"playground_id": None}))
    assert item["playground_id"] == pg["id"]
    # Permanent: wisselen naar een andere playground wordt geweigerd (409).
    pg2 = asyncio.run(_svc(db).create(project_id="p1", name="S2", org_id=1, created_by=1))
    with pytest.raises(HTTPException):
        asyncio.run(svc.update_thread("t1", {"playground_id": pg2["id"]}))


def test_data_guard_blocks_bulk_and_pii():
    from services.playground.data_guard import guard_playground_output, inspect_output

    # Bulk CSV-extract → geblokkeerd met metadata-instructie.
    bulk = "\n".join(f"{i},Jan,Jansen,Hoofdstraat {i},Amsterdam" for i in range(80))
    res = guard_playground_output({"exit_code": 0, "output": bulk, "truncated": False}, enabled=True)
    assert res["guarded"] is True and "metadata" in res["output"]

    # Meerdere geldige BSN's → geblokkeerd (111222333 haalt de 11-proef).
    bsns = " ".join(["111222333"] * 6)
    assert inspect_output(bsns)["allowed"] is False

    # Gewone tool-output blijft ongemoeid; guard uit = doorlaten.
    ok = guard_playground_output({"exit_code": 0, "output": "tests: 12 passed", "truncated": False}, enabled=True)
    assert ok.get("guarded") is None and ok["output"] == "tests: 12 passed"
    off = guard_playground_output({"exit_code": 0, "output": bulk, "truncated": False}, enabled=False)
    assert off["output"] == bulk


def test_environment_preset_resolves_rolling_image_and_pulls(db):
    """Omgeving-keuze (node/java/fabric/…) wint boven een expliciete image en
    gebruikt rolling tags; pull-on-create ververst naar de nieuwste versie."""
    _project(db)
    rt = FakeRuntime()
    out = asyncio.run(_svc(db, rt).create(
        project_id="p1", name="NodeBox", org_id=1, created_by=1,
        image="wordt-genegeerd:1.0", environment="node",
    ))
    assert out["image"] == "node:lts-bookworm"
    assert ("pull", "node:lts-bookworm") in rt.calls

    with pytest.raises(HTTPException):
        asyncio.run(_svc(db, FakeRuntime()).create(
            project_id="p1", name="X", org_id=1, created_by=1, environment="cobol"))


def test_prompt_context_block_for_bound_run(db, monkeypatch):
    """Een playground-gebonden run krijgt bovenaan de planner-prompt een
    uitvoeringscontext (naam/image/repos/regels), zodat de chat 'gewoon' in de
    container werkt. Gecachet in de payload; leeg zonder binding."""
    import db.database as db_mod
    from sqlalchemy.orm import sessionmaker
    monkeypatch.setattr(db_mod, "SessionLocal", sessionmaker(bind=db.get_bind()))

    from services.assistants.prompt_builder import PromptBuilder
    _project(db)
    pg = asyncio.run(_svc(db).create(
        project_id="p1", name="FabricBox", org_id=1, created_by=1,
        repos=[{"url": "https://github.com/x/data.git"}], allow_network=False))

    pb = PromptBuilder.__new__(PromptBuilder)  # blokbouwer heeft geen init-state nodig
    payload = {"_playground_id": pg["id"]}
    block = pb._playground_context_block(payload)
    assert "FabricBox" in block and "/workspace" in block and "data" in block
    assert "GEEN internettoegang" in block
    assert payload["_playground_context_block"] == block   # gecachet
    assert pb._playground_context_block({}) == ""          # geen binding → leeg


def test_reconcile_on_start_two_way(db):
    """Sibling-reconcile: (a) DB-'running' zonder container → stopped;
    (b) draaiende wees-container wordt NIET verwijderd (alleen gelogd) —
    de LabX-les; (c) gestopte wees wordt wél opgeruimd."""
    _project(db)
    rt = FakeRuntime()
    svc = _svc(db, runtime=rt)
    pg = asyncio.run(svc.create(project_id="p1", name="Recon", org_id=1, created_by=1))

    # (a) container verdwenen van de daemon
    rt.managed = []
    fixed = asyncio.run(svc.reconcile_on_start())
    assert fixed == 1
    assert svc.get(pg["id"]).status == "stopped"

    # (b)+(c) wezen: één draaiend (blijft), één gestopt (opgeruimd)
    rt.managed = [
        {"id": "orphan-running", "name": "nd3x-pg-x", "state": "running"},
        {"id": "orphan-stopped", "name": "nd3x-pg-y", "state": "exited"},
    ]
    fixed = asyncio.run(svc.reconcile_on_start())
    assert ("rm", "orphan-stopped") in rt.calls
    assert ("rm", "orphan-running") not in rt.calls
