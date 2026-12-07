"""Generated stores only; host isolation and coordinated replacement are operator tests."""
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_cx_persistence import storage, encrypted_app
from test_session_revocation import portal
from test_runner_observation_ingest import portal as observation_portal
from test_execution_tracking import setup as tracking_setup
import test_session_revocation as revocation
from utils.cx_persistence import CxPersistence, configure_persistence
from utils.cx_identity import EncryptedUserStore
from utils.execution_evidence import validate_evidence, _envelope


def declaration():
    return json.loads((Path(__file__).parents[1] / 'update-contract.json').read_text())


def evidence():
    return dict(version=1, source='manual', record_id=1,
        project='gitlab.example.org/group/app', pipeline_id=42,
        observed_at='2026-12-05T00:00:00Z',
        pipelines=[dict(project='gitlab.example.org/group/app', id=42, parent=None, status='running')],
        jobs=[dict(project='gitlab.example.org/group/app', pipeline_id=42, id=1,
            name='run', stage='run', phase='queue', status='running', compute=None)])


def test_update_storage_forward(storage, tmp_path):
    contract = declaration()
    assert contract['startup'] == 'no_migration'
    assert contract['authentication'] == 'current_identity_revocation_v1'
    for stores in contract['stores'].values():
        for row in stores.values():
            assert set(row['writes']) <= set(row['reads'])
            assert row['reads'] == sorted(set(row['reads']))
    baseline = os.environ.get('CX_UPDATE_BASELINE')
    if baseline:
        root = Path(baseline)
        assert (root / 'result_server/utils/cx_persistence.py').is_file()
        legacy = tmp_path / 'legacy'
        legacy.mkdir(mode=0o700)
        script = '''
import sys,json
from pathlib import Path
sys.path.insert(0,sys.argv[1]+'/result_server')
from utils.cx_persistence import CxPersistence
from utils.encrypted_sqlite import generate_key
p=Path(sys.argv[2]);(p/'data').mkdir(mode=0o700);(p/'keys').mkdir(mode=0o700)
key=p/'keys/key';generate_key(key)
roots={role:str(p/role) for role in ('results','estimates','artifacts','inputs')}
for value in roots.values():Path(value).mkdir(mode=0o700)
s=CxPersistence(p/'data/legacy.db',key,roots=roots);s.initialize()
s.put_document('results','record.json',b'{"system":"synthetic","FOM":1.25}')
'''
        run = subprocess.run([sys.executable, '-B', '-c', script, str(root), str(legacy)],
            capture_output=True, timeout=60)
        assert run.returncode == 0, 'Baseline synthetic store creation failed'
        old = CxPersistence.open_existing(legacy / 'data/legacy.db', legacy / 'keys/key')
        assert json.loads(old.read('results', 'record.json'))['FOM'] == 1.25
        old.check()
    storage.put_document('results', 'record.json', b'{"system":"synthetic","FOM":2.5}')
    storage.put_document('estimates', 'estimate.json', b'{"system":"synthetic","FOM":3.5}')
    storage.put('inputs', 'sample', io.BytesIO(b'synthetic-input'), limit=100)
    storage.put('legacy_files', 'estimates/unidentified.json', io.BytesIO(b'legacy-bytes'), limit=100)
    restored = storage.backup(tmp_path / 'restored.db')
    assert restored.read('results', 'record.json') == storage.read('results', 'record.json')
    assert restored.read('inputs', 'sample') == b'synthetic-input'
    assert restored.read('estimates', 'estimate.json') == storage.read('estimates', 'estimate.json')
    assert restored.read('legacy_files', 'estimates/unidentified.json') == b'legacy-bytes'
    assert validate_evidence(evidence())['jobs'][0]['compute'] is None
    assert not storage.path.read_bytes().startswith(b'SQLite format')


@pytest.mark.parametrize('change', ['demote', 'delete', 'recreate', 'restore_admin', 'reset_totp'])
def test_update_permissions(portal, monkeypatch, change):
    revocation.test_old_sessions_rejected_without_business_writes_or_network(portal, monkeypatch, change)


def test_update_snapshot(encrypted_app, storage, monkeypatch):
    from contextlib import contextmanager
    from utils.execution_history import execution_result_links
    from utils.document_snapshot import current_snapshot
    storage.put_document('results', 'result_case.json', json.dumps(dict(
        ci_project='gitlab.example.org/group/app', pipeline_id=42, FOM=1.25)).encode())
    run = dict(id=1, status='submitted', dry_run=False,
        payload_json=dict(gitlab_project='gitlab.example.org/group/app', submit=dict(response=dict(id=42))))
    active = encrypted_app.extensions['cx_persistence']
    original = active._connect
    connections = []
    @contextmanager
    def counted(*args, **kwargs):
        with original(*args, **kwargs) as conn:
            connections.append(conn)
            yield conn
    monkeypatch.setattr(active, '_connect', counted)
    with encrypted_app.app_context():
        links = execution_result_links(storage.directory, [run])
        assert links[1][0]['filename'] == 'result_case.json'
        assert current_snapshot(active) is None
    assert len(connections) == 1


