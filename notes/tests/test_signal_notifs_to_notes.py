import json
from pathlib import Path
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
NOTES_DIR = REPO_ROOT / "notes"

if str(NOTES_DIR) not in sys.path:
    sys.path.insert(0, str(NOTES_DIR))

import signal_notifs_to_notes as signal_notifs  # noqa: E402


SELF_UUID = "00000000-0000-4000-8000-000000000000"
CONTACT_UUID = "11111111-1111-4111-8111-111111111111"
OTHER_UUID = "22222222-2222-4222-8222-222222222222"
SMALL_GROUP_ID = "c21hbGwtZ3JvdXA="
MUTED_GROUP_ID = "bXV0ZWQtZ3JvdXA="
LARGE_GROUP_ID = "bGFyZ2UtZ3JvdXA="
GROUPS = {
    SMALL_GROUP_ID: signal_notifs.GroupInfo("Small group", 4, muted=False),
    MUTED_GROUP_ID: signal_notifs.GroupInfo("Muted group", 4, muted=True),
    LARGE_GROUP_ID: signal_notifs.GroupInfo("Large group", 400, muted=False),
}
ACCOUNT = signal_notifs.SignalAccount(SELF_UUID, Path("/nonexistent/account.db"))


def envelope(
    timestamp_ms: int,
    text: str | None = "hello",
    *,
    sender_uuid: str = CONTACT_UUID,
    sender_name: str = "Contact",
    group_id: str | None = None,
    **data_fields,
) -> dict:
    data_message = {"timestamp": timestamp_ms, "message": text, **data_fields}
    if group_id is not None:
        data_message["groupInfo"] = {
            "groupId": group_id,
            "groupName": GROUPS[group_id].name,
            "type": "DELIVER",
        }
    return {
        "source": sender_uuid,
        "sourceUuid": sender_uuid,
        "sourceName": sender_name,
        "timestamp": timestamp_ms,
        "dataMessage": data_message,
    }


def read_sync(sender_uuid: str, timestamp_ms: int) -> dict:
    return {
        "sourceUuid": SELF_UUID,
        "sourceName": "Self",
        "syncMessage": {
            "readMessages": [{"senderUuid": sender_uuid, "timestamp": timestamp_ms}]
        },
    }


def collect(envelopes: list[dict]) -> list:
    return signal_notifs.collect_entries(
        envelopes, ACCOUNT, load_group_info=lambda _path, _ids: GROUPS
    )


def test_unread_dm_becomes_entry_and_read_dm_is_skipped() -> None:
    entries = collect(
        [
            envelope(1_000, "seen on phone"),
            envelope(2_000, "still unread"),
            read_sync(CONTACT_UUID, 1_000),
        ]
    )

    assert [(entry.kind, entry.raw_text) for entry in entries] == [
        ("dm", "still unread")
    ]
    assert entries[0].label == "Contact: still unread"
    assert entries[0].conversation_id == CONTACT_UUID
    assert entries[0].message_id == f"{CONTACT_UUID}:2000"


def test_own_messages_and_contentless_envelopes_are_skipped() -> None:
    reaction = envelope(
        2_000, None, reaction={"emoji": "👍", "targetSentTimestamp": 1_000}
    )
    entries = collect(
        [envelope(1_000, "from my phone", sender_uuid=SELF_UUID), reaction]
    )

    assert entries == []


def test_group_rules_match_telegram_small_unmuted_groups_and_mentions() -> None:
    mention = {"uuid": SELF_UUID, "start": 4, "length": 1}
    entries = collect(
        [
            envelope(1_000, "small group chat", group_id=SMALL_GROUP_ID),
            envelope(2_000, "muted small group chat", group_id=MUTED_GROUP_ID),
            envelope(3_000, "large group chatter", group_id=LARGE_GROUP_ID),
            envelope(
                4_000,
                "hey ￼ look",
                group_id=LARGE_GROUP_ID,
                mentions=[mention],
            ),
            envelope(
                5_000,
                "agreed",
                group_id=LARGE_GROUP_ID,
                quote={"id": 900, "authorUuid": SELF_UUID, "text": "my point"},
            ),
        ]
    )

    assert [(entry.kind, entry.raw_text) for entry in entries] == [
        ("group", "small group chat"),
        ("mention", "hey @me look"),
        ("mention", "agreed"),
    ]
    assert entries[0].label == "Small group | Contact: small group chat"
    assert entries[1].label == "Large group | Contact: @hey @me look"
    assert entries[2].reply.sender_name == "me"
    assert entries[2].reply.raw_text == "my point"
    assert entries[2].reply.message_id == f"{SELF_UUID}:900"


