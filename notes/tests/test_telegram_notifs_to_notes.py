import asyncio
import os
from pathlib import Path
from datetime import datetime, timezone
from types import SimpleNamespace
import sys
import time

import pytest
from telethon import TelegramClient
from telethon.crypto import AuthKey
from telethon.sessions import StringSession
from telethon.tl.types import MessageActionEmpty, MessageService, PeerUser

from private_test_data import PRIVATE_TEST_DATA


REPO_ROOT = Path(__file__).resolve().parents[2]
NOTES_DIR = REPO_ROOT / "notes"

if str(NOTES_DIR) not in sys.path:
    sys.path.insert(0, str(NOTES_DIR))

import telegram_notifs_to_notes  # noqa: E402
import notes_utils  # noqa: E402


PRIVATE_GROUP_DATA = PRIVATE_TEST_DATA["telegramPrivateGroup"]
PRIVATE_GROUP_ID = PRIVATE_GROUP_DATA["id"]
PRIVATE_GROUP_TITLE = PRIVATE_GROUP_DATA["title"]
PRIVATE_GROUP_INVITE_URL = PRIVATE_GROUP_DATA["inviteUrl"]


async def resolve_dialog_url_stub(_client, _entity) -> None:
    return None


def test_collapse_notification_text_handles_empty_and_truncates() -> None:
    assert notes_utils.collapse_notification_text(None) == "<media>"
    assert notes_utils.collapse_notification_text("   ") == "<media>"

    long_text = "word " * 40
    collapsed = notes_utils.collapse_notification_text(long_text)

    assert collapsed.endswith("...")
    assert len(collapsed) <= 120


def test_update_state_cursor_keeps_newest_message() -> None:
    state = telegram_notifs_to_notes.empty_state()

    older = telegram_notifs_to_notes.MessageCursor(
        chat_id=123,
        sender_id=1,
        timestamp_ms=1000,
        message_id=10,
    )
    newer = telegram_notifs_to_notes.MessageCursor(
        chat_id=123,
        sender_id=2,
        timestamp_ms=2000,
        message_id=20,
    )

    telegram_notifs_to_notes.update_state_cursor(state, "dm", newer)
    telegram_notifs_to_notes.update_state_cursor(state, "dm", older)

    assert state["dm"][123] == newer


def test_load_state_returns_empty_when_file_is_missing(tmp_path: Path) -> None:
    state = telegram_notifs_to_notes.load_state(tmp_path / "missing.json")
    assert state == {"dm": {}, "group": {}, "mention": {}}


def test_serialize_state_includes_required_fields() -> None:
    state = telegram_notifs_to_notes.empty_state()
    cursor = telegram_notifs_to_notes.MessageCursor(
        chat_id=77,
        sender_id=88,
        timestamp_ms=999,
        message_id=11,
    )
    telegram_notifs_to_notes.update_state_cursor(state, "mention", cursor)

    serialized = telegram_notifs_to_notes.serialize_state(state)

    assert serialized["mention"]["77"] == {
        "chat_id": 77,
        "sender_id": 88,
        "latest_message_timestamp_ms": 999,
        "latest_message_id": 11,
        "read": True,
    }
    assert serialized["group"] == {}