def test_update_publisher(storage, tmp_path, monkeypatch):
    import utils.public_delivery as delivery
    from utils.public_disclosure import DisclosurePolicy, digest
    selected = delivery
    override = os.environ.get('CX_UPDATE_PUBLISHER')
    if override:
        path = Path(override) / 'result_server/utils/public_delivery.py'
        assert path.is_file(), 'Publisher role code is required'
        spec = importlib.util.spec_from_file_location('review_publisher_delivery', path)
        selected = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(selected)
    monkeypatch.setattr(selected, 'grant_reader', lambda *args: None)
    class Control:
        active = False
        def quiesce(self, *, timeout): self.active = False
        def stage(self, *, expires_at): assert expires_at > 0
        def activate(self, *, expires_at): self.active = True
        def complete(self): assert self.active
    storage.put_document('results', 'result_case.json', b'{"system":"synthetic","FOM":1.25}')
    storage.put_document('results', 'private_case.json',
        b'{"system":"synthetic","FOM":2,"confidential":["private"]}')
    storage.value_set('users', 'synthetic@example.invalid', {'private': 'synthetic-identity'})
    implementations = [value for value in vars(selected).values()
        if isinstance(value, type) and value is not selected.Publisher
        and issubclass(value, selected.Publisher) and value.__module__ == selected.__name__]
    assert len(implementations) <= 1, 'Publisher implementation is ambiguous'
    cls = implementations[0] if implementations else selected.Publisher
    control = Control()
    source = dict(system='synthetic', FOM=1.25)
    policy = DisclosurePolicy(documents={'result_case.json': dict(source_sha256=digest(source), value=source)})
    publisher = cls(storage, tmp_path / 'public', tmp_path / 'state/status.json',
                    os.geteuid() + 1, control=control, policy=policy)
    for _ in range(2):
        refresh = getattr(publisher, 'refresh', publisher.update)
        refresh()
        generation, _ = selected.read_current(publisher.root)
        assert (generation / 'received/result_case.json').is_file()
        assert not (generation / 'received/private_case.json').exists()
        assert all(b'synthetic-identity' not in p.read_bytes()
                   for p in generation.rglob('*') if p.is_file())
    assert control.active
    if hasattr(publisher, 'refresh'):
        def revoke():
            assert not control.active
            with pytest.raises(ValueError):
                selected.read_current(publisher.root)
            storage.put_document('results', 'result_case.json',
                b'{"system":"synthetic","FOM":1.25,"confidential":["private"]}')
        publisher.update(change=revoke)
        generation, _ = selected.read_current(publisher.root)
        assert not (generation / 'received/result_case.json').exists()
    publisher.expire()
    with pytest.raises(ValueError): selected.read_current(publisher.root)


@pytest.mark.parametrize('key,status', [('synthetic-key', 200), ('invalid', 401)])
@pytest.mark.parametrize('endpoint', ['result', 'observations', 'tracking'])
def test_update_service_authentication(encrypted_app, storage, monkeypatch, key, status, endpoint, request):
    from utils.session_authorization import register_session_authorization
    if endpoint == 'observations':
        import test_runner_observation_ingest as receiver
        factory = request.getfixturevalue('observation_portal')
        app, calls = factory()
        register_session_authorization(app)
        response = app.test_client().post(receiver.PATH, data=receiver.raw(receiver.batch()),
            content_type='application/json',
            headers={'X-Collector-Key': receiver.KEY if status == 200 else key})
        assert response.status_code == status
        assert bool(calls) == (status == 200)
        return
    if endpoint == 'tracking':
        import test_execution_tracking as tracking
        setup = request.getfixturevalue('tracking_setup')
        app, client = setup[3:5]
        register_session_authorization(app)
        response = client.get('/api/v1/execution-tracking/work', base_url='https://localhost',
            headers={'X-Collector-Key': tracking.KEY if status == 200 else key})
        assert response.status_code == status
        return
    users = EncryptedUserStore(storage)
    encrypted_app.config['USER_STORE'] = users
    register_session_authorization(encrypted_app)
    monkeypatch.setattr(users, 'get_user', lambda *args: (_ for _ in ()).throw(RuntimeError('synthetic')))
    client = encrypted_app.test_client()
    with client.session_transaction() as sess:
        sess.update(authenticated=True, user_email='synthetic@example.invalid')
    before = revocation.snapshot(storage)
    response = client.post('/api/ingest/result', json=dict(system='synthetic', FOM=1.25),
                           headers={'X-API-Key': key})
    assert response.status_code == status
    if status != 200:
        after = revocation.snapshot(storage)
        # Session persistence and rate-limit guards are intentional security writes.
        for rows in (before, after):
            rows['cx_values'] = [r for r in rows['cx_values'] if r[0] not in ('sessions', 'legacy_sessions', 'guards')]
        assert after == before, {'namespaces': [r[0] for r in after['cx_values']]}


