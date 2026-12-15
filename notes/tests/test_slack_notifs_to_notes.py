import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import dm_ledger
import slack_notifs_to_notes as slack


DOMAIN = "example"
SELF_ID = "U00000SELF"
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
NOW_SECONDS = int(NOW.timestamp())


def ts(seconds_before_now: int, micro: int = 0) -> str:
    return f"{NOW_SECONDS - seconds_before_now}.{micro:06d}"


class FakeSlack:
    """Answers the read-only Web API methods the importer calls."""

    def __init__(self) -> None:
        self.users: dict[str, dict[str, Any]] = {
            SELF_ID: {"name": "me", "profile": {"display_name": "Me"}},
            "U0000ALICE": {"name": "alice", "profile": {"display_name": "Alice"}},
            "U00000BOB0": {"name": "bob", "profile": {"display_name": "", "real_name": "Bob B"}},
            "U000000BOT": {"name": "ci", "is_bot": True, "profile": {"display_name": "CI"}},
        }
        self.channels = {"C000000GEN": "general"}
        self.ims: list[dict[str, str]] = []
        self.mpims: list[dict[str, str]] = []
        self.im_partners: dict[str, str] = {}
        self.members: dict[str, list[str]] = {}
        self.history: dict[str, list[dict[str, Any]]] = {}
        self.threads: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.activity: list[dict[str, Any]] = []
        self.muted: dict[str, Any] = {}
        self.search_matches: list[dict[str, Any]] = []
        self.calls: list[tuple[str, dict[str, str]]] = []

    def add_conversation(
        self,
        channel_id: str,
        messages: list[dict[str, Any]],
        *,
        last_read: str,
        partner: str | None = None,
        members: list[str] | None = None,
    ) -> None:
        self.history[channel_id] = messages
        latest = max((message["ts"] for message in messages), key=Decimal, default="0000000000.000000")
        entry = {"id": channel_id, "last_read": last_read, "latest": latest}
        if partner is not None:
            self.ims.append(entry)
            self.im_partners[channel_id] = partner
        else:
            self.mpims.append(entry)
            self.members[channel_id] = members or []

    def __call__(self, method: str, params: dict[str, str]) -> dict[str, Any]:
        self.calls.append((method, params))
        if method == "auth.test":
            return {"ok": True, "url": f"https://{DOMAIN}.slack.com/", "user_id": SELF_ID}
        if method == "client.counts":
            return {"ok": True, "ims": self.ims, "mpims": self.mpims}
        if method == "users.prefs.get":
            return {
                "ok": True,
                "prefs": {"all_notifications_prefs": json.dumps({"channels": self.muted, "global": {}})},
            }
        if method == "users.info":
            return {"ok": True, "user": {"id": params["user"], **self.users[params["user"]]}}
        if method == "conversations.info":
            channel_id = params["channel"]
            if channel_id in self.im_partners:
                return {"ok": True, "channel": {"id": channel_id, "is_im": True, "user": self.im_partners[channel_id]}}
            if channel_id in self.members:
                return {"ok": True, "channel": {"id": channel_id, "is_mpim": True, "name": f"mpdm-{channel_id}"}}
            return {"ok": True, "channel": {"id": channel_id, "is_channel": True, "name": self.channels[channel_id]}}
        if method == "conversations.members":
            return {"ok": True, "members": self.members[params["channel"]]}
        if method == "conversations.history":
            return {"ok": True, "messages": self._window(self.history[params["channel"]], params), "has_more": False}
        if method == "conversations.replies":
            thread = self.threads[(params["channel"], params["ts"])]
            parent = [message for message in thread if message["ts"] == params["ts"]]
            replies = [message for message in self._window(thread, params) if message["ts"] != params["ts"]]
            return {"ok": True, "messages": parent + replies, "has_more": False}
        if method == "activity.feed":
            return {"ok": True, "items": self.activity}
        if method == "search.messages":
            assert params["query"].startswith(f"from:<@{SELF_ID}> after:")
            matches = sorted(self.search_matches, key=lambda match: Decimal(match["ts"]), reverse=True)
            return {"ok": True, "messages": {"matches": matches, "paging": {"pages": 1}}}
        raise AssertionError(f"Unexpected Slack method {method}")

    @staticmethod
    def _window(messages: list[dict[str, Any]], params: dict[str, str]) -> list[dict[str, Any]]:
        if "oldest" in params and Decimal(params["oldest"]) == 0:
            raise RuntimeError("Slack conversations.history failed: invalid_ts_oldest")
        inclusive = params.get("inclusive") == "true"
        oldest = Decimal(params.get("oldest", "0"))
        latest = Decimal(params["latest"]) if "latest" in params else None
        selected = [
            message
            for message in messages
            if (Decimal(message["ts"]) >= oldest if inclusive else Decimal(message["ts"]) > oldest)
            and (latest is None or Decimal(message["ts"]) <= latest)
        ]
        return sorted(selected, key=lambda message: Decimal(message["ts"]), reverse=True)

    def methods(self) -> list[str]:
        return [method for method, _ in self.calls]


