"""Offline SQLCipher acceptance using generated data only."""

import hashlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import io
import json
from pathlib import Path
import tarfile
import os
import sys
import sqlite3
from threading import Event

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from flask import Flask

pytest.importorskip("sqlcipher3.dbapi2", reason="SQLCipher tests also run in the encrypted DB selection")

from utils.cx_persistence import CxPersistence, CHUNK_SIZE
from utils.encrypted_sqlite import generate_key, EncryptedDatabaseError
from utils.cx_identity import EncryptedUserStore, EncryptedSessionCache


@pytest.fixture
def storage(tmp_path):
    for name in ("data", "keys", "results", "estimates", "artifacts", "inputs"):
        (tmp_path / name).mkdir(mode=0o700)
    key = tmp_path / "keys" / "key"
    generate_key(key)
    store = CxPersistence(tmp_path / "data" / "cx.db", key, roots={
        role: str(tmp_path / role) for role in ("results", "estimates", "artifacts", "inputs")})
    store.initialize()
    return store


def test_roundtrip_atomic_facts_and_no_plaintext(storage):
    raw = b'{"code":"synthetic-secret-code","system":"A","Exp":"e","FOM":1.23456789012345,"unknown":{"x":[1,null]}}'
    storage.put_document("results", "result_20261104_010203_a.json", raw)
    assert storage.read("results", "result_20261104_010203_a.json") == raw
    assert storage.candidates()["total"] == 1
    with storage.snapshot() as reader:
        assert list(reader.records(storage.directory))[0]["data"]["FOM"] == 1.23456789012345
    for path in storage.path.parent.iterdir():
        assert b"synthetic-secret-code" not in path.read_bytes()
    assert not list(Path(storage.directory).iterdir())
    storage.check()


def test_recent_results_keep_public_and_affiliation_scope_on_encrypted_index(storage, monkeypatch):
    for number, (label, tags) in enumerate((('public', []), ('own', ['team']), ('other', ['other']))):
        name = f'result_20261209_13000{number}_00000000-0000-4000-8000-{number:012x}.json'
        raw = json.dumps(dict(system='A', code='app', Exp=label, confidential=tags)).encode()
        storage.put_document('results', name, raw)
    monkeypatch.setattr(storage, 'chunks', lambda *a, **kw: pytest.fail('Result body read'))
    now = datetime(2026, 12, 9, 18)
    with storage.snapshot() as reader:
        public = reader.recent_results(now, authenticated=True, affiliations=['admin'], day=now.date())
        restricted = reader.recent_results(
            now, public_only=False, authenticated=True, affiliations=['team'], include_days=False)
    assert [row['exp'] for row in public['recent']] == ['public']
    assert public['days'][0]['count'] == 1
    assert [row['exp'] for row in public['selected']['rows']] == ['public']
    assert [row['exp'] for row in restricted['recent']] == ['own', 'public']
    assert not restricted['days']


def test_failed_publication_rolls_back_payload_and_facts(storage):
    name = "result_20261104_010203_a.json"
    storage.put_document("results", name, b'{"system":"old"}')
    def fail():
        raise ValueError("synthetic publication failure")
    with pytest.raises(ValueError):
        storage.put_document("results", name, b'{"system":"new"}', index_metadata=fail)
    assert json.loads(storage.read("results", name))["system"] == "old"
    assert storage.candidates()["rows"][0]["system"] == "old"


@pytest.mark.parametrize("role", ["results", "estimates"])
def test_duplicate_document_rejected_before_replacement(storage, role):
    name = "record.json"
    original = b'{"system":"old","FOM":1.25}'
    storage.put_document(role, name, original)
    with pytest.raises(ValueError, match="Duplicate JSON object member"):
        storage.put_document(role, name, b'{"system":"new","system":"new"}')
    assert storage.read(role, name) == original
    storage.check()


