import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

import whatsapp_dm_ledger


DAY_MS = 86_400_000


def message(
    msg_id: str,
    minute: int,
    *,
    chat: str = "61400000001@s.whatsapp.net",
    name: str = "Alice",
    from_me: bool = False,
    text: str = "hi",
    media_type: str = "",
    caption: str = "",
    reaction_to: str = "",
    revoked: bool = False,
    edited: bool = False,
) -> dict:
    """A message shaped like `wacli --json messages list` output."""
    timestamp = datetime(2026, 12, 1, tzinfo=timezone.utc) + timedelta(minutes=minute)
    return {
        "ChatJID": chat,
        "ChatName": name,
        "MsgID": msg_id,
        "SenderJID": "" if from_me else chat,
        "SenderName": "" if from_me else name,
        "Timestamp": timestamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "FromMe": from_me,
        "Text": text,
        "MediaType": media_type,
        "MediaCaption": caption,
        "ReactionToID": reaction_to,
        "Revoked": revoked,
        "Edited": edited,
    }


def ms(minute: int) -> int:
    return int((datetime(2026, 12, 1, tzinfo=timezone.utc) + timedelta(minutes=minute)).timestamp() * 1000)


def test_records_both_sides_of_dms_and_skips_groups_reactions_and_empty_messages() -> None:
    messages = [
        message("A1", 1),
        message("A2", 2, from_me=True, text="my reply", edited=True),
        message("L1", 3, chat="123456789@lid", name="Bob", text="", media_type="image", caption="look"),
        message("V1", 4, text="", media_type="ptt"),
        message("G1", 5, chat="1203630@g.us", name="Group"),
        message("S1", 6, chat="status@broadcast", name="Status"),
        message("R1", 7, text="", reaction_to="A2"),
        message("X1", 8, text="", revoked=True),
        message("E1", 9, text=""),
    ]
    records, state = whatsapp_dm_ledger.collect_records(messages, {"cursor_ms": ms(0), "recorded": {}})

    assert [(record["message_id"], record["from_me"], record["sender_name"], record["text"]) for record in records] == [
        ("A1", False, "Alice", "hi"),
        ("A2", True, "me", "my reply"),
        ("L1", False, "Bob", "look"),
        ("V1", False, "Alice", None),
    ]
    assert [record["edited"] for record in records] == [False, True, False, False]
    assert records[2]["conversation_id"] == "123456789@lid"
    assert records[2]["conversation_name"] == "Bob"
    assert state["cursor_ms"] == ms(9)
    assert set(state["recorded"]) == {
        "61400000001@s.whatsapp.net/A1",
        "61400000001@s.whatsapp.net/A2",
        "123456789@lid/L1",
        "61400000001@s.whatsapp.net/V1",
    }


def test_unnamed_chats_are_named_by_phone_number() -> None:
    messages = [
        message("U1", 1, chat="61400000002@s.whatsapp.net", name="61400000002@s.whatsapp.net"),
        message("U2", 2, chat="99999@lid", name=""),
    ]
    records, _ = whatsapp_dm_ledger.collect_records(messages, {"cursor_ms": ms(0), "recorded": {}})

    assert [(record["conversation_name"], record["sender_name"]) for record in records] == [
        ("+61400000002", "+61400000002"),
        ("99999@lid", "99999@lid"),
    ]


def test_overlap_rereads_skip_recorded_messages_and_keep_late_arrivals() -> None:
    _, state = whatsapp_dm_ledger.collect_records([message("A1", 10)], {"cursor_ms": ms(0), "recorded": {}})

    # The next read repeats A1 and brings a message older than the cursor that arrived late.
    records, state = whatsapp_dm_ledger.collect_records([message("A0", 5), message("A1", 10), message("A2", 20)], state)

    assert [record["message_id"] for record in records] == ["A0", "A2"]
    assert state["cursor_ms"] == ms(20)


