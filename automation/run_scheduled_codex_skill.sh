#!/usr/bin/env bash
set -euo pipefail

# Runs the message importers for scheduled-message-replies.timer. Recurring
# skill jobs run as Claude Desktop scheduled tasks instead; see
# ~/notes/.agents/skills/claude-scheduled-tasks/SKILL.md.

readonly NOTES_DIR="${HOME}/notes"
readonly TOOLS_DIR="${HOME}/dev/notes-tools"
readonly LOG_DIR="${SCHEDULED_CODEX_LOG_DIR:-${TOOLS_DIR}/automation/scheduled-codex-logs}"
readonly LOG_MAX_BYTES="${SCHEDULED_CODEX_LOG_MAX_BYTES:-200000}"
readonly STATE_DIR="${XDG_STATE_HOME:-${HOME}/.local/state}/scheduled-codex"
readonly DESKTOP_ERROR_LOG="${DESKTOP_ERROR_LOG_PATH:-${HOME}/dev/error_log.txt}"
readonly DESKTOP_ERROR_LOGGER="${DESKTOP_ERROR_LOGGER:-${HOME}/dev/misc/automation/log_desktop_error.sh}"
readonly NOTES_AUTO_COMMIT_LOCK="${SCHEDULED_CODEX_NOTES_AUTO_COMMIT_LOCK:-${NOTES_DIR}/.git/git_auto_commit.lock}"
# Each importer gets this long before it is stopped, so one hung importer
# cannot hold the locks and block the later pulls. Telegram, the slowest,
# normally takes about a minute.
readonly MESSAGE_PULL_TIMEOUT_SECONDS="${SCHEDULED_CODEX_MESSAGE_PULL_TIMEOUT_SECONDS:-300}"

usage() {
  echo "Usage: $0 message-replies" >&2
}

valid_positive_integer() {
  [[ "$1" =~ ^[1-9][0-9]*$ ]]
}

cap_log_file() {
  local log_file="$1"
  local temp_log_file

  if [[ ! -f "$log_file" ]]; then
    return 0
  fi

  if ! valid_positive_integer "$LOG_MAX_BYTES"; then
    echo "Invalid SCHEDULED_CODEX_LOG_MAX_BYTES: $LOG_MAX_BYTES" >&2
    return 2
  fi

  if (( $(wc -c < "$log_file") <= LOG_MAX_BYTES )); then
    return 0
  fi

  temp_log_file="$(mktemp "${log_file}.tmp.XXXXXX")"
  tail -c "$LOG_MAX_BYTES" "$log_file" > "$temp_log_file"
  mv "$temp_log_file" "$log_file"
}

append_job_log() {
  local log_file="$1"

  tee -a "$log_file"
  cap_log_file "$log_file"
}

acquire_notes_auto_commit_lock() {
  if ! exec 7>"$NOTES_AUTO_COMMIT_LOCK"; then
    echo "Could not open notes Git auto-commit lock: $NOTES_AUTO_COMMIT_LOCK" >&2
    return 1
  fi

  if flock -n 7; then
    return 0
  fi

  echo "Notes Git auto-commit is active; waiting for its repository lock." >&2
  flock 7
}

desktop_error_count() {
  local source_name="$1"
  local count

  if [[ ! -f "$DESKTOP_ERROR_LOG" ]]; then
    echo 0
    return 0
  fi

  count="$(grep -Fxc "source: ${source_name}" "$DESKTOP_ERROR_LOG" || true)"
  printf '%s\n' "${count:-0}"
}

# Prints "label (status N): last output line" for every failed pull, so the
# error record says what failed without opening the job log.
failed_pull_summary() {
  awk '
    / message pull script status=/ {
      split($0, parts, " message pull script status=")
      if (parts[2] != "0") {
        printf "%s%s (status %s): %s", separator, parts[1], parts[2], last_line
        separator = "; "
      }
      next
    }
    NF { last_line = $0 }
  ' "$1"
}

