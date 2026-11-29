# Session: Global Archive Delete Capture, Discord Reconciliation & Full Message-Type Fidelity

**Date:** 2026-11-28  
**Status:** `done`

## Original Prompt (DO NOT EDIT — preserved for auditability)

> Fix two upstream data-fidelity gaps in `discord-hub`'s Documented Self Archive (ADR 0012) that surfaced downstream in `personal-context` and `socratic-partner`:
>
> 1. **Deleted Discord messages are not reliably captured or reconciled in the archive (global fix across all archived channels & forums):**
>    - Currently, deleted Discord messages (observed in `#mission`, and likely elsewhere) still appear as non-deleted in the archive and leak into downstream consumers like `personal-context`.
>    - Root fix:
>      - Audit live delete handling in `bot.py` / archive ingestion to ensure **raw** delete events (`on_raw_message_delete` and `on_raw_bulk_message_delete`, not just cached `on_message_delete`) are captured for all archived channels, threads, and forum posts, marking the archive row deleted and emitting a consistent delete event on `GET /archive/events`.
>      - Add/verify a safe, idempotent **Discord reconciliation / backfill** command or endpoint in `discord-hub` that compares archived non-deleted messages against live Discord history (or verifies existence) across archived channels/forums, marks any already-deleted messages as deleted, and emits corresponding `/archive/events` entries so downstream consumers (`personal-context`) clean them up on their next sync.
>      - Verify `GET /archive/messages` and `GET /archive/events` contracts in `docs/api.md` accurately document delete semantics.
>
> 2. **Full message-type fidelity in `/archive/messages` (attachments, embeds, forwards, voice messages, stickers, etc.):**
>    - Downstream consumers (`personal-context`) currently see empty `"content": ""` on image-only / attachment-only messages and need reliable structured metadata for non-text Discord messages so they can synthesize readable context without `discord-hub` mutating raw `content`.
>    - Root fix:
>      - Audit what `discord-hub` currently captures and returns in `GET /archive/messages` for non-text or mixed messages: attachments (filename, content_type, url, size, description/alt text), embeds, message snapshots / forwarded messages, stickers, voice messages, and poll/system payloads where applicable.
>      - Keep raw `content` faithful to Discord (do not fake or mutate `content`), and ensure structured metadata fields are consistently populated on both live ingest and backfill so downstream consumers have everything they need.
>      - Update `docs/api.md` and `docs/integrating.md` if any archive payload fields are added or clarified.
>
> **Verification & Deploy:**
> - Add/update offline unit and integration tests covering raw single/bulk delete capture, delete event emission, reconciliation logic, and non-text message payload archiving.
> - Deploy the updated `discord-hub` service to the VPS, run the archive reconciliation against Discord so already-deleted messages are marked deleted and emitted to `/archive/events`, and verify live via HTTP (`GET /archive/events`, `GET /archive/messages`).
> - Update `docs/roadmap.md`, `docs/api.md` (if contract changed), and this session log, then commit and push.

---

## Session Log (Agent-Maintained)

### Status & What Changed
- Implemented raw bulk delete capture (`MESSAGE_DELETE_BULK` / `on_raw_bulk_message_delete`) alongside hardened `on_raw_message_delete` in `src/discord_hub/bot.py`, emitting deduped `message_deleted` events (`dedupe_key=f"delete:{message_id}"`) and marking archive rows deleted.
- Added safe, idempotent Discord archive reconciliation:
  - `active_messages_for_scope(scope_channel_id)` in both `MemoryArchiveStore` and `PostgresArchiveStore` (`src/discord_hub/archive.py`).
  - `HubBot.reconcile_archive(channel_id=None, *, dry_run=False)` in `src/discord_hub/bot.py` comparing non-deleted archived messages against live Discord `logs_from` history (stopping at the oldest archived ID, handling `discord.NotFound` on deleted channels/threads, and safely skipping on transient `Forbidden`/`HTTPException`).
  - Operator-only `POST /archive/reconcile` and `POST /archive/reconcile/{channel_id}` (with `?dry_run=false`) in `src/discord_hub/api.py`.
- Added full message-type fidelity to `GET /archive/messages` without mutating raw `text` or leaking `raw` / Discord CDN URLs:
  - `ArchiveAttachmentStore.save()` (`src/discord_hub/attachments.py`) now preserves `description` (alt text), `width`, `height`, `duration_secs`, `title`, and `is_voice_message`.
  - `_public_message()` / `_extract_message_metadata()` / `_enrich_attachments()` in `src/discord_hub/archive.py` project `message_type`, `is_voice_message`, `embeds`, `stickers`, `forwarded_messages`, `poll`, `reference`, and enriched `attachments` from stored `raw` JSONB (so existing archived rows benefit immediately with zero schema migration).
  - `HubBot._message_raw_fallback()` ensures live captures without a gateway raw entry still populate structured metadata.
  - Unified `deleted` (bool) and `deleted_at` (timestamp | None) across both `MemoryArchiveStore` and `PostgresArchiveStore`, and aligned `messages()` with `events()` so querying a forum/parent channel includes its thread/post messages via `parent_channel_id`.
