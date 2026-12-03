"""Automatic tracking uses fake HTTP and disposable encrypted databases only."""
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import zipfile

import pytest

from test_cx_persistence import storage
from test_execution_evidence import observation, summaries
from test_execution_history import request as submission
from test_execution_profiles import _admin_app, _cleanup, _login_admin
from utils.execution_profiles import ExecutionProfileStore
from utils.execution_evidence import ExecutionEvidenceStore, validate_evidence
from utils.execution_tracking import TrackingStore, NAMESPACE, cursor_encode, cursor_decode
from routes.execution_tracking import register_execution_tracking
from routes.execution_tracking import tracking_bp
from utils.csrf import init_csrf
from collector.execution import collect, computations, decode_artifacts, ExecutionClient
from collector.execution_tracking import run_once
from collector.gitlab import MonitorTarget, ObservationError

PROJECT = 'gitlab.example.org/group/park'
CHILD = 'gitlab.example.org/group/child'
KEY = 'synthetic-tracking-delivery-key-for-tests'


def stamp(seconds=0):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec='microseconds')


def scheduler(event='submitted', **updates):
    value = dict(schema_version=1, kind='scheduler_observation', ci_job_id='90',
        ci_pipeline_id='42', scheduler='batch', scheduler_job_id='12345',
        observed_at=stamp(-2), event=event)
    value.update(updates)
    return value


def execution(**updates):
    value = dict(schema_version=1, kind='benchmark_execution', ci_job_id='90',
        ci_pipeline_id='42', observed_at=stamp(-1), started_at=stamp(-10),
        status='completed', exit_code=0)
    value.update(updates)
    return value


class FakeGitLab:
    def __init__(self, project=PROJECT, project_id=101):
        self.target = MonitorTarget('test', 'https://gitlab.example.org', project.split('/', 1)[1], Path('/unused'))
        self.project_id = project_id
        self.state = 'running'
        self.records = []
        self.bridges = []
        self.failure = None
        self.calls = []

    def _get(self, path):
        self.calls.append(('GET', path))
        if self.failure:
            raise ObservationError(self.failure)
        if '/pipelines/' not in path:
            return dict(id=self.project_id, path_with_namespace=self.target.project), None
        return dict(id=42, project_id=self.project_id, status=self.state), None

    def rows(self, path, *, retried=False):
        self.calls.append(('GET', path))
        if path.endswith('/bridges'):
            return self.bridges
        assert retried
        return [dict(id=90, pipeline=dict(id=42), name='compute-wrapper', stage='run', status=self.state)]

    def artifact_records(self, project, job):
        self.calls.append(('GET', 'artifacts'))
        return self.records


@pytest.fixture
def setup(storage, tmp_path, monkeypatch):
    profiles = ExecutionProfileStore(str(storage.path), key_file=storage.storage.key_file)
    record_id = submission(profiles)
    app, paths = _admin_app(storage.path)
    app.extensions['cx_persistence'] = storage
    monkeypatch.setattr('routes.execution_tracking.enforce_rate_limit', lambda **kw: None)
    register_execution_tracking(app, env={'RESULT_SERVER_EXECUTION_TRACKING_SOURCES': json.dumps({
        'test': dict(key_sha256=hashlib.sha256(KEY.encode()).hexdigest(), projects=[PROJECT, CHILD])})})
    init_csrf(app, exempt_blueprints=(tracking_bp,))
    app.config['WTF_CSRF_ENABLED'] = True
    client = app.test_client()

    class Transport:
        def request(self, route, *, data=None, cursor='', **kwargs):
            response = client.open('/api/v1/execution-tracking/' + route,
                method='GET' if data is None else 'POST', json=data,
                query_string={'cursor': cursor} if cursor else None,
                base_url='https://localhost', headers={'X-Collector-Key': KEY})
            assert response.status_code == 200, response.text
            return response.json

    state = tmp_path / 'state'
    state.mkdir(mode=0o700)
    config = dict(endpoint='https://localhost/api/v1/execution-tracking',
        key_file='/unused', state_directory=str(state), targets=[dict(server='https://gitlab.example.org',
        project='group/park', token_file='/unused-token')])
    fake = FakeGitLab()
    yield profiles, TrackingStore(storage), record_id, app, client, Transport(), config, fake
    _cleanup(paths)