def test_chunk_limit_and_replacement(storage):
    payload = b"x" * (CHUNK_SIZE * 2 + 19)
    storage.put("artifacts", "archive.tgz", io.BytesIO(payload), limit=len(payload))
    with storage.blobs.connect(readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 3
    assert storage.read("artifacts", "archive.tgz") == payload
    with pytest.raises(ValueError):
        storage.put("artifacts", "archive.tgz", io.BytesIO(payload), limit=7)
    assert storage.read("artifacts", "archive.tgz") == payload


def archive_bytes(entries):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return output.getvalue()


def test_input_archive_atomic_replacement(storage):
    raw = archive_bytes([("nested/a.json", b'{"unknown":3}')])
    limits = dict(upload_limit=4096, member_limit=2048, total_limit=2048, count_limit=10)
    assert not storage.replace_inputs("result_a", io.BytesIO(raw), **limits)
    assert storage.read("inputs", "result_a/nested/a.json") == b'{"unknown":3}'
    bad = archive_bytes([("../escape", b"bad")])
    with pytest.raises(ValueError):
        storage.replace_inputs("result_a", io.BytesIO(bad), **limits)
    assert storage.read("input_archives", "result_a") == raw


@pytest.mark.parametrize("name", ["../x", "/abs", "a/../b", "a\\b", "", "a//b", "a/./b"])
def test_unsafe_names_rejected(storage, name):
    with pytest.raises(ValueError):
        storage.put("inputs", name, io.BytesIO(b"x"), limit=1)


def test_identity_sessions_and_expiry(storage, monkeypatch):
    users = EncryptedUserStore(storage)
    users.create_user("synthetic@example.invalid", "synthetic-totp", ["a"])
    assert users.update_affiliations("synthetic@example.invalid", ["b"])
    assert users.get_affiliations("synthetic@example.invalid") == ["b"]
    token = users.create_invitation("new@example.invalid", ["a"])
    assert users.get_invitation(token)["affiliations"] == ["a"]
    sessions = EncryptedSessionCache(storage)
    sessions.set("session:a", {"authenticated": True}, timeout=30)
    assert sessions.get("session:a")["authenticated"]
    import utils.cx_persistence as module
    now = module.time.time()
    monkeypatch.setattr(module.time, "time", lambda: now + 86401)
    assert sessions.get("session:a") is None
    assert users.get_invitation(token) is None
    assert users.has_totp_secret("synthetic@example.invalid")


def test_backup_restore_retains_post_migration_writes(storage):
    storage.put_document("results", "result_20261104_010203_a.json", b'{"system":"A"}')
    storage.put_document("estimates", "estimate_20261104_010203_b.json", b'{"unknown":"new-write"}')
    EncryptedUserStore(storage).create_user("new@example.invalid", "synthetic", [])
    target = storage.path.with_name("backup.db")
    storage.backup(target)
    recovered = CxPersistence(target, storage.storage.key_file, roots=storage.roots)
    assert recovered.read("estimates", "estimate_20261104_010203_b.json") == b'{"unknown":"new-write"}'
    assert EncryptedUserStore(recovered).user_exists("new@example.invalid")
    recovered.rebuild()
    assert recovered.candidates()["total"] == 1


def test_wrong_key_and_instance_binding_fail_closed(storage, tmp_path):
    other = tmp_path / "keys" / "other"
    generate_key(other)
    with pytest.raises(EncryptedDatabaseError):
        CxPersistence(storage.path, other, roots=storage.roots).check()
    with pytest.raises(EncryptedDatabaseError):
        CxPersistence(storage.path, storage.storage.key_file,
                      roots={**storage.roots, "results": str(tmp_path / "elsewhere")}).check()


@pytest.fixture
def encrypted_app(storage, monkeypatch):
    from test_support import build_portal_route_app, install_portal_test_stubs
    install_portal_test_stubs()
    from utils.cx_persistence import configure_persistence
    app = build_portal_route_app(templates_dir=str(Path(__file__).resolve().parents[1] / 'templates'),
        received_dir=storage.roots['results'], estimated_dir=storage.roots['estimates'])
    from routes.api import api_bp
    app.register_blueprint(api_bp)
    app.config.update(RECEIVED_PADATA_DIR=storage.roots['artifacts'],
        RECEIVED_MEASUREMENT_ARTIFACTS_DIR=storage.roots['artifacts'],
        RECEIVED_ESTIMATION_ARTIFACTS_DIR=storage.roots['inputs'])
    app.secret_key = 'synthetic-session-secret'
    app.config.update(INGEST_KEYS={'synthetic-key': 'synthetic-runner'},
        MAX_CONTENT_LENGTH=1024 * 1024 * 5, MAX_ARCHIVE_MEMBER_SIZE=1024 * 1024,
        MAX_ARCHIVE_TOTAL_EXTRACTED_SIZE=1024 * 1024, MAX_ARCHIVE_MEMBER_COUNT=20)
    monkeypatch.setenv('RESULT_SERVER_PERSISTENCE_DB', str(storage.path))
    monkeypatch.setenv('RESULT_SERVER_PERSISTENCE_KEY', str(storage.storage.key_file))
    configure_persistence(app)
    return app


def test_encrypted_api_ingest_query_and_artifacts(encrypted_app, storage):
    app = encrypted_app
    client = app.test_client()
    headers = {'X-API-Key': 'synthetic-key'}
    result = client.post('/api/ingest/result', headers=headers, json={
        'system': 'A', 'code': 'demo', 'Exp': 'e', 'FOM': 123.456,
        'unknown_extension': {'preserve': ['yes', None]},
        'fom_breakdown': {'sections': [{'name': 's', 'artifacts': [
            {'type': 'file_reference', 'path': 'results/archive.tgz'}]}]}})
    assert result.status_code == 200
    saved = result.get_json()
    assert storage.names('results') == [saved['json_file']]
    assert not list(Path(storage.roots['results']).iterdir())
    query = client.get('/api/query/result', query_string={'uuid': saved['id']}, headers=headers)
    assert query.status_code == 200
    assert query.get_json()['unknown_extension']['preserve'] == ['yes', None]
    measurement = archive_bytes([('metrics.csv', b'name,value\nsynthetic,1\n')])
    response = client.post('/api/ingest/measurement-artifact', headers=headers, data={
        'id': saved['id'], 'timestamp': saved['timestamp'], 'artifact_path': 'results/archive.tgz',
        'file': (io.BytesIO(measurement), 'archive.tgz')})
    assert response.status_code == 200
    response = client.get('/api/query/measurement-artifact', headers=headers,
        query_string={'uuid': saved['id'], 'artifact_path': 'results/archive.tgz'})
    assert response.status_code == 200
    assert response.data == measurement
    assert client.get('/api/query/measurement-artifact', headers=headers,
        query_string={'uuid': saved['id'], 'artifact_path': 'results/unreferenced.tgz'}).status_code == 404
    estimate = client.post('/api/ingest/estimate', headers=headers, json={
        'code': 'demo', 'estimate_metadata': {'source_result_uuid': saved['id']}, 'FOM': 0.123})
    assert estimate.status_code == 200
    inputs = archive_bytes([('nested/test.json', b'{"x":1}')])
    response = client.post('/api/ingest/estimation-artifacts', headers=headers, data={
        'id': saved['id'], 'file': (io.BytesIO(inputs), 'inputs.tgz')})
    assert response.status_code == 200
    response = client.get('/api/query/estimation-artifacts', headers=headers, query_string={'uuid': saved['id']})
    assert response.status_code == 200
    assert response.data == inputs
    assert not list(Path(storage.roots['inputs']).iterdir())
    with app.app_context():
        from utils.execution_profiles import ExecutionProfileStore
        with ExecutionProfileStore(str(storage.path)).connect() as conn:
            assert conn.execute('SELECT COUNT(*) FROM result_metadata_index').fetchone()[0] == 2


@pytest.fixture(params=['filesystem', 'encrypted'])
def artifact_query_app(request, storage, encrypted_app):
    if request.param == 'encrypted':
        return encrypted_app, request.param
    from test_support import build_api_route_app
    app = build_api_route_app(
        received_dir=storage.roots['results'],
        received_padata_dir=storage.roots['artifacts'],
        received_estimation_artifacts_dir=storage.roots['inputs'],
        estimated_dir=storage.roots['estimates'])
    app.config['INGEST_KEYS'] = {'synthetic-key': 'synthetic-runner'}
    return app, request.param


@pytest.mark.parametrize('route', ['estimation-artifacts', 'estimation-inputs'])
@pytest.mark.parametrize('outcome', [
    'success', 'unauthenticated', 'invalid_uuid', 'missing_result',
    'missing_archive', 'response_failure', 'storage_failure',
])
def test_artifact_query_acceptance_audit(
        artifact_query_app, route, outcome, monkeypatch, caplog):
    import logging
    import routes.api as api
    app, backend = artifact_query_app
    with app.app_context():
        assert (api.configured_store() is not None) == (backend == 'encrypted')
    client = app.test_client()
    headers = {'X-API-Key': 'synthetic-key'}
    saved = client.post('/api/ingest/result', headers=headers,
                        json={'code': 'demo', 'system': 'A', 'FOM': 1}).get_json()
    payload = archive_bytes([('input.json', b'{"synthetic":true}')])
    if outcome != 'missing_archive':
        response = client.post('/api/ingest/estimation-artifacts', headers=headers,
            data={'id': saved['id'], 'file': (io.BytesIO(payload), 'inputs.tgz')})
        assert response.status_code == 200

    uuid_value = saved['id']
    expected_status = 200
    if outcome == 'unauthenticated':
        headers = {'X-API-Key': 'synthetic-invalid-key'}
        expected_status = 401
    elif outcome == 'invalid_uuid':
        uuid_value = 'invalid'
        expected_status = 400
    elif outcome == 'missing_result':
        uuid_value = '12345678-1234-1234-1234-123456789abc'
        expected_status = 404
    elif outcome == 'missing_archive':
        expected_status = 404

    def fail(*args, **kwargs):
        raise OSError('synthetic preparation failure')

    if outcome == 'response_failure':
        monkeypatch.setattr(api, 'stream_download' if backend == 'encrypted' else 'send_file', fail)
    elif outcome == 'storage_failure':
        if backend == 'encrypted':
            monkeypatch.setattr(CxPersistence, 'exists', fail)
        else:
            monkeypatch.setattr(api.tarfile, 'open', fail)

    caplog.set_level(logging.INFO, logger='benchkit.audit')
    caplog.clear()
    if outcome.endswith('_failure'):
        with pytest.raises(OSError, match='synthetic preparation failure'):
            client.get(f'/api/query/{route}', headers=headers,
                       query_string={'uuid': uuid_value})
    else:
        response = client.get(f'/api/query/{route}', headers=headers,
                              query_string={'uuid': uuid_value})
        assert response.status_code == expected_status
        if outcome == 'success':
            assert response.mimetype == 'application/gzip'
            assert response.headers['Content-Disposition'].startswith('attachment;')
            with tarfile.open(fileobj=io.BytesIO(response.data), mode='r:gz') as archive:
                assert archive.getnames() == ['input.json']
                assert archive.extractfile('input.json').read() == b'{"synthetic":true}'
        response.close()

    accepted = [record for record in caplog.records
                if getattr(record, 'audit_event_type', None) == 'api_query_accepted']
    assert len(accepted) == (1 if outcome == 'success' else 0)
    authenticated = [record for record in caplog.records
                     if getattr(record, 'audit_event_type', None) == 'api_auth_success']
    assert len(authenticated) == (0 if outcome == 'unauthenticated' else 1)
    if accepted:
        fields = accepted[0].audit_fields
        assert fields['actor'] == 'synthetic-runner'
        assert fields['result'] == 'success'
        assert fields['details'] == {'query_type': 'estimation_artifacts'}
        assert fields['endpoint'] == f'/api/query/{route}'
    serialized = repr([getattr(record, 'audit_fields', {}) for record in caplog.records])
    assert 'synthetic-key' not in serialized
    assert 'synthetic-invalid-key' not in serialized
    assert '{"synthetic":true}' not in serialized


def test_encrypted_browser_readers_and_sessions(encrypted_app, storage):
    app = encrypted_app
    from utils.cx_identity import EncryptedUserStore
    app.config['USER_STORE'] = EncryptedUserStore(storage)
    app.config['USER_STORE'].create_user('reader@example.invalid', 'synthetic', ['team'])
    public = 'result_20261104_010203_a.json'
    private = 'result_20261104_010204_b.json'
    storage.put_document('results', public, b'{"code":"demo","system":"A","FOM":1}')
    storage.put_document('results', private, b'{"code":"demo","system":"B","confidential":["team"],"FOM":2}')
    with app.test_request_context('/'):
        from utils.results_loader import load_results_table
        from utils.result_records import load_visible_result_json
        from utils.storage_files import list_names
        assert len(list_names(storage.directory)) == 2
        assert load_visible_result_json(private, storage.directory) is None
        assert load_visible_result_json(private, storage.directory, affiliations=['team'],
                                       public_only=False, authenticated=True)['FOM'] == 2
        with storage.snapshot() as reader:
            rows = load_results_table(storage.directory, storage.roots['artifacts'], query_reader=reader)[0]
            assert len(rows) == 1
    client = app.test_client()
    with client.session_transaction() as session:
        session['authenticated'] = True
        session['user_email'] = 'reader@example.invalid'
    # A new interface instance (as after restart) reads the same signed SID.
    from flask_session.cachelib import CacheLibSessionInterface
    app.session_interface = CacheLibSessionInterface(app, client=EncryptedSessionCache(storage), use_signer=True)
    with client.session_transaction() as session:
        assert session['user_email'] == 'reader@example.invalid'


@pytest.mark.parametrize('source_version', [11, 12])
def test_snapshot_migration_and_recovery(tmp_path, source_version, monkeypatch):
    from utils.cx_migration import import_snapshot, recover_copy
    from utils.execution_profiles import ExecutionProfileStore, normalize_profile
    root = tmp_path / 'snapshot'
    root.mkdir(mode=0o700)
    roots = {}
    for role in ('results', 'estimates', 'artifacts', 'inputs'):
        path = root / role
        path.mkdir(mode=0o700)
        roots[role] = str(path)
    profile = root / 'profile.sqlite3'
    profiles = ExecutionProfileStore(str(profile))
    historical = monkeypatch.context()
    patcher = historical.__enter__()
    if source_version == 11:
        patcher.setattr(ExecutionProfileStore, '_apply_v12', lambda self, conn: None)
    profiles.migrate()
    normalized, errors = normalize_profile(dict(id='sample', display_name='Synthetic profile',
        code='demo', system=['A'], exp=['case'], owner='a', activity='a',
        allocation_project_id='a', status='approved', visibility='public-results'))
    assert not errors
    profiles.upsert_profile(normalized, actor='synthetic')
    run_id = profiles.create_trigger_run(trigger_id='sample-trigger', trigger_type='scheduled',
        status='submission_unknown', dry_run=False, reason='existing-uncertain', payload={'preserve': True})
    historical.__exit__(None, None, None)
    name = 'result_20261104_010203_a.json'
    raw = b'{ "system":"A", "code":"demo", "FOM":12.34567890123, "unknown":{"keep":true} }'
    (Path(roots['results']) / name).write_bytes(raw)
    nested = Path(roots['inputs']) / 'result_a' / 'nested'
    nested.mkdir(parents=True)
    (nested / 'input.json').write_bytes(b'{"original":true}')
    original = {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in root.rglob('*') if path.is_file()}
    for item in ('db', 'keys', 'recovery'):
        (tmp_path / item).mkdir(mode=0o700)
    key = tmp_path / 'keys' / 'key'
    generate_key(key)
    store = CxPersistence(tmp_path / 'db' / 'cx.db', key, roots=roots)
    report = import_snapshot(store, profile_copy=profile, source_roots=roots, identity={
        'users': {'test@example.invalid': {'value': dict(email='test@example.invalid', totp_secret='synthetic', affiliations=['a'])}}})
    assert report['objects']['results'] == 1
    assert store.read('results', name) == raw
    imported = store.read('input_archives', 'result_a')
    with tarfile.open(fileobj=io.BytesIO(imported)) as archive:
        assert archive.extractfile('nested/input.json').read() == b'{"original":true}'
    assert {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob('*') if path.is_file()} == original
    new = 'estimate_20261104_020304_b.json'
    store.put_document('estimates', new, b'{"new":"retained-after-restore"}')
    updated_profile = ExecutionProfileStore(str(store.path), key_file=key)
    updated_profile.upsert_profile({**normalized, 'enabled': False}, actor='changed-after-migration')
    EncryptedUserStore(store).update_affiliations('test@example.invalid', ['changed'])
    backup = tmp_path / 'recovery' / 'cx.db'
    restored = recover_copy(store, backup)
    assert restored.read('estimates', new) == b'{"new":"retained-after-restore"}'
    with store._connect(readonly=True) as before, restored._connect(readonly=True) as after:
        for table in ('execution_profiles', 'execution_profile_scopes', 'execution_profile_events'):
            assert [tuple(row) for row in before.execute('SELECT * FROM ' + table)] == [tuple(row) for row in after.execute('SELECT * FROM ' + table)]
    assert EncryptedUserStore(restored).user_exists('test@example.invalid')
    assert EncryptedUserStore(restored).get_affiliations('test@example.invalid') == ['changed']
    with restored._connect(readonly=True) as conn:
        assert conn.execute('SELECT enabled FROM execution_profiles WHERE id=?', ('sample',)).fetchone()[0] == 0
        assert conn.execute('SELECT status FROM trigger_runs WHERE id=?', (run_id,)).fetchone()[0] == 'submission_unknown'


@pytest.mark.parametrize('source_version', [11, 12])
def test_historical_column_addition_order_preserves_all_profile_rows(tmp_path, monkeypatch, source_version):
    from utils.cx_migration import import_snapshot, recover_copy, verify_profile_rows
    from utils import execution_profiles
    from utils.execution_profiles import ExecutionProfileStore, normalize_profile

    monkeypatch.setattr(execution_profiles, '_utc_now_iso', lambda: '2026-01-03T00:00:00Z')
    for name in ('source', 'target', 'keys', 'recovered'):
        (tmp_path / name).mkdir(mode=0o700)
    roots = {}
    for role in ('results', 'estimates', 'artifacts', 'inputs'):
        directory = tmp_path / 'source' / role
        directory.mkdir(mode=0o700)
        roots[role] = str(directory)
    profile = tmp_path / 'source/profile.sqlite3'
    first = ExecutionProfileStore._apply_v1
    tenth = ExecutionProfileStore._apply_v10

    class HistoricalCreate:
        def __init__(self, connection, declaration):
            self.connection = connection
            self.declaration = declaration

        def executescript(self, statement):
            # These exact declarations were absent from the original CREATEs.
            assert statement.count(self.declaration) == 1
            return self.connection.executescript(statement.replace(self.declaration, '', 1))

        def execute(self, *args):
            return self.connection.execute(*args)

    def original_first(self, conn):
        first(self, HistoricalCreate(conn, "                allocation_project_id TEXT NOT NULL DEFAULT '',\n"))

    def original_tenth(self, conn):
        tenth(self, HistoricalCreate(conn, ",\n                requester_hidden_at TEXT NOT NULL DEFAULT ''"))

    with monkeypatch.context() as history:
        history.setattr(ExecutionProfileStore, '_apply_v1', original_first)
        history.setattr(ExecutionProfileStore, '_apply_v10', original_tenth)
        if source_version == 11:
            history.setattr(ExecutionProfileStore, '_apply_v12', lambda self, conn: None)
        profiles = ExecutionProfileStore(profile)
        profiles.migrate()
        value, errors = normalize_profile(dict(id='historical', display_name='Historical fixture',
            code='demo', system=['A'], exp=['case'], activity='synthetic-activity', owner='synthetic-owner',
            allocation_project_id='synthetic-project', status='approved', visibility='public-results'))
        assert not errors
        profiles.upsert_profile(value, actor='synthetic')
        run_id = profiles.create_trigger_run(trigger_id='historical', trigger_type='scheduled',
            status='submission_unknown', dry_run=True, reason='preserved', payload={'keep': True})
        with profiles.connect() as conn:
            conn.execute("INSERT INTO execution_profile_requests(id,profile_id,status,request_type,created_at,updated_at) "
                         "VALUES(27,'historical','submitted','new_profile','2026-01-01','2026-01-02')")
            conn.execute("INSERT INTO execution_profile_request_events(request_id,event_type,created_at) "
                         "VALUES(27,'submitted','2026-01-01')")
            # Deleted high IDs must not be reused after migration/recovery.
            conn.execute("INSERT INTO execution_profile_request_events(id,request_id,event_type,created_at) "
                         "VALUES(99,27,'synthetic-deleted','2026-01-01')")
            conn.execute('DELETE FROM execution_profile_request_events WHERE id=99')
            conn.commit()
    before = hashlib.sha256(profile.read_bytes()).hexdigest()
    key = tmp_path / 'keys/key'
    generate_key(key)
    store = CxPersistence(tmp_path / 'target/cx.db', key, roots=roots)
    import_snapshot(store, profile_copy=profile, source_roots=roots)
    restored = recover_copy(store, tmp_path / 'recovered/cx.db')
    with closing(sqlite3.connect(profile.as_uri() + '?mode=ro&immutable=1', uri=True)) as source, \
            closing(sqlite3.connect(':memory:')) as expected:
        expected.row_factory = sqlite3.Row
        source.backup(expected)

        class MemoryProfile(ExecutionProfileStore):
            def connect(self):
                return expected

        MemoryProfile(':memory:').migrate()
        for current in (store, restored):
            with current._connect(readonly=True) as destination:
                for table in ('execution_profiles', 'execution_profile_requests'):
                    old_order = [row[1] for row in expected.execute('PRAGMA table_info(' + table + ')')]
                    new_order = [row[1] for row in destination.execute('PRAGMA table_info(' + table + ')')]
                    assert old_order != new_order
                counts = verify_profile_rows(expected, destination)
                assert counts['tables'] >= 14 and counts['rows'] > 0
                assert destination.execute("SELECT allocation_project_id FROM execution_profiles WHERE id='historical'").fetchone()[0] == 'synthetic-project'
                assert destination.execute('SELECT status FROM trigger_runs WHERE id=?', (run_id,)).fetchone()[0] == 'submission_unknown'
                assert destination.execute("SELECT seq FROM sqlite_sequence WHERE name='execution_profile_request_events'").fetchone()[0] == 99
    assert hashlib.sha256(profile.read_bytes()).hexdigest() == before


@pytest.mark.parametrize('definition', [
    'id INTEGER',                              # missing column
    'id INTEGER, value INTEGER',               # changed type
    'id INTEGER, value TEXT, extra TEXT',       # unexpected column
    'id INTEGER, value TEXT NOT NULL',          # changed nullability
    "id INTEGER, value TEXT DEFAULT 'changed'", # changed default
    'id INTEGER PRIMARY KEY, value TEXT',      # changed key
])
def test_named_profile_verification_rejects_incompatible_definitions(definition):
    from utils.cx_migration import _matching_profile_columns, verify_profile_rows
    with closing(sqlite3.connect(':memory:')) as source, closing(sqlite3.connect(':memory:')) as destination:
        source.execute('CREATE TABLE fixture(id INTEGER, value TEXT)')
        destination.execute('CREATE TABLE fixture(' + definition + ')')
        with pytest.raises(ValueError, match='Unsupported Profile snapshot table or columns'):
            _matching_profile_columns(source, destination, 'fixture')
        with pytest.raises(ValueError, match='Unsupported Profile snapshot table or columns'):
            verify_profile_rows(source, destination)


def test_named_profile_verification_keeps_duplicates_values_and_quoted_names():
    from utils.cx_migration import verify_profile_rows
    with closing(sqlite3.connect(':memory:')) as source, closing(sqlite3.connect(':memory:')) as destination:
        source.execute('CREATE TABLE "quoted table"("a" INTEGER, "b" BLOB)')
        destination.execute('CREATE TABLE "quoted table"("b" BLOB, "a" INTEGER)')
        for conn in (source, destination):
            conn.executemany('INSERT INTO "quoted table"(a,b) VALUES(?,?)', [(1, b'opaque'), (1, b'opaque'), (2, None)])
        statements = []
        destination.set_trace_callback(statements.append)
        assert verify_profile_rows(source, destination) == {'tables': 1, 'rows': 3}
        assert not any('SELECT *' in statement.upper() for statement in statements)
        destination.execute('DELETE FROM "quoted table" WHERE rowid=1')
        with pytest.raises(ValueError, match='Profile snapshot rows differ'):
            verify_profile_rows(source, destination)
        destination.execute('INSERT INTO "quoted table"(a,b) VALUES(?,?)', (1, b'changed'))
        with pytest.raises(ValueError, match='Profile snapshot rows differ'):
            verify_profile_rows(source, destination)


def test_named_profile_verification_detects_changed_sequences_and_missing_tables():
    from utils.cx_migration import verify_profile_rows
    with closing(sqlite3.connect(':memory:')) as source, closing(sqlite3.connect(':memory:')) as destination:
        source.execute('CREATE TABLE fixture(id INTEGER PRIMARY KEY AUTOINCREMENT, value TEXT)')
        with pytest.raises(ValueError, match='Unsupported Profile snapshot table or columns'):
            verify_profile_rows(source, destination)
        destination.execute('CREATE TABLE fixture(value TEXT, id INTEGER PRIMARY KEY AUTOINCREMENT)')
        for conn in (source, destination):
            conn.execute("INSERT INTO fixture(id,value) VALUES(99,'synthetic')")
            conn.execute('DELETE FROM fixture')
        assert verify_profile_rows(source, destination) == {'tables': 1, 'rows': 0}
        destination.execute("UPDATE sqlite_sequence SET seq=98 WHERE name='fixture'")
        with pytest.raises(ValueError, match='Profile snapshot sequences differ'):
            verify_profile_rows(source, destination)


def test_legacy_session_copy_continues_and_cannot_revive_after_logout(storage, tmp_path):
    from cachelib import FileSystemCache
    from utils.cx_migration import read_session_snapshot
    directory = tmp_path / 'old-sessions'
    directory.mkdir(mode=0o700)
    cache = FileSystemCache(str(directory), mode=0o600)
    cache.set('session:existing-signed-sid', {'authenticated': True, 'user_email': 'test@example.invalid'}, timeout=1800)
    for key, entry in read_session_snapshot(directory).items():
        with storage.transaction() as conn:
            conn.execute('INSERT INTO cx_values VALUES(?,?,?,?)',
                         ('legacy_sessions', key, json.dumps(entry['value']), entry['expires']))
    sessions = EncryptedSessionCache(storage)
    assert sessions.get('session:existing-signed-sid')['authenticated']
    assert sessions.delete('session:existing-signed-sid')
    assert sessions.get('session:existing-signed-sid') is None


def test_session_copy_rejects_executable_pickle(storage, tmp_path):
    import pickle
    import struct
    import time
    from utils.cx_migration import read_session_snapshot
    directory = tmp_path / 'bad-session'
    directory.mkdir(mode=0o700)
    marker = tmp_path / 'must-not-exist'
    class Executable:
        def __reduce__(self):
            return (os.system, (f'touch {marker}',))
    path = directory / ('a' * 32)
    path.write_bytes(struct.pack('I', int(time.time()) + 1800) + pickle.dumps(Executable()))
    path.chmod(0o600)
    with pytest.raises(ValueError):
        read_session_snapshot(directory)
    assert not marker.exists()


def test_invitation_is_consumed_atomically_once(storage):
    users = EncryptedUserStore(storage)
    token = users.create_invitation('new@example.invalid', ['a'])
    assert users.register_invited_user(token, 'new@example.invalid', 'synthetic', ['a'])
    assert not users.register_invited_user(token, 'new@example.invalid', 'different', ['a'])
    assert users.get_user('new@example.invalid')['totp_secret'] == 'synthetic'


def test_upload_spool_is_encrypted_bounded_and_removed(storage):
    from utils.cx_upload import EncryptedUpload, PAGE_SIZE
    from werkzeug.exceptions import RequestEntityTooLarge
    payload = b'synthetic-upload-plaintext' * (PAGE_SIZE // 12)
    before = set(storage.path.parent.iterdir())
    stream = EncryptedUpload(storage.path.parent, len(payload) + 10)
    stream.write(payload)
    directory = Path(stream.directory.name)
    assert stream.seek(0) == 0
    assert stream.read() == payload
    for path in (directory / 'data').iterdir():
        assert b'synthetic-upload-plaintext' not in path.read_bytes()
    stream.seek(0)
    stream.write(b'changed')
    stream.seek(0)
    assert stream.read(7) == b'changed'
    stream.seek(0, 2)
    with pytest.raises(RequestEntityTooLarge):
        stream.write(b'x' * 11)
    stream.close()
    assert not directory.exists()
    assert set(storage.path.parent.iterdir()) == before


def test_download_pins_a_snapshot_across_concurrent_replacement(storage):
    payload = b'a' * (CHUNK_SIZE + 1)
    storage.put('artifacts', 'a.tgz', io.BytesIO(payload), limit=len(payload))
    reading = storage.chunks('artifacts', 'a.tgz')
    first = next(reading)
    storage.put('artifacts', 'a.tgz', io.BytesIO(b'new'), limit=3)
    assert first + b''.join(reading) == payload
    assert storage.read('artifacts', 'a.tgz') == b'new'


def test_interrupted_writer_and_explicit_fact_rebuild(storage):
    name = 'result_20261104_010203_a.json'
    with pytest.raises(KeyboardInterrupt):
        with storage.transaction() as conn:
            storage.put_document('results', name, b'{"system":"A"}', conn=conn)
            raise KeyboardInterrupt()
    assert storage.names('results') == []
    storage.put_document('results', name, b'{"system":"A"}')
    with storage._connect() as conn:
        conn.execute("UPDATE query_records SET facts='{}'")
        conn.commit()
    with pytest.raises(EncryptedDatabaseError):
        storage.check()
    storage.rebuild()
    storage.check()


def test_get_failure_never_falls_back_to_stale_json(encrypted_app, storage):
    name = 'result_20261104_010203_a.json'
    (Path(storage.directory) / name).write_text('{"system":"stale"}')
    client = encrypted_app.test_client()
    assert client.get('/api/query/result?system=stale&code=demo', headers={'X-API-Key': 'synthetic-key'}).status_code == 404
    storage.storage.key_file.unlink()
    response = client.get('/api/query/result?system=stale&code=demo', headers={'X-API-Key': 'synthetic-key'})
    assert response.status_code == 503
    assert b'stale' not in response.data


def test_disk_full_rolls_back_the_whole_receipt(storage):
    name = 'result_20261104_010203_a.json'
    storage.put_document('results', name, b'{"kept":true}')
    with pytest.raises(EncryptedDatabaseError):
        with storage.transaction() as conn:
            pages = conn.execute('PRAGMA page_count').fetchone()[0]
            conn.execute('PRAGMA max_page_count=' + str(pages + 2))
            storage.put_document('results', name, json.dumps({'large': 'x' * CHUNK_SIZE}).encode(), conn=conn)
    assert storage.read('results', name) == b'{"kept":true}'
    storage.check()


def test_process_exit_before_commit_preserves_previous_generation(storage):
    import subprocess
    storage.put_document('results', 'result_20261104_010203_a.json', b'{"system":"kept"}')
    script = '''
import os, sys
from utils.cx_persistence import CxPersistence
store = CxPersistence.open_existing(sys.argv[1], sys.argv[2])
with store.transaction() as conn:
    store.put_document('results', 'result_20261104_010203_a.json', b'{"system":"uncommitted"}', conn=conn)
    os._exit(17)
'''
    result = subprocess.run([sys.executable, '-B', '-c', script, str(storage.path), str(storage.storage.key_file)],
        env={**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1])},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    assert result.returncode == 17
    assert json.loads(storage.read('results', 'result_20261104_010203_a.json'))['system'] == 'kept'
    storage.check()


def test_parallel_writers_preserve_all_documents_and_counts(storage):
    from concurrent.futures import ThreadPoolExecutor
    def write(number):
        storage.put_document('results', f'result_20261104_010203_{number}.json',
                             json.dumps({'system': 'A', 'FOM': number}).encode())
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(write, range(12)))
    assert storage.candidates()['total'] == len(storage.names('results')) == 12
    storage.check()


