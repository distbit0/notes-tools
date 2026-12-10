"""Saves unread Slack DMs, mentions, followed-thread replies and the other
Activity items Slack badges, from one workspace, as notes and desktop
notifications.

Reads as the Slack web client, with the session token that the user's Slack
sign-in in Brave yields on every run, and never changes Slack read state. Also
appends both sides of every one-to-one human DM, read or not, and the user's
own messages in channels and group DMs, to the private DM ledger
(`dm_ledger.py`).
"""
from __future__ import annotations

import html
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import requests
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
from social_notif_common import (
    USER_AGENT,
    load_brave_cookies,
    warn_if_login_expires_soon,
)


# The workspace's subdomain, e.g. "acme" for acme.slack.com. It lives in the
# ignored .env because this repository is public.
SLACK_WORKSPACE_DOMAIN_ENV = "SLACK_WORKSPACE_DOMAIN"

NOTES_FILE = Path.home() / "notes/inbox-index.md"
LOG_PATH = Path(__file__).with_name("slack-notifs.log")
STATE_PATH = Path.home() / ".local/state/slack-notifs-state.json"
# Cursors of what was notified: per conversation (dm, mention), per thread
# (thread) and per Activity item (activity).
STATE_KINDS = ("dm", "mention", "thread", "activity")
# Newest message ts recorded per one-to-one DM in the ledger.
DM_LEDGER_STATE_PATH = Path.home() / ".local/state/slack-dm-ledger-state.json"
# A DM with no ledger entry yet is recorded from this far back.
DM_LEDGER_INITIAL_LOOKBACK = timedelta(days=7)
# The user's own messages outside one-to-one DMs, found by search: when the
# last search ran, and the messages it recorded that the next one may see again.
OWN_MESSAGES_STATE_PATH = Path.home() / ".local/state/slack-own-messages-ledger-state.json"
OWN_MESSAGES_SEARCH_OVERLAP = timedelta(days=1)
# The activity feed keeps read items too; unread items older than this are not
# looked for.
ACTIVITY_LOOKBACK = timedelta(days=30)

# Signed-in workspace pages embed the web client's token. This one does nothing
# else, unlike /ssb/redirect, which also mints a desktop-app magic-login link
# on every load.
TOKEN_PAGE_PATH = "/customize/emoji"
API_TOKEN_RE = re.compile(r'"api_token":"(xoxc-[0-9A-Za-z-]+)"')
# Mentions of the user, of a user group they belong to, and of the user in a
# public channel they have not joined. All three carry item.message.
MENTION_ACTIVITY_TYPES = ("at_user", "at_user_group", "unjoined_channel_mention")
# Replies in threads the user follows (started, replied in or was mentioned in),
# one bundle per thread.
THREAD_ACTIVITY_TYPE = "thread_v2"
# The other kinds of Activity item that Slack's web client counts in its
# Activity badge for this account (checked against its experiment assignments
# on 10 Dec 2026), less @channel/@here and bot DMs, which are out of scope.
# Their item shapes are not all known, so each is notified only as what it is,
# linked to its message when the item names one.
ACTIVITY_ALERT_TYPES = {
    "internal_channel_invite": "added you to a channel",
    "quietly_added_to_channel": "added you to a channel",
    "external_channel_invite": "Slack Connect channel invitation",
    "external_dm_invite": "Slack Connect DM invitation",
    "shared_workspace_invite": "shared workspace invitation",
    "keyword": "message with one of your keywords",
    "channel": "new post in a channel you get every post from",
    "list_user_mentioned": "mentioned you in a list",
    "list_record_assigned": "assigned you a list item",
    "list_record_edited": "edited a list item you follow",
    "list_todo_notification": "list to-do",
    "saved_reminder": "reminder due",
    "prejoin_dm_welcome_party_alert": "welcome alert",
    "generic_system_alert": "system alert",
}
# Plain messages, shared files, thread replies also sent to the channel, and /me.
MESSAGE_SUBTYPES = frozenset({None, "file_share", "thread_broadcast", "me_message"})
SLACKBOT_USER_ID = "USLACKBOT"
TS_RE = re.compile(r"^\d+\.\d{6}$")
SLACK_ENTITY_RE = re.compile(r"<([^<>\n]+)>")
RATE_LIMIT_RETRIES = 3

SlackCall = Callable[[str, dict[str, str]], dict[str, Any]]


@dataclass(frozen=True)
class SlackUser:
    name: str
    is_bot: bool


@dataclass(frozen=True)
class ConversationCount:
    channel_id: str
    last_read: str
    latest: str
    is_im: bool