def test_collect_notifications_uses_latest_unread_window_and_advances_state() -> None:
    dm_old_cursor = telegram_notifs_to_notes.MessageCursor(
        chat_id=111,
        sender_id=111,
        timestamp_ms=1000,
        message_id=1,
    )
    mention_old_cursor = telegram_notifs_to_notes.MessageCursor(
        chat_id=111,
        sender_id=111,
        timestamp_ms=2000,
        message_id=2,
    )

    state = {
        "dm": {111: dm_old_cursor},
        "group": {},
        "mention": {111: mention_old_cursor},
    }

    entity = telegram_notifs_to_notes.User(
        id=111,
        first_name="Alice",
    )
    dialog = SimpleNamespace(
        entity=entity,
        name="Alice",
        is_user=True,
        unread_count=1,
        unread_mentions_count=1,
        unread_mark=False,
    )

    read_dm = SimpleNamespace(
        id=3,
        unread=False,
        out=False,
        mentioned=False,
        sender_id=111,
        raw_text="read dm",
        link=None,
        date=datetime.fromtimestamp(3, tz=timezone.utc),
    )
    unread_dm = SimpleNamespace(
        id=4,
        unread=True,
        out=False,
        mentioned=False,
        sender_id=111,
        raw_text="unread dm",
        link=None,
        date=datetime.fromtimestamp(4, tz=timezone.utc),
    )
    old_dm = SimpleNamespace(
        id=1,
        unread=True,
        out=False,
        mentioned=False,
        sender_id=111,
        raw_text="old dm",
        link=None,
        date=datetime.fromtimestamp(1, tz=timezone.utc),
    )

    read_mention = SimpleNamespace(
        id=5,
        unread=False,
        out=False,
        mentioned=True,
        sender_id=111,
        raw_text="read mention",
        link=None,
        date=datetime.fromtimestamp(5, tz=timezone.utc),
    )
    unread_mention = SimpleNamespace(
        id=6,
        unread=True,
        out=False,
        mentioned=True,
        sender_id=111,
        raw_text="unread mention",
        link=None,
        date=datetime.fromtimestamp(6, tz=timezone.utc),
    )
    old_mention = SimpleNamespace(
        id=2,
        unread=True,
        out=False,
        mentioned=True,
        sender_id=111,
        raw_text="old mention",
        link=None,
        date=datetime.fromtimestamp(2, tz=timezone.utc),
    )

    class FakeClient:
        async def iter_dialogs(self):
            yield dialog

        async def iter_messages(self, _entity, filter=None):
            if filter is None:
                messages = (unread_dm, read_dm, old_dm)
            else:
                messages = (unread_mention, read_mention, old_mention)
            for message in messages:
                yield message

    notifications, next_state = asyncio.run(
        telegram_notifs_to_notes.collect_notifications(
            FakeClient(),
            state,
        )
    )

    assert [notification.label for notification in notifications] == [
        "Alice: unread dm",
        "Alice: unread mention",
    ]
    assert next_state["dm"][111].message_id == 4
    assert next_state["mention"][111].message_id == 6


def test_collect_notifications_treats_chat_unread_mark_as_unread_override() -> None:
    cursor = telegram_notifs_to_notes.MessageCursor(
        chat_id=111,
        sender_id=111,
        timestamp_ms=1000,
        message_id=1,
    )
    state = {
        "dm": {111: cursor},
        "group": {},
        "mention": {111: cursor},
    }

    entity = telegram_notifs_to_notes.User(
        id=111,
        first_name="Alice",
    )
    dialog = SimpleNamespace(
        entity=entity,
        name="Alice",
        is_user=True,
        unread_count=0,
        unread_mentions_count=0,
        unread_mark=True,
    )

    read_dm = SimpleNamespace(
        id=3,
        unread=False,
        out=False,
        mentioned=False,
        sender_id=111,
        raw_text="read dm",
        link=None,
        date=datetime.fromtimestamp(3, tz=timezone.utc),
    )
    old_dm = SimpleNamespace(
        id=1,
        unread=False,
        out=False,
        mentioned=False,
        sender_id=111,
        raw_text="old dm",
        link=None,
        date=datetime.fromtimestamp(1, tz=timezone.utc),
    )
    read_mention = SimpleNamespace(
        id=4,
        unread=False,
        out=False,
        mentioned=True,
        sender_id=111,
        raw_text="read mention",
        link=None,
        date=datetime.fromtimestamp(4, tz=timezone.utc),
    )
    old_mention = SimpleNamespace(
        id=1,
        unread=False,
        out=False,
        mentioned=True,
        sender_id=111,
        raw_text="old mention",
        link=None,
        date=datetime.fromtimestamp(1, tz=timezone.utc),
    )

    class FakeClient:
        async def iter_dialogs(self):
            yield dialog

        async def iter_messages(self, _entity, filter=None):
            if filter is None:
                messages = (read_dm, old_dm)
            else:
                messages = (read_mention, old_mention)
            for message in messages:
                yield message

    notifications, next_state = asyncio.run(
        telegram_notifs_to_notes.collect_notifications(
            FakeClient(),
            state,
        )
    )

    assert [notification.label for notification in notifications] == [
        "Alice: read dm",
        "Alice: read mention",
    ]
    assert next_state["dm"][111].message_id == 3
    assert next_state["mention"][111].message_id == 4


def test_fetch_initial_incoming_messages_skips_service_messages() -> None:
    service_message = MessageService(
        id=9,
        peer_id=PeerUser(user_id=111),
        date=datetime.fromtimestamp(9, tz=timezone.utc),
        out=False,
        action=MessageActionEmpty(),
    )
    unread_message = SimpleNamespace(
        id=10,
        unread=True,
        out=False,
    )

    class FakeClient:
        async def iter_messages(self, _entity):
            yield service_message
            yield unread_message

    result = asyncio.run(
        telegram_notifs_to_notes.fetch_initial_incoming_messages(
            FakeClient(),
            object(),
            unread_count=1,
        )
    )

    assert result == [unread_message]


