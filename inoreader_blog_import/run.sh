#!/usr/bin/env bash
# Runs the Inoreader blog import for its systemd timer. A failed run (including exit 2, when Inoreader's
# web app can't be used) is reported to the desktop error log only once the import has not
# succeeded for 48 hours, so a blip that the next daily run recovers from stays in the journal.
set -uo pipefail

tool_dir=/home/pimania/dev/notes-tools/inoreader_blog_import
state_dir=/home/pimania/.local/state/inoreader-blog-import
last_success=$state_dir/last-success
failure_reported=$state_dir/failure-reported
mkdir -p "$state_dir"

cd "$tool_dir" || exit 1
output=$(/home/pimania/.local/bin/uv run --env-file .env python src/blog_import.py run 2>&1)
status=$?
printf '%s\n' "$output"
if (( status == 0 )); then
  touch "$last_success"
  rm -f "$failure_reported"
  exit 0
fi

if [[ -e "$last_success" && -n "$(find "$last_success" -mmin -2880)" ]]; then
  exit "$status"
fi
if [[ ! -e "$failure_reported" ]]; then
  /home/pimania/dev/misc/automation/log_desktop_error.sh inoreader-blog-import "$tool_dir/src/blog_import.py" \
    "Inoreader blog import has not succeeded for 48 hours" \
    "The details say what failed. If Brave is signed out of Inoreader, sign in at https://www.inoreader.com/login in Brave. If Inoreader changed its web app, InoreaderWeb in blog_import.py needs updating. If the API token was refused, run: cd $tool_dir && uv run --env-file .env python src/blog_import.py authorize. Log: journalctl --user -u inoreader-blog-import -n 80 --no-pager" \
    "$(tail -n 20 <<<"$output")"
  touch "$failure_reported"
fi
exit "$status"
