"""Find vault notes that Claude Code or Codex sessions created, using their local session logs.

A note counts as agent-created when a session log records an agent creating the file at the path where
the note's current Git lifetime began. Following renames keeps notes an agent wrote elsewhere in the
vault (for example under artifacts/) and the user later moved to the vault root.
"""

import json
import re
import shlex
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

TRANSCRIPT_ROOTS = (Path.home() / ".claude" / "projects", Path.home() / ".codex" / "sessions")
HEREDOC_START = re.compile(r"(?<!<)<<(-?)\s*(['\"]?)([A-Za-z_][\w.-]*)\2")
SHELL_SEPARATOR_CHARS = set(";&|()\n")
OVERWRITE_REDIRECTS = {">", ">|", "&>"}
SKIP_NEXT_TOKEN = {">>", "&>>", "<", "<<", "<<-", "<<<"}


def _epoch(timestamp: str | None) -> float | None:
    if not timestamp:
        return None
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()


def _strip_heredoc_bodies(command: str) -> str:
    """Drop heredoc bodies so note text inside them is not parsed as shell."""
    kept_lines = []
    pending_delimiters: list[tuple[bool, str]] = []
    for line in command.split("\n"):
        if pending_delimiters:
            strip_tabs, delimiter = pending_delimiters[0]
            if (line.lstrip("\t") if strip_tabs else line).rstrip() == delimiter:
                pending_delimiters.pop(0)
            continue
        kept_lines.append(line)
        pending_delimiters = [(dash == "-", word) for dash, _, word in HEREDOC_START.findall(line)]
    return "\n".join(kept_lines)


def _resolve(path_text: str, cwd: Path | None) -> Path | None:
    if not path_text or "$" in path_text or "`" in path_text:
        return None
    path = Path(path_text).expanduser()
    if path.is_absolute():
        return path
    return cwd / path if cwd else None


def shell_written_paths(command: str, cwd: Path | None) -> list[Path]:
    """Return files a shell command creates or overwrites with >, tee or cp.

    Appends (>>), in-place edits and moves are ignored because they act on files that already exist.
    """
    lexer = shlex.shlex(_strip_heredoc_bodies(command), posix=True, punctuation_chars="();<>|&\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return []

    written: list[Path | None] = []
    words: list[str] = []
    current_dir = cwd

    def finish_simple_command():
        nonlocal current_dir
        if not words:
            return
        program, args = words[0], words[1:]
        if program == "cd":
            current_dir = _resolve(args[0], current_dir) if args else Path.home()
        elif program == "cp" and len(args) >= 2:
            written.append(_resolve(args[-1], current_dir))
        elif program == "tee" and not any(arg in ("-a", "--append") for arg in args):
            written.extend(_resolve(arg, current_dir) for arg in args if not arg.startswith("-"))
        words.clear()

    token_iter = iter(tokens)
    for token in token_iter:
        if set(token) <= SHELL_SEPARATOR_CHARS:
            finish_simple_command()
        elif token in OVERWRITE_REDIRECTS:
            written.append(_resolve(next(token_iter, ""), current_dir))
        elif token in SKIP_NEXT_TOKEN:
            next(token_iter, None)
        else:
            words.append(token)
    finish_simple_command()
    return [path for path in written if path]


def created_paths(record: dict) -> list[Path]:
    """Return the files one transcript record shows a Claude Code or Codex session creating or overwriting."""
    paths: list[Path] = []

    # Claude Code: the Write tool's result says whether it created or updated the file.
    tool_result = record.get("toolUseResult")
    if isinstance(tool_result, dict) and tool_result.get("type") == "create" and tool_result.get("filePath"):
        paths.append(Path(tool_result["filePath"]))
    content = (record.get("message") or {}).get("content")
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use" and block.get("name") == "Bash":
            cwd = Path(record["cwd"]) if record.get("cwd") else None
            paths.extend(shell_written_paths((block.get("input") or {}).get("command") or "", cwd))
        elif block.get("type") == "tool_result" and not tool_result:
            text = block.get("content")
            match = re.match(r"File created successfully at: (\S+)", text if isinstance(text, str) else "")
            if match:
                paths.append(Path(match.group(1)))

    # Codex: patch results and file-change items mark added files; command items carry shell commands.
    payload = record.get("payload") or {}
    item = payload.get("item") or {}
    changes = {}
    if payload.get("type") == "patch_apply_end" and payload.get("success"):
        changes = payload.get("changes") or {}
    elif payload.get("type") == "item_completed" and item.get("type") == "FileChange":
        changes = item.get("changes") or {}
    paths.extend(Path(path) for path, change in changes.items() if isinstance(change, dict) and change.get("type") == "add")
    command, cwd = None, None
    if payload.get("type") == "item_completed" and item.get("type") == "CommandExecution":
        command, cwd = item.get("command"), item.get("cwd")
    elif payload.get("type") == "exec_command_end":
        command, cwd = payload.get("command"), payload.get("cwd")
    if isinstance(command, list):
        command = command[-1] if command[:1] and Path(command[0]).name in ("bash", "sh", "zsh") else shlex.join(command)
    if command:
        paths.extend(shell_written_paths(command, Path(cwd.removeprefix("file://")) if cwd else None))
    return paths


def vault_relative_path(path: Path, vault: Path) -> str | None:
    """Return the vault-relative path of a vault file, mapping vault worktrees onto the vault itself."""
    try:
        parts = path.relative_to(vault).parts
    except ValueError:
        return None
    if parts[:2] == (".claude", "worktrees") and len(parts) > 3:
        parts = parts[3:]
    return "/".join(parts) if parts else None


def _git(vault: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "core.quotePath=false", *args], cwd=vault, capture_output=True, text=True, check=True
    ).stdout


