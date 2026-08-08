from __future__ import annotations

from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from component.config import settings
from component.logging import get_logger

log = get_logger(__name__)

# The first admin user is created by the first-time setup wizard
# (routers/setup_router.py), not from environment variables — the old
# ND3X_BOOTSTRAP_* / BOOTSTRAP_ADMIN_EMAIL / BOOTSTRAP_EXPERT_EMAIL path was removed.


# Multi-tenancy phase 1 (docs/MULTI-TENANCY.md): every row in these tables gets
# stamped with the Default Organization when its org_id is NULL. Child tables
# (messages, skill_files, operation runs, provider_models, …) inherit the org via
# their parent FK and are deliberately NOT stamped.
_ORG_SCOPED_TABLES = (
    "assistant", "assistant_projects", "assistant_threads", "skills", "tool",
    "mcp_server", "workflow", "workflow_run", "providers", "capability_assignments",
    "board_item", "secrets", "text_docs", "token_usage", "usage_budget",
    "meeting_profiles", "system_memories", "system_beliefs", "system_curiosity_jobs",
    "audit_trace_events", "notification_recipients", "mail_settings",
    "fabric_data_agents", "repository", "slash_commands", "prompt_variable",
    "application_settings",
)


async def ensure_default_organization(db: Session) -> None:
    """Multi-tenancy phase 1: guarantee a Default Organization exists, make every
    existing user a member of it (the first Admin becomes owner), and stamp every
    org-scoped row that has no org yet. Idempotent — a single-org install keeps
    behaving exactly as before; on a fresh install the setup wizard's first admin
    becomes owner on the boot after setup."""
    from models.authenticate import User
    from models.tenancy import Organization, OrgMembership

    org = db.query(Organization).order_by(Organization.id).first()
    if org is None:
        org = Organization(name="Default Organization", slug="default")
        db.add(org)
        db.commit()
        db.refresh(org)
        log.infox("Default Organization aangemaakt", org_id=org.id)

    # Memberships for existing users: first Admin → owner, other Admins → admin,
    # everyone else → member. Never touches existing memberships.
    members = {m.user_id for m in db.query(OrgMembership).filter(OrgMembership.org_id == org.id).all()}
    has_owner = (
        db.query(OrgMembership)
        .filter(OrgMembership.org_id == org.id, OrgMembership.role == "owner")
        .count() > 0
    )
    added = 0
    for u in db.query(User).order_by(User.id).all():
        if u.id in members:
            continue
        roles = {str(r).lower() for r in (u.roles or [])}
        if "admin" in roles:
            role = "admin" if has_owner else "owner"
            has_owner = True
        else:
            role = "member"
        db.add(OrgMembership(org_id=org.id, user_id=u.id, role=role))
        added += 1
    if added:
        db.commit()
        log.infox("Org-memberships aangevuld", org_id=org.id, added=added)

    # Backfill org_id on all org-scoped tables (NULL rows only).
    stamped = 0
    for t in _ORG_SCOPED_TABLES:
        try:
            res = db.execute(text(f"UPDATE {t} SET org_id = :oid WHERE org_id IS NULL"), {"oid": org.id})
            stamped += res.rowcount or 0
        except Exception as exc:  # noqa: BLE001 — a missing table must not sink boot
            db.rollback()
            log.warningx("Org-backfill overgeslagen voor tabel", table=t, error=str(exc))
    db.commit()
    if stamped:
        log.infox("Org-backfill voltooid", org_id=org.id, rows=stamped)


async def ensure_personal_projects(db: Session) -> None:
    """Phase 6: every user gets a default "Persoonlijk" project in their org —
    there is no project-less state anymore. The org owner's personal project
    additionally adopts all pre-existing project-less content (board items,
    workflows, repositories, transfer records, threads) so nothing disappears
    when the workspace model turns on. Idempotent."""
    import uuid as _uuid
    from datetime import datetime, timezone

    from models.assistant_thread import AssistantProjectModel
    from models.tenancy import OrgMembership, ProjectMember

    now = datetime.now(timezone.utc).isoformat()
    memberships = db.query(OrgMembership).all()
    personal_of: dict[tuple[int, int], str] = {}
    for m in memberships:
        # All candidates: marked personal (via membership) OR a user-created
        # project literally named "Persoonlijk" this user leads — adopt those
        # instead of creating a duplicate next to them.
        marked = (
            db.query(AssistantProjectModel)
            .join(ProjectMember, ProjectMember.project_id == AssistantProjectModel.id)
            .filter(AssistantProjectModel.org_id == m.org_id,
                    ProjectMember.user_id == m.user_id,
                    (AssistantProjectModel.domain == "personal")
                    | (AssistantProjectModel.name == "Persoonlijk"))
            .order_by(AssistantProjectModel.created_at)
            .all()
        )
        if marked:
            keeper = marked[0]
            if keeper.domain != "personal":
                keeper.domain = "personal"
                db.commit()
            # Merge duplicates into the keeper: re-point content, drop the dupe.
            for dup in marked[1:]:
                for table in ("assistant_threads", "board_item", "workflow",
                              "repository", "transfer_records"):
                    try:
                        db.execute(text(f"UPDATE {table} SET project_id = :k WHERE project_id = :d"),
                                   {"k": keeper.id, "d": dup.id})
                        db.commit()
                    except Exception:  # noqa: BLE001
                        db.rollback()
                db.query(ProjectMember).filter(ProjectMember.project_id == dup.id).delete()
                db.delete(dup)
                db.commit()
                log.infox("Dubbel Persoonlijk-project samengevoegd",
                          keeper=keeper.id, removed=dup.id, user_id=m.user_id)
            personal_of[(m.org_id, m.user_id)] = keeper.id
            continue
        pr = AssistantProjectModel(
            id=str(_uuid.uuid4()), name="Persoonlijk", domain="personal",
            org_id=m.org_id, created_at=now, updated_at=now,
        )
        db.add(pr)
        db.commit()
        db.add(ProjectMember(project_id=pr.id, user_id=m.user_id, role="lead"))
        db.commit()
        personal_of[(m.org_id, m.user_id)] = pr.id
        log.infox("Persoonlijk project aangemaakt", user_id=m.user_id, org_id=m.org_id)

    # Adopt legacy project-less content into the org owner's personal project.
    for m in memberships:
        if m.role != "owner":
            continue
        pid = personal_of.get((m.org_id, m.user_id))
        if not pid:
            continue
        adopted = 0
        for table in ("board_item", "workflow", "repository", "transfer_records",
                      "assistant_threads"):
            try:
                res = db.execute(text(
                    f"UPDATE {table} SET project_id = :pid "
                    f"WHERE project_id IS NULL AND (org_id = :oid OR org_id IS NULL)"
                ), {"pid": pid, "oid": m.org_id})
                adopted += res.rowcount or 0
                db.commit()  # per table — one failing table must not undo the rest
            except Exception as exc:  # noqa: BLE001
                db.rollback()
                log.warningx("Personal-project adoptie overgeslagen", table=table, error=str(exc))
        if adopted:
            log.infox("Projectloze content geadopteerd in Persoonlijk", org_id=m.org_id, rows=adopted)


