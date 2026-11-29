"""Documented Self capture: append-only events and a privacy-filtered read model.

This module knows nothing about Discord. The bot converts Discord payloads to
these records; consumers see sanitized records through the authenticated API.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


@dataclass(slots=True)
class ArchiveEvent:
    event_type: str
    channel_id: int
    occurred_at: datetime
    message_id: int | None = None
    actor_id: int | None = None
    emoji: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)
    dedupe_key: str | None = None
    scope_channel_id: int | None = None


def _json(value: Any) -> Any:
    """Make psycopg/in-memory representations behave identically."""
    return json.loads(json.dumps(value, default=str))


_DISCORD_MESSAGE_TYPES: dict[int, str] = {
    0: "default",
    1: "recipient_add",
    2: "recipient_remove",
    3: "call",
    4: "channel_name_change",
    5: "channel_icon_change",
    6: "channel_pinned_message",
    7: "user_join",
    8: "guild_boost",
    9: "guild_boost_tier_1",
    10: "guild_boost_tier_2",
    11: "guild_boost_tier_3",
    12: "channel_follow_add",
    14: "guild_discovery_disqualified",
    15: "guild_discovery_requalified",
    18: "thread_created",
    19: "reply",
    20: "chat_input_command",
    21: "thread_starter_message",
    22: "guild_invite_reminder",
    23: "context_menu_command",
    24: "auto_moderation_action",
    25: "role_subscription_purchase",
    46: "poll_result",
}

_IS_VOICE_MESSAGE_FLAG = 1 << 13

# Standard Discord message envelope / transport keys that are either already
# projected onto dedicated fields or are transport-only metadata (not content).
_KNOWN_DISCORD_ENVELOPE_KEYS: frozenset[str] = frozenset(
    {
        "id",
        "channel_id",
        "guild_id",
        "author",
        "member",
        "content",
        "timestamp",
        "edited_timestamp",
        "tts",
        "mention_everyone",
        "mentions",
        "mention_roles",
        "mention_channels",
        "attachments",
        "embeds",
        "reactions",
        "nonce",
        "pinned",
        "webhook_id",
        "type",
        "flags",
        "message_reference",
        "referenced_message",
        "message_snapshots",
        "sticker_items",
        "stickers",
        "poll",
        "position",
        "thread",
        "channel_type",
        "application_id",
        "interaction",
        "interaction_metadata",
    }
)

_CDN_HOSTS = ("cdn.discordapp.com", "media.discordapp.net")
_STRIPPED_URL_KEYS = frozenset({"proxy_url", "proxy_icon_url", "icon_url"})


def _strip_discord_cdn_urls(value: Any) -> Any:
    """Recursively remove Discord CDN URLs and proxy URL keys from unknown payloads."""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            if k in _STRIPPED_URL_KEYS:
                continue
            if isinstance(v, str) and any(host in v for host in _CDN_HOSTS):
                continue
            sub = _strip_discord_cdn_urls(v)
            if sub is not None:
                cleaned[k] = sub
        return cleaned
    if isinstance(value, list):
        items = [_strip_discord_cdn_urls(v) for v in value]
        return [v for v in items if v is not None]
    if isinstance(value, str) and any(host in value for host in _CDN_HOSTS):
        return None
    return value


def _build_message_parts(
    *,
    text: str,
    attachments: list[dict[str, Any]],
    metadata: dict[str, Any],
    raw: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Build a self-describing, type-agnostic list of content parts for a message."""
    parts: list[dict[str, Any]] = []
    ref = metadata.get("reference")
    if isinstance(ref, dict) and ref.get("type") == "reply":
        parts.append(
            {
                "kind": "reply_to",
                "message_id": ref.get("message_id"),
                "channel_id": ref.get("channel_id"),
            }
        )
    if text:
        parts.append({"kind": "text", "text": text})
    for att in attachments:
        kind = "voice_message" if att.get("is_voice_message") else "attachment"
        parts.append({"kind": kind, **att})
    for embed in metadata.get("embeds") or []:
        parts.append({"kind": "embed", **embed})
    for sticker in metadata.get("stickers") or []:
        parts.append({"kind": "sticker", **sticker})
    for fwd in metadata.get("forwarded_messages") or []:
        parts.append({"kind": "forward", **fwd})
    if metadata.get("poll"):
        parts.append({"kind": "poll", **metadata["poll"]})
    if isinstance(raw, dict):
        for key in sorted(raw.keys()):
            if key in _KNOWN_DISCORD_ENVELOPE_KEYS:
                continue
            val = raw[key]
            if val is None or val == [] or val == {} or val == "":
                continue
            sanitized = _strip_discord_cdn_urls(val)
            if sanitized is None or sanitized == [] or sanitized == {}:
                continue
            parts.append({"kind": "unknown", "source_field": key, "data": sanitized})
    return parts


