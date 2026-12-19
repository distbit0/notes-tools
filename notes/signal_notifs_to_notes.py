from __future__ import annotations

import base64
import json
import os
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from loguru import logger

import dm_ledger
from message_notif_logging import (
    MessageLogEntry,
    ReplyContext,
    delete_unlinked_message_notes,
    save_message_notifications,
)
from notes_utils import (
    configure_logger,
    format_notification_label,
    send_persistent_desktop_notification,
)


NOTES_FILE = Path.home() / "notes/inbox-index.md"
LOG_PATH = Path(__file__).with_name("signal-notifs.log")
STATE_PATH = Path.home() / ".local/state/signal-notifs-state.json"
CAPTURE_SCRIPT = Path.home() / "dev/misc/messaging/signal_receive_capture.py"
RELINK_COMMAND = f"{Path.home() / 'dev/misc/messaging/signal_relink.py'} --show"
# Must match signal_receive_capture.py, which honours the same override.
ARCHIVE_DIR = Path(
    os.environ.get(
        "SIGNAL_RECEIVE_ARCHIVE_DIR",
        Path.home() / ".local/share/codex-messaging/signal-receive",
    )
).expanduser()
SIGNAL_DATA_DIR = Path.home() / ".local/share/signal-cli/data"
SMALL_GROUP_MAX_PARTICIPANTS = 15
OBJECT_REPLACEMENT_CHARACTER = "￼"
SELF_NAME = "me"
UNLINKED_DEVICE_ERRORS = ("Authorization failed", "is not registered")


@dataclass(frozen=True)
class SignalAccount:
    self_uuid: str
    database_path: Path


@dataclass(frozen=True)
class GroupInfo:
    name: str
    member_count: int
    muted: bool


@dataclass(frozen=True)
class IncomingMessage:
    envelope: dict[str, Any]
    data_message: dict[str, Any]
    is_edit: bool

    @property
    def sender_uuid(self) -> str:
        sender_uuid = self.envelope.get("sourceUuid")
        if not isinstance(sender_uuid, str) or not sender_uuid:
            raise RuntimeError("Signal envelope is missing sourceUuid")
        return sender_uuid

    @property
    def timestamp_ms(self) -> int:
        timestamp_ms = self.data_message.get("timestamp")
        if not isinstance(timestamp_ms, int) or timestamp_ms <= 0:
            raise RuntimeError("Signal data message is missing its timestamp")
        return timestamp_ms

    @property
    def group_id(self) -> str | None:
        group_info = self.data_message.get("groupInfo")
        if group_info is None:
            return None
        group_id = group_info.get("groupId")
        if not isinstance(group_id, str) or not group_id:
            raise RuntimeError("Signal group message is missing groupId")
        return group_id


def load_signal_account() -> SignalAccount:
    accounts_payload = json.loads(
        (SIGNAL_DATA_DIR / "accounts.json").read_text(encoding="utf-8")
    )
    accounts = accounts_payload.get("accounts")
    if not isinstance(accounts, list) or len(accounts) != 1:
        raise RuntimeError("Expected exactly one signal-cli account")
    account = accounts[0]
    self_uuid = account.get("uuid")
    account_path = account.get("path")
    if not isinstance(self_uuid, str) or not self_uuid:
        raise RuntimeError("signal-cli account is missing its uuid")
    if not isinstance(account_path, str) or not account_path:
        raise RuntimeError("signal-cli account is missing its data path")
    return SignalAccount(
        self_uuid=self_uuid,
        database_path=SIGNAL_DATA_DIR / f"{account_path}.d/account.db",
    )


def load_processed_archives(path: Path) -> set[str]:
    if not path.exists():
        return set()
    payload = json.loads(path.read_text(encoding="utf-8"))
    processed = payload.get("processed_archives") if isinstance(payload, dict) else None
    if not isinstance(processed, list) or not all(
        isinstance(name, str) for name in processed
    ):
        raise RuntimeError(f"Invalid Signal state file: {path}")
    return set(processed)


def save_processed_archives(path: Path, processed: set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"processed_archives": sorted(processed)}, indent=2) + "\n",
        encoding="utf-8",
    )


def notify_signal_relink_needed() -> None:
    send_persistent_desktop_notification(
        app_name="Signal",
        summary="Signal notification sync needs re-linking",
        body=f"signal-cli's linked device was removed. Run:\n{RELINK_COMMAND}",
        category="signal",
    )


