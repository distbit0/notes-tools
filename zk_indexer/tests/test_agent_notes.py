import json
import os
import subprocess
from pathlib import Path

import pytest

import agent_notes
import main


def iso(day: int, hour: int = 0) -> str:
    return f"2026-01-{day:02d}T{hour:02d}:00:00Z"


def git(vault: Path, *args: str, when: str | None = None):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    if when:
        env |= {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
    subprocess.run(["git", *args], cwd=vault, env=env, check=True, capture_output=True)


def commit_all(vault: Path, when: str):
    git(vault, "add", "-A")
    git(vault, "commit", "-q", "-m", "auto", when=when)


def claude_write(path: Path, when: str) -> dict:
    return {"type": "user", "timestamp": when, "toolUseResult": {"type": "create", "filePath": str(path)}}


def claude_bash(command: str, cwd: Path, when: str) -> dict:
    return {"type": "assistant", "timestamp": when, "cwd": str(cwd),
            "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": command}}]}}


def codex_patch_add(path: Path, when: str) -> dict:
    return {"timestamp": when, "type": "event_msg",
            "payload": {"type": "patch_apply_end", "success": True, "changes": {str(path): {"type": "add"}}}}


def write_transcript(path: Path, records: list[dict]):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records))


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("cd /vault && cat > new.md <<'EOF'\n> quoted.md\nEOF", ["/vault/new.md"]),
        ("cat > 'two words.md' << EOF\nbody\nEOF\necho done > after.md", ["/home/x/two words.md", "/home/x/after.md"]),
        ("echo line >> appended.md", []),
        ("cp /tmp/draft.md copy.md", ["/home/x/copy.md"]),
        ("printf x | tee -a log.md; printf x | tee out.md", ["/home/x/out.md"]),
        ("sed -i s/a/b/ existing.md && mv a.md b.md", []),
        ('echo hi > "$SCRATCH/x.md"', []),
        ("cd sub; echo > deeper.md", ["/home/x/sub/deeper.md"]),
        ("python3 -c \"print('a > b.md')\" 2>/dev/null", ["/dev/null"]),
    ],
)
def test_shell_written_paths(command, expected):
    assert agent_notes.shell_written_paths(command, Path("/home/x")) == [Path(p) for p in expected]


def test_created_paths_reads_codex_file_changes_and_commands():
    file_change = {"timestamp": iso(1), "payload": {"type": "item_completed", "item": {
        "type": "FileChange", "changes": {"/v/a.md": {"type": "add"}, "/v/b.md": {"type": "update"}}}}}
    command = {"timestamp": iso(1), "payload": {"type": "item_completed", "item": {
        "type": "CommandExecution", "command": ["/bin/bash", "-lc", "cat > c.md <<'X'\nhi\nX"], "cwd": "file:///v"}}}
    failed_patch = {"timestamp": iso(1), "payload": {"type": "patch_apply_end", "success": False,
                                                    "changes": {"/v/d.md": {"type": "add"}}}}
    assert agent_notes.created_paths(file_change) == [Path("/v/a.md")]
    assert agent_notes.created_paths(command) == [Path("/v/c.md")]
    assert agent_notes.created_paths(failed_patch) == []


def test_vault_relative_path_maps_worktrees_onto_vault():
    vault = Path("/v")
    assert agent_notes.vault_relative_path(Path("/v/a.md"), vault) == "a.md"
    assert agent_notes.vault_relative_path(Path("/v/.claude/worktrees/w/artifacts/a.md"), vault) == "artifacts/a.md"
    assert agent_notes.vault_relative_path(Path("/elsewhere/a.md"), vault) is None


@pytest.fixture
def vault_and_logs(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    git(vault, "init", "-q")
    claude_log = tmp_path / ".claude" / "projects" / "p" / "session.jsonl"
    codex_log = tmp_path / ".codex" / "sessions" / "rollout.jsonl"
    monkeypatch.setattr(agent_notes, "TRANSCRIPT_ROOTS", (claude_log.parents[1], codex_log.parent))
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"zettelkasten_folder_path": str(vault),
                                  "agent_notes_index_file_name": "agent-notes-index.md",
                                  "desktop_error_logger": "/bin/true"}))
    monkeypatch.setattr(main, "CONFIG_FILE", config)
    return vault, claude_log, codex_log