def test_edit_is_recorded_as_edited_message() -> None:
    edit = {
        "sourceUuid": CONTACT_UUID,
        "sourceName": "Contact",
        "editMessage": {
            "targetSentTimestamp": 1_000,
            "dataMessage": {"timestamp": 2_000, "message": "fixed typo"},
        },
    }

    [entry] = collect([edit])

    assert entry.kind == "dm edit"
    assert entry.label == "Contact: (edited) fixed typo"


def test_group_info_is_only_loaded_for_group_messages() -> None:
    def fail_if_called(_path, _ids):
        raise AssertionError("listGroups should not run without group messages")

    entries = signal_notifs.collect_entries(
        [envelope(1_000)], ACCOUNT, load_group_info=fail_if_called
    )

    assert len(entries) == 1


def test_group_muted_until_reads_storage_record_field() -> None:
    master_key = b"\x0a\x02ab"
    muted_until = b"\x30\xff\xff\xff\xff\xff\xff\xff\xff\x7f"

    assert signal_notifs.protobuf_varint_field(
        master_key + muted_until, signal_notifs.GROUP_MUTED_UNTIL_FIELD
    ) == 2**63 - 1
    assert (
        signal_notifs.protobuf_varint_field(
            master_key, signal_notifs.GROUP_MUTED_UNTIL_FIELD
        )
        is None
    )


def test_unprocessed_archives_skip_partial_and_processed_captures(tmp_path) -> None:
    (tmp_path / "signal-receive-1.jsonl").write_text("")
    (tmp_path / "signal-receive-2.jsonl").write_text("")
    (tmp_path / ".signal-receive-3.partial").write_text("")

    archives = signal_notifs.unprocessed_archives(
        tmp_path, {"signal-receive-1.jsonl"}
    )

    assert [archive.name for archive in archives] == ["signal-receive-2.jsonl"]


def test_capture_uses_archiving_script_without_outer_timeout(monkeypatch, tmp_path):
    calls = []
    archive_path = tmp_path / "signal-receive-x.jsonl"

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(
            command, 0, stderr=f"Signal receive output captured at {archive_path}\n"
        )

    monkeypatch.setattr(signal_notifs.subprocess, "run", fake_run)

    result = signal_notifs.capture_signal_envelopes(tmp_path)

    [(command, kwargs)] = calls
    assert command == [str(signal_notifs.CAPTURE_SCRIPT)]
    assert "timeout" not in kwargs
    assert kwargs["env"]["SIGNAL_RECEIVE_ARCHIVE_DIR"] == str(tmp_path)
    assert result == signal_notifs.CaptureResult(archive_path, None)


def test_unlinked_device_requests_relink(monkeypatch, tmp_path) -> None:
    notifications = []
    monkeypatch.setattr(
        signal_notifs.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 1, stderr="Error: [403] Authorization failed!\n"
        ),
    )
    monkeypatch.setattr(
        signal_notifs,
        "send_persistent_desktop_notification",
        lambda **kwargs: notifications.append(kwargs["summary"]),
    )

    result = signal_notifs.capture_signal_envelopes(tmp_path)

    assert result.archive_path is None
    assert "status 1" in str(result.error)
    assert notifications == ["Signal notification sync needs re-linking"]


