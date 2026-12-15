# Decision Log

## 2026-11-30: Germane article selection for the insight search

- The old Infolio selector sampled 10 of the top 30 and kept returning the same articles. The cause is that Germane's `all` view score saturates: its liked/read multiplier is clamped at 10, so all 1,244 unread articles scored exactly 10. The order was then the RPC's arbitrary row order.
- `select_germane_articles.py` keeps the view score as the primary key (the user's own gates and adjustments), breaks ties by the raw `novelty` tag score and then by newest import, and skips articles listed in the job's seen file, which lives in the notes repo beside the skill.
- Batches are capped per topic (user's decision, 10 Dec 2026). The view ranks whole topics above others, so two straight runs drew 18 of 20 articles from the consciousness cluster. An article's topic is its highest-scoring normal tag other than the rank tag; any new normal tag therefore counts as a topic unless it is the rank tag. The cap is strict: a batch can come up short once the unread queue covers fewer topics.
- Article text comes from Germane's public document endpoint (`/functions/v1/api/public/l/<id>`), the same source the `/l/` pages render. Listing the queue still uses service-role PostgREST, because the edge API lists views only for a signed-in user's token.
- PostgREST returns at most 1,000 rows per request and ignores the `Range` header on POST RPC calls, so paging uses `limit`/`offset` with a stable `order`.

## 2026-07-17: Bound ChatGPT backend request volume

- The separate 15-minute pending-conversation scan was removed after it repeatedly scanned roughly 1,600 conversations and triggered sustained HTTP 429 responses.
- The Brave opener runs every four hours. Archive export remains at 03:00 and 15:00, and uses 100-conversation list pages so it retains complete cutoff coverage with fewer requests.
- All direct ChatGPT backend work shares one client with 10–15 second pacing. A 429 is never retried: it records a shared 24-hour cooldown, terminates the triggering run visibly, and makes later invocations explicit zero-request no-ops until expiry.
- The user chose to retain low-rate access to the unofficial consumer backend. Lower request volume reduces the observed failure mode but does not remove account or terms risk.

## 2026-07-28: Brave history is the conversation-view ledger

- The opener performs one complete active-conversation scan when its dedicated ledger is absent. Each later four-hour run stops normal and per-project pagination at the last fully successful scan watermarks; failed or artificially limited runs never advance them.
- A conversation absent from Brave history qualifies unconditionally; a visited conversation qualifies only when its latest visible assistant message is more than ten minutes newer than its latest Brave visit.
- The grace interval treats a response completed shortly after navigation as viewed. Brave history is the sole open ledger, so clearing or expiring history intentionally makes conversations eligible again.
- The first full scan appends qualifying URLs uniquely and oldest-first to a mode-0600 text file because launching the initial backlog crashed Brave. Later incremental scans open qualifying conversations directly in Brave; queue-only delivery was never intended to be permanent. Conversations that remain in the initial queue are excluded from automatic opening until the user removes their URLs after processing them.
- Until the first full scan succeeds, an exact-title or conversation-URL recovery manifest in the opener state directory preserves URLs from the interrupted browser-opening run without trusting Brave's lossy history. Titles must resolve uniquely against the complete active-conversation list; exact URLs remain valid if a recovered conversation has since become inactive. The manifest is ignored once a successful scan ledger exists.
- The former `open_in_browser` project handoff, interactive-HTML download/open behavior, browser-action state, and pending-inbox integration were removed.

## 2026-07-14: ChatGPT conversation sync schedule

- Sync active ChatGPT conversations into `~/notes/chatgpt-conversations` at 03:00 and 15:00 with a persistent systemd user timer.
- The 15:00 run refreshes the archive before the 16:00 assistant-chat distillation job. The sync's existing twice-daily and six-hour run gate remains authoritative.

## 2026-06-22: EthResearch social notification scope

- Capture EthResearch through the existing social-notification runner using Brave-authenticated Discourse notifications and private-message topics.
- Exclude regular `/unread.json` topics so followed forum activity does not become notification noise.

## Assistant conversation reminders

- Codex final answers are tracked per exact assistant-message offset only so a later user reply or notification activation can mark them handled. They are not appended to the inbox on a timer.
- A Codex reminder is emitted only for an interactive thread whose latest meaningful activity is a user prompt and whose watcher/session evidence shows no active process. Scheduled `exec` sessions are excluded.
- ChatGPT unread state comes from recognized backend status fields on incrementally discovered conversations. Unknown status shape produces a warning and no reminder rather than a guessed unread state.

## Message capture preserves upstream state

- Telegram, Discord, and social importers use local cursors for deduplication and do not mutate Telegram unread state. Upstream read markers remain evidence for whether a newly seen message deserves a notification.
- The inbox keeps at most one entry per active message conversation or GitHub thread. Telegram and Discord use their dedicated message-note identity, social DMs use the upstream conversation identity, and GitHub uses the canonical thread URL. Independent social events remain separate.
- Desktop notification delivery and Markdown persistence complete before cursors advance or GitHub threads are marked read, so a local failure remains retryable rather than losing the alert.
- Literal top-level `msg - *.md` filenames are a deliberate reply-workflow interface. Filename normalization preserves them, and cleanup considers them live only when linked by a non-message note.
- Discord pulling is temporarily disabled by `DISCORD_POLLING_ENABLED = False`; its implementation, scheduled entry, and state remain intact for later re-enablement.

## Signal capture goes through the durable archive

- Receiving consumes Signal's server queue, so the importer never runs `signal-cli receive` itself. It calls `~/dev/misc/messaging/signal_receive_capture.py` with no outer timeout, because a killed capture strands envelopes in a `.partial` file. It then processes every completed `signal-receive-*.jsonl` archive not yet listed in its state, so captures made by other agents also reach the inbox. Archives are immutable once renamed, so the processed-name set is the whole cursor. The importer deletes only its own run's zero-byte archive.
- Telegram's rules carry over: DMs, groups under 15 members that are not muted, and mentions or replies to the user anywhere. A read-sync from the phone, found in any archive processed in the same run, suppresses the notification, just as Telegram's upstream unread count does. As a result, the 27–29 Nov 2026 backlog produced no inbox lines: everything unmuted in it had already been read on the phone.
- signal-cli has no command that reports group mute state. The importer reads `mutedUntilTimestamp` (field 6 of the synced GroupV2Record) from signal-cli's local `account.db` read-only, and fails loudly when a group has no storage record. A signal-cli upgrade that changes this storage breaks group classification visibly, never silently.
- Signal entries carry no URL: there is no web client, and `signal.me` links would put phone numbers in the notes and their gists.

## The DM ledger keeps both sides of every DM, and the user's own group messages

- The notes only ever receive other people's messages that were still unread at a poll. So the Telegram and Signal importers also append every direct message, the user's own and read ones included, to `~/.local/share/notes-tools/dm-ledger/<source>.jsonl` (private, outside the vault). The vault's `scheduled-distill-assistant-chats` job reads it.
- Telegram records inside the existing dialog loop, with the same session and process: the importer's session must never be opened elsewhere. The dialog list's newest message lets idle chats cost no request. A per-chat cursor in `~/.local/state/telegram-dm-ledger-state.json` also passes service messages such as calls, which are not recorded. A chat new to the ledger starts 7 days back. Bot chats are skipped; Saved Messages is kept.
- Telegram edits (15 Dec 2026): each run re-reads the messages the ledger recorded up to 48 hours before the previous run started, and appends the message again, flagged `edited`, when its text differs from the ledger's. 48 hours is how long Telegram lets people edit a message, and counting from the previous run covers time the computer was off. The comparison uses text, not `edit_date`, because reactions also set `edit_date`. The record keeps the message's id and sent time, so a reader takes the last record per id, and an edit made after the distill job has reviewed the conversation does not bring the message back as new. Saved Messages can be edited for longer, and those later edits are missed. Deletions are not tracked. WhatsApp and Slack still keep only the text they first recorded.
- Signal records from the same archives the notifications use, including sync messages for the user's own sends and Note to Self, before the archives are marked processed. Edits become their own records flagged `edited`. Archives processed before 30 Nov 2026 were added once from their contents.
- A retried run can append a message twice (the ledger write comes before the cursor or processed-archive save), so readers deduplicate by source, conversation and message id, keeping the last record.
- WhatsApp DMs come only from `wacli` (`whatsapp_dm_ledger.py`): `wacli sync --once --presence-mode quiet`, then `wacli --read-only` reads. The user allows WhatsApp for reading only. On 1 Dec 2026 the user rejected reading WhatsApp Web's own storage in Brave as too hacky, even though it worked without a re-link: WhatsApp Web encrypts message rows in IndexedDB and only its internal modules decrypt them. `wacli --read-only` rejects `sync`, so the sync runs without it, and it has no send path. WhatsApp refuses outdated clients: on 1 Dec wacli 0.15.0 got "Client outdated (405)" and 0.26.1 (openclaw/wacli releases) worked. When the link is lost, `/home/pimania/dev/misc/messaging/wacli_relink.py` shows a QR code on screen for the user to scan.
- wacli reads by timestamp only, and a message can arrive after newer ones. So each run re-reads two days behind its cursor and skips the chat and message ids it already recorded. A message that reaches wacli more than two days late is missed.
- Group chats, group DMs and Slack channels hold only the user's own messages, marked `conversation_type: "group"` (10 Dec 2026). On 9 Dec inbox triage drafted replies the user had already sent, because the msg notes hold only incoming messages. Triage needs to know whether and when the user answered a notified message; their own messages with time and reply-to id settle that without keeping everyone else's group messages. Records from before 10 Dec lack the field and are all DMs. The distill job skips group records: group chats are not its candidates.
- Telegram groups: one server-side `from: me` search per group, only for groups that can notify (small unmuted groups, and groups with a mention cursor or an unread mention), and only when the dialog list shows new activity, so a busy group costs one request per run. Group cursors are keyed `group:<id>` in the ledger state, because Telegram user and chat ids can coincide.
- Slack: one `search.messages` query, `from:<@self>`, per run covers channels, group DMs and thread replies, which conversation history omits. Search indexing can lag, so each run searches a day behind the previous run and skips the messages it already recorded (`~/.local/state/slack-own-messages-ledger-state.json`).
- Signal: the user's group sends arrive as sync messages in the same archives as their DMs. Those in archives processed before 10 Dec 2026 were added once.
- X: from the two DM inbox responses the collectors already fetch, so no extra request. Both sides of one-to-one DMs and the user's own group DM messages; the legacy inbox has their text. X Chat messages the legacy inbox lacks are recorded with sender and time but no text, since only their plaintext envelope is decoded; X Chat's encryption flag is not used to pick them, because on 10 Dec it was false on a message that never reached the legacy inbox. A message mirrored into the legacy inbox is recorded from there, with its text.
- Discord: the importer records both sides of one-to-one DMs (not group DMs or server channels) in the same loop as its notifications, with its own per-channel cursor. Its polling has been off since 24 Jul 2026 at the user's request, so nothing is recorded and Discord produces no inbox lines until the user turns it back on. The user confirmed on 10 Dec 2026 that it stays off; don't ask again unless they raise it.
- The ledger is for reading only. The user declined (10 Dec 2026) having importers mark or remove a `new notif:` line once the ledger shows a reply: triage judges whether a reply answers the notification and says so in its report.

## X Chat encrypted DMs need their own collector

- By November 2026, X's Direct Messages link opens X Chat, and many of its end-to-end encrypted messages never reach the legacy `dm/inbox_initial_state.json` inbox. For example, a contact's 27 Nov messages were visible only in X Chat. X mirrors many others into the legacy inbox under the same message id, with readable text.
- The X Chat collector reads `GetInitialXChatPageQuery` and decodes only the plaintext Thrift envelope of each event (sequence id, sender, conversation, time). Message text is encrypted with keys only X's client holds, so the inbox line says the message is encrypted and links to `https://x.com/i/chat/<conversation>`. It reports only encrypted messages that are absent from the legacy inbox, are newer than the user's own read marker, and are in unmuted conversations. Collector ids use the legacy `-` separator, so both collectors share one inbox line per conversation.
- The X pulls read the web app's bearer token from its JavaScript on every run. On 10 Dec 2026, between 01:16 and 01:31, x.com switched to a new client (`x-web`): the page lists only `abs.twimg.com/x-web/x-web/entry-client-*.js`, and the token sits in one of the chunks it imports from `assets/`. The importer follows those imports when the legacy `responsive-web/client-web` bundle list is absent. The legacy DM inbox, mentions timeline and X Chat query kept working unchanged.
- The persisted-query id and `message_pull_version` were copied from x.com traffic. X Chat runs as a separate social collector, so a retired query fails loudly without blocking X mentions or legacy DMs.

## ChatGPT archive is an append-only message ledger

- Sync only active conversations updated since the configured cutoff. The local state records seen message IDs, so deleting an exported Markdown file does not cause old messages to be reconstructed.
- Keep updates to an archived `conversation.md` strictly appended, frontmatter included (its `update_time` stays at the first export). The vault's `scheduled-distill-assistant-chats` job finds the messages added since its last review by matching its reviewed hash against a prefix of the file; an in-place rewrite would still get the chat reviewed, but in full, without that pointer.
- ChatGPT HTTP requests use `curl` because Cloudflare stalls Node TLS handshakes while accepting the same Brave session through `curl`; secrets are supplied through mode-0600 temporary config files. Python remains limited to local Brave-cookie extraction because equivalent authenticated Python requests were rejected.
- Derive the ChatGPT request user-agent from the configured Brave executable's current Chromium major. A pinned Chrome 138 identity produced a Cloudflare challenge at `/api/auth/session` while the same cookies and curl transport succeeded with both the running Chrome 155 and installed Chrome 156 identities. A challenge does not establish expired login credentials; do not rotate credentials on that evidence alone.
- ChatGPT sign-ins in Brave last 30 days, and these jobs do not shorten them. Brave history shows sign-ins on 6 Oct, 6 Nov and 6 Dec 2026, with no sign-outs in between, although the jobs used the session every 4 hours. On 6 Dec the 12:00 run succeeded and the 16:00 run got HTTP 401, about 30 days after the 6 Nov 12:13 sign-in. The limit is neither the session cookie (90-day `expires`) nor the access token (10 days); auth.openai.com's `oai-client-auth-info` cookie expires 30 days after sign-in. A 401 near that date means the user must sign in to ChatGPT in Brave again; it does not show that the jobs broke the session.

## Private regression data stays local

- Identity-sensitive notification and routing fixtures live in ignored `tests/private_test_data.json`. Tests fail explicitly when that real local fixture is absent rather than substituting dummy data.