def _message_type_name(raw_type: Any) -> str:
    if isinstance(raw_type, str) and raw_type:
        return raw_type
    if isinstance(raw_type, int):
        return _DISCORD_MESSAGE_TYPES.get(raw_type, f"type_{raw_type}")
    return "default"


def _sanitize_embed(embed: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in ("type", "title", "description", "url", "timestamp"):
        if embed.get(key) is not None:
            out[key] = embed[key]
    author = embed.get("author")
    if isinstance(author, dict) and (author.get("name") or author.get("url")):
        out["author"] = {
            k: author[k] for k in ("name", "url") if author.get(k) is not None
        }
    footer = embed.get("footer")
    if isinstance(footer, dict) and footer.get("text"):
        out["footer"] = {"text": footer["text"]}
    fields = embed.get("fields")
    if isinstance(fields, list) and fields:
        out["fields"] = [
            {
                "name": f.get("name", ""),
                "value": f.get("value", ""),
                "inline": bool(f.get("inline", False)),
            }
            for f in fields
            if isinstance(f, dict)
        ]
    if isinstance(embed.get("image"), dict):
        out["has_image"] = True
    if isinstance(embed.get("thumbnail"), dict):
        out["has_thumbnail"] = True
    if isinstance(embed.get("video"), dict):
        out["has_video"] = True
    return out


def _sanitize_stickers(raw_obj: dict[str, Any]) -> list[dict[str, Any]]:
    items = raw_obj.get("sticker_items") or raw_obj.get("stickers") or []
    result: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        entry: dict[str, Any] = {
            "id": str(item["id"]) if item.get("id") is not None else None,
            "name": item.get("name"),
        }
        if item.get("format_type") is not None:
            entry["format_type"] = item["format_type"]
        result.append(entry)
    return result


def _sanitize_snapshot_attachment(att: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": str(att["id"]) if att.get("id") is not None else None,
        "filename": att.get("filename"),
        "content_type": att.get("content_type"),
        "size": att.get("size"),
    }
    for key in ("description", "width", "height", "duration_secs", "title"):
        if att.get(key) is not None:
            out[key] = att[key]
    if att.get("waveform") is not None or att.get("duration_secs") is not None:
        out["is_voice_message"] = True
    return out


def _enrich_attachments(
    attachments: list[dict[str, Any]], raw: dict[str, Any] | None
) -> list[dict[str, Any]]:
    raw_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(raw, dict):
        for att in raw.get("attachments") or []:
            if isinstance(att, dict) and att.get("id") is not None:
                raw_by_id[str(att["id"])] = att
    enriched: list[dict[str, Any]] = []
    for att in attachments or []:
        item = dict(att)
        raw_att = raw_by_id.get(str(item.get("id", "")))
        if raw_att:
            for key in ("description", "width", "height", "duration_secs", "title"):
                if key not in item and raw_att.get(key) is not None:
                    item[key] = raw_att[key]
            if "is_voice_message" not in item and (
                raw_att.get("waveform") is not None or raw_att.get("duration_secs") is not None
            ):
                item["is_voice_message"] = True
        enriched.append(item)
    return enriched


def _extract_message_metadata(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Project sanitized, Discord-agnostic structured metadata from stored raw JSON."""
    raw = raw if isinstance(raw, dict) else {}
    flags = raw.get("flags") or 0
    is_voice = bool(isinstance(flags, int) and (flags & _IS_VOICE_MESSAGE_FLAG))

    embeds = [
        _sanitize_embed(e)
        for e in (raw.get("embeds") or [])
        if isinstance(e, dict)
    ]
    stickers = _sanitize_stickers(raw)

    forwarded: list[dict[str, Any]] = []
    for snap in raw.get("message_snapshots") or []:
        if not isinstance(snap, dict):
            continue
        msg = snap.get("message") if isinstance(snap.get("message"), dict) else snap
        snap_flags = msg.get("flags") or 0
        forwarded.append(
            {
                "text": msg.get("content", ""),
                "timestamp": msg.get("timestamp"),
                "message_type": _message_type_name(msg.get("type")),
                "is_voice_message": bool(
                    isinstance(snap_flags, int) and (snap_flags & _IS_VOICE_MESSAGE_FLAG)
                ),
                "attachments": [
                    _sanitize_snapshot_attachment(a)
                    for a in (msg.get("attachments") or [])
                    if isinstance(a, dict)
                ],
                "embeds": [
                    _sanitize_embed(e)
                    for e in (msg.get("embeds") or [])
                    if isinstance(e, dict)
                ],
                "stickers": _sanitize_stickers(msg),
            }
        )

    poll_out: dict[str, Any] | None = None
    raw_poll = raw.get("poll")
    if isinstance(raw_poll, dict):
        question = raw_poll.get("question")
        poll_out = {
            "question": question.get("text") if isinstance(question, dict) else question,
            "answers": [
                {
                    "id": a.get("answer_id"),
                    "text": (a.get("poll_media") or {}).get("text")
                    if isinstance(a.get("poll_media"), dict)
                    else None,
                }
                for a in (raw_poll.get("answers") or [])
                if isinstance(a, dict)
            ],
            "expiry": raw_poll.get("expiry"),
            "allow_multiselect": bool(raw_poll.get("allow_multiselect", False)),
        }

    ref_out: dict[str, Any] | None = None
    raw_ref = raw.get("message_reference")
    if isinstance(raw_ref, dict):
        ref_type = "forward" if raw_ref.get("type") == 1 else "reply"
        ref_out = {
            "type": ref_type,
            "message_id": str(raw_ref["message_id"]) if raw_ref.get("message_id") else None,
            "channel_id": str(raw_ref["channel_id"]) if raw_ref.get("channel_id") else None,
        }

    return {
        "message_type": _message_type_name(raw.get("type")),
        "is_voice_message": is_voice,
        "embeds": embeds,
        "stickers": stickers,
        "forwarded_messages": forwarded,
        "poll": poll_out,
        "reference": ref_out,
    }


class MemoryArchiveStore:
    """Deterministic local/test store. Production selects PostgresArchiveStore."""

    def __init__(self) -> None:
        self._messages: dict[int, dict[str, Any]] = {}
        self._events: list[dict[str, Any]] = []
        self._dedupe: set[str] = set()
        self._checkpoints: dict[int, dict[str, Any]] = {}
        self._next_event = 1

    async def upsert_message(
        self,
        *,
        message_id: int,
        channel_id: int,
        parent_channel_id: int | None,
        author: dict[str, Any],
        content: str,
        created_at: datetime,
        edited_at: datetime | None,
        raw: dict[str, Any],
        attachments: list[dict[str, Any]] | None = None,
    ) -> None:
        old = self._messages.get(message_id, {})
        self._messages[message_id] = {
            "id": str(message_id),
            "channel_id": str(channel_id),
            "parent_channel_id": str(parent_channel_id) if parent_channel_id else None,
            "author": _json(author),
            "text": content,
            "created_at": created_at,
            "edited_at": edited_at,
            "deleted_at": None,
            "raw": _json(raw),
            "private": old.get("private", False),
            "deleted": False,
            "attachments": _json(attachments or old.get("attachments", [])),
        }

    async def record(self, event: ArchiveEvent) -> int | None:
        if event.dedupe_key and event.dedupe_key in self._dedupe:
            return None
        if event.dedupe_key:
            self._dedupe.add(event.dedupe_key)
        event_id = self._next_event
        self._next_event += 1
        scope_channel_id = (
            event.scope_channel_id if event.scope_channel_id is not None else event.channel_id
        )
        self._events.append(
            {
                "id": event_id,
                "event_type": event.event_type,
                "channel_id": str(event.channel_id),
                "scope_channel_id": str(scope_channel_id),
                "message_id": str(event.message_id) if event.message_id else None,
                "actor_id": str(event.actor_id) if event.actor_id else None,
                "emoji": event.emoji,
                "payload": _json(event.payload),
                "raw": _json(event.raw),
                "occurred_at": event.occurred_at,
            }
        )
        message = self._messages.get(event.message_id) if event.message_id else None
        if message is not None and event.emoji and event.emoji.replace("\ufe0f", "") == "🔒":
            locks: dict[int, bool] = {}
            for past in self._events:
                if (
                    past["message_id"] == str(event.message_id)
                    and past["emoji"]
                    and past["emoji"].replace("\ufe0f", "") == "🔒"
                ):
                    locks[int(past["actor_id"])] = past["event_type"] == "reaction_added"
            message["private"] = any(locks.values())
        if message is not None and event.event_type == "message_deleted":
            message["deleted"] = True
            message["deleted_at"] = event.occurred_at
        return event_id

    async def active_messages_for_scope(self, scope_channel_id: int) -> dict[int, list[int]]:
        scope = str(scope_channel_id)
        by_channel: dict[int, list[int]] = {}
        for m in self._messages.values():
            if m.get("deleted") or m.get("deleted_at") is not None:
                continue
            if m["channel_id"] == scope or m.get("parent_channel_id") == scope:
                by_channel.setdefault(int(m["channel_id"]), []).append(int(m["id"]))
        for ids in by_channel.values():
            ids.sort()
        return by_channel

    async def messages(
        self, channel_ids: list[int], *, limit: int = 50, before: int | None = None
    ) -> dict[str, Any]:
        wanted = {str(c) for c in channel_ids}
        rows = [
            m
            for m in self._messages.values()
            if (m["channel_id"] in wanted or m.get("parent_channel_id") in wanted)
            and not m["private"]
            and (before is None or int(m["id"]) < before)
        ]
        rows.sort(key=lambda m: int(m["id"]), reverse=True)
        items = [_public_message(m) for m in rows[:limit]]
        return {"items": items, "next_before": int(items[-1]["id"]) if len(rows) > limit else None}

    async def events(
        self,
        channel_ids: list[int],
        *,
        limit: int = 100,
        before: int | None = None,
        include_private: bool = False,
    ) -> list[dict[str, Any]]:
        private_ids = {int(mid) for mid, m in self._messages.items() if m["private"]}
        wanted = {str(c) for c in channel_ids}
        rows = [
            e
            for e in self._events
            if e["scope_channel_id"] in wanted
            and (include_private or not e["message_id"] or int(e["message_id"]) not in private_ids)
            and (before is None or e["id"] < before)
        ]
        return [
            {k: _json(v) for k, v in e.items() if k not in {"raw", "scope_channel_id"}}
            for e in rows[-limit:]
        ]

    async def attachment(self, attachment_id: int) -> dict[str, Any] | None:
        for message in self._messages.values():
            if message["private"]:
                continue
            for attachment in message["attachments"]:
                if attachment["id"] == str(attachment_id):
                    return {**attachment, "channel_id": message["channel_id"]}
        return None

    async def checkpoint(self, channel_id: int) -> dict[str, Any] | None:
        return self._checkpoints.get(channel_id)

    async def save_checkpoint(self, channel_id: int, before: int | None, complete: bool) -> None:
        self._checkpoints[channel_id] = {
            "channel_id": channel_id,
            "next_before": before,
            "complete": complete,
        }


def _public_message(message: dict[str, Any]) -> dict[str, Any]:
    raw = message.get("raw")
    public = {k: _json(v) for k, v in message.items() if k not in {"raw", "private"}}
    public["deleted"] = bool(message.get("deleted") or message.get("deleted_at") is not None)
    enriched_attachments = _enrich_attachments(public.get("attachments") or [], raw)
    public["attachments"] = enriched_attachments
    metadata = _extract_message_metadata(raw)
    public.update(metadata)
    public["parts"] = _build_message_parts(
        text=public.get("text") or "",
        attachments=enriched_attachments,
        metadata=metadata,
        raw=raw,
    )
    return public


class PostgresArchiveStore:
    """Async facade; short psycopg transactions run outside the event loop."""

    def __init__(self, database_url: str) -> None:
        self.database_url = database_url

    def _connect(self):
        return psycopg.connect(self.database_url, row_factory=dict_row)

    async def upsert_message(self, **values: Any) -> None:
        def write() -> None:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO archive_messages
                    (message_id, channel_id, parent_channel_id, author, content,
                     created_at, edited_at, raw, attachments, deleted_at)
                    VALUES (%(message_id)s, %(channel_id)s, %(parent_channel_id)s,
                     %(author)s, %(content)s, %(created_at)s, %(edited_at)s, %(raw)s,
                     %(attachments)s, NULL)
                    ON CONFLICT (message_id) DO UPDATE SET channel_id=EXCLUDED.channel_id,
                     parent_channel_id=EXCLUDED.parent_channel_id, author=EXCLUDED.author,
                     content=EXCLUDED.content, created_at=EXCLUDED.created_at,
                     edited_at=EXCLUDED.edited_at, raw=EXCLUDED.raw,
                     attachments=EXCLUDED.attachments, deleted_at=NULL""",
                    {
                        **values,
                        "author": Jsonb(values["author"]),
                        "raw": Jsonb(values["raw"]),
                        "attachments": Jsonb(values.get("attachments") or []),
                    },
                )

        await asyncio.to_thread(write)

    async def record(self, event: ArchiveEvent) -> int | None:
        scope_channel_id = (
            event.scope_channel_id if event.scope_channel_id is not None else event.channel_id
        )

        def write() -> int | None:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO archive_events
                    (event_type, channel_id, scope_channel_id, message_id, actor_id, emoji,
                     payload, raw, occurred_at, dedupe_key)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (dedupe_key) WHERE dedupe_key IS NOT NULL DO NOTHING
                    RETURNING id""",
                    (
                        event.event_type,
                        event.channel_id,
                        scope_channel_id,
                        event.message_id,
                        event.actor_id,
                        event.emoji,
                        Jsonb(event.payload),
                        Jsonb(event.raw),
                        event.occurred_at,
                        event.dedupe_key,
                    ),
                )
                row = cur.fetchone()
                if row is None:
                    return None
                if event.message_id is not None:
                    if event.emoji and event.emoji.replace("\ufe0f", "") == "🔒":
                        cur.execute(
                            """UPDATE archive_messages SET private=EXISTS (
                            SELECT 1 FROM archive_events added
                            WHERE added.message_id=%s AND added.event_type='reaction_added'
                            AND replace(added.emoji, U&'\\FE0F', '')='🔒'
                            AND NOT EXISTS (SELECT 1 FROM archive_events removed
                              WHERE removed.message_id=added.message_id
                              AND removed.actor_id=added.actor_id
                              AND replace(removed.emoji, U&'\\FE0F', '')='🔒'
                              AND removed.event_type='reaction_removed'
                              AND removed.id>added.id)) WHERE message_id=%s""",
                            (event.message_id, event.message_id),
                        )
                    if event.event_type == "message_deleted":
                        cur.execute(
                            "UPDATE archive_messages SET deleted_at=%s WHERE message_id=%s",
                            (event.occurred_at, event.message_id),
                        )
                return row["id"]

        return await asyncio.to_thread(write)

    async def active_messages_for_scope(self, scope_channel_id: int) -> dict[int, list[int]]:
        def read() -> dict[int, list[int]]:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """SELECT channel_id, message_id
                     FROM archive_messages
                     WHERE (channel_id = %s OR parent_channel_id = %s)
                       AND deleted_at IS NULL
                     ORDER BY channel_id, message_id ASC""",
                    (scope_channel_id, scope_channel_id),
                )
                by_channel: dict[int, list[int]] = {}
                for row in cur.fetchall():
                    by_channel.setdefault(int(row["channel_id"]), []).append(
                        int(row["message_id"])
                    )
                return by_channel

        return await asyncio.to_thread(read)

    async def messages(
        self, channel_ids: list[int], *, limit: int = 50, before: int | None = None
    ) -> dict[str, Any]:
        if not channel_ids:
            return {"items": [], "next_before": None}

        def read() -> dict[str, Any]:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """SELECT message_id AS id, channel_id, parent_channel_id, author,
                     content AS text, created_at, edited_at, deleted_at, attachments, raw
                     FROM archive_messages
                     WHERE (channel_id = ANY(%s) OR parent_channel_id = ANY(%s))
                       AND NOT private
                       AND (%s::bigint IS NULL OR message_id < %s)
                     ORDER BY message_id DESC LIMIT %s""",
                    (channel_ids, channel_ids, before, before, limit + 1),
                )
                rows = cur.fetchall()
                items = [_public_message(_string_ids(row)) for row in rows[:limit]]
                return {
                    "items": items,
                    "next_before": int(items[-1]["id"]) if len(rows) > limit else None,
                }

        return await asyncio.to_thread(read)

    async def events(
        self,
        channel_ids: list[int],
        *,
        limit: int = 100,
        before: int | None = None,
        include_private: bool = False,
    ) -> list[dict[str, Any]]:
        if not channel_ids:
            return []

        def read() -> list[dict[str, Any]]:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """SELECT e.id, e.event_type, e.channel_id, e.message_id, e.actor_id,
                     e.emoji, e.payload, e.occurred_at FROM archive_events e
                     LEFT JOIN archive_messages m ON m.message_id=e.message_id
                     WHERE e.scope_channel_id = ANY(%s)
                     AND (%s OR e.message_id IS NULL OR m.message_id IS NULL OR NOT m.private)
                     AND (%s::bigint IS NULL OR e.id < %s)
                     ORDER BY e.id DESC LIMIT %s""",
                    (channel_ids, include_private, before, before, limit),
                )
                return [_string_ids(row) for row in reversed(cur.fetchall())]

        return await asyncio.to_thread(read)

    async def attachment(self, attachment_id: int) -> dict[str, Any] | None:
        def read() -> dict[str, Any] | None:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """SELECT m.channel_id, a.value AS attachment FROM archive_messages m
                    CROSS JOIN LATERAL jsonb_array_elements(m.attachments) a(value)
                    WHERE a.value->>'id'=%s AND NOT m.private""",
                    (str(attachment_id),),
                )
                row = cur.fetchone()
                if row is None:
                    return None
                return {**row["attachment"], "channel_id": str(row["channel_id"])}

        return await asyncio.to_thread(read)

    async def checkpoint(self, channel_id: int) -> dict[str, Any] | None:
        def read() -> dict[str, Any] | None:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT channel_id, next_before, complete, updated_at "
                    "FROM archive_backfills WHERE channel_id=%s",
                    (channel_id,),
                )
                return cur.fetchone()

        return await asyncio.to_thread(read)

    async def save_checkpoint(self, channel_id: int, before: int | None, complete: bool) -> None:
        def write() -> None:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO archive_backfills (channel_id,next_before,complete,updated_at)
                    VALUES (%s,%s,%s,NOW()) ON CONFLICT (channel_id) DO UPDATE SET
                    next_before=EXCLUDED.next_before,complete=EXCLUDED.complete,updated_at=NOW()""",
                    (channel_id, before, complete),
                )

        await asyncio.to_thread(write)


def _string_ids(row: dict[str, Any]) -> dict[str, Any]:
    result = dict(row)
    for key in ("id", "channel_id", "parent_channel_id", "message_id", "actor_id"):
        if result.get(key) is not None:
            result[key] = str(result[key])
    return result