def test_legacy_and_encrypted_search_reports_and_csv_agree(tmp_path):
    from datetime import date
    import csv
    from utils.cx_migration import import_snapshot
    from test_result_query_index import indexed
    from utils.results_loader import load_results_table
    from utils.node_hours import aggregate_node_hours
    from utils.performance_telemetry import build_performance_telemetry
    from utils.profile_usage_overview import build_profile_usage_overview
    from utils.evidence_snapshot import build_evidence_snapshot, EVIDENCE_SNAPSHOT_CSV_COLUMNS
    _, results, estimates, archives, profile = indexed.__wrapped__(tmp_path)
    inputs = tmp_path / 'inputs'
    inputs.mkdir(mode=0o700)
    for name in ('cipher', 'keys'):
        (tmp_path / name).mkdir(mode=0o700)
    key = tmp_path / 'keys' / 'key'
    generate_key(key)
    roots = dict(results=str(results), estimates=str(estimates), artifacts=str(archives), inputs=str(inputs))
    store = CxPersistence(tmp_path / 'cipher' / 'cx.db', key, roots=roots)
    import_snapshot(store, profile_copy=profile, source_roots=roots)
    calls = [
        (aggregate_node_hours, (str(results), 2026, 'monthly'), (str(results), 2026, 'monthly'), {}),
        (build_profile_usage_overview, (str(results), profile), (str(results), str(store.path)), {}),
        (build_performance_telemetry, (str(results), str(estimates)), (str(results), str(estimates)), {}),
        (build_evidence_snapshot, (str(results), str(estimates)), (str(results), str(estimates)),
         dict(generated_at='2026-11-04T00:00:00Z', app_support_rows=[])),
    ]
    app = Flask(__name__)
    from routes.results import results_bp
    app.register_blueprint(results_bp, url_prefix='/results')
    for system in ('', 'Fugaku', 'DemoSystem', 'Absent'):
        for since, until in ((date(2026, 4, 1), date(2027, 4, 1)), (date(2026, 9, 1), date(2026, 10, 1))):
            selection = dict(code='genesis', system=system, since=since, until=until)
            for function, legacy_args, encrypted_args, kwargs in calls:
                expected = function(*legacy_args, selection=selection, **kwargs)
                if function is build_profile_usage_overview:
                    assert expected['path'] == profile
                    expected = {**expected, 'path': str(store.path)}
                with app.app_context():
                    app.extensions['cx_persistence'] = store
                    with store.snapshot() as reader:
                        actual = function(*encrypted_args, selection=selection, record_source=reader, **kwargs)
                    del app.extensions['cx_persistence']
                assert actual == expected, (function.__name__, selection)
                if function is build_evidence_snapshot:
                    def export(report):
                        output = io.StringIO()
                        writer = csv.DictWriter(output, fieldnames=EVIDENCE_SNAPSHOT_CSV_COLUMNS)
                        writer.writeheader()
                        for row in report['rows']:
                            writer.writerow({column: row.get(column, '') for column in EVIDENCE_SNAPSHOT_CSV_COLUMNS})
                        return output.getvalue()
                    assert export(actual) == export(expected)
    for public, authenticated, affiliations in ((True, False, []), (False, True, ['a']),
            (False, True, ['a', 'b']), (False, True, ['admin']), (False, False, ['admin'])):
        for system in (None, 'Fugaku', 'Absent'):
            kwargs = dict(public_only=public, authenticated=authenticated, affiliations=affiliations,
                          filter_system=system, filter_code='genesis', per_page=50, page=2,
                          padata_directory=str(archives))
            with app.test_request_context():
                expected = load_results_table(str(results), **kwargs)
                app.extensions['cx_persistence'] = store
                with store.snapshot() as reader:
                    actual = load_results_table(str(results), query_reader=reader, **kwargs)
                del app.extensions['cx_persistence']
            assert actual == expected