@dataclass(frozen=True)
class CaptureResult:
    archive_path: Path | None
    error: RuntimeError | None


def capture_signal_envelopes(archive_dir: Path) -> CaptureResult:
    """Receive queued envelopes only through the archiving capture script."""
    # No outer timeout: signal-cli receive returns once the queue is drained,
    # and killing it mid-capture strands envelopes in a .partial file.
    completed = subprocess.run(
        [str(CAPTURE_SCRIPT)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "SIGNAL_RECEIVE_ARCHIVE_DIR": str(archive_dir)},
        check=False,
    )
    stderr = completed.stderr.strip()
    if stderr:
        logger.info(f"Signal capture stderr:\n{stderr}")

    prefix = "Signal receive output captured at "
    archive_path = next(
        (
            Path(line.removeprefix(prefix).strip())
            for line in stderr.splitlines()
            if line.startswith(prefix)
        ),
        None,
    )
    if completed.returncode != 0:
        if any(error in stderr for error in UNLINKED_DEVICE_ERRORS):
            try:
                notify_signal_relink_needed()
            except Exception as exc:
                logger.warning(f"Failed to send Signal re-link notification: {exc}")
        return CaptureResult(
            archive_path,
            RuntimeError(
                f"Signal capture exited with status {completed.returncode}: "
                f"{stderr[-500:] or 'no stderr'}"
            ),
        )
    if archive_path is None:
        return CaptureResult(
            None, RuntimeError("Signal capture did not report its archive path")
        )
    return CaptureResult(archive_path, None)


def unprocessed_archives(archive_dir: Path, processed: set[str]) -> list[Path]:
    # Completed captures are renamed to *.jsonl; in-progress ones are hidden .partial files.
    return sorted(
        path
        for path in archive_dir.glob("signal-receive-*.jsonl")
        if path.name not in processed
    )


def read_envelopes(paths: Iterable[Path]) -> list[dict[str, Any]]:
    envelopes: list[dict[str, Any]] = []
    for path in paths:
        for line_number, line in enumerate(
            # Split on "\n" only: str.splitlines() also breaks on U+2028 and
            # similar characters, which can appear unescaped inside message text.
            path.read_text(encoding="utf-8").split("\n"), start=1
        ):
            if not line.strip():
                continue
            record = json.loads(line)
            envelope = record.get("envelope") if isinstance(record, dict) else None
            if not isinstance(envelope, dict):
                raise RuntimeError(f"{path}:{line_number} has no Signal envelope")
            envelopes.append(envelope)
    return envelopes


def read_message_keys(envelopes: Iterable[dict[str, Any]]) -> set[tuple[str, int]]:
    """Messages the user has already read on another linked device."""
    keys: set[tuple[str, int]] = set()
    for envelope in envelopes:
        sync_message = envelope.get("syncMessage") or {}
        for read_message in sync_message.get("readMessages") or []:
            sender_uuid = read_message.get("senderUuid")
            timestamp_ms = read_message.get("timestamp")
            if isinstance(sender_uuid, str) and isinstance(timestamp_ms, int):
                keys.add((sender_uuid, timestamp_ms))
    return keys


def sender_names(envelopes: Iterable[dict[str, Any]]) -> dict[str, str]:
    names: dict[str, str] = {}
    for envelope in envelopes:
        sender_uuid = envelope.get("sourceUuid")
        sender_name = envelope.get("sourceName")
        if isinstance(sender_uuid, str) and isinstance(sender_name, str):
            if sender_name.strip():
                names[sender_uuid] = sender_name.strip()
    return names


def has_content(data_message: dict[str, Any]) -> bool:
    return bool(
        data_message.get("message")
        or data_message.get("attachments")
        or data_message.get("sticker")
        or data_message.get("contacts")
    )


def incoming_messages(
    envelopes: Iterable[dict[str, Any]], self_uuid: str
) -> list[IncomingMessage]:
    messages: list[IncomingMessage] = []
    for envelope in envelopes:
        if envelope.get("sourceUuid") == self_uuid:
            continue
        edit_message = envelope.get("editMessage")
        if isinstance(edit_message, dict):
            data_message, is_edit = edit_message.get("dataMessage"), True
        else:
            data_message, is_edit = envelope.get("dataMessage"), False
        # Reactions, deletions, pins, group updates and calls carry no message content.
        if not isinstance(data_message, dict) or not has_content(data_message):
            continue
        messages.append(IncomingMessage(envelope, data_message, is_edit))
    return sorted(messages, key=lambda message: message.timestamp_ms)


