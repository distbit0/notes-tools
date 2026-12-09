from __future__ import annotations

import base64
import functools
import json
import re
import struct
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote

import requests

import dm_ledger
from notes_utils import format_notification_label
from social_notif_common import (
    ItemCursor,
    SocialNotification,
    USER_AGENT,
    cursor_sort_key,
    is_newer_than_cursor,
    load_brave_cookies,
    parse_int,
    request_json,
    require_non_empty_string,
    update_state_cursor,
    warn_if_login_expires_soon,
)


X_BOOTSTRAP_URL = "https://x.com/notifications"
X_API_BASE_URL = "https://x.com/i/api"
# Captured from x.com/i/chat network traffic (2026-11-29). X Chat's encrypted
# messages never appear in the legacy DM inbox, so this persisted query is the
# only source for them; if X retires it, the X Chat collector fails visibly.
X_CHAT_INBOX_QUERY_PATH = "/graphql/CXJ0arxEfWa5ey3fpUd0zQ/GetInitialXChatPageQuery"
X_CHAT_MESSAGE_PULL_VERSION = 1788882958
X_CHAT_INBOX_CONVERSATION_LIMIT = 20
X_CHAT_EVENTS_PER_CONVERSATION = 10
X_CHAT_ENCRYPTED_TEXT = "[encrypted X Chat message; open X to read it]"
# A conversation with no DM ledger cursor yet is recorded from this far back.
X_LEDGER_INITIAL_LOOKBACK_MS = 7 * 24 * 60 * 60 * 1000
X_MENTION_ELEMENTS = {
    "user_replied_to_your_tweet": "reply",
    "user_mentioned_you": "mention",
}
X_COMMON_PARAMS = {
    "include_profile_interstitial_type": "1",
    "include_blocking": "1",
    "include_blocked_by": "1",
    "include_followed_by": "1",
    "include_want_retweets": "1",
    "include_mute_edge": "1",
    "include_can_dm": "1",
    "include_can_media_tag": "1",
    "include_ext_has_nft_avatar": "1",
    "include_ext_is_blue_verified": "1",
    "include_ext_verified_type": "1",
    "include_ext_profile_image_shape": "1",
    "skip_status": "1",
    "cards_platform": "Web-12",
    "include_cards": "1",
    "include_ext_alt_text": "true",
    "include_ext_limited_action_results": "false",
    "include_quote_count": "true",
    "include_reply_count": "1",
    "tweet_mode": "extended",
    "include_ext_views": "true",
    "include_entities": "true",
    "include_user_entities": "true",
    "include_ext_media_color": "true",
    "include_ext_media_availability": "true",
    "include_ext_sensitive_media_warning": "true",
    "send_error_codes": "true",
    "simple_quoted_tweet": "true",
}


def parse_x_self_user_id(twid_cookie: str) -> str:
    decoded = unquote(twid_cookie)
    match = re.search(r"u=(\d+)", decoded)
    if not match:
        raise RuntimeError("X twid cookie does not contain a user id")
    return match.group(1)


# The legacy web client lists its bundles on the page. The x-web client that
# replaced it on 10 Dec 2026 lists one entry script, which imports chunks from
# its assets/ folder; the bearer token is in one of those chunks.
LEGACY_WEB_SCRIPT_RE = re.compile(
    r"https://abs\.twimg\.com/responsive-web/client-web/[^\"<>]+?\.js"
)
X_WEB_ENTRY_SCRIPT_RE = re.compile(r"https://abs\.twimg\.com/x-web/x-web/[^\"'<> ]+?\.js")
X_WEB_CHUNK_RE = re.compile(r"""["'(]\.?/?(assets/[A-Za-z0-9_.-]+\.js)["')]""")
BEARER_TOKEN_RE = re.compile(r"Bearer ([A-Za-z0-9%_-]+)")


