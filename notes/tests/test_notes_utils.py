from pathlib import Path
from types import SimpleNamespace
import sys


REPO_ROOT = Path(__file__).resolve().parents[2]
NOTES_DIR = REPO_ROOT / "notes"

if str(NOTES_DIR) not in sys.path:
    sys.path.insert(0, str(NOTES_DIR))

import notes_utils  # noqa: E402


def test_terminal_safe_markdown_path_rejects_spaced_note_targets() -> None:
    stale_path = Path.home() / "notes/home note.md"

    assert notes_utils.terminal_safe_markdown_path(stale_path) == (
        Path.home() / "notes/home-note.md"
    )

    try:
        notes_utils.ensure_terminal_safe_markdown_path(stale_path)
    except ValueError as error:
        assert "home-note.md" in str(error)
    else:
        raise AssertionError("spaced Markdown note path should be rejected")


def test_format_notification_label_defaults_to_sender_prefixed_preview() -> None:
    preview = notes_utils.format_notification_label(
        sender_name="Alex",
        raw_text="hello there",
    )
    assert preview == "Alex: hello there"

    truncated_preview = notes_utils.format_notification_label(
        sender_name="Alex",
        raw_text="word " * 40,
    )
    assert truncated_preview.startswith("Alex: ")
    assert truncated_preview.endswith("...")


def test_format_notification_label_includes_group_and_mention_marker() -> None:
    group_preview = notes_utils.format_notification_label(
        sender_name="Alex",
        raw_text="hello there",
        conversation_name="Study Group",
    )
    assert group_preview == "Study Group | Alex: hello there"

    mentioned_group_preview = notes_utils.format_notification_label(
        sender_name="Alex",
        raw_text="hello there",
        conversation_name="Study Group",
        is_group_mention=True,
    )
    assert mentioned_group_preview == "Study Group | Alex: @hello there"


def test_format_notification_note_line_prefixes_linked_and_plain_entries() -> None:
    label = notes_utils.format_notification_label(
        sender_name="Alex",
        raw_text="hello [there]",
    )

    assert (
        notes_utils.format_notification_note_line(
            source="telegram",
            label=label,
            url="https://example.com/chat",
        )
        == "new notif: telegram: [Alex: hello \\[there\\]](https://example.com/chat)"
    )
    assert (
        notes_utils.format_notification_note_line(source="telegram", label=label)
        == "new notif: telegram: Alex: hello [there]"
    )


def test_send_persistent_desktop_notification_uses_hidden_url_body(
    monkeypatch,
) -> None:
    calls: list[list[str]] = []

    monkeypatch.setattr(notes_utils.shutil, "which", lambda command: "/usr/bin/notify-send")

    def fake_run(args, capture_output, text, check):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(notes_utils.subprocess, "run", fake_run)

    notes_utils.send_persistent_desktop_notification(
        app_name="Telegram",
        summary="Alex: hi",
        body="ignored body",
        category="telegram",
        on_click_url="https://example.com/chat",
    )

    assert calls == [
        [
            "notify-send",
            "--app-name",
            "Telegram",
            "--urgency",
            "critical",
            "--expire-time",
            "0",
            "--hint",
            "string:category:telegram",
            "Alex: hi",
            "https://example.com/chat",
        ]
    ]


def _keyed_line(identity: str, text: str) -> str:
    digest = notes_utils.notification_identity_digest(identity)
    return f"- {text} <!-- notif-identity:{digest} -->"


def test_replace_keyed_notification_lines_moves_sub_lines_with_entry(
    tmp_path: Path,
) -> None:
    inbox = tmp_path / "inbox.md"
    inbox.write_text(
        "\n".join(
            [
                "# inbox",
                "",
                "respond to james",
                "  - blocked: couldn't read his message",
                "",
                _keyed_line("dad", "new notif: signal: Dad: old message"),
                "  - draft reply: [[drafts]] (draft 1), not sent",
                "",
                "    - second note after a blank line",
                "",
                _keyed_line("alan", "new notif: telegram: Alan: old"),
                "",
                "- habit reminder",
                "",
            ]
        ),
        encoding="utf-8",
    )

    notes_utils.replace_keyed_notification_lines(
        inbox,
        {
            "dad": "new notif: signal: Dad: new message",
            "alan": "new notif: telegram: Alan: new",
        },
    )

    assert inbox.read_text(encoding="utf-8") == "\n".join(
        [
            "# inbox",
            "",
            "respond to james",
            "  - blocked: couldn't read his message",
            "",
            "",
            "",
            "- habit reminder",
            "",
            _keyed_line("dad", "new notif: signal: Dad: new message"),
            "  - draft reply: [[drafts]] (draft 1), not sent",
            "",
            "    - second note after a blank line",
            _keyed_line("alan", "new notif: telegram: Alan: new"),
            "",
            "",
        ]
    )


def test_replace_keyed_notification_lines_moves_sub_lines_of_legacy_entry(
    tmp_path: Path,
) -> None:
    inbox = tmp_path / "inbox.md"
    inbox.write_text(
        "new notif: legacy thread\n\tnote under legacy line\nnext item\n",
        encoding="utf-8",
    )

    notes_utils.replace_keyed_notification_lines(
        inbox,
        {"thread": "new notif: newer message"},
        legacy_identity_for_line=lambda line: (
            "thread" if line.startswith("new notif: legacy") else None
        ),
    )

    assert inbox.read_text(encoding="utf-8") == (
        "next item\n\n"
        + _keyed_line("thread", "new notif: newer message")
        + "\n\tnote under legacy line\n\n"
    )