def test_recorded_ids_older_than_the_overlap_are_dropped() -> None:
    state = {"cursor_ms": ms(0), "recorded": {"old/1": ms(0) - 3 * DAY_MS, "recent/2": ms(0) - DAY_MS}}

    _, state = whatsapp_dm_ledger.collect_records([], state)

    assert state["recorded"] == {"recent/2": ms(0) - DAY_MS}


def test_first_run_reads_from_the_initial_lookback(tmp_path) -> None:
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    state = whatsapp_dm_ledger.load_state(tmp_path / "state.json", now)

    assert whatsapp_dm_ledger.read_window_start_ms(state) == int((now - timedelta(days=7)).timestamp() * 1000)
    assert state["recorded"] == {}


def test_saved_state_round_trips(tmp_path) -> None:
    path = tmp_path / "state.json"
    state = {"cursor_ms": ms(5), "recorded": {"chat/1": ms(5)}}

    whatsapp_dm_ledger.save_state(path, state)

    assert whatsapp_dm_ledger.load_state(path, datetime.now(tz=timezone.utc)) == state


def completed(stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)


def test_messages_are_read_only_through_read_only_wacli(monkeypatch) -> None:
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return completed(json.dumps({"success": True, "data": {"messages": [message("A1", 1)]}, "error": None}))

    monkeypatch.setattr(subprocess, "run", run)

    messages = whatsapp_dm_ledger.list_messages(datetime(2026, 12, 1, tzinfo=timezone.utc))

    assert [item["MsgID"] for item in messages] == ["A1"]
    assert calls[0][1:3] == ["--read-only", "--json"]
    assert calls[0][calls[0].index("--after") + 1] == "2026-12-01T00:00:00Z"


def test_reaching_the_list_limit_fails_instead_of_missing_messages(monkeypatch) -> None:
    monkeypatch.setattr(whatsapp_dm_ledger, "LIST_LIMIT", 2)
    payload = {"success": True, "data": {"messages": [message("A1", 1), message("A2", 2)]}, "error": None}
    monkeypatch.setattr(subprocess, "run", lambda command, **kwargs: completed(json.dumps(payload)))

    with pytest.raises(RuntimeError, match="list limit"):
        whatsapp_dm_ledger.list_messages(datetime(2026, 12, 1, tzinfo=timezone.utc))


def test_sync_failure_reports_only_the_last_error_line(monkeypatch) -> None:
    monkeypatch.setattr(
        subprocess, "run", lambda command, **kwargs: completed(stdout="Alice: private text", returncode=1, stderr="connecting\nnot authenticated")
    )

    with pytest.raises(RuntimeError) as error:
        whatsapp_dm_ledger.sync()

    assert "not authenticated" in str(error.value)
    assert "private text" not in str(error.value)


def test_sync_never_sends_presence_and_has_no_send_command() -> None:
    command = whatsapp_dm_ledger.SYNC_COMMAND
    assert command[1:3] == ["sync", "--once"]
    assert command[command.index("--presence-mode") + 1] == "quiet"


def test_main_appends_records_before_saving_the_cursor(tmp_path, monkeypatch, private_dm_ledger_dir) -> None:
    state_path = tmp_path / "state.json"
    whatsapp_dm_ledger.save_state(state_path, {"cursor_ms": ms(0), "recorded": {}})
    monkeypatch.setattr(whatsapp_dm_ledger, "STATE_PATH", state_path)
    monkeypatch.setattr(whatsapp_dm_ledger, "sync", lambda: None)
    monkeypatch.setattr(whatsapp_dm_ledger, "list_messages", lambda after: [message("A1", 1), message("A2", 2, from_me=True)])

    assert whatsapp_dm_ledger.main() == 0
    assert whatsapp_dm_ledger.main() == 0

    lines = [json.loads(line) for line in (private_dm_ledger_dir / "whatsapp.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(line["source"], line["message_id"]) for line in lines] == [("whatsapp", "A1"), ("whatsapp", "A2")]
    assert json.loads(state_path.read_text(encoding="utf-8"))["cursor_ms"] == ms(2)
