import json
import os
from pathlib import Path
import sys
from unittest.mock import Mock

import browser_cookie3
import pytest
import requests

REPO_ROOT = Path(__file__).resolve().parents[2]
NOTES_DIR = REPO_ROOT / "notes"

if str(NOTES_DIR) not in sys.path:
    sys.path.insert(0, str(NOTES_DIR))

import ethresearch_social_notifs  # noqa: E402
import lesswrong_social_notifs  # noqa: E402
import notes_utils  # noqa: E402
import social_notif_common  # noqa: E402
import social_notifs_to_notes  # noqa: E402
import x_social_notifs  # noqa: E402


live_social_notifications = pytest.mark.skipif(
    os.environ.get("RUN_LIVE_SOCIAL_NOTIFS_TESTS") != "1",
    reason="set RUN_LIVE_SOCIAL_NOTIFS_TESTS=1 to exercise live browser-auth APIs",
)
CAPTURED_X_INTERNAL_ERROR = (
    '{"errors":[{"message":"Internal error","code":131}]}'
)
CAPTURED_X_DM_URL = "https://x.com/i/api/1.1/dm/inbox_initial_state.json"
# LessWrong's reply to CurrentUserForNotifications without a login cookie,
# captured 2026-11-30.
CAPTURED_LESSWRONG_SIGNED_OUT_RESPONSE = (
    '[\n{"index":0,"result":{"data":{"currentUser":null}}}\n]\n'
)
CAPTURED_LESSWRONG_STREAMING_RESPONSE = (
    '[{"index":0,"result":{"data":{"users":{"results":'
    '[{"$ref":"BtbwfsEyeT4P2eqXu"}]}}},"storeDelta":'
    '{"BtbwfsEyeT4P2eqXu":{"_id":"BtbwfsEyeT4P2eqXu",'
    '"displayName":"gwern"}}}]'
)


def test_empty_x_mentions_preserves_existing_cursor() -> None:
    # Captured on 2026-09-25 from the authenticated endpoint and local state.
    # Unused opaque timeline/cursor identifiers are omitted; tweet ID is redacted.
    fixtures = Path(__file__).with_name("fixtures")
    payload = json.loads((fixtures / "x_mentions_empty.json").read_text())
    state = social_notif_common.load_state(fixtures / "x_mentions_state.json")
    previous_state = {bucket: cursors.copy() for bucket, cursors in state.items()}
    client = Mock(spec=x_social_notifs.XClient)
    client.fetch_mentions.return_value = payload

    assert x_social_notifs.collect_x_mentions(client, state) == []
    assert state == previous_state


def test_x_mentions_error_is_not_an_empty_timeline() -> None:
    client = Mock(spec=x_social_notifs.XClient)
    client.fetch_mentions.return_value = json.loads(CAPTURED_X_INTERNAL_ERROR)
    state = social_notif_common.empty_state()

    with pytest.raises(RuntimeError, match="missing globalObjects"):
        x_social_notifs.collect_x_mentions(client, state)
    assert state == social_notif_common.empty_state()


def assert_well_formed_notifications(
    notifications: list[social_notif_common.SocialNotification],
) -> None:
    for notification in notifications:
        assert notification.source
        assert notification.kind
        assert notification.label
        assert notification.url.startswith("https://")
        assert notification.cursor.record_key
        assert notification.cursor.timestamp_ms >= 0
        assert notification.cursor.item_id
        if notification.kind in {"dm", "private_message"}:
            assert notification.conversation_id


def real_x_dm_notification() -> social_notif_common.SocialNotification:
    state = social_notif_common.load_state(social_notifs_to_notes.STATE_PATH)
    cursor = next(iter(state["x_dm"].values()))
    url = f"https://x.com/messages/{cursor.record_key}"
    return social_notif_common.SocialNotification(
        source="X",
        kind="dm",
        label=url,
        url=url,
        cursor=cursor,
        conversation_id=cursor.record_key,
    )