# Phase 7: a project counts as a real WORKSPACE when it has any of this content
# or configuration of its own; otherwise it was only ever a chat folder.
_WORKSPACE_CONTENT_TABLES = (
    "board_item", "workflow", "repository", "transfer_records",   # content
    "skills", "tool", "mcp_server",                               # project-owned capabilities
    "project_skills", "project_tools", "project_members",         # grants / membership
)


async def migrate_folder_projects_to_categories(db: Session) -> None:
    """Phase 7: `assistant_projects` was double-used — as the workspace project
    AND as the chat sidebar's thread grouping. Convert legacy "chat folder"
    projects (non-personal, NO workspace content/config of their own) into
    thread CATEGORIES inside the org owner's personal project; their threads
    (and thread-scoped cognition) follow. Deterministic (ordered by created_at)
    and idempotent (a converted project is removed).

    Rollout safety: dry-run by default — candidates are only LOGGED until
    FOLDER_PROJECT_MIGRATION_APPLY=true is set."""
    import uuid as _uuid
    from datetime import datetime, timezone

    from sqlalchemy import or_

    from models.assistant_thread import (
        AssistantProjectModel,
        AssistantThreadModel,
        ThreadCategoryModel,
    )
    from models.tenancy import OrgMembership, ProjectMember

    apply_migration = bool(getattr(settings, "FOLDER_PROJECT_MIGRATION_APPLY", False))
    now = datetime.now(timezone.utc).isoformat()

    def _has_rows(table: str, project_id: str) -> bool:
        try:
            res = db.execute(
                text(f"SELECT COUNT(*) FROM {table} WHERE project_id = :pid"),
                {"pid": project_id},
            )
            return (res.scalar() or 0) > 0
        except Exception:  # noqa: BLE001 — a missing table means no content
            db.rollback()
            return False

    def _personal_project_of_org_owner(org_id: int | None) -> AssistantProjectModel | None:
        q = (
            db.query(AssistantProjectModel)
            .join(ProjectMember, ProjectMember.project_id == AssistantProjectModel.id)
            .join(OrgMembership, OrgMembership.user_id == ProjectMember.user_id)
            .filter(AssistantProjectModel.domain == "personal",
                    OrgMembership.role == "owner")
        )
        if org_id is not None:
            q = q.filter(AssistantProjectModel.org_id == org_id,
                         OrgMembership.org_id == org_id)
        return q.order_by(AssistantProjectModel.created_at).first()

    candidates = (
        db.query(AssistantProjectModel)
        .filter(or_(AssistantProjectModel.domain.is_(None),
                    AssistantProjectModel.domain != "personal"))
        .order_by(AssistantProjectModel.created_at)
        .all()
    )

    converted = 0
    for p in candidates:
        if any(_has_rows(t, p.id) for t in _WORKSPACE_CONTENT_TABLES):
            continue  # a real workspace project — stays a project
        thread_count = (
            db.query(AssistantThreadModel)
            .filter(AssistantThreadModel.project_id == p.id)
            .count()
        )
        target = _personal_project_of_org_owner(p.org_id)
        if target is None:
            log.warningx("Folder-project niet converteerbaar: geen persoonlijk project van de org-owner",
                         project_id=p.id, name=p.name, org_id=p.org_id)
            continue
        if not apply_migration:
            log.infox("Folder-project → categorie (DRY-RUN, zet FOLDER_PROJECT_MIGRATION_APPLY=true om toe te passen)",
                      project_id=p.id, name=p.name, threads=thread_count, target_project=target.id)
            continue

        # Reuse an existing same-named category in the target (safety net for a
        # previously interrupted run); otherwise append one.
        cat = (
            db.query(ThreadCategoryModel)
            .filter(ThreadCategoryModel.project_id == target.id,
                    ThreadCategoryModel.name == p.name)
            .first()
        )
        if cat is None:
            max_pos = (
                db.query(ThreadCategoryModel)
                .filter(ThreadCategoryModel.project_id == target.id)
                .count()
            )
            cat = ThreadCategoryModel(
                id=str(_uuid.uuid4()), project_id=target.id, name=p.name,
                position=max_pos, created_at=now, updated_at=now,
            )
            db.add(cat)
            db.flush()

        db.execute(text(
            "UPDATE assistant_threads SET project_id = :tp, category_id = :cat "
            "WHERE project_id = :old"
        ), {"tp": target.id, "cat": cat.id, "old": p.id})
        # Cognition follows the threads: re-point project-scoped rows so they
        # stay visible in the workspace the chats moved to.
        for table in ("system_memories", "system_beliefs", "system_curiosity_jobs"):
            try:
                db.execute(text(f"UPDATE {table} SET project_id = :tp WHERE project_id = :old"),
                           {"tp": target.id, "old": p.id})
            except Exception:  # noqa: BLE001 — optional table must not sink the migration
                db.rollback()
        db.delete(p)
        db.commit()
        converted += 1
        log.infox("Folder-project geconverteerd naar categorie",
                  project_id=p.id, name=p.name, threads=thread_count,
                  category_id=cat.id, target_project=target.id)

    if converted:
        log.infox("Folder-project migratie voltooid", converted=converted)


