"""Read or rewrite the "Calls and replies" Google Keep list.

Inbox triage keeps this pinned list (the user's phone widget) in step with the
people they still have to call or reply to. The user ticks, adds and deletes
lines on the phone, so `read` reports each line's tick and which lines the user
added or deleted since triage last wrote the list; `write` replaces the lines
and records what it wrote for the next `read`.

    uv run --env-file .env python calls_list.py read
    uv run --env-file .env python calls_list.py write <json file: ["line", ...]>
"""

import json
import sys
from pathlib import Path

from keep_auth import authenticate_keep, sync_keep

LIST_TITLE = "Calls and replies"
LAST_WRITTEN_PATH = Path.home() / ".local/share/notes-tools/calls-list-last-written.json"


def find_list(keep):
    matches = [
        note
        for note in keep.find(trashed=False, archived=False)
        if note.title == LIST_TITLE
    ]
    if len(matches) != 1:
        raise SystemExit(f'expected one Keep note titled "{LIST_TITLE}", found {len(matches)}')
    return matches[0]


def load_last_written() -> list[str]:
    if not LAST_WRITTEN_PATH.exists():
        return []
    return json.loads(LAST_WRITTEN_PATH.read_text())


def read_list() -> dict:
    keep = authenticate_keep()
    note = find_list(keep)
    lines = [{"text": item.text, "checked": item.checked} for item in note.items]
    current = [line["text"] for line in lines]
    last_written = load_last_written()
    return {
        "lines": lines,
        "added_by_user": [text for text in current if text not in last_written],
        "deleted_by_user": [text for text in last_written if text not in current],
    }


def write_list(new_lines: list[str]) -> None:
    keep = authenticate_keep()
    note = find_list(keep)
    for item in list(note.items):
        item.delete()
    # Keep shows a list's items by descending sort value; explicit values keep
    # the order given (gkeepapi otherwise picks random ones).
    for position, text in enumerate(new_lines):
        note.add(text, False, sort=(len(new_lines) - position) * 1000)
    note.pinned = True
    sync_keep(keep)
    LAST_WRITTEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    LAST_WRITTEN_PATH.write_text(json.dumps(new_lines, ensure_ascii=False, indent=1))


def main() -> None:
    if len(sys.argv) >= 2 and sys.argv[1] == "read":
        print(json.dumps(read_list(), ensure_ascii=False, indent=1))
    elif len(sys.argv) == 3 and sys.argv[1] == "write":
        new_lines = json.loads(Path(sys.argv[2]).read_text())
        if not isinstance(new_lines, list) or not all(isinstance(line, str) for line in new_lines):
            raise SystemExit("write expects a JSON list of strings")
        write_list(new_lines)
        print(f"wrote {len(new_lines)} lines")
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
