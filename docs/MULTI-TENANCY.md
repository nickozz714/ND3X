# Multi-tenancy — design (v1, for review)

Goal: ND3X professionally deployable for multiple **fully separated organizations**.
Inside an org: **teams**, **projects** with cross-team members, and per-project
**skill/tool grants** that are enforced in every session.

Current state (verified 2026-08): every domain table is global — no `org_id`, and
almost nothing has an owner column. Identity = `users` (email + argon2 + roles JSON,
JWT HS256). Migrations = `create_all` + an add-only schema reconciler at boot.
The `/api/main/ask*` chat endpoints carry **no auth** today — closing that is part
of phase 2 regardless of tenancy.

## 1. Core entities (new tables)

```
organizations      id, name, slug (unique), is_active, created_at
org_memberships    id, org_id FK, user_id FK, role: owner|admin|member   (unique org+user)
teams              id, org_id FK, name, description                      (unique org+name)
team_memberships   id, team_id FK, user_id FK, role: lead|member         (unique team+user)
org_invites        id, org_id FK, email, role, token (unique), expires_at, accepted_at
```

- `users` stays **global identity** (one login, member of multiple orgs). The JWT
  gets an `org` claim = the active org; an org-switcher changes it (re-issue token).
- Org roles replace global roles for org-scoped actions; the existing
  `Admin/Expert/User` roles remain only for server operations (setup, providers-infra).

## 2. Projects — promote what exists

`assistant_projects` (today: a thread-grouping) becomes THE project:

```
assistant_projects   + org_id FK, + description, + status (active|archived), + created_by
project_members      id, project_id FK, user_id FK, role: lead|member      (unique proj+user)
                     — any org member, so cross-team by construction
project_skills       project_id FK, skill_id FK        (grant)
project_tools        project_id FK, tool_id FK         (grant)
```

**Enforcement in sessions:** a thread belongs to a project (already true). When a
run starts in project P:
- the skill catalog offered to the agent = P's `project_skills` (∩ enabled) — plugs
  into the existing `allowed_skills` filter in the pipeline runner;