def fetch_x_bearer_token(session: requests.Session, cookie_header: str) -> str:
    response = session.get(
        X_BOOTSTRAP_URL,
        headers={"Cookie": cookie_header, "User-Agent": USER_AGENT},
        timeout=30,
    )
    if response.status_code >= 400:
        raise RuntimeError(
            f"X bootstrap returned HTTP {response.status_code}: {response.text[:500]}"
        )

    legacy_scripts = sorted(
        set(LEGACY_WEB_SCRIPT_RE.findall(response.text)),
        key=lambda url: ("main." not in url, url),
    )
    entry_scripts = sorted(set(X_WEB_ENTRY_SCRIPT_RE.findall(response.text)))
    pending = list(legacy_scripts or entry_scripts)
    if not pending:
        raise RuntimeError("X bootstrap page did not include web app scripts")

    fetched: set[str] = set()
    while pending:
        script_url = pending.pop(0)
        if script_url in fetched:
            continue
        fetched.add(script_url)
        script_response = session.get(
            script_url,
            headers={"User-Agent": USER_AGENT},
            timeout=30,
        )
        if script_response.status_code >= 400:
            raise RuntimeError(
                f"X script returned HTTP {script_response.status_code}: {script_url}"
            )
        match = BEARER_TOKEN_RE.search(script_response.text)
        if match:
            return match.group(1)
        if script_url in entry_scripts:
            base_url = script_url.rsplit("/", 1)[0]
            pending.extend(
                f"{base_url}/{chunk}"
                for chunk in sorted(set(X_WEB_CHUNK_RE.findall(script_response.text)))
            )

    raise RuntimeError("Could not find X bearer token in web app scripts")


@dataclass(frozen=True)
class XClient:
    session: requests.Session
    cookie_header: str
    csrf_token: str
    bearer_token: str
    self_user_id: str

    @classmethod
    def from_brave(cls) -> "XClient":
        cookies = load_brave_cookies(("x.com",))
        warn_if_login_expires_soon("X", cookies, "auth_token", "https://x.com", time.time())
        csrf_token = require_non_empty_string(
            cookies.values_by_name.get("ct0"),
            field_name="X ct0 cookie",
        )
        self_user_id = parse_x_self_user_id(
            require_non_empty_string(
                cookies.values_by_name.get("twid"),
                field_name="X twid cookie",
            )
        )
        session = requests.Session()
        bearer_token = fetch_x_bearer_token(session, cookies.header)
        return cls(
            session=session,
            cookie_header=cookies.header,
            csrf_token=csrf_token,
            bearer_token=bearer_token,
            self_user_id=self_user_id,
        )

    def api_headers(self, referer: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.bearer_token}",
            "Cookie": self.cookie_header,
            "X-CSRF-Token": self.csrf_token,
            "X-Twitter-Active-User": "yes",
            "X-Twitter-Auth-Type": "OAuth2Session",
            "X-Twitter-Client-Language": "en",
            "Accept": "application/json",
            "Referer": referer,
            "User-Agent": USER_AGENT,
        }

    def get_json(
        self, path: str, *, params: dict[str, str], referer: str
    ) -> dict[str, Any]:
        payload = request_json(
            self.session,
            "GET",
            f"{X_API_BASE_URL}{path}",
            headers=self.api_headers(referer),
            params=params,
        )
        if not isinstance(payload, dict):
            raise RuntimeError(f"Unexpected X response for {path}")
        return payload

    def fetch_mentions(self) -> dict[str, Any]:
        return self.get_json(
            "/2/notifications/mentions.json",
            params={**X_COMMON_PARAMS, "count": "20"},
            referer="https://x.com/notifications/mentions",
        )

    def fetch_dm_inbox(self) -> dict[str, Any]:
        return self.get_json(
            "/1.1/dm/inbox_initial_state.json",
            params={
                **X_COMMON_PARAMS,
                "nsfw_filtering_enabled": "false",
                "filter_low_quality": "true",
                "include_quality": "all",
                "dm_secret_conversations_enabled": "false",
                "krs_registration_enabled": "true",
            },
            referer="https://x.com/messages",
        )

    def fetch_chat_inbox(self) -> dict[str, Any]:
        variables = {
            "query_settings": {
                "conversation_event_limit": X_CHAT_EVENTS_PER_CONVERSATION,
                "inbox_conversation_event_limit": X_CHAT_EVENTS_PER_CONVERSATION,
                "inbox_conversation_limit": X_CHAT_INBOX_CONVERSATION_LIMIT,
                "user_event_limit": 50,
            },
            "message_pull_version": X_CHAT_MESSAGE_PULL_VERSION,
        }
        return self.get_json(
            X_CHAT_INBOX_QUERY_PATH,
            params={"variables": json.dumps(variables)},
            referer="https://x.com/i/chat",
        )