def test_failed_collector_preserves_cursor_for_retry(monkeypatch) -> None:
    notification = real_x_dm_notification()
    state = social_notif_common.empty_state()
    captured_timeout = requests.ReadTimeout(
        "HTTPSConnectionPool(host='x.com', port=443): "
        "Read timed out. (read timeout=30)"
    )

    def collect_then_fail(candidate_state):
        social_notif_common.update_state_cursor(
            candidate_state, "x_dm", notification.cursor
        )
        raise captured_timeout

    def collect_successfully(candidate_state):
        social_notif_common.update_state_cursor(
            candidate_state, "x_dm", notification.cursor
        )
        return [notification]

    # The other sources returned no notifications in the captured failed run.
    monkeypatch.setattr(
        social_notifs_to_notes, "collect_x_chat_notifications", Mock(return_value=[])
    )
    monkeypatch.setattr(
        social_notifs_to_notes, "collect_lesswrong_all", Mock(return_value=[])
    )
    monkeypatch.setattr(
        social_notifs_to_notes, "collect_ethresearch_all", Mock(return_value=[])
    )
    monkeypatch.setattr(social_notifs_to_notes.logger, "exception", Mock())
    monkeypatch.setattr(
        social_notifs_to_notes, "collect_x_notifications", collect_then_fail
    )

    notifications, errors = social_notifs_to_notes.collect_source_notifications(state)

    assert notifications == []
    assert errors == [f"X: {captured_timeout}"]
    assert state == social_notif_common.empty_state()

    monkeypatch.setattr(
        social_notifs_to_notes, "collect_x_notifications", collect_successfully
    )
    notifications, errors = social_notifs_to_notes.collect_source_notifications(state)

    assert notifications == [notification]
    assert errors == []
    assert state["x_dm"] == {notification.cursor.record_key: notification.cursor}


def test_save_social_notifications_replaces_legacy_entry_for_real_conversation(
    tmp_path: Path,
) -> None:
    notification = real_x_dm_notification()
    notes_file = tmp_path / "inbox-index.md"
    source_heading = (
        (Path.home() / "notes/inbox-index.md")
        .read_text(encoding="utf-8")
        .splitlines()[0]
    )
    legacy_line = notes_utils.format_notification_note_line(
        source="x",
        label=notification.label,
        url=notification.url,
    )
    notes_file.write_text(
        f"{source_heading}\n\n- {legacy_line}\n",
        encoding="utf-8",
    )

    saved_lines = social_notifs_to_notes.save_social_notifications(
        notes_file, [notification]
    )

    inbox_text = notes_file.read_text(encoding="utf-8")
    assert saved_lines == [legacy_line]
    assert inbox_text.count("new notif: x:") == 1
    assert notes_utils.NOTIFICATION_IDENTITY_RE.search(inbox_text)


@live_social_notifications
def test_live_x_collection_reads_current_brave_session() -> None:
    state = social_notif_common.empty_state()
    client = x_social_notifs.XClient.from_brave()

    notifications = (
        x_social_notifs.collect_x_mentions(client, state)
        + x_social_notifs.collect_x_dms(client, state)
    )

    assert_well_formed_notifications(notifications)
    assert len(state["x_reply"]) + len(state["x_dm"]) > 0


@live_social_notifications
def test_live_lesswrong_collection_reads_current_brave_session() -> None:
    state = social_notif_common.empty_state()
    client = lesswrong_social_notifs.LessWrongClient.from_brave()

    notifications = (
        lesswrong_social_notifs.collect_lesswrong_notifications(client, state)
        + lesswrong_social_notifs.collect_lesswrong_dms(client, state)
    )

    assert_well_formed_notifications(notifications)
    assert len(state["lesswrong_notification"]) + len(state["lesswrong_dm"]) > 0