def test_browser_pages_use_encrypted_records(encrypted_app, storage):
    from test_support import StaticAffiliationUserStore
    app = encrypted_app
    app.config['USER_STORE'] = StaticAffiliationUserStore({'admin@example.invalid': ['admin']})
    name = 'result_20261104_010203_00000000-0000-0000-0000-000000000001.json'
    storage.put_document('results', name, b'{"code":"genesis","system":"Fugaku","FOM":12,"Exp":"SYNTHETIC"}')
    client = app.test_client()
    with client.session_transaction() as session:
        session['authenticated'] = True
        session['user_email'] = 'admin@example.invalid'
        session['user_affiliations'] = ['admin']
        from test_support import authorize_test_session
        authorize_test_session(app, session)
    for path in ('/results/?search=1', '/results/confidential?search=1',
                 '/results/usage?run=1&report=node_hours',
                 '/results/usage?run=1&report=profiles',
                 '/results/usage?run=1&report=performance',
                 '/results/usage?run=1&report=evidence',
                 '/results/usage/evidence-snapshot.csv', '/estimated/', '/estimated/version-checks'):
        response = client.get(path)
        assert response.status_code == 200, (path, response.status_code)


def test_encrypted_guards_are_atomic_expiring_and_backup_compatible(storage, monkeypatch):
    from utils.cx_security_state import EncryptedSecurityState
    from concurrent.futures import ThreadPoolExecutor
    state = EncryptedSecurityState(storage)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: state.claim_once('replay', 90), range(8)))
    assert sum(results) == 1
    assert [state.increment_with_ttl('limit', 60) for _ in range(3)] == [1, 2, 3]
    storage.backup(storage.path.with_name('guards-backup.db'))
    recovered = EncryptedSecurityState(CxPersistence.open_existing(storage.path.with_name('guards-backup.db'), storage.storage.key_file))
    assert not recovered.claim_once('replay', 90)
    assert recovered.get('limit') == 3
    import utils.cx_security_state as module
    now = module.time.time()
    monkeypatch.setattr(module.time, 'time', lambda: now + 91)
    assert recovered.get('limit') is None
    assert recovered.claim_once('replay', 90)