@functools.cache
def brave_x_client() -> XClient:
    # One bootstrap per run serves both the legacy and X Chat collectors.
    return XClient.from_brave()


def x_mentions_unread_sort_index(payload: dict[str, Any]) -> int:
    instructions = payload.get("timeline", {}).get("instructions")
    if not isinstance(instructions, list):
        raise RuntimeError("X mentions response missing timeline instructions")

    for instruction in instructions:
        if not isinstance(instruction, dict):
            raise RuntimeError("Invalid X timeline instruction")
        marker = instruction.get("markEntriesUnreadGreaterThanSortIndex")
        if marker is None:
            continue
        if not isinstance(marker, dict):
            raise RuntimeError("Invalid X unread sort marker")
        return parse_int(marker.get("sortIndex"), field_name="X unread sort index")

    raise RuntimeError("X mentions response missing unread sort marker")


def x_timeline_entries(payload: dict[str, Any]) -> list[dict[str, Any]]:
    instructions = payload.get("timeline", {}).get("instructions")
    if not isinstance(instructions, list):
        raise RuntimeError("X response missing timeline instructions")

    entries: list[dict[str, Any]] = []
    for instruction in instructions:
        if not isinstance(instruction, dict):
            raise RuntimeError("Invalid X timeline instruction")
        raw_entries = instruction.get("addEntries", {}).get("entries", [])
        if not isinstance(raw_entries, list):
            raise RuntimeError("Invalid X addEntries payload")
        if any(not isinstance(entry, dict) for entry in raw_entries):
            raise RuntimeError("Invalid X timeline entry")
        entries.extend(raw_entries)
    return entries