@live_social_notifications
def test_live_ethresearch_collection_reads_current_brave_session() -> None:
    state = social_notif_common.empty_state()

    notifications = ethresearch_social_notifs.collect_ethresearch_all(state)

    assert_well_formed_notifications(notifications)
    assert len(state["ethresearch_notification"]) + len(state["ethresearch_pm"]) > 0


def captured_x_internal_error_response() -> requests.Response:
    response = requests.Response()
    response.status_code = 500
    response._content = CAPTURED_X_INTERNAL_ERROR.encode("utf-8")
    response.headers["Content-Type"] = "application/json"
    return response


def captured_lesswrong_streaming_response() -> requests.Response:
    response = requests.Response()
    response.status_code = 200
    response._content = CAPTURED_LESSWRONG_STREAMING_RESPONSE.encode("utf-8")
    response.headers["Content-Type"] = "application/json"
    return response


def test_signed_out_lesswrong_asks_for_brave_sign_in(monkeypatch) -> None:
    response = requests.Response()
    response.status_code = 200
    response._content = CAPTURED_LESSWRONG_SIGNED_OUT_RESPONSE.encode("utf-8")
    response.headers["Content-Type"] = "application/json"
    session = Mock(spec=requests.Session)
    session.request.return_value = response
    notifications = []
    monkeypatch.setattr(
        lesswrong_social_notifs,
        "send_persistent_desktop_notification",
        lambda **notification: notifications.append(notification),
    )
    client = lesswrong_social_notifs.LessWrongClient(
        session=session,
        cookie_header="captured_session=captured_value",
    )

    with pytest.raises(RuntimeError, match="signed out of LessWrong") as raised:
        client.current_user_id()

    assert "https://www.lesswrong.com" in str(raised.value)
    assert notifications == [
        {
            "app_name": "LessWrong",
            "summary": "LessWrong sign-in needed in Brave",
            "category": "lesswrong",
            "on_click_url": "https://www.lesswrong.com",
        }
    ]


def test_lesswrong_client_uses_current_streaming_graphql_contract() -> None:
    session = Mock(spec=requests.Session)
    session.request.return_value = captured_lesswrong_streaming_response()
    client = lesswrong_social_notifs.LessWrongClient(
        session=session,
        cookie_header="captured_session=captured_value",
    )

    query = (
        "query CapturedPublicUser($selector: UserSelector) { "
        "users(selector: $selector, limit: 1) { results { _id displayName } } }"
    )
    variables = {"selector": {"usersProfile": {"slug": "gwern"}}}

    data = client.graphql("CapturedPublicUser", query, variables)

    assert data == {
        "users": {
            "results": [
                {"_id": "BtbwfsEyeT4P2eqXu", "displayName": "gwern"}
            ]
        }
    }

    _, url = session.request.call_args.args[:2]
    request_kwargs = session.request.call_args.kwargs
    assert url == "https://www.lesswrong.com/api/streamGraphql"
    assert request_kwargs["headers"]["User-Agent"] == "ForumMagnum/2.1"
    assert request_kwargs["json"] == [
        {
            "operationName": "CapturedPublicUser",
            "query": query,
            "variables": variables,
        }
    ]


# What browser_cookie3 raised on 2026-12-18 and 2026-12-24 when gnome-keyring
# dropped the lookup of Brave's cookie key.
LOST_KEYRING_LOOKUP = "Unable to get key for cookie decryption"


