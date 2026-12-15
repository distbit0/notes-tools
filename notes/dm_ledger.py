"""A private local record of the user's conversations, kept outside the vault.

The message importers append one JSON object per message to
`<LEDGER_DIR>/<source>.jsonl`, whether or not the message was read. The notes
vault's inbox triage reads it to see whether the user has already replied to a
notified message, and `scheduled-distill-assistant-chats` reads its DMs.
Records are never rewritten. A message is appended again when its text is
edited on Telegram, and may be appended again when an importer run is retried,
so readers deduplicate by (source, conversation_id, message_id) and keep the
last record.

`edited` marks a message that had been edited when it was recorded. A Telegram
edit keeps the message's own id and time. A Signal edit is a record with its
own id and time. WhatsApp and Slack edits made after a message was recorded
are not captured.

`conversation_type` says what a record covers:

- "dm": a one-to-one conversation. Both sides are recorded.
- "group": a group chat, group DM or channel. Only the user's own messages are
  recorded (`from_me` is always true), which is enough to tell whether and
  when they answered a notified message without keeping everyone else's
  messages. Which groups are covered depends on the source: Telegram records
  the groups that can raise notifications (small unmuted groups and groups
  where the user has been mentioned); Signal, Slack and X record every group.

Records written before 10 Dec 2026 lack `conversation_type`; they are all DMs.
`conversation_id` and `message_id` use the same values as the msg notes'
`msg-thread` and `Message ID`, or, for X, the conversation id in the inbox
line's URL. `reply_to_message_id` is the message the user's message quoted or
the thread it replied in. `text` is None for a message without text and for an
X Chat message that the legacy X DM inbox does not mirror: the importer reads
only X Chat's plaintext envelopes, since most X Chat messages are end-to-end
encrypted with keys only X's own client holds.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


LEDGER_DIR = Path.home() / ".local/share/notes-tools/dm-ledger"
CONVERSATION_TYPES = ("dm", "group")


def ledger_record(
    *,
    conversation_id: str,
    conversation_name: str,
    message_id: str,
    timestamp_ms: int,
    from_me: bool,
    sender_name: str,
    text: str | None,
    reply_to_message_id: str | None = None,
    edited: bool = False,
    conversation_type: str = "dm",
) -> dict[str, Any]:
    if conversation_type not in CONVERSATION_TYPES:
        raise ValueError(f"Unknown ledger conversation type: {conversation_type!r}")
    if conversation_type == "group" and not from_me:
        raise ValueError("Group ledger records hold only the user's own messages")
    return {
        "conversation_type": conversation_type,
        "conversation_id": conversation_id,
        "conversation_name": conversation_name,
        "message_id": message_id,
        "timestamp_ms": timestamp_ms,
        "from_me": from_me,
        "sender_name": sender_name,
        "text": text,
        "reply_to_message_id": reply_to_message_id,
        "edited": edited,
    }


def read_records(source: str) -> list[dict[str, Any]]:
    path = LEDGER_DIR / f"{source}.jsonl"
    if not path.exists():
        return []
    content = path.read_bytes()
    # A crash mid-append leaves a partial last line, which is not a record.
    return [json.loads(line) for line in content[: content.rfind(b"\n") + 1].splitlines()]


def append_records(source: str, records: list[dict[str, Any]]) -> None:
    if not records:
        return
    LEDGER_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = LEDGER_DIR / f"{source}.jsonl"
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(descriptor, "r+b") as handle:
        # A crash mid-append leaves a partial last line; drop it so the next
        # record does not merge into it. Writes still go to the end (O_APPEND).
        size = handle.seek(0, os.SEEK_END)
        if size:
            handle.seek(size - 1)
            if handle.read(1) != b"\n":
                handle.seek(0)
                handle.truncate(handle.read().rfind(b"\n") + 1)
        handle.write(
            "".join(
                json.dumps({"source": source, **record}, ensure_ascii=False) + "\n"
                for record in records
            ).encode("utf-8")
        )
        handle.flush()
        os.fsync(handle.fileno())