def test_collect_store_and_runs_without_result(setup, storage):
    profiles, store, rid, app, client, transport, config, fake = setup
    assert run_once(config, transport=transport, client_factory=lambda _: fake) == dict(observed=1, failed=0)
    current = ExecutionEvidenceStore(storage).current(summaries(profiles))
    assert next(iter(current.values()))['observation']['jobs'][0]['compute'] is None
    # Poll eligibility is a fixture mutation, not a change to any source database.
    with storage.transaction() as conn:
        row = conn.execute('SELECT value FROM cx_values WHERE namespace=?', (NAMESPACE,)).fetchone()
        value = json.loads(row[0]); value['checked_at'] = stamp(-60)
        conn.execute('UPDATE cx_values SET value=? WHERE namespace=?', (json.dumps(value), NAMESPACE))
    fake.state = 'success'
    fake.records = [scheduler(), execution()]
    run_once(config, transport=transport, client_factory=lambda _: fake)
    job = next(iter(ExecutionEvidenceStore(storage).current(summaries(profiles)).values()))['observation']['jobs'][0]
    scheduled, executed = job['computations']
    assert scheduled['job_id'] == '12345' and scheduled['started'] is None
    assert executed['job_id'] is None and executed['started'] is True and executed['exit_code'] == 0
    _login_admin(client)
    page = client.get('/admin/execution-profiles?tab=runs')
    assert page.status_code == 200
    assert 'GitLab read:' in page.text
    assert b'compute-wrapper' not in storage.path.read_bytes()
    assert all(method == 'GET' for method, _ in fake.calls)
    storage.check()


@pytest.mark.parametrize('error', ['http_401', 'http_403', 'http_404', 'connection_failed', 'collection_timeout'])
def test_failed_read_keeps_last_good_observation(setup, error):
    profiles, store, rid, app, client, transport, config, fake = setup
    task = store.work([PROJECT])['tasks'][0]
    data = collect(task, {PROJECT: fake}, observed_at=stamp(-60))
    store.accept(dict(task=task, checked_at=data['observed_at'], error=None, observation=data), [PROJECT])
    fake.failure = error
    assert run_once(config, transport=transport, client_factory=lambda _: fake)['failed'] == 1
    assert next(iter(store.statuses(summaries(profiles)).values()))['error'] == error
    assert next(iter(store.evidence.current(summaries(profiles)).values()))['observation'] == validate_evidence(data)


def test_same_pipeline_and_job_numbers_in_child_are_scoped():
    root, child = FakeGitLab(), FakeGitLab(CHILD, 202)
    root.bridges = [dict(downstream_pipeline=dict(project_id=202, id=42, web_url='https://evil.invalid'))]
    task = dict(source='manual', record_id=1, project=PROJECT, pipeline_id=42)
    value = validate_evidence(collect(task, {PROJECT: root, CHILD: child}))
    assert len(value['pipelines']) == len(value['jobs']) == 2
    assert {j['project'] for j in value['jobs']} == {PROJECT, CHILD}
    assert 'evil.invalid' not in json.dumps(value)


@pytest.mark.parametrize('project_id', [101, 999])
def test_cycles_and_unconfigured_children_are_rejected(project_id):
    root = FakeGitLab()
    root.bridges = [dict(downstream_pipeline=dict(project_id=project_id, id=42))]
    with pytest.raises(ObservationError):
        collect(dict(source='manual', record_id=1, project=PROJECT, pipeline_id=42), {PROJECT: root})


@pytest.mark.parametrize('event', ['submitted', 'wait_timeout', 'cancel_requested'])
def test_runner_timeout_is_not_compute_failure(event):
    value = computations([scheduler(event)], 42, stamp())[0]
    assert value['job_id'] == '12345'
    assert value['started'] is None and value['status'] == 'unknown' and value['exit_code'] is None


def test_execution_without_scheduler_id_and_multiple_compute_jobs():
    value = computations([execution()], 42, stamp())[0]
    assert value['job_id'] is None and value['started'] is True
    values = computations([scheduler(), scheduler(scheduler_job_id='67890')], 42, stamp())
    assert {v['job_id'] for v in values} == {'12345', '67890'}


