from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from automation.start_random_todo import (
    DEFAULT_HERDR_BIN,
    DEFAULT_HERDR_LAUNCHER,
    DEFAULT_INBOX,
    TODO_SECTION_MARKER,
    Herdr,
    HerdrError,
    add_session_annotation,
    find_live_session_panes,
    live_session_panes,
    load_todos,
    notes_workspace,
    parse_inbox_todos,
    process_resumes_session,
    start_codex,
)


def live_snapshot() -> dict:
    try:
        return Herdr(DEFAULT_HERDR_BIN, DEFAULT_HERDR_LAUNCHER).snapshot()
    except RuntimeError as exc:
        pytest.skip(f"Herdr is unavailable: {exc}")


def test_live_inbox_parser_respects_the_explicit_todo_boundary() -> None:
    inbox_text = DEFAULT_INBOX.read_text(encoding="utf-8")
    inbox_lines = inbox_text.splitlines()
    if not any(line.strip() == TODO_SECTION_MARKER for line in inbox_lines):
        with pytest.raises(RuntimeError) as error:
            load_todos(DEFAULT_INBOX)
        assert str(error.value) == f"inbox-index.md has no {TODO_SECTION_MARKER} marker"
        return

    inbox_heading = next(
        index
        for index, line in enumerate(inbox_lines)
        if line.strip() == TODO_SECTION_MARKER
    )

    todos = load_todos(DEFAULT_INBOX)

    assert todos
    assert all(todo.line_index > inbox_heading for todo in todos)
    assert all(inbox_lines[todo.line_index] == todo.line for todo in todos)
    assert all(todo.line.startswith("- ") and todo.task for todo in todos)


def test_inbox_parser_uses_stable_marker_instead_of_heading_text() -> None:
    inbox_text = """# A heading the user can rename
- not a scheduled todo

<!-- scheduled-todo-kickoff-start -->
- first scheduled todo
- second scheduled todo
"""

    todos = parse_inbox_todos(inbox_text)

    assert [todo.task for todo in todos] == [
        "first scheduled todo",
        "second scheduled todo",
    ]


def test_annotation_round_trip_uses_a_live_codex_session(
    tmp_path: Path,
) -> None:
    copied_inbox = tmp_path / "inbox-index.md"
    shutil.copyfile(DEFAULT_INBOX, copied_inbox)
    if not any(
        line.strip() == TODO_SECTION_MARKER
        for line in copied_inbox.read_text(encoding="utf-8").splitlines()
    ):
        pytest.skip("the live inbox has no scheduled todo boundary")

    snapshot = live_snapshot()
    active_session_ids = [
        str(pane["agent_session"]["value"])
        for pane in snapshot["panes"]
        if pane.get("agent") == "codex"
        and pane.get("agent_session", {}).get("kind") == "id"
    ]
    if not active_session_ids:
        pytest.skip("Herdr has no live Codex sessions")

    selected_todo = next(
        (todo for todo in load_todos(copied_inbox) if todo.session_id is None),
        None,
    )
    if selected_todo is None:
        pytest.skip("the live inbox has no unannotated todo")

    add_session_annotation(copied_inbox, selected_todo, active_session_ids[0])
    annotated_todo = next(
        todo
        for todo in load_todos(copied_inbox)
        if todo.line_index == selected_todo.line_index
    )

    assert annotated_todo.task == selected_todo.task
    assert annotated_todo.session_id == active_session_ids[0]


def test_live_session_and_notes_workspace_detection() -> None:
    snapshot = live_snapshot()
    workspace = notes_workspace(snapshot)
    assert workspace is None or workspace["label"] == "notes"

    codex_panes = [
        pane
        for pane in snapshot["panes"]
        if pane.get("agent") == "codex"
        and pane.get("agent_session", {}).get("kind") == "id"
    ]
    if not codex_panes:
        pytest.skip("Herdr has no live Codex sessions")

    session_id = str(codex_panes[0]["agent_session"]["value"])
    assert codex_panes[0] in live_session_panes(snapshot, session_id)


def test_live_resumed_codex_process_is_detected() -> None:
    herdr = Herdr(DEFAULT_HERDR_BIN, DEFAULT_HERDR_LAUNCHER)
    snapshot = live_snapshot()
    for pane in snapshot["panes"]:
        if pane.get("agent") != "codex":
            continue
        process_info = herdr.run_json(
            ["pane", "process-info", "--pane", str(pane["pane_id"])]
        )["result"]["process_info"]
        for process in process_info["foreground_processes"]:
            arguments = process.get("argv", [])
            for index, argument in enumerate(arguments[:-1]):
                if argument != "resume":
                    continue
                session_id = str(arguments[index + 1])
                assert process_resumes_session(process_info, session_id)
                assert pane in find_live_session_panes(herdr, snapshot, session_id)
                return
    pytest.skip("Herdr has no live resumed Codex process")


def test_live_session_detection_refreshes_a_boot_restore_snapshot() -> None:
    class BootRestoringHerdr:
        def __init__(self) -> None:
            self.snapshot_calls = 0

        def run_json(self, arguments: list[str]) -> dict:
            assert arguments == ["pane", "process-info", "--pane", "wZ:p24"]
            raise HerdrError(
                "herdr pane process-info failed: pane not found",
                code="pane_not_found",
            )

        def snapshot(self) -> dict:
            self.snapshot_calls += 1
            return {"panes": []}

    snapshot = {
        "panes": [
            {
                "pane_id": "wZ:p24",
                "tab_id": "wZ:t1Y",
                "agent": "codex",
                "agent_session": None,
            }
        ]
    }

    herdr = BootRestoringHerdr()

    assert find_live_session_panes(
        herdr,
        snapshot,
        "019ff646-0263-7c92-a233-a49a4be8c003",
    ) == []
    assert herdr.snapshot_calls == 1


def test_started_agent_uses_stable_name_after_pane_identity_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = "019ff646-0263-7c92-a233-a49a4be8c003"
    agent_name = "todo-3b4ab69441"

    class CapturedHerdr:
        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        def run_json(self, arguments: list[str]) -> dict:
            self.calls.append(arguments)
            if arguments[:2] == ["agent", "start"]:
                return {"result": {}}
            if arguments == ["agent", "get", agent_name]:
                # Captured from the live resumed agent on 2026-08-26.
                return {
                    "result": {
                        "agent": {
                            "agent": "codex",
                            "name": agent_name,
                            "pane_id": "wZ:p2N",
                            "tab_id": "wZ:t2F",
                            "interactive_ready": True,
                        }
                    }
                }
            if arguments == ["pane", "process-info", "--pane", "wZ:p2N"]:
                # Selected fields from the same live Herdr response.
                return {
                    "result": {
                        "process_info": {
                            "foreground_processes": [
                                {
                                    "argv": [
                                        "codex",
                                        "resume",
                                        session_id,
                                    ]
                                }
                            ]
                        }
                    }
                }
            raise AssertionError(f"unexpected Herdr call: {arguments}")

    monkeypatch.setattr(
        "automation.start_random_todo.uuid.uuid4",
        lambda: type("CapturedUuid", (), {"hex": "3b4ab694410000000000000000000000"})(),
    )
    herdr = CapturedHerdr()

    assert start_codex(herdr, "wZ:p2M", session_id) == session_id
    assert ["agent", "get", agent_name] in herdr.calls
    assert ["agent", "get", "wZ:p2M"] not in herdr.calls