@dataclass(frozen=True)
class Conversation:
    name: str
    # Set only for one-to-one DMs.
    partner_id: str | None


@dataclass(frozen=True)
class MentionRef:
    channel_id: str
    ts: str
    thread_ts: str | None


@dataclass(frozen=True)
class UnreadThread:
    channel_id: str
    thread_ts: str
    min_unread_ts: str


@dataclass(frozen=True)
class ActivityAlert:
    key: str
    kind: str
    feed_ts: str
    # The link to the item's message, when the item names one.
    message_url: str | None


@dataclass(frozen=True)
class UnreadActivity:
    mentions: list[MentionRef]
    threads: list[UnreadThread]
    alerts: list[ActivityAlert]


@dataclass(frozen=True)
class SlackNotification:
    label: str
    url: str
    message: MessageLogEntry


def valid_ts(ts: Any) -> str:
    if not isinstance(ts, str) or not TS_RE.match(ts):
        raise RuntimeError(f"Invalid Slack timestamp: {ts!r}")
    return ts


def ts_value(ts: str) -> Decimal:
    return Decimal(valid_ts(ts))


def latest_ts(*timestamps: str | None) -> str:
    present = [ts for ts in timestamps if ts is not None]
    return max(present, key=ts_value)


def ts_to_ms(ts: str) -> int:
    return int(ts_value(ts) * 1000)


def ms_to_ts(timestamp_ms: int) -> str:
    return f"{timestamp_ms // 1000}.{timestamp_ms % 1000:03d}000"


