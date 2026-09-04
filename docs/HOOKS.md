# Hooks — pluggable long-term memory (and anything else)

ND3X used to carry its own memory: **System Cognition** extracted memories and
beliefs from every turn, ran a curiosity/research pipeline in the background,
embedded everything, and injected what it thought was relevant back into the
prompt. That is gone.

The reason is that it was *embedded*. It was ND3X's memory, in ND3X's schema,
with ND3X's retrieval policy, and it cost a model call per turn to decide
whether to even look. If you already run an organisational memory — HiveMind /
Nectar, a vector store, a wiki, a graph — you had two memories that did not know
about each other.

So memory moved **out**, behind hooks. ND3X now remembers nothing across threads
on its own; it asks whatever you hang on the hook, and hands finished turns back
so your store can decide what to keep. Hang nothing on it and ND3X simply has no
long-term memory — which is a valid, cheaper configuration.

## The two events

| Event | When | ND3X waits? | What the output does |
|---|---|---|---|
| `UserPromptSubmit` | before a turn is planned | **yes** (bounded by the timeout) | prepended to the turn's context |
| `TurnEnd` | after a turn is answered | no — fire-and-forget | discarded |

`UserPromptSubmit` is the recall half, `TurnEnd` is the write half. They are
independent: a read-only memory only needs the first, an archive only the second.

Marking a message **important** in the chat re-fires `TurnEnd` for that turn with
`"important": true`, so a backend can weight an explicit "remember this".

## The contract

Both kinds get the same JSON payload and may answer with plain text or JSON.

**`command`** — the payload is written to the process's **stdin**; its **stdout**
is the answer. A non-zero exit code is a failure and stderr is kept as the error.

**`http`** — the payload is **POSTed** as a JSON body to `url` (with any configured
headers, which is where an auth token goes). A 4xx/5xx is a failure.

Payload for `UserPromptSubmit`:

```json
{ "event": "UserPromptSubmit", "prompt": "…", "thread_id": "…",
  "project_id": "…", "org_id": 1, "turn_id": 3 }
```

Payload for `TurnEnd` — same, plus `question` and `answer` (and `important` when
the user flagged the message), minus `prompt`.

The reply may be plain text (used as-is) or a JSON object, in which case the
first of `context` / `output` / `text` / `content` is used. That means a script
which simply `curl`s a JSON recall endpoint works without any glue:

```json
{ "context": "Nick deployt via ./deploy-nd3x.sh update; images op :latest." }
```

## Settings

- **timeout_seconds** (default 10) — hard bound. A `UserPromptSubmit` hook is on
  the critical path of every turn, so keep it short.
- **on_error** — `ignore` (default): a failing hook is skipped and the turn runs
  without that context. `fail`: the turn is aborted. Only use `fail` for context
  that is genuinely non-optional (policy, compliance); a memory backend going
  down should degrade the answer, not stop it.
- **position** — run order within one event; outputs are concatenated in order.
- **project_id** — a hook belongs to a project, or to the whole org when left
  empty. A project sees its own hooks **plus** the org-wide ones.

Output is capped at 100 000 characters per hook and truncated with a marker —
context is charged per token on every single turn.

## Example: HiveMind / Nectar recall

A `UserPromptSubmit` command hook, the same shape as the Claude Code hook:

```bash
curl -s -X POST http://192.168.2.15:8642/recall \
     -H 'Content-Type: application/json' \
     -H "Authorization: Bearer $NECTAR_TOKEN" \
     --data @-
```

stdin carries the prompt, the endpoint answers `{"context": "…"}`, and that text
lands in the turn. The same endpoint as an `http` hook needs no shell at all —
set `url` and put the token in `headers`.

And the write half, a `TurnEnd` hook:

```bash
curl -s -X POST http://192.168.2.15:8642/remember \
     -H 'Content-Type: application/json' --data @-
```

## Operating them

Hooks live under the **Hooks** tile (admin-only to write, since a hook is code
ND3X will execute). Each row shows its last run — status, duration and error —
and **Test** fires it with a sample payload and shows exactly what came back,
including the payload it was handed. Use it before trusting a hook in a live turn.

A `command` hook runs **inside the API container** with the API's privileges, so
it can reach anything that container can reach (the LAN, `192.168.2.15`, mounted
volumes) and nothing it cannot. Only admins can create one; treat that permission
as equivalent to shell access.

## Migrating off the old System Cognition

The `system_memories`, `system_beliefs` and `system_curiosity_jobs` tables are no
longer read or written. Export them before dropping:

```bash
python scripts/export_system_cognition.py --sqlite db/nd3x.dev.db -o cognition-export.json
python scripts/export_system_cognition.py --url "<db-url>"        -o cognition-export.json
```

The JSON is one object per table with the columns intact (embeddings skipped
unless you pass `--with-embeddings`) — feed it into whatever store you hang on
the hook. Then apply `db/migrations/20260904_drop_system_cognition.sql`.

The `chat.memory_decision` routing slot is removed too; the bootstrap clears any
stale assignment. `chat.cognition` **stays** — it was never only for cognition,
it is the background/secondary reasoning slot the AI wizards and compaction use.