def mentions_self(message: IncomingMessage, self_uuid: str) -> bool:
    mentioned = any(
        mention.get("uuid") == self_uuid
        for mention in message.data_message.get("mentions") or []
    )
    quote = message.data_message.get("quote") or {}
    return mentioned or quote.get("authorUuid") == self_uuid


def display_name(
    uuid: str, names: dict[str, str], self_uuid: str, number: Any = None
) -> str:
    if uuid == self_uuid:
        return SELF_NAME
    if uuid in names:
        return names[uuid]
    if isinstance(number, str) and number:
        return number
    return uuid


def render_mentions(
    text: str | None,
    mentions: list[dict[str, Any]],
    names: dict[str, str],
    self_uuid: str,
) -> str | None:
    if not text or not mentions:
        return text
    # Each mention occupies one placeholder character; replacing them in order
    # avoids converting Signal's UTF-16 offsets to Python indices.
    rendered = text
    for mention in sorted(mentions, key=lambda mention: mention.get("start", 0)):
        mention_uuid = mention.get("uuid")
        name = (
            display_name(mention_uuid, names, self_uuid)
            if isinstance(mention_uuid, str)
            else str(mention.get("name") or "")
        )
        rendered = rendered.replace(OBJECT_REPLACEMENT_CHARACTER, f"@{name}", 1)
    return rendered


def signal_message_id(sender_uuid: str, timestamp_ms: int) -> str:
    # Signal identifies a message by its author and sent timestamp.
    return f"{sender_uuid}:{timestamp_ms}"


def reply_context(
    data_message: dict[str, Any], names: dict[str, str], self_uuid: str
) -> ReplyContext | None:
    quote = data_message.get("quote")
    if not isinstance(quote, dict):
        return None
    author_uuid = quote.get("authorUuid")
    quote_timestamp_ms = quote.get("id")
    return ReplyContext(
        sender_name=(
            display_name(author_uuid, names, self_uuid, quote.get("authorNumber"))
            if isinstance(author_uuid, str)
            else None
        ),
        raw_text=quote.get("text"),
        timestamp_ms=quote_timestamp_ms if isinstance(quote_timestamp_ms, int) else None,
        message_id=(
            signal_message_id(author_uuid, quote_timestamp_ms)
            if isinstance(author_uuid, str) and isinstance(quote_timestamp_ms, int)
            else None
        ),
    )


def protobuf_varint(buffer: bytes, index: int) -> tuple[int, int]:
    shift = value = 0
    while True:
        byte = buffer[index]
        index += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return value, index


def protobuf_varint_field(buffer: bytes, field_number: int) -> int | None:
    index = 0
    found: int | None = None
    while index < len(buffer):
        key, index = protobuf_varint(buffer, index)
        number, wire_type = key >> 3, key & 7
        if wire_type == 0:
            value, index = protobuf_varint(buffer, index)
            if number == field_number:
                found = value
        elif wire_type == 2:
            length, index = protobuf_varint(buffer, index)
            index += length
        elif wire_type == 1:
            index += 8
        elif wire_type == 5:
            index += 4
        else:
            raise RuntimeError(f"Unsupported protobuf wire type {wire_type}")
    return found


# StorageService.proto GroupV2Record field 6 is mutedUntilTimestamp. signal-cli
# exposes group mute state through no command, only through this synced record.
GROUP_MUTED_UNTIL_FIELD = 6


def group_muted_until(database_path: Path, group_id: str) -> int:
    connection = sqlite3.connect(f"file:{database_path}?mode=ro", uri=True)
    try:
        row = connection.execute(
            "SELECT storage_record FROM group_v2 WHERE group_id = ?",
            (base64.b64decode(group_id),),
        ).fetchone()
    finally:
        connection.close()
    if row is None or row[0] is None:
        raise RuntimeError(f"signal-cli has no storage record for group {group_id}")
    return protobuf_varint_field(row[0], GROUP_MUTED_UNTIL_FIELD) or 0