def message(user: str, at: str, text: str, **extra: Any) -> dict[str, Any]:
    return {"type": "message", "user": user, "ts": at, "text": text, **extra}


def mention_item(
    channel: str, at: str, *, thread_ts: str | None = None, unread: bool = True, kind: str = "at_user"
) -> dict[str, Any]:
    inner_message = {"channel": channel, "ts": at, "author_user_id": "U0000ALICE"}
    if thread_ts is not None:
        inner_message["thread_ts"] = thread_ts
    return {"is_unread": unread, "feed_ts": at, "item": {"type": kind, "message": inner_message}}


def thread_item(channel: str, thread_ts: str, replies: list[dict[str, Any]], *, unread_from: str | None) -> dict[str, Any]:
    """A thread_v2 bundle as activity.feed returns it for a followed thread."""
    entry = {
        "channel_id": channel,
        "latest_ts": replies[-1]["ts"],
        "thread_ts": thread_ts,
        "unread_msg_count": sum(Decimal(reply["ts"]) >= Decimal(unread_from) for reply in replies) if unread_from else 0,
    }
    if unread_from is not None:
        entry["min_unread_ts"] = unread_from
    return {
        "is_unread": unread_from is not None,
        "feed_ts": replies[-1]["ts"],
        "key": f"thread_v2-{channel}-{thread_ts}",
        "item": {"type": "thread_v2", "bundle_info": {"payload": {"thread_entry": entry}}},
        "is_archived": False,
        "is_bot": False,
    }


def collect(fake: FakeSlack, state=None, ledger_state=None):
    state = state if state is not None else {kind: {} for kind in slack.STATE_KINDS}
    ledger_state = ledger_state if ledger_state is not None else {}
    workspace = slack.SlackWorkspace(fake, DOMAIN)
    notifications, records = slack.collect(workspace, state, ledger_state, NOW)
    return notifications, records, state, ledger_state


def test_extract_api_token() -> None:
    page = '{"api_token":"xoxc-1-2-abc"} {"api_token":"xoxc-1-2-abc"}'
    assert slack.extract_api_token(page) == "xoxc-1-2-abc"
    assert slack.extract_api_token("<html>signed out</html>") is None
    with pytest.raises(RuntimeError):
        slack.extract_api_token('"api_token":"xoxc-1" "api_token":"xoxc-2"')


def test_render_slack_text_shows_what_people_see() -> None:
    workspace = slack.SlackWorkspace(FakeSlack(), DOMAIN)
    text = (
        "<@U0000ALICE> see <#C000000GEN|general> and <#C000000GEN>, "
        "<!subteam^S1|@devs> <!here> <https://x.org|docs> <https://y.org> "
        "<https://z.org/a|z.org/a> <mailto:a@b.c|a@b.c> 1 &lt; 2 &amp;&amp; 3 &gt; 2"
    )
    assert slack.render_slack_text(text, workspace) == (
        "@Alice see #general and #general, @devs @here docs (https://x.org) "
        "https://y.org https://z.org/a a@b.c 1 < 2 && 3 > 2"
    )


def test_message_url_links_thread_replies_into_their_thread() -> None:
    assert slack.message_url(DOMAIN, "C1", "1700000000.000100", None) == (
        "https://example.slack.com/archives/C1/p1700000000000100"
    )
    assert slack.message_url(DOMAIN, "C1", "1700000000.000200", "1700000000.000100") == (
        "https://example.slack.com/archives/C1/p1700000000000200"
        "?thread_ts=1700000000.000100&cid=C1"
    )