def test_fetch_initial_incoming_messages_handles_missing_unread_field() -> None:
    incoming_message = SimpleNamespace(
        id=10,
        out=False,
    )

    class FakeClient:
        async def iter_messages(self, _entity):
            yield incoming_message

    result = asyncio.run(
        telegram_notifs_to_notes.fetch_initial_incoming_messages(
            FakeClient(),
            object(),
            unread_count=1,
        )
    )

    assert result == [incoming_message]


def test_build_message_url_for_user_with_username_uses_public_link() -> None:
    entity = telegram_notifs_to_notes.User(id=111, username="alice")
    message = SimpleNamespace(id=12, link=None)

    url = telegram_notifs_to_notes.build_message_url(entity, message)

    assert url == "https://t.me/alice"


def test_build_message_url_for_private_user_without_username_or_phone_returns_none() -> None:
    entity = telegram_notifs_to_notes.User(id=111)
    message = SimpleNamespace(id=12, link=None)

    url = telegram_notifs_to_notes.build_message_url(entity, message)

    assert url is None


def test_build_message_url_prefers_message_link_when_available() -> None:
    entity = telegram_notifs_to_notes.User(id=111)
    message = SimpleNamespace(id=12, link="https://t.me/c/123/12")

    url = telegram_notifs_to_notes.build_message_url(entity, message)

    assert url == "https://t.me/c/123/12"


def test_build_message_url_for_private_group_uses_web_telegram_dialog_url() -> None:
    entity = telegram_notifs_to_notes.Chat(
        id=PRIVATE_GROUP_ID,
        title=PRIVATE_GROUP_TITLE,
        photo=None,
        participants_count=4,
        date=datetime.fromtimestamp(1, tz=timezone.utc),
        version=1,
    )
    message = SimpleNamespace(id=12, link=None)

    url = telegram_notifs_to_notes.build_message_url(entity, message)

    assert url == f"https://web.telegram.org/k/#-{PRIVATE_GROUP_ID}"


def test_resolve_dialog_url_for_private_group_prefers_exported_invite() -> None:
    entity = telegram_notifs_to_notes.Chat(
        id=PRIVATE_GROUP_ID,
        title=PRIVATE_GROUP_TITLE,
        photo=None,
        participants_count=4,
        date=datetime.fromtimestamp(1, tz=timezone.utc),
        version=1,
    )

    class FakeClient:
        async def __call__(self, request):
            assert request.chat_id == PRIVATE_GROUP_ID
            return SimpleNamespace(
                full_chat=SimpleNamespace(
                    exported_invite=SimpleNamespace(link=PRIVATE_GROUP_INVITE_URL)
                )
            )

    url = asyncio.run(
        telegram_notifs_to_notes.resolve_dialog_url(FakeClient(), entity)
    )

    assert url == PRIVATE_GROUP_INVITE_URL


def test_resolve_dialog_url_for_unsupported_entity_returns_none() -> None:
    class FakeClient:
        async def __call__(self, request):
            raise AssertionError("Unsupported entities should not trigger API calls")

    url = asyncio.run(
        telegram_notifs_to_notes.resolve_dialog_url(FakeClient(), SimpleNamespace())
    )

    assert url is None


def test_collect_notifications_includes_small_unmuted_group_unreads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = telegram_notifs_to_notes.empty_state()
    entity = SimpleNamespace(
        id=222,
        title="Study Group",
        participants_count=4,
    )
    dialog = SimpleNamespace(
        entity=entity,
        name="Study Group",
        is_user=False,
        is_group=True,
        unread_count=2,
        unread_mentions_count=0,
        unread_mark=False,
        dialog=SimpleNamespace(
            notify_settings=SimpleNamespace(mute_until=None),
        ),
    )
    older_message = SimpleNamespace(
        id=5,
        unread=True,
        out=False,
        mentioned=False,
        sender_id=1,
        sender=telegram_notifs_to_notes.User(id=1, first_name="Alex"),
        raw_text="older group message",
        link=None,
        date=datetime.fromtimestamp(5, tz=timezone.utc),
    )
    newer_message = SimpleNamespace(
        id=6,
        unread=True,
        out=False,
        mentioned=False,
        sender_id=1,
        sender=telegram_notifs_to_notes.User(id=1, first_name="Alex"),
        raw_text="newer group message",
        link=None,
        date=datetime.fromtimestamp(6, tz=timezone.utc),
    )

    class FakeClient:
        async def iter_dialogs(self):
            yield dialog

        async def iter_messages(self, _entity, filter=None):
            assert filter is None
            for message in (newer_message, older_message):
                yield message

    monkeypatch.setattr(
        telegram_notifs_to_notes,
        "build_message_url",
        lambda _entity, _message, _dialog_url=None: None,
    )
    monkeypatch.setattr(
        telegram_notifs_to_notes,
        "resolve_dialog_url",
        resolve_dialog_url_stub,
    )

    notifications, next_state = asyncio.run(
        telegram_notifs_to_notes.collect_notifications(
            FakeClient(),
            state,
        )
    )

    assert [notification.label for notification in notifications] == [
        "Study Group | Alex: older group message",
        "Study Group | Alex: newer group message",
    ]
    assert next_state["group"][222].message_id == 6


