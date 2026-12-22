# Decision Log

## Commit effects at their real dependency boundary

- Plain Keep text and processed audio commit early so a slow URL conversion cannot block ordinary capture. Processed audio is trashed in the same commit boundary as its written note.
- URL-only Keep notes enter the capture ledger, which is what makes them eligible for trashing, only after Lineate conversion and any required opened-URL logging succeed. Infolio-bound URLs use Lineate's launcher so its destination environment and ingestion contract apply.
- Overlapping runs are prevented by a non-blocking file lock rather than an early Keep sync, which would commit source state before dependent effects finish.

## Keep notes can change after capture

- A note is saved by the first run that sees it, with no wait; the user chose this over delaying capture. `logs/keep_capture_ledger.json` maps note id to saved text until Keep purges the note, and every run swaps the saved text for any newer version in place, whether the note is active or trashed.
- Only trashing waits for `keepNoteQuietPeriodSeconds` without an update. The wait adds no inbox latency and avoids trashing a note under an open phone editor, whose behaviour is untested; 0 trashes on first sight. Blank notes wait too, since a new note is blank before it is typed.
- Trashed does not mean final. On real notes, Keep accepted an edit to a trashed note, and an edit from a client that had not seen the trash untrashed the note, so an active note in the ledger is not new. An edit that races a trash leaves `edited == updated == trashed`.
- If the saved text has left the file, the edit is appended rather than dropped, so an edited note can reappear after triage. An edit goes to the file its current text routes to, so adding a prefix after capture leaves the old text in the inbox. Edits never re-run Lineate.
- The quiet check reads `timestamps.updated`: it is never older than `edited` and never missing. The text-child `ListItem` timestamps are placeholders and cannot date an edit.
- `authenticate_keep` is the only pull, so it runs after audio. Pulling first left a 102s median and 268s maximum gap between snapshot and commit across a 15-day log, and edits in that gap were trashed unsaved.
- Notes titled in `keepNotesNeverImportedTitles` are never imported or trashed, because the user keeps them in Keep on purpose (for example "Calls and replies", a list note shown as a phone widget, added 22 Dec 2026). A kept note that becomes blank is still trashed.
- Inbox triage rewrites the "Calls and replies" list every run with `calls_list.py` (user, 22 Dec 2026: Q10). The user ticks, adds and deletes lines on the phone, so `write` records what triage last wrote in `~/.local/share/notes-tools/calls-list-last-written.json` and `read` reports ticked lines and the lines the user added or deleted since; triage treats a ticked or deleted line as done and keeps a line the user added. `write` gives explicit sort values because gkeepapi otherwise orders new items randomly.

## Long recordings

- Every recording goes through one ffmpeg split, whatever its length, because pydub holds decoded audio in memory and the old crop silently discarded everything after 1100 seconds. Cuts are at fixed times: the long recordings examined had almost no silence to cut at, so a word can be lost at a boundary. Chunk transcripts are joined with paragraph breaks, so a sentence can break there too.
- Chunks are 5 minutes because `gpt-4o-transcribe` stops after 2,000 output tokens. With 1100-second chunks, every busy stretch of the November 2026 backlog was cut off mid-sentence at about 8,000 characters, with no error. The shorter chunks mean more boundary cuts. A chunk that still reaches the limit gets a visible marker and an error log, not a retry, since a retry would re-bill the same truncated chunk every 3 minutes.
- Silence or noise can make the model repeat a phrase hundreds of times ("it's not working" in recording 225).
- Chunk transcripts stay in `logs/audio_transcripts/<file hash>/` until the text is saved, because a retry every 3 minutes would otherwise re-bill finished chunks. The processed hash is recorded only after that write; recording it first let a crash trash audio whose text was never saved.
- Transcripts over `maxInboxTranscriptChars` go to their own `voice-transcript-*.md` note with only a link in the inbox. `inbox-index` is `#share`d to a gist and read whole by agents, and a long recording may hold other people's speech, so no preview goes there either. The note itself starts with `#block`, because syncToGist also publishes every note a shared note links to; without it the November 2026 transcripts landed in secret gists.
- The split chunks are kept in `logs/audio_transcripts/<file hash>/chunks/` until the text is saved, so a retry never re-encodes the recording. Re-splitting about 1 GB of stuck recordings every 3 minutes while uploads failed kept the laptop hot for hours with the lid closed. The cost is disk space for the chunks of unfinished recordings.
- A rejected API key or an unreachable OpenAI stops the audio batch, since every remaining file would fail the same way after its own slow split. Audio runs before Keep, so this also stops a bad key or a dropped network from delaying note capture.
- `gpt-4o-transcribe` shuts down on 2027-02-26; `gpt-transcribe` replaces it at $0.0045 rather than $0.006 a minute. The user chose to clear the November 2026 backlog on `gpt-4o-transcribe`, so the switch is still due. It is priced per minute rather than per token, so its responses may not report `usage.output_tokens`; recheck the output-limit check and the chunk length when switching.

## Capture routing

- Leading `qq `, `ff `, and URL-only `ii ` markers route to writing ideas, friend ideas, and Infolio respectively before ordinary inbox handling.
- Browser text-fragment URLs are discarded. URL-only Lineate work has a persisted finite retry count; exhaustion writes the real raw Keep text to notes and trashes the source instead of looping forever.
- An inbox note's title becomes its first line. Until 30 Nov 2026 the title was dropped, so a note with only a title was recorded as captured and trashed with nothing saved. A note that yields no text, such as one holding only a text-fragment URL, now stays in Keep with a logged warning. URL-only notes still drop their title.
- Each note or transcript goes into the inbox as one Markdown list item: `- ` before its first line and 4 spaces before each continuation line (the user asked on 30 Nov 2026 for every inbox addition to start with `- `). The writing and friends indexes get the text unchanged. The capture ledger keeps the unwrapped text and an edit finds its item by wrapping the saved text again, so comparing wrapped text would make every ledger note look edited. Notes captured before the change are unwrapped in the file, so an edit to one is appended rather than replaced.
- `writeToFile` drops only added lines that repeat or begin another line, never lines already in the file. Its whole-file pass from April 2024 also dropped an existing line that a new one extended, to replace a note captured while still being typed in Keep; the capture ledger's in-place edits now do that. Once inbox additions became `- ` items, that pass deleted triaged items a new memo extended and orphaned their sub-notes.

## Credentials

- `OPENAI_API_KEY` is not in `pull_memos/.env`. Cron's `BASH_ENV` (`~/.bash_aliases`) sources `~/.bash_api_keys`, which sets it for every cron job, so a replacement key goes there. The `--env-file .env` only supplies the Keep credentials.
- A working key resumes the whole stuck backlog on the next 3-minute run, so check the backlog's cost before installing one.
