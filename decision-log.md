# Decision Log

## qmd indexes the vault for agents' search by meaning

- On 10 Dec 2026 the user had agents search the vault with qmd (https://github.com/tobi/qmd), already installed through bun, whose index had gone untouched for 224 days. `qmd_index/systemd/` refreshes it hourly. qmd skips every path with a dot-prefixed part, so `.claude/` (thousands of worktree copies) and `.agents/` stay out without an ignore rule.
- qmd stays at 2.1.0: `bun install -g @tobilu/qmd@2.9.0` fails because `better-sqlite3`'s install script needs `node-gyp`, which isn't installed. 2.1.0 has every command the vault uses.
- In 2.1.0, `qmd vsearch` and a plain `qmd query` first rewrite the query with a 1.7 GB local model, and `query` then reranks with a 0.6 B one; on 10 Dec the first `vsearch` sat for minutes downloading the rewrite model. A typed query with `--no-rerank` (`qmd query $'lex: …\nvec: …' --no-rerank`) skips both and loads only the 300 MB embedding model, answering in about 4 s, so the vault's `AGENTS.md` makes that the default.

## Inoreader blog import finds feeds with Inoreader's search; web feeds are a last resort

- Date: 2026-12-10
- Decision (user correction, 2026-12-10): always try Inoreader's own feed search ("Add feed" box) first, and make an Inoreader web feed only when no feed exists; web feeds should rarely be needed. The script's own feed discovery sits between the two as a fallback.
- Exception: YouTube channels (and Invidious mirrors' `/channel/UC…` URLs), Apple Podcasts shows and Medium publications take their feed from the URL. Inoreader's search returned other channels' feeds for an Invidious channel and Apple's keynote podcasts for an Apple Podcasts show. Search suggestions are also checked to belong to the listed site and to still have posts: it suggested a dead Oaktree feed (404) and an empty Jekyll feed.
- Inoreader's API cannot search for feeds or create web feeds, and its OPML import adds nothing (Germane's decision log). The search (`xjxfun=build_searcher_content`) and web feeds (`/webfeeder/api/scrape`, then `xjxfun=page2rss` with the chosen group) are the web app's undocumented calls, made with Brave's Inoreader cookies, as the Slack importer does. A web feed takes the first detected group that has 3 or more mostly same-site links and isn't navigation.
- The import has its own read-write OAuth token (same Inoreader app as Germane, separate token file). Authorizing it left Germane's read-only token working. Both share the app's daily limit of 100 reads and 100 writes.
- Write responses (`subscription/edit`) don't carry the `X-Reader-Zone2-Usage` header, so the script counts its own writes. Inoreader didn't enforce the write limit at exactly 100: on 10 Dec the first real run made about 130 writes before a 429, which used up the day's writes for Germane too. New subscriptions and web feeds go into the "To sort" folder; the web app files web feeds at the top level, so the script moves them later and keeps the ones it couldn't move yet in `unfiled-web-feeds.json`.
- Gotcha: signed out, Inoreader's web app answers every xajax call with "no request processor found with this name", the same as for a function that doesn't exist, and its home page still returns 200. On 21 Dec 2026 this was misread as Inoreader having renamed the search call while Brave was simply signed out. Only a signed-in page settles it: `/search/feeds` redirects to `/login` when signed out, which is what the script checks after a refused call. To see whether the calls themselves changed, read the web app's scripts, which are public: `/include/site_js/searcher.js` (feed search) and `/dist/main.js` (web feeds). Version 14.15 still makes both calls as the script does.
- Lines that point at blogs rather than being one ("blogs mentioned here: <url>", X posts, images) need judgment, so the script annotates them instead of guessing; the timer job runs no LLM.

## Slack is read as the web client signed in through Brave

- Date: 2026-12-04
- Decision: `slack_notifs_to_notes.py` sends Brave's slack.com `d` cookie with the web client's `xoxc-` token, which every signed-in workspace page embeds. Each run fetches the token afresh from `/customize/emoji`, so nothing is stored. The workspace subdomain is in the ignored `.env`, not `config.json`, because this repository is public. Rejected: a Slack app with a user OAuth token, because creating one is visible to the workspace's admins and may need their approval.
- Gotchas: `/ssb/redirect` also embeds the token but mints a desktop-app magic-login link on every load, so it is not used. The token works only with the `d` cookie. Brave caps that cookie at 180 days (see below), and it is not yet known whether Slack renews it. Workspace admins can also shorten sessions. Signing out of Slack in Brave ends access; the importer then fails, asking for a sign-in.
- Unread state is Slack's own and is only read, never set: `client.counts` gives each DM's `last_read`, and `activity.feed` marks each mention `is_unread`, including mentions in thread replies, which conversation history omits, and each followed thread with unread replies (a `thread_v2` bundle with `min_unread_ts`). Both methods are undocumented web-client calls, so a Slack change breaks the pull visibly.
- Scope: everything Slack notifies or badges by default, less @channel/@here and anything from bots: human one-to-one DMs, unmuted group DMs, mentions of the user or a user group (also in public channels the user hasn't joined), people's replies in threads the user follows, and the other Activity items Slack's web client counts in its badge (channel and Slack Connect invitations, Lists, reminders, keyword hits and the like, as `ACTIVITY_ALERT_TYPES` lists them). Reactions stay out: Slack shows them in Activity but never badges or notifies them (its notification help, and its client's badge code). On 10 Dec 2026 the workspace's notification prefs were Slack's defaults with no keywords, and the activity feed showed followed-thread replies as the only default notifications the importer had missed (three since 4 Dec); the rest were added the same day although none had occurred yet.
- Gotchas: which Activity kinds count in the badge depends on Slack experiments; this account's assignments (`experiments.getByUser`, read-only) were checked on 10 Dec 2026, which is why `team_joiner_invite` and the Lists approval kinds are left out. Mentions in unjoined public channels are read like `at_user`, an item shape taken from two open-source Slack clients because none had occurred; a different shape fails the run visibly. The other badged kinds are notified only as what they are, from the `key`, `feed_ts` and type every item carries, plus the message link when the item names one, because most of their shapes are unknown. To test this path live without involving anyone, set a Later reminder due in a minute or two on one of the user's own messages (`saved.add` with `item_type=message`, `item_id`, `ts`, `date_due`), let a run pick up its `saved_reminder` item, then remove it with `saved.delete` and drop the test inbox line (done on 10 Dec 2026).

## Browser logins for social pulls lapse after 180 days

- Date: 2026-11-30
- Finding: Brave keeps no cookie longer than 180 days, whatever the site asks for (no cookie in the Default profile outlives that). LessWrong asks for 10 years but gets 180 days. Neither LessWrong nor X renews its login cookie while you stay signed in (X's `auth_token` was last set at the June sign-in), so the X, LessWrong and EthResearch pulls, which reuse Brave's logins, lose them about six months after each sign-in. EthResearch's login cookie lasts 60 days. LessWrong's pulls failed for six days from 24 Nov 2026 without anyone noticing, most likely because its login reached this limit.
- Decision: each collector warns, in its log and with one persistent desktop alert (Dunst stacks the repeats), from 7 days before its login cookie expires. A signed-out LessWrong raises a sign-in request and alerts. No collector skips its source or advances its cursor while signed out.
- Constraint: an agent cannot sign in on its own. Brave keeps no LessWrong password, and LessWrong's "Log in with Google" attaches to the account with the same email or else creates a new account.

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