async def backfill_cognition_project_ids(db: Session) -> None:
    """Phase 7 follow-up: thread-scoped cognition rows historically carried NO
    project_id (only the thread), so the project-scoped cognition view showed
    nothing. Fill the ORIGIN project from the owning thread — cognition thread
    ids are "cognition_<thread_id>", so the join strips that prefix. Idempotent
    (only NULLs are filled); global-scope rows stay project-less by design;
    rows whose thread no longer exists remain NULL (shown as unattributed)."""
    filled = 0
    for table in ("system_memories", "system_beliefs", "system_curiosity_jobs"):
        try:
            res = db.execute(text(
                f"UPDATE {table} SET project_id = ("
                "  SELECT t.project_id FROM assistant_threads t"
                f"  WHERE t.id = REPLACE({table}.thread_id, 'cognition_', '')"
                ") WHERE project_id IS NULL AND thread_id IS NOT NULL"
                "  AND (scope IS NULL OR scope != 'global')"
                "  AND EXISTS (SELECT 1 FROM assistant_threads t2"
                f"    WHERE t2.id = REPLACE({table}.thread_id, 'cognition_', '')"
                "      AND t2.project_id IS NOT NULL)"
            ))
            filled += res.rowcount or 0
            db.commit()
        except Exception as exc:  # noqa: BLE001 — best-effort, never block boot
            db.rollback()
            log.warningx("Cognition project-backfill overgeslagen", table=table, error=str(exc))

    # Step 2 — remaining non-global rows whose thread is gone (deleted threads,
    # pre-project history) are ADOPTED into the org owner's personal project,
    # mirroring the phase-6 adoption of project-less content. After this the
    # only project-less cognition is global scope — so switching projects
    # actually changes what the cognition view shows.
    from models.assistant_thread import AssistantProjectModel
    from models.tenancy import OrgMembership, ProjectMember
    adopted = 0
    for m in db.query(OrgMembership).filter(OrgMembership.role == "owner").all():
        personal = (
            db.query(AssistantProjectModel)
            .join(ProjectMember, ProjectMember.project_id == AssistantProjectModel.id)
            .filter(AssistantProjectModel.org_id == m.org_id,
                    AssistantProjectModel.domain == "personal",
                    ProjectMember.user_id == m.user_id)
            .first()
        )
        if personal is None:
            continue
        for table in ("system_memories", "system_beliefs", "system_curiosity_jobs"):
            try:
                res = db.execute(text(
                    f"UPDATE {table} SET project_id = :pid"
                    " WHERE project_id IS NULL AND (scope IS NULL OR scope != 'global')"
                    "   AND (org_id = :oid OR org_id IS NULL)"
                ), {"pid": personal.id, "oid": m.org_id})
                adopted += res.rowcount or 0
                db.commit()
            except Exception as exc:  # noqa: BLE001
                db.rollback()
                log.warningx("Cognition-adoptie overgeslagen", table=table, error=str(exc))
    if filled or adopted:
        log.infox("Cognition project-backfill voltooid", rows=filled, adopted=adopted)


async def ensure_user_roles_column(db: Session) -> None:
    inspector = inspect(db.bind)
    cols = {c["name"] for c in inspector.get_columns("users")}
    if "roles" not in cols:
        db.execute(text("ALTER TABLE users ADD COLUMN roles JSON"))
        db.commit()


async def ensure_message_important_column(db: Session) -> None:
    inspector = inspect(db.bind)
    try:
        cols = {c["name"] for c in inspector.get_columns("assistant_thread_messages")}
    except Exception:
        return
    if "important" not in cols:
        db.execute(text(
            "ALTER TABLE assistant_thread_messages "
            "ADD COLUMN important BOOLEAN NOT NULL DEFAULT 0"
        ))
        db.commit()


async def ensure_builtin_tools_synced(db: Session) -> None:
    """Sync the always-on **Builtin** MCP tool set from the code registry on every
    boot. These tools (system__shell_exec, file ops, pdf, text store, …) are
    available to the agent on every turn WITHOUT selecting a skill. If the Builtin
    set is ever empty, the guard silently forces every tool through skills and
    builtin calls hard-fail ("not allowed to call tool_id=… with selected skills").
    Best-effort: a sync hiccup must never block boot."""
    try:
        from models.mcp_server import MCPServer
        from services.mcp.mcp_server_sync_service import MCPServerSyncService
        server = db.query(MCPServer).filter(MCPServer.name == "Builtin").first()
        if server is None or not getattr(server, "is_enabled", False):
            log.warningx("Builtin MCP server ontbreekt of is uitgeschakeld — geen always-on tools")
            return
        await MCPServerSyncService(db).sync_server_tools(server.id)
        log.infox("Builtin tools gesynchroniseerd bij boot", server_id=server.id)
    except Exception as exc:  # noqa: BLE001 — never block boot on tool sync
        log.warningx("Builtin tools sync bij boot mislukt", error=str(exc))


