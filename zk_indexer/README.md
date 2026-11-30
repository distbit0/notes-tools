# Zettelkasten Indexer

This script helps manage a Zettelkasten note collection by performing several key operations.

## Features

1.  **Load Configuration**: Reads the path to your Zettelkasten note collection from a `config.json` file.
2.  **List Markdown Files**: Identifies all `.md` files within the specified Zettelkasten directory.
3.  **Wikilink Extraction**: Parses markdown files to find and extract `[[wikilinks]]`.
4.  **Note Normalization**: Normalizes note names, typically by removing the `.md` extension, to ensure consistent referencing.
5.  **Identify Unindexed Notes**: Compares the set of all top-level notes with those linked from any `*index.md` file. Each newly unindexed note gets a `- note not in any index note: [[note]]` line appended to `inbox-index.md`. That line is itself an index link, so a note is reported once. Generated `msg - ` notes are ignored.
6.  **Index Agent-Created Notes**: Before reporting, `src/agent_notes.py` checks whether a Claude Code or Codex session created each unindexed note, and links those notes from the configured agent notes index instead of reporting them. See below.
7.  **Tag Index Files**: Ensures that all files ending with `index.md` are tagged with `#index`. The tag is added after any YAML frontmatter if present, or at the beginning of the file otherwise.

## How it Works

The script (`src/main.py`) orchestrates these tasks:

-   **`load_zettelkasten_path()`**: Retrieves the Zettelkasten directory path from `config.json`.
-   **`list_md_files_in_zettelkasten()`**: Scans the Zettelkasten directory for markdown files.
-   **`normalize_note_name()`**: Standardizes note filenames (e.g., `My Note.md` becomes `My Note`).
-   **`extract_wikilinks_from_content()`**: Uses regular expressions to find all wikilinks within a given markdown string.
-   **`main()`**: The main function that:
    -   Initializes logging.
    -   Loads the Zettelkasten path.
    -   Lists all markdown notes and derives a set of all unique note names.
    -   Identifies `*index.md` files.
    -   Extracts all wikilinks from these index files.
    -   Determines which notes are not referenced in any index file, links the agent-created ones from the agent notes index, and appends an alert line for each of the rest to `inbox-index.md`.
    -   Checks each `*index.md` file and adds an `#index` tag if it's not already present, placing it appropriately after frontmatter or at the start of the file.

## Agent-created notes

Claude Code and Codex sessions report the notes they create to the user themselves, so `src/agent_notes.py` keeps those notes out of the unindexed alerts. For each unindexed note it:

-   finds where the note's current Git lifetime began, following renames, so a note an agent wrote under `artifacts/` and someone later moved to the vault root still counts; an uncommitted note may also be an uncommitted move of a tracked file with the same name;
-   searches Claude Code transcripts (`~/.claude/projects`, including subagents) and Codex session logs (`~/.codex/sessions`) with `rg` for records of a session creating that original path: Claude `Write` results of type `create`, Codex patch results and file-change items that add the file, and shell commands that write it with `>`, `tee` or `cp`; paths in vault worktrees under `.claude/worktrees/` count as vault paths;
-   accepts a record only if Git shows that path absent when the record was written and its next add is the one that began the note's lifetime, which rejects agents overwriting an existing note and names reused after a deletion.

Matching notes are appended to the agent notes index as `- [[note]] (claude|codex, creation date)`. Appends (`>>`), in-place edits and moves never count as creation, and a note an agent writes through a program it runs (for example a Python script) is not detected, so it is still reported. If detection raises an error, every unindexed note is reported as before and the error goes to the configured desktop error logger.

## Dependencies

-   `loguru`: For enhanced logging.
-   `rg` (ripgrep) and `git` on `PATH`.

## Configuration

`config.json` in the project root is local and ignored by Git:

```json
{
  "zettelkasten_folder_path": "/path/to/your/zettelkasten_notes",
  "agent_notes_index_file_name": "agent-notes-index.md",
  "desktop_error_logger": "/path/to/log_desktop_error.sh"
}
```

`agent_notes_index_file_name` is a top-level index note that some other index links to. `desktop_error_logger` is called as `SOURCE PRODUCER_PATH TITLE MESSAGE`.

## Tests

```bash
uv run pytest tests
```

## Usage

To run the script:

```bash
# Ensure you have Python installed and are in the project's root directory
# Install dependencies (if you have a requirements.txt):
# uv pip install -r requirements.txt

# Run the script:
uv run src/main.py