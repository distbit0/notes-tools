"""Append both sides of every WhatsApp one-to-one DM to the private DM ledger.

WhatsApp is read only through wacli (github.com/openclaw/wacli), a linked
device: `wacli sync --once` receives new messages into wacli's local store,
and every read goes through `wacli --read-only`. Nothing here can send on
WhatsApp; the user allows WhatsApp for reading only. A broken link needs a
fresh QR scan by the user (/home/pimania/dev/misc/messaging/wacli_relink.py).
"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import dm_ledger


WACLI = Path.home() / ".local/bin/wacli"
STATE_PATH = Path.home() / ".local/state/whatsapp-dm-ledger-state.json"
# A message can reach wacli after newer ones (an offline sender, history sync),
# so each run re-reads this far behind its cursor and skips ids it recorded.
OVERLAP = timedelta(days=2)
# A first run records DMs from this far back.
INITIAL_LOOKBACK = timedelta(days=7)
LIST_LIMIT = 100_000
# One-to-one chats; groups (g.us), broadcasts and newsletters are not DMs.
DM_SERVERS = {"s.whatsapp.net", "lid"}
SELF_NAME = "me"
SYNC_COMMAND = [
    str(WACLI),
    "sync",
    "--once",
    # Never show the account as online.
    "--presence-mode",
    "quiet",
    "--idle-exit",
    "30s",
    "--max-reconnect",
    "1m",
    # Another wacli writer (an agent's on-demand sync) holds the store lock.
    "--lock-wait",
    "60s",
]


def sync() -> None:
    # The output can quote messages, so only the last error line is shown.
    result = subprocess.run(SYNC_COMMAND, capture_output=True, text=True, timeout=240)
    if result.returncode != 0:
        error_lines = result.stderr.strip().splitlines() or ["no error output"]
        raise RuntimeError(f"wacli sync failed with exit code {result.returncode}: {error_lines[-1]}")


def list_messages(after: datetime) -> list[dict[str, Any]]:
    result = subprocess.run(
        [
            str(WACLI),
            "--read-only",
            "--json",
            "messages",
            "list",
            "--after",
            after.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "--asc",
            "--limit",
            str(LIST_LIMIT),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        error_lines = result.stderr.strip().splitlines() or ["no error output"]
        raise RuntimeError(f"wacli messages list failed with exit code {result.returncode}: {error_lines[-1]}")
    payload = json.loads(result.stdout)
    if payload.get("success") is not True:
        raise RuntimeError(f"wacli messages list reported failure: {payload.get('error')}")
    messages = payload["data"]["messages"]
    if len(messages) >= LIST_LIMIT:
        raise RuntimeError(f"wacli returned {len(messages)} messages, the list limit; some would be missed")
    return messages


def timestamp_ms(message: dict[str, Any]) -> int:
    return int(datetime.fromisoformat(message["Timestamp"]).timestamp() * 1000)


def is_dm(message: dict[str, Any]) -> bool:
    return message["ChatJID"].rpartition("@")[2] in DM_SERVERS


def has_content(message: dict[str, Any]) -> bool:
    # Reactions are not messages, a revoked message has lost its content, and
    # wacli shows protocol and system messages with neither text nor media.
    return (
        not message["ReactionToID"]
        and not message["Revoked"]
        and bool(message["Text"] or message["MediaType"])
    )


def conversation_name(message: dict[str, Any]) -> str:
    # wacli names a chat by its JID when it knows no name; show the phone
    # number then, as the Signal importer does.
    user, _, server = message["ChatJID"].partition("@")
    if message["ChatName"] in ("", message["ChatJID"]):
        return f"+{user}" if server == "s.whatsapp.net" else message["ChatJID"]
    return message["ChatName"]


def load_state(path: Path, now: datetime) -> dict[str, Any]:
    if not path.exists():
        # The first read window then starts INITIAL_LOOKBACK back.
        return {"cursor_ms": int((now - INITIAL_LOOKBACK + OVERLAP).timestamp() * 1000), "recorded": {}}
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state.get("cursor_ms"), int) or not isinstance(state.get("recorded"), dict):
        raise RuntimeError(f"Invalid WhatsApp DM ledger state: {path}")
    return state


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def read_window_start_ms(state: dict[str, Any]) -> int:
    return state["cursor_ms"] - int(OVERLAP.total_seconds() * 1000)


def collect_records(
    messages: list[dict[str, Any]], state: dict[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Both sides of the DMs in `messages` not yet recorded, and the next state."""
    window_start_ms = read_window_start_ms(state)
    recorded = dict(state["recorded"])
    cursor_ms = state["cursor_ms"]
    records = []
    for message in messages:
        message_ms = timestamp_ms(message)
        cursor_ms = max(cursor_ms, message_ms)
        if message_ms < window_start_ms or not is_dm(message) or not has_content(message):
            continue
        key = f"{message['ChatJID']}/{message['MsgID']}"
        if key in recorded:
            continue
        recorded[key] = message_ms
        name = conversation_name(message)
        records.append(
            dm_ledger.ledger_record(
                conversation_id=message["ChatJID"],
                conversation_name=name,
                message_id=message["MsgID"],
                timestamp_ms=message_ms,
                from_me=bool(message["FromMe"]),
                sender_name=SELF_NAME if message["FromMe"] else name,
                text=message["Text"] or message["MediaCaption"] or None,
                # wacli keeps only the latest text of an edited message.
                edited=bool(message["Edited"]),
            )
        )
    next_state = {"cursor_ms": cursor_ms, "recorded": recorded}
    keep_from_ms = read_window_start_ms(next_state)
    next_state["recorded"] = {key: ms for key, ms in recorded.items() if ms >= keep_from_ms}
    return records, next_state


def main() -> int:
    sync()
    state = load_state(STATE_PATH, datetime.now(tz=timezone.utc))
    window_start = datetime.fromtimestamp(read_window_start_ms(state) / 1000, tz=timezone.utc)
    records, next_state = collect_records(list_messages(window_start), state)
    # Appending first means a crash before the state write only repeats records.
    dm_ledger.append_records("whatsapp", records)
    save_state(STATE_PATH, next_state)
    print(f"Appended {len(records)} WhatsApp DM messages to the DM ledger.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