def archive(name='results/execution.json', content=None):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as z:
        z.writestr(name, json.dumps(execution()) if content is None else content)
        z.writestr('results/execution.log', 'private raw log not imported')
    return stream.getvalue()


def test_only_structured_artifacts_are_selected():
    values = decode_artifacts(archive(), 90)
    assert len(values) == 1 and values[0]['kind'] == 'benchmark_execution'
    assert 'private raw log' not in json.dumps(values)


@pytest.mark.parametrize('raw', [b'not a zip', archive('../execution.json'),
    archive(content='{"schema_version":1,"schema_version":1}'),
    archive(content=json.dumps(execution(ci_job_id='91'))),
    archive(content='x' * (1024 * 1024 + 1))])
def test_artifact_bounds_and_identity(raw):
    with pytest.raises(ObservationError):
        decode_artifacts(raw, 90)


@pytest.mark.parametrize('raw,token,code', [
    (archive(content='x' * (1024 * 1024 + 1)), '', 'artifact_limit'),
    (archive(content=json.dumps(execution(note='synthetic-token-echo'))), 'synthetic-token-echo', 'credential_echo'),
    (b'not an archive', '', 'artifact_invalid'),
])
def test_artifact_rejection_preserves_fixed_error_code(raw, token, code):
    with pytest.raises(ObservationError, match='^' + code + '$'):
        decode_artifacts(raw, 90, token)


@pytest.mark.parametrize('mutation', ['key', 'http', 'scope', 'identity', 'extra', 'duplicate'])
def test_api_rejects_unbound_or_unauthenticated_write(setup, mutation):
    profiles, store, rid, app, client, transport, config, fake = setup
    task = store.work([PROJECT])['tasks'][0]
    data = collect(task, {PROJECT: fake})
    payload = dict(task=task, checked_at=data['observed_at'], error=None, observation=data)
    key, base = KEY, 'https://localhost'
    if mutation == 'key': key = 'wrong'
    if mutation == 'http': base = 'http://localhost'
    if mutation == 'scope': task['project'] = 'other.example.org/group/park'
    if mutation == 'identity': task['record_id'] += 1
    if mutation == 'extra': payload['raw_trace'] = 'must not persist'
    raw = json.dumps(payload)
    if mutation == 'duplicate': raw = raw[:-1] + ',"error":null}'
    response = client.post('/api/v1/execution-tracking/results', data=raw,
        content_type='application/json', base_url=base, headers={'X-Collector-Key': key})
    assert response.status_code in (400, 401, 403)
    assert store.statuses(summaries(profiles)) == {}
    assert store.evidence.current(summaries(profiles)) == {}


def test_cursor_keyset_survives_new_submissions_and_skips_previews(setup):
    profiles, store, rid, *_ = setup
    for _ in range(45): submission(profiles)
    submission(profiles, dry_run=True)
    submission(profiles, project='other.example.org/group/park')
    page = store.work([PROJECT])
    assert page['cursor'] and len(page['tasks']) <= 40
    newest = submission(profiles)
    next_page = store.work([PROJECT], page['cursor'])
    ids = {t['record_id'] for t in page['tasks']}
    assert not ids.intersection(t['record_id'] for t in next_page['tasks'])
    assert newest not in {t['record_id'] for t in next_page['tasks']}
    assert cursor_decode(cursor_encode(['time', 1, 'manual'])) == ['time', 1, 'manual']


def test_delivery_failure_does_not_advance_cursor(setup):
    _, _, _, _, _, transport, config, fake = setup
    original = transport.request
    def fail(route, **kwargs):
        if route == 'results': raise RuntimeError('synthetic delivery failure')
        return original(route, **kwargs)
    transport.request = fail
    with pytest.raises(RuntimeError):
        run_once(config, transport=transport, client_factory=lambda _: fake)
    assert not (Path(config['state_directory']) / 'tracking.json').exists()


def test_collector_never_imports_cx_database():
    completed = subprocess.run([sys.executable, '-B', '-c',
        'import collector.execution_tracking,sys; assert not any(k in sys.modules for k in '
        '["sqlite3","sqlcipher3","utils.cx_persistence","app"])'],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=15)
    assert completed.returncode == 0, completed.stderr.decode()


