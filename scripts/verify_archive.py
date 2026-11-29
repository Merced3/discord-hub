#!/usr/bin/env python3
"""Modular CLI to verify discord-hub's archive against invariants and live Discord.

Read-only by default. Add new checks by appending a function to CHECKS.

Usage:
    HUB_OPERATOR_TOKEN=... python scripts/verify_archive.py
    HUB_OPERATOR_TOKEN=... python scripts/verify_archive.py --checks empty_content part_kinds
    HUB_OPERATOR_TOKEN=... python scripts/verify_archive.py --apply-reconcile
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class CheckResult:
    name: str
    ok: bool
    summary: str
    details: dict[str, Any] = field(default_factory=dict)


class HubClient:
    def __init__(self, base_url: str, token: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token

    def _request(self, method: str, path: str) -> dict[str, Any]:
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            method=method,
            headers={"Authorization": f"Bearer {self.token}"},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def all_messages(self, channel_id: int | None = None) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        before: int | None = None
        while True:
            params = ["limit=100"]
            if channel_id is not None:
                params.append(f"channel_id={channel_id}")
            if before is not None:
                params.append(f"before={before}")
            data = self._request("GET", f"/archive/messages?{'&'.join(params)}")
            items.extend(data.get("items") or [])
            before = data.get("next_before")
            if not before:
                break
        return items

    def reconcile(self, channel_id: int | None = None, *, dry_run: bool = True) -> dict[str, Any]:
        path = (
            f"/archive/reconcile/{channel_id}"
            if channel_id is not None
            else "/archive/reconcile"
        )
        flag = "true" if dry_run else "false"
        return self._request("POST", f"{path}?dry_run={flag}")


# ---------------------------------------------------------------------------
# Modular verification checks — add new checks here and register in CHECKS.
# ---------------------------------------------------------------------------


def check_empty_content(
    client: HubClient,
    messages: list[dict[str, Any]],
    *,
    channel_id: int | None,
    apply_reconcile: bool,
) -> CheckResult:
    """Verify no archived message has empty text AND empty parts."""
    empty_text = 0
    empty_both: list[dict[str, Any]] = []
    for m in messages:
        if not (m.get("text") or ""):
            empty_text += 1
            if not (m.get("parts") or []):
                empty_both.append(
                    {
                        "id": m.get("id"),
                        "channel_id": m.get("channel_id"),
                        "message_type": m.get("message_type"),
                        "deleted": m.get("deleted"),
                    }
                )
    ok = len(empty_both) == 0
    return CheckResult(
        name="empty_content",
        ok=ok,
        summary=(
            f"checked {len(messages)} messages: {empty_text} non-text, "
            f"{len(empty_both)} missing both text and parts"
        ),
        details={"total": len(messages), "empty_text": empty_text, "missing": empty_both[:20]},
    )


def check_part_kinds(
    client: HubClient,
    messages: list[dict[str, Any]],
    *,
    channel_id: int | None,
    apply_reconcile: bool,
) -> CheckResult:
    """Summarize all self-describing part kinds present in the archive."""
    counts: Counter[str] = Counter()
    deleted_count = 0
    for m in messages:
        if m.get("deleted"):
            deleted_count += 1
        for part in m.get("parts") or []:
            counts[str(part.get("kind", "missing_kind"))] += 1
    return CheckResult(
        name="part_kinds",
        ok=True,
        summary=f"{len(messages)} messages ({deleted_count} deleted); parts={dict(counts)}",
        details={"total": len(messages), "deleted": deleted_count, "part_counts": dict(counts)},
    )


def check_delete_sync(
    client: HubClient,
    messages: list[dict[str, Any]],
    *,
    channel_id: int | None,
    apply_reconcile: bool,
) -> CheckResult:
    """Compare archived non-deleted messages against live Discord history."""
    res = client.reconcile(channel_id, dry_run=not apply_reconcile)
    missing = int(res.get("total_missing", 0))
    marked = int(res.get("total_marked_deleted", 0))
    checked = int(res.get("total_checked", 0))
    errors = [e for ch in res.get("channels", []) for e in ch.get("errors", [])]
    ok = (missing == 0 or apply_reconcile) and not errors
    mode = "applied" if apply_reconcile else "dry-run"
    return CheckResult(
        name="delete_sync",
        ok=ok,
        summary=(
            f"reconcile ({mode}): checked {checked}, missing {missing}, "
            f"marked_deleted {marked}, errors {len(errors)}"
        ),
        details={"mode": mode, "result": res},
    )


CheckFn = Callable[..., CheckResult]
CHECKS: dict[str, CheckFn] = {
    "empty_content": check_empty_content,
    "part_kinds": check_part_kinds,
    "delete_sync": check_delete_sync,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify discord-hub archive integrity.")
    parser.add_argument(
        "--base-url",
        default=os.environ.get("HUB_BASE_URL", "http://automations-discord-hub:8100"),
        help="discord-hub base URL (default: HUB_BASE_URL or http://automations-discord-hub:8100)",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("HUB_OPERATOR_TOKEN", ""),
        help="Operator bearer token (default: HUB_OPERATOR_TOKEN env var)",
    )
    parser.add_argument("--channel-id", type=int, default=None, help="Optional channel ID scope")
    parser.add_argument(
        "--checks",
        nargs="+",
        choices=list(CHECKS.keys()),
        default=list(CHECKS.keys()),
        help="Which checks to run (default: all)",
    )
    parser.add_argument(
        "--apply-reconcile",
        action="store_true",
        help="Actually mark missing Discord messages deleted during delete_sync (default: dry-run)",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    args = parser.parse_args(argv)

    if not args.token:
        print("Error: set HUB_OPERATOR_TOKEN or pass --token", file=sys.stderr)
        return 2

    client = HubClient(args.base_url, args.token)
    needs_messages = any(c in {"empty_content", "part_kinds"} for c in args.checks)
    try:
        messages = client.all_messages(args.channel_id) if needs_messages else []
        results = [
            CHECKS[name](
                client,
                messages,
                channel_id=args.channel_id,
                apply_reconcile=args.apply_reconcile,
            )
            for name in args.checks
        ]
    except urllib.error.HTTPError as exc:
        print(f"HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')}", file=sys.stderr)
        return 2

    if args.as_json:
        print(json.dumps([asdict(r) for r in results], indent=2))
    else:
        for r in results:
            status = "PASS" if r.ok else "FAIL"
            print(f"[{status}] {r.name}: {r.summary}")
    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
