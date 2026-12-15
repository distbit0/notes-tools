# notes-tools

Personal automation for capturing messages and ideas into a Markdown notes vault, maintaining that vault, and publishing selected material. Each standalone tool keeps its own `uv` environment; the root project supplies dependencies for `notes/` and `automation/`.

## Scripts

The tables cover runnable entry points. The remaining Python and JavaScript files are supporting modules.

### `notes/`

| Script | Purpose |
| --- | --- |
| `auth_telegram_notifs.py` | Interactively creates or refreshes the Telegram session used by the notification importer. |
| `chatgpt_convos_to_notes.mjs` | Exports active ChatGPT conversations into the local append-only archive. |
| `discord_notifs_to_notes.py` | Contains the Discord DM and mention importer, which also appends both sides of one-to-one DMs to the private DM ledger (`dm_ledger.py`); its runtime switch is currently off. |
| `github_notifs_to_notes.py` | Saves unread GitHub notifications to the notes inbox, keeping only the latest entry per thread, then marks them read. |
| `migrate_note_frontmatter_directives.py` | Moves legacy note directives into YAML frontmatter and removes obsolete todo blocks. |
| `normalize_markdown_filenames.py` | Renames Markdown files to stable slugs and updates affected wikilinks. |
| `open_chatgpt_conversations_in_brave.mjs` | Writes the qualifying URLs from its initial full scan oldest-first to a text file, then directly opens qualifying conversations from later incremental scans in Brave. Conversations still pending in the initial queue remain manual. An interrupted initial run can be recovered from an exact-title manifest in its state directory. |
| `select_germane_articles.py` | Picks the best-aligned unread Germane articles a job has not read yet (view ranking, then a tag's raw score, then newest), at most `topicCapPerBatch` per topic tag, saves each one's Lineate text, and records them in the job's seen file. |
| `signal_notifs_to_notes.py` | Captures queued Signal envelopes through the archiving `signal_receive_capture.py`, then turns every unprocessed archive (including other agents' captures) into notes and desktop notifications for unread DMs, small unmuted groups, and mentions or replies. Also appends both sides of every DM, read or not, and the user's own group messages to the private DM ledger (`dm_ledger.py`). |
| `slack_notifs_to_notes.py` | Saves unread Slack DMs, unmuted group DMs, unread @-mentions (of the user or a user group, also in public channels the user hasn't joined), people's unread replies in threads the user follows, and the other Activity items Slack badges (channel and Slack Connect invitations, Lists, reminders), from the workspace named by `SLACK_WORKSPACE_DOMAIN` in `.env` as notes and desktop notifications, reading as the web client signed in through Brave, without changing read state. Also appends both sides of every one-to-one human DM, read or not, and the user's own messages in channels and group DMs (found by search), to the private DM ledger (`dm_ledger.py`). |
| `social_notifs_to_notes.py` | Collects X (mentions, legacy DMs and encrypted X Chat messages), LessWrong, and EthResearch notifications into the notes inbox, keeping only the latest entry per DM or private-message conversation. Also appends both sides of one-to-one X DMs and the user's own X group DM messages to the private DM ledger (`dm_ledger.py`); encrypted X Chat messages are recorded without text. |
| `telegram_notifs_to_notes.py` | Saves unread Telegram DMs, mentions, and selected small-group messages as notes and desktop notifications. Also appends both sides of every non-bot DM, read or not, and the user's own messages in groups that can notify, to the private DM ledger (`dm_ledger.py`), and appends a message again when its text is edited. |
| `whatsapp_dm_ledger.py` | Syncs WhatsApp through the linked `wacli` client (`sync --once`, quiet presence), then reads with `wacli --read-only` and appends both sides of every one-to-one DM, read or not, to the private DM ledger (`dm_ledger.py`). It never sends; `/home/pimania/dev/misc/messaging/wacli_relink.py` re-links `wacli` by QR scan. |

### `automation/`

| Script | Purpose |
| --- | --- |
| `run_scheduled_codex_skill.sh` | Runs the message importers for the 15-minute timer, with locking, a time limit per importer, and logs. Recurring skill jobs run as Claude Desktop scheduled tasks instead. |
| `strip_context_frontmatter_fields.py` | Removes publishing-only `gist_url` and `live` fields from context-note frontmatter. |

### Standalone tools

| Script | Purpose |
| --- | --- |
| `autoBlogPost/main.py` | Converts marked notes into Jekyll posts, maintains post frontmatter and links, and commits the blog update. |
| `autoBlogPost/invertBlockquotes.py` | Normalizes nested blockquote conversations for blog publication. |
| `autoBlogPost/run.sh` | Runs the blog publisher from its project directory. |
| `gitWordCountHistory/src/main.py` | Samples Git history and plots Markdown word and file counts over time. |
| `inoreader_blog_import/src/blog_import.py` | Subscribes Inoreader to the blogs, channels and podcasts in `blogs-to-follow.md` (Inoreader's feed search first, a web feed only as a last resort) and removes each handled line; daily systemd timer. |
| `integrate_notes/src/integrate_notes.py` | Uses an LLM to integrate scratchpad material into one note or all notes marked for continuous organization. |
| `integrate_notes/src/integrate_notes_spec.py` | Runs the alternative repository-exploration and edit-based scratchpad integration flow. |
| `prioritise_habits/src/main.py` | Prioritizes due habits from local history and delivers scheduled prompts to notes, desktop notifications, or audio. |
| `pull_memos/pullTempNotes.py` | Imports Google Keep notes and transcribed voice captures, routing text and URLs to their configured destinations. |
| `pull_memos/reauth_keep.py` | Refreshes the local Google Keep master token used by the importer. |
| `qmd_index/systemd/qmd-index.timer` | Hourly refresh of the [qmd](https://github.com/tobi/qmd) keyword and vector index of the notes vault, which agents search as the vault's `AGENTS.md` describes. Hidden folders (`.claude/`, `.agents/`) are not indexed. Link both units into `~/.config/systemd/user/` and enable the timer. |
| `syncToGist/bookmarksSync.py` | Publishes browser bookmark folders marked `SHARE` as Gists and builds a Gist index. |
| `syncToGist/notesSync.py` | Publishes notes marked `#share` and their linked notes as interconnected Gists. |
| `syncToGist/teleportWikilinks.py` | Replaces specially marked wikilinks with backlinks in the linked notes. |
| `zk_indexer/src/main.py` | Finds notes absent from index notes, links the ones Claude or Codex sessions created from an agent notes index, alerts on the rest in the notes inbox, and tags index files. |

## Running

Run root tools from this directory with `uv run --env-file .env python notes/<script>.py`. Run a standalone tool from its own directory so its configuration, `.env`, and lockfile remain authoritative. Credentials, personal data, logs, caches, and runtime state stay local and are ignored by Git.