def test_identity_export_preserves_invitation_and_security_guard_expiry(storage):
    import fakeredis
    from utils.user_store import UserStore
    from utils.cx_migration import export_identity
    redis = fakeredis.FakeRedis(decode_responses=True)
    source = UserStore(redis, 'synthetic:')
    source.create_user('test@example.invalid', 'synthetic', ['a'])
    invitation = source.create_invitation('new@example.invalid', ['a'])
    redis.setex('synthetic:totp_used:test@example.invalid:000000', 90, '1')
    exported = export_identity(source)
    assert exported['users']['test@example.invalid']['value']['totp_secret'] == 'synthetic'
    assert exported['invitations'][invitation]['expires'] is not None
    assert exported['guards']['synthetic:totp_used:test@example.invalid:000000']['value'] == 1
    assert redis.exists('synthetic:totp_used:test@example.invalid:000000')


@pytest.mark.parametrize('value', [None, float('nan'), float('inf'), -0.0, 'unknown'])
def test_original_scientific_json_values_are_not_reinterpreted(storage, value):
    raw = json.dumps({'FOM': value, 'unknown': {'preserve': value}}).encode()
    storage.put_document('results', 'result_20261104_010203_a.json', raw)
    assert storage.read('results', 'result_20261104_010203_a.json') == raw
    storage.check()


