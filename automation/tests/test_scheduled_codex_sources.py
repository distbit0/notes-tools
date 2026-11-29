from __future__ import annotations

import fcntl
import os
from pathlib import Path
import subprocess
import time


REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEDULER = REPO_ROOT / "automation/run_scheduled_codex_skill.sh"
PULL_DONE = "message pull scripts status=0"


def message_pull_environment(tmp_path: Path) -> dict[str, str]:
    executable_directory = tmp_path / "bin"
    executable_directory.mkdir()
    stub_uv = executable_directory / "uv"
    stub_uv.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    stub_uv.chmod(0o700)
    return os.environ | {
        "DESKTOP_ERROR_LOG_PATH": str(tmp_path / "error_log.txt"),
        "DESKTOP_ERROR_LOGGER": "/usr/bin/true",
        "PATH": f"{executable_directory}:{os.environ['PATH']}",
        "SCHEDULED_CODEX_LOG_DIR": str(tmp_path / "logs"),
        "SCHEDULED_CODEX_NOTES_AUTO_COMMIT_LOCK": str(
            tmp_path / "git_auto_commit.lock"
        ),
        "XDG_STATE_HOME": str(tmp_path / "state"),
    }


def start_scheduler(environment: dict[str, str], **kwargs) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [str(SCHEDULER), "message-replies"],
        cwd=REPO_ROOT,
        env=environment,
        text=True,
        stdout=subprocess.PIPE,
        **({"stderr": subprocess.PIPE} | kwargs),
    )


