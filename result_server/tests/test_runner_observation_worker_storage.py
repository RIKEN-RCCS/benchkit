"""SQLCipher-backed worker lifecycle tests for the encrypted database suite."""

from contextlib import contextmanager
import json
from datetime import datetime
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from test_runner_observation_service import ROOT, env, no_network, worker_hooks  # noqa: F401


@pytest.fixture
def guard_store(env, tmp_path):
    from utils.encrypted_sqlite import EncryptedSQLite, generate_key

    database = tmp_path / "guards/guards.db"
    key = tmp_path / "keys/guards.key"
    for folder in (database.parent, key.parent):
        folder.mkdir(mode=0o700, exist_ok=True)
    generate_key(key)
    env.pop("RESULT_SERVER_RUNNER_OBSERVATION_REDIS_SOCKET")
    env.update(RESULT_SERVER_OBSERVATION_STATE_BACKEND="sqlcipher",
               RESULT_SERVER_OBSERVATION_SECURITY_DB=str(database),
               RESULT_SERVER_OBSERVATION_SECURITY_KEY_FILE=str(key))
    store = EncryptedSQLite(database, key)
    with store.connect(create=True) as connection, connection:
        connection.execute(
            "CREATE TABLE cx_values (namespace TEXT NOT NULL CHECK(namespace='guards'), "
            "key TEXT NOT NULL, value TEXT NOT NULL, expires REAL NOT NULL, PRIMARY KEY(namespace,key))")
        connection.execute("CREATE INDEX guard_expiry ON cx_values(expires)")
        connection.execute("PRAGMA user_version=1")
    return store


@pytest.mark.parametrize("mode", ["delete", "wal", "unknown"])
def test_sqlcipher_guard_reports_mode_once_using_existing_startup_read(env, guard_store, mode, monkeypatch, caplog):
    from observation_app import create_app
    from sqlcipher3 import dbapi2
    from utils.observation_security import ObservationGuardStorage, open_observation_security

    if mode == "delete":
        with guard_store.connect() as connection:
            assert connection.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == mode
    state, _ = open_observation_security(guard_store.path, guard_store.key_file)
    assert state.claim_once("private-fixture-marker", 3600)
    before = guard_store.path.read_bytes()
    checked = []
    normal_open = ObservationGuardStorage._connect

    class QueryFailure:
        def __init__(self, connection):
            self.connection = connection

        def execute(self, sql, *args):
            if sql == "PRAGMA main.journal_mode":
                raise dbapi2.OperationalError("private-fixture-error")
            return self.connection.execute(sql, *args)

    @contextmanager
    def counted(self, *, readonly=False):
        checked.append(readonly)
        with normal_open(self, readonly=readonly) as connection:
            yield QueryFailure(connection) if mode == "unknown" else connection

    monkeypatch.setattr(ObservationGuardStorage, "_connect", counted)
    with caplog.at_level("INFO", logger="gunicorn.error"):
        app = create_app(env)
        assert checked == [True]
        assert app.config["SECURITY_STATE"].get("private-fixture-marker") == 1
    assert [r.getMessage() for r in caplog.records if r.name == "gunicorn.error"] == [
        "observation_guard_journal_mode=" + mode,
    ]
    assert guard_store.path.read_bytes() == before
    with guard_store.connect(readonly=True) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == ("wal" if mode == "unknown" else mode)


def test_existing_sqlcipher_rate_limit_survives_a_new_app(env, guard_store, monkeypatch):
    from observation_app import create_app
    from test_runner_observation_ingest import KEY, PATH
    from test_runner_observation_protocol import NOW, batch, raw
    from utils.encrypted_sqlite import generate_key
    from utils.runner_observations import RunnerObservations

    class FixtureDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)

    monkeypatch.setattr("observation_app.redis.Redis", lambda **_: pytest.fail("Redis was selected"))
    monkeypatch.setattr("utils.cx_security_state.time.time", lambda: 1000)
    monkeypatch.setattr("routes.runner_observation_ingest.datetime", FixtureDateTime)
    with guard_store.connect(readonly=True) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    database = Path(env["RESULT_SERVER_RUNNER_MONITOR_DB_PATH"])
    key = Path(env["RESULT_SERVER_RUNNER_MONITOR_KEY_FILE"])
    database.parent.mkdir(mode=0o700)
    generate_key(key)
    RunnerObservations(database, key).initialize()
    app = create_app(env)
    app.config["RATE_LIMITS"] = {"runner_observation": 1}
    kwargs = dict(base_url="https://localhost", data=raw(batch()), content_type="application/json")
    client = app.test_client()
    assert client.post("/observations" + PATH, **kwargs).status_code == 401
    kwargs["headers"] = {"X-Collector-Key": KEY}
    assert client.post("/observations" + PATH, **kwargs).status_code == 200
    assert app.config["SECURITY_STATE"].get("fixture-observations:rate:runner_observation:source:source") == 1

    restarted = create_app(env)
    restarted.config["RATE_LIMITS"] = {"runner_observation": 1}
    client = restarted.test_client()
    assert client.post("/observations" + PATH, **kwargs).status_code == 429
    monkeypatch.setattr("utils.cx_security_state.time.time", lambda: 1061)
    response = client.post("/observations" + PATH, **kwargs)
    assert response.status_code == 200 and response.json["status"] == "duplicate"
    guard_store.path.rename(guard_store.path.with_suffix(".held"))
    response = client.post("/observations" + PATH, **kwargs)
    assert response.status_code == 503 and not guard_store.path.exists()