def require_string(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise RuntimeError(f"Slack {field_name} is missing")
    return value


def message_url(domain: str, channel_id: str, ts: str, thread_ts: str | None) -> str:
    url = f"https://{domain}.slack.com/archives/{channel_id}/p{ts.replace('.', '')}"
    if thread_ts is not None and thread_ts != ts:
        url += f"?thread_ts={thread_ts}&cid={channel_id}"
    return url


def extract_api_token(page_html: str) -> str | None:
    tokens = set(API_TOKEN_RE.findall(page_html))
    if len(tokens) > 1:
        raise RuntimeError(f"Slack page embeds {len(tokens)} different API tokens")
    return next(iter(tokens), None)


class SlackSession:
    """Calls the Slack Web API as the user's signed-in web client."""

    def __init__(self, domain: str, token: str, d_cookie: str) -> None:
        self._base_url = f"https://{domain}.slack.com/api"
        self._token = token
        self._http = requests.Session()
        self._http.headers.update({"User-Agent": USER_AGENT, "Cookie": f"d={d_cookie}"})

    def call(self, method: str, params: dict[str, str]) -> dict[str, Any]:
        for attempt in range(RATE_LIMIT_RETRIES + 1):
            response = self._http.post(
                f"{self._base_url}/{method}",
                data={"token": self._token, **params},
                timeout=30,
            )
            if response.status_code != 429 or attempt == RATE_LIMIT_RETRIES:
                break
            retry_after = response.headers.get("Retry-After", "")
            if not retry_after.isdigit():
                raise RuntimeError(f"Slack {method} rate-limited without Retry-After")
            time.sleep(int(retry_after))

        if response.status_code >= 400:
            raise RuntimeError(f"Slack {method} returned HTTP {response.status_code}")
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Slack {method} returned invalid JSON") from exc
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            error = payload.get("error") if isinstance(payload, dict) else None
            raise RuntimeError(f"Slack {method} failed: {error or 'unknown error'}")
        return payload


def open_slack_session(domain: str, now: float) -> SlackSession:
    sign_in_url = f"https://{domain}.slack.com"
    cookies = load_brave_cookies(("slack.com",))
    d_cookie = cookies.values_by_name.get("d")
    if not d_cookie:
        raise RuntimeError(
            f"Brave has no Slack login cookie; sign in at {sign_in_url} in Brave"
        )
    warn_if_login_expires_soon("Slack", cookies, "d", sign_in_url, now)

    response = requests.get(
        f"{sign_in_url}{TOKEN_PAGE_PATH}",
        headers={"User-Agent": USER_AGENT, "Cookie": f"d={d_cookie}"},
        timeout=30,
    )
    if response.status_code >= 400:
        raise RuntimeError(
            f"{sign_in_url}{TOKEN_PAGE_PATH} returned HTTP {response.status_code}"
        )
    token = extract_api_token(response.text)
    if token is None:
        raise RuntimeError(
            f"Brave is not signed in to {sign_in_url}; sign in there in Brave"
        )
    return SlackSession(domain, token, d_cookie)


def next_cursor(payload: dict[str, Any]) -> str:
    metadata = payload.get("response_metadata") or {}
    return metadata.get("next_cursor") or ""


class SlackWorkspace:
    """Read-only views of one workspace, with per-run name caches."""

    def __init__(self, call: SlackCall, domain: str) -> None:
        self._call = call
        self.domain = domain
        self._self_user_id: str | None = None
        self._users: dict[str, SlackUser] = {}
        self._conversations: dict[str, Conversation] = {}

    def self_user_id(self) -> str:
        if self._self_user_id is None:
            payload = self._call("auth.test", {})
            expected_url = f"https://{self.domain}.slack.com/"
            if payload.get("url") != expected_url:
                raise RuntimeError(
                    f"Slack session belongs to {payload.get('url')}, not {expected_url}"
                )
            self._self_user_id = require_string(payload.get("user_id"), field_name="user id")
        return self._self_user_id

    def direct_conversation_counts(self) -> list[ConversationCount]:
        payload = self._call("client.counts", {})
        counts: list[ConversationCount] = []
        for key, is_im in (("ims", True), ("mpims", False)):
            entries = payload.get(key)
            if not isinstance(entries, list):
                raise RuntimeError(f"Slack client.counts is missing {key}")
            for entry in entries:
                counts.append(
                    ConversationCount(
                        channel_id=require_string(entry.get("id"), field_name="conversation id"),
                        last_read=valid_ts(entry.get("last_read")),
                        latest=valid_ts(entry.get("latest")),
                        is_im=is_im,
                    )
                )
        return counts

    def muted_channel_ids(self) -> set[str]:
        prefs = self._call("users.prefs.get", {})["prefs"]
        raw_notification_prefs = prefs.get("all_notifications_prefs")
        if not isinstance(raw_notification_prefs, str):
            raise RuntimeError("Slack prefs lack all_notifications_prefs; mute state unknown")
        channel_prefs = json.loads(raw_notification_prefs).get("channels", {})
        muted = {
            channel_id
            for channel_id, channel_pref in channel_prefs.items()
            if isinstance(channel_pref, dict) and channel_pref.get("muted") is True
        }
        legacy_muted = prefs.get("muted_channels") or ""
        muted.update(channel_id for channel_id in legacy_muted.split(",") if channel_id)
        return muted

    def _all_messages(self, method: str, params: dict[str, str]) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        cursor = ""
        while True:
            page_params = {**params, "limit": "200"}
            if cursor:
                page_params["cursor"] = cursor
            payload = self._call(method, page_params)
            messages.extend(payload["messages"])
            cursor = next_cursor(payload)
            if not payload.get("has_more") or not cursor:
                return sorted(messages, key=lambda message: ts_value(message["ts"]))

    def history_after(self, channel_id: str, oldest: str) -> list[dict[str, Any]]:
        params = {"channel": channel_id}
        # A never-opened DM's last_read is 0000000000.000000, which
        # conversations.history rejects as invalid_ts_oldest.
        if ts_value(oldest) > 0:
            params["oldest"] = oldest
        return self._all_messages("conversations.history", params)

    def unread_thread_messages(
        self, thread: UnreadThread
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """The thread's parent, which Slack returns whatever the window, and
        its unread replies."""
        messages = self._all_messages(
            "conversations.replies",
            {
                "channel": thread.channel_id,
                "ts": thread.thread_ts,
                "oldest": thread.min_unread_ts,
                "inclusive": "true",
            },
        )
        parent = next((message for message in messages if message["ts"] == thread.thread_ts), None)
        return parent, [message for message in messages if message["ts"] != thread.thread_ts]

    def message_with_parent(
        self, mention: MentionRef
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        if mention.thread_ts is not None and mention.thread_ts != mention.ts:
            payload = self._call(
                "conversations.replies",
                {
                    "channel": mention.channel_id,
                    "ts": mention.thread_ts,
                    "oldest": mention.ts,
                    "latest": mention.ts,
                    "inclusive": "true",
                    "limit": "1",
                },
            )
        else:
            payload = self._call(
                "conversations.history",
                {
                    "channel": mention.channel_id,
                    "oldest": mention.ts,
                    "latest": mention.ts,
                    "inclusive": "true",
                    "limit": "1",
                },
            )
        by_ts = {message["ts"]: message for message in payload["messages"]}
        parent = None
        if mention.thread_ts not in (None, mention.ts):
            parent = by_ts.get(mention.thread_ts)
        return by_ts.get(mention.ts), parent

    def activity_alert(self, item: dict[str, Any]) -> ActivityAlert:
        """Reads only what every Activity item carries, plus the message
        reference that message-based items and reminders on messages carry."""
        message = item["item"].get("message") or {}
        reminder = item["item"].get("saved_reminder_payload") or {}
        if reminder.get("item_type") == "message":
            message = {"channel": reminder.get("item_id"), "ts": reminder.get("message_timestamp")}
        url = None
        if message.get("channel") and message.get("ts"):
            url = message_url(self.domain, message["channel"], valid_ts(message["ts"]), message.get("thread_ts"))
        return ActivityAlert(
            key=require_string(item.get("key"), field_name="activity item key"),
            kind=item["item"]["type"],
            feed_ts=valid_ts(item.get("feed_ts")),
            message_url=url,
        )

    def unread_activity(self, since_ts: str) -> UnreadActivity:
        mentions: list[MentionRef] = []
        threads: list[UnreadThread] = []
        alerts: list[ActivityAlert] = []
        cursor = ""
        while True:
            params = {
                "types": ",".join((*MENTION_ACTIVITY_TYPES, THREAD_ACTIVITY_TYPE, *ACTIVITY_ALERT_TYPES)),
                "mode": "chrono_reads_and_unreads",
                "limit": "50",
            }
            if cursor:
                params["cursor"] = cursor
            payload = self._call("activity.feed", params)
            items = payload["items"]
            for item in items:
                inner = item["item"]
                if item.get("is_unread") is not True:
                    continue
                if inner["type"] in MENTION_ACTIVITY_TYPES:
                    message = inner["message"]
                    mentions.append(
                        MentionRef(
                            channel_id=require_string(message.get("channel"), field_name="mention channel"),
                            ts=valid_ts(message.get("ts")),
                            thread_ts=message.get("thread_ts"),
                        )
                    )
                elif inner["type"] == THREAD_ACTIVITY_TYPE:
                    entry = inner["bundle_info"]["payload"]["thread_entry"]
                    threads.append(
                        UnreadThread(
                            channel_id=require_string(entry.get("channel_id"), field_name="thread channel"),
                            thread_ts=valid_ts(entry.get("thread_ts")),
                            min_unread_ts=valid_ts(entry.get("min_unread_ts")),
                        )
                    )
                elif inner["type"] in ACTIVITY_ALERT_TYPES:
                    alerts.append(self.activity_alert(item))
            cursor = next_cursor(payload)
            if not cursor or not items or ts_value(items[-1]["feed_ts"]) < ts_value(since_ts):
                return UnreadActivity(sorted(mentions, key=lambda mention: ts_value(mention.ts)), threads, alerts)

    def user(self, user_id: str) -> SlackUser:
        if user_id not in self._users:
            payload = self._call("users.info", {"user": user_id})["user"]
            profile = payload.get("profile") or {}
            name = next(
                (
                    candidate.strip()
                    for candidate in (
                        profile.get("display_name"),
                        profile.get("real_name"),
                        payload.get("real_name"),
                        payload.get("name"),
                    )
                    if isinstance(candidate, str) and candidate.strip()
                ),
                None,
            )
            if name is None:
                raise RuntimeError(f"Slack user {user_id} has no name")
            self._users[user_id] = SlackUser(
                name=name,
                is_bot=payload.get("is_bot") is True or user_id == SLACKBOT_USER_ID,
            )
        return self._users[user_id]

    def conversation(self, channel_id: str) -> Conversation:
        """Names a DM after its partner, a group DM after its other members,
        and a channel after itself."""
        if channel_id not in self._conversations:
            payload = self._call("conversations.info", {"channel": channel_id})["channel"]
            if payload.get("is_im") is True:
                partner_id = require_string(payload.get("user"), field_name=f"DM partner of {channel_id}")
                conversation = Conversation(self.user(partner_id).name, partner_id)
            elif payload.get("is_mpim") is True:
                self_user_id = self.self_user_id()
                names = sorted(
                    self.user(member_id).name
                    for member_id in self.member_ids(channel_id)
                    if member_id != self_user_id
                )
                conversation = Conversation(", ".join(names), None)
            else:
                conversation = Conversation(
                    require_string(payload.get("name"), field_name=f"name of {channel_id}"), None
                )
            self._conversations[channel_id] = conversation
        return self._conversations[channel_id]

    def own_messages_since(self, since_ts: str) -> list[dict[str, Any]]:
        """The user's own messages anywhere in the workspace, thread replies
        included, oldest first, as search matches."""
        # Slack's after: takes a whole day in the user's time zone and excludes
        # it, so the search starts a day early and the matches are cut here.
        after_day = (
            datetime.fromtimestamp(float(since_ts), tz=timezone.utc) - timedelta(days=1)
        ).date()
        query = f"from:<@{self.self_user_id()}> after:{after_day.isoformat()}"
        matches: list[dict[str, Any]] = []
        page = 1
        while True:
            payload = self._call(
                "search.messages",
                {
                    "query": query,
                    "sort": "timestamp",
                    "sort_dir": "desc",
                    "count": "100",
                    "page": str(page),
                },
            )
            results = payload["messages"]
            batch = results["matches"]
            matches.extend(
                match for match in batch if ts_value(match["ts"]) >= ts_value(since_ts)
            )
            if (
                not batch
                or page >= results["paging"]["pages"]
                or ts_value(batch[-1]["ts"]) < ts_value(since_ts)
            ):
                return sorted(matches, key=lambda match: ts_value(match["ts"]))
            page += 1

    def member_ids(self, channel_id: str) -> list[str]:
        members: list[str] = []
        cursor = ""
        while True:
            params = {"channel": channel_id, "limit": "200"}
            if cursor:
                params["cursor"] = cursor
            payload = self._call("conversations.members", params)
            members.extend(payload["members"])
            cursor = next_cursor(payload)
            if not cursor:
                return members


def render_slack_text(text: str | None, workspace: SlackWorkspace) -> str | None:
    """Turns Slack's message markup into the text people see."""
    if not text:
        return None

    def replace(match: re.Match[str]) -> str:
        target, _, label = match.group(1).partition("|")
        if target.startswith("@"):
            return f"@{label or workspace.user(target[1:]).name}"
        if target.startswith("#"):
            return f"#{label or workspace.conversation(target[1:]).name}"
        if target.startswith("!subteam^"):
            return label or "@group"
        if target.startswith("!date^"):
            return label
        if target.startswith("!"):
            return f"@{target[1:]}"
        if target.startswith("mailto:"):
            return label or target.removeprefix("mailto:")
        # Slack labels bare links with the URL minus its scheme.
        if label and label not in (target, re.sub(r"^https?://", "", target)):
            return f"{label} ({target})"
        return target

    return html.unescape(SLACK_ENTITY_RE.sub(replace, text))


def message_text(message: dict[str, Any], workspace: SlackWorkspace) -> str | None:
    parts: list[str] = []
    text = render_slack_text(message.get("text"), workspace)
    if text:
        parts.append(text)
    for shared_file in message.get("files") or []:
        name = shared_file.get("title") or shared_file.get("name") or "file"
        link = shared_file.get("permalink")
        parts.append(f"[file] {name} {link}" if link else f"[file] {name}")
    return "\n".join(parts) or None


def sender_name(message: dict[str, Any], workspace: SlackWorkspace) -> str:
    user_id = message.get("user")
    if isinstance(user_id, str) and user_id:
        return workspace.user(user_id).name
    bot_name = (message.get("bot_profile") or {}).get("name") or message.get("username")
    return require_string(bot_name, field_name=f"sender of message {message.get('ts')}")


def is_person_message(message: dict[str, Any]) -> bool:
    return message.get("subtype") in MESSAGE_SUBTYPES


def is_human_message(message: dict[str, Any], workspace: SlackWorkspace) -> bool:
    """A person's message, not the user's own, an app's or Slackbot's."""
    sender_id = message.get("user")
    return (
        is_person_message(message)
        and isinstance(sender_id, str)
        and sender_id != workspace.self_user_id()
        and not workspace.user(sender_id).is_bot
    )


def build_notification(
    workspace: SlackWorkspace,
    *,
    kind: str,
    channel_id: str,
    conversation: str,
    message: dict[str, Any],
    parent: dict[str, Any] | None,
    label_conversation: str | None,
) -> SlackNotification:
    ts = message["ts"]
    thread_ts = message.get("thread_ts")
    sender = sender_name(message, workspace)
    text = message_text(message, workspace)
    label = format_notification_label(
        sender_name=sender,
        raw_text=text,
        conversation_name=label_conversation,
        is_group_mention=kind == "mention",
    )
    url = message_url(workspace.domain, channel_id, ts, thread_ts)
    reply = None
    if parent is not None:
        reply = ReplyContext(
            sender_name=sender_name(parent, workspace),
            raw_text=message_text(parent, workspace),
            timestamp_ms=ts_to_ms(parent["ts"]),
            message_id=parent["ts"],
            url=message_url(workspace.domain, channel_id, parent["ts"], None),
        )
    return SlackNotification(
        label=label,
        url=url,
        message=MessageLogEntry(
            source="slack",
            kind=kind,
            label=label,
            url=url,
            conversation_id=channel_id,
            conversation_name=conversation,
            sender_name=sender,
            message_id=ts,
            timestamp_ms=ts_to_ms(ts),
            raw_text=text,
            reply=reply,
        ),
    )


def collect_direct_messages(
    workspace: SlackWorkspace,
    counts: list[ConversationCount],
    state: dict[str, dict[str, str]],
    ledger_state: dict[str, str],
    ledger_since_ts: str,
) -> tuple[list[SlackNotification], list[dict[str, Any]]]:
    self_user_id = workspace.self_user_id()
    muted = workspace.muted_channel_ids()
    notifications: list[SlackNotification] = []
    ledger_records: list[dict[str, Any]] = []

    for count in counts:
        notify_after = latest_ts(count.last_read, state["dm"].get(count.channel_id))
        fetch_after = notify_after
        ledger_after = None
        if count.is_im:
            ledger_after = ledger_state.get(count.channel_id, ledger_since_ts)
            fetch_after = min(notify_after, ledger_after, key=ts_value)
        # Idle conversations cost no further request.
        if ts_value(count.latest) <= ts_value(fetch_after):
            continue

        if not count.is_im and count.channel_id in muted:
            continue
        conversation = workspace.conversation(count.channel_id)
        if conversation.partner_id is not None and workspace.user(conversation.partner_id).is_bot:
            continue

        for message in workspace.history_after(count.channel_id, fetch_after):
            ts = message["ts"]
            if ts_value(ts) > ts_value(notify_after):
                state["dm"][count.channel_id] = latest_ts(ts, state["dm"].get(count.channel_id))
            if ledger_after is not None and ts_value(ts) > ts_value(ledger_after):
                ledger_state[count.channel_id] = latest_ts(ts, ledger_state.get(count.channel_id))
                if is_person_message(message):
                    from_me = message.get("user") == self_user_id
                    thread_ts = message.get("thread_ts")
                    ledger_records.append(
                        dm_ledger.ledger_record(
                            conversation_id=count.channel_id,
                            conversation_name=conversation.name,
                            message_id=ts,
                            timestamp_ms=ts_to_ms(ts),
                            from_me=from_me,
                            sender_name="me" if from_me else sender_name(message, workspace),
                            text=message_text(message, workspace),
                            reply_to_message_id=thread_ts if thread_ts not in (None, ts) else None,
                        )
                    )
            if (
                ts_value(ts) <= ts_value(notify_after)
                or message.get("user") == self_user_id
                or not is_person_message(message)
            ):
                continue
            notifications.append(
                build_notification(
                    workspace,
                    kind="dm" if count.is_im else "group",
                    channel_id=count.channel_id,
                    conversation=conversation.name,
                    message=message,
                    parent=None,
                    label_conversation=None if count.is_im else conversation.name,
                )
            )
    return notifications, ledger_records


def collect_mentions(
    workspace: SlackWorkspace,
    mentions: list[MentionRef],
    direct_channel_ids: set[str],
    state: dict[str, dict[str, str]],
) -> list[SlackNotification]:
    notifications: list[SlackNotification] = []
    for mention in mentions:
        # Direct conversations already notify every unread message, through
        # their history or, for thread replies, through the thread collector.
        if mention.channel_id in direct_channel_ids:
            continue
        cursor = state["mention"].get(mention.channel_id)
        if cursor is not None and ts_value(mention.ts) <= ts_value(cursor):
            continue
        message, parent = workspace.message_with_parent(mention)
        state["mention"][mention.channel_id] = latest_ts(mention.ts, cursor)
        if message is None:
            logger.warning(
                f"Unread Slack mention {mention.ts} in {mention.channel_id} no longer exists"
            )
            continue
        channel = workspace.conversation(mention.channel_id).name
        notifications.append(
            build_notification(
                workspace,
                kind="mention",
                channel_id=mention.channel_id,
                conversation=channel,
                message=message,
                parent=parent,
                label_conversation=channel,
            )
        )
    return notifications


def collect_thread_replies(
    workspace: SlackWorkspace,
    threads: list[UnreadThread],
    state: dict[str, dict[str, str]],
) -> list[SlackNotification]:
    """Unread replies from people in threads the user follows, in channels and
    DMs alike. state["thread"] keeps, per unread thread, the newest reply
    handled, so an unread reply is notified once; a thread drops out once read,
    because its next unread reply is newer than any handled one."""
    notifications: list[SlackNotification] = []
    handled_through: dict[str, str] = {}
    for thread in threads:
        key = f"{thread.channel_id}/{thread.thread_ts}"
        cursor = state["thread"].get(key)
        parent, replies = workspace.unread_thread_messages(thread)
        conversation = workspace.conversation(thread.channel_id)
        for reply in replies:
            ts = reply["ts"]
            if cursor is not None and ts_value(ts) <= ts_value(cursor):
                continue
            if not is_human_message(reply, workspace):
                continue
            notifications.append(
                build_notification(
                    workspace,
                    kind="thread reply",
                    channel_id=thread.channel_id,
                    conversation=conversation.name,
                    message=reply,
                    parent=parent,
                    label_conversation=None if conversation.partner_id is not None else conversation.name,
                )
            )
        if cursor is not None or replies:
            handled_through[key] = latest_ts(cursor, *(reply["ts"] for reply in replies))
    state["thread"] = handled_through
    return notifications


def collect_activity_alerts(
    workspace: SlackWorkspace,
    alerts: list[ActivityAlert],
    state: dict[str, dict[str, str]],
) -> list[SlackNotification]:
    """The other unread Activity items, each notified once per change.
    state["activity"] keeps the feed_ts handled per unread item."""
    notifications: list[SlackNotification] = []
    for alert in alerts:
        cursor = state["activity"].get(alert.key)
        if cursor is not None and ts_value(alert.feed_ts) <= ts_value(cursor):
            continue
        description = ACTIVITY_ALERT_TYPES[alert.kind]
        label = format_notification_label(sender_name="Slack", raw_text=description)
        url = alert.message_url or f"https://{workspace.domain}.slack.com/"
        notifications.append(
            SlackNotification(
                label=label,
                url=url,
                message=MessageLogEntry(
                    source="slack",
                    kind=alert.kind,
                    label=label,
                    url=url,
                    conversation_id=alert.key,
                    conversation_name="Activity",
                    sender_name="Slack",
                    message_id=alert.feed_ts,
                    timestamp_ms=ts_to_ms(alert.feed_ts),
                    raw_text=description,
                ),
            )
        )
    state["activity"] = {alert.key: alert.feed_ts for alert in alerts}
    return notifications


def thread_ts_from_permalink(permalink: str) -> str | None:
    thread_ts = parse_qs(urlparse(permalink).query).get("thread_ts")
    return valid_ts(thread_ts[0]) if thread_ts else None


def collect_own_group_messages(
    workspace: SlackWorkspace, own_state: dict[str, Any], now: datetime
) -> list[dict[str, Any]]:
    """Ledger records of the user's own messages outside one-to-one DMs: in
    channels and group DMs, thread replies included. Updates own_state."""
    searched_through = own_state.get("searched_through_ts")
    window_start = (
        ms_to_ts(int((now - DM_LEDGER_INITIAL_LOOKBACK).timestamp() * 1000))
        if searched_through is None
        # Search indexing can lag, so each run looks back over the last one.
        else ms_to_ts(ts_to_ms(searched_through) - int(OWN_MESSAGES_SEARCH_OVERLAP.total_seconds() * 1000))
    )
    recorded = set(own_state.get("recorded", []))
    self_user_id = workspace.self_user_id()
    records: list[dict[str, Any]] = []
    for match in workspace.own_messages_since(window_start):
        channel = match.get("channel") or {}
        # One-to-one DMs are recorded on both sides from their history.
        if channel.get("is_im") is True or match.get("user") != self_user_id:
            continue
        channel_id = require_string(channel.get("id"), field_name="search match channel")
        ts = valid_ts(match.get("ts"))
        key = f"{channel_id}/{ts}"
        if key in recorded:
            continue
        recorded.add(key)
        thread_ts = thread_ts_from_permalink(match.get("permalink") or "")
        records.append(
            dm_ledger.ledger_record(
                conversation_type="group",
                conversation_id=channel_id,
                conversation_name=workspace.conversation(channel_id).name,
                message_id=ts,
                timestamp_ms=ts_to_ms(ts),
                from_me=True,
                sender_name="me",
                text=message_text(match, workspace),
                reply_to_message_id=thread_ts if thread_ts not in (None, ts) else None,
            )
        )
    searched_through_ts = ms_to_ts(int(now.timestamp() * 1000))
    keep_after = ts_to_ms(searched_through_ts) - int(OWN_MESSAGES_SEARCH_OVERLAP.total_seconds() * 1000)
    own_state["searched_through_ts"] = searched_through_ts
    # Only keys the next run's overlap can return again are worth keeping.
    own_state["recorded"] = sorted(
        key for key in recorded if ts_to_ms(key.partition("/")[2]) >= keep_after
    )
    return records


def collect(
    workspace: SlackWorkspace,
    state: dict[str, dict[str, str]],
    ledger_state: dict[str, str],
    now: datetime,
) -> tuple[list[SlackNotification], list[dict[str, Any]]]:
    counts = workspace.direct_conversation_counts()
    dm_notifications, ledger_records = collect_direct_messages(
        workspace,
        counts,
        state,
        ledger_state,
        ms_to_ts(int((now - DM_LEDGER_INITIAL_LOOKBACK).timestamp() * 1000)),
    )
    activity = workspace.unread_activity(
        ms_to_ts(int((now - ACTIVITY_LOOKBACK).timestamp() * 1000))
    )
    mention_notifications = collect_mentions(
        workspace, activity.mentions, {count.channel_id for count in counts}, state
    )
    thread_notifications = collect_thread_replies(workspace, activity.threads, state)
    alert_notifications = collect_activity_alerts(workspace, activity.alerts, state)
    # A mention in a thread reply, or a DM thread reply also sent to the
    # conversation, reaches more than one collector; the first one keeps it.
    unique_notifications: dict[tuple[str, str], SlackNotification] = {}
    for notification in dm_notifications + mention_notifications + thread_notifications + alert_notifications:
        message_key = (notification.message.conversation_id, notification.message.message_id)
        unique_notifications.setdefault(message_key, notification)
    notifications = sorted(
        unique_notifications.values(),
        key=lambda notification: ts_value(notification.message.message_id),
    )
    return notifications, ledger_records


def load_ts_map(path: Path, value: Any, *, label: str) -> dict[str, str]:
    if not isinstance(value, dict):
        raise RuntimeError(f"Invalid {label} in {path}")
    for channel_id, ts in value.items():
        if not isinstance(channel_id, str):
            raise RuntimeError(f"Invalid {label} channel in {path}")
        valid_ts(ts)
    return dict(value)


def load_state(path: Path) -> dict[str, dict[str, str]]:
    if not path.exists():
        return {kind: {} for kind in STATE_KINDS}
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise RuntimeError(f"State file must contain an object: {path}")
    return {
        kind: load_ts_map(path, payload.get(kind, {}), label=f"{kind} state")
        for kind in STATE_KINDS
    }


def load_ledger_state(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    return load_ts_map(path, json.loads(path.read_text(encoding="utf-8")), label="ledger state")


def load_own_messages_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("recorded"), list)
        or not all(isinstance(key, str) and "/" in key for key in payload["recorded"])
    ):
        raise RuntimeError(f"Invalid own-messages ledger state: {path}")
    valid_ts(payload.get("searched_through_ts"))
    return payload


def save_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def run() -> int:
    configure_logger(LOG_PATH)
    domain = os.environ.get(SLACK_WORKSPACE_DOMAIN_ENV, "").strip()
    if not domain:
        raise RuntimeError(f"{SLACK_WORKSPACE_DOMAIN_ENV} is not set in .env")

    now = datetime.now(tz=timezone.utc)
    session = open_slack_session(domain, now.timestamp())
    workspace = SlackWorkspace(session.call, domain)
    state = load_state(STATE_PATH)
    ledger_state = load_ledger_state(DM_LEDGER_STATE_PATH)
    own_messages_state = load_own_messages_state(OWN_MESSAGES_STATE_PATH)
    notifications, ledger_records = collect(workspace, state, ledger_state, now)
    ledger_records += collect_own_group_messages(workspace, own_messages_state, now)

    if notifications:
        for notification in notifications:
            logger.info(f"Added: {notification.label}")
            send_persistent_desktop_notification(
                app_name="Slack",
                summary=notification.label,
                category="slack",
                on_click_url=notification.url,
            )
        save_message_notifications(
            NOTES_FILE,
            NOTES_FILE.parent,
            [notification.message for notification in notifications],
        )
    else:
        logger.info("No new Slack DMs, mentions, thread replies or other Activity items")
        deleted_message_notes = delete_unlinked_message_notes(NOTES_FILE.parent)
        if deleted_message_notes:
            logger.info(f"Deleted {len(deleted_message_notes)} unlinked message notes")
    save_json(STATE_PATH, state)
    # Appending first means a crash before the state write only repeats records.
    dm_ledger.append_records("slack", ledger_records)
    save_json(DM_LEDGER_STATE_PATH, ledger_state)
    save_json(OWN_MESSAGES_STATE_PATH, own_messages_state)
    logger.info("Processed Slack notifications")
    return 0


def main() -> int:
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