- the toolset exposed (planner + MCP gateway) = P's `project_tools` (∩ enabled);
- no project ⇒ org-default behaviour (configurable: everything vs. nothing).
Board sprints (task #9) later reuse the same grants: an agent session for a sprint
inherits the project's capability set.

## 3. Scoping existing data

Add `org_id` (nullable at first) to every domain table from the inventory —
assistants, threads/messages, skills(+files), tools, mcp_servers(+auth), workflows
(+runs), providers(+models), capability_assignments (slot becomes unique **per org**
→ per-org routing + per-org API keys + per-org budgets), board_item (+ project_id),
secrets, text_docs/chunks, token_usage, usage_budget (per org), meeting_profiles,
system_memories/beliefs/curiosity, audit_trace_events, notification_recipients,
mail_settings, fabric_data_agents, repositories, slash_commands, prompt_variables,
transfer_* .

Stays global: `users`, `log_entries` (server log), server-level
`application_settings` (org-level settings get an `org_id` + composite unique key).
PM + KeyVault HTTP surfaces proxy an external MCP server → scoped at that boundary
in a later phase (the native `secrets` table is scoped normally).

## 4. Request context & enforcement

- `require_user` → extended to `OrgContext { user_id, email, org_id, org_role }`
  resolved from the JWT `org` claim + membership check. One dependency, injected
  in every router.
- Services receive the context (or org_id) explicitly; queries filter on it.
  Rollout per domain (phase order below) rather than a big-bang scoped session.
- `/api/main/ask*` gets `require_user` + org stamping of the created thread.

## 5. Migration path (safe, phased)

1. **Foundation** — new tables via `create_all`; nullable `org_id` columns land via
   the boot reconciler; a bootstrap step creates the **Default Organization**,
   backfills every existing row to it and makes existing users owner/members.
   Nothing changes functionally.
2. **Identity & chat core** — JWT org claim + OrgContext; auth on ask endpoints;
   org filtering on threads/projects/messages/board/cognition/usage.
3. **Configuration domain** — assistants, skills, tools, MCP servers, workflows,
   providers + routing + budgets per org.
4. **Projects & grants** — members, project_skills/project_tools, session
   enforcement (allowed_skills/tools), project management UI.
5. **Org admin FE** — Users page becomes Organization: orgs/teams/members/invites,
   org-switcher in the shell topbar, project screens with grant pickers.

Each phase ships green (backfilled default org keeps single-org installs behaving
exactly as today) — an install that never adds a second org notices nothing.

## 6. Project = workspace (revision after phase-5 feedback)

A project is not a grants-label but the WORKING ENVIRONMENT. Switching project
switches everything you see.

- **Project-owned content**: chats/threads (already), meetings, board items,
  workflows (+runs), transfers, repositories, documents/text docs. Each gets a
  `project_id`; lists filter on the ACTIVE project (NULL = org-shared/legacy);
  creates stamp it.
- **Active-project context**: the FE sends `X-ND3X-Project` on every request
  (chosen in the topbar switcher, persisted). A `require_project` dependency
  resolves it (membership via the org; project must belong to the org).
- **Catalog vs. project-owned capabilities**: skills/tools/MCP servers with
  `project_id IS NULL` are the org catalog — ASSIGNED to projects via the
  existing grants. Rows WITH a project_id are project-owned (created inside the
  project, invisible elsewhere). Session capability set = grants ∪ project-owned
  ∪ system. AI-model choice per project: a project may pin models (later:
  per-project routing overrides).
- **Server Files**: filesystem browser gets a per-project subtree (root/<project>)
  — separate iteration.

Rollout per domain: board + workflows first, then transfers/repos/docs/meetings,
then project-owned capability creation UIs.

## 7. Chat categories & project-bound cognition (design, to build carefully)

Problem: `assistant_projects` was double-used — as the workspace project AND as
the chat sidebar's thread grouping. The sidebar must not offer "projects";
the topbar switcher owns which project you are in.

- **Chat sidebar shows ONLY the active project's threads.** The project picker
  disappears from the sidebar entirely.
- **New entity `thread_categories`** (id, project_id FK, name, position,
  created_by): user-defined SUB-CATEGORIES within a project to organise chats.
  `assistant_threads.category_id` (nullable FK). Sidebar = category groups
  (collapsible) + uncategorised; drag/move thread between categories; CRUD
  inline (rename/delete keeps threads, clears category_id).
- **Migration**: existing non-personal "projects" that were used as chat folders
  and have NO workspace content of their own (no board/workflow/repo rows) are
  CONVERTED into categories inside the owner's personal project, and their
  threads follow. Workspace projects stay projects. Deterministic + idempotent,
  dry-run logging first.
- **Cognition per project**: system_memories/beliefs/curiosity queries filter on
  the ACTIVE project (they already carry project_id); recording stamps it from
  the run payload. System Cognition UI drops its own project picker and follows
  the workspace.
- Rollout: (1) schema + backfill, (2) thread routes filter by active project +
  category CRUD, (3) sidebar rebuild, (4) cognition filter + stamping, (5)
  migration of folder-projects → categories.

Status (2026-08-07): steps 1–5 implemented. The ask endpoints stamp the ACTIVE
project on new threads (X-ND3X-Project, personal fallback), cognition listings
default to the active project (`project_id=all` lifts the filter), and the
folder-project migration runs DRY-RUN at boot until
`FOLDER_PROJECT_MIGRATION_APPLY=true` is set.

Amendment (2026-08-07): personal workspaces (domain=personal) are NOT projects —
`/orgs/projects` excludes them entirely; the switcher pins a "Persoonlijk" entry
from `personal_project_id` in `/orgs/me`. Deleting a personal project is refused.

## 8. Teams with teeth (design, to review)

Findings (2026-08): `teams`/`team_memberships` exist but NOTHING consumes them.
Deeper: `project_members` itself is only used to resolve the personal project —
any org member can open any org project (require_project checks org only), so
"membership" is informational. Threads/board items carry no owner either. For
teams to mean anything, project access must become a real model first.

- **8a. Project access model** (prerequisite): `assistant_projects.visibility:
  "org" | "restricted"` (default org = today's open behaviour, so nothing
  changes until a project is restricted). For restricted projects,
  `require_project` demands effective membership; `/orgs/projects` and the
  switcher show them only to effective members (admins keep seeing all in
  admin). Personal workspaces stay implicit (owner only).
- **8b. Team → project assignment** (the point of teams): `project_teams`
  (project_id FK, team_id FK, role lead|member, unique pair). **Effective
  membership = project_members ∪ members of assigned teams.** One resolver
  (`tenancy_service.effective_project_member_ids / is_effective_member`) used
  by require_project, the listing and the grants UI. Joining a team instantly
  grants its projects; leaving loses them (no copies, always resolved live).
- **8c. Team as notification recipient** (small, independent): workflow/agent
  notification recipients accept `team:<id>` — resolved to member emails at
  send time (workflow_executor already templates recipients).
- Later, explicitly out of v1: team-based capability grants (per-team skill
  defaults), team-assigned board items, team spaces.

Rollout v1 = 8a + 8b (schema via reconciler, resolver + enforcement + admin
API/GUI: teams-picker in project detail, visibility toggle), 8c as a follow-up.
Backward-safe: every existing project stays visibility=org.

## Project-scoping batch (2026-08-08)

Fase 6/7-patroon toegepast (default-open: rij mét project_id hoort bij dat
project; project_id NULL = org-breed; stempeling met het actieve project bij
aanmaken; LLM-tool-paden stempelen/filteren via de routing-contextvar):

- **Meeting Profiles, Mail Settings, Notification Recipients**: project_id +
  gescopede service/repository; projectspecifieke actieve mailinstelling wint
  boven de org-brede. Interne callers (mailer/notifier, import/export) blijven
  bewust ongescoped.
- **Text-docs (Documenten + Server Files)**: ingest stempelt org+project;
  `/ui/text/files` filtert op project. Beslissing: LOGISCHE scoping via de
  doc-rij, geen fysieke per-project submap — bestaande pad-lookups blijven
  intact en bestanden zonder doc-rij blijven org-breed zichtbaar.
- **PDF Templates**: fysieke projectlaag in `_projects/<project_id>/`;
  org-templates overal bruikbaar, projecttemplate wint bij naamconflict (ook
  in render en de LLM-tool).
- **KeyVault (secrets)**: project_id scopet ZICHTBAARHEID/bruikbaarheid
  (lijst, tool-listing, workflow-placeholderresolutie). Naam blijft globaal
  uniek (bestaande unique-constraint; SQLite kan die niet zonder rebuild
  aanpassen) — dus geen naam-shadowing per project.
- **Fabric Data Agents**: project_id op de agent; admin-CRUD stempelt met het
  actieve project, het planner-manifest en de query-tool filteren op het
  project van de run.
- **Builtins / application_settings**: BEWUST niet project-gescoped — dit is
  systeem-/orgconfiguratie (cache, budgetten, gedragstoggles). Admin-only via
  de bestaande gates; een projectlaag zou hier config-drift veroorzaken.

## MCP Servers / Tools / Skills gelaagd (2026-08-08)

Zelfde governance als AI-modellen: de ORGANISATIE bepaalt het aanbod, het
PROJECT kiest daaruit — en mag daarnaast eigen alternatieven voeren.

- **MCP-servers**: org-servers hebben project_id NULL; een in projectcontext
  aangemaakte server is PROJECTEIGEN (alleen daar zichtbaar/bruikbaar).
  Selectie per project via `project_mcp_servers` (GET/PUT
  /orgs/projects/{id}/mcp-servers, admin): geen rijen = het volledige
  org-aanbod (default-open); met rijen alleen die subset + de eigen servers.
- **Tools volgen hun server** (tools zijn servergebonden): de sync stempelt
  tool.project_id/org_id vanaf de server; de tool-lijst filtert via de server
  (projecteigen server ⇒ alleen dat project; org-server ⇒ alleen als hij in
  de selectie zit).
- **Skills**: in projectcontext aangemaakte skills zijn projecteigen;
  projecteigen skills van ANDERE projecten zijn in sessies onvoorwaardelijk
  uitgesloten (payload `_project_excluded_skills`, gehandhaafd in de
  pipeline naast de fase-4 grants).
- **Promotie project → org (admin)**: `POST /mcp-servers/{id}/promote`
  (server + al zijn tools worden org-breed) en `POST /skills/{id}/promote`
  (geweigerd zolang de skill tools van een projecteigen server gebruikt —
  eerst de server promoveren; volgorde servers → tools → skills).
- Follow-up (bewust nog niet): afdwinging op tool-DISPATCH-niveau (een org-
  skill die tools van een gedeselecteerde server aanroept faalt nu pas bij de
  serveraanroep zelf, niet vooraf in de catalogus).

## CRUD-gates + auditronde (2026-08-08)

Naast de lijstfilters is er nu een centrale SCHRIJF-gate
`tenancy_service.assert_asset_manageable(ctx, row_project_id, what)`: admins/
owners beheren alles; een gewoon lid beheert alleen PROJECTEIGEN rijen van zijn
actieve project — organisatie-brede rijen (project_id NULL) zijn voor leden
read-only. Toegepast op skills (update/delete/bulk/links), tools, MCP-servers
(update/delete/auth/sync), meeting profiles, mail settings en notification
recipients. Zonder deze gate kon een member org-brede assets verwijderen.

Verder in deze ronde afgedicht:
- **Workflows**: router-brede `require_user`; create/AI-generate stempelen
  org+project; runs erven het project van hun workflow en de executor zet de
  routing-contextvar voor de HELE run (secrets/routing/fabric/pdf/text-ingest
  gedragen zich nu ook in workflow-runs per project); update/delete/trigger
  gegate op project. LLM-tools `workflow__*`, `board_*`, `repo_*` draaien op de
  projectcontext van de run i.p.v. ongescoped.
- **Transfers**: `Host`, `Credential` en `Parameter` kregen `org_id`; de
  service filtert inclusief (eigen org + NULL) en stempelt bij create — voorheen
  lekten hosts/credentials (incl. koppelbare metadata) org-breed.
- **Prompt variables**: login vereist, schrijven admin-only (uitvoerbare code).
- **Assistants**: router-auth + admin-gates op schrijfroutes; `/full` was een
  ongefilterde publieke dump.
- **Serverlog `/logs`**: admin-only. **Audit-endpoints**: admin-only + optioneel
  per-project filter (thread→project). **Background-tasks-lijst**: gescoped op
  het actieve project.

### Bewust GLOBAAL / systeem (geen projectlaag)
- `application_settings` — platform-/orgconfiguratie (al vastgelegd).
- `shell_scripts` — server-/hostbeheer: uitvoerbare shell-macro's die als tools
  aan agents worden aangeboden. Dit is systeeminfrastructuur (net als de
  Shell-console), GEEN projectcontent; beheer hoort admin-only te zijn. (Er is
  nog geen aparte CRUD-router; wordt meegenomen wanneer die er komt.)

### Bekende FE-restpunten (laag risico, gedocumenteerd)
- Projectgescopede tiles (KeyVault, Board, Repositories, Server Files, Mail,
  Notificaties, Workflows, Prompt Variables, Fabric, Assistants) herladen hun
  data via de globale **page-reload bij projectwissel** (AppShell), niet via een
  eigen `activeProjectId`-effect. Correct zolang die reload de enige manier is
  om van project te wisselen; bij toekomstige in-place wissel moeten die tiles
  een `activeProjectId`-dependency krijgen.
- Enkele van die tiles tonen (nog) geen org/project-badge; de drie net
  aangepakte secties (mail, notificaties, meeting profiles) en AI Models/MCP/
  Skills tonen de scope wel.
- De playground-**terminal-WebSocket** valt buiten de `X-ND3X-Project`-header
  (browser-WS kan geen header zetten); auth loopt via het JWT-querytoken met
  een effectief-lidmaatschapscheck op het project in de backend.