@pytest.mark.parametrize("lost_lookups", [1, social_notif_common.COOKIE_READ_ATTEMPTS])
def test_lost_keyring_lookup_is_retried_and_a_lasting_one_still_fails(
    monkeypatch, lost_lookups
):
    cookie_jar = []
    reads = []

    def read_brave_cookies(cookie_file, domain_name):
        reads.append(domain_name)
        if len(reads) <= lost_lookups:
            raise browser_cookie3.BrowserCookieError(LOST_KEYRING_LOOKUP)
        return cookie_jar

    monkeypatch.setattr(browser_cookie3, "brave", read_brave_cookies)
    monkeypatch.setattr(social_notif_common.time, "sleep", lambda seconds: None)

    if lost_lookups < social_notif_common.COOKIE_READ_ATTEMPTS:
        assert social_notif_common.read_brave_cookie_jar("x.com") is cookie_jar
        assert len(reads) == lost_lookups + 1
    else:
        with pytest.raises(browser_cookie3.BrowserCookieError):
            social_notif_common.read_brave_cookie_jar("x.com")
        assert len(reads) == social_notif_common.COOKIE_READ_ATTEMPTS


# Brave's real expiry for the X auth_token cookie, read on 2026-11-30: 180 days
# after the June sign-in.
CAPTURED_X_AUTH_TOKEN_EXPIRES = 1797158888


def test_login_expiry_warning_starts_a_week_before_brave_drops_the_cookie(
    monkeypatch,
) -> None:
    notifications = []
    monkeypatch.setattr(
        social_notif_common,
        "send_persistent_desktop_notification",
        lambda **notification: notifications.append(notification),
    )
    cookies = social_notif_common.BrowserCookies(
        header="auth_token=captured_value",
        values_by_name={"auth_token": "captured_value"},
        expires_by_name={"auth_token": CAPTURED_X_AUTH_TOKEN_EXPIRES},
    )

    thirteen_days_before_expiry = CAPTURED_X_AUTH_TOKEN_EXPIRES - 13 * 86400
    social_notif_common.warn_if_login_expires_soon(
        "X", cookies, "auth_token", "https://x.com", thirteen_days_before_expiry
    )
    assert notifications == []

    six_days_before_expiry = CAPTURED_X_AUTH_TOKEN_EXPIRES - 6 * 86400
    social_notif_common.warn_if_login_expires_soon(
        "X", cookies, "auth_token", "https://x.com", six_days_before_expiry
    )
    assert notifications == [
        {
            "app_name": "X",
            "summary": "X login in Brave expires 2026-12-13",
            "category": "x",
            "on_click_url": "https://x.com",
        }
    ]


def test_request_json_retries_captured_transient_get(monkeypatch) -> None:
    session = Mock(spec=requests.Session)
    session.request.return_value = captured_x_internal_error_response()
    monkeypatch.setattr(social_notif_common.time, "sleep", lambda _seconds: None)

    with pytest.raises(RuntimeError, match="returned HTTP 500"):
        social_notif_common.request_json(
            session,
            "GET",
            CAPTURED_X_DM_URL,
            headers={},
        )

    assert session.request.call_count == 3


def test_request_json_does_not_retry_post(monkeypatch) -> None:
    session = Mock(spec=requests.Session)
    session.request.return_value = captured_x_internal_error_response()
    monkeypatch.setattr(social_notif_common.time, "sleep", lambda _seconds: None)

    with pytest.raises(RuntimeError, match="returned HTTP 500"):
        social_notif_common.request_json(
            session,
            "POST",
            CAPTURED_X_DM_URL,
            headers={},
        )

    assert session.request.call_count == 1


def test_configure_logger_omits_captured_local_values(tmp_path, capsys) -> None:
    notes_utils.configure_logger(tmp_path / "social-notifs.log")

    try:
        captured_response_body = CAPTURED_X_INTERNAL_ERROR
        raise RuntimeError("captured X collection failure")
    except RuntimeError:
        notes_utils.logger.exception("X collection failed")

    output = capsys.readouterr().out
    assert "captured X collection failure" in output
    assert captured_response_body not in output


X_SELF_ID = "100"
X_CONTACT_ID = "200"
X_CHAT_CONVERSATION_ID = f"{X_CONTACT_ID}:{X_SELF_ID}"


def thrift_field(field_type: int, field_id: int, payload: bytes) -> bytes:
    return bytes([field_type]) + field_id.to_bytes(2, "big") + payload