- **Self-describing, type-agnostic `parts` array (`src/discord_hub/archive.py`, `docs/api.md`, `tests/test_archive.py`):**
  - Added `_build_message_parts()` and `_strip_discord_cdn_urls()` to `src/discord_hub/archive.py`, emitting a self-describing `parts` list on every `GET /archive/messages` item (`kind`: `reply_to`, `text`, `attachment`, `voice_message`, `embed`, `sticker`, `forward`, `poll`, and `unknown` with `source_field` + recursively CDN-URL-stripped `data` for any future/unrecognized Discord content fields).
  - Updated `docs/api.md` and added `test_parts_includes_reply_text_and_sanitized_unknown_future_fields` in `tests/test_archive.py` (22/22 archive tests passing, ruff clean).
- **Modular archive verification CLI (`scripts/verify_archive.py`):**
  - *Why:* Added so the owner never has to trust "it should be fine" — provides a repeatable, verifiable, read-only-by-default check against the live archive database and Discord history, with a pluggable `CHECKS` registry so new invariants can be added as the digital journal grows.
  - Built-in checks: `empty_content` (no message missing both `text` and `parts`), `part_kinds` (summary of all part kinds + deleted count), and `delete_sync` (live Discord reconcile in dry-run by default, or `--apply-reconcile` to mutate).

### Decisions & Why
- **Projecting structured metadata from `archive_messages.raw` on read (plus enriching on write):** `archive_messages` already stores full Discord `raw JSONB` for every captured/backfilled message. Projecting sanitized fields (`embeds`, `stickers`, `forwarded_messages`, `poll`, `reference`, `message_type`, `is_voice_message`, attachment alt text/dimensions/duration) from `raw` avoids any Alembic schema migration and immediately upgrades all previously backfilled messages.
- **Paginated `logs_from` for reconciliation instead of per-message `fetch_message`:** Checking 100 messages per Discord REST call and stopping at `min(archived_ids)` is ~100x faster, rate-limit friendly, and safe against transient errors.

### Intentional Weirdness
- Both `deleted` (boolean) and `deleted_at` (ISO timestamp or `null`) are returned on `GET /archive/messages` items so both `MemoryArchiveStore` and `PostgresArchiveStore` expose the exact same shape and all existing consumers/tests remain compatible.

### Discoveries / Open Questions
- `bot.py` previously had `on_raw_message_delete` but no `on_raw_bulk_message_delete` or `MESSAGE_DELETE_BULK` raw parser hook, and no reconciliation path for messages deleted while offline or prior to capture.
- `PostgresArchiveStore.messages()` previously filtered only `channel_id = ANY(%s)` without `OR parent_channel_id = ANY(%s)`, unlike `events()` which used `scope_channel_id`.
- **Architectural note — self-describing, type-agnostic message parts (future-proofing):**
  - *Current state:* Storage is already future-proof because `archive_messages.raw` stores the full Discord JSONB losslessly. The read projection (`GET /archive/messages`) is composable (a single message can carry `text` + `attachments` + `embeds` + `stickers` + `forwarded_messages` + `poll` simultaneously), **but** it still enumerates a fixed set of Discord-shaped top-level keys. If Discord introduces a new content block in the future, both `_extract_message_metadata()` and downstream consumers would need new `if`-branches.
  - *Target direction:* Evolve the archive read contract toward a **self-describing, agnostic `parts` (or `blocks`) list** where each message declares the heterogeneous contexts it contains (`[{"kind": "text", ...}, {"kind": "attachment", ...}, {"kind": "embed", ...}, {"kind": "<unknown_future_kind>", ...}]`). That way: (1) mixed/multi-modal messages are first-class by default, (2) consumers iterate over `parts` instead of hardcoding Discord-specific `if/elif` trees, and (3) any unknown future Discord payload can be surfaced generically (after stripping CDN URLs/transport internals) without waiting for a schema or consumer rewrite.

### Verification
- Offline tests: `.venv/Scripts/python -m pytest -q` → **177 passed, 9 skipped** (including 3 new tests in `tests/test_archive.py` covering bulk delete capture, idempotent operator-only reconciliation + dry-run, and full message-type fidelity).
- Lint: `.venv/Scripts/ruff check src tests` → **All checks passed!**
- Live deploy & reconcile:
  - Deployed `discord-hub` (`d852516`) via `Automations` `build-images` run `46213718076` (1m39s, healthy at `/health`).
  - Ran `POST /archive/reconcile?dry_run=true` then `POST /archive/reconcile` against live Discord across all 9 archived channels: checked **1,362** messages, found and marked **12** already-deleted messages (`1454190535022743687`: 8, `1554205915715076116`: 3, `1550126472281198704`: 1), `0` errors.
  - Verified live via HTTP: `GET /archive/events` emits the `message_deleted` events with `{"reconciled": true}`, and `GET /archive/messages` returns the full sanitized schema (`attachments`, `author`, `channel_id`, `created_at`, `deleted`, `deleted_at`, `edited_at`, `embeds`, `forwarded_messages`, `id`, `is_voice_message`, `message_type`, `parent_channel_id`, `parts`, `poll`, `reference`, `stickers`, `text`) with `raw` omitted.
  - Verified live via `scripts/verify_archive.py` against the VPS:
    - `[PASS] empty_content`: 1,364 messages checked, 24 non-text, **0** missing both `text` and `parts`.
    - `[PASS] part_kinds`: 1,364 messages (12 deleted); `text: 1340`, `attachment: 107`, `embed: 71`, `reply_to: 27`, `forward: 9`, `voice_message: 3`.
    - `[PASS] delete_sync`: dry-run reconcile checked 1,352 active messages, **0** missing, **0** errors.
- **Session cost & model:** `openrouter/google/gemini-4-neon` (`reasoning: low`), `~$3.70` total across the full session (including `parts` + `scripts/verify_archive.py`).