def test_existing_signed_session_key_failure_is_503_not_logout(encrypted_app, storage):
    client = encrypted_app.test_client()
    with client.session_transaction() as session:
        session['authenticated'] = True
        session['user_email'] = 'synthetic@example.invalid'
    storage.storage.key_file.unlink()
    response = client.get('/results/?search=1')
    assert response.status_code == 503
    assert 'Set-Cookie' not in response.headers


def test_trigger_budget_identity_uses_encrypted_store_without_redis(encrypted_app, storage, monkeypatch):
    from utils.budget_profile_binding import current_actor
    from utils.cx_identity import identity_from_environment
    EncryptedUserStore(storage).create_user('grant@example.invalid', 'synthetic', ['admin'])
    import redis
    monkeypatch.setattr(redis, 'from_url', lambda *args, **kwargs: pytest.fail('Redis must not be contacted'), raising=False)
    assert current_actor('grant@example.invalid').is_admin
    assert identity_from_environment().user_exists('grant@example.invalid')


def test_profile_binding_cannot_silently_use_plaintext(encrypted_app, storage, tmp_path):
    from utils.execution_profiles import ExecutionProfileStore
    other = tmp_path / 'wrong-plain.db'
    with encrypted_app.app_context(), pytest.raises(EncryptedDatabaseError):
        ExecutionProfileStore(str(other)).migrate()
    assert not other.exists()


def test_artifact_staging_does_not_block_identity_or_result_publication(storage):
    from threading import Event
    from concurrent.futures import ThreadPoolExecutor
    import time
    entered, release = Event(), Event()
    class Paused:
        done = False
        def read(self, size):
            if self.done:
                return b''
            self.done = True
            entered.set()
            if not release.wait(10):
                raise RuntimeError('Synthetic staging wait expired')
            return b'large-object-placeholder'
    with ThreadPoolExecutor(max_workers=1) as pool:
        upload = pool.submit(storage.put, 'artifacts', 'staged.tgz', Paused(), limit=100)
        try:
            assert entered.wait(5)
            started = time.monotonic()
            storage.value_set('guards', 'synthetic', 1, ttl=60)
            storage.put_document('results', 'result_20261104_010203_a.json', b'{"written":true}')
            assert time.monotonic() - started < 2
            assert storage.names('artifacts') == []
        finally:
            release.set()
        upload.result(timeout=10)
    assert storage.read('artifacts', 'staged.tgz') == b'large-object-placeholder'


def test_unpublished_artifact_generation_is_not_visible(storage, monkeypatch):
    storage.put('artifacts', 'a.tgz', io.BytesIO(b'kept'), limit=4)
    with monkeypatch.context() as patch:
        def fail(*args):
            raise ValueError('Synthetic pointer publication failure')
        patch.setattr(storage, '_publish_blob', fail)
        with pytest.raises(ValueError):
            storage.put('artifacts', 'a.tgz', io.BytesIO(b'unpublished'), limit=11)
    assert storage.read('artifacts', 'a.tgz') == b'kept'
    with storage.blobs.connect(readonly=True) as conn:
        assert conn.execute('SELECT COUNT(DISTINCT generation) FROM objects').fetchone()[0] == 2
    storage.check()


def test_metadata_first_backup_keeps_old_references_during_replacement(storage, monkeypatch):
    storage.put('artifacts', 'a.tgz', io.BytesIO(b'old'), limit=3)
    original = storage.storage.backup
    def backup_then_replace(destination):
        original(destination)
        storage.put('artifacts', 'a.tgz', io.BytesIO(b'new'), limit=3)
    monkeypatch.setattr(storage.storage, 'backup', backup_then_replace)
    target = storage.path.with_name('snapshot.db')
    storage.backup(target)
    recovered = CxPersistence.open_existing(target, storage.storage.key_file)
    assert recovered.read('artifacts', 'a.tgz') == b'old'
    assert storage.read('artifacts', 'a.tgz') == b'new'


