import fcntl
from pathlib import Path
import shutil
import sys
import threading
import uuid

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import notesSync  # noqa: E402
import teleportWikilinks  # noqa: E402


CAPTURED_NOTES_FIXTURE = REPO_ROOT / "tests/fixtures/notes-snapshot"


def copy_captured_notes(tmp_path: Path) -> Path:
    notes_folder = tmp_path / "notes"
    shutil.copytree(CAPTURED_NOTES_FIXTURE, notes_folder)
    return notes_folder


def test_strip_share_token_removes_only_marker_token() -> None:
    content = "\n".join(
        [
            "#share",
            "keep this #share line",
            "leave #shared alone",
            "- #share keep bullet text",
        ]
    )

    assert notesSync.strip_share_token(content) == "\n".join(
        [
            "keep this line",
            "leave #shared alone",
            "- keep bullet text",
        ]
    )


def test_get_all_index_notes_finds_share_token_anywhere_in_body(
    tmp_path: Path,
) -> None:
    shared_note = tmp_path / "shared.md"
    shared_note.write_text(
        "---\ngist_url: https://gist.github.com/old\n---\n"
        "Intro #share details\n[[Linked Note]]\n",
        encoding="utf-8",
    )
    unshared_note = tmp_path / "unshared.md"
    unshared_note.write_text("#shared is not the marker\n", encoding="utf-8")

    index_notes = notesSync.getAllIndexNotes(str(tmp_path))

    assert index_notes == {
        "shared.md": {
            "file_path": str(shared_note),
            "gist_link": "https://gist.github.com/old",
            "text": "Intro details\n[[Linked Note]]",
        }
    }


def test_get_all_index_notes_skips_unshared_note_with_invalid_frontmatter(
    tmp_path: Path,
) -> None:
    malformed_unshared_note = tmp_path / "inbox-index.md"
    malformed_unshared_note.write_text(
        "---\n"
        "gist_url: https://gist.github.com/585bcb3220e47d9d3456c4fdb8070c0b live: true\n"
        "---\n\n"
        "#index\n",
        encoding="utf-8",
    )
    shared_note = tmp_path / "shared.md"
    shared_note.write_text("#share\n", encoding="utf-8")

    assert "shared.md" in notesSync.getAllIndexNotes(str(tmp_path))


def test_get_all_notes_linked_from_index_notes_strips_linked_note_share_token(
    tmp_path: Path,
) -> None:
    linked_note = tmp_path / "linked-note.md"
    linked_note.write_text("Linked #share content\n", encoding="utf-8")
    index_notes = {
        "index.md": {
            "file_path": str(tmp_path / "index.md"),
            "gist_link": None,
            "text": "[[Linked Note]]",
        }
    }

    linked_notes = notesSync.getAllNotesLinkedFromIndexNotes(
        index_notes,
        str(tmp_path),
    )

    assert linked_notes["linked-note.md"]["text"] == "Linked content"


def test_gist_scan_includes_subfolders_except_hidden_and_chat_exports(
    tmp_path: Path,
) -> None:
    notes_folder = copy_captured_notes(tmp_path)
    for nested_folder in [
        "artifacts/2026-11-24",
        ".agents/skills/example",
        "chatgpt-conversations/2026-11-23--example",
    ]:
        (notes_folder / nested_folder).mkdir(parents=True)
        shutil.copy2(
            notes_folder / "root-index.md",
            notes_folder / nested_folder / "nested-index.md",
        )

    index_notes = notesSync.getAllIndexNotes(str(notes_folder))

    assert set(index_notes) == {
        "root-index.md",
        "artifacts/2026-11-24/nested-index.md",
    }


def test_path_qualified_links_resolve_same_named_subfolder_notes(
    tmp_path: Path,
) -> None:
    for folder in ["artifacts/2026-11-09", "artifacts/2026-11-14"]:
        (tmp_path / folder).mkdir(parents=True)
        (tmp_path / folder / "report.md").write_text(
            f"Report from {folder}\n", encoding="utf-8"
        )
    (tmp_path / "report.md").write_text("Root report\n", encoding="utf-8")
    index_notes = {
        "index.md": {
            "file_path": str(tmp_path / "index.md"),
            "gist_link": None,
            "text": "[[artifacts/2026-11-14/report]] [[report]] [[artifacts/old/report]]",
        }
    }

    linked_notes = notesSync.getAllNotesLinkedFromIndexNotes(
        index_notes,
        str(tmp_path),
    )

    assert set(linked_notes) == {"artifacts/2026-11-14/report.md", "report.md"}
    assert (
        linked_notes["artifacts/2026-11-14/report.md"]["text"]
        == "Report from artifacts/2026-11-14"
    )
    gist_notes = {
        "artifacts/2026-11-14/report.md": {"gist_link": "https://gist.github.com/new"},
        "report.md": {"gist_link": "https://gist.github.com/root"},
    }
    assert notesSync.wikilinksToGistLinks(
        "[[artifacts/2026-11-14/report|new]] [[report]]", gist_notes
    ) == "[new](https://gist.github.com/new) [report](https://gist.github.com/root)"