def test_storage_failure_rolls_back_evidence_and_read_status(setup, storage):
    from utils.encrypted_sqlite import EncryptedDatabaseError
    profiles, store, rid, *_ = setup
    task = store.work([PROJECT])['tasks'][0]
    data = collect(task, {PROJECT: FakeGitLab()})
    with storage.transaction() as conn:
        conn.execute("CREATE TRIGGER fail_tracking BEFORE INSERT ON cx_values WHEN "
            "NEW.namespace='execution_tracking_status' BEGIN SELECT RAISE(ABORT,'synthetic'); END")
    with pytest.raises(EncryptedDatabaseError):
        store.accept(dict(task=task, checked_at=data['observed_at'], observation=data, error=None), [PROJECT])
    assert store.statuses(summaries(profiles)) == {}
    assert store.evidence.current(summaries(profiles)) == {}


def test_replay_old_observation_and_conflict(setup):
    profiles, store, rid, *_ = setup
    task = store.work([PROJECT])['tasks'][0]
    data = collect(task, {PROJECT: FakeGitLab()}, observed_at=stamp(-60))
    payload = dict(task=task, checked_at=data['observed_at'], observation=data, error=None)
    assert store.accept(payload, [PROJECT])['changed']
    assert not store.accept(payload, [PROJECT])['changed']
    conflicting = copy.deepcopy(payload)
    conflicting['observation']['pipelines'][0]['status'] = 'success'
    with pytest.raises(ValueError, match='Conflicting'):
        store.accept(conflicting, [PROJECT])
    older = dict(task=task, checked_at=stamp(-120), observation=None, error='http_403')
    assert not store.accept(older, [PROJECT])['changed']
    assert next(iter(store.statuses(summaries(profiles)).values()))['error'] is None


def test_child_project_must_be_in_receiver_scope(setup):
    profiles, store, rid, *_ = setup
    task = store.work([PROJECT])['tasks'][0]
    root, child = FakeGitLab(), FakeGitLab(CHILD, 202)
    root.bridges = [dict(downstream_pipeline=dict(project_id=202, id=42))]
    data = collect(task, {PROJECT: root, CHILD: child})
    with pytest.raises(ValueError, match='binding'):
        store.accept(dict(task=task, checked_at=data['observed_at'], observation=data, error=None), [PROJECT])
    assert store.evidence.current(summaries(profiles)) == {}


def test_terminal_polling_slows_but_later_manual_gitlab_retry_is_visible(setup):
    profiles, store, rid, *_ = setup
    task = store.work([PROJECT])['tasks'][0]
    fake = FakeGitLab(); fake.state = 'success'
    now = datetime.now(timezone.utc)
    for age in (240, 40):
        data = collect(task, {PROJECT: fake}, observed_at=(now - timedelta(seconds=age)).isoformat(timespec='microseconds'))
        store.accept(dict(task=task, checked_at=data['observed_at'], observation=data, error=None), [PROJECT], now=now)
    assert next(iter(store.statuses(summaries(profiles)).values()))['settled']
    assert store.work([PROJECT], now=now)['tasks'] == []
    assert store.work([PROJECT], now=now + timedelta(hours=1))['tasks'] == [task]


@pytest.mark.parametrize('cursor', ['!!', cursor_encode({}), cursor_encode(['x', True, 'manual']),
    cursor_encode(['x', 1, 'operator']), 'x' * 257])
def test_invalid_cursors_are_rejected(setup, cursor):
    client = setup[4]
    response = client.get('/api/v1/execution-tracking/work', query_string={'cursor': cursor},
        base_url='https://localhost', headers={'X-Collector-Key': KEY})
    assert response.status_code == 400


@pytest.mark.parametrize('public,configured', [(True, True), (False, False)])
def test_tracking_is_opt_in_and_never_public(public, configured):
    from flask import Flask
    from utils.portal_access import register_public_portal_guard, classify_endpoint, ACCESS_COLLECTOR_API
    app = Flask(__name__)
    app.config['PUBLIC_PORTAL_MODE'] = public
    env = {'RESULT_SERVER_EXECUTION_TRACKING_SOURCES': json.dumps({'test': dict(
        key_sha256=hashlib.sha256(KEY.encode()).hexdigest(), projects=[PROJECT])})} if configured else {}
    register_execution_tracking(app, env=env)
    register_public_portal_guard(app)
    assert app.test_client().get('/api/v1/execution-tracking/work').status_code == 404
    assert classify_endpoint('execution_tracking.work') == ACCESS_COLLECTOR_API