@pytest.mark.parametrize("journal", ["delete", "wal"])
def test_trigger_during_capture_source_check(storage, monkeypatch, capsys, journal):
    from trigger_runner import main

    monkeypatch.setenv("RESULT_SERVER_PERSISTENCE_DB", str(storage.path))
    monkeypatch.setenv("RESULT_SERVER_PERSISTENCE_KEY", str(storage.storage.key_file))
    with storage.storage.connect() as conn:
        assert conn.execute("PRAGMA journal_mode=" + journal).fetchone()[0] == journal
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000

    entered, release = Event(), Event()
    require_owner = storage.blobs.require_owner

    def hold_source_reader(instance_id):
        # The real source check has already read cx_state inside its transaction.
        entered.set()
        assert release.wait(15)
        return require_owner(instance_id)

    monkeypatch.setattr(storage.blobs, "require_owner", hold_source_reader)

    def capture():
        copy = storage.backup(storage.path.with_name("copy.db"))
        copy.check()
        storage.check()

    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(capture)
        try:
            assert entered.wait(10)
            status = main(["--db", str(storage.path), "--dry-run"])
        finally:
            release.set()
        task.result()

    stdout, stderr = capsys.readouterr()
    assert str(storage.path) not in stderr and str(storage.storage.key_file) not in stderr
    events = [json.loads(line) for line in stderr.splitlines()]
    phases = [e for e in events if e["event"] == "cx_backup"]
    assert [(e["phase"], e["state"]) for e in phases] == [
        (phase, state) for phase in ("metadata_copy", "artifact_copy", "source_check")
        for state in ("start", "end")
    ]
    assert all(e["ok"] and e["elapsed_ms"] >= 0 for e in phases[1::2])
    assert [e["monotonic_ns"] for e in phases] == sorted(e["monotonic_ns"] for e in phases)
    if journal == "delete":
        assert status == 1 and stdout == ""
        failure = events[-2]
        assert failure == dict(event="trigger_lock_failed", stage="commit", reason="SQLITE_BUSY",
                               elapsed_ms=failure["elapsed_ms"])
        assert failure["elapsed_ms"] >= 4900
        assert len(events) == 7
    else:
        assert status == 0 and json.loads(stdout) == []
        assert events == phases
    with storage.storage.connect(readonly=True) as conn:
        assert not conn.execute("SELECT 1 FROM trigger_runner_lock WHERE locked_until > updated_at").fetchone()


def test_capture_failure_marks_end_without_exception_text(storage, monkeypatch, capsys):
    def fail(destination):
        raise OSError("synthetic-secret")

    monkeypatch.setattr(storage.storage, "backup", fail)
    with pytest.raises(OSError):
        storage.backup(storage.path.with_name("copy.db"))
    output = capsys.readouterr().err
    assert "synthetic-secret" not in output and str(storage.path) not in output
    start, end = map(json.loads, output.splitlines())
    assert start["phase"] == end["phase"] == "metadata_copy"
    assert start["state"] == "start" and end["state"] == "end" and end["ok"] is False


def test_trigger_write_conflict_is_distinct_from_commit(storage, monkeypatch, capsys):
    from trigger_runner import main

    monkeypatch.setenv("RESULT_SERVER_PERSISTENCE_DB", str(storage.path))
    monkeypatch.setenv("RESULT_SERVER_PERSISTENCE_KEY", str(storage.storage.key_file))
    with storage.storage.connect() as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert main(["--db", str(storage.path), "--dry-run"]) == 1
        writer.rollback()
    stdout, stderr = capsys.readouterr()
    assert stdout == ""
    event = json.loads(stderr)
    assert event == dict(event="trigger_lock_failed", stage="write", reason="SQLITE_BUSY",
                         elapsed_ms=event["elapsed_ms"])
    assert event["elapsed_ms"] >= 4900
    with storage.storage.connect(readonly=True) as conn:
        assert not conn.execute("SELECT 1 FROM trigger_runner_lock").fetchone()


def test_wrong_artifact_pair_is_rejected_even_with_the_same_key(storage):
    other = CxPersistence(storage.path.with_name('other.db'), storage.storage.key_file, roots=storage.roots)
    other.initialize()
    mismatch = CxPersistence(storage.path, storage.storage.key_file, roots=storage.roots, artifact_path=other.blobs.path)
    with pytest.raises(EncryptedDatabaseError):
        mismatch.check()


def test_common_dot_prefixed_tar_paths_are_preserved(storage):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode='w') as archive:
        directory = tarfile.TarInfo('.')
        directory.type = tarfile.DIRTYPE
        archive.addfile(directory)
        item = tarfile.TarInfo('./nested/input.json')
        item.size = 2
        archive.addfile(item, io.BytesIO(b'{}'))
    storage.replace_inputs('result_a', io.BytesIO(output.getvalue()), upload_limit=32768,
        member_limit=1024, total_limit=1024, count_limit=10)
    assert storage.read('inputs', 'result_a/nested/input.json') == b'{}'
    with tarfile.open(fileobj=io.BytesIO(storage.read('input_archives', 'result_a'))) as archive:
        assert archive.extractfile('nested/input.json').read() == b'{}'