def test_collect_notifications_prefixes_group_mentions_with_group_name_and_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = telegram_notifs_to_notes.empty_state()
    entity = SimpleNamespace(
        id=222,
        title="Study Group",
        participants_count=4,
    )
    dialog = SimpleNamespace(
        entity=entity,
        name="Study Group",
        is_user=False,
        is_group=True,
        unread_count=0,
        unread_mentions_count=1,
        unread_mark=False,
        dialog=SimpleNamespace(
            notify_settings=SimpleNamespace(mute_until=None),
        ),
    )
    mentioned_message = SimpleNamespace(
        id=7,
        unread=True,
        out=False,
        mentioned=True,
        sender_id=1,
        sender=telegram_notifs_to_notes.User(id=1, first_name="Alex"),
        raw_text="check this out",
        link=None,
        date=datetime.fromtimestamp(7, tz=timezone.utc),
    )

    class FakeClient:
        async def iter_dialogs(self):
            yield dialog

        async def iter_messages(self, _entity, filter=None):
            assert filter is not None
            yield mentioned_message

    monkeypatch.setattr(
        telegram_notifs_to_notes,
        "build_message_url",
        lambda _entity, _message, _dialog_url=None: None,
    )
    monkeypatch.setattr(
        telegram_notifs_to_notes,
        "resolve_dialog_url",
        resolve_dialog_url_stub,
    )

    notifications, next_state = asyncio.run(
        telegram_notifs_to_notes.collect_notifications(
            FakeClient(),
            state,
        )
    )

    assert [notification.label for notification in notifications] == [
        "Study Group | Alex: @check this out",
    ]
    assert next_state["mention"][222].message_id == 7


def test_collect_notifications_skips_muted_small_group_unreads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = telegram_notifs_to_notes.empty_state()
    entity = SimpleNamespace(
        id=222,
        title="Study Group",
        participants_count=4,
    )
    dialog = SimpleNamespace(
        entity=entity,
        name="Study Group",
        is_user=False,
        is_group=True,
        unread_count=2,
        unread_mentions_count=0,
        unread_mark=False,
        dialog=SimpleNamespace(
            notify_settings=SimpleNamespace(
                mute_until=datetime(2999, 1, 1, tzinfo=timezone.utc)
            ),
        ),
    )

    class FakeClient:
        async def iter_dialogs(self):
            yield dialog

        async def iter_messages(self, _entity, filter=None):
            raise AssertionError("Muted group should not be scanned")

    monkeypatch.setattr(
        telegram_notifs_to_notes,
        "build_message_url",
        lambda _entity, _message, _dialog_url=None: None,
    )
    monkeypatch.setattr(
        telegram_notifs_to_notes,
        "resolve_dialog_url",
        resolve_dialog_url_stub,
    )

    notifications, next_state = asyncio.run(
        telegram_notifs_to_notes.collect_notifications(
            FakeClient(),
            state,
        )
    )

    assert notifications == []
    assert next_state["group"] == {}


def test_collect_notifications_skips_group_with_15_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = telegram_notifs_to_notes.empty_state()
    entity = SimpleNamespace(
        id=222,
        title="Study Group",
        participants_count=15,
    )
    dialog = SimpleNamespace(
        entity=entity,
        name="Study Group",
        is_user=False,
        is_group=True,
        unread_count=1,
        unread_mentions_count=0,
        unread_mark=False,
        dialog=SimpleNamespace(
            notify_settings=SimpleNamespace(mute_until=None),
        ),
    )

    class FakeClient:
        async def iter_dialogs(self):
            yield dialog

        async def iter_messages(self, _entity, filter=None):
            raise AssertionError("15-member group should not be scanned")

    monkeypatch.setattr(
        telegram_notifs_to_notes,
        "build_message_url",
        lambda _entity, _message, _dialog_url=None: None,
    )
    monkeypatch.setattr(
        telegram_notifs_to_notes,
        "resolve_dialog_url",
        resolve_dialog_url_stub,
    )

    notifications, next_state = asyncio.run(
        telegram_notifs_to_notes.collect_notifications(
            FakeClient(),
            state,
        )
    )

    assert notifications == []
    assert next_state["group"] == {}