_ROUTE_BUILDING_INSTRUCTIONS = """Build file-transfer integrations ("routes") with the transfer_* tools.

Flow:
1. transfer_list_connectors — see protocols (file, sftp, s3, azure-storage-blob, azure-files, sharepoint, …) and the credential type each needs.
2. transfer_list_inventory — existing hosts/credentials/routes/parameters; reference them by id.
3. Create prerequisites if missing: transfer_create_host, then transfer_create_credential (credential_type must match the connector; provide only the relevant secret fields).
4. transfer_test_endpoint to verify connectivity BEFORE building.
5. transfer_create_route with endpoints: at least one FROM (source) and one TO (destination); each {direction, protocol, host_id, credential_id?, path, parameter?}. `parameter` is a JSON object string of connector options.
6. transfer_run_route to execute now, or tell the user to Activate the route for scheduled polling.

Rules: ask the user (ask_user) for missing host/path/credential details instead of guessing. Never put secrets in a path/URI — reference credentials by id. A directory source transfers every file in it."""


_WORKFLOW_BUILDING_INSTRUCTIONS = """Build and inspect ND3X workflows with the workflow__* tools. You are ALLOWED and EXPECTED to create workflows when the user asks for automation, scheduled work, or notifications — do not claim you can't. YOU design the steps yourself (you have the conversation context); workflow__create simply persists your design.

Flow:
1. workflow__list — see what already exists before creating something new.
2. Design the steps from the conversation, then ONE workflow__create call with
   {name, description, operations: [...]} — a linear chain (each step runs after
   the previous). It is CREATED DISABLED.
3. workflow__describe on the result — present the steps to the user for review.
4. The user reviews and ENABLES it in the Workflows builder (you cannot enable it; that is by design). Schedules/triggers are also configured there.
5. workflow__run to start an ENABLED workflow now.

Operation types for workflow__create (each: {type, name, ...fields}):
- assistant — an agent step: { question, skill_names? } (reasoning/writing/tool work)
- tool — one direct tool call: { tool_name, args }
- notification — notify the user: { channel: 'ui'|'email'|'trace', subject, message, severity?, recipients?: [emails and/or "team:<teamnaam>"] }. A "team:" entry expands to that team's member emails at send time. Email REQUIRES mail settings (Instellingen → Mail) to be configured; without them advise 'ui'.
- http_request — { method, url, headers? }
- set_variable — { variables: {k: v} } / new_thread — { variable? }
Steps can reference earlier output via {{variables}} in their config. Richer ops (condition, for_each, sub_workflow, merge, artifact, fail) are builder-only — mention them when relevant.

Rules: design completely, create once — prefer one workflow__create call over many small edits. Never promise an email notification when mail settings are not configured — say so and offer channel 'ui' instead. After creating, always show the draft (workflow__describe) and tell the user to review + enable it in the builder."""


async def ensure_workflow_building_skill(db: Session) -> None:
    """Seed the 'workflow_building' domain skill and link the workflow__* builtin
    tools to it, so the CLI agent knows it can BUILD workflows (create/describe/
    list/run) and gets the how-to only when the skill is selected (the gateway
    skill-scopes linked tools). Idempotent + best-effort — never blocks boot."""
    try:
        from models.skill import Skill
        from models.skill_tool import SkillTool
        from models.tool import Tool
        from models.mcp_server import MCPServer

        skill = db.query(Skill).filter(Skill.name == "workflow_building").first()
        if skill is None:
            skill = Skill(
                name="workflow_building",
                display_name="Workflow building",
                description=("Create, inspect and run ND3X workflows (automations): "
                             "multi-step flows with agent steps, tool calls, ui/email "
                             "notifications, http requests and schedules. Use for any "
                             "'automate this', 'every day/week', 'notify/mail me when' request."),
                instructions=_WORKFLOW_BUILDING_INSTRUCTIONS,
                is_enabled=True, priority=100, source="builtin",
            )
            db.add(skill)
            db.flush()
        else:
            skill.instructions = _WORKFLOW_BUILDING_INSTRUCTIONS  # keep current per release

        server = db.query(MCPServer).filter(MCPServer.name == "Builtin").first()
        if server is not None:
            tools = db.query(Tool).filter(Tool.mcp_server_id == server.id,
                                          Tool.name.like("workflow\\_\\_%", escape="\\")).all()
            existing = {st.tool_id for st in db.query(SkillTool).filter(SkillTool.skill_id == skill.id).all()}
            for t in tools:
                if t.id not in existing:
                    db.add(SkillTool(skill_id=skill.id, tool_id=t.id, is_enabled=True))
        db.commit()
        log.infox("Workflow-building skill geseed", skill_id=skill.id)
    except Exception as exc:  # noqa: BLE001 — never block boot
        log.warningx("Workflow-building skill seed mislukt", error=str(exc))