@pytest.mark.parametrize('change', ['shared', 'duplicate', 'unsafe_project', 'unknown'])
def test_configuration_rejects_credential_reuse_and_unsafe_scope(change):
    from flask import Flask
    app = Flask(__name__)
    item = dict(key_sha256=hashlib.sha256(KEY.encode()).hexdigest(), projects=[PROJECT])
    sources = {'one': item}
    if change == 'shared': app.config['INGEST_KEYS'] = {KEY: 'runner'}
    if change == 'duplicate': sources['two'] = item.copy()
    if change == 'unsafe_project': item['projects'] = ['gitlab.example.org/../secret']
    if change == 'unknown': item['token'] = 'must not accept plaintext'
    with pytest.raises(ValueError, match='Invalid execution tracking configuration'):
        register_execution_tracking(app, env={'RESULT_SERVER_EXECUTION_TRACKING_SOURCES': json.dumps(sources)})


def test_failed_authentication_does_not_open_storage(setup, monkeypatch):
    def forbidden(*args, **kwargs): raise AssertionError('storage opened before authentication')
    monkeypatch.setattr('routes.execution_tracking.TrackingStore', forbidden)
    response = setup[4].get('/api/v1/execution-tracking/work', base_url='https://localhost')
    assert response.status_code == 401


def test_state_is_bound_to_endpoint_and_no_parallel_poll(setup):
    import fcntl
    profiles, store, rid, app, client, transport, config, fake = setup
    run_once(config, transport=transport, client_factory=lambda _: fake)
    other = dict(config, endpoint='https://other.invalid/api/v1/execution-tracking')
    with pytest.raises(ValueError, match='binding'):
        run_once(other, transport=transport, client_factory=lambda _: fake)
    with (Path(config['state_directory']) / 'tracking.lock').open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            run_once(config, transport=transport, client_factory=lambda _: fake)


def test_malformed_upstream_is_saved_as_fixed_failure(setup):
    profiles, store, rid, app, client, transport, config, fake = setup
    fake._get = lambda path: (['not an object'], None)
    assert run_once(config, transport=transport, client_factory=lambda _: fake)['failed'] == 1
    assert next(iter(store.statuses(summaries(profiles)).values()))['error'] == 'invalid_response'


def test_real_client_only_gets_api_paths_and_follows_pagination(tmp_path, monkeypatch):
    from email.message import Message
    import time
    private = tmp_path / 'private'; private.mkdir(mode=0o700)
    token = private / 'read.token'; token.write_text('synthetic-gitlab-read-token'); token.chmod(0o600)
    client = ExecutionClient(MonitorTarget('test', 'https://gitlab.example.org', 'group/park', token))
    calls = []
    class Response:
        def __init__(self, payload, next_page=''):
            self.payload = payload
            self.headers = Message(); self.headers['X-Next-Page'] = next_page
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, limit): return self.payload[:limit]
    class Opener:
        def open(self, request, timeout):
            calls.append(request)
            assert request.get_method() == 'GET'
            assert 0 < timeout <= 20
            if request.full_url.endswith('/artifacts'):
                return Response(archive())
            first = 'page=1&' in request.full_url
            return Response(json.dumps([{'id': 1 if first else 2}]).encode(), '2' if first else '')
    monkeypatch.setattr(client, '_opener', Opener)
    assert [r['id'] for r in client.rows('projects/group%2Fpark/pipelines/42/jobs', retried=True)] == [1, 2]
    assert client.artifact_records('group/park', 90)[0]['kind'] == 'benchmark_execution'
    assert all('include_retried=true' in req.full_url for req in calls[:2])
    client.deadline = time.monotonic() - 1
    with pytest.raises(ObservationError, match='collection_timeout'):
        client.artifact_records('group/park', 90)


def test_pagination_cycle_does_not_loop():
    client = object.__new__(ExecutionClient)
    client._get = lambda path, query: ([], 1)
    with pytest.raises(ObservationError, match='pagination_limit'):
        client.rows('projects/1/pipelines/42/jobs')


