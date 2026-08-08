"""Org-administration API end-to-end over HTTP (TestClient): full CRUD for
orgs, members, invites, teams and projects (members + skill/tool grants),
including the permission and lockout guards. This is the "enterprise-ready"
contract of the Organisatie admin GUI."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from db.database import Base, get_db
from authentication.dependencies import require_org
from models.authenticate import User
from models.tenancy import Organization, OrgMembership
from routers.tenancy_router import router as orgs_router
from services.tenancy_service import OrgContext


@pytest.fixture()
def env():
    """App + client + db, with an owner, an admin and a plain member seeded.
    `env.login(user_id)` switches the authenticated caller."""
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
              "prompt_log"):
        __import__(f"models.{m}")
    Base.metadata.create_all(eng)
    factory = sessionmaker(bind=eng)
    db = factory()

    org = Organization(name="Acme", slug="acme")
    db.add(org); db.commit()
    users = {}
    for email, org_role in (("owner@acme.io", "owner"), ("admin@acme.io", "admin"),
                            ("member@acme.io", "member")):
        u = User(email=email, password_hash="x", roles=["User"])
        db.add(u); db.commit(); db.refresh(u)
        db.add(OrgMembership(org_id=org.id, user_id=u.id, role=org_role))
        db.commit()
        users[org_role] = u

    app = FastAPI()
    app.include_router(orgs_router)

    state = {"current": users["owner"].id}

    def fake_db():
        yield db

    def fake_ctx():
        uid = state["current"]
        m = db.query(OrgMembership).filter(OrgMembership.user_id == uid).first()
        u = db.get(User, uid)
        return OrgContext(user_id=uid, email=u.email, roles=u.roles or [],
                          org_id=m.org_id, org_role=m.role)

    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[require_org] = fake_ctx

    client = TestClient(app)

    class Env:
        pass
    env = Env()
    env.client, env.db, env.org, env.users = client, db, org, users
    env.login = lambda role: state.__setitem__("current", users[role].id)
    yield env
    db.close()


# ── organization ──────────────────────────────────────────────────────────────

def test_org_rename_and_owner_only(env):
    r = env.client.patch("/orgs", json={"name": "Acme B.V."})
    assert r.status_code == 200 and r.json()["name"] == "Acme B.V."
    assert env.client.patch("/orgs", json={"name": " "}).status_code == 400
    env.login("admin")
    assert env.client.patch("/orgs", json={"name": "X"}).status_code == 403


def test_org_deactivate_guards(env):
    # Owner's only org → refused (lockout guard).
    assert env.client.delete("/orgs").status_code == 400
    # Give the owner a second org → deactivation allowed.
    org2 = Organization(name="Second", slug="second")
    env.db.add(org2); env.db.commit()
    env.db.add(OrgMembership(org_id=org2.id, user_id=env.users["owner"].id, role="owner"))
    env.db.commit()
    r = env.client.delete("/orgs")
    assert r.status_code == 200 and r.json()["deactivated"] is True
    env.db.expire_all()
    assert env.db.get(Organization, env.org.id).is_active is False


def test_org_create_sets_owner(env):
    r = env.client.post("/orgs", json={"name": "New", "slug": "new"})
    assert r.status_code == 200
    assert env.client.post("/orgs", json={"name": "Dup", "slug": "new"}).status_code == 409


# ── members & invites ─────────────────────────────────────────────────────────

def test_member_crud_and_last_owner_guards(env):
    # Listing shows the three seeded members.
    emails = {m["email"] for m in env.client.get("/orgs/members").json()}
    assert emails == {"owner@acme.io", "admin@acme.io", "member@acme.io"}

    # Plain members get 403 on admin actions.
    env.login("member")
    assert env.client.post("/orgs/members", json={"email": "x@y.z"}).status_code == 403
    env.login("owner")

    # Role change + invalid role.
    uid = env.users["member"].id
    assert env.client.patch(f"/orgs/members/{uid}", json={"role": "admin"}).status_code == 200
    assert env.client.patch(f"/orgs/members/{uid}", json={"role": "boss"}).status_code == 400

    # Last-owner guards.
    owner_id = env.users["owner"].id
    assert env.client.patch(f"/orgs/members/{owner_id}", json={"role": "member"}).status_code == 400
    assert env.client.delete(f"/orgs/members/{owner_id}").status_code == 400

    # Removal works for non-owners.
    assert env.client.delete(f"/orgs/members/{uid}").status_code == 200


def test_invite_lifecycle(env):
    # Unknown email → invite; visible in the pending list; revocable.
    r = env.client.post("/orgs/members", json={"email": "new@acme.io", "role": "member"})
    assert r.status_code == 200 and r.json()["invited"] is True
    invites = env.client.get("/orgs/invites").json()
    assert [i["email"] for i in invites] == ["new@acme.io"]
    inv_id = invites[0]["id"]
    assert env.client.delete(f"/orgs/invites/{inv_id}").status_code == 200
    assert env.client.get("/orgs/invites").json() == []
    assert env.client.delete(f"/orgs/invites/{inv_id}").status_code == 404


# ── teams ─────────────────────────────────────────────────────────────────────

def test_team_full_crud(env):
    t = env.client.post("/orgs/teams", json={"name": "Data", "description": "d"}).json()
    assert env.client.post("/orgs/teams", json={"name": "Data"}).status_code == 409

    # Update: rename + description; duplicate name refused.
    env.client.post("/orgs/teams", json={"name": "Ops"})
    r = env.client.patch(f"/orgs/teams/{t['id']}", json={"name": "Data & AI", "description": "nieuw"})
    assert r.status_code == 200 and r.json()["name"] == "Data & AI"
    assert env.client.patch(f"/orgs/teams/{t['id']}", json={"name": "Ops"}).status_code == 409

    # Members: must be org member; duplicates refused.
    uid = env.users["member"].id
    assert env.client.post(f"/orgs/teams/{t['id']}/members", json={"user_id": uid}).status_code == 200
    assert env.client.post(f"/orgs/teams/{t['id']}/members", json={"user_id": uid}).status_code == 409
    assert env.client.post(f"/orgs/teams/{t['id']}/members", json={"user_id": 999}).status_code == 400

    # Delete removes team + memberships.
    assert env.client.delete(f"/orgs/teams/{t['id']}").status_code == 200
    assert all(x["name"] != "Data & AI" for x in env.client.get("/orgs/teams").json())
    assert env.client.delete(f"/orgs/teams/{t['id']}").status_code == 404


# ── projects ──────────────────────────────────────────────────────────────────

def test_project_crud_members_and_grants(env):
    from models.skill import Skill
    from models.tool import Tool
    from models.mcp_server import MCPServer
    from datetime import datetime as _dt

    p = env.client.post("/orgs/projects", json={"name": "Alpha"}).json()
    listed = env.client.get("/orgs/projects").json()
    row = next(x for x in listed if x["id"] == p["id"])
    assert row["member_count"] == 1 and row["is_member"] is True  # creator = lead

    # Members.
    uid = env.users["member"].id
    assert env.client.post(f"/orgs/projects/{p['id']}/members", json={"user_id": uid}).status_code == 200
    access = env.client.get(f"/orgs/projects/{p['id']}/access").json()
    assert {m["user_id"] for m in access["members"]} == {env.users["owner"].id, uid}
    assert env.client.delete(f"/orgs/projects/{p['id']}/members/{uid}").status_code == 200

    # Grants: skills + tools round-trip.
    now = _dt.utcnow()
    srv = MCPServer(name="m", slug="m", org_id=env.org.id, created_at=now, updated_at=now)
    env.db.add(srv); env.db.commit()
    s = Skill(name="s1", org_id=env.org.id)
    tl = Tool(name="t1", remote_name="t1", description="", argument={}, type="mcp",
              tool_instructions="", org_id=env.org.id, mcp_server_id=srv.id,
              created_at=now, updated_at=now)
    env.db.add_all([s, tl]); env.db.commit()
    r = env.client.put(f"/orgs/projects/{p['id']}/grants",
                       json={"skill_ids": [s.id], "tool_ids": [tl.id]})
    assert r.status_code == 200
    access = env.client.get(f"/orgs/projects/{p['id']}/access").json()
    assert access["skill_ids"] == [s.id] and access["tool_ids"] == [tl.id]
    # Clearing grants works too (empty lists = unrestricted again).
    env.client.put(f"/orgs/projects/{p['id']}/grants", json={"skill_ids": [], "tool_ids": []})
    access = env.client.get(f"/orgs/projects/{p['id']}/access").json()
    assert access["skill_ids"] == [] and access["tool_ids"] == []

    # Org-scope: another org's project is invisible (404).
    assert env.client.get("/orgs/projects/does-not-exist/access").status_code == 404


# ── teams v1: project assignment, visibility & recipients ─────────────────────

def test_project_team_assignment_and_effective_membership(env):
    """Assigning a team makes its members effective project members (live)."""
    from services.tenancy_service import effective_project_member_ids, is_effective_member

    p = env.client.post("/orgs/projects", json={"name": "Beta"}).json()
    t = env.client.post("/orgs/teams", json={"name": "Data"}).json()
    uid = env.users["member"].id
    env.client.post(f"/orgs/teams/{t['id']}/members", json={"user_id": uid})

    # Assign the team; member gains access without being a direct member.
    assert env.client.post(f"/orgs/projects/{p['id']}/teams",
                           json={"team_id": t["id"]}).status_code == 200
    assert env.client.post(f"/orgs/projects/{p['id']}/teams",
                           json={"team_id": t["id"]}).status_code == 409  # dubbel
    assert env.client.post(f"/orgs/projects/{p['id']}/teams",
                           json={"team_id": 999}).status_code == 404

    eff = effective_project_member_ids(env.db, p["id"])
    assert uid in eff and env.users["owner"].id in eff  # teamlid ∪ direct lid (lead)
    access = env.client.get(f"/orgs/projects/{p['id']}/access").json()
    assert access["teams"] == [{"team_id": t["id"], "role": "member"}]

    # Leaving the team instantly loses access (live resolution, no copies).
    env.client.delete(f"/orgs/teams/{t['id']}/members/{uid}")
    assert not is_effective_member(env.db, p["id"], uid)

    # Unassigning the team works and is idempotent-guarded.
    assert env.client.delete(f"/orgs/projects/{p['id']}/teams/{t['id']}").status_code == 200
    assert env.client.delete(f"/orgs/projects/{p['id']}/teams/{t['id']}").status_code == 404


def test_restricted_project_visibility_in_listing(env):
    """visibility=restricted hides a project from non-members; effective members
    (incl. via team) and org admins keep seeing it."""
    from models.assistant_thread import AssistantProjectModel

    p = env.client.post("/orgs/projects", json={"name": "Geheim"}).json()
    env.db.query(AssistantProjectModel).filter_by(id=p["id"]).update({"visibility": "restricted"})
    env.db.commit()

    # Owner created it (lead) → sees it; admin is org-admin → sees it.
    assert any(x["id"] == p["id"] for x in env.client.get("/orgs/projects").json())
    env.login("admin")
    row = next(x for x in env.client.get("/orgs/projects").json() if x["id"] == p["id"])
    assert row["visibility"] == "restricted" and row["is_member"] is False
    # Plain member: invisible…
    env.login("member")
    assert all(x["id"] != p["id"] for x in env.client.get("/orgs/projects").json())
    # …until their team is assigned.
    env.login("owner")
    t = env.client.post("/orgs/teams", json={"name": "Sales"}).json()
    env.client.post(f"/orgs/teams/{t['id']}/members", json={"user_id": env.users["member"].id})
    env.client.post(f"/orgs/projects/{p['id']}/teams", json={"team_id": t["id"]})
    env.login("member")
    assert any(x["id"] == p["id"] for x in env.client.get("/orgs/projects").json())


def test_team_notification_recipient_resolution(env):
    """§8c: 'team:<naam|id>' resolves to active member emails; unknown team → []."""
    from services.tenancy_service import team_member_emails

    t = env.client.post("/orgs/teams", json={"name": "Support"}).json()
    env.client.post(f"/orgs/teams/{t['id']}/members", json={"user_id": env.users["member"].id})
    env.client.post(f"/orgs/teams/{t['id']}/members", json={"user_id": env.users["admin"].id})

    assert team_member_emails(env.db, "Support") == ["admin@acme.io", "member@acme.io"]
    assert team_member_emails(env.db, str(t["id"])) == ["admin@acme.io", "member@acme.io"]
    assert team_member_emails(env.db, "Bestaat Niet") == []


def test_project_models_routing_roundtrip(env):
    """AI-modellen per project: org bepaalt het aanbod, het project zet subset
    aan; geen rijen = erven (None). Lege PUT wist en erft weer."""
    from datetime import datetime as _dt
    from models.provider import Provider, ProviderModel
    from services.tenancy_service import project_enabled_model_ids

    now = _dt.utcnow()
    prov = Provider(name="p", provider_type="openai", org_id=env.org.id,
                    created_at=now, updated_at=now)
    env.db.add(prov); env.db.commit()
    m1 = ProviderModel(provider_id=prov.id, model_id="gpt-5.5", capability="chat",
                       enabled=True, created_at=now, updated_at=now)
    m2 = ProviderModel(provider_id=prov.id, model_id="qwen3:14b", capability="chat",
                       enabled=True, created_at=now, updated_at=now)
    env.db.add_all([m1, m2]); env.db.commit()

    p = env.client.post("/orgs/projects", json={"name": "Routing"}).json()
    # Geen rijen → erven.
    assert project_enabled_model_ids(env.db, p["id"]) is None
    assert env.client.get(f"/orgs/projects/{p['id']}/models").json() == {"provider_model_ids": []}

    r = env.client.put(f"/orgs/projects/{p['id']}/models",
                       json={"provider_model_ids": [m1.id]})
    assert r.status_code == 200 and r.json()["provider_model_ids"] == [m1.id]
    assert project_enabled_model_ids(env.db, p["id"]) == {"gpt-5.5"}

    # Lege lijst wist → weer erven; non-admin krijgt 403.
    env.client.put(f"/orgs/projects/{p['id']}/models", json={"provider_model_ids": []})
    assert project_enabled_model_ids(env.db, p["id"]) is None
    env.login("member")
    assert env.client.put(f"/orgs/projects/{p['id']}/models",
                          json={"provider_model_ids": [m1.id]}).status_code == 403


def test_project_routing_override_wins_and_member_can_set(env):
    """Project-routing: een slot-override van het project wint van de org-
    toewijzing in resolve_slot; effectieve projectleden mogen 'm zetten zonder
    admin; null verwijdert de override (erft weer)."""
    from datetime import datetime as _dt
    from models.provider import CapabilityAssignment, Provider, ProviderModel
    from services.providers.registry_service import ProviderRegistryService
    from services.providers.routing_context import routing_project_id, set_routing_project

    now = _dt.utcnow()
    prov = Provider(name="p", provider_type="openai", enabled=True, org_id=env.org.id,
                    created_at=now, updated_at=now)
    env.db.add(prov); env.db.commit()
    org_model = ProviderModel(provider_id=prov.id, model_id="gpt-5.5", capability="chat",
                              enabled=True, created_at=now, updated_at=now)
    proj_model = ProviderModel(provider_id=prov.id, model_id="qwen3:14b", capability="chat",
                               enabled=True, created_at=now, updated_at=now)
    env.db.add_all([org_model, proj_model]); env.db.commit()
    env.db.add(CapabilityAssignment(slot="chat.planner", provider_model_id=org_model.id,
                                    org_id=env.org.id)); env.db.commit()

    p = env.client.post("/orgs/projects", json={"name": "Route"}).json()
    uid = env.users["member"].id
    env.client.post(f"/orgs/projects/{p['id']}/members", json={"user_id": uid})

    reg = ProviderRegistryService(env.db)
    # Zonder context/override: org-routing.
    set_routing_project(None)
    assert reg.resolve_slot("chat.planner").model_id == "gpt-5.5"

    # Projectlid (géén admin) zet de override.
    env.login("member")
    r = env.client.put(f"/orgs/projects/{p['id']}/routing",
                       json={"slots": {"chat.planner": proj_model.id}})
    assert r.status_code == 200 and r.json()["slots"]["chat.planner"] == proj_model.id
    # Niet-lid zonder admin wordt geweigerd.
    env.client.delete(f"/orgs/projects/{p['id']}/members/{uid}")  # member is geen admin → 403
    env.login("owner"); env.client.delete(f"/orgs/projects/{p['id']}/members/{uid}")
    env.login("member")
    assert env.client.put(f"/orgs/projects/{p['id']}/routing",
                          json={"slots": {"chat.planner": proj_model.id}}).status_code == 403
    env.login("owner")

    # Mét projectcontext geldt ALLEEN de projectkeuze — er is geen standaard:
    # een ander project zonder eigen keuze heeft het slot niet ingesteld.
    set_routing_project(p["id"])
    assert reg.resolve_slot("chat.planner").model_id == "qwen3:14b"
    set_routing_project("ander-project")
    assert reg.resolve_slot("chat.planner") is None

    # null verwijdert de projectkeuze → het slot staat uit voor dit project.
    env.client.put(f"/orgs/projects/{p['id']}/routing", json={"slots": {"chat.planner": None}})
    set_routing_project(p["id"])
    assert reg.resolve_slot("chat.planner") is None
    # Zonder projectcontext (achtergrond/boot) blijft de org-toewijzing werken.
    set_routing_project(None)
    assert routing_project_id() is None
    assert reg.resolve_slot("chat.planner").model_id == "gpt-5.5"


def test_project_models_subset_drives_routing(env):
    """De projectselectie van modellen zet DOOR in de routing: een override
    buiten de subset wordt geweigerd, en het inperken van de subset ruimt
    bestaande overrides op (dat slot erft weer de organisatie)."""
    from datetime import datetime as _dt
    from models.provider import Provider, ProviderModel
    from models.tenancy import ProjectRouting

    now = _dt.utcnow()
    prov = Provider(name="p2", provider_type="openai", enabled=True, org_id=env.org.id,
                    created_at=now, updated_at=now)
    env.db.add(prov); env.db.commit()
    m_a = ProviderModel(provider_id=prov.id, model_id="model-a", capability="chat",
                        enabled=True, created_at=now, updated_at=now)
    m_b = ProviderModel(provider_id=prov.id, model_id="model-b", capability="chat",
                        enabled=True, created_at=now, updated_at=now)
    env.db.add_all([m_a, m_b]); env.db.commit()

    p = env.client.post("/orgs/projects", json={"name": "Subset"}).json()

    # Subset = alleen model-a → override op model-b wordt geweigerd.
    r = env.client.put(f"/orgs/projects/{p['id']}/models",
                       json={"provider_model_ids": [m_a.id]})
    assert r.status_code == 200
    r = env.client.put(f"/orgs/projects/{p['id']}/routing",
                       json={"slots": {"chat.planner": m_b.id}})
    assert r.status_code == 400
    r = env.client.put(f"/orgs/projects/{p['id']}/routing",
                       json={"slots": {"chat.planner": m_a.id}})
    assert r.status_code == 200

    # Subset wisselt naar alleen model-b → de override op model-a wordt
    # opgeruimd en teruggemeld; het slot erft daarna weer de organisatie.
    r = env.client.put(f"/orgs/projects/{p['id']}/models",
                       json={"provider_model_ids": [m_b.id]})
    assert r.status_code == 200
    assert r.json()["reset_routing_slots"] == ["chat.planner"]
    assert env.client.get(f"/orgs/projects/{p['id']}/routing").json()["slots"] == {}
    assert env.db.query(ProjectRouting).filter_by(project_id=p["id"]).count() == 0

    # Lege subset = alles wissen → het project erft weer de volledige org-set
    # en elke org-model-override mag weer.
    assert env.client.put(f"/orgs/projects/{p['id']}/models",
                          json={"provider_model_ids": []}).status_code == 200
    assert env.client.put(f"/orgs/projects/{p['id']}/routing",
                          json={"slots": {"chat.planner": m_a.id}}).status_code == 200


def test_org_default_outside_project_subset_is_not_used(env):
    """Er is GEEN standaard: binnen projectcontext telt voor chat-slots alleen
    de eigen projectkeuze — de org-toewijzing wordt nooit gebruikt, ongeacht
    de modelselectie. Buiten projectcontext (achtergrond/boot) blijft de
    org-toewijzing functioneren."""
    from datetime import datetime as _dt
    from models.provider import CapabilityAssignment, Provider, ProviderModel
    from services.providers.registry_service import ProviderRegistryService
    from services.providers.routing_context import set_routing_project

    now = _dt.utcnow()
    prov = Provider(name="p3", provider_type="openai", enabled=True, org_id=env.org.id,
                    created_at=now, updated_at=now)
    env.db.add(prov); env.db.commit()
    m_def = ProviderModel(provider_id=prov.id, model_id="default-model", capability="chat",
                          enabled=True, created_at=now, updated_at=now)
    m_alt = ProviderModel(provider_id=prov.id, model_id="alt-model", capability="chat",
                          enabled=True, created_at=now, updated_at=now)
    env.db.add_all([m_def, m_alt]); env.db.commit()
    env.db.add(CapabilityAssignment(slot="chat.hardrule", provider_model_id=m_def.id,
                                    org_id=env.org.id)); env.db.commit()

    p = env.client.post("/orgs/projects", json={"name": "HardRule"}).json()
    reg = ProviderRegistryService(env.db)

    # In projectcontext bestaat er geen standaard: zonder eigen projectkeuze
    # is het slot niet ingesteld — óók zonder modelselectie.
    set_routing_project(p["id"])
    assert reg.resolve_slot("chat.hardrule") is None
    env.client.put(f"/orgs/projects/{p['id']}/models",
                   json={"provider_model_ids": [m_alt.id]})
    assert reg.resolve_slot("chat.hardrule") is None

    # Eigen projectkeuze (binnen de selectie) werkt wél.
    env.client.put(f"/orgs/projects/{p['id']}/routing",
                   json={"slots": {"chat.hardrule": m_alt.id}})
    assert reg.resolve_slot("chat.hardrule").model_id == "alt-model"

    # Buiten projectcontext blijft de org-toewijzing gewoon werken.
    set_routing_project(None)
    assert reg.resolve_slot("chat.hardrule").model_id == "default-model"


def test_mcp_selection_tools_follow_server_and_foreign_skills_excluded(env):
    """MCP-laag: tools volgen hun server — projecteigen server ⇒ tools alleen
    daar; org-server ⇒ tools alleen als de server (bij een selectie) in het
    project is aangezet (geen selectie = alles, default-open). Projecteigen
    skills van andere projecten zijn overal elders uitgesloten."""
    from datetime import datetime as _dt
    from models.mcp_server import MCPServer
    from models.skill import Skill
    from models.tool import Tool
    from repository.tool_repository import ToolRepository
    from services.tenancy_service import (
        project_foreign_skill_names, project_mcp_server_selection,
    )

    now = _dt.utcnow()
    p1 = env.client.post("/orgs/projects", json={"name": "Mcp1"}).json()
    p2 = env.client.post("/orgs/projects", json={"name": "Mcp2"}).json()

    def mk_server(name, project_id=None):
        s = MCPServer(name=name, slug=name, server_type="http", base_url="http://x",
                      is_enabled=True, project_id=project_id,
                      created_at=now, updated_at=now)
        env.db.add(s); env.db.commit(); env.db.refresh(s)
        return s

    def mk_tool(server, name):
        t = Tool(mcp_server_id=server.id, project_id=server.project_id,
                 remote_name=name, name=name, description="d", argument={},
                 type="mcp", tool_instructions="", created_at=now, updated_at=now)
        env.db.add(t); env.db.commit(); env.db.refresh(t)
        return t

    s_org_a = mk_server("org-a")
    s_org_b = mk_server("org-b")
    s_own = mk_server("own-p1", project_id=p1["id"])
    t_a = mk_tool(s_org_a, "tool-a")
    t_b = mk_tool(s_org_b, "tool-b")
    t_own = mk_tool(s_own, "tool-own")

    repo = ToolRepository(env.db)
    # Geen selectie: alle org-tools + de eigen projecttools.
    names = {t.name for t in repo.get_all(project_id=p1["id"])}
    assert {"tool-a", "tool-b", "tool-own"} <= names
    # Ander project ziet de projecteigen tool NIET.
    assert "tool-own" not in {t.name for t in repo.get_all(project_id=p2["id"])}

    # Selectie: alleen org-a aangezet → tool-b verdwijnt, eigen tool blijft.
    r = env.client.put(f"/orgs/projects/{p1['id']}/mcp-servers",
                       json={"mcp_server_ids": [s_org_a.id]})
    assert r.status_code == 200 and r.json()["mcp_server_ids"] == [s_org_a.id]
    assert project_mcp_server_selection(env.db, p1["id"]) == {s_org_a.id}
    names = {t.name for t in repo.get_all(project_id=p1["id"])}
    assert "tool-a" in names and "tool-own" in names and "tool-b" not in names

    # Lege selectie = default-open terug.
    env.client.put(f"/orgs/projects/{p1['id']}/mcp-servers", json={"mcp_server_ids": []})
    assert project_mcp_server_selection(env.db, p1["id"]) is None

    # Alleen admins zetten de selectie.
    env.login("member")
    assert env.client.put(f"/orgs/projects/{p1['id']}/mcp-servers",
                          json={"mcp_server_ids": [s_org_a.id]}).status_code == 403
    env.login("owner")

    # Projecteigen skills van ANDERE projecten zijn uitgesloten.
    env.db.add_all([
        Skill(name="org-skill", description="", instructions=""),
        Skill(name="p1-skill", description="", instructions="", project_id=p1["id"]),
        Skill(name="p2-skill", description="", instructions="", project_id=p2["id"]),
    ]); env.db.commit()
    assert project_foreign_skill_names(env.db, p1["id"]) == ["p2-skill"]
    assert set(project_foreign_skill_names(env.db, None)) == {"p1-skill", "p2-skill"}
