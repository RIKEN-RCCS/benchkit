"""SQLCipher-backed worker lifecycle tests for the encrypted database suite."""

import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from test_runner_observation_service import ROOT, env, no_network, worker_hooks  # noqa: F401


def test_worker_with_reader_policy_does_not_initialize_a_missing_store(env, worker_hooks, monkeypatch):
    from utils.encrypted_sqlite import EncryptedDatabaseError, generate_key

    database = Path(env["RESULT_SERVER_RUNNER_MONITOR_DB_PATH"])
    key = Path(env["RESULT_SERVER_RUNNER_MONITOR_KEY_FILE"])
    for folder in (database.parent, key.parent):
        folder.mkdir(mode=0o700)
    generate_key(key)
    monkeypatch.setattr("utils.shared_db_access.configured_access", lambda _: SimpleNamespace(readers={2002}))
    worker = SimpleNamespace()
    with pytest.raises(EncryptedDatabaseError, match="Encrypted database operation failed"):
        worker_hooks["post_worker_init"](worker)
    assert list(database.parent.iterdir()) == [] and vars(worker) == {}


def test_worker_holds_wal_across_ingest_and_restart(env, worker_hooks, monkeypatch):
    from utils.encrypted_sqlite import generate_key
    from utils.runner_observations import RunnerObservations
    from test_runner_observation_protocol import NOW, batch, policy, raw

    if os.geteuid() == 0:
        pytest.fail("Read-only directory fixture requires a non-root UID")
    database = Path(env["RESULT_SERVER_RUNNER_MONITOR_DB_PATH"])
    key = Path(env["RESULT_SERVER_RUNNER_MONITOR_KEY_FILE"])
    for folder in (database.parent, key.parent):
        folder.mkdir(mode=0o700)
    generate_key(key)
    store = RunnerObservations(database, key)
    store.initialize()
    files = [Path(str(database) + suffix) for suffix in ("-wal", "-shm")]
    monkeypatch.setattr("utils.shared_db_access.configured_access", lambda _: SimpleNamespace(readers={2002}))

    def read_as_console():
        database.parent.chmod(0o500)
        try:
            result = subprocess.run([sys.executable, "-c", """
import json, sys
sys.path.insert(0, sys.argv[1])
from utils.encrypted_sqlite import EncryptedDatabaseError
from utils.runner_observations import RunnerObservations
try:
    print(json.dumps(RunnerObservations(sys.argv[2], sys.argv[3]).read()))
except EncryptedDatabaseError:
    print('null')
""", str(ROOT / "result_server"), str(database), str(key)], capture_output=True, text=True, check=True)
            return json.loads(result.stdout)
        finally:
            database.parent.chmod(0o700)

    start, exit_worker = worker_hooks["post_worker_init"], worker_hooks["worker_exit"]
    assert not any(path.exists() for path in files)
    assert read_as_console() is None
    workers = [SimpleNamespace() for _ in range(2)]
    try:
        for worker in workers:
            start(worker)
        assert all(path.exists() for path in files)
        store.ingest(raw(batch()), policy(), received_at=NOW)
        exit_worker(None, workers[0])
        assert read_as_console()["targets"]["first"]["inventory"]["data"][0]["id"] == 7
    finally:
        for worker in workers:
            exit_worker(None, worker)
    assert not any(path.exists() for path in files)
    assert read_as_console() is None

    replacement = SimpleNamespace()
    try:
        start(replacement)
        assert read_as_console()["targets"]["first"]["inventory"]["data"][0]["id"] == 7
    finally:
        exit_worker(None, replacement)
