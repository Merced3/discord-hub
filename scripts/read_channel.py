"""Read recent messages from any Discord text channel, thread, or forum post.

Uses the Discord REST API directly (no gateway connection), so it runs fast.
Pair with `scripts/show_structure.py` to find channel or forum post IDs.

    python scripts/read_channel.py <channel_or_thread_id>
    python scripts/read_channel.py <channel_or_thread_id> --limit 30
    python scripts/read_channel.py <channel_or_thread_id> --attachments
"""

from __future__ import annotations

import argparse
import sys

import httpx

from discord_hub.config import Settings

DISCORD_API = "https://discord.com/api/v10"
TEXT_CONTENT_TYPES = ("text/", "application/json", "application/xml")
TEXT_EXTENSIONS = (".md", ".txt", ".json", ".yaml", ".yml", ".csv", ".log", ".py")


def _is_text_attachment(att: dict) -> bool:
    ctype = (att.get("content_type") or "").lower()
    if any(ctype.startswith(prefix) for prefix in TEXT_CONTENT_TYPES):
        return True
    name = (att.get("filename") or "").lower()
    return name.endswith(TEXT_EXTENSIONS)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        description="Read recent messages from a Discord channel, thread, or forum post."
    )
    parser.add_argument("channel_id", type=int, help="Channel, thread, or forum post ID")
    parser.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Number of recent messages to fetch (1-100, default: 20)",
    )
    parser.add_argument(
        "--attachments",
        action="store_true",
        help="Also fetch and preview text/markdown/json attachments",
    )
    parser.add_argument(
        "--max-attachment-chars",
        type=int,
        default=2000,
        help="Max characters to print per text attachment (default: 2000; 0 for unlimited)",
    )
    args = parser.parse_args()

    limit = max(1, min(args.limit, 100))
    settings = Settings()  # type: ignore[call-arg]  # values come from .env
    headers = {"Authorization": f"Bot {settings.discord_token}"}

    with httpx.Client(headers=headers, timeout=20.0) as client:
        ch_resp = client.get(f"{DISCORD_API}/channels/{args.channel_id}")
        ch_resp.raise_for_status()
        ch = ch_resp.json()
        print(f"Channel: {ch.get('name', '(unnamed)')}  ({ch['id']})")
        if ch.get("topic"):
            print(f"Topic: {ch['topic']}")
        print()

        msg_resp = client.get(
            f"{DISCORD_API}/channels/{args.channel_id}/messages",
            params={"limit": limit},
        )
        msg_resp.raise_for_status()
        messages = list(reversed(msg_resp.json()))

        if not messages:
            print("(no messages)")
            return 0

        for msg in messages:
            author = msg.get("author", {}).get("username", "unknown")
            ts = msg.get("timestamp", "")
            print(f"--- [{ts}] {author} (id={msg['id']}) ---")
            content = msg.get("content") or ""
            if content:
                print(content)
            for att in msg.get("attachments", []):
                fname = att.get("filename", "attachment")
                size = att.get("size", 0)
                ctype = att.get("content_type") or "unknown"
                print(f"[attachment: {fname} | {size} bytes | {ctype}]")
                if args.attachments and _is_text_attachment(att) and att.get("url"):
                    att_resp = client.get(att["url"])
                    att_resp.raise_for_status()
                    text = att_resp.text
                    cap = args.max_attachment_chars
                    if cap > 0 and len(text) > cap:
                        print(text[:cap])
                        print(f"... [{len(text) - cap} more chars truncated] ...")
                    else:
                        print(text)
            print()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
