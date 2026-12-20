# inoreader_blog_import

Subscribes the owner's Inoreader account to the blogs, YouTube channels and podcasts listed in `~/notes/blogs-to-follow.md` (`blogs_file` in `config.json`), then removes each line it handled. It runs daily from the systemd user timer `inoreader-blog-import.timer` (unit files in `systemd/`, linked into `~/.config/systemd/user/`), through `run.sh`, which logs to the desktop error log once the import has not succeeded for 48 hours.

## What a run does

For each line that is a single URL (a leading `- ` is fine) and whose site the account doesn't already follow:

1. YouTube channels (including Invidious mirrors' `/channel/UC…` URLs), Apple Podcasts shows and Medium publications get their feed from the URL itself.
2. Any other site is looked up with Inoreader's own feed search (the "Add feed" box). A suggestion counts only if it belongs to the listed site, still loads and has posts.
3. Failing that, the run looks for the site's own feed links and common feed paths.
4. Only if all of these fail does it make an Inoreader web feed, from the first list of posts that Inoreader's web feed builder detects on the page.

Lines whose site is already followed are removed without subscribing. A line the run can't handle stays, with the reason appended as `[not imported: …]`; later runs skip it until that bracket is deleted. Lines that aren't a single URL (for example "blogs mentioned here: <url>") are annotated the same way, for a person to replace with the blogs' own URLs. Lines under a heading listed in `skip_sections` (`for dad`) are left alone. Pages that fail in ways that may be temporary are retried daily and annotated after `transient_failure_days`.

Inoreader allows about 100 API writes (subscriptions) a day, shared with Germane's app; a run counts its writes, stops `zone2_reserve` short of the limit and leaves the remaining lines for the next day. If Inoreader refuses a write partway (another app used the quota), the run still removes the lines it handled.

New subscriptions go into the Inoreader folder named by `folder` in `config.json` ("To sort"). Web feeds made through the web app land at the top level; the run moves them into that folder, and keeps any it couldn't move yet (daily limit) in `unfiled-web-feeds.json` under `state_dir` for the next run.

`--dry-run` prints the plan without subscribing, making web feeds or editing the file.

## Setup

- `.env` holds the Inoreader app's credentials (the same app as Germane's: Preferences > Other > Developer, redirect URI `http://127.0.0.1:8735/inoreader-callback`):

  ```env
  INOREADER_APP_ID=
  INOREADER_APP_KEY=
  INOREADER_CLIENT_SECRET=
  ```

- `uv run --env-file .env python src/blog_import.py authorize`, then press Authorize in a browser signed in to Inoreader. This token has read and write scope and lives in `~/.local/state/inoreader-blog-import/inoreader-oauth.json`, separate from Germane's read-only token.
- Inoreader's feed search and web feeds use the Inoreader session in Brave's cookies. If they can't be used, the run still subscribes to feeds found on sites, leaves feedless sites waiting, and exits with status 2. Its message says whether Brave is signed out, Inoreader can't be reached, or Inoreader changed the web app's calls.
- Install the timer: `systemctl --user link ~/dev/notes-tools/inoreader_blog_import/systemd/inoreader-blog-import.{service,timer} && systemctl --user enable --now inoreader-blog-import.timer`.

## Tests

`uv run --group dev pytest`