def test_multiple_compute_rows_render_and_network_is_not_used_for_runs(setup, monkeypatch):
    profiles, store, rid, app, client, transport, config, fake = setup
    fake.state = 'failed'; fake.records = [scheduler(), scheduler(scheduler_job_id='67890')]
    run_once(config, transport=transport, client_factory=lambda _: fake)
    def forbidden(*args, **kwargs): raise AssertionError('network during rendering')
    monkeypatch.setattr('collector.execution.collect', forbidden)
    monkeypatch.setattr('urllib.request.OpenerDirector.open', forbidden)
    _login_admin(client)
    response = client.get(f'/admin/execution-profiles/history/manual/{rid}/evidence')
    assert response.status_code == 200
    assert '12345' in response.text and '67890' in response.text
    assert 'Unknown / unknown / Unknown' in response.text


def test_backup_restores_tracking_and_evidence_together(setup, storage, tmp_path):
    from utils.cx_persistence import CxPersistence
    profiles, store, rid, app, client, transport, config, fake = setup
    run_once(config, transport=transport, client_factory=lambda _: fake)
    destination = tmp_path / 'backup' / 'metadata.db'
    destination.parent.mkdir(mode=0o700)
    storage.backup(destination)
    recovered = CxPersistence.open_existing(destination, storage.storage.key_file)
    recovered.check()
    restored = TrackingStore(recovered)
    assert restored.statuses(summaries(profiles)) == store.statuses(summaries(profiles))
    assert restored.evidence.current(summaries(profiles)) == store.evidence.current(summaries(profiles))


@pytest.mark.parametrize('record', [execution(exit_code=1), execution(status='running', exit_code=0),
    scheduler('accounting', scheduler_started_at='not-a-time'),
    scheduler('accounting', scheduler_started_at=stamp(60)),
    scheduler('accounting', scheduler_exit_code=[]), execution(status=['malformed'])])
def test_bad_compute_records_do_not_discard_ci_snapshot(record):
    fake = FakeGitLab(); fake.state = 'failed'; fake.records = [record]
    data = validate_evidence(collect(dict(source='manual', record_id=1, project=PROJECT, pipeline_id=42), {PROJECT: fake}))
    assert data['pipelines'][0]['status'] == 'failed'
    assert data['jobs'][0]['compute'] is None or data['jobs'][0]['compute']['started'] is None


@pytest.mark.parametrize('change', ['http', 'redirect', 'shared_file', 'permissions', 'unknown'])
def test_private_collector_configuration(tmp_path, change):
    from collector.execution_tracking import load
    private = tmp_path / 'private'; private.mkdir(mode=0o700)
    config = dict(endpoint='https://console.example.org/api/v1/execution-tracking',
        key_file=str(private / 'delivery.key'), state_directory=str(private),
        targets=[dict(server='https://gitlab.example.org', project='group/park', token_file=str(private / 'read.token'))])
    if change == 'http': config['endpoint'] = 'http://console.example.org/api/v1/execution-tracking'
    if change == 'redirect': config['endpoint'] += '?redirect=elsewhere'
    if change == 'shared_file': config['targets'][0]['token_file'] = config['key_file']
    if change == 'unknown': config['submit_token'] = 'not allowed'
    path = private / 'tracking.json'; path.write_text(json.dumps(config)); path.chmod(0o600)
    if change == 'permissions': path.chmod(0o644)
    with pytest.raises(Exception): load(path)


def test_delivery_transport_no_redirect_proxy_or_credential_echo(tmp_path, monkeypatch):
    from collector.execution_tracking import Transport
    from urllib.error import HTTPError
    from email.message import Message
    private = tmp_path / 'private'; private.mkdir(mode=0o700)
    key = private / 'delivery.key'; key.write_text(KEY); key.chmod(0o600)
    monkeypatch.setenv('HTTPS_PROXY', 'https://must-not-be-used.invalid')
    transport = Transport(dict(endpoint='https://console.example.org/api/v1/execution-tracking', key_file=str(key)))
    assert not any(getattr(h, 'proxies', {}) for h in transport.opener.handlers)
    requests = []
    class Opener:
        def open(self, request, timeout):
            requests.append(request)
            raise HTTPError(request.full_url, 302, 'redirect', Message(), None)
    transport.opener = Opener()
    with pytest.raises(RuntimeError, match='^tracking_delivery_failed$'):
        transport.request('work')
    assert len(requests) == 1 and requests[0].get_method() == 'GET'
    assert transport.key not in requests[0].full_url
    class Response:
        headers = Message()
        headers['Content-Type'] = 'application/json'
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, size): return json.dumps({'echo': KEY}).encode()
    transport.opener.open = lambda *args, **kw: Response()
    with pytest.raises(ValueError, match='Invalid tracking response'):
        transport.request('work')