def thrift_string(field_id: int, value: str | bytes) -> bytes:
    raw = value.encode() if isinstance(value, str) else value
    return thrift_field(11, field_id, len(raw).to_bytes(4, "big") + raw)


def thrift_struct(field_id: int, *fields: bytes) -> bytes:
    return thrift_field(12, field_id, b"".join(fields) + b"\x00")


def x_chat_event(sequence_id: int, sender_id: str, created_at_ms: int, detail: bytes) -> str:
    import base64

    encoded = (
        thrift_string(1, str(sequence_id))
        + thrift_string(3, sender_id)
        + thrift_string(4, X_CHAT_CONVERSATION_ID)
        + thrift_string(6, str(created_at_ms))
        + thrift_struct(7, detail)
        + b"\x00"
    )
    return base64.b64encode(encoded).decode()


def x_chat_message(sequence_id: int, sender_id: str, *, encrypted: bool = True) -> str:
    message = thrift_struct(
        1,
        thrift_string(100, b"\x8f\x01ciphertext"),
        thrift_field(2, 102, bytes([encrypted])),
    )
    return x_chat_event(sequence_id, sender_id, sequence_id * 10, message)


def x_chat_read_marker(read_through_sequence_id: int) -> str:
    marker = thrift_struct(12, thrift_string(1, str(read_through_sequence_id)))
    return x_chat_event(read_through_sequence_id + 1, X_SELF_ID, 1, marker)


def x_chat_item(events: list[str], read_through: int, *, muted: bool = False) -> dict:
    return {
        "conversation_detail": {
            "conversation_id": X_CHAT_CONVERSATION_ID,
            "is_muted": muted,
            "participants_results": [
                {"result": {"rest_id": X_CONTACT_ID, "core": {"name": "Contact"}}}
            ],
        },
        "latest_message_events": events,
        "latest_read_events_per_participant": [
            {
                "participant_id_results": {"rest_id": X_SELF_ID},
                "latest_mark_conversation_read_event": x_chat_read_marker(read_through),
            }
        ],
    }


def test_x_chat_event_decodes_plaintext_envelope() -> None:
    event = x_social_notifs.XChatEvent.decode(x_chat_message(7, X_CONTACT_ID))

    assert (event.sequence_id, event.sender_id, event.conversation_id) == (
        7,
        X_CONTACT_ID,
        X_CHAT_CONVERSATION_ID,
    )
    assert event.created_at_ms == 70
    assert event.is_encrypted_message


def test_x_chat_reports_only_unread_encrypted_messages_missing_from_legacy() -> None:
    state = social_notif_common.empty_state()
    item = x_chat_item(
        [
            x_chat_message(10, X_CONTACT_ID),  # already read
            x_chat_message(20, X_SELF_ID),  # sent by the user
            x_chat_message(30, X_CONTACT_ID, encrypted=False),  # legacy DM
            x_chat_message(40, X_CONTACT_ID),  # mirrored into the legacy inbox
            x_chat_message(50, X_CONTACT_ID),  # only visible in X Chat
        ],
        read_through=10,
    )

    notifications = x_social_notifs.collect_x_chat_conversation(
        item, X_SELF_ID, state, legacy_message_ids={"40"}
    )

    assert [notification.cursor.item_id for notification in notifications] == ["50"]
    assert notifications[0].label == (
        f"Contact: {x_social_notifs.X_CHAT_ENCRYPTED_TEXT}"
    )
    assert notifications[0].url == f"https://x.com/i/chat/{X_CONTACT_ID}-{X_SELF_ID}"
    assert notifications[0].conversation_id == f"{X_CONTACT_ID}-{X_SELF_ID}"
    assert state["x_chat"][f"{X_CONTACT_ID}-{X_SELF_ID}"].item_id == "50"

    assert (
        x_social_notifs.collect_x_chat_conversation(
            item, X_SELF_ID, state, legacy_message_ids={"40"}
        )
        == []
    )