async def ensure_route_building_skill(db: Session) -> None:
    """Seed the 'transfer_route_building' domain skill and link the transfer_* builtin
    tools to it. Idempotent + best-effort (must never block boot). Runs after the
    builtin sync so the transfer tools exist as DB tools."""
    try:
        from models.skill import Skill
        from models.skill_tool import SkillTool
        from models.tool import Tool
        from models.mcp_server import MCPServer

        skill = db.query(Skill).filter(Skill.name == "transfer_route_building").first()
        if skill is None:
            skill = Skill(
                name="transfer_route_building",
                display_name="Transfer route building",
                description="Build and run file-transfer integrations (routes) across connectors (file/sftp/s3/azure/sharepoint): create hosts/credentials, compose FROM→TO endpoints, test and run.",
                instructions=_ROUTE_BUILDING_INSTRUCTIONS,
                is_enabled=True, priority=100, source="builtin",
            )
            db.add(skill)
            db.flush()
        else:
            skill.instructions = _ROUTE_BUILDING_INSTRUCTIONS  # keep instructions current

        server = db.query(MCPServer).filter(MCPServer.name == "Builtin").first()
        if server is not None:
            tools = db.query(Tool).filter(Tool.mcp_server_id == server.id, Tool.name.like("transfer\\_%", escape="\\")).all()
            existing = {st.tool_id for st in db.query(SkillTool).filter(SkillTool.skill_id == skill.id).all()}
            for t in tools:
                if t.id not in existing:
                    db.add(SkillTool(skill_id=skill.id, tool_id=t.id, is_enabled=True))
        db.commit()
        log.infox("Route-building skill geseed", skill_id=skill.id)
    except Exception as exc:  # noqa: BLE001 — never block boot
        log.warningx("Route-building skill seed mislukt", error=str(exc))


async def ensure_message_steps_column(db: Session) -> None:
    """JSON column holding the agent's running commentary (narration + tool steps)
    for an assistant message, so the step thread survives a reload. Idempotent."""
    inspector = inspect(db.bind)
    try:
        cols = {c["name"] for c in inspector.get_columns("assistant_thread_messages")}
    except Exception:
        return
    if "steps" not in cols:
        db.execute(text("ALTER TABLE assistant_thread_messages ADD COLUMN steps JSON"))
        db.commit()


async def ensure_provider_admin_key_column(db: Session) -> None:
    """Encrypted per-provider Admin/usage key (for the provider's billing/usage
    API — e.g. OpenAI/Anthropic org usage & cost). Idempotent; mirrors the
    api_key_encrypted column. create_all() does not alter existing tables."""
    inspector = inspect(db.bind)
    try:
        cols = {c["name"] for c in inspector.get_columns("providers")}
    except Exception:
        return
    if "admin_api_key_encrypted" not in cols:
        db.execute(text("ALTER TABLE providers ADD COLUMN admin_api_key_encrypted TEXT"))
        db.commit()


async def ensure_provider_model_web_search_column(db: Session) -> None:
    """Per-model override for native web search support (None → curated default).
    Idempotent; create_all() does not alter existing tables."""
    inspector = inspect(db.bind)
    try:
        cols = {c["name"] for c in inspector.get_columns("provider_models")}
    except Exception:
        return
    if "supports_web_search" not in cols:
        db.execute(text("ALTER TABLE provider_models ADD COLUMN supports_web_search BOOLEAN"))
        db.commit()


async def ensure_provider_model_extra_guidance_column(db: Session) -> None:
    """Per-model flag: append the 'extra guidance' instruction block for
    less-capable models. Idempotent; create_all() does not alter existing tables."""
    inspector = inspect(db.bind)
    try:
        cols = {c["name"] for c in inspector.get_columns("provider_models")}
    except Exception:
        return
    if "needs_extra_guidance" not in cols:
        db.execute(text("ALTER TABLE provider_models ADD COLUMN needs_extra_guidance BOOLEAN"))
        db.commit()


async def ensure_legacy_routing_slots_removed(db: Session) -> None:
    """Drop capability-assignment rows for slots that no longer exist
    (chat.router / chat.final_answer — removed with the single-agent merge;
    the planner writes the answers). A stale row only misleads operators into
    configuring a model that is never used. chat.memory_decision stays: it is
    a real optional slot (assigned → that model decides memory retrieval;
    empty → the decision step is off). Idempotent."""
    try:
        db.execute(text(
            "DELETE FROM capability_assignments "
            "WHERE slot IN ('chat.router', 'chat.final_answer', 'meeting.profile_generator')"
        ))
        db.commit()
    except Exception:
        db.rollback()


async def ensure_provider_model_prompt_mode_column(db: Session) -> None:
    """Per-model planner prompt mode: 'full' | 'light' | NULL → auto (light when
    local). Idempotent; create_all() does not alter existing tables."""
    inspector = inspect(db.bind)
    try:
        cols = {c["name"] for c in inspector.get_columns("provider_models")}
    except Exception:
        return
    if "prompt_mode" not in cols:
        db.execute(text("ALTER TABLE provider_models ADD COLUMN prompt_mode VARCHAR(16)"))
        db.commit()


async def ensure_provider_model_num_parallel_column(db: Session) -> None:
    """Per-model concurrent-turn threshold for the local-model queue indicator
    (match OLLAMA_NUM_PARALLEL). Idempotent."""
    inspector = inspect(db.bind)
    try:
        cols = {c["name"] for c in inspector.get_columns("provider_models")}
    except Exception:
        return
    if "num_parallel" not in cols:
        db.execute(text("ALTER TABLE provider_models ADD COLUMN num_parallel INTEGER"))
        db.commit()