def test_telegram_api_id_requires_positive_integer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_API_ID", "not-an-int")
    with pytest.raises(RuntimeError, match="must be an integer"):
        telegram_notifs_to_notes.telegram_api_id()

    monkeypatch.setenv("TELEGRAM_API_ID", "0")
    with pytest.raises(RuntimeError, match="must be positive"):
        telegram_notifs_to_notes.telegram_api_id()


def test_telegram_auth_command_uses_owning_repo() -> None:
    repo_root = Path(telegram_notifs_to_notes.__file__).resolve().parents[1]

    assert telegram_notifs_to_notes.TELEGRAM_AUTH_COMMAND == (
        f"cd {repo_root} && "
        "uv run --env-file .env python notes/auth_telegram_notifs.py"
    )


def test_telegram_auth_check_allows_authorized_session() -> None:
    class FakeClient:
        async def is_user_authorized(self) -> bool:
            return True

    asyncio.run(
        telegram_notifs_to_notes.ensure_telegram_authorized(
            FakeClient(),
            "main1",
        )
    )


def test_telegram_auth_check_notifies_and_fails_when_unauthorized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notifications = []

    class FakeClient:
        async def is_user_authorized(self) -> bool:
            return False

    def fake_notify(session_name: str) -> None:
        notifications.append(session_name)

    monkeypatch.setattr(
        telegram_notifs_to_notes,
        "notify_telegram_reauth_needed",
        fake_notify,
    )

    with pytest.raises(RuntimeError, match="auth_telegram_notifs.py"):
        asyncio.run(
            telegram_notifs_to_notes.ensure_telegram_authorized(
                FakeClient(),
                "main1",
            )
        )

    assert notifications == ["main1"]