def collect_x_mentions(
    client: XClient,
    state: dict[str, dict[str, ItemCursor]],
) -> list[SocialNotification]:
    payload = client.fetch_mentions()
    global_objects = payload.get("globalObjects")
    if not isinstance(global_objects, dict):
        raise RuntimeError("X mentions response missing globalObjects")
    entries = x_timeline_entries(payload)
    unread_sort_index = x_mentions_unread_sort_index(payload)
    if not global_objects:
        # X omits both maps on an empty, cursor-only mentions timeline.
        # Reject item-bearing responses rather than treating missing data as empty.
        for entry in entries:
            content = entry.get("content")
            if not isinstance(content, dict) or set(content) != {"operation"}:
                raise RuntimeError("X mentions item is missing globalObjects data")
            operation = content["operation"]
            cursor = operation.get("cursor") if isinstance(operation, dict) else None
            if not isinstance(cursor, dict) or cursor.get("cursorType") not in {
                "Top", "Bottom"
            }:
                raise RuntimeError("Invalid X empty mentions cursor")
        return []

    tweets = global_objects.get("tweets")
    users = global_objects.get("users")
    if not isinstance(tweets, dict) or not isinstance(users, dict):
        raise RuntimeError("X mentions response missing tweets/users")

    previous_cursor = state["x_reply"].get("mentions")
    records: list[tuple[ItemCursor, str, str, str]] = []

    for entry in entries:
        item = (entry.get("content") or {}).get("item") or {}
        item_content = item.get("content") or {}
        tweet_ref = item_content.get("tweet") or {}
        if not isinstance(tweet_ref, dict) or not tweet_ref.get("id"):
            continue

        element = (item.get("clientEventInfo") or {}).get("element")
        kind = X_MENTION_ELEMENTS.get(element)
        if kind is None:
            continue

        tweet_id = require_non_empty_string(tweet_ref.get("id"), field_name="tweet id")
        tweet = tweets.get(tweet_id)
        if not isinstance(tweet, dict):
            raise RuntimeError(f"X tweet {tweet_id} missing from globalObjects")

        sender_id = require_non_empty_string(
            tweet.get("user_id_str"),
            field_name=f"sender id for tweet {tweet_id}",
        )
        sender = users.get(sender_id)
        if not isinstance(sender, dict):
            raise RuntimeError(f"X user {sender_id} missing from globalObjects")

        sender_name = require_non_empty_string(
            sender.get("name") or sender.get("screen_name"),
            field_name=f"sender name for tweet {tweet_id}",
        )
        screen_name = require_non_empty_string(
            sender.get("screen_name"),
            field_name=f"screen name for tweet {tweet_id}",
        )
        sort_index = parse_int(entry.get("sortIndex"), field_name="X sortIndex")
        cursor = ItemCursor("mentions", sort_index, tweet_id)
        url = f"https://x.com/{screen_name}/status/{tweet_id}"
        records.append((cursor, kind, sender_name, url))

    notifications: list[SocialNotification] = []
    for cursor, kind, sender_name, url in sorted(
        records, key=lambda record: cursor_sort_key(record[0])
    ):
        tweet = tweets[cursor.item_id]
        update_state_cursor(state, "x_reply", cursor)
        if not is_newer_than_cursor(cursor, previous_cursor):
            continue
        if cursor.timestamp_ms <= unread_sort_index:
            continue

        notifications.append(
            SocialNotification(
                source="X",
                kind=kind,
                label=format_notification_label(
                    sender_name=sender_name,
                    raw_text=tweet.get("full_text"),
                ),
                url=url,
                cursor=cursor,
            )
        )

    return notifications


def x_user_name(users: dict[str, Any], user_id: str) -> str:
    user = users.get(user_id)
    if not isinstance(user, dict):
        return f"user {user_id}"
    return require_non_empty_string(
        user.get("name") or user.get("screen_name") or f"user {user_id}",
        field_name=f"X user name for {user_id}",
    )


def x_conversation_name(
    conversation: dict[str, Any],
    users: dict[str, Any],
    *,
    self_user_id: str,
) -> str | None:
    if conversation.get("type") == "ONE_TO_ONE":
        return None

    title = conversation.get("name")
    if isinstance(title, str) and title.strip():
        return title.strip()

    participants = conversation.get("participants")
    if not isinstance(participants, list):
        return None
    names = [
        x_user_name(users, str(participant.get("user_id")))
        for participant in participants
        if isinstance(participant, dict)
        and str(participant.get("user_id")) != self_user_id
    ]
    return ", ".join(names) if names else None