async def ensure_provider_model_vision_column(db: Session) -> None:
    """Per-model override for vision/image input (None → curated default).
    Idempotent; create_all() does not alter existing tables."""
    inspector = inspect(db.bind)
    try:
        cols = {c["name"] for c in inspector.get_columns("provider_models")}
    except Exception:
        return
    if "supports_vision" not in cols:
        db.execute(text("ALTER TABLE provider_models ADD COLUMN supports_vision BOOLEAN"))
        db.commit()


async def ensure_meeting_profile_action_policy_column(db: Session) -> None:
    """JSON column holding the meeting-driven-actions (#9) policy on a meeting
    profile (enabled/allowed_actions/allowed_tools/autonomy/triggers/budget).
    Idempotent; create_all() does not alter existing tables."""
    inspector = inspect(db.bind)
    try:
        cols = {c["name"] for c in inspector.get_columns("meeting_profiles")}
    except Exception:
        return
    if "action_policy" not in cols:
        db.execute(text("ALTER TABLE meeting_profiles ADD COLUMN action_policy JSON"))
        db.commit()


async def ensure_transfer_schedule_columns(db: Session) -> None:
    """Per-route cron schedule + last-run timestamp on transfer_records. Idempotent."""
    inspector = inspect(db.bind)
    try:
        cols = {c["name"] for c in inspector.get_columns("transfer_records")}
    except Exception:
        return
    if "schedule_cron" not in cols:
        db.execute(text("ALTER TABLE transfer_records ADD COLUMN schedule_cron VARCHAR(120)"))
    if "last_run_at" not in cols:
        db.execute(text("ALTER TABLE transfer_records ADD COLUMN last_run_at DATETIME"))
    db.commit()


async def ensure_system_cognition_embedding_columns(db: Session) -> None:
    """
    SQLAlchemy create_all() does not alter existing tables.
    This makes local/dev DB upgrades idempotent without needing Alembic yet.
    """
    inspector = inspect(db.bind)

    table_columns = {
        "system_memories": {
            "embedding": "JSON",
            "embedding_model": "VARCHAR(120)",
            "embedding_hash": "VARCHAR(64)",
            "embedding_updated_at": "VARCHAR(64)",
        },
        "system_beliefs": {
            "embedding": "JSON",
            "embedding_model": "VARCHAR(120)",
            "embedding_hash": "VARCHAR(64)",
            "embedding_updated_at": "VARCHAR(64)",
        },
    }

    for table_name, columns in table_columns.items():
        existing_columns = {column["name"] for column in inspector.get_columns(table_name)}

        for column_name, column_type in columns.items():
            if column_name in existing_columns:
                continue

            db.execute(
                text(
                    f"ALTER TABLE {table_name} "
                    f"ADD COLUMN {column_name} {column_type}"
                )
            )

    db.commit()


def _has_openai_key() -> bool:
    from services.providers.openai_key import registry_openai_api_key
    return bool((registry_openai_api_key() or "").strip())


async def bootstrap_system_cognition_embeddings(db: Session) -> None:
    """
    One-shot/idempotent embedding backfill.

    Enable manually with:
      BOOTSTRAP_SYSTEM_COGNITION_EMBEDDINGS=true

    Existing rows with embeddings are skipped.
    """
    if not bool(getattr(settings, "BOOTSTRAP_SYSTEM_COGNITION_EMBEDDINGS", False)):
        return

    if not _has_openai_key():
        raise RuntimeError(
            "BOOTSTRAP_SYSTEM_COGNITION_EMBEDDINGS=true but no OpenAI provider with "
            "an API key is registered."
        )

    from services.openai_service import OpenAIResponsesService
    from repository.system_cognition.memory_repository import MemoryRepository
    from repository.system_cognition.belief_repository import BeliefRepository
    from services.system_cognition.system_embedding_service import SystemEmbeddingService

    openai = OpenAIResponsesService()  # OpenAI key resolved lazily from the registry
    embedding_service = SystemEmbeddingService(openai_service=openai)
    memory_repo = MemoryRepository()
    belief_repo = BeliefRepository()

    batch_size = int(getattr(settings, "SYSTEM_COGNITION_EMBEDDING_BATCH_SIZE", 64))
    max_batches = int(getattr(settings, "BOOTSTRAP_SYSTEM_COGNITION_EMBEDDING_MAX_BATCHES", 100))

    for _ in range(max_batches):
        memories = await memory_repo.records_missing_embeddings(limit=batch_size)
        if not memories:
            break

        texts = [embedding_service.memory_text(memory) for memory in memories]
        embedded_items = embedding_service.embed_batch(texts)

        for memory, embedded in zip(memories, embedded_items):
            await memory_repo.update_embedding(
                memory_id=memory["id"],
                embedding=embedded["embedding"],
                embedding_model=embedded["embedding_model"],
                embedding_hash=embedded["embedding_hash"],
                embedding_updated_at=embedded["embedding_updated_at"],
            )

    for _ in range(max_batches):
        beliefs = await belief_repo.records_missing_embeddings(limit=batch_size)
        if not beliefs:
            break

        texts = [embedding_service.belief_text(belief) for belief in beliefs]
        embedded_items = embedding_service.embed_batch(texts)

        for belief, embedded in zip(beliefs, embedded_items):
            await belief_repo.update_embedding(
                belief_id=belief["id"],
                embedding=embedded["embedding"],
                embedding_model=embedded["embedding_model"],
                embedding_hash=embedded["embedding_hash"],
                embedding_updated_at=embedded["embedding_updated_at"],
            )