@pytest.mark.parametrize('package', ['utils', 'result_server.utils'])
def test_headless_profile_commands_keep_their_standard_library_backend(tmp_path, package):
    import subprocess
    script = '''
import importlib.abc, sys
class NoFlask(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'flask' or fullname.startswith('flask.'):
            raise ModuleNotFoundError('Flask deliberately unavailable in headless fixture')
sys.meta_path.insert(0, NoFlask())
from importlib import import_module
ExecutionProfileStore = import_module(sys.argv[2] + '.execution_profiles').ExecutionProfileStore
store = ExecutionProfileStore(sys.argv[1])
store.migrate()
with store.connect() as conn:
    assert conn.execute('SELECT MAX(version) FROM schema_migrations').fetchone()[0] == 12
'''
    env = {key: value for key, value in os.environ.items() if not key.startswith('RESULT_SERVER_PERSISTENCE_')}
    if package == 'utils':
        env['PYTHONPATH'] = str(Path(__file__).resolve().parents[1])
    else:
        env.pop('PYTHONPATH', None)
    result = subprocess.run([sys.executable, '-B', '-c', script, str(tmp_path / 'headless.db'), package],
                            cwd=Path(__file__).resolve().parents[2], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    assert result.returncode == 0, result.stderr.decode()


@pytest.mark.parametrize('entry', ['module', 'script'])
@pytest.mark.parametrize('operation', ['check', 'rebuild-estimate-list-copy'])
def test_copy_cli_runs_without_pythonpath(storage, entry, operation):
    import subprocess
    root = Path(__file__).resolve().parents[2]
    plan = storage.path.parent / 'cli-plan.json'
    plan.write_text(json.dumps(dict(database=str(storage.path), key_file=str(storage.storage.key_file))))
    plan.chmod(0o600)
    command = (['-m', 'result_server.cx_storage'] if entry == 'module'
               else ['result_server/cx_storage.py'])
    env = {key: value for key, value in os.environ.items() if key != 'PYTHONPATH'}
    result = subprocess.run([sys.executable, '-B', *command, operation, '--plan', str(plan)],
                            cwd=root, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['status'] == 'success'
    assert str(storage.path) not in result.stdout + result.stderr


def test_package_profile_identity_and_receipt_share_the_same_transaction(storage):
    import subprocess
    script = '''
import sys
from result_server.utils.cx_persistence import CxPersistence, _transaction
from result_server.utils.profile_storage import _transaction as profile_transaction
from result_server.utils.execution_profiles import ExecutionProfileStore
from result_server.utils.cx_identity import identity_from_environment
assert _transaction is profile_transaction
users = identity_from_environment()
users.create_user('fixture@example.invalid', 'synthetic', ['team'])
assert users.get_affiliations('fixture@example.invalid') == ['team']
profiles = ExecutionProfileStore(sys.argv[1])
profiles.migrate()
with users.storage.transaction() as connection:
    with profiles.connect() as same:
        assert same is connection
assert 'utils.profile_storage' not in sys.modules
users.storage.check()
'''
    env = {key: value for key, value in os.environ.items()
           if key != 'PYTHONPATH' and not key.startswith('RESULT_SERVER_PERSISTENCE_')}
    env.update(RESULT_SERVER_PERSISTENCE_DB=str(storage.path),
               RESULT_SERVER_PERSISTENCE_KEY=str(storage.storage.key_file))
    result = subprocess.run([sys.executable, '-B', '-c', script, str(storage.path)],
                            cwd=Path(__file__).resolve().parents[2], env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_artifact_disk_full_keeps_the_previous_pointer(storage):
    storage.put('artifacts', 'a.tgz', io.BytesIO(b'kept'), limit=4)
    with pytest.raises(EncryptedDatabaseError):
        with storage.blobs.stage() as (generation, conn):
            pages = conn.execute('PRAGMA page_count').fetchone()[0]
            conn.execute('PRAGMA max_page_count=' + str(pages + 2))
            storage.blobs.put(generation, 'artifacts', 'a.tgz', io.BytesIO(b'x' * CHUNK_SIZE),
                              limit=CHUNK_SIZE, conn=conn)
    assert storage.read('artifacts', 'a.tgz') == b'kept'
    storage.check()


def test_copy_cli_checks_and_recovers_both_encrypted_files(storage, capsys):
    from cx_storage import main
    plan = storage.path.parent / 'copy-plan.json'
    target = storage.path.with_name('cli-copy.db')
    plan.write_text(json.dumps(dict(database=str(storage.path), key_file=str(storage.storage.key_file), destination=str(target))))
    plan.chmod(0o600)
    storage.put('artifacts', 'a.tgz', io.BytesIO(b'kept'), limit=4)
    assert main(['check', '--plan', str(plan)]) == 0
    assert main(['backup-copy', '--plan', str(plan)]) == 0
    assert CxPersistence.open_existing(target, storage.storage.key_file).read('artifacts', 'a.tgz') == b'kept'
    lines = capsys.readouterr().out.splitlines()
    assert all(json.loads(line)['status'] == 'success' for line in lines)
    assert str(storage.path) not in '\n'.join(lines)


def test_failed_import_cannot_be_loaded_as_a_runtime(storage, tmp_path, monkeypatch):
    from utils.cx_migration import import_snapshot
    from utils.cx_persistence import configure_persistence
    from utils.execution_profiles import ExecutionProfileStore
    source = tmp_path / 'profile.db'
    ExecutionProfileStore(str(source)).migrate()
    (Path(storage.roots['results']) / 'broken.json').write_bytes(b'not-json')
    target = CxPersistence(storage.path.with_name('partial.db'), storage.storage.key_file, roots=storage.roots)
    with pytest.raises(ValueError):
        import_snapshot(target, profile_copy=source, source_roots=storage.roots)
    monkeypatch.setenv('RESULT_SERVER_PERSISTENCE_DB', str(target.path))
    monkeypatch.setenv('RESULT_SERVER_PERSISTENCE_KEY', str(target.storage.key_file))
    app = Flask(__name__)
    app.config.update(RECEIVED_DIR=storage.roots['results'], ESTIMATED_DIR=storage.roots['estimates'],
        RECEIVED_MEASUREMENT_ARTIFACTS_DIR=storage.roots['artifacts'], RECEIVED_ESTIMATION_ARTIFACTS_DIR=storage.roots['inputs'])
    with pytest.raises(EncryptedDatabaseError):
        configure_persistence(app)


def test_recovered_pair_boots_a_fresh_application_with_continued_session(tmp_path, monkeypatch):
    from test_support import install_portal_test_stubs
    install_portal_test_stubs()
    import redis
    class NoNetwork:
        def __getattr__(self, name):
            raise AssertionError('Redis/network use forbidden in encrypted recovery fixture')
    monkeypatch.setattr(redis, 'from_url', lambda *args, **kwargs: NoNetwork(), raising=False)
    from app import create_app
    for name in list(os.environ):
        if name.startswith('RESULT_SERVER_'):
            monkeypatch.delenv(name)
    monkeypatch.setenv('REDIS_URL', 'redis://127.0.0.1/0')
    monkeypatch.setenv('TOTP_ISSUER', 'Synthetic')
    base = tmp_path / 'logical'
    base.mkdir(mode=0o700)
    roots = dict(results=str(base / 'received'), estimates=str(base / 'estimated_results'),
                 artifacts=str(base / 'received_padata'), inputs=str(base / 'received_estimation_artifacts'))
    for name in ('private', 'keys', 'recovery'):
        (tmp_path / name).mkdir(mode=0o700)
    key = tmp_path / 'keys' / 'key'
    generate_key(key)
    store = CxPersistence(tmp_path / 'private' / 'cx.db', key, roots=roots)
    store.initialize()
    settings = dict(FLASK_SECRET_KEY='s' * 64, RESULT_SERVER_KEYS='synthetic-runner:' + 'x' * 40,
        RESULT_SERVER_PERSISTENCE_DB=str(store.path), RESULT_SERVER_PERSISTENCE_KEY=str(key),
        RESULT_SERVER_REDIS_PREFIX='synthetic:', FLASK_DEBUG='0')
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    source = create_app(prefix='/offline', base_dir=str(base))
    EncryptedUserStore(store).create_user('reader@example.invalid', 'synthetic', ['team'])
    client = source.test_client()
    with client.session_transaction() as session:
        session['authenticated'] = True
        session['user_email'] = 'reader@example.invalid'
    response = client.post('/offline/api/ingest/result', headers={'X-API-Key': 'x' * 40}, json={
        'code': 'demo', 'system': 'Synthetic', 'FOM': 1.23456789012345})
    assert response.status_code == 200
    saved = response.get_json()
    store.put('artifacts', 'a.tgz', io.BytesIO(b'new-bytes'), limit=9)
    EncryptedUserStore(store).update_affiliations('reader@example.invalid', ['changed'])
    target = tmp_path / 'recovery' / 'cx.db'
    store.backup(target)
    monkeypatch.setenv('RESULT_SERVER_PERSISTENCE_DB', str(target))
    recovered = create_app(prefix='/offline', base_dir=str(base))
    other = recovered.test_client()
    cookie_name = source.config['SESSION_COOKIE_NAME']
    other.set_cookie(cookie_name, client.get_cookie(cookie_name).value)
    with other.session_transaction() as session:
        assert session['authenticated']
        assert session['user_email'] == 'reader@example.invalid'
    response = other.get('/offline/api/query/result', headers={'X-API-Key': 'x' * 40}, query_string={'uuid': saved['id']})
    assert response.status_code == 200
    assert response.get_json()['FOM'] == 1.23456789012345
    assert recovered.config['USER_STORE'].get_affiliations('reader@example.invalid') == ['changed']
    assert recovered.extensions['cx_persistence'].read('artifacts', 'a.tgz') == b'new-bytes'


def test_uuid_lookup_uses_the_index_and_preserves_duplicate_filename_order(encrypted_app, storage, monkeypatch):
    identifier = '00000000-0000-0000-0000-000000000001'
    for stamp, value in (('010203', 'old'), ('020304', 'new')):
        name = f'result_20261104_{stamp}_{identifier}.json'
        storage.put_document('results', name, json.dumps({'_server_uuid': identifier, 'value': value}).encode())
    assert storage.candidates()['total'] == 2
    storage.rebuild()
    storage.check()
    monkeypatch.setattr(CxPersistence, 'names', lambda *args, **kwargs: pytest.fail('UUID lookup must not scan document names'))
    response = encrypted_app.test_client().get('/api/query/result', query_string={'uuid': identifier},
                                               headers={'X-API-Key': 'synthetic-key'})
    assert response.status_code == 200
    assert response.get_json()['value'] == 'new'


def test_pa_permissions_share_one_read_snapshot_and_refresh_on_next_request(storage, monkeypatch):
    from utils.result_file import get_file_confidential_tags
    identifier = "c08f11d2-c602-4313-b2c6-20f4143c6710"
    artifact = f"padata_20261119_010203_{identifier}.tgz"
    first = f"result-{identifier.upper()}.json"
    storage.put_document("results", first, b'{"confidential":["alpha"]}', update_metadata=False)

    def set_declared(tag):
        payload = {"_server_uuid": identifier.upper(), "confidential": [tag]}
        storage.put_document("results", "older.json", json.dumps(payload).encode(), update_metadata=False)

    set_declared("beta")
    app = Flask(__name__)
    app.extensions["cx_persistence"] = storage
    connect = storage._connect
    opens = []

    def measured(*args, **kwargs):
        opens.append(kwargs.get("readonly"))
        return connect(*args, **kwargs)

    monkeypatch.setattr(storage, "_connect", measured)
    with app.app_context():
        assert set(get_file_confidential_tags(artifact, storage.roots["results"])) == {"alpha", "beta"}
        assert opens == [True]
        set_declared("gamma")
        opens.clear()
        assert set(get_file_confidential_tags(artifact, storage.roots["results"])) == {"alpha", "gamma"}
        assert opens == [True]