log_scheduled_job_failure() {
  local job_name="$1"
  local skill_name="$2"
  local status="$3"
  local error_count_before="$4"
  local failed_pulls="$5"
  local job_log="${LOG_DIR}/${job_name}.log"
  local error_count_after
  local details

  error_count_after="$(desktop_error_count "$skill_name")"
  if (( error_count_after > error_count_before )); then
    return 0
  fi

  details="operation=scheduled message pulls
impact=the failed pulls did not complete this run
recovered=no
exit_status=${status}
job_log=${job_log}"

  if [[ ! -x "$DESKTOP_ERROR_LOGGER" ]]; then
    printf 'Could not log scheduled failure for %s: logger is not executable: %s\n' \
      "$job_name" "$DESKTOP_ERROR_LOGGER" >&2
    return 1
  fi

  "$DESKTOP_ERROR_LOGGER" \
    "$skill_name" \
    "$TOOLS_DIR/automation/run_scheduled_codex_skill.sh" \
    "Scheduled job failed" \
    "${job_name} failed: ${failed_pulls}" \
    "$details"
}

message_pull_scripts() {
  printf '%s\t%s\n' "github" "notes/github_notifs_to_notes.py"
  printf '%s\t%s\n' "telegram" "notes/telegram_notifs_to_notes.py"
  printf '%s\t%s\n' "signal" "notes/signal_notifs_to_notes.py"
  printf '%s\t%s\n' "slack" "notes/slack_notifs_to_notes.py"
  printf '%s\t%s\n' "whatsapp" "notes/whatsapp_dm_ledger.py"
  printf '%s\t%s\n' "discord" "notes/discord_notifs_to_notes.py"
  printf '%s\t%s\n' "social" "notes/social_notifs_to_notes.py"
}

run_message_pull_script() {
  local label="$1"
  local script_path="$2"
  local status

  printf 'running %s message pull script: %s\n' "$label" "$script_path"
  (
    cd "$TOOLS_DIR"
    timeout --kill-after=30 "$MESSAGE_PULL_TIMEOUT_SECONDS" \
      uv run --env-file .env python "$script_path" < /dev/null
  ) || status=$?
  status="${status:-0}"
  if (( status == 124 )); then
    printf '%s message pull script timed out after %ss\n' \
      "$label" "$MESSAGE_PULL_TIMEOUT_SECONDS"
  fi
  printf '%s message pull script status=%s\n' "$label" "$status"
  return "$status"
}

run_message_pull_scripts() {
  local status=0
  local script_status
  local label
  local script_path

  while IFS=$'\t' read -r label script_path; do
    if run_message_pull_script "$label" "$script_path"; then
      :
    else
      script_status=$?
      if (( status == 0 )); then
        status="$script_status"
      fi
    fi
  done < <(message_pull_scripts)

  return "$status"
}

run_and_record_message_pull_scripts() {
  local log_file="${LOG_DIR}/message-pull-scripts.log"
  local output_file
  local status
  local error_count_before
  local failed_pulls

  mkdir -p "$LOG_DIR" "$STATE_DIR"
  error_count_before="$(desktop_error_count message-pull-scripts)"
  output_file="$(mktemp "${STATE_DIR}/message-pull-scripts.XXXXXX")"

  set +e
  run_message_pull_scripts > "$output_file" 2>&1
  status=$?
  set -e

  {
    printf '\n[%s] message pull scripts status=%s\n' \
      "$(date --iso-8601=seconds)" "$status"
    cat "$output_file"
  } | append_job_log "$log_file"

  failed_pulls="$(failed_pull_summary "$output_file")"
  rm -f "$output_file"

  if (( status != 0 )); then
    log_scheduled_job_failure \
      "message-pull-scripts" \
      "message-pull-scripts" \
      "$status" \
      "$error_count_before" \
      "$failed_pulls" || true
  fi

  if (( status != 0 && overall_status == 0 )); then
    overall_status="$status"
  fi

  return "$status"
}

if (( $# != 1 )) || [[ "$1" != "message-replies" ]]; then
  usage
  exit 2
fi

if [[ ! -d "$NOTES_DIR" ]]; then
  echo "Notes directory not found: $NOTES_DIR" >&2
  exit 1
fi

overall_status=0
mkdir -p "$LOG_DIR" "$STATE_DIR"

exec 8>"${STATE_DIR}/run_scheduled_codex_skill.lock"
flock 8
acquire_notes_auto_commit_lock

run_and_record_message_pull_scripts || :

exit "$overall_status"
