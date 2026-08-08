"""Organization administration API (multi-tenancy phase 5).

Everything acts within the caller's org context (require_org). Org-admin rights
= org_role in {owner, admin}. The org switcher re-issues the JWT with the new
org claim after a membership check.
"""
from __future__ import annotations

import secrets as _secrets
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from authentication.dependencies import require_org
from db.database import get_db
from models.authenticate import User
from models.tenancy import (
    ORG_ROLES, Organization, OrgInvite, OrgMembership, ProjectMember,
    ProjectSkill, ProjectTeam, ProjectTool, Team, TeamMembership,
)

router = APIRouter(prefix="/orgs", tags=["organizations"])


def _require_org_admin(ctx) -> None:
    if ctx.org_role not in ("owner", "admin"):
        raise HTTPException(status_code=403, detail="Org admin only")


def _member_dict(db: Session, m: OrgMembership) -> dict:
    u = db.get(User, m.user_id)
    return {"user_id": m.user_id, "email": getattr(u, "email", "?"),
            "role": m.role, "is_active": bool(getattr(u, "is_active", True))}


# ── me / switch ───────────────────────────────────────────────────────────────

@router.get("/me")
def my_orgs(ctx=Depends(require_org), db: Session = Depends(get_db)):
    """Current org + every org the caller can switch to (drives the switcher)."""
    rows = (
        db.query(OrgMembership, Organization)
        .join(Organization, Organization.id == OrgMembership.org_id)
        .filter(OrgMembership.user_id == ctx.user_id, Organization.is_active.is_(True))
        .order_by(Organization.id)
        .all()
    )
    from models.assistant_thread import AssistantProjectModel
    personal = (
        db.query(AssistantProjectModel)
        .join(ProjectMember, ProjectMember.project_id == AssistantProjectModel.id)
        .filter(AssistantProjectModel.org_id == ctx.org_id,
                AssistantProjectModel.domain == "personal",
                ProjectMember.user_id == ctx.user_id)
        .first()
    )
    # Upgraders: draait de actieve org nog op de bootstrap-default (naam én
    # slug onaangeraakt), dan is de organisatie-setup nooit gedaan — de FE
    # toont admins/owners dan de organisatie-stap van de wizard opnieuw.
    active = db.get(Organization, ctx.org_id)
    org_setup_required = bool(
        active is not None
        and active.slug == "default"
        and active.name == "Default Organization"
    )
    return {
        "active_org_id": ctx.org_id,
        "org_role": ctx.org_role,
        "personal_project_id": personal.id if personal else None,
        "org_setup_required": org_setup_required,
        "orgs": [{"id": o.id, "name": o.name, "slug": o.slug, "role": m.role} for m, o in rows],
    }


class SwitchIn(BaseModel):
    org_id: int


@router.post("/switch")
def switch_org(body: SwitchIn, ctx=Depends(require_org), db: Session = Depends(get_db)):
    """Re-issue the access token for another org the caller belongs to."""
    m = (db.query(OrgMembership)
         .filter(OrgMembership.user_id == ctx.user_id, OrgMembership.org_id == body.org_id)
         .first())
    if not m:
        raise HTTPException(status_code=403, detail="Not a member of that organization")
    from services.auth_service import make_access_token
    token = make_access_token(ctx.user_id, ctx.email, ctx.roles, org_id=body.org_id)
    return {"access_token": token, "token_type": "bearer", "org_id": body.org_id}


# ── org + members ─────────────────────────────────────────────────────────────

class OrgCreate(BaseModel):
    name: str
    slug: str


@router.post("")
def create_org(body: OrgCreate, ctx=Depends(require_org), db: Session = Depends(get_db)):
    """Create a new organization; the creator becomes its owner."""
    slug = body.slug.strip().lower()
    if db.query(Organization).filter(Organization.slug == slug).first():
        raise HTTPException(status_code=409, detail="Slug already in use")
    org = Organization(name=body.name.strip(), slug=slug)
    db.add(org); db.commit(); db.refresh(org)
    db.add(OrgMembership(org_id=org.id, user_id=ctx.user_id, role="owner")); db.commit()
    return {"id": org.id, "name": org.name, "slug": org.slug}


class OrgUpdate(BaseModel):
    name: Optional[str] = None