def test_main_indexes_agent_notes_and_alerts_user_notes(vault_and_logs):
    vault, claude_log, codex_log = vault_and_logs
    (vault / "root-index.md").write_text("#index\n[[uncategorised-index]]\n[[inbox-index]]\n")
    (vault / "uncategorised-index.md").write_text("#index\n[[root-index]]\n[[agent-notes-index]]\n")
    (vault / "agent-notes-index.md").write_text("#index\n\nAgent-created notes.\n")
    (vault / "inbox-index.md").write_text("#index\n")
    (vault / "user-note.md").write_text("mine\n")
    (vault / "overwritten-user-note.md").write_text("mine\n")
    (vault / "claude-note.md").write_text("by claude\n")
    (vault / "codex-note.md").write_text("by codex\n")
    (vault / "reused-name.md").write_text("first by claude\n")
    (vault / "artifacts" / "d").mkdir(parents=True)
    (vault / "artifacts" / "d" / "moved-artifact.md").write_text("artifact text\n")
    (vault / "artifacts" / "d" / "uncommitted-move.md").write_text("another artifact\n")
    commit_all(vault, iso(1, 1))

    (vault / "reused-name.md").unlink()
    commit_all(vault, iso(2))
    (vault / "reused-name.md").write_text("now mine\n")
    git(vault, "mv", "artifacts/d/moved-artifact.md", "moved-artifact.md")
    commit_all(vault, iso(3))
    (vault / "artifacts" / "d" / "uncommitted-move.md").rename(vault / "uncommitted-move.md")
    (vault / "uncommitted-claude-note.md").write_text("not committed yet\n")

    write_transcript(claude_log, [
        claude_write(vault / "claude-note.md", iso(1)),
        claude_write(vault / "reused-name.md", iso(1)),
        claude_write(vault / ".claude" / "worktrees" / "w" / "artifacts" / "d" / "moved-artifact.md", iso(1)),
        claude_write(vault / "artifacts" / "d" / "uncommitted-move.md", iso(1)),
        claude_write(vault / "uncommitted-claude-note.md", iso(4)),
        claude_bash("cat user-note.md", vault, iso(4)),
        claude_bash("cat > overwritten-user-note.md <<'EOF'\nrewritten\nEOF", vault, iso(4)),
    ])
    write_transcript(codex_log, [codex_patch_add(vault / "codex-note.md", iso(1))])

    main.main()

    agent_index = (vault / "agent-notes-index.md").read_text()
    for note in ("claude-note", "codex-note", "moved-artifact", "uncommitted-move", "uncommitted-claude-note"):
        assert f"- [[{note}]] (" in agent_index
    assert "- [[codex-note]] (codex, " in agent_index
    alerts = {line for line in (vault / "inbox-index.md").read_text().splitlines() if line.startswith("- note not in")}
    assert alerts == {f"- note not in any index note: [[{note}]]"
                      for note in ("user-note", "overwritten-user-note", "reused-name")}

    main.main()
    assert (vault / "agent-notes-index.md").read_text() == agent_index


def test_detection_failure_still_alerts_every_unindexed_note(vault_and_logs, monkeypatch):
    vault, _, _ = vault_and_logs
    (vault / "inbox-index.md").write_text("#index\n")
    (vault / "note.md").write_text("text\n")
    monkeypatch.setattr(main, "find_agent_created_notes", lambda *_: (_ for _ in ()).throw(RuntimeError("boom")))
    reported = []
    monkeypatch.setattr(main, "_report_desktop_error", lambda *args: reported.append(args))

    main.main()

    assert "\n- note not in any index note: [[note]]\n" in (vault / "inbox-index.md").read_text()
    assert reported == [("Agent-note detection failed", "RuntimeError: boom")]
