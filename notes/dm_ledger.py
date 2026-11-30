"""A private local record of both sides of every direct-message conversation.

The message importers append one JSON object per message to
`<LEDGER_DIR>/<source>.jsonl`, whether or not the message was read or sent by
the user. The notes vault's `scheduled-distill-assistant-chats` job reads it.
Records are never rewritten, and a message may be appended more than once
when an importer run is retried, so readers deduplicate by
(source, conversation_id, message_id).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


LEDGER_DIR = Path.home() / ".local/share/notes-tools/dm-ledger"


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
) -> dict[str, Any]:
    return {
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
