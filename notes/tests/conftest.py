import sys
from pathlib import Path

import pytest
from loguru import logger

import dm_ledger


@pytest.fixture(autouse=True)
def private_dm_ledger_dir(tmp_path, monkeypatch):
    # Importer runs under test must never append to the real DM ledger.
    ledger_dir = tmp_path / "dm-ledger"
    monkeypatch.setattr(dm_ledger, "LEDGER_DIR", ledger_dir)
    return ledger_dir


@pytest.fixture(autouse=True)
def no_real_log_files(monkeypatch, tmp_path_factory):
    # A test that runs an importer's run() must point its LOG_PATH at tmp_path.
    # A file sink on a real log outlives the test and collects every later
    # test's log lines, so the production logs fill with fake failures.
    test_root = tmp_path_factory.getbasetemp().resolve()
    add = logger.add

    def add_inside_test_root(sink, *args, **kwargs):
        if isinstance(sink, (str, Path)) and not Path(sink).resolve().is_relative_to(
            test_root
        ):
            pytest.fail(f"test tried to log to a real file: {sink}")
        return add(sink, *args, **kwargs)

    monkeypatch.setattr(logger, "add", add_inside_test_root)
    yield
    # Drop the sinks the test added; configure_logger also removes the default one.
    logger.remove()
    add(sys.stderr)