def _git_log_entries(log: str) -> list[tuple[float, list[list[str]]]]:
    """Parse `git log --format=%x00%ct --name-status` output into [(commit time, [status fields])], newest first."""
    entries = []
    for chunk in log.split("\0")[1:]:
        time_line, *status_lines = chunk.strip("\n").split("\n")
        entries.append((float(time_line), [line.split("\t") for line in status_lines if line]))
    return entries


def _lifetime_origin(vault: Path, note_path: str) -> tuple[str, float] | None:
    """Return (path, commit time) of the add that began a file's current lifetime, following renames.

    Returns None when that lifetime is not committed yet: the path is untracked, or its latest change is a deletion.
    """
    current_path = note_path
    log = _git(vault, "log", "--follow", "-M", "--format=%x00%ct", "--name-status", "--", note_path)
    for commit_time, changes in _git_log_entries(log):
        for status, *paths in changes:
            if status[:1] == "R" and paths[-1] == current_path:
                current_path = paths[0]
            elif status == "A" and paths[0] == current_path:
                return current_path, commit_time
            elif status == "D" and paths[0] == current_path:
                return None
    return None


def _lifetime_origins(vault: Path, note_path: str, missing_tracked_paths: list[str]) -> list[tuple[str, float | None]]:
    """Return where and when the note's current lifetime may have begun; None marks a not-yet-committed start.

    An untracked note may be a not-yet-committed move of a tracked file with the same name.
    """
    origin = _lifetime_origin(vault, note_path)
    if origin:
        return [origin]
    note_name = Path(note_path).name
    moved_from = [path for path in missing_tracked_paths if Path(path).name == note_name]
    return [(note_path, None)] + [origin for path in moved_from if (origin := _lifetime_origin(vault, path))]


def _began_lifetime(event_time: float, add_time: float | None, path_changes: list[tuple[float, str]]) -> bool:
    """True when the first Git add or delete of the path at or after event_time is the add that began the lifetime."""
    later_changes = [(time, change) for time, change in path_changes if time >= event_time]
    if add_time is None:
        return not later_changes
    return bool(later_changes) and later_changes[0] == (add_time, "A")


def _add_delete_history(vault: Path, path: str) -> list[tuple[float, str]]:
    """Return sorted (commit time, "A" or "D") changes of one path; a move away from it counts as a deletion."""
    log = _git(vault, "log", "--no-renames", "--format=%x00%ct", "--name-status", "--diff-filter=AD", "--", path)
    entries = _git_log_entries(log)
    return sorted((commit_time, status) for commit_time, changes in entries for status, *_ in changes)


def find_agent_created_notes(vault: Path, note_paths: set[str]) -> dict[str, str]:
    """Return {vault-relative note path: "agent, date"} for the given notes that an agent session created."""
    if not note_paths:
        return {}
    rg = shutil.which("rg")
    if not rg:
        raise RuntimeError("ripgrep (rg) is required to search agent session logs")
    missing_tracked_paths = [path for path in _git(vault, "ls-files", "--deleted", "-z").split("\0") if path]
    origins = {note: _lifetime_origins(vault, note, missing_tracked_paths) for note in note_paths}
    notes_by_origin_path: dict[str, list[tuple[str, float | None]]] = {}
    for note, note_origins in origins.items():
        for origin_path, add_time in note_origins:
            notes_by_origin_path.setdefault(origin_path, []).append((note, add_time))

    origin_names = {Path(path).name for path in notes_by_origin_path}
    patterns = sorted({variant for name in origin_names for variant in (name, json.dumps(name)[1:-1])})
    search = subprocess.run(
        [rg, "--files-with-matches", "--fixed-strings", "--no-messages", "--no-ignore", "--hidden", "--glob", "*.jsonl",
         *(arg for pattern in patterns for arg in ("-e", pattern)),
         *(str(root) for root in TRANSCRIPT_ROOTS if root.is_dir())],
        capture_output=True, text=True,
    )
    if search.returncode not in (0, 1):
        raise RuntimeError(f"rg failed: {search.stderr.strip()}")

    earliest_creation: dict[str, tuple[float, str]] = {}
    path_histories: dict[str, list[tuple[float, str]]] = {}
    for transcript in search.stdout.splitlines():
        agent = "codex" if "/.codex/" in transcript else "claude"
        with open(transcript, encoding="utf-8", errors="replace") as lines:
            for line in lines:
                if not any(pattern in line for pattern in patterns):
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                event_time = _epoch(record.get("timestamp"))
                if event_time is None:
                    continue
                for path in created_paths(record):
                    origin_path = vault_relative_path(path, vault)
                    for note, add_time in notes_by_origin_path.get(origin_path, []):
                        if note in earliest_creation and earliest_creation[note][0] <= event_time:
                            continue
                        if origin_path not in path_histories:
                            path_histories[origin_path] = _add_delete_history(vault, origin_path)
                        if _began_lifetime(event_time, add_time, path_histories[origin_path]):
                            earliest_creation[note] = (event_time, agent)
    return {
        note: f"{agent}, {datetime.fromtimestamp(event_time):%Y-%m-%d}"
        for note, (event_time, agent) in earliest_creation.items()
    }
