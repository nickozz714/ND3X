# Board Runner — LLM-driven, playground-scoped board workflow

The Board Runner turns the agent board into an autonomous work queue: a user (or
the agent) hangs a board item on a **playground** and gives it a **worker** (an
LLM model or the Claude Code CLI), sets its status, and a **run** — manual or
CRON-scheduled — picks it up, does the work **inside that playground**, and lets
the agent **close the loop on the board itself** (set the outcome status, spawn
follow-up items). Fully LLM-driven; no fixed per-item script.

It is built entirely on existing primitives (routing slots, `board_pull`,
`for_each`, the `claude_code` engine, WorkflowRun/CRON) plus a thin new layer, so
**every run is a normal WorkflowRun visible in workflow-runs**.

## The chain

```
Parent workflow "Board Runner"
  1. board_pull(status=todo, limit=N, claim=true)   → claims top-N ready items to 'doing'
  2. for_each(items) → child workflow               → one child run per item

Child workflow "Board Runner — worker"
  1. assistant op, execution.engine = "board_worker"
       • resolves the worker per item: item.worker override → board.worker slot
         (provider_type claude_code → the CLI engine; else the orchestrator + model)
       • runs the step IN the item's playground (set_active_playground) so the
         builtin shell + tool executes go into that container and through the
         data-egress-guard
       • injects the item context + the status contract into the prompt
       • the agent works against the acceptance and MUST finish by calling
         board__update(status=done|blocked, result=…) and, if more work is needed,
         board__create(follow-up todo items). Nothing is left in 'doing'.
```

## Per-item binding

`board_item` gained two columns (auto-added by the schema reconciler):

- `playground_id` — the playground the item is worked in. No playground → the
  step runs unbound (no guarded container shell; use for non-sandbox work).
- `worker` — the per-item worker override: an LLM model id, or `claude_code`
  (optionally `claude_code:<model>`). Blank → the project's **`board.worker`**
  routing slot. This is the routing-slot mechanism at item granularity; there is
  no named-agent catalogue.

Set them in the board GUI (playground dropdown + worker selector), via the
`board__create` / `board__update` tools, or the board API.

## Worker resolution

`capability_router.resolve_worker(db, override)`:

| override                 | engine        | model            |
|--------------------------|---------------|------------------|
| `claude_code`            | claude_code   | provider default |
| `claude_code:haiku`      | claude_code   | haiku            |
| `gpt-5.4-mini` (any id)  | orchestrator  | that model       |
| _(blank)_ → `board.worker` slot | from the slot's provider_type | slot model |

No slot assigned **and** no item override → the item is refused with a clear
error (the assignment IS the configuration — no silent default).

## Security (why the playground matters)

When the worker is the Claude Code CLI, the step runs `nd3x_only` (its native
tools are hard-disabled; only the ND3X gateway tools + WebSearch) and the gateway
exposes the guarded `system__shell_exec` because the step is playground-bound —
so the CLI's only I/O path is the container behind the data-egress-guard. This is
the same isolation proven for the playground-bound chat (see PLAYGROUND.md): no
customer data leaks to the LLM.

## Create it

`POST /workflows/board-runner` (project-scoped) with optional body
`{status, limit, schedule_cron, ready_only, max_concurrency}` materialises the
parent + child workflows for the active project. In the GUI: the **Board Runner**
button on the Agent Board tile. Trigger the parent manually from Workflows, or set
`schedule_cron` to run it on a timer.
