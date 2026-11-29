# Decision Log

## LessWrong sign-out needs the user

- Date: 2026-11-30
- Finding: LessWrong's `loginToken` cookie lasts 10 years and its server-side token 100 years, and the server only deletes the cookie on an explicit logout. A `currentUser: null` reply therefore means Brave was logged out, not that a session expired. Brave stayed logged out from 24 Nov for six days without anyone noticing.
- Decision: the importer reports that state as a sign-in request naming the site and sends one persistent desktop alert (Dunst stacks the repeats). It does not skip LessWrong or advance its cursor.
- Constraint: an agent cannot sign in on its own. Brave keeps no LessWrong password, and "Log in with Google" attaches to the account with the same email or else creates a new account. Use it only once the user confirms it is linked.

## Agent-created notes are identified from session logs

- Date: 2026-11-29
- Decision: `zk_indexer` treats a note as agent-created only when a Claude Code transcript or Codex session log records a session creating the path where the note's Git lifetime began; it links such notes from an agent notes index instead of alerting.
- Rationale: the user is told about agent-created notes by the sessions themselves. The vault's 20-minute auto-commit commits agent files without attribution, so commit metadata cannot tell them apart from the user's notes. Following Git renames is required because many agent notes are written under `artifacts/` and later moved to the vault root; on 29 Nov these were about a third of the detected notes.
- Constraints: a user note must never be hidden, so detection prefers missing an agent note (which only produces an alert) over guessing. Shell creation counts only for `>`, `tee` and `cp`, and only when Git shows the path absent at that time. A detection error reports every unindexed note and logs to the desktop error log, rather than stopping alerts.

## Public repository data boundary

- Date: 2026-07-14
- Decision: keep user-specific tool configuration, habit definitions and history, and privacy-sensitive test fixtures as ignored local files; load the phone automation capability from the project-local environment file.
- Rationale: the repository can expose reusable code without publishing personal runtime data or identity-specific machine paths.
- Constraints: preserve existing local file locations and behavior, resolve home-relative paths dynamically, and use a fresh public Git history so removed data is not retained in earlier commits.

## Notes tooling consolidation

- Date: 2026-07-12
- Decision: consolidate notes and notes-skill tooling under `~/dev/notes-tools`, while retaining independent subprojects and dependency environments.
- Rationale: keep related automation discoverable in one private repository without coupling unrelated runtimes.
- Constraints: migrate every active external caller, preserve current working-tree data, do not add old-path compatibility wrappers, and keep secrets and runtime state untracked.