@pytest.mark.parametrize("fault", ["missing", "incorrect_key", "invalid_schema"])
def test_unusable_sqlcipher_guard_store_prevents_startup(env, guard_store, fault):
    from observation_app import create_app
    from utils.encrypted_sqlite import generate_key
    from utils.runner_observation_service import ObservationServiceError

    if fault == "missing":
        guard_store.path.unlink()
    elif fault == "incorrect_key":
        other = guard_store.key_file.with_name("other.key")
        generate_key(other)
        env["RESULT_SERVER_OBSERVATION_SECURITY_KEY_FILE"] = str(other)
    else:
        with guard_store.connect() as connection, connection:
            connection.execute("PRAGMA user_version=2")
    with pytest.raises(ObservationServiceError, match="^observation_service_configuration_unavailable$"):
        create_app(env)
    assert guard_store.path.exists() == (fault != "missing")


def test_worker_with_reader_policy_does_not_initialize_a_missing_store(env, worker_hooks, monkeypatch):
    from utils.encrypted_sqlite import EncryptedDatabaseError, generate_key

    database = Path(env["RESULT_SERVER_RUNNER_MONITOR_DB_PATH"])
    key = Path(env["RESULT_SERVER_RUNNER_MONITOR_KEY_FILE"])
    for folder in (database.parent, key.parent):
        folder.mkdir(mode=0o700)
    generate_key(key)
    monkeypatch.setattr("utils.shared_db_access.configured_access", lambda _: SimpleNamespace(authorize=lambda **kw: None))
    worker = SimpleNamespace()
    with pytest.raises(EncryptedDatabaseError, match="Encrypted database operation failed"):
        worker_hooks["post_worker_init"](worker)
    assert list(database.parent.iterdir()) == [] and vars(worker) == {}


def test_delete_reader_survives_ingest_and_worker_restart(env, worker_hooks, monkeypatch):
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
    saved = {"targets": {}, "runners": {}, "fixture_marker": "retained"}
    store.save(saved)
    inode = database.stat().st_ino
    files = [Path(str(database) + suffix) for suffix in ("-wal", "-shm")]
    authorized = []
    monkeypatch.setattr("utils.shared_db_access.configured_access", lambda _: SimpleNamespace(
        authorize=lambda *, readonly: authorized.append(readonly)))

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

    start = worker_hooks["post_worker_init"]
    assert not any(path.exists() for path in files)
    assert read_as_console() == saved
    worker = SimpleNamespace()
    start(worker)
    assert vars(worker) == {}
    assert read_as_console() == saved
    store.ingest(raw(batch()), policy(), received_at=NOW)
    assert not any(path.exists() for path in files)
    assert read_as_console()["targets"]["first"]["inventory"]["data"][0]["id"] == 7
    start(SimpleNamespace())
    assert authorized == [False, False]
    assert database.stat().st_ino == inode
    store.require_delete()
    assert not any(path.exists() for path in files)
    assert read_as_console()["targets"]["first"]["inventory"]["data"][0]["id"] == 7


def test_worker_and_writer_refuse_legacy_wal_without_converting(env, worker_hooks):
    from test_runner_observation_protocol import NOW, batch, policy, raw
    from utils.encrypted_sqlite import EncryptedDatabaseError, generate_key
    from utils.runner_observations import RunnerObservations

    database = Path(env["RESULT_SERVER_RUNNER_MONITOR_DB_PATH"])
    key = Path(env["RESULT_SERVER_RUNNER_MONITOR_KEY_FILE"])
    for folder in (database.parent, key.parent):
        folder.mkdir(mode=0o700, exist_ok=True)
    generate_key(key)
    store = RunnerObservations(database, key)
    store.initialize()
    original = store.read()
    with store.storage.connect() as connection:
        assert connection.execute("PRAGMA journal_mode = WAL").fetchone()[0] == "wal"
    worker = SimpleNamespace()
    with pytest.raises(EncryptedDatabaseError, match="requires DELETE journal mode"):
        worker_hooks["post_worker_init"](worker)
    with pytest.raises(EncryptedDatabaseError, match="requires DELETE journal mode"):
        store.save({"targets": {}, "runners": {}, "unapproved": True})
    with pytest.raises(EncryptedDatabaseError, match="requires DELETE journal mode"):
        store.ingest(raw(batch()), policy(), received_at=NOW)
    with store.storage.connect(readonly=True) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert vars(worker) == {} and store.read() == original


def test_worker_does_not_change_journal_mode_for_unsupported_schema(env, worker_hooks):
    from utils.encrypted_sqlite import EncryptedDatabaseError, generate_key
    from utils.runner_observations import RunnerObservations

    database = Path(env["RESULT_SERVER_RUNNER_MONITOR_DB_PATH"])
    key = Path(env["RESULT_SERVER_RUNNER_MONITOR_KEY_FILE"])
    for folder in (database.parent, key.parent):
        folder.mkdir(mode=0o700, exist_ok=True)
    generate_key(key)
    store = RunnerObservations(database, key)
    store.initialize()
    with store.storage.connect() as connection:
        assert connection.execute("PRAGMA journal_mode = DELETE").fetchone()[0] == "delete"
        connection.execute("PRAGMA user_version = 2")
    worker = SimpleNamespace()
    with pytest.raises(EncryptedDatabaseError, match="Runner observation schema is unsupported"):
        worker_hooks["post_worker_init"](worker)
    with store.storage.connect(readonly=True) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
    assert vars(worker) == {}