def test_unread_dm_messages_from_others_are_notified_once() -> None:
    fake = FakeSlack()
    fake.add_conversation(
        "D0000ALICE",
        [
            message("U0000ALICE", ts(600), "already read"),
            message(SELF_ID, ts(300), "my reply"),
            message("U0000ALICE", ts(200), "are you free?"),
            message("U0000ALICE", ts(100), "", subtype="channel_join"),
        ],
        last_read=ts(600),
        partner="U0000ALICE",
    )

    notifications, _, state, ledger_state = collect(fake)

    assert [notification.label for notification in notifications] == ["Alice: are you free?"]
    entry = notifications[0].message
    assert (entry.source, entry.kind, entry.conversation_name) == ("slack", "dm", "Alice")
    assert entry.url == f"https://example.slack.com/archives/D0000ALICE/p{ts(200).replace('.', '')}"
    assert state["dm"]["D0000ALICE"] == ts(100)

    # Slack still says the messages are unread, but the cursor keeps a removed
    # inbox line from coming back.
    again, _, _, _ = collect(fake, state, ledger_state)
    assert again == []


def test_first_dm_in_a_never_opened_conversation_is_notified() -> None:
    fake = FakeSlack()
    fake.add_conversation(
        "D0000ALICE",
        [message("U0000ALICE", ts(100), "hello, first time writing")],
        last_read="0000000000.000000",
        partner="U0000ALICE",
    )

    notifications, records, _, _ = collect(fake)

    assert [notification.label for notification in notifications] == ["Alice: hello, first time writing"]
    assert [record["text"] for record in records] == ["hello, first time writing"]


def test_bot_dms_and_muted_group_dms_are_skipped() -> None:
    fake = FakeSlack()
    fake.add_conversation(
        "D00000BOT0", [message("U000000BOT", ts(100), "build failed")], last_read=ts(900), partner="U000000BOT"
    )
    fake.add_conversation(
        "G00000MUTE",
        [message("U0000ALICE", ts(100), "lunch?")],
        last_read=ts(900),
        members=[SELF_ID, "U0000ALICE", "U00000BOB0"],
    )
    fake.muted = {"G00000MUTE": {"muted": True}}

    notifications, records, _, _ = collect(fake)

    assert notifications == []
    assert records == []
    assert "conversations.history" not in fake.methods()


def test_unmuted_group_dm_is_named_after_its_other_members() -> None:
    fake = FakeSlack()
    fake.add_conversation(
        "G000000GRP",
        [message("U00000BOB0", ts(100), "plan?")],
        last_read=ts(900),
        members=[SELF_ID, "U0000ALICE", "U00000BOB0"],
    )

    notifications, records, _, _ = collect(fake)

    assert [notification.label for notification in notifications] == ["Alice, Bob B | Bob B: plan?"]
    assert notifications[0].message.kind == "group"
    assert records == []


def test_unread_mentions_include_thread_parent_and_skip_direct_and_read_ones() -> None:
    fake = FakeSlack()
    fake.add_conversation("D0000ALICE", [], last_read="0000000000.000000", partner="U0000ALICE")
    parent = message("U00000BOB0", ts(5000), "proposal draft")
    reply = message("U0000ALICE", ts(400), "<@U00000SELF> thoughts?", thread_ts=parent["ts"])
    fake.threads[("C000000GEN", parent["ts"])] = [parent, reply]
    fake.history["C000000GEN"] = [message("U0000ALICE", ts(3000), "<@U00000SELF> old")]
    # A mention in a public channel the user has not joined.
    fake.channels["C0000OTHER"] = "random"
    fake.history["C0000OTHER"] = [message("U00000BOB0", ts(300), "<@U00000SELF> can you join?")]
    fake.activity = [
        mention_item("C000000GEN", reply["ts"], thread_ts=parent["ts"]),
        mention_item("C0000OTHER", ts(300), kind="unjoined_channel_mention"),
        mention_item("C000000GEN", ts(3000), unread=False),
        mention_item("D0000ALICE", ts(200)),
    ]

    notifications, _, state, ledger_state = collect(fake)

    assert [notification.label for notification in notifications] == [
        "general | Alice: @@Me thoughts?",
        "random | Bob B: @@Me can you join?",
    ]
    entry = notifications[0].message
    assert (entry.kind, entry.conversation_id, entry.conversation_name) == ("mention", "C000000GEN", "general")
    assert entry.reply.sender_name == "Bob B"
    assert entry.reply.raw_text == "proposal draft"
    assert "thread_ts=" in entry.url
    assert state["mention"] == {"C000000GEN": reply["ts"], "C0000OTHER": ts(300)}

    again, _, _, _ = collect(fake, state, ledger_state)
    assert again == []