@router.patch("")
def update_org(body: OrgUpdate, ctx=Depends(require_org), db: Session = Depends(get_db)):
    """Rename the active organization (owner only)."""
    if ctx.org_role != "owner":
        raise HTTPException(status_code=403, detail="Org owner only")
    org = db.get(Organization, ctx.org_id)
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    if body.name is not None:
        name = body.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="Name is required")
        org.name = name
        if org.slug == "default":
            # Eerste echte naamkeuze (upgrader-setup): slug volgt de naam zodat
            # org_setup_required oplost; alleen zolang de bootstrap-slug er staat.
            import re as _re
            slug = _re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")[:80] or "org"
            taken = db.query(Organization).filter(
                Organization.slug == slug, Organization.id != org.id).count()
            if not taken:
                org.slug = slug
    db.commit()
    return {"id": org.id, "name": org.name, "slug": org.slug}


@router.delete("")
def deactivate_org(ctx=Depends(require_org), db: Session = Depends(get_db)):
    """Deactivate (soft-delete) the active organization — owner only. Content is
    kept; the org disappears from switchers and can be reactivated server-side.
    Refused when it is the caller's ONLY org (lockout guard)."""
    if ctx.org_role != "owner":
        raise HTTPException(status_code=403, detail="Org owner only")
    other_orgs = (
        db.query(OrgMembership)
        .join(Organization, Organization.id == OrgMembership.org_id)
        .filter(OrgMembership.user_id == ctx.user_id,
                OrgMembership.org_id != ctx.org_id,
                Organization.is_active.is_(True))
        .count()
    )
    if other_orgs == 0:
        raise HTTPException(status_code=400, detail="Cannot deactivate your only organization")
    org = db.get(Organization, ctx.org_id)
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    org.is_active = False
    db.commit()
    return {"deactivated": True, "id": org.id}


@router.get("/members")
def list_members(ctx=Depends(require_org), db: Session = Depends(get_db)):
    ms = db.query(OrgMembership).filter(OrgMembership.org_id == ctx.org_id).order_by(OrgMembership.id).all()
    return [_member_dict(db, m) for m in ms]


class MemberIn(BaseModel):
    email: str
    role: str = "member"


@router.post("/members")
def add_member(body: MemberIn, ctx=Depends(require_org), db: Session = Depends(get_db)):
    """Add an EXISTING user to this org by email; unknown emails get an invite."""
    _require_org_admin(ctx)
    if body.role not in ORG_ROLES:
        raise HTTPException(status_code=400, detail=f"Role must be one of {ORG_ROLES}")
    u = db.query(User).filter(User.email == body.email.strip().lower()).first()
    if not u:
        inv = OrgInvite(org_id=ctx.org_id, email=body.email.strip().lower(),
                        role=body.role, token=_secrets.token_urlsafe(24))
        db.add(inv); db.commit()
        return {"invited": True, "email": inv.email, "token": inv.token}
    if db.query(OrgMembership).filter(OrgMembership.org_id == ctx.org_id,
                                      OrgMembership.user_id == u.id).first():
        raise HTTPException(status_code=409, detail="Already a member")
    db.add(OrgMembership(org_id=ctx.org_id, user_id=u.id, role=body.role)); db.commit()
    return {"invited": False, "user_id": u.id, "email": u.email, "role": body.role}


class RoleIn(BaseModel):
    role: str


@router.patch("/members/{user_id}")
def set_member_role(user_id: int, body: RoleIn, ctx=Depends(require_org), db: Session = Depends(get_db)):
    _require_org_admin(ctx)
    if body.role not in ORG_ROLES:
        raise HTTPException(status_code=400, detail=f"Role must be one of {ORG_ROLES}")
    m = db.query(OrgMembership).filter(OrgMembership.org_id == ctx.org_id,
                                       OrgMembership.user_id == user_id).first()
    if not m:
        raise HTTPException(status_code=404, detail="Not a member")
    # Never demote the last owner (lockout guard).
    if m.role == "owner" and body.role != "owner":
        owners = db.query(OrgMembership).filter(OrgMembership.org_id == ctx.org_id,
                                                OrgMembership.role == "owner").count()
        if owners <= 1:
            raise HTTPException(status_code=400, detail="Cannot demote the last owner")
    m.role = body.role
    db.commit()
    return _member_dict(db, m)