# ── Fresh-install bootstrap of defaults (idempotent, only-if-missing) ─────────
# A clean DB (a new deploy via the setup wizard) otherwise has no Builtin tool
# server, no system-skill contracts and no agent — so the app is unusable. These
# create the minimum needed WITHOUT reintroducing catalog seeding: each only adds
# what is missing and never edits or overwrites existing rows.

async def ensure_builtin_mcp_server(db: Session) -> None:
    """Ensure the always-on 'Builtin' MCP server row exists (server_type=builtin).
    ensure_builtin_tools_synced needs it to populate the builtin tool set; on a fresh
    DB it's absent, leaving the agent with zero always-on tools. Idempotent."""
    try:
        from datetime import datetime, timezone
        from models.mcp_server import MCPServer
        srv = db.query(MCPServer).filter(MCPServer.name == "Builtin").first()
        if srv is None:
            now = datetime.now(timezone.utc)
            srv = MCPServer(
                name="Builtin",
                slug="builtin",
                description="Always-on built-in tools (shell, files, pdf, text store, …).",
                server_type="builtin",
                is_enabled=True,
                created_at=now,
                updated_at=now,
            )
            db.add(srv)
            db.commit()
            log.infox("Builtin MCP server aangemaakt (fresh install)", server_id=srv.id)
        elif not srv.is_enabled:
            srv.is_enabled = True
            db.commit()
            log.infox("Builtin MCP server opnieuw ingeschakeld")
    except Exception as exc:  # noqa: BLE001 — never block boot
        log.warningx("Builtin MCP server ensure mislukt", error=str(exc))


async def ensure_system_skills(db: Session) -> None:
    """Create the code-authoritative system/runtime skill rows if missing. Their
    instructions come from code (system_specs/skills + skill_override), so the rows
    only carry name/flags; the loader overrides the content. Without them
    get_system_skills() is empty and the orchestrator contracts never load on a fresh
    DB. Idempotent: only adds missing names, never edits an existing row."""
    try:
        from models.skill import Skill
        from services.assistants.runtime.system_skills import SYSTEM_SKILL_NAMES, _DESCRIPTIONS
        existing = {row[0] for row in db.query(Skill.name).all()}
        created = 0
        for name in sorted(SYSTEM_SKILL_NAMES):
            if name in existing:
                continue
            is_runtime = name.startswith("runtime_")
            db.add(Skill(
                name=name,
                display_name=name.replace("orchestrator_", "").replace("_", " ").strip().capitalize(),
                description=_DESCRIPTIONS.get(name, ""),
                instructions="",  # code-authoritative; the loader overrides this
                is_system=not is_runtime,
                is_runtime=is_runtime,
                is_enabled=True,
                priority=10,
                source="builtin",
            ))
            created += 1
        if created:
            db.commit()
            log.infox("System/runtime skills aangemaakt (fresh install)", count=created)
    except Exception as exc:  # noqa: BLE001 — never block boot
        log.warningx("System skills ensure mislukt", error=str(exc))


_DEFAULT_AGENT_INSTRUCTION = (
    "You are ND3X, the assistant for this workspace. Fulfil the user's request end to "
    "end using the skills and tools you are given. Be accurate and concise; never claim "
    "a create/update/delete/save/export succeeded unless the tool call actually did."
)