def test_followed_thread_replies_from_people_are_notified_once() -> None:
    fake = FakeSlack()
    parent = message(SELF_ID, ts(9000), "draft of the spec")
    replies = [
        message("U0000ALICE", ts(900), "read earlier", thread_ts=parent["ts"]),
        message("U0000ALICE", ts(400), "any update?", thread_ts=parent["ts"]),
        message(SELF_ID, ts(300), "on it", thread_ts=parent["ts"]),
        message("U000000BOT", ts(250), "deployed", thread_ts=parent["ts"], bot_id="B0000000CI"),
        message("U00000BOB0", ts(200), "<@U00000SELF> please check", thread_ts=parent["ts"]),
    ]
    fake.threads[("C000000GEN", parent["ts"])] = [parent, *replies]
    fake.activity = [
        thread_item("C000000GEN", parent["ts"], replies, unread_from=ts(400)),
        mention_item("C000000GEN", ts(200), thread_ts=parent["ts"]),
    ]

    notifications, _, state, ledger_state = collect(fake)

    # The reply that mentions the user arrives once, as a mention.
    assert [(notification.message.kind, notification.label) for notification in notifications] == [
        ("thread reply", "general | Alice: any update?"),
        ("mention", "general | Bob B: @@Me please check"),
    ]
    entry = notifications[0].message
    assert (entry.reply.sender_name, entry.reply.raw_text) == ("Me", "draft of the spec")
    assert entry.url.endswith(f"?thread_ts={parent['ts']}&cid=C000000GEN")
    thread_key = f"C000000GEN/{parent['ts']}"
    assert state["thread"] == {thread_key: ts(200)}

    # Still unread in Slack, but already notified.
    again, _, state, ledger_state = collect(fake, state, ledger_state)
    assert again == []

    # Once the user reads the thread, its cursor is dropped.
    fake.activity = [thread_item("C000000GEN", parent["ts"], replies, unread_from=None)]
    _, _, state, _ = collect(fake, state, ledger_state)
    assert state["thread"] == {}


def test_dm_thread_replies_are_labelled_like_dms_and_not_doubled() -> None:
    fake = FakeSlack()
    parent = message("U0000ALICE", ts(5000), "draft attached")
    reply = message("U0000ALICE", ts(300), "first comment", thread_ts=parent["ts"])
    broadcast = message("U0000ALICE", ts(100), "also sent to the DM", thread_ts=parent["ts"], subtype="thread_broadcast")
    # Conversation history holds a thread reply only if it was also sent to the conversation.
    fake.add_conversation("D0000ALICE", [parent, broadcast], last_read=parent["ts"], partner="U0000ALICE")
    fake.threads[("D0000ALICE", parent["ts"])] = [parent, reply, broadcast]
    fake.activity = [thread_item("D0000ALICE", parent["ts"], [reply, broadcast], unread_from=reply["ts"])]

    notifications, _, _, _ = collect(fake)

    assert [
        (notification.message.kind, notification.message.conversation_name, notification.label)
        for notification in notifications
    ] == [
        ("thread reply", "Alice", "Alice: first comment"),
        ("dm", "Alice", "Alice: also sent to the DM"),
    ]