def test_x_chat_skips_muted_conversations() -> None:
    item = x_chat_item([x_chat_message(50, X_CONTACT_ID)], read_through=0, muted=True)

    assert (
        x_social_notifs.collect_x_chat_conversation(
            item, X_SELF_ID, social_notif_common.empty_state(), legacy_message_ids=set()
        )
        == []
    )


X_GROUP_ID = "300"
X_NOW_MS = 10_000_000_000


def x_legacy_message(message_id: int, conversation_id: str, sender_id: str, time_ms: int, text: str, **data) -> dict:
    return {
        "message": {
            "id": str(message_id),
            "time": str(time_ms),
            "conversation_id": conversation_id,
            "message_data": {"id": str(message_id), "time": str(time_ms), "sender_id": sender_id, "text": text, **data},
        }
    }


def x_legacy_inbox(entries: list[dict]) -> dict:
    one_to_one = f"{X_SELF_ID}-{X_CONTACT_ID}"
    return {
        "inbox_initial_state": {
            "conversations": {
                one_to_one: {"conversation_id": one_to_one, "type": "ONE_TO_ONE", "trusted": True},
                X_GROUP_ID: {
                    "conversation_id": X_GROUP_ID,
                    "type": "GROUP_DM",
                    "trusted": True,
                    "name": "Trip planning",
                },
                "999-100": {"conversation_id": "999-100", "type": "ONE_TO_ONE", "trusted": False},
            },
            "users": {X_CONTACT_ID: {"name": "Contact"}, "400": {"name": "Other member"}},
            "entries": entries,
        }
    }


def test_x_dm_ledger_records_both_sides_of_dms_and_own_group_messages() -> None:
    one_to_one = f"{X_SELF_ID}-{X_CONTACT_ID}"
    day_ms = 24 * 60 * 60 * 1000
    payload = x_legacy_inbox(
        [
            {"trust_conversation": {}},
            x_legacy_message(1, one_to_one, X_CONTACT_ID, X_NOW_MS - 8 * day_ms, "too old for a new conversation"),
            x_legacy_message(2, one_to_one, X_CONTACT_ID, X_NOW_MS - 3_000, "question?", recipient_id=X_SELF_ID),
            x_legacy_message(
                3, one_to_one, X_SELF_ID, X_NOW_MS - 2_000, "answer", recipient_id=X_CONTACT_ID,
                reply_data={"id": "2", "sender_id": X_CONTACT_ID},
            ),
            x_legacy_message(4, X_GROUP_ID, "400", X_NOW_MS - 1_500, "anyone around?"),
            x_legacy_message(5, X_GROUP_ID, X_SELF_ID, X_NOW_MS - 1_000, "me"),
            x_legacy_message(6, "999-100", "999", X_NOW_MS - 500, "message request"),
        ]
    )
    state = social_notif_common.empty_state()

    records = x_social_notifs.x_dm_ledger_records(payload, X_SELF_ID, state, X_NOW_MS)

    assert [
        (r["conversation_type"], r["conversation_id"], r["conversation_name"], r["message_id"], r["from_me"], r["sender_name"], r["text"], r["reply_to_message_id"])
        for r in records
    ] == [
        ("dm", one_to_one, "Contact", "2", False, "Contact", "question?", None),
        ("dm", one_to_one, "Contact", "3", True, "me", "answer", "2"),
        ("group", X_GROUP_ID, "Trip planning", "5", True, "me", "me", None),
    ]
    assert {key: cursor.item_id for key, cursor in state["x_dm_ledger"].items()} == {one_to_one: "3", X_GROUP_ID: "5"}

    payload["inbox_initial_state"]["entries"].append(
        x_legacy_message(7, one_to_one, X_SELF_ID, X_NOW_MS - 100, "follow-up", recipient_id=X_CONTACT_ID)
    )
    again = x_social_notifs.x_dm_ledger_records(payload, X_SELF_ID, state, X_NOW_MS)
    assert [r["message_id"] for r in again] == ["7"]