def test_run_processes_other_agents_archives_once(monkeypatch, tmp_path) -> None:
    notes_dir = tmp_path / "notes"
    notes_dir.mkdir()
    inbox = notes_dir / "inbox-index.md"
    inbox.write_text("# Inbox\n", encoding="utf-8")
    archive_dir = tmp_path / "archives"
    archive_dir.mkdir()
    other_agent_archive = archive_dir / "signal-receive-20260101T000000Z-aaaa.jsonl"
    other_agent_archive.write_text(
        json.dumps({"account": "+0", "envelope": envelope(1_000, "queued earlier")})
        + "\n",
        encoding="utf-8",
    )
    own_empty_archive = archive_dir / "signal-receive-20260102T000000Z-bbbb.jsonl"
    state_path = tmp_path / "state.json"

    def fake_capture(directory):
        own_empty_archive.write_text("")
        return signal_notifs.CaptureResult(own_empty_archive, None)

    monkeypatch.setattr(signal_notifs, "NOTES_FILE", inbox)
    monkeypatch.setattr(signal_notifs, "STATE_PATH", state_path)
    monkeypatch.setattr(signal_notifs, "ARCHIVE_DIR", archive_dir)
    monkeypatch.setattr(signal_notifs, "LOG_PATH", tmp_path / "signal.log")
    monkeypatch.setattr(signal_notifs, "load_signal_account", lambda: ACCOUNT)
    monkeypatch.setattr(signal_notifs, "capture_signal_envelopes", fake_capture)
    monkeypatch.setattr(
        signal_notifs, "send_persistent_desktop_notification", lambda **kwargs: None
    )

    assert signal_notifs.run() == 0
    first_inbox = inbox.read_text(encoding="utf-8")
    assert signal_notifs.run() == 0

    assert "new notif: signal: Contact: queued earlier [[msg - Signal - Contact - " in (
        first_inbox
    )
    assert inbox.read_text(encoding="utf-8") == first_inbox
    [note] = notes_dir.glob("msg - Signal - Contact - *.md")
    assert "queued earlier" in note.read_text(encoding="utf-8")
    assert not own_empty_archive.exists()
    assert json.loads(state_path.read_text())["processed_archives"] == [
        other_agent_archive.name
    ]