def collect_x_dms(
    client: XClient,
    state: dict[str, dict[str, ItemCursor]],
) -> list[SocialNotification]:
    payload = client.fetch_dm_inbox()
    inbox_state = payload.get("inbox_initial_state")
    if not isinstance(inbox_state, dict):
        raise RuntimeError("X DM response missing inbox_initial_state")

    conversations = inbox_state.get("conversations")
    users = inbox_state.get("users")
    entries = inbox_state.get("entries")
    if not isinstance(conversations, dict) or not isinstance(users, dict):
        raise RuntimeError("X DM response missing conversations/users")
    if not isinstance(entries, list):
        raise RuntimeError("X DM response missing entries")

    records: list[tuple[ItemCursor, str, str | None, str, str, int]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise RuntimeError("Invalid X DM entry")
        message = entry.get("message")
        if not isinstance(message, dict):
            continue

        conversation_id = require_non_empty_string(
            message.get("conversation_id"),
            field_name="X DM conversation id",
        )
        conversation = conversations.get(conversation_id)
        if not isinstance(conversation, dict):
            raise RuntimeError(f"X conversation {conversation_id} missing")

        if conversation.get("trusted") is not True:
            continue
        if (
            conversation.get("muted") is True
            or conversation.get("notifications_disabled") is True
        ):
            continue

        message_data = message.get("message_data")
        if not isinstance(message_data, dict):
            raise RuntimeError(f"X DM {message.get('id')} missing message_data")
        sender_id = require_non_empty_string(
            message_data.get("sender_id"),
            field_name=f"sender id for X DM {message.get('id')}",
        )
        if sender_id == client.self_user_id:
            continue

        message_id = require_non_empty_string(message.get("id"), field_name="X DM id")
        message_timestamp_ms = parse_int(message.get("time"), field_name="X DM time")
        last_read_event_id = parse_int(
            conversation.get("last_read_event_id") or 0,
            field_name=f"last_read_event_id for X conversation {conversation_id}",
        )
        sender_name = x_user_name(users, sender_id)
        conversation_name = x_conversation_name(
            conversation,
            users,
            self_user_id=client.self_user_id,
        )
        cursor = ItemCursor(conversation_id, message_timestamp_ms, message_id)
        url = f"https://x.com/messages/{conversation_id}"
        records.append(
            (
                cursor,
                sender_name,
                conversation_name,
                str(message_data.get("text") or ""),
                url,
                last_read_event_id,
            )
        )

    notifications: list[SocialNotification] = []
    for (
        cursor,
        sender_name,
        conversation_name,
        raw_text,
        url,
        last_read_event_id,
    ) in sorted(records, key=lambda record: cursor_sort_key(record[0])):
        previous_cursor = state["x_dm"].get(cursor.record_key)
        update_state_cursor(state, "x_dm", cursor)
        if not is_newer_than_cursor(cursor, previous_cursor):
            continue
        if parse_int(cursor.item_id, field_name="X DM cursor id") <= last_read_event_id:
            continue

        notifications.append(
            SocialNotification(
                source="X",
                kind="dm",
                label=format_notification_label(
                    sender_name=sender_name,
                    raw_text=raw_text,
                    conversation_name=conversation_name,
                ),
                url=url,
                cursor=cursor,
                conversation_id=cursor.record_key,
            )
        )

    dm_ledger.append_records(
        "x",
        x_dm_ledger_records(
            payload, client.self_user_id, state, int(time.time() * 1000)
        ),
    )
    return notifications


def is_new_for_ledger(
    cursor: ItemCursor, previous: ItemCursor | None, now_ms: int
) -> bool:
    if previous is None:
        return cursor.timestamp_ms >= now_ms - X_LEDGER_INITIAL_LOOKBACK_MS
    return is_newer_than_cursor(cursor, previous)


def x_dm_ledger_records(
    payload: dict[str, Any],
    self_user_id: str,
    state: dict[str, dict[str, ItemCursor]],
    now_ms: int,
) -> list[dict[str, Any]]:
    """DM ledger records from the legacy DM inbox: both sides of one-to-one
    conversations and the user's own messages in group DMs, read or not."""
    inbox_state = payload["inbox_initial_state"]
    conversations = inbox_state["conversations"]
    users = inbox_state["users"]
    previous_cursors = dict(state["x_dm_ledger"])
    records: list[dict[str, Any]] = []
    for entry in inbox_state["entries"]:
        message = entry.get("message")
        if not isinstance(message, dict):
            continue
        conversation_id = require_non_empty_string(
            message.get("conversation_id"), field_name="X DM conversation id"
        )
        conversation = conversations[conversation_id]
        # Untrusted conversations are message requests the user never accepted.
        if conversation.get("trusted") is not True:
            continue
        message_id = require_non_empty_string(message.get("id"), field_name="X DM id")
        cursor = ItemCursor(
            conversation_id,
            parse_int(message.get("time"), field_name="X DM time"),
            message_id,
        )
        if not is_new_for_ledger(cursor, previous_cursors.get(conversation_id), now_ms):
            continue
        update_state_cursor(state, "x_dm_ledger", cursor)
        message_data = message["message_data"]
        sender_id = require_non_empty_string(
            message_data.get("sender_id"), field_name=f"sender id for X DM {message_id}"
        )
        from_me = sender_id == self_user_id
        is_group = conversation.get("type") != "ONE_TO_ONE"
        if is_group and not from_me:
            continue
        if is_group:
            conversation_name = x_conversation_name(
                conversation, users, self_user_id=self_user_id
            ) or f"group {conversation_id}"
        else:
            partner_id = require_non_empty_string(
                message_data.get("recipient_id") if from_me else sender_id,
                field_name=f"partner of X DM {message_id}",
            )
            conversation_name = x_user_name(users, partner_id)
        reply_id = (message_data.get("reply_data") or {}).get("id")
        records.append(
            dm_ledger.ledger_record(
                conversation_type="group" if is_group else "dm",
                conversation_id=conversation_id,
                conversation_name=conversation_name,
                message_id=message_id,
                timestamp_ms=cursor.timestamp_ms,
                from_me=from_me,
                sender_name="me" if from_me else x_user_name(users, sender_id),
                text=message_data.get("text") or None,
                reply_to_message_id=str(reply_id) if reply_id else None,
            )
        )
    return sorted(records, key=lambda record: (record["timestamp_ms"], record["message_id"]))


def collect_x_notifications(
    state: dict[str, dict[str, ItemCursor]],
) -> list[SocialNotification]:
    client = brave_x_client()
    return collect_x_mentions(client, state) + collect_x_dms(client, state)


THRIFT_STOP = 0
THRIFT_FIXED_WIDTHS = {2: "?", 3: "b", 4: ">d", 6: ">h", 8: ">i", 10: ">q"}
THRIFT_STRING, THRIFT_STRUCT, THRIFT_MAP, THRIFT_SET, THRIFT_LIST = 11, 12, 13, 14, 15


def thrift_value(field_type: int, buffer: bytes, index: int) -> tuple[Any, int]:
    if field_type in THRIFT_FIXED_WIDTHS:
        value_format = THRIFT_FIXED_WIDTHS[field_type]
        return struct.unpack_from(value_format, buffer, index)[0], index + struct.calcsize(
            value_format
        )
    if field_type == THRIFT_STRING:
        (length,) = struct.unpack_from(">i", buffer, index)
        index += 4
        return buffer[index : index + length], index + length
    if field_type == THRIFT_STRUCT:
        return thrift_struct(buffer, index)
    if field_type in (THRIFT_LIST, THRIFT_SET):
        element_type, count = struct.unpack_from(">bi", buffer, index)
        index += 5
        values = []
        for _ in range(count):
            value, index = thrift_value(element_type, buffer, index)
            values.append(value)
        return values, index
    if field_type == THRIFT_MAP:
        key_type, value_type, count = struct.unpack_from(">bbi", buffer, index)
        index += 6
        pairs = []
        for _ in range(count):
            key, index = thrift_value(key_type, buffer, index)
            value, index = thrift_value(value_type, buffer, index)
            pairs.append((key, value))
        return pairs, index
    raise RuntimeError(f"Unsupported Thrift field type {field_type}")


def thrift_struct(buffer: bytes, index: int = 0) -> tuple[dict[int, Any], int]:
    fields: dict[int, Any] = {}
    while True:
        field_type = buffer[index]
        index += 1
        if field_type == THRIFT_STOP:
            return fields, index
        (field_id,) = struct.unpack_from(">h", buffer, index)
        fields[field_id], index = thrift_value(field_type, buffer, index + 2)


@dataclass(frozen=True)
class XChatEvent:
    """Plaintext envelope of an X Chat message event (Thrift binary protocol)."""

    sequence_id: int
    sender_id: str
    conversation_id: str
    created_at_ms: int
    detail: dict[int, Any]

    # Event fields: 1 sequence id, 3 sender id, 4 conversation id, 6 created-at
    # milliseconds, 7 a union whose field 1 is a message and field 12 a read
    # marker. Message field 102 flags end-to-end encrypted contents.
    @classmethod
    def decode(cls, encoded_event: str) -> "XChatEvent":
        fields, _end = thrift_struct(base64.b64decode(encoded_event))
        try:
            return cls(
                sequence_id=int(fields[1]),
                sender_id=fields[3].decode("ascii"),
                conversation_id=fields[4].decode("ascii"),
                created_at_ms=int(fields[6]),
                detail=fields[7],
            )
        except (KeyError, ValueError, AttributeError) as exc:
            raise RuntimeError("Unrecognised X Chat event layout") from exc

    @property
    def is_message(self) -> bool:
        return isinstance(self.detail.get(1), dict)

    @property
    def is_encrypted_message(self) -> bool:
        return self.is_message and self.detail[1].get(102) is True

    @property
    def read_through_sequence_id(self) -> int | None:
        read_marker = self.detail.get(12)
        if not isinstance(read_marker, dict) or 1 not in read_marker:
            return None
        return int(read_marker[1])


def x_chat_user_names(conversation_detail: dict[str, Any]) -> dict[str, str]:
    names: dict[str, str] = {}
    for key in ("participants_results", "group_members_results"):
        for participant in conversation_detail.get(key) or []:
            result = participant.get("result") if isinstance(participant, dict) else None
            core = result.get("core") if isinstance(result, dict) else None
            if isinstance(core, dict) and isinstance(result.get("rest_id"), str):
                name = core.get("name") or core.get("screen_name")
                if isinstance(name, str) and name.strip():
                    names[result["rest_id"]] = name.strip()
    return names


def x_chat_conversation_key(conversation_id: str) -> str:
    # X Chat joins one-to-one participant ids with ":"; the legacy inbox and
    # the x.com/i/chat URL use "-", so both collectors share one inbox line.
    return conversation_id.replace(":", "-")


def legacy_dm_message_ids(payload: dict[str, Any]) -> set[str]:
    entries = (payload.get("inbox_initial_state") or {}).get("entries")
    if not isinstance(entries, list):
        raise RuntimeError("X DM response missing entries")
    return {
        str(entry["message"]["id"])
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("message"), dict)
    }