@router.delete("/members/{user_id}")
def remove_member(user_id: int, ctx=Depends(require_org), db: Session = Depends(get_db)):
    _require_org_admin(ctx)
    m = db.query(OrgMembership).filter(OrgMembership.org_id == ctx.org_id,
                                       OrgMembership.user_id == user_id).first()
    if not m:
        raise HTTPException(status_code=404, detail="Not a member")
    if m.role == "owner":
        owners = db.query(OrgMembership).filter(OrgMembership.org_id == ctx.org_id,
                                                OrgMembership.role == "owner").count()
        if owners <= 1:
            raise HTTPException(status_code=400, detail="Cannot remove the last owner")
    db.delete(m); db.commit()
    return {"removed": True}


# ── invites ───────────────────────────────────────────────────────────────────

@router.get("/invites")
def list_invites(ctx=Depends(require_org), db: Session = Depends(get_db)):
    """Pending (not yet accepted) invites for this org — admin overview."""
    _require_org_admin(ctx)
    rows = (
        db.query(OrgInvite)
        .filter(OrgInvite.org_id == ctx.org_id, OrgInvite.accepted_at.is_(None))
        .order_by(OrgInvite.created_at.desc())
        .all()
    )
    return [{
        "id": i.id, "email": i.email, "role": i.role,
        "created_at": i.created_at.isoformat() if i.created_at else None,
        "expires_at": i.expires_at.isoformat() if i.expires_at else None,
    } for i in rows]


@router.delete("/invites/{invite_id}")
def revoke_invite(invite_id: int, ctx=Depends(require_org), db: Session = Depends(get_db)):
    _require_org_admin(ctx)
    inv = db.query(OrgInvite).filter(OrgInvite.id == invite_id,
                                     OrgInvite.org_id == ctx.org_id).first()
    if not inv:
        raise HTTPException(status_code=404, detail="Invite not found")
    if inv.accepted_at is not None:
        raise HTTPException(status_code=409, detail="Invite already accepted")
    db.delete(inv); db.commit()
    return {"revoked": True}


# ── teams ─────────────────────────────────────────────────────────────────────

class TeamIn(BaseModel):
    name: str
    description: Optional[str] = None


@router.get("/teams")
def list_teams(ctx=Depends(require_org), db: Session = Depends(get_db)):
    teams = db.query(Team).filter(Team.org_id == ctx.org_id).order_by(Team.name).all()
    out = []
    for t in teams:
        ms = db.query(TeamMembership).filter(TeamMembership.team_id == t.id).all()
        out.append({"id": t.id, "name": t.name, "description": t.description,
                    "members": [{"user_id": m.user_id, "role": m.role} for m in ms]})
    return out


@router.post("/teams")
def create_team(body: TeamIn, ctx=Depends(require_org), db: Session = Depends(get_db)):
    _require_org_admin(ctx)
    if db.query(Team).filter(Team.org_id == ctx.org_id, Team.name == body.name.strip()).first():
        raise HTTPException(status_code=409, detail="Team name already exists")
    t = Team(org_id=ctx.org_id, name=body.name.strip(), description=body.description)
    db.add(t); db.commit(); db.refresh(t)
    return {"id": t.id, "name": t.name}


class TeamUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None


@router.patch("/teams/{team_id}")
def update_team(team_id: int, body: TeamUpdate, ctx=Depends(require_org), db: Session = Depends(get_db)):
    _require_org_admin(ctx)
    t = db.query(Team).filter(Team.id == team_id, Team.org_id == ctx.org_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Team not found")
    if body.name is not None:
        name = body.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="Name is required")
        clash = db.query(Team).filter(Team.org_id == ctx.org_id, Team.name == name,
                                      Team.id != team_id).first()
        if clash:
            raise HTTPException(status_code=409, detail="Team name already exists")
        t.name = name
    if body.description is not None:
        t.description = body.description
    db.commit()
    return {"id": t.id, "name": t.name, "description": t.description}


