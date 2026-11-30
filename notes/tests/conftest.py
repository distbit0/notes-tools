import pytest

import dm_ledger


@pytest.fixture(autouse=True)
def private_dm_ledger_dir(tmp_path, monkeypatch):
    # Importer runs under test must never append to the real DM ledger.
    ledger_dir = tmp_path / "dm-ledger"
    monkeypatch.setattr(dm_ledger, "LEDGER_DIR", ledger_dir)
    return ledger_dir