def test_update_coordination(tmp_path):
    # Application instances are isolated; actual gate/unit replacement is an operator acceptance.
    from test_instance_startup import test_factory_revocation_is_environment_local
    test_factory_revocation_is_environment_local(tmp_path, 'dev2')


@pytest.mark.parametrize('field', ['compute_error', 'computations', 'nullable_job_id'])
def test_update_forward_recovery(storage, tmp_path, field):
    data = evidence()
    compute = dict(scheduler='batch', job_id=None if field == 'nullable_job_id' else '123',
        started=None, status='unknown', exit_code=None, source='runner_record',
        observed_at='2026-12-04T23:59:00Z')
    if field == 'compute_error': data['jobs'][0][field] = 'http_404'
    elif field == 'computations': data['jobs'][0][field] = [compute]
    else: data['jobs'][0]['compute'] = compute
    normalized = validate_evidence(data)
    envelope = dict(observation=normalized, imported_at='2026-12-05T00:01:00Z')
    storage.value_set('execution_evidence_current', 'manual:1', envelope)
    restored = storage.backup(tmp_path / 'forward.db')
    assert _envelope(json.dumps(restored.value_get('execution_evidence_current', 'manual:1')))['observation'] == normalized


def test_update_forward_recovery_keeps_revocation(portal):
    app, users, storage = portal
    client = app.test_client()
    revocation.login(app, client)
    with client.session_transaction() as sess:
        old_session = dict(sess)
    users.update_affiliations(revocation.EMAIL, ['member'])
    assert client.post('/protected').status_code == 401
    # A forward reader must continue rejecting the original revoked stamp.
    with client.session_transaction() as sess:
        sess.clear()
        sess.update(old_session)
    assert client.post('/protected').status_code == 401
    assert users.get_affiliations(revocation.EMAIL) == ['member']


@pytest.mark.parametrize('stamp', [None, '', 'x' * 64])
def test_update_legacy_session_denied(portal, stamp):
    revocation.test_legacy_or_malformed_session_requires_login(portal, stamp)


def test_update_fresh_login(portal, monkeypatch):
    app, users, store = portal
    record = users.get_user(revocation.EMAIL)
    record.pop('session_generation')
    store.value_set('users', revocation.EMAIL, record)
    revocation.test_real_login_issues_stamp(portal, monkeypatch)


def test_update_current_identity(portal):
    revocation.test_current_permissions_override_session_snapshot(portal)


def test_update_identity_failure(portal, monkeypatch):
    revocation.test_identity_failure_is_503_without_session_privilege_fallback(portal, monkeypatch)


@pytest.mark.parametrize('backend', ['encrypted', 'redis'])
@pytest.mark.parametrize('operation', ['replace', 'affiliations', 'totp', 'invitation', 'recreate'])
def test_update_generation_writers(storage, backend, operation):
    if backend == 'redis':
        import fakeredis
        from utils.user_store import UserStore
        users = UserStore(fakeredis.FakeRedis(decode_responses=True), 'synthetic:')
    else: users = EncryptedUserStore(storage)
    email = 'synthetic@example.invalid'
    users.create_user(email, 'synthetic', ['admin'])
    old = users.get_user(email)['session_generation']
    if operation == 'replace': users.create_user(email, 'synthetic', ['admin'])
    elif operation == 'affiliations': assert users.update_affiliations(email, ['admin'])
    elif operation == 'totp': assert users.clear_totp_secret(email)
    elif operation == 'invitation':
        token = users.create_invitation(email, ['admin'])
        register = getattr(users, 'register_invited_user', None)
        if register:
            assert register(token, email, 'synthetic', ['admin'])
        else:
            invitation = users.get_invitation(token)
            assert invitation['email'] == email
            users.create_user(email, 'synthetic', invitation['affiliations'])
            users.delete_invitation(token)
    else:
        assert users.delete_user(email)
        assert users.get_user(email) is None
        users.create_user(email, 'synthetic', ['admin'])
    assert old != users.get_user(email)['session_generation']


@pytest.mark.parametrize('ready', [True, False])
def test_update_startup_without_migration(encrypted_app, storage, monkeypatch, ready):
    if not ready:
        with storage.transaction() as conn:
            conn.execute('UPDATE schema_migrations SET version=99 WHERE version=12')
    before = revocation.snapshot(storage)
    monkeypatch.setattr(CxPersistence, 'initialize', lambda *args: pytest.fail('Startup initialized storage'))
    if ready:
        configure_persistence(encrypted_app)
    else:
        from utils.encrypted_sqlite import EncryptedDatabaseError
        with pytest.raises(EncryptedDatabaseError):
            configure_persistence(encrypted_app)
    assert revocation.snapshot(storage) == before