def test_wrapper_runs_no_skill_jobs(tmp_path: Path) -> None:
    scheduler_text = SCHEDULER.read_text(encoding="utf-8")
    assert "CODEX_BIN" not in scheduler_text
    assert "exec -C" not in scheduler_text

    result = subprocess.run(
        [str(SCHEDULER), "scheduled-jobs", "0600"],
        cwd=REPO_ROOT,
        env=message_pull_environment(tmp_path),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 2
    assert "Usage:" in result.stderr


def test_message_timer_pulls_notes_without_drafting_replies() -> None:
    scheduler_text = SCHEDULER.read_text(encoding="utf-8")
    top_level = scheduler_text[scheduler_text.index("overall_status=0") :]

    assert "run_and_record_message_pull_scripts" in top_level
    assert "scheduled-draft-message-replies" not in scheduler_text
    assert "MESSAGE_NOTIF_CHANGED_NOTES_FILE" not in scheduler_text


def test_scheduler_holds_notes_auto_commit_lock_for_entire_run() -> None:
    scheduler_text = SCHEDULER.read_text(encoding="utf-8")
    top_level = scheduler_text[scheduler_text.index("overall_status=0") :]

    global_lock = top_level.index('exec 8>"${STATE_DIR}/run_scheduled_codex_skill.lock"')
    assert global_lock < top_level.index("flock 8")
    assert top_level.index("flock 8") < top_level.index("acquire_notes_auto_commit_lock")
    assert top_level.index("acquire_notes_auto_commit_lock") < top_level.index(
        "run_and_record_message_pull_scripts"
    )
    assert "exec 7>&-" not in top_level


def test_message_pulls_wait_for_notes_auto_commit_lock(tmp_path: Path) -> None:
    lock_path = tmp_path / "git_auto_commit.lock"
    stderr_path = tmp_path / "scheduler.stderr"
    environment = message_pull_environment(tmp_path)

    with lock_path.open("w", encoding="utf-8") as lock_file, stderr_path.open(
        "w", encoding="utf-8"
    ) as stderr_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        scheduler = start_scheduler(environment, stderr=stderr_file)

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            stderr_file.flush()
            if "waiting for its repository lock" in stderr_path.read_text(
                encoding="utf-8"
            ):
                break
            time.sleep(0.01)
        else:
            scheduler.terminate()
            scheduler.wait(timeout=5)
            raise AssertionError("scheduler did not wait on the held auto-commit lock")

        assert scheduler.poll() is None
        global_lock_path = (
            tmp_path / "state/scheduled-codex/run_scheduled_codex_skill.lock"
        )
        with global_lock_path.open("w", encoding="utf-8") as global_lock_file:
            try:
                fcntl.flock(global_lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                fcntl.flock(global_lock_file, fcntl.LOCK_UN)
                raise AssertionError("message pulls released the global scheduler lock")
        fcntl.flock(lock_file, fcntl.LOCK_UN)

    stdout, _stderr = scheduler.communicate(timeout=10)
    assert scheduler.returncode == 0
    assert PULL_DONE in stdout


def test_global_scheduler_lock_remains_held_until_run_ends(tmp_path: Path) -> None:
    environment = message_pull_environment(tmp_path)
    tee_started_path = tmp_path / "tee-started"
    tee_release_path = tmp_path / "tee-release"
    tee_script = tmp_path / "bin/tee"
    tee_script.write_text(
        r"""#!/usr/bin/env bash
printf '%s\n' "$$" >> "$TEST_TEE_STARTED"
while [[ ! -e "$TEST_TEE_RELEASE" ]]; do
  /usr/bin/sleep 0.01
done
exec /usr/bin/tee "$@"
""",
        encoding="utf-8",
    )
    tee_script.chmod(0o700)
    environment |= {
        "TEST_TEE_RELEASE": str(tee_release_path),
        "TEST_TEE_STARTED": str(tee_started_path),
    }

    first_scheduler = start_scheduler(environment)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if tee_started_path.exists():
            break
        time.sleep(0.01)
    else:
        first_scheduler.terminate()
        first_scheduler.wait(timeout=5)
        raise AssertionError("first scheduler did not reach its log write")

    second_scheduler = start_scheduler(environment)
    time.sleep(0.1)
    assert tee_started_path.read_text(encoding="utf-8").count("\n") == 1

    tee_release_path.touch()
    first_stdout, first_stderr = first_scheduler.communicate(timeout=10)
    second_stdout, second_stderr = second_scheduler.communicate(timeout=10)

    assert first_scheduler.returncode == 0, first_stderr
    assert second_scheduler.returncode == 0, second_stderr
    assert PULL_DONE in first_stdout
    assert PULL_DONE in second_stdout
    assert tee_started_path.read_text(encoding="utf-8").count("\n") == 2


# The real social importer's last line while Brave was signed out of LessWrong.
SOCIAL_SIGNED_OUT_ERROR = (
    "RuntimeError: LessWrong: Brave's Default profile is signed out of LessWrong; "
    "sign in at https://www.lesswrong.com in Brave to resume LessWrong notifications"
)


def test_hung_message_pull_is_stopped_and_failures_are_named_in_error_record(
    tmp_path: Path,
) -> None:
    environment = message_pull_environment(tmp_path)
    hung_pid_path = tmp_path / "hung-importer.pid"
    failure_logger_calls_path = tmp_path / "failure-logger-calls"
    stub_uv = tmp_path / "bin/uv"
    stub_uv.write_text(
        r"""#!/usr/bin/env bash
if [[ "$*" == *telegram_notifs_to_notes.py* ]]; then
  printf '%s\n' "$$" > "$TEST_HUNG_PID"
  exec /usr/bin/sleep 600
fi
if [[ "$*" == *social_notifs_to_notes.py* ]]; then
  printf '%s\n' "$TEST_SOCIAL_ERROR" >&2
  exit 1
fi
""",
        encoding="utf-8",
    )
    failure_logger = tmp_path / "bin/failure-logger"
    failure_logger.write_text(
        '#!/usr/bin/env bash\nprintf \'%s\\n\' "$4" >> "$TEST_FAILURE_LOGGER_CALLS"\n',
        encoding="utf-8",
    )
    failure_logger.chmod(0o700)
    environment |= {
        "DESKTOP_ERROR_LOGGER": str(failure_logger),
        "SCHEDULED_CODEX_MESSAGE_PULL_TIMEOUT_SECONDS": "1",
        "TEST_FAILURE_LOGGER_CALLS": str(failure_logger_calls_path),
        "TEST_HUNG_PID": str(hung_pid_path),
        "TEST_SOCIAL_ERROR": SOCIAL_SIGNED_OUT_ERROR,
    }

    started = time.monotonic()
    result = subprocess.run(
        [str(SCHEDULER), "message-replies"],
        cwd=REPO_ROOT,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    elapsed_seconds = time.monotonic() - started

    assert result.returncode == 124, result.stderr
    assert elapsed_seconds < 10
    assert "telegram message pull script timed out after 1s" in result.stdout
    assert "telegram message pull script status=124" in result.stdout
    for later_label in ("signal", "discord"):
        assert f"{later_label} message pull script status=0" in result.stdout
    assert "social message pull script status=1" in result.stdout
    assert not Path(f"/proc/{int(hung_pid_path.read_text())}").exists()
    assert failure_logger_calls_path.read_text(encoding="utf-8").splitlines() == [
        "message-pull-scripts failed: telegram (status 124): telegram message "
        f"pull script timed out after 1s; social (status 1): {SOCIAL_SIGNED_OUT_ERROR}"
    ]