def load_groups(database_path: Path, group_ids: set[str]) -> dict[str, GroupInfo]:
    completed = subprocess.run(
        ["signal-cli", "-o", "json", "listGroups", "-d"],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"signal-cli listGroups exited with status {completed.returncode}: "
            f"{completed.stderr.strip()[-500:] or 'no stderr'}"
        )
    groups_by_id = {group["id"]: group for group in json.loads(completed.stdout)}
    now_ms = int(time.time() * 1000)
    groups: dict[str, GroupInfo] = {}
    for group_id in group_ids:
        group = groups_by_id.get(group_id)
        if group is None:
            raise RuntimeError(f"signal-cli does not list group {group_id}")
        groups[group_id] = GroupInfo(
            name=str(group.get("name") or ""),
            member_count=len(group.get("members") or []),
            muted=group_muted_until(database_path, group_id) > now_ms,
        )
    return groups


def is_small_unmuted_group(group: GroupInfo) -> bool:
    return not group.muted and group.member_count < SMALL_GROUP_MAX_PARTICIPANTS


def message_kind(
    message: IncomingMessage,
    self_uuid: str,
    groups: dict[str, GroupInfo],
) -> str | None:
    group_id = message.group_id
    if group_id is None:
        return "dm"
    if group_id in groups and is_small_unmuted_group(groups[group_id]):
        return "group"
    if mentions_self(message, self_uuid):
        return "mention"
    return None


def build_entry(
    message: IncomingMessage,
    kind: str,
    names: dict[str, str],
    self_uuid: str,
    groups: dict[str, GroupInfo],
) -> MessageLogEntry:
    sender_name = display_name(
        message.sender_uuid, names, self_uuid, message.envelope.get("sourceNumber")
    )
    group_id = message.group_id
    conversation_name = None
    if group_id is not None:
        group_name = (message.data_message.get("groupInfo") or {}).get("groupName")
        if not group_name and group_id in groups:
            group_name = groups[group_id].name
        conversation_name = group_name or f"group {group_id}"
    raw_text = render_mentions(
        message.data_message.get("message"),
        message.data_message.get("mentions") or [],
        names,
        self_uuid,
    )
    label = format_notification_label(
        sender_name=sender_name,
        raw_text=f"(edited) {raw_text}" if message.is_edit and raw_text else raw_text,
        conversation_name=conversation_name,
        is_group_mention=kind == "mention",
    )
    return MessageLogEntry(
        source="signal",
        kind=f"{kind} edit" if message.is_edit else kind,
        label=label,
        url=None,
        conversation_id=group_id or message.sender_uuid,
        conversation_name=conversation_name or sender_name,
        sender_name=sender_name,
        message_id=signal_message_id(message.sender_uuid, message.timestamp_ms),
        timestamp_ms=message.timestamp_ms,
        raw_text=raw_text,
        reply=reply_context(message.data_message, names, self_uuid),
    )