def test_other_badged_activity_items_are_notified_once_per_change() -> None:
    fake = FakeSlack()
    invite_ts = ts(600)
    # As activity.feed returns a channel invitation.
    invite = {
        "is_unread": True,
        "feed_ts": invite_ts,
        "key": f"internal_channel_invite-C000000GEN-{invite_ts}",
        "item": {
            "type": "internal_channel_invite",
            "message": {"author_user_id": "U0000ALICE", "channel": "C000000GEN", "is_broadcast": False, "ts": invite_ts},
        },
        "is_archived": False,
        "is_bot": False,
    }
    # As activity.feed returns a due Later reminder on a message.
    reminder = {
        "is_unread": True,
        "feed_ts": ts(100),
        "key": f"saved_reminder.C000000GEN.100.{NOW_SECONDS - 100}",
        "item": {
            "type": "saved_reminder",
            "saved_reminder_payload": {
                "item_id": "C000000GEN",
                "item_type": "message",
                "date_due": NOW_SECONDS - 100,
                "item_id_2": ts(5000),
                "item_id_3": "",
                "message_timestamp": ts(5000),
            },
        },
        "is_archived": False,
    }
    # Only the fields every item carries.
    alert = {"is_unread": True, "feed_ts": ts(80), "key": "generic_system_alert-1", "item": {"type": "generic_system_alert"}}
    read_invite = {**invite, "is_unread": False, "key": f"internal_channel_invite-C000000GEN-{ts(9000)}", "feed_ts": ts(9000)}
    reaction = {
        "is_unread": True,
        "feed_ts": ts(50),
        "key": "message_reaction-1",
        "item": {"type": "message_reaction", "message": {"channel": "C000000GEN", "ts": invite_ts}},
    }
    fake.activity = [reaction, alert, reminder, invite, read_invite]

    notifications, _, state, ledger_state = collect(fake)

    # Reactions never notify in Slack, so they stay out.
    assert [(notification.label, notification.url) for notification in notifications] == [
        ("Slack: added you to a channel", f"https://example.slack.com/archives/C000000GEN/p{invite_ts.replace('.', '')}"),
        ("Slack: reminder due", f"https://example.slack.com/archives/C000000GEN/p{ts(5000).replace('.', '')}"),
        ("Slack: system alert", "https://example.slack.com/"),
    ]
    assert notifications[1].message.kind == "saved_reminder"
    assert state["activity"] == {invite["key"]: invite_ts, reminder["key"]: ts(100), alert["key"]: ts(80)}

    again, _, state, ledger_state = collect(fake, state, ledger_state)
    assert again == []

    # A changed item notifies again; read items drop out of the state.
    fake.activity = [{**reminder, "feed_ts": ts(10)}]
    changed, _, state, _ = collect(fake, state, ledger_state)
    assert [notification.label for notification in changed] == ["Slack: reminder due"]
    assert state["activity"] == {reminder["key"]: ts(10)}


def test_ledger_records_both_sides_of_recent_human_dms() -> None:
    fake = FakeSlack()
    fake.add_conversation(
        "D0000ALICE",
        [
            message("U0000ALICE", ts(8 * 86400), "too old for a new chat"),
            message("U0000ALICE", ts(3000), "hi"),
            message(SELF_ID, ts(2000), "hello", thread_ts=ts(3000)),
            message("U0000ALICE", ts(1000), "", subtype="channel_join"),
        ],
        last_read=ts(1000),
        partner="U0000ALICE",
    )

    notifications, records, _, ledger_state = collect(fake)

    assert notifications == []
    assert [(record["text"], record["from_me"], record["sender_name"]) for record in records] == [
        ("hi", False, "Alice"),
        ("hello", True, "me"),
    ]
    assert records[1]["reply_to_message_id"] == ts(3000)
    assert ledger_state == {"D0000ALICE": ts(1000)}

    _, again, _, _ = collect(fake, ledger_state=ledger_state)
    assert again == []


def search_match(channel: dict[str, Any], at: str, text: str, *, thread_ts: str | None = None, user: str = SELF_ID) -> dict[str, Any]:
    permalink = f"https://{DOMAIN}.slack.com/archives/{channel['id']}/p{at.replace('.', '')}"
    if thread_ts is not None:
        permalink += f"?thread_ts={thread_ts}&cid={channel['id']}"
    return {"type": "message", "user": user, "ts": at, "text": text, "channel": channel, "permalink": permalink}