def collect_x_chat_conversation(
    item: dict[str, Any],
    self_user_id: str,
    state: dict[str, dict[str, ItemCursor]],
    legacy_message_ids: set[str],
) -> list[SocialNotification]:
    detail = item.get("conversation_detail")
    if not isinstance(detail, dict):
        raise RuntimeError("X Chat inbox item is missing conversation_detail")
    conversation_id = require_non_empty_string(
        detail.get("conversation_id"), field_name="X Chat conversation id"
    )
    if detail.get("is_muted") is True:
        return []

    read_through = 0
    for read_event in item.get("latest_read_events_per_participant") or []:
        reader = (read_event.get("participant_id_results") or {}).get("rest_id")
        if reader != self_user_id:
            continue
        marker = XChatEvent.decode(
            require_non_empty_string(
                read_event.get("latest_mark_conversation_read_event"),
                field_name="X Chat read event",
            )
        ).read_through_sequence_id
        if marker is not None:
            read_through = marker

    names = x_chat_user_names(detail)
    is_group = conversation_id.startswith("g")
    other_names = [name for user_id, name in names.items() if user_id != self_user_id]
    conversation_name = ", ".join(other_names) if is_group and other_names else None
    conversation_key = x_chat_conversation_key(conversation_id)
    previous_cursor = state["x_chat"].get(conversation_key)

    events = sorted(
        (XChatEvent.decode(encoded) for encoded in item.get("latest_message_events") or []),
        key=lambda event: (event.created_at_ms, event.sequence_id),
    )
    notifications: list[SocialNotification] = []
    for event in events:
        # X mirrors many messages into the legacy inbox under the same id, where
        # collect_x_dms reports them with readable text; only the rest are new here.
        if not event.is_encrypted_message or event.sender_id == self_user_id:
            continue
        if str(event.sequence_id) in legacy_message_ids:
            continue
        cursor = ItemCursor(conversation_key, event.created_at_ms, str(event.sequence_id))
        update_state_cursor(state, "x_chat", cursor)
        if not is_newer_than_cursor(cursor, previous_cursor):
            continue
        if event.sequence_id <= read_through:
            continue
        notifications.append(
            SocialNotification(
                source="X",
                kind="dm",
                label=format_notification_label(
                    sender_name=names.get(event.sender_id, f"user {event.sender_id}"),
                    raw_text=X_CHAT_ENCRYPTED_TEXT,
                    conversation_name=conversation_name,
                ),
                url=f"https://x.com/i/chat/{conversation_key}",
                cursor=cursor,
                conversation_id=conversation_key,
            )
        )
    return notifications