def test_connect_telegram_fails_clearly_when_first_reply_never_arrives() -> None:
    # A real Telethon client against a local server that accepts the connection
    # and reads Telethon's first request but never replies, like the hung runs
    # where Telethon dropped that reply as "very new".
    async def scenario() -> tuple[str, int, float, bool]:
        received_bytes = bytearray()

        async def swallow_without_replying(reader, _writer) -> None:
            while chunk := await reader.read(4096):
                received_bytes.extend(chunk)

        server = await asyncio.start_server(swallow_without_replying, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        session = StringSession()
        session.set_dc(2, "127.0.0.1", port)
        session.auth_key = AuthKey(os.urandom(256))
        client = TelegramClient(
            session,
            telegram_notifs_to_notes.telegram_api_id(),
            telegram_notifs_to_notes.require_env(
                telegram_notifs_to_notes.TELEGRAM_API_HASH_ENV
            ),
        )

        started = time.monotonic()
        try:
            with pytest.raises(RuntimeError) as raised:
                await telegram_notifs_to_notes.connect_telegram(client, 1)
            elapsed_seconds = time.monotonic() - started
        finally:
            await asyncio.wait_for(client.disconnect(), timeout=15)
            server.close()
            await server.wait_closed()

        return (
            str(raised.value),
            len(received_bytes),
            elapsed_seconds,
            client.is_connected(),
        )

    message, received_byte_count, elapsed_seconds, still_connected = asyncio.run(
        scenario()
    )

    assert "did not finish within 1s" in message
    assert received_byte_count > 0
    assert 1 <= elapsed_seconds < 5
    assert not still_connected


def ledger_message(
    message_id: int,
    timestamp_s: int,
    *,
    out: bool = False,
    text: str = "hi",
    reply_to: int | None = None,
    edited_s: int | None = None,
    edit_hide: bool = False,
):
    return SimpleNamespace(
        id=message_id,
        out=out,
        raw_text=text,
        reply_to_msg_id=reply_to,
        date=datetime.fromtimestamp(timestamp_s, tz=timezone.utc),
        edit_date=None if edited_s is None else datetime.fromtimestamp(edited_s, tz=timezone.utc),
        edit_hide=edit_hide,
    )


class LedgerClient:
    def __init__(self, messages_by_chat):
        self.messages_by_chat = messages_by_chat
        self.requests = []
        self.searches = []

    async def iter_messages(self, entity, min_id=0, from_user=None):
        if from_user is None:
            self.requests.append((entity.id, min_id))
        else:
            self.searches.append((entity.id, min_id, from_user))
        for message in sorted(self.messages_by_chat[entity.id], key=lambda m: -m.id):
            # Telegram's search returns only the user's own messages.
            if message.id > min_id and (from_user is None or message.out):
                yield message


def ledger_dialog(entity, messages):
    is_user = isinstance(entity, telegram_notifs_to_notes.User)
    return SimpleNamespace(
        entity=entity,
        name=entity.first_name if is_user else entity.title,
        is_user=is_user,
        message=max(messages, key=lambda m: m.id),
    )


def test_dm_ledger_records_both_sides_of_new_dms_and_skips_idle_chats_and_bots() -> None:
    alice = telegram_notifs_to_notes.User(id=111, first_name="Alice")
    bob = telegram_notifs_to_notes.User(id=222, first_name="Bob")
    bot = telegram_notifs_to_notes.User(id=333, first_name="Bot", bot=True)
    idle = telegram_notifs_to_notes.User(id=444, first_name="Idle")
    call = MessageService(id=12, peer_id=PeerUser(111), date=datetime.fromtimestamp(1_500, tz=timezone.utc), action=MessageActionEmpty())
    messages = {
        # Alice is new to the ledger: only messages since the lookback start count.
        111: [ledger_message(9, 500), ledger_message(10, 1_100), ledger_message(11, 1_200, out=True, text="my reply", reply_to=10), call],
        # Bob was recorded through message 20.
        222: [ledger_message(20, 900), ledger_message(21, 1_300, out=True)],
        333: [ledger_message(30, 1_400)],
        444: [ledger_message(40, 100)],
    }
    client = LedgerClient(messages)
    collector = telegram_notifs_to_notes.DmLedgerCollector(
        latest_message_ids={"222": 20}, since_ms=1_000_000, started_ms=2_000_000
    )

    for entity in (alice, bob, bot, idle):
        asyncio.run(collector.collect(client, ledger_dialog(entity, messages[entity.id]), entity))

    assert [
        (r["conversation_id"], r["message_id"], r["from_me"], r["sender_name"], r["text"], r["reply_to_message_id"])
        for r in collector.records
    ] == [
        ("111", "10", False, "Alice", "hi", None),
        ("111", "11", True, "me", "my reply", "10"),
        ("222", "21", True, "me", "hi", None),
    ]
    # The call is not a message, but the cursor passes it so it is not fetched again.
    assert collector.latest_message_ids == {"111": 12, "222": 21}
    assert client.requests == [(111, 0), (222, 20)]

    client.requests.clear()
    asyncio.run(collector.collect(client, ledger_dialog(alice, messages[111]), alice))
    assert client.requests == []


def test_group_ledger_records_only_the_users_own_messages_since_the_group_cursor() -> None:
    new_group = SimpleNamespace(id=555, title="Market group")
    known_group = SimpleNamespace(id=666, title="Trip group")
    messages = {
        555: [
            ledger_message(49, 500, out=True, text="before the lookback"),
            ledger_message(50, 900),
            ledger_message(51, 1_100, out=True, text="answer", reply_to=50),
            ledger_message(52, 1_200),
            ledger_message(53, 1_300, out=True, text="later"),
            ledger_message(54, 1_400),
        ],
        666: [ledger_message(70, 900, out=True), ledger_message(71, 1_100), ledger_message(72, 1_200, out=True)],
    }
    client = LedgerClient(messages)
    collector = telegram_notifs_to_notes.DmLedgerCollector(
        # A DM chat whose user id equals a group id keeps its own cursor.
        latest_message_ids={"group:666": 71, "555": 3},
        since_ms=1_000_000,
        started_ms=2_000_000,
    )

    for entity in (new_group, known_group):
        asyncio.run(collector.collect(client, ledger_dialog(entity, messages[entity.id]), entity))

    assert [
        (r["conversation_type"], r["conversation_id"], r["conversation_name"], r["message_id"], r["from_me"], r["text"], r["reply_to_message_id"])
        for r in collector.records
    ] == [
        ("group", "555", "Market group", "51", True, "answer", "50"),
        ("group", "555", "Market group", "53", True, "later", None),
        ("group", "666", "Trip group", "72", True, "hi", None),
    ]
    # The cursor passes the newest incoming message too, so an idle group costs no request.
    assert collector.latest_message_ids == {"group:555": 54, "group:666": 72, "555": 3}
    assert client.searches == [(555, 0, "me"), (666, 71, "me")]
    assert client.requests == []

    client.searches.clear()
    asyncio.run(collector.collect(client, ledger_dialog(new_group, messages[555]), new_group))
    assert client.searches == []


def test_ledger_records_text_edits_made_since_the_last_run(tmp_path) -> None:
    alice = telegram_notifs_to_notes.User(id=111, first_name="Alice")
    group = SimpleNamespace(id=111, title="Trip group")
    state_path = tmp_path / "ledger-state.json"
    last_run_s = 1_000_000
    edit_limit_s = int(telegram_notifs_to_notes.TELEGRAM_EDIT_TIME_LIMIT.total_seconds())

    def pull(now_s, dm_messages, group_messages):
        client = LedgerClient({111: dm_messages})
        group_client = LedgerClient({111: group_messages})
        collector = telegram_notifs_to_notes.load_dm_ledger_collector(
            state_path, datetime.fromtimestamp(now_s, tz=timezone.utc)
        )
        asyncio.run(collector.collect(client, ledger_dialog(alice, dm_messages), alice))
        asyncio.run(collector.collect(group_client, ledger_dialog(group, group_messages), group))
        telegram_notifs_to_notes.save_dm_ledger(state_path, collector)
        new_records = [
            (r["conversation_type"], r["message_id"], r["timestamp_ms"] // 1000, r["text"], r["edited"])
            for r in collector.records
        ]
        return new_records, client.requests + group_client.searches

    too_old_s = last_run_s - edit_limit_s - 60
    sent_s = last_run_s - edit_limit_s + 60
    dm_messages = [
        ledger_message(9, too_old_s),
        ledger_message(10, sent_s, out=True, text="an idea"),
        ledger_message(11, sent_s + 60),
        ledger_message(12, sent_s + 120, text="typo fixed before the first pull", edited_s=sent_s + 130),
    ]
    group_messages = [
        ledger_message(20, sent_s, out=True, text="answer"),
        ledger_message(21, sent_s + 60),
    ]
    first_records, _requests = pull(last_run_s, dm_messages, group_messages)
    assert [(kind, message_id, edited) for kind, message_id, _sent, _text, edited in first_records] == [
        ("dm", "9", False),
        ("dm", "10", False),
        ("dm", "11", False),
        ("dm", "12", True),
        ("group", "20", False),
    ]

    # The computer was off for five days; the edits were made in the meantime.
    dm_messages = [
        dm_messages[0],
        ledger_message(10, sent_s, out=True, text="an idea https://example.com", edited_s=last_run_s + 30),
        # A reaction sets edit_date but changes nothing the ledger holds.
        ledger_message(11, sent_s + 60, edited_s=last_run_s + 30, edit_hide=True),
        dm_messages[3],
    ]
    group_messages = [
        ledger_message(20, sent_s, out=True, text="better answer", edited_s=last_run_s + 30),
        ledger_message(21, sent_s + 60, text="someone else's edit", edited_s=last_run_s + 30),
    ]
    next_run_s = last_run_s + 5 * 24 * 3600
    edit_records, requests = pull(next_run_s, dm_messages, group_messages)
    assert edit_records == [
        ("dm", "10", sent_s, "an idea https://example.com", True),
        ("group", "20", sent_s, "better answer", True),
    ]
    # Only messages Telegram still let people edit after the last run are re-read.
    assert requests == [(111, 9), (111, 19, "me")]

    # Nothing can have been edited since that run, so the chats cost no request.
    assert pull(next_run_s + 900, dm_messages, group_messages) == ([], [])


def test_unchanged_editable_messages_are_not_recorded_again(tmp_path) -> None:
    alice = telegram_notifs_to_notes.User(id=111, first_name="Alice")
    messages = [ledger_message(10, 1_000, text="first"), ledger_message(11, 1_100, text="edited once", edited_s=1_150)]
    state_path = tmp_path / "ledger-state.json"
    recorded = []
    for now_s in (1_200, 2_100, 3_000):
        collector = telegram_notifs_to_notes.load_dm_ledger_collector(
            state_path, datetime.fromtimestamp(now_s, tz=timezone.utc)
        )
        asyncio.run(collector.collect(LedgerClient({111: messages}), ledger_dialog(alice, messages), alice))
        telegram_notifs_to_notes.save_dm_ledger(state_path, collector)
        recorded.append([record["message_id"] for record in collector.records])
    assert recorded == [["10", "11"], [], []]


def test_group_can_notify_covers_small_groups_and_groups_with_mentions() -> None:
    state = telegram_notifs_to_notes.empty_state()
    cursor = telegram_notifs_to_notes.MessageCursor(chat_id=2, sender_id=9, timestamp_ms=1, message_id=1)
    state["group"][1] = cursor
    state["mention"][2] = cursor
    group_dialog = SimpleNamespace(is_user=False)
    can_notify = telegram_notifs_to_notes.group_can_notify

    assert can_notify(group_dialog, 1, None, 0, state)
    assert can_notify(group_dialog, 2, None, 0, state)
    assert can_notify(group_dialog, 3, "group", 0, state)
    assert can_notify(group_dialog, 3, None, 1, state)
    assert not can_notify(group_dialog, 3, None, 0, state)
    assert not can_notify(SimpleNamespace(is_user=True), 1, "dm", 0, state)


def test_save_dm_ledger_appends_records_then_saves_cursors(tmp_path, private_dm_ledger_dir) -> None:
    state_path = tmp_path / "ledger-state.json"
    collector = telegram_notifs_to_notes.load_dm_ledger_collector(state_path, datetime.now(tz=timezone.utc))
    collector.records.append(
        {"conversation_id": "111", "message_id": "10", "timestamp_ms": 1_000, "text": "hi"}
    )
    collector.latest_message_ids["111"] = 12

    telegram_notifs_to_notes.save_dm_ledger(state_path, collector)

    assert telegram_notifs_to_notes.load_dm_ledger_collector(state_path, datetime.now(tz=timezone.utc)).latest_message_ids == {"111": 12}
    assert (private_dm_ledger_dir / "telegram.jsonl").read_text(encoding="utf-8").count("\n") == 1


def test_collect_notifications_feeds_dms_and_notifying_groups_to_the_ledger() -> None:
    alice = telegram_notifs_to_notes.User(id=111, first_name="Alice")
    group = SimpleNamespace(id=555, title="Big", participants_count=400)
    mentioned_group = SimpleNamespace(id=777, title="Mentions", participants_count=400)
    dialogs = [
        SimpleNamespace(entity=alice, name="Alice", is_user=True, unread_count=0, unread_mentions_count=0, unread_mark=False),
        SimpleNamespace(entity=group, name="Big", is_user=False, unread_count=0, unread_mentions_count=0, unread_mark=False, archived=False),
        SimpleNamespace(entity=mentioned_group, name="Mentions", is_user=False, unread_count=0, unread_mentions_count=0, unread_mark=False, archived=False),
    ]
    state = telegram_notifs_to_notes.empty_state()
    state["mention"][777] = telegram_notifs_to_notes.MessageCursor(chat_id=777, sender_id=9, timestamp_ms=1, message_id=1)
    seen = []

    class Collector:
        async def collect(self, _client, dialog, entity):
            seen.append(entity.id)

    class FakeClient:
        async def iter_dialogs(self):
            for dialog in dialogs:
                yield dialog

        async def iter_messages(self, *_args, **_kwargs):
            for message in ():
                yield message

    original = telegram_notifs_to_notes.resolve_dialog_url
    telegram_notifs_to_notes.resolve_dialog_url = resolve_dialog_url_stub
    try:
        asyncio.run(telegram_notifs_to_notes.collect_notifications(FakeClient(), state, Collector()))
    finally:
        telegram_notifs_to_notes.resolve_dialog_url = original
    assert seen == [111, 777]


def test_collect_notifications_skips_bot_dms() -> None:
    bot = telegram_notifs_to_notes.User(id=333, first_name="Claude sessions", bot=True)
    dialogs = [
        SimpleNamespace(entity=bot, name="Claude sessions", is_user=True, unread_count=2, unread_mentions_count=0, unread_mark=False),
    ]
    state = telegram_notifs_to_notes.empty_state()
    fetched = []

    class FakeClient:
        async def iter_dialogs(self):
            for dialog in dialogs:
                yield dialog

        async def iter_messages(self, *args, **_kwargs):
            fetched.append(args)
            for message in ():
                yield message

    original = telegram_notifs_to_notes.resolve_dialog_url
    telegram_notifs_to_notes.resolve_dialog_url = resolve_dialog_url_stub
    try:
        asyncio.run(telegram_notifs_to_notes.collect_notifications(FakeClient(), state, None))
    finally:
        telegram_notifs_to_notes.resolve_dialog_url = original
    assert fetched == []
    assert state["dm"] == {}
