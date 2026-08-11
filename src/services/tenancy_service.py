"""Tenancy resolution: which organization does this request act in?

Phase 2 of docs/MULTI-TENANCY.md. Designed to be MIGRATION-SAFE — nobody gets
locked out while old sessions/tokens are still around:

- Tokens issued before multi-tenancy carry no ``org`` claim → we fall back to the
  user's first membership (the Default Organization after the phase-1 backfill).
- A user without any membership (created in the window between backfill runs) is
  SELF-HEALED into the single existing org as a member, rather than rejected.
  Only when multiple orgs exist and the user belongs to none do we refuse.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from component.logging import get_logger
from models.tenancy import Organization, OrgMembership

log = get_logger(__name__)


@dataclass
class OrgContext:
    user_id: int
    email: str
    roles: list
    org_id: int
    org_role: str  # owner | admin | member
    project_id: str | None = None  # active project (X-ND3X-Project), phase 6


def resolve_membership(db: Session, user_id: int, org_id: int | None = None) -> OrgMembership | None:
    """The membership this user acts under: the requested org's if given, else the
    first (default) membership. Self-heals a missing membership when exactly one
    org exists — the no-lockout guarantee during migration."""
    q = db.query(OrgMembership).filter(OrgMembership.user_id == user_id)
    if org_id is not None:
        m = q.filter(OrgMembership.org_id == org_id).first()
        if m:
            return m
        # Requested an org they don't belong to → no fallback (that's the boundary).
        return None
    m = q.order_by(OrgMembership.id).first()
    if m:
        return m
    # No membership at all: self-heal into the only org, if there is only one.
    orgs = db.query(Organization).order_by(Organization.id).limit(2).all()
    if len(orgs) == 1:
        m = OrgMembership(org_id=orgs[0].id, user_id=user_id, role="member")
        db.add(m)
        db.commit()
        db.refresh(m)
        log.infox("Membership self-healed naar enige org", user_id=user_id, org_id=orgs[0].id)
        return m
    return None


def default_org_id(db: Session, user_id: int) -> int | None:
    """Org id to stamp into a fresh access token (None → claim omitted)."""
    m = resolve_membership(db, user_id)
    return m.org_id if m else None


def project_skill_grants(db: Session, project_id: str | None) -> list[str] | None:
    """Skill names granted to a project (phase 4). Returns None when the project
    has no grants configured — meaning NO restriction (default-open, so existing
    projects keep working until someone deliberately narrows them)."""
    if not project_id:
        return None
    from models.skill import Skill
    from models.tenancy import ProjectSkill

    rows = (
        db.query(Skill.name)
        .join(ProjectSkill, ProjectSkill.skill_id == Skill.id)
        .filter(ProjectSkill.project_id == project_id)
        .all()
    )
    names = [r[0] for r in rows]
    if not names:
        return None
    # System/runtime skills are the platform's contracts — they are always
    # available and can never be excluded by a project's grant set.
    sys_rows = (
        db.query(Skill.name)
        .filter((Skill.is_system.is_(True)) | (Skill.is_runtime.is_(True)))
        .all()
    )
    return sorted(set(names) | {r[0] for r in sys_rows})


def assert_asset_manageable(ctx, row_project_id: str | None, what: str = "dit onderdeel") -> None:
    """Centrale schrijf-gate voor org→project-assets (skills, tools, MCP-servers,
    workflows, …): admins/owners beheren alles; een gewoon lid beheert ALLEEN
    projecteigen rijen van zijn actieve project. Organisatie-brede rijen
    (project_id NULL) zijn voor niet-admins onaantastbaar."""
    from fastapi import HTTPException
    role_admin = getattr(ctx, "org_role", None) in ("owner", "admin")
    global_admin = any(str(r).lower() == "admin" for r in (getattr(ctx, "roles", None) or []))
    if role_admin or global_admin:
        return
    if row_project_id is None:
        raise HTTPException(status_code=403,
                            detail=f"Alleen admins beheren organisatie-brede {what}")
    if getattr(ctx, "project_id", None) != row_project_id:
        raise HTTPException(status_code=403,
                            detail=f"Deze {what} hoort bij een ander project")


def project_foreign_skill_names(db: Session, project_id: str | None) -> list[str]:
    """Namen van PROJECTEIGEN skills van ANDERE projecten — die bestaan buiten
    hun eigen project simpelweg niet en zijn dus overal elders uitgesloten,
    ongeacht de grants (default-open geldt alleen voor org-brede skills)."""
    from models.skill import Skill
    q = db.query(Skill.name).filter(Skill.project_id.isnot(None))
    if project_id:
        q = q.filter(Skill.project_id != project_id)
    return sorted(r[0] for r in q.all())


def project_mcp_server_selection(db: Session, project_id: str | None) -> set[int] | None:
    """Op projectniveau aangezette MCP-servers (org-aanbod). None = geen
    selectie geconfigureerd → het project erft ALLE org-servers (default-open).
    Projecteigen servers vallen buiten deze selectie en doen altijd mee."""
    if not project_id:
        return None
    from models.tenancy import ProjectMcpServer
    rows = (db.query(ProjectMcpServer.mcp_server_id)
            .filter(ProjectMcpServer.project_id == project_id).all())
    return {r[0] for r in rows} or None


def effective_project_member_ids(db: Session, project_id: str) -> set[int]:
    """Teams v1 (§8b): user ids with access to a project = direct members ∪
    members of teams assigned to it. Always resolved live — never materialised —
    so team mutations take effect instantly."""
    from models.tenancy import ProjectMember, ProjectTeam, TeamMembership

    direct = {
        m.user_id for m in
        db.query(ProjectMember).filter(ProjectMember.project_id == project_id).all()
    }
    via_teams = {
        tm.user_id for tm in
        db.query(TeamMembership)
        .join(ProjectTeam, ProjectTeam.team_id == TeamMembership.team_id)
        .filter(ProjectTeam.project_id == project_id)
        .all()
    }
    return direct | via_teams


def is_effective_member(db: Session, project_id: str, user_id: int) -> bool:
    return user_id in effective_project_member_ids(db, project_id)


def team_member_emails(db: Session, team_ref: str) -> list[str]:
    """Resolve a "team:<id|naam>" notification recipient (§8c) to its members'
    email addresses. Unknown team → empty list (the notification service skips
    empties); inactive users are excluded."""
    from models.authenticate import User
    from models.tenancy import Team, TeamMembership

    ref = (team_ref or "").strip()
    if not ref:
        return []
    q = db.query(Team)
    team = q.filter(Team.id == int(ref)).first() if ref.isdigit() else q.filter(Team.name == ref).first()
    if not team:
        log.warningx("Team-recipient niet gevonden", team_ref=ref)
        return []
    rows = (
        db.query(User.email)
        .join(TeamMembership, TeamMembership.user_id == User.id)
        .filter(TeamMembership.team_id == team.id, User.is_active.is_(True))
        .all()
    )
    return sorted({r[0] for r in rows if r[0]})


def project_enabled_model_ids(db: Session, project_id: str | None) -> set[str] | None:
    """Model-id-strings die op projectniveau zijn aangezet (routing). None =
    geen rijen geconfigureerd → het project ERFT de volledige org-set
    (default-open, consistent met de skill/tool-grants)."""
    if not project_id:
        return None
    from models.provider import ProviderModel
    from models.tenancy import ProjectModel

    rows = (
        db.query(ProviderModel.model_id)
        .join(ProjectModel, ProjectModel.provider_model_id == ProviderModel.id)
        .filter(ProjectModel.project_id == project_id)
        .all()
    )
    if not rows:
        return None
    return {r[0] for r in rows}