@router.delete("/teams/{team_id}")
def delete_team(team_id: int, ctx=Depends(require_org), db: Session = Depends(get_db)):
    """Delete a team (memberships included; users themselves are untouched)."""
    _require_org_admin(ctx)
    t = db.query(Team).filter(Team.id == team_id, Team.org_id == ctx.org_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Team not found")
    db.query(TeamMembership).filter(TeamMembership.team_id == team_id).delete()
    db.delete(t); db.commit()
    return {"removed": True}


class TeamMemberIn(BaseModel):
    user_id: int
    role: str = "member"


@router.post("/teams/{team_id}/members")
def add_team_member(team_id: int, body: TeamMemberIn, ctx=Depends(require_org), db: Session = Depends(get_db)):
    _require_org_admin(ctx)
    t = db.query(Team).filter(Team.id == team_id, Team.org_id == ctx.org_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Team not found")
    # Team members must be org members.
    if not db.query(OrgMembership).filter(OrgMembership.org_id == ctx.org_id,
                                          OrgMembership.user_id == body.user_id).first():
        raise HTTPException(status_code=400, detail="User is not a member of this organization")
    if db.query(TeamMembership).filter(TeamMembership.team_id == team_id,
                                       TeamMembership.user_id == body.user_id).first():
        raise HTTPException(status_code=409, detail="Already in team")
    db.add(TeamMembership(team_id=team_id, user_id=body.user_id, role=body.role)); db.commit()
    return {"added": True}


@router.delete("/teams/{team_id}/members/{user_id}")
def remove_team_member(team_id: int, user_id: int, ctx=Depends(require_org), db: Session = Depends(get_db)):
    _require_org_admin(ctx)
    t = db.query(Team).filter(Team.id == team_id, Team.org_id == ctx.org_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Team not found")
    m = db.query(TeamMembership).filter(TeamMembership.team_id == team_id,
                                        TeamMembership.user_id == user_id).first()
    if not m:
        raise HTTPException(status_code=404, detail="Not in team")
    db.delete(m); db.commit()
    return {"removed": True}


# ── projects ──────────────────────────────────────────────────────────────────

class ProjectIn(BaseModel):
    name: str
    description: Optional[str] = None


@router.get("/projects")
def list_projects(ctx=Depends(require_org), db: Session = Depends(get_db)):
    """This org's REAL projects, with member/grant/thread counts for the admin
    overview and the topbar switcher.

    Personal workspaces (domain=personal) are NOT projects: every user has one
    by construction, so listing them here would show "Persoonlijk" once per
    user. They are excluded entirely — a user reaches their own via the
    switcher's pinned "Persoonlijk" entry (personal_project_id in /orgs/me)."""
    from models.assistant_thread import AssistantProjectModel, AssistantThreadModel
    rows = (
        db.query(AssistantProjectModel)
        .filter((AssistantProjectModel.org_id == ctx.org_id) | (AssistantProjectModel.org_id.is_(None)))
        .order_by(AssistantProjectModel.name)
        .all()
    )
    my_projects = {
        m.project_id for m in
        db.query(ProjectMember).filter(ProjectMember.user_id == ctx.user_id).all()
    }
    from services.tenancy_service import effective_project_member_ids
    is_admin = ctx.org_role in ("owner", "admin")
    out = []
    for pr in rows:
        if getattr(pr, "domain", None) == "personal":
            continue  # persoonlijke werkruimte ≠ project
        effective = effective_project_member_ids(db, pr.id)
        # Teams v1 (§8a): restricted projects are invisible to non-members
        # (org admins keep the full overview for administration).
        if (getattr(pr, "visibility", "org") == "restricted"
                and not is_admin and ctx.user_id not in effective):
            continue
        prms = db.query(ProjectMember).filter(ProjectMember.project_id == pr.id).all()
        team_count = db.query(ProjectTeam).filter(ProjectTeam.project_id == pr.id).count()
        grants = db.query(ProjectSkill).filter(ProjectSkill.project_id == pr.id).count()
        threads = db.query(AssistantThreadModel).filter(AssistantThreadModel.project_id == pr.id).count()
        # Owner label so an admin can tell same-named projects apart.
        lead = next((m for m in prms if m.role == "lead"), prms[0] if prms else None)
        lead_user = db.get(User, lead.user_id) if lead else None
        out.append({
            "id": pr.id, "name": pr.name, "description": pr.description,
            "domain": getattr(pr, "domain", None),
            "status": getattr(pr, "status", "active"),
            "is_archived": bool(getattr(pr, "is_archived", False)),
            "visibility": getattr(pr, "visibility", "org"),
            "prompt_logging": bool(getattr(pr, "prompt_logging", False)),
            "member_count": len(effective), "grant_count": grants,
            "thread_count": threads, "team_count": team_count,
            "is_member": ctx.user_id in effective or pr.id in my_projects,
            "owner_email": getattr(lead_user, "email", None),
        })
    return out


@router.post("/projects")
def create_project(body: ProjectIn, ctx=Depends(require_org), db: Session = Depends(get_db)):
    """Create a project in this org; the creator becomes project lead."""
    import uuid as _uuid
    from datetime import datetime, timezone
    from models.assistant_thread import AssistantProjectModel
    now = datetime.now(timezone.utc).isoformat()
    pr = AssistantProjectModel(
        id=str(_uuid.uuid4()), name=body.name.strip(), description=body.description,
        org_id=ctx.org_id, created_at=now, updated_at=now,
    )
    db.add(pr); db.commit()
    db.add(ProjectMember(project_id=pr.id, user_id=ctx.user_id, role="lead")); db.commit()
    return {"id": pr.id, "name": pr.name}


# ── project members & capability grants ──────────────────────────────────────

def _project_in_org(db: Session, ctx, project_id: str):
    from models.assistant_thread import AssistantProjectModel
    p = db.get(AssistantProjectModel, project_id)
    if not p or (p.org_id is not None and p.org_id != ctx.org_id):
        raise HTTPException(status_code=404, detail="Project not found")
    return p


@router.get("/projects/{project_id}/access")
def project_access(project_id: str, ctx=Depends(require_org), db: Session = Depends(get_db)):
    """Members + skill/tool grants of a project, for the grants editor."""
    _project_in_org(db, ctx, project_id)
    members = db.query(ProjectMember).filter(ProjectMember.project_id == project_id).all()
    teams = db.query(ProjectTeam).filter(ProjectTeam.project_id == project_id).all()
    skills = db.query(ProjectSkill).filter(ProjectSkill.project_id == project_id).all()
    tools = db.query(ProjectTool).filter(ProjectTool.project_id == project_id).all()
    return {
        "members": [{"user_id": m.user_id, "role": m.role} for m in members],
        "teams": [{"team_id": t.team_id, "role": t.role} for t in teams],
        "skill_ids": [s.skill_id for s in skills],
        "tool_ids": [t.tool_id for t in tools],
    }


class ProjectMemberIn(BaseModel):
    user_id: int
    role: str = "member"


@router.post("/projects/{project_id}/members")
def add_project_member(project_id: str, body: ProjectMemberIn, ctx=Depends(require_org), db: Session = Depends(get_db)):
    _require_org_admin(ctx)
    _project_in_org(db, ctx, project_id)
    if not db.query(OrgMembership).filter(OrgMembership.org_id == ctx.org_id,
                                          OrgMembership.user_id == body.user_id).first():
        raise HTTPException(status_code=400, detail="User is not a member of this organization")
    if db.query(ProjectMember).filter(ProjectMember.project_id == project_id,
                                      ProjectMember.user_id == body.user_id).first():
        raise HTTPException(status_code=409, detail="Already a project member")
    db.add(ProjectMember(project_id=project_id, user_id=body.user_id, role=body.role)); db.commit()
    return {"added": True}


@router.delete("/projects/{project_id}/members/{user_id}")
def remove_project_member(project_id: str, user_id: int, ctx=Depends(require_org), db: Session = Depends(get_db)):
    _require_org_admin(ctx)
    _project_in_org(db, ctx, project_id)
    m = db.query(ProjectMember).filter(ProjectMember.project_id == project_id,
                                       ProjectMember.user_id == user_id).first()
    if not m:
        raise HTTPException(status_code=404, detail="Not a project member")
    db.delete(m); db.commit()
    return {"removed": True}


class ProjectTeamIn(BaseModel):
    team_id: int
    role: str = "member"


@router.post("/projects/{project_id}/teams")
def add_project_team(project_id: str, body: ProjectTeamIn, ctx=Depends(require_org), db: Session = Depends(get_db)):
    """Teams v1 (§8b): assign a whole team to a project — its members become
    effective project members, resolved live."""
    _require_org_admin(ctx)
    _project_in_org(db, ctx, project_id)
    if not db.query(Team).filter(Team.id == body.team_id, Team.org_id == ctx.org_id).first():
        raise HTTPException(status_code=404, detail="Team not found")
    if db.query(ProjectTeam).filter(ProjectTeam.project_id == project_id,
                                    ProjectTeam.team_id == body.team_id).first():
        raise HTTPException(status_code=409, detail="Team already assigned")
    db.add(ProjectTeam(project_id=project_id, team_id=body.team_id, role=body.role)); db.commit()
    return {"added": True}


@router.delete("/projects/{project_id}/teams/{team_id}")
def remove_project_team(project_id: str, team_id: int, ctx=Depends(require_org), db: Session = Depends(get_db)):
    _require_org_admin(ctx)
    _project_in_org(db, ctx, project_id)
    pt = db.query(ProjectTeam).filter(ProjectTeam.project_id == project_id,
                                      ProjectTeam.team_id == team_id).first()
    if not pt:
        raise HTTPException(status_code=404, detail="Team not assigned to this project")
    db.delete(pt); db.commit()
    return {"removed": True}


class GrantsIn(BaseModel):
    skill_ids: Optional[list[int]] = None
    tool_ids: Optional[list[int]] = None


@router.put("/projects/{project_id}/grants")
def set_project_grants(project_id: str, body: GrantsIn, ctx=Depends(require_org), db: Session = Depends(get_db)):
    """Replace the project's capability grants. Empty list = explicit lockdown to
    nothing; omit a field to leave that grant type unchanged. No grants at all =
    unrestricted (phase-4 default-open)."""
    _require_org_admin(ctx)
    _project_in_org(db, ctx, project_id)
    if body.skill_ids is not None:
        db.query(ProjectSkill).filter(ProjectSkill.project_id == project_id).delete()
        for sid in set(body.skill_ids):
            db.add(ProjectSkill(project_id=project_id, skill_id=sid))
    if body.tool_ids is not None:
        db.query(ProjectTool).filter(ProjectTool.project_id == project_id).delete()
        for tid in set(body.tool_ids):
            db.add(ProjectTool(project_id=project_id, tool_id=tid))
    db.commit()
    return project_access(project_id, ctx, db)


# ── project AI-modellen (routing per project) ────────────────────────────────

@router.get("/projects/{project_id}/models")
def project_models(project_id: str, ctx=Depends(require_org), db: Session = Depends(get_db)):
    """Per project aangezette AI-modellen (routing). Leeg = het project erft de
    volledige org-set; met rijen is alleen die subset kies-/bruikbaar."""
    from models.tenancy import ProjectModel
    _project_in_org(db, ctx, project_id)
    rows = db.query(ProjectModel).filter(ProjectModel.project_id == project_id).all()
    return {"provider_model_ids": [r.provider_model_id for r in rows]}


class ProjectModelsIn(BaseModel):
    provider_model_ids: list[int]


@router.put("/projects/{project_id}/models")
def set_project_models(project_id: str, body: ProjectModelsIn, ctx=Depends(require_org), db: Session = Depends(get_db)):
    """Vervang de aangezette modellen van dit project. Lege lijst = alles wissen
    → het project erft weer de volledige org-set (default-open). De selectie
    zet DOOR in de routing: slot-overrides die buiten de nieuwe subset vallen
    worden opgeruimd (dat slot erft dan weer de organisatie) en teruggemeld."""
    from models.tenancy import ProjectModel, ProjectRouting
    _require_org_admin(ctx)
    _project_in_org(db, ctx, project_id)
    subset = {int(m) for m in (body.provider_model_ids or [])}
    db.query(ProjectModel).filter(ProjectModel.project_id == project_id).delete()
    for mid in subset:
        db.add(ProjectModel(project_id=project_id, provider_model_id=mid))
    reset_slots: list[str] = []
    if subset:
        for r in (db.query(ProjectRouting)
                  .filter(ProjectRouting.project_id == project_id).all()):
            if int(r.provider_model_id) not in subset:
                reset_slots.append(r.slot)
                db.delete(r)
    db.commit()
    out = project_models(project_id, ctx, db)
    out["reset_routing_slots"] = sorted(reset_slots)
    return out


@router.get("/projects/{project_id}/mcp-servers")
def project_mcp_servers(project_id: str, ctx=Depends(require_org), db: Session = Depends(get_db)):
    """Per project aangezette MCP-servers. Leeg = het project erft het
    volledige org-aanbod (default-open); projecteigen servers doen altijd mee."""
    from models.tenancy import ProjectMcpServer
    _project_in_org(db, ctx, project_id)
    rows = db.query(ProjectMcpServer).filter(ProjectMcpServer.project_id == project_id).all()
    return {"mcp_server_ids": [r.mcp_server_id for r in rows]}


class ProjectMcpServersIn(BaseModel):
    mcp_server_ids: list[int]


@router.put("/projects/{project_id}/mcp-servers")
def set_project_mcp_servers(project_id: str, body: ProjectMcpServersIn, ctx=Depends(require_org), db: Session = Depends(get_db)):
    """Vervang de aangezette MCP-servers van dit project. Lege lijst = alles
    wissen → het project erft weer het volledige org-aanbod. De tools volgen
    de server automatisch (aanbod- en runtimefiltering)."""
    from models.mcp_server import MCPServer
    from models.tenancy import ProjectMcpServer
    _require_org_admin(ctx)
    _project_in_org(db, ctx, project_id)
    subset = {int(x) for x in (body.mcp_server_ids or [])}
    for sid in subset:
        if db.get(MCPServer, sid) is None:
            raise HTTPException(status_code=404, detail=f"MCP-server {sid} bestaat niet")
    db.query(ProjectMcpServer).filter(ProjectMcpServer.project_id == project_id).delete()
    for sid in subset:
        db.add(ProjectMcpServer(project_id=project_id, mcp_server_id=sid))
    db.commit()
    return project_mcp_servers(project_id, ctx, db)


# ── project routing (slot-overrides; door projectleden instelbaar) ───────────

def _require_project_member_or_admin(db: Session, ctx, project_id: str) -> None:
    """Routing is een werk-instelling van het project: effectieve leden mogen
    'm zetten, org-admins ook. Anderen niet."""
    if ctx.org_role in ("owner", "admin"):
        return
    from services.tenancy_service import is_effective_member
    if not is_effective_member(db, project_id, ctx.user_id):
        raise HTTPException(status_code=403, detail="Alleen projectleden kunnen de routing instellen")


@router.get("/projects/{project_id}/routing")
def project_routing(project_id: str, ctx=Depends(require_org), db: Session = Depends(get_db)):
    """Slot-overrides van dit project. Ontbrekend slot = erft de org-routing."""
    from models.tenancy import ProjectRouting
    _project_in_org(db, ctx, project_id)
    rows = db.query(ProjectRouting).filter(ProjectRouting.project_id == project_id).all()
    return {"slots": {r.slot: r.provider_model_id for r in rows}}


class ProjectRoutingIn(BaseModel):
    slots: dict[str, Optional[int]]


@router.put("/projects/{project_id}/routing")
def set_project_routing(project_id: str, body: ProjectRoutingIn, ctx=Depends(require_org), db: Session = Depends(get_db)):
    """Zet/verwijder slot-overrides (null = override weg → erft org). Alleen de
    meegegeven slots worden geraakt."""
    from models.provider import ProviderModel as _PM
    from models.tenancy import ProjectModel, ProjectRouting
    _project_in_org(db, ctx, project_id)
    _require_project_member_or_admin(db, ctx, project_id)
    # De org bepaalt het aanbod; het project kan dat tot een subset beperken.
    # Een override MOET binnen die subset vallen (geen rijen = alles mag).
    subset = {int(r.provider_model_id) for r in
              db.query(ProjectModel).filter(ProjectModel.project_id == project_id).all()}
    for slot, model_pk in (body.slots or {}).items():
        slot = (slot or "").strip()
        if not slot:
            continue
        existing = (db.query(ProjectRouting)
                    .filter(ProjectRouting.project_id == project_id,
                            ProjectRouting.slot == slot).first())
        if model_pk is None:
            if existing:
                db.delete(existing)
            continue
        if db.get(_PM, int(model_pk)) is None:
            raise HTTPException(status_code=404, detail=f"Model {model_pk} bestaat niet")
        if subset and int(model_pk) not in subset:
            raise HTTPException(
                status_code=400,
                detail="Model staat niet aan voor dit project — zet het eerst aan bij de projectmodellen")
        if existing:
            existing.provider_model_id = int(model_pk)
        else:
            db.add(ProjectRouting(project_id=project_id, slot=slot, provider_model_id=int(model_pk)))
    db.commit()
    return project_routing(project_id, ctx, db)
