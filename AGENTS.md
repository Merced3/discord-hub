# AGENTS.md — orientation for AI sessions

You are working on **discord-hub**, a standalone, always-on Discord bot
that is the *single* Discord connection for all of the owner's projects.
Other projects (socratic-partner, the teaching agent, etc.) contain **no**
Discord code — they talk to this hub over a local HTTP API.

## Living documentation & session logs (always do this)

Documentation is built *as the project evolves*, not as an afterthought.

1. **Know your destination doc:** While working, if you know which Markdown file
   should record your work (e.g., an active file in `docs/session-prompts/`),
   keep it updated as you go.
2. **If you don't know where to log, ask:** If no destination MD file is clear,
   ask the user where to record updates. If the user says "none", skip logging.
3. **Never edit the original prompt:** In `docs/session-prompts/*.md`, the
   session title and prompt form the top half of the file and are preserved
   verbatim for auditability. Only write in the updates section below it.
   Use `docs/session-prompts/_template.md` when creating a new session prompt.
   When a dedicated session actually begins executing a prompt, that session is
   responsible for filling in the current date (`YYYY-MM-DD`) in `**Date:**`
   and updating `**Status:**`.
4. **Update `docs/roadmap.md` when capabilities ship:** When a planned item or
   idea is implemented and verified, check it off in `docs/roadmap.md` and link
   to the session prompt(s) that built it.
5. **Record durable architectural decisions in `docs/decisions/`:** When a
   contract-level trade-off or architectural fork warrants a permanent record,
   add a numbered ADR (`NNNN-<slug>.md`) in `docs/decisions/`.
6. **Write the *why*, not just the *what*:** Assume the reader does not have
   this session's context. Record:
   - current status and what changed;
   - discoveries, forks in the road, and decisions made;
   - **intentional weirdness** — anything that looks unusual on purpose, and
     *why* it's that way, so future sessions or readers don't mistake it for a
     bug and "fix" it.

## Non-negotiable design principles

1. **The hub knows Discord, not conversations.** Routing messages is in
   scope. Conversation rules (e.g. "one chat at a time") belong to the
   consuming project. Never bake a project's policy into the hub.
2. **Projects stay Discord-agnostic.** If a change would require a
   consuming project to import `discord` or know what an "intents" is,
   the change is wrong. Push that knowledge into the hub.
3. **Everything is permission-gated.** The hub may *propose* changes to
   server structure, but never applies them without explicit confirmation
   from the owner. Thread deletion requires the channel's registration to
   opt in (`allow_thread_deletion`) plus per-deletion confirmation collected
   by the consumer (ADR 0004). The flag is declared intent, not caller
   authentication.
4. **Modularity over cleverness.** Features (messaging, voice, server
   caretaking) must be independently removable.
5. **Harness-embedded, not harness-supervised.** The hub installs the
   owner's automation-harness as a dependency and lets it own the
   long-running concerns: single-instance lock, graceful shutdown,
   persistent scheduling, structured logs, and status snapshots. The hub
   must not re-implement those itself.

## Tech stack

- Python 3.13+, `discord.py` for the Discord connection, FastAPI + uvicorn
  for the local API, `automation-harness` (sibling repo) for runtime
  lifecycle.
- Config via environment variables (see `.env.example`). Token comes from
  env, never from code or docs.

## Where things live

- `src/discord_hub/bot.py` — the discord.py bot (the connection itself)
- `src/discord_hub/api.py` — the FastAPI app other projects call
- `src/discord_hub/capabilities.py` — tier-scaled limit table (ADR 0008);
  features check limits via `bot.tier_limit(name)`, never hardcode them
- `src/discord_hub/config.py` — settings from environment
- `src/discord_hub/main.py` — wires bot + API together, entry point
- `scripts/check_permissions.py` — reports granted/missing bot permissions
  per roadmap feature; run after any Developer Portal change
- `scripts/show_structure.py` — prints the server tree with channel IDs
- `scripts/read_channel.py` — reads recent messages (and optional text
  attachments) from any channel, thread, or forum post via Discord REST API
- `docs/architecture.md` — how it works, concept-first
- `docs/api.md` — the HTTP contract for consuming projects
- `docs/roadmap.md` — what exists vs. what's planned
- `docs/integrating.md` — the consumer guide: how projects build against
  the hub. Update it whenever the contract changes.
- `docs/reviews/` — dated review records (requirements assessments and the
  evidence at the time)
- `tests/test_channel_operations.py` — offline deletion-safety and history tests
- `tests/test_message_edits.py` — offline edit routing and PATCH /messages tests
- `tests/test_multi_client.py` — offline two-project regression suite;
  run with `python -m unittest discover -s tests -v`

## Testing and live acceptance

Keep the default suite offline with fake Discord operations. When a change
needs bounded real-Discord acceptance, follow **`Automations/ops/LAB.md`** for
channel discovery, claim/check/release, protected owner snapshots, and explicit
restore. The hub still owns only Discord transport and the registration API;
consumer configuration and lab lifecycle stay outside the hub.

## Safety & repository boundaries

- Never read or print `.env`, and never commit secrets, tokens, or private
  runtime data.
- Only edit `discord-hub` in this session. Sibling repos (`personal-context`,
  `socratic-partner`, `teaching-agent`, etc.) are read-only requirements
  sources, including `docs/integrations/`. Record fulfillment/handoff notes
  here, not there.
- Do not start live bots or mutate server state as part of automated tests.

## When picking up a new task

Read `README.md` first (the thesis), then `docs/roadmap.md` (current
state), any active doc in `docs/session-prompts/`, and then the module
you're changing.
