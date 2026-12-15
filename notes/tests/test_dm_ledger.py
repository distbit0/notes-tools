import json

import dm_ledger


def record(message_id: str) -> dict:
    return dm_ledger.ledger_record(
        conversation_id="1",
        conversation_name="Alice",
        message_id=message_id,
        timestamp_ms=1_000,
        from_me=False,
        sender_name="Alice",
        text=f"message {message_id}",
    )


def test_append_records_writes_private_jsonl(private_dm_ledger_dir) -> None:
    dm_ledger.append_records("telegram", [record("1")])
    dm_ledger.append_records("telegram", [record("2")])
    dm_ledger.append_records("telegram", [])

    path = private_dm_ledger_dir / "telegram.jsonl"
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [line["message_id"] for line in lines] == ["1", "2"]
    assert all(line["source"] == "telegram" for line in lines)
    assert path.stat().st_mode & 0o777 == 0o600
    assert private_dm_ledger_dir.stat().st_mode & 0o777 == 0o700


def test_append_records_drops_a_partial_last_line(private_dm_ledger_dir) -> None:
    dm_ledger.append_records("signal", [record("1")])
    path = private_dm_ledger_dir / "signal.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"source": "signal", "conversation_id"')

    assert [line["message_id"] for line in dm_ledger.read_records("signal")] == ["1"]

    dm_ledger.append_records("signal", [record("2")])

    assert [line["message_id"] for line in dm_ledger.read_records("signal")] == ["1", "2"]
    assert dm_ledger.read_records("telegram") == []


def test_records_say_whether_they_cover_a_dm_or_a_group() -> None:
    assert record("1")["conversation_type"] == "dm"
    group_record = dm_ledger.ledger_record(
        conversation_type="group",
        conversation_id="g",
        conversation_name="Group",
        message_id="2",
        timestamp_ms=1_000,
        from_me=True,
        sender_name="me",
        text="hi all",
    )
    assert group_record["conversation_type"] == "group"


def test_group_records_refuse_other_members_messages() -> None:
    import pytest

    with pytest.raises(ValueError):
        dm_ledger.ledger_record(
            conversation_type="group",
            conversation_id="g",
            conversation_name="Group",
            message_id="3",
            timestamp_ms=1_000,
            from_me=False,
            sender_name="Alice",
            text="not recorded",
        )
    with pytest.raises(ValueError):
        dm_ledger.ledger_record(
            conversation_type="channel",
            conversation_id="c",
            conversation_name="Channel",
            message_id="4",
            timestamp_ms=1_000,
            from_me=True,
            sender_name="me",
            text=None,
        )