def test_run_processes_archives_before_reporting_capture_failure(
    monkeypatch, tmp_path
) -> None:
    inbox = tmp_path / "inbox-index.md"
    inbox.write_text("# Inbox\n", encoding="utf-8")
    archive_dir = tmp_path / "archives"
    archive_dir.mkdir()
    (archive_dir / "signal-receive-1.jsonl").write_text(
        json.dumps({"envelope": envelope(1_000, "captured before outage")}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(signal_notifs, "NOTES_FILE", inbox)
    monkeypatch.setattr(signal_notifs, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(signal_notifs, "ARCHIVE_DIR", archive_dir)
    monkeypatch.setattr(signal_notifs, "LOG_PATH", tmp_path / "signal.log")
    monkeypatch.setattr(signal_notifs, "load_signal_account", lambda: ACCOUNT)
    monkeypatch.setattr(
        signal_notifs,
        "capture_signal_envelopes",
        lambda _directory: signal_notifs.CaptureResult(
            None, RuntimeError("network down")
        ),
    )
    monkeypatch.setattr(
        signal_notifs, "send_persistent_desktop_notification", lambda **kwargs: None
    )

    with pytest.raises(RuntimeError, match="network down"):
        signal_notifs.run()

    assert "captured before outage" in inbox.read_text(encoding="utf-8")


def sent_sync(timestamp_ms: int, text: str, destination_uuid: str = CONTACT_UUID, **fields) -> dict:
    return {
        "sourceUuid": SELF_UUID,
        "sourceName": "Self",
        "syncMessage": {
            "sentMessage": {
                "destination": "+10000000000",
                "destinationNumber": "+10000000000",
                "destinationUuid": destination_uuid,
                "timestamp": timestamp_ms,
                "message": text,
                **fields,
            }
        },
    }


def test_dm_ledger_records_both_sides_of_dms_and_own_group_messages() -> None:
    # A group send names the group, not a destination.
    group_sent = sent_sync(
        5_000,
        "to the group",
        destination_uuid=None,
        groupInfo={"groupId": SMALL_GROUP_ID, "groupName": "Small group"},
        quote={"id": 3_000, "authorUuid": OTHER_UUID},
    )
    unnamed_group_sent = sent_sync(5_500, "again", destination_uuid=None, groupInfo={"groupId": SMALL_GROUP_ID})
    sent_edit = {
        "sourceUuid": SELF_UUID,
        "syncMessage": {
            "sentMessage": {
                "destinationUuid": CONTACT_UUID,
                "editMessage": {
                    "targetSentTimestamp": 2_000,
                    "dataMessage": {"timestamp": 6_000, "message": "my fixed reply"},
                },
            }
        },
    }
    records = signal_notifs.dm_ledger_records(
        [
            envelope(1_000, "seen on phone"),
            read_sync(CONTACT_UUID, 1_000),
            sent_sync(2_000, "my reply", quote={"id": 1_000, "authorUuid": CONTACT_UUID}),
            envelope(3_000, "group chatter", group_id=SMALL_GROUP_ID),
            envelope(4_000, None, reaction={"emoji": "👍", "targetSentTimestamp": 2_000}),
            group_sent,
            unnamed_group_sent,
            sent_edit,
            sent_sync(7_000, "reminder", destination_uuid=SELF_UUID),
        ],
        SELF_UUID,
    )

    assert [
        (r["conversation_type"], r["conversation_id"], r["conversation_name"], r["sender_name"], r["from_me"], r["text"], r["edited"])
        for r in records
    ] == [
        ("dm", CONTACT_UUID, "Contact", "Contact", False, "seen on phone", False),
        ("dm", CONTACT_UUID, "Contact", "me", True, "my reply", False),
        # Other members' group messages are left out; the user's own are kept.
        ("group", SMALL_GROUP_ID, "Small group", "me", True, "to the group", False),
        ("group", SMALL_GROUP_ID, f"group {SMALL_GROUP_ID}", "me", True, "again", False),
        ("dm", CONTACT_UUID, "Contact", "me", True, "my fixed reply", True),
        ("dm", SELF_UUID, "Note to Self", "me", True, "reminder", False),
    ]
    assert records[0]["message_id"] == f"{CONTACT_UUID}:1000"
    assert records[1]["message_id"] == f"{SELF_UUID}:2000"
    assert records[1]["reply_to_message_id"] == f"{CONTACT_UUID}:1000"
    # The group message id matches the msg notes' ids for the message it quoted.
    assert records[2]["message_id"] == f"{SELF_UUID}:5000"
    assert records[2]["reply_to_message_id"] == f"{OTHER_UUID}:3000"


def test_run_appends_archived_dms_to_the_ledger_once(monkeypatch, tmp_path, private_dm_ledger_dir) -> None:
    inbox = tmp_path / "inbox-index.md"
    inbox.write_text("# Inbox\n", encoding="utf-8")
    archive_dir = tmp_path / "archives"
    archive_dir.mkdir()
    (archive_dir / "signal-receive-1.jsonl").write_text(
        "".join(
            json.dumps({"envelope": item}) + "\n"
            for item in (envelope(1_000, "hi"), read_sync(CONTACT_UUID, 1_000), sent_sync(2_000, "hey"))
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(signal_notifs, "NOTES_FILE", inbox)
    monkeypatch.setattr(signal_notifs, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(signal_notifs, "ARCHIVE_DIR", archive_dir)
    monkeypatch.setattr(signal_notifs, "LOG_PATH", tmp_path / "signal.log")
    monkeypatch.setattr(signal_notifs, "load_signal_account", lambda: ACCOUNT)
    monkeypatch.setattr(
        signal_notifs,
        "capture_signal_envelopes",
        lambda _directory: signal_notifs.CaptureResult(None, RuntimeError("offline")),
    )
    monkeypatch.setattr(
        signal_notifs, "send_persistent_desktop_notification", lambda **kwargs: None
    )

    for _ in range(2):
        with pytest.raises(RuntimeError, match="offline"):
            signal_notifs.run()

    ledger = (private_dm_ledger_dir / "signal.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["text"] for line in ledger] == ["hi", "hey"]
    # The read DM reaches the ledger but, as before, not the inbox.
    assert "hi" not in inbox.read_text(encoding="utf-8")