def test_gist_scan_excludes_blocked_notes(tmp_path: Path) -> None:
    notes_folder = copy_captured_notes(tmp_path)
    index_notes = notesSync.getAllIndexNotes(str(notes_folder))
    linked_notes = notesSync.getAllNotesLinkedFromIndexNotes(
        index_notes,
        str(notes_folder),
    )
    blocked_note_names = {
        path.name
        for path in notes_folder.glob("*.md")
        if notesSync.has_block_token(
            path.read_text(encoding="utf-8", errors="ignore")
        )
    }

    assert blocked_note_names
    assert blocked_note_names.isdisjoint(index_notes | linked_notes)


def test_blocked_note_cleanup_deletes_real_gist_and_clears_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes_folder = copy_captured_notes(tmp_path)
    blocked_note_path = notes_folder / "polymarket-index.md"
    published_metadata = notesSync.load_note(
        notes_folder / "root-index.md"
    ).metadata
    copied_note = notesSync.load_note(blocked_note_path)
    copied_note.metadata["gist_url"] = published_metadata["gist_url"]
    copied_note.metadata["live"] = published_metadata["live"]
    notesSync.frontmatter.dump(copied_note, blocked_note_path)
    deleted_gist_urls = []
    monkeypatch.setattr(notesSync, "delete_gist", deleted_gist_urls.append)

    note_gists = notesSync.delete_blocked_note_gists(str(notes_folder), {})
    notesSync.delete_blocked_note_gists(str(notes_folder), note_gists)

    cleaned_metadata = notesSync.load_note(blocked_note_path).metadata
    assert deleted_gist_urls == [published_metadata["gist_url"]]
    assert "gist_url" not in cleaned_metadata
    assert "live" not in cleaned_metadata


