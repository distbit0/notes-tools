# Decision Log

## Message importers have time limits

- Date: 2026-11-29
- Decision: the runner stops each importer after 300 s (`SCHEDULED_CODEX_MESSAGE_PULL_TIMEOUT_SECONDS`), and the Telegram importer fails if `client.connect()` has not finished within 90 s. Both failures go through the runner's normal failure logging. A failed Telegram run does not save its cursor state, so the next run picks up the same messages.
- Rationale: Telethon (1.44 to 1.46 at least) sets its clock offset from the first server message on each connection, which is the `bad_server_salt` reply every fresh connection gets. On a slow, lossy link that reply can arrive tens of seconds late, the offset goes that far negative, and every later reply is dropped as "Server sent a very new message". Telethon has no request timeout and starts keepalive pings only after `connect()` returns, so the importer waited forever on a silent socket while holding the runner's locks. Nothing inside Telethon recovers: on 29 Nov the server closed the connection after 41 minutes, Telethon reconnected with the same offset, and it dropped every later message, past `MAX_CONSECUTIVE_IGNORED`, whose `SecurityError` it only logs. Upgrading Telethon does not help, and upstream issue LonamiWebs/Telethon#4406 shows the same stall closed unfixed. Earlier Telegram hangs printed no warnings and left nothing to inspect; the per-importer limit bounds them whatever their cause.
- Rejected: retrying inside a run, because the 15-minute timer already retries and the user ruled out retries that could hide missing data; a unit-level `TimeoutStartSec`, which would kill the runner before it could log the failure.

## Recurring skill jobs run as Claude Desktop tasks

- Date: 2026-11-29
- Decision: no skill job runs through `run_scheduled_codex_skill.sh` any more. Goal advancement moved on 2026-11-27, and the other recurring skill jobs on 2026-11-29. They run as Claude Desktop scheduled tasks under `~/notes/.agents/skills/claude-scheduled-tasks/SKILL.md`, which lists their schedules. The wrapper now only runs the 15-minute message importers. Its Codex job code, cadence and slot logic, Infolio preselection and todo-kickoff wiring were removed; recover them from Git history if Codex scheduling is wanted again.
- Rationale: the user reviews from the Claude app and phone and doesn't want to edit feedback files. Desktop tasks run only while the app is open and the laptop is awake, which the user accepted.
- Leftovers: the disabled `scheduled-codex-skills@*.timer` units and their service remain in `~/.config/systemd/user` (managed by chezmoi). `start_random_todo.py` remains for manual use. The `daily-goal-advancement` Codex profile is unused.

## Message reply drafting

- Date: 2026-07-28
- Decision: keep the 15-minute unified message pulls active, but do not automatically run `scheduled-draft-message-replies` after them.
- Scope: retain the drafting skill for explicit manual invocation only, with implicit invocation disabled.
- Rationale: message ingestion and reply drafting are separate choices. Frequent notification capture should not itself authorize generated replies.