def test_x_chat_ledger_records_messages_missing_from_legacy() -> None:
    state = social_notif_common.empty_state()
    item = x_chat_item(
        [
            x_chat_message(10, X_CONTACT_ID),  # only visible in X Chat
            x_chat_message(20, X_SELF_ID),  # the user's reply, only in X Chat
            x_chat_message(25, X_SELF_ID, encrypted=False),  # flagged unencrypted, yet only in X Chat
            x_chat_message(30, X_SELF_ID, encrypted=False),  # recorded from the legacy inbox
            x_chat_message(40, X_SELF_ID),  # mirrored into the legacy inbox
        ],
        read_through=10,
    )
    conversation_key = f"{X_CONTACT_ID}-{X_SELF_ID}"

    records = x_social_notifs.x_chat_ledger_records(item, X_SELF_ID, state, {"30", "40"}, now_ms=1_000)

    assert [
        (r["conversation_type"], r["conversation_id"], r["conversation_name"], r["message_id"], r["timestamp_ms"], r["from_me"], r["sender_name"], r["text"])
        for r in records
    ] == [
        ("dm", conversation_key, "Contact", "10", 100, False, "Contact", None),
        ("dm", conversation_key, "Contact", "20", 200, True, "me", None),
        ("dm", conversation_key, "Contact", "25", 250, True, "me", None),
    ]
    # The cursor passes the messages recorded from the legacy inbox too.
    assert state["x_chat_ledger"][conversation_key].item_id == "40"
    assert x_social_notifs.x_chat_ledger_records(item, X_SELF_ID, state, {"30", "40"}, now_ms=1_000) == []


def test_x_chat_ledger_keeps_only_the_users_own_group_messages() -> None:
    item = x_chat_item([x_chat_message(10, X_CONTACT_ID), x_chat_message(20, X_SELF_ID)], read_through=0)
    item["conversation_detail"]["conversation_id"] = "g123"

    records = x_social_notifs.x_chat_ledger_records(
        item, X_SELF_ID, social_notif_common.empty_state(), set(), now_ms=1_000
    )

    assert [(r["conversation_type"], r["conversation_id"], r["message_id"], r["from_me"]) for r in records] == [
        ("group", "g123", "20", True)
    ]


def test_x_bearer_token_is_found_in_an_x_web_chunk() -> None:
    entry = "https://abs.twimg.com/x-web/x-web/entry-client-AAAA.js"
    pages = {
        x_social_notifs.X_BOOTSTRAP_URL: f'<script type="module" src="{entry}"></script>',
        entry: 'import{a as b}from"./assets/One.js";import{c}from"./assets/Two.js";',
        "https://abs.twimg.com/x-web/x-web/assets/One.js": "no token here",
        "https://abs.twimg.com/x-web/x-web/assets/Two.js": 'headers:{authorization:"Bearer TOKEN%3Dabc"}',
    }
    requested = []

    class Session:
        def get(self, url, **_kwargs):
            requested.append(url)
            response = Mock()
            response.status_code = 200
            response.text = pages[url]
            return response

    assert x_social_notifs.fetch_x_bearer_token(Session(), "cookie") == "TOKEN%3Dabc"
    assert requested[-1].endswith("assets/Two.js")


def test_x_bearer_token_still_reads_the_legacy_client_bundle() -> None:
    main = "https://abs.twimg.com/responsive-web/client-web/main.1234.js"
    pages = {
        x_social_notifs.X_BOOTSTRAP_URL: f'<script src="{main}"></script>',
        main: '"Bearer LEGACY"',
    }

    class Session:
        def get(self, url, **_kwargs):
            response = Mock()
            response.status_code = 200
            response.text = pages[url]
            return response

    assert x_social_notifs.fetch_x_bearer_token(Session(), "cookie") == "LEGACY"