def test_blocked_note_cleanup_deletes_recorded_gist_when_frontmatter_was_lost(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes_folder = copy_captured_notes(tmp_path)
    published_gist_url = notesSync.load_note(notes_folder / "root-index.md").metadata[
        "gist_url"
    ]
    published_gist_id = notesSync.gist_id_from_url(published_gist_url)
    deleted_gist_urls = []
    monkeypatch.setattr(notesSync, "delete_gist", deleted_gist_urls.append)

    note_gists = notesSync.delete_blocked_note_gists(
        str(notes_folder),
        {"polymarket-index.md": published_gist_id, "root-index.md": "unrelated"},
    )

    assert deleted_gist_urls == [published_gist_url]
    assert note_gists == {"root-index.md": "unrelated"}


class RecordingGistApi:
    def __init__(self) -> None:
        self.writes: list[tuple[str, str | None, str]] = []

    def write(self, text, name, guid=None, gist_id=None):
        written_gist_id = gist_id or uuid.uuid4().hex
        self.writes.append((name, gist_id, text))
        return notesSync.GIST_URL_PREFIX + written_gist_id

    def created_gist_names(self) -> list[str]:
        return [name for name, gist_id, _ in self.writes if gist_id is None]


def unblock_captured_linked_note(notes_folder: Path) -> Path:
    # root-index links polymarket-index, which the capture blocks; unblocking it makes it a linked synced note.
    linked_note_path = notes_folder / "polymarket-index.md"
    linked_note_path.write_text(
        linked_note_path.read_text(encoding="utf-8").replace("#block\n", ""),
        encoding="utf-8",
    )
    return linked_note_path


def regenerate_without_frontmatter(note_path: Path) -> None:
    # Generators such as the spending report rewrite the whole note from scratch.
    body = notesSync.load_note(note_path).content
    note_path.write_text(body.split("# -- SCRATCHPAD")[0].rstrip() + "\n", encoding="utf-8")


def test_regenerated_linked_note_keeps_its_gist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes_folder = copy_captured_notes(tmp_path)
    linked_note_path = unblock_captured_linked_note(notes_folder)
    note_gists_path = tmp_path / "note-gists.json"
    gist_api = RecordingGistApi()
    monkeypatch.setattr(notesSync, "writeGist", gist_api.write)

    notesSync.process_markdown_files(str(notes_folder), note_gists_path)
    first_gist_url = notesSync.load_note(linked_note_path).metadata["gist_url"]
    regenerate_without_frontmatter(linked_note_path)
    gist_api.writes.clear()
    notesSync.process_markdown_files(str(notes_folder), note_gists_path)

    restored_metadata = notesSync.load_note(linked_note_path).metadata
    assert gist_api.created_gist_names() == []
    assert restored_metadata["gist_url"] == first_gist_url
    assert restored_metadata["live"] is True
    root_index_text = next(text for name, _, text in gist_api.writes if name == "root-index")
    assert f"[polymarket-index]({first_gist_url})" in root_index_text
    assert notesSync.load_note_gists(note_gists_path)["polymarket-index.md"] == (
        notesSync.gist_id_from_url(first_gist_url)
    )


def test_deleted_and_recreated_note_reuses_its_gist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes_folder = copy_captured_notes(tmp_path)
    linked_note_path = unblock_captured_linked_note(notes_folder)
    note_gists_path = tmp_path / "note-gists.json"
    gist_api = RecordingGistApi()
    monkeypatch.setattr(notesSync, "writeGist", gist_api.write)

    notesSync.process_markdown_files(str(notes_folder), note_gists_path)
    first_gist_url = notesSync.load_note(linked_note_path).metadata["gist_url"]
    recreated_body = notesSync.load_note(linked_note_path).content
    linked_note_path.unlink()
    notesSync.process_markdown_files(str(notes_folder), note_gists_path)
    linked_note_path.write_text(recreated_body, encoding="utf-8")
    notesSync.process_markdown_files(str(notes_folder), note_gists_path)

    assert gist_api.created_gist_names() == ["polymarket-index"]
    assert notesSync.load_note(linked_note_path).metadata["gist_url"] == first_gist_url


def test_renamed_note_keeps_its_gist_and_old_path_releases_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes_folder = copy_captured_notes(tmp_path)
    note_gists_path = tmp_path / "note-gists.json"
    gist_api = RecordingGistApi()
    monkeypatch.setattr(notesSync, "writeGist", gist_api.write)
    published_gist_id = notesSync.gist_id_from_url(
        notesSync.load_note(notes_folder / "root-index.md").metadata["gist_url"]
    )

    notesSync.process_markdown_files(str(notes_folder), note_gists_path)
    renamed_body = notesSync.load_note(notes_folder / "root-index.md").content
    (notes_folder / "root-index.md").rename(notes_folder / "renamed-index.md")
    # A new note at the old path is processed in the same run as the renamed note.
    (notes_folder / "root-index.md").write_text(renamed_body, encoding="utf-8")
    notesSync.process_markdown_files(str(notes_folder), note_gists_path)

    note_gists = notesSync.load_note_gists(note_gists_path)
    assert note_gists["renamed-index.md"] == published_gist_id
    assert note_gists["root-index.md"] != published_gist_id
    assert gist_api.created_gist_names() == ["root-index"]


def test_note_gists_record_is_private(tmp_path: Path) -> None:
    note_gists_path = tmp_path / "data/note-gists.json"

    notesSync.save_note_gists(note_gists_path, {"root-index.md": "gist"})

    assert notesSync.load_note_gists(note_gists_path) == {"root-index.md": "gist"}
    assert note_gists_path.stat().st_mode & 0o777 == 0o600


def test_teleport_lookup_ignores_subdirectories(tmp_path: Path) -> None:
    notes_folder = copy_captured_notes(tmp_path)
    nested_folder = notes_folder / ".agents/skills/example"
    nested_folder.mkdir(parents=True)
    shutil.copy2(
        notes_folder / "root-index.md",
        nested_folder / "SKILL.md",
    )

    markdown_paths = teleportWikilinks.get_all_markdown_files(str(notes_folder))

    assert {Path(path).name for path in markdown_paths} == {
        "polymarket-index.md",
        "root-index.md",
    }
    assert all(Path(path).parent == notes_folder for path in markdown_paths)
    assert teleportWikilinks.find_file_by_name(str(notes_folder), "SKILL.md") is None


def test_notes_repository_lock_skips_existing_writer(tmp_path: Path) -> None:
    notes_folder = tmp_path / "notes"
    git_folder = notes_folder / ".git"
    git_folder.mkdir(parents=True)
    lock_path = git_folder / "git_auto_commit.lock"
    lock_checked = threading.Event()
    lock_acquired = None

    def acquire_lock() -> None:
        nonlocal lock_acquired
        with notesSync.try_notes_repository_lock(notes_folder) as acquired:
            lock_acquired = acquired
            lock_checked.set()

    with lock_path.open("a") as existing_lock:
        fcntl.flock(existing_lock, fcntl.LOCK_EX)
        lock_thread = threading.Thread(target=acquire_lock)
        lock_thread.start()
        assert lock_checked.wait(timeout=1)
        assert lock_acquired is False

    lock_thread.join(timeout=1)
    assert not lock_thread.is_alive()

    with notesSync.try_notes_repository_lock(notes_folder) as acquired:
        assert acquired is True


def test_main_skips_processing_when_notes_repository_is_locked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes_folder = tmp_path / "notes"
    git_folder = notes_folder / ".git"
    git_folder.mkdir(parents=True)
    lock_path = git_folder / "git_auto_commit.lock"
    processing_calls = []

    monkeypatch.setattr(
        notesSync,
        "getConfig",
        lambda: {"notesFolder": str(notes_folder)},
    )
    monkeypatch.setattr(
        notesSync,
        "create_backlinks",
        lambda directory: processing_calls.append(("backlinks", directory)),
    )
    monkeypatch.setattr(
        notesSync,
        "process_markdown_files",
        lambda directory, note_gists_path: processing_calls.append(
            ("gists", directory)
        ),
    )

    with lock_path.open("a") as existing_lock:
        fcntl.flock(existing_lock, fcntl.LOCK_EX)
        notesSync.main()

    assert processing_calls == []
    assert "Skipping Gist sync" in capsys.readouterr().out
