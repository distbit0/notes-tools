# Decision Log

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