async def ensure_default_assistant(db: Session) -> None:
    """Create a default planner agent on a fresh install so the workspace is usable out
    of the box. Idempotent: only when there is NO assistant at all — never clobbers a
    user's own agent(s)."""
    try:
        from datetime import datetime, timezone
        from models.assistant import Assistant
        from services.assistants.runtime.system_assistants import schema_for_type
        if db.query(Assistant).first() is not None:
            return
        now = datetime.now(timezone.utc)
        agent = Assistant(
            name="ND3X",
            description="Your ND3X assistant.",
            instruction=_DEFAULT_AGENT_INSTRUCTION,
            schema=schema_for_type("planner") or {},
            assistant_type="planner",
            routing_tags=[],
            model=None,
            priority=100,
            is_router_selectable=True,
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        db.add(agent)
        db.commit()
        log.infox("Default agent aangemaakt (fresh install)", assistant_id=agent.id)
    except Exception as exc:  # noqa: BLE001 — never block boot
        log.warningx("Default agent ensure mislukt", error=str(exc))


async def migrate_org_routing_to_project_routing(db: Session) -> None:
    """Eenmalig (vlag routing_project_migration_v1): routing is een PROJECT-
    instelling zonder standaard — er bestaat geen org-fallback meer voor
    chat-slots. Zodat bestaande projecten niet stilvallen krijgt elk project
    de op dat moment geldende org-toewijzing als EIGEN projectkeuze
    gekopieerd (alleen chat-capability slots, alleen waar het project zelf
    nog niets heeft, en alleen binnen een eventuele projectmodel-subset).
    Nieuwe projecten starten bewust leeg: elk project kiest z'n eigen
    modellen in AI Models → Routing."""
    from models.application_settings import ApplicationSetting
    from models.assistant_thread import AssistantProjectModel
    from models.provider import CapabilityAssignment, ProviderModel
    from models.tenancy import ProjectModel, ProjectRouting

    FLAG = "routing_project_migration_v1"
    try:
        if db.query(ApplicationSetting).filter(ApplicationSetting.key == FLAG).first():
            return
        chat_assignments = [
            (a.slot, int(a.provider_model_id))
            for a in db.query(CapabilityAssignment).all()
            if a.provider_model_id is not None
            and (m := db.get(ProviderModel, a.provider_model_id)) is not None
            and m.capability == "chat"
        ]
        seeded = 0
        if chat_assignments:
            projects = db.query(AssistantProjectModel).filter(
                AssistantProjectModel.is_archived.is_(False)).all()
            for p in projects:
                subset = {int(r.provider_model_id) for r in
                          db.query(ProjectModel).filter(ProjectModel.project_id == p.id).all()}
                existing = {r.slot for r in
                            db.query(ProjectRouting).filter(ProjectRouting.project_id == p.id).all()}
                for slot, model_pk in chat_assignments:
                    if slot in existing:
                        continue
                    if subset and model_pk not in subset:
                        continue
                    db.add(ProjectRouting(project_id=p.id, slot=slot, provider_model_id=model_pk))
                    seeded += 1
        db.add(ApplicationSetting(key=FLAG, value="done"))
        db.commit()
        if seeded:
            log.infox("Org-routing naar projectrouting gemigreerd", rows=seeded)
    except Exception as exc:  # noqa: BLE001 — migratie mag de boot niet breken
        db.rollback()
        log.warningx("Routing-projectmigratie overgeslagen", error=str(exc)[:300])


async def run_bootstrap(db: Session) -> None:
    # Generic add-only schema reconciliation: bring an older database up to the
    # current models (missing columns on existing tables) before anything reads
    # them. create_all() already handled brand-new tables. The hand-written
    # ensure_*_column helpers below are now redundant for add-only changes but
    # kept (idempotent) for clarity/history.
    from db.schema_reconciler import reconcile_schema
    reconcile_schema(db)
    # Multi-tenancy phase 1: default org + memberships + org_id backfill (idempotent).
    await ensure_default_organization(db)
    await ensure_personal_projects(db)
    # Phase 7: legacy chat-folder projects → categories (dry-run unless
    # FOLDER_PROJECT_MIGRATION_APPLY=true).
    await migrate_folder_projects_to_categories(db)
    # Phase 7 follow-up: attribute thread-scoped cognition to its origin project.
    await backfill_cognition_project_ids(db)
    await ensure_user_roles_column(db)
    await ensure_message_important_column(db)
    await ensure_message_steps_column(db)
    await ensure_provider_admin_key_column(db)
    await ensure_provider_model_web_search_column(db)
    await ensure_provider_model_extra_guidance_column(db)
    await ensure_provider_model_prompt_mode_column(db)
    await ensure_provider_model_vision_column(db)
    await ensure_provider_model_num_parallel_column(db)
    await ensure_legacy_routing_slots_removed(db)
    # Routing = projectinstelling zonder standaard: eenmalige kopie van de
    # org-toewijzingen naar elk bestaand project (vlag-gestuurd).
    await migrate_org_routing_to_project_routing(db)
    await ensure_meeting_profile_action_policy_column(db)
    await ensure_transfer_schedule_columns(db)
    await ensure_system_cognition_embedding_columns(db)
    await bootstrap_system_cognition_embeddings(db)
    # LLM runtime behaviour toggles (prompt caching, OpenAI server-side session) so they
    # exist with the intended defaults and show up in the AI Models UI.
    from services.llm_runtime_settings import ensure_seeded as ensure_llm_runtime_settings
    ensure_llm_runtime_settings(db)
    # Seed the full DB-backed configuration registry so every setting shows up in
    # the settings UI with its current default.
    from services.app_settings_registry import seed_all as seed_app_settings
    seed_app_settings(db)
    # Fresh-install: make sure the Builtin MCP server exists so its tools can sync,
    # then keep the always-on builtin tool set populated (shell, files, pdf, …).
    await ensure_builtin_mcp_server(db)
    await ensure_builtin_tools_synced(db)
    # Seed the route-building skill (links the transfer_* tools) after the sync.
    await ensure_route_building_skill(db)
    # Seed the workflow-building skill (links the workflow__* tools) likewise.
    await ensure_workflow_building_skill(db)
    # Fresh-install defaults: the system-skill contracts + a default agent, so a clean
    # DB is usable out of the box. Only-if-missing — never clobbers a curated DB.
    await ensure_system_skills(db)
    await ensure_default_assistant(db)
    # Register any runtime-defined (tier-2) transfer connector types into the live registry.
    try:
        from services.transfer.transfer_service import TransferService
        n = TransferService(db).load_connector_defs()
        if n:
            log.infox("Custom transfer connectors geladen", count=n)
    except Exception as exc:  # noqa: BLE001 — never block boot
        log.warningx("Custom transfer connectors laden mislukt", error=str(exc))

    # Surface workflow operations whose pinned model override no longer resolves
    # to a registered chat model (e.g. after a model-id rename). Report-only.
    try:
        from services.workflows.workflow_model_audit import log_stale_model_overrides
        log_stale_model_overrides(db)
    except Exception as exc:  # noqa: BLE001 — never block boot
        log.warningx("workflow_model_audit_failed", error=str(exc))

    # Fail workflow runs orphaned by a previous process (restart mid-run). Runs
    # before the WorkflowWorker starts, so nothing live is touched.
    try:
        from services.workflows.workflow_run_recovery import recover_orphaned_runs
        recover_orphaned_runs(db)
    except Exception as exc:  # noqa: BLE001 — never block boot
        log.warningx("workflow_run_recovery_failed", error=str(exc))

    # Reload the persisted background-task list into the in-memory registry;
    # tasks still marked "running" were interrupted by this restart and become
    # error (unacknowledged, so the owner thread is notified next turn).
    try:
        from services.builtin.tools.background_tasks import restore_persisted_tasks
        restore_persisted_tasks(db)
    except Exception as exc:  # noqa: BLE001 — never block boot
        log.warningx("background_task_restore_failed", error=str(exc))