def dm_ledger_records(
    envelopes: list[dict[str, Any]], self_uuid: str
) -> list[dict[str, Any]]:
    """Both sides of every direct message in the envelopes, read or not, and the
    user's own messages in every group."""
    names = sender_names(envelopes)
    records: list[dict[str, Any]] = []
    for envelope in envelopes:
        # The user's own messages arrive as sync messages from their other devices.
        sent = (envelope.get("syncMessage") or {}).get("sentMessage")
        if isinstance(sent, dict):
            from_me, container, data_message = True, sent, sent
            peer_uuid, author_uuid = sent.get("destinationUuid"), self_uuid
            peer_number = sent.get("destinationNumber")
        elif envelope.get("sourceUuid") != self_uuid:
            from_me, container, data_message = False, envelope, envelope.get("dataMessage")
            peer_uuid = author_uuid = envelope.get("sourceUuid")
            peer_number = envelope.get("sourceNumber")
        else:
            continue
        edit = container.get("editMessage")
        if isinstance(edit, dict):
            data_message = edit.get("dataMessage")
        if not isinstance(data_message, dict) or not has_content(data_message):
            continue
        timestamp_ms = data_message.get("timestamp")
        if not isinstance(timestamp_ms, int) or timestamp_ms <= 0:
            raise RuntimeError("Signal message is missing its timestamp")
        group_info = data_message.get("groupInfo")
        if group_info:
            # Other members' group messages are not recorded.
            if not from_me:
                continue
            conversation_type = "group"
            conversation_id = group_info.get("groupId")
            if not isinstance(conversation_id, str) or not conversation_id:
                raise RuntimeError("Signal group message is missing groupId")
            conversation_name = group_info.get("groupName") or f"group {conversation_id}"
        else:
            if not isinstance(peer_uuid, str) or not peer_uuid:
                raise RuntimeError("Signal direct message is missing its conversation uuid")
            conversation_type, conversation_id = "dm", peer_uuid
            conversation_name = (
                "Note to Self"
                if peer_uuid == self_uuid
                else display_name(peer_uuid, names, self_uuid, peer_number)
            )
        quote = data_message.get("quote") or {}
        records.append(
            dm_ledger.ledger_record(
                conversation_type=conversation_type,
                conversation_id=conversation_id,
                conversation_name=conversation_name,
                message_id=signal_message_id(author_uuid, timestamp_ms),
                timestamp_ms=timestamp_ms,
                from_me=from_me,
                sender_name=SELF_NAME if from_me else conversation_name,
                text=render_mentions(
                    data_message.get("message"),
                    data_message.get("mentions") or [],
                    names,
                    self_uuid,
                ),
                reply_to_message_id=(
                    signal_message_id(quote["authorUuid"], quote["id"])
                    if isinstance(quote.get("authorUuid"), str)
                    and isinstance(quote.get("id"), int)
                    else None
                ),
                edited=isinstance(edit, dict),
            )
        )
    return sorted(records, key=lambda record: record["timestamp_ms"])


def collect_entries(
    envelopes: list[dict[str, Any]],
    account: SignalAccount,
    load_group_info=load_groups,
) -> list[MessageLogEntry]:
    already_read = read_message_keys(envelopes)
    names = sender_names(envelopes)
    unread_messages = [
        message
        for message in incoming_messages(envelopes, account.self_uuid)
        if (message.sender_uuid, message.timestamp_ms) not in already_read
    ]
    group_ids = {
        message.group_id for message in unread_messages if message.group_id is not None
    }
    groups = (
        load_group_info(account.database_path, group_ids) if group_ids else {}
    )
    entries: list[MessageLogEntry] = []
    for message in unread_messages:
        kind = message_kind(message, account.self_uuid, groups)
        if kind is not None:
            entries.append(build_entry(message, kind, names, account.self_uuid, groups))
    return entries


def run() -> int:
    configure_logger(LOG_PATH)
    account = load_signal_account()
    processed = load_processed_archives(STATE_PATH)

    capture = capture_signal_envelopes(ARCHIVE_DIR)
    if capture.error is not None:
        # Still process archives captured earlier by this script or other agents.
        logger.error(str(capture.error))

    archives = unprocessed_archives(ARCHIVE_DIR, processed)
    envelopes = read_envelopes(archives)
    # Before notifications and the processed-archive state: a failure here
    # retries the archives without repeating desktop notifications.
    dm_ledger.append_records("signal", dm_ledger_records(envelopes, account.self_uuid))
    entries = collect_entries(envelopes, account)

    if entries:
        for entry in entries:
            logger.info(f"Added: {entry.label}")
            send_persistent_desktop_notification(
                app_name="Signal", summary=entry.label, category="signal"
            )
        save_message_notifications(NOTES_FILE, NOTES_FILE.parent, entries)
    else:
        logger.info("No new Signal DMs, small-group messages or mentions")
        deleted_message_notes = delete_unlinked_message_notes(NOTES_FILE.parent)
        if deleted_message_notes:
            logger.info(f"Deleted {len(deleted_message_notes)} unlinked message notes")

    processed.update(archive.name for archive in archives)
    save_processed_archives(STATE_PATH, processed)
    logger.info(
        f"Processed {len(archives)} Signal archive(s) into {len(entries)} notification(s)"
    )

    # An empty capture records nothing; dropping this run's own empty archive
    # keeps the shared archive directory from gaining a file every 15 minutes.
    captured_archive = capture.archive_path
    if captured_archive is not None and captured_archive.stat().st_size == 0:
        captured_archive.unlink()
        processed.discard(captured_archive.name)
        save_processed_archives(STATE_PATH, processed)

    if capture.error is not None:
        raise capture.error
    return 0


def main() -> int:
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