def x_chat_ledger_records(
    item: dict[str, Any],
    self_user_id: str,
    state: dict[str, dict[str, ItemCursor]],
    legacy_message_ids: set[str],
    now_ms: int,
) -> list[dict[str, Any]]:
    """DM ledger records of the X Chat messages that the legacy inbox lacks:
    both sides of one-to-one chats and the user's own group messages. Only
    their plaintext envelope is decoded (most are end-to-end encrypted), so
    their text is not recorded."""
    detail = item["conversation_detail"]
    conversation_id = require_non_empty_string(
        detail.get("conversation_id"), field_name="X Chat conversation id"
    )
    conversation_key = x_chat_conversation_key(conversation_id)
    is_group = conversation_id.startswith("g")
    names = x_chat_user_names(detail)
    other_names = [name for user_id, name in names.items() if user_id != self_user_id]
    conversation_name = ", ".join(other_names) or f"chat {conversation_key}"
    previous = state["x_chat_ledger"].get(conversation_key)
    records: list[dict[str, Any]] = []
    for encoded_event in item.get("latest_message_events") or []:
        event = XChatEvent.decode(encoded_event)
        cursor = ItemCursor(conversation_key, event.created_at_ms, str(event.sequence_id))
        if not is_new_for_ledger(cursor, previous, now_ms):
            continue
        update_state_cursor(state, "x_chat_ledger", cursor)
        from_me = event.sender_id == self_user_id
        # Messages mirrored into the legacy inbox are recorded from there, with
        # their text. X Chat sets its encryption flag (field 102) false on some
        # messages that never reach the legacy inbox, so the flag is not used.
        if not event.is_message or str(event.sequence_id) in legacy_message_ids:
            continue
        if is_group and not from_me:
            continue
        records.append(
            dm_ledger.ledger_record(
                conversation_type="group" if is_group else "dm",
                conversation_id=conversation_key,
                conversation_name=conversation_name,
                message_id=str(event.sequence_id),
                timestamp_ms=event.created_at_ms,
                from_me=from_me,
                sender_name="me"
                if from_me
                else names.get(event.sender_id, f"user {event.sender_id}"),
                text=None,
            )
        )
    return sorted(records, key=lambda record: (record["timestamp_ms"], record["message_id"]))


def collect_x_chat_notifications(
    state: dict[str, dict[str, ItemCursor]],
) -> list[SocialNotification]:
    client = brave_x_client()
    payload = client.fetch_chat_inbox()
    page = (payload.get("data") or {}).get("get_initial_chat_page")
    if not isinstance(page, dict) or not isinstance(page.get("items"), list):
        raise RuntimeError("X Chat inbox response is missing its items")
    legacy_message_ids = legacy_dm_message_ids(client.fetch_dm_inbox())
    notifications: list[SocialNotification] = []
    ledger_records: list[dict[str, Any]] = []
    now_ms = int(time.time() * 1000)
    for item in page["items"]:
        notifications.extend(
            collect_x_chat_conversation(
                item, client.self_user_id, state, legacy_message_ids
            )
        )
        ledger_records.extend(
            x_chat_ledger_records(
                item, client.self_user_id, state, legacy_message_ids, now_ms
            )
        )
    dm_ledger.append_records("x", ledger_records)
    return notifications