def test_cli_failure_is_sanitized_and_does_not_retry(monkeypatch, capsys):
    from collector import execution_tracking as entry
    calls = []
    monkeypatch.setattr(entry, 'load', lambda path: {})
    def fail(*args):
        calls.append(1)
        raise RuntimeError('sensitive token, path and raw log must not appear')
    monkeypatch.setattr(entry, 'run_once', fail)
    assert entry.main(['--config', '/synthetic', '--interval', '30']) == 1
    captured = capsys.readouterr()
    assert calls == [1] and captured.err == ''
    assert json.loads(captured.out) == dict(status='stopped', retry_performed=False)


def test_existing_benchkit_producer_output_is_readable(tmp_path):
    import os
    script = tmp_path / 'synthetic.sh'; script.write_text('exit 3\n')
    producer = Path(__file__).resolve().parents[2] / 'scripts/run_benchmark.sh'
    completed = subprocess.run(['bash', str(producer), str(script)], cwd=tmp_path,
        env={'PATH': os.defpath, 'CI_JOB_ID': '90', 'CI_PIPELINE_ID': '42'},
        capture_output=True, timeout=15)
    assert completed.returncode == 3
    record = json.loads((tmp_path / 'results/execution.json').read_bytes())
    result = computations([record], 42, stamp())[0]
    assert result['started'] is True and result['status'] == 'failed' and result['exit_code'] == 3
    assert result['job_id'] is None


def test_scheduled_and_manual_submissions_with_same_id_are_both_collected(setup):
    profiles, store, rid, app, client, transport, config, fake = setup
    scheduled = profiles.create_trigger_run(trigger_id='nightly', trigger_type='scheduled',
        status='submitted', dry_run=False,
        payload={'gitlab_project': PROJECT, 'submit': {'response': {'id': 42}}})
    assert scheduled == rid
    assert run_once(config, transport=transport, client_factory=lambda _: fake)['observed'] == 2
    assert set(store.statuses(summaries(profiles))) == {f'manual:{rid}', f'runner:{scheduled}'}
    assert len(store.evidence.current(summaries(profiles))) == 2


def test_public_projection_excludes_tracking_status_and_evidence(setup, tmp_path):
    from utils.public_projection import export_public
    profiles, store, rid, app, client, transport, config, fake = setup
    run_once(config, transport=transport, client_factory=lambda _: fake)
    output = tmp_path / 'public'
    export_public(store.persistence, output)
    for path in output.rglob('*'):
        if path.is_file():
            assert b'execution_tracking_status' not in path.read_bytes()
            assert b'compute-wrapper' not in path.read_bytes()


def test_rate_limit_and_oversize_are_rejected_without_writing(setup, monkeypatch):
    from flask import abort
    profiles, store, rid, app, client, *_ = setup
    response = client.post('/api/v1/execution-tracking/results', base_url='https://localhost',
        headers={'X-Collector-Key': KEY}, content_type='application/json', data=' ' * (1024 * 1024 + 1))
    assert response.status_code == 413
    def limited(**kwargs): abort(429)
    monkeypatch.setattr('routes.execution_tracking.enforce_rate_limit', limited)
    response = client.get('/api/v1/execution-tracking/work', base_url='https://localhost',
        headers={'X-Collector-Key': KEY})
    assert response.status_code == 429 and response.json == {'error': 'tracking_request_rejected'}
    assert store.statuses(summaries(profiles)) == {}


def test_existing_git_repository_suffix_is_canonicalized(setup):
    profiles, store, rid, app, client, transport, config, fake = setup
    suffixed = submission(profiles, project=PROJECT + '.git')
    assert {t['record_id'] for t in store.work([PROJECT])['tasks']} == {rid, suffixed}
    assert run_once(config, transport=transport, client_factory=lambda _: fake)['observed'] == 2