def test_own_messages_outside_dms_are_recorded_once_from_search() -> None:
    fake = FakeSlack()
    fake.members["G0000GROUP"] = [SELF_ID, "U0000ALICE", "U00000BOB0"]
    general = {"id": "C000000GEN", "is_channel": True, "is_im": False, "is_mpim": False}
    group_dm = {"id": "G0000GROUP", "is_channel": False, "is_im": False, "is_mpim": True}
    one_to_one = {"id": "D0000ALICE", "is_channel": False, "is_im": True, "is_mpim": False}
    fake.search_matches = [
        search_match(general, ts(8 * 86400), "older than the first window"),
        search_match(general, ts(3000), "thread answer", thread_ts=ts(4000)),
        search_match(group_dm, ts(2000), "see you there"),
        search_match(one_to_one, ts(1000), "a DM, recorded from history"),
    ]
    workspace = slack.SlackWorkspace(fake, DOMAIN)
    own_state: dict[str, Any] = {}

    records = slack.collect_own_group_messages(workspace, own_state, NOW)

    assert [
        (r["conversation_type"], r["conversation_id"], r["conversation_name"], r["from_me"], r["text"], r["reply_to_message_id"])
        for r in records
    ] == [
        ("group", "C000000GEN", "general", True, "thread answer", ts(4000)),
        ("group", "G0000GROUP", "Alice, Bob B", True, "see you there", None),
    ]
    assert own_state["searched_through_ts"] == ts(0)

    # The next run, an hour later, searches over the last run again without
    # recording twice, and finds a reply that search indexed late.
    fake.search_matches.append(search_match(general, ts(500), "indexed late"))
    later = slack.collect_own_group_messages(workspace, own_state, NOW.replace(hour=13))
    assert [r["text"] for r in later] == ["indexed late"]
    assert own_state["recorded"] == sorted(f"{channel}/{at}" for channel, at in (("C000000GEN", ts(3000)), ("G0000GROUP", ts(2000)), ("C000000GEN", ts(500))))

    # Keys older than the next run's overlap are dropped.
    assert slack.collect_own_group_messages(workspace, own_state, NOW.replace(day=6)) == []
    assert own_state["recorded"] == []


def test_slack_search_day_starts_a_day_before_the_window() -> None:
    fake = FakeSlack()
    workspace = slack.SlackWorkspace(fake, DOMAIN)
    workspace.own_messages_since(ts(0))
    queries = [params["query"] for method, params in fake.calls if method == "search.messages"]
    assert queries == [f"from:<@{SELF_ID}> after:2026-12-03"]


class FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz)


class FakeSession:
    def __init__(self, fake: FakeSlack) -> None:
        self.call = fake


def test_run_appends_inbox_line_and_message_note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes_file = tmp_path / "inbox-index.md"
    notes_file.write_text("# inbox\n\n- existing item\n", encoding="utf-8")
    fake = FakeSlack()
    fake.add_conversation(
        "D0000ALICE", [message("U0000ALICE", ts(100), "ping")], last_read=ts(900), partner="U0000ALICE"
    )
    desktop_notifications: list[dict[str, Any]] = []
    monkeypatch.setenv(slack.SLACK_WORKSPACE_DOMAIN_ENV, DOMAIN)
    monkeypatch.setattr(slack, "datetime", FixedDatetime)
    monkeypatch.setattr(slack, "NOTES_FILE", notes_file)
    monkeypatch.setattr(slack, "LOG_PATH", tmp_path / "slack.log")
    monkeypatch.setattr(slack, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(slack, "DM_LEDGER_STATE_PATH", tmp_path / "ledger-state.json")
    monkeypatch.setattr(slack, "OWN_MESSAGES_STATE_PATH", tmp_path / "own-messages-state.json")
    monkeypatch.setattr(slack, "open_slack_session", lambda domain, now: FakeSession(fake))
    monkeypatch.setattr(
        slack, "send_persistent_desktop_notification", lambda **kwargs: desktop_notifications.append(kwargs)
    )

    assert slack.run() == 0

    note_paths = list(tmp_path.glob("msg - Slack - Alice - *.md"))
    assert len(note_paths) == 1
    assert "ping" in note_paths[0].read_text(encoding="utf-8")
    inbox_lines = [line for line in notes_file.read_text(encoding="utf-8").splitlines() if line]
    assert inbox_lines[-1].startswith(
        f"- new notif: slack: [Alice: ping](https://example.slack.com/archives/D0000ALICE/p{ts(100).replace('.', '')})"
        f" [[{note_paths[0].stem}]] <!-- notif-identity:"
    )
    assert [notification["app_name"] for notification in desktop_notifications] == ["Slack"]
    assert [record["text"] for record in map(json.loads, (dm_ledger.LEDGER_DIR / "slack.jsonl").read_text().splitlines())] == ["ping"]

    # A removed inbox line stays removed on the next run.
    notes_file.write_text("# inbox\n\n- existing item\n", encoding="utf-8")
    assert slack.run() == 0
    assert "new notif" not in notes_file.read_text(encoding="utf-8")
