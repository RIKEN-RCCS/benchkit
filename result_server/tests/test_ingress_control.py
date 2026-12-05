"""Synthetic stores and local socketpairs only; no running server or host changes."""
import json
import os
from pathlib import Path
import socket
import stat
import sys
from types import SimpleNamespace

import pytest
from werkzeug.test import Client
from werkzeug.wrappers import Response

sys.path.insert(0, str(Path(__file__).parents[1]))
from utils import ingress_control as gate
from test_session_revocation import portal, login, snapshot
from test_cx_persistence import storage
from test_api_routes import app as api_app, tmp_dirs, API_KEY


@pytest.fixture
def control(tmp_path, monkeypatch):
    path = tmp_path / 'state.json'
    def state(value='closed', generation='candidate-2'):
        incoming = tmp_path / 'incoming.json'
        incoming.write_text(json.dumps(dict(version=1, generation=generation, state=value)))
        incoming.replace(path)
    state()
    # The ordinary-user fixture cannot create root-owned files. Permission policy is
    # tested separately; real descriptor traversal/read/race checks still execute.
    monkeypatch.setattr(gate, 'protected', lambda *args, **kwargs: None)
    settings = dict(STATE_FILE=str(path), GENERATION='candidate-2',
                    PROBE_UIDS=json.dumps([os.getuid()]), PROBE_PATHS='["/auth/login"]')
    return path, state, settings


@pytest.fixture
def peer(monkeypatch):
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    # Simulate a separate Web UID, without changing process privileges. Peer identity
    # itself is read from the real kernel socket, not this substitution.
    monkeypatch.setattr(gate, 'os', SimpleNamespace(**{**vars(os), 'geteuid': lambda: os.getuid() + 1}))
    yield {'gunicorn.socket': left}
    left.close()
    right.close()


def wrapped(settings, paths=('/auth/login',)):
    def application(environ, start):
        start('200 OK', [])
        return [b'normal authentication boundary']
    return Client(gate.IngressControl(application, settings, set(paths)), Response)


@pytest.mark.parametrize('method', ['GET', 'HEAD', 'POST', 'PUT', 'DELETE', 'OPTIONS', 'PATCH'])
def test_closed_before_application_and_headers_do_not_bypass(control, method):
    path, state, settings = control
    client = wrapped(settings)
    response = client.open('/auth/login', method=method, headers={
        'X-API-Key': 'synthetic-valid-key', 'Authorization': 'Bearer synthetic',
        'X-Forwarded-For': '127.0.0.1', 'X-Ingress-Probe': 'true', 'X-Peer-Uid': '0'})
    assert response.status_code == 503
    assert response.data == gate.BODY
    assert 'Set-Cookie' not in response.headers
    assert response.headers['Cache-Control'] == 'no-store'


@pytest.mark.parametrize('problem', ['missing', 'invalid', 'oversize', 'duplicate', 'generation', 'symlink', 'directory', 'version', 'denied', 'nested', 'fifo'])
def test_invalid_state_denies_even_probe(control, peer, monkeypatch, problem):
    path, state, settings = control
    if problem == 'missing': path.unlink()
    elif problem == 'invalid': path.write_bytes(b'not json private detail')
    elif problem == 'oversize': path.write_bytes(b' ' * 4097)
    elif problem == 'duplicate': path.write_text('{"version":1,"version":1,"generation":"candidate-2","state":"open"}')
    elif problem == 'generation': state('open', generation='other-candidate')
    elif problem == 'symlink':
        path.unlink(); path.symlink_to(path.parent / 'other')
    elif problem == 'directory': path.unlink(); path.mkdir()
    elif problem == 'version': path.write_text('{"version":true,"generation":"candidate-2","state":"open"}')
    elif problem == 'nested': path.write_text('[' * 1500 + ']' * 1500)
    elif problem == 'fifo': path.unlink(); os.mkfifo(path)
    else:
        def denied(*args): raise PermissionError('synthetic secret detail')
        monkeypatch.setattr(gate, 'read_state', denied)
    response = wrapped(settings).get('/auth/login', environ_overrides=peer)
    assert response.status_code == 503 and response.data == gate.BODY


@pytest.mark.parametrize('change', ['uid', 'group_write', 'world_write', 'symlink', 'links'])
def test_permission_policy(change):
    values = dict(st_uid=0, st_mode=stat.S_IFREG | 0o644, st_nlink=1)
    if change == 'uid': values['st_uid'] = 1234
    elif change == 'group_write': values['st_mode'] |= 0o020
    elif change == 'world_write': values['st_mode'] |= 0o002
    elif change == 'symlink': values['st_mode'] = stat.S_IFLNK | 0o777
    else: values['st_nlink'] = 2
    with pytest.raises(ValueError): gate.protected(SimpleNamespace(**values))


def test_protected_policy_accepts_operator_owned_files_and_directories():
    gate.protected(SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o640, st_nlink=1))
    gate.protected(SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o755), directory=True)


def test_probe_is_exact_get_only_and_socket_credentials_are_required(control, peer, monkeypatch):
    _, _, settings = control
    client = wrapped(settings)
    assert gate.peer_uid(peer) == os.getuid()
    assert client.get('/auth/login', environ_overrides=peer).status_code == 200
    for method, path in [('POST', '/auth/login'), ('HEAD', '/auth/login'), ('GET', '/auth/login?x=1'),
                         ('GET', '/auth/logout'), ('GET', '/auth/login/'), ('GET', '/api/ingest/result')]:
        assert client.open(path, method=method, environ_overrides=peer).status_code == 503
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as tcp:
        assert client.get('/auth/login', environ_overrides={'gunicorn.socket': tcp}).status_code == 503
    assert client.get('/auth/login', environ_overrides={'gunicorn.socket': object()}).status_code == 503
    monkeypatch.setattr(gate, 'peer_uid', lambda env: None)
    assert client.get('/auth/login', environ_overrides=peer).status_code == 503


def test_web_uid_is_never_a_probe(control):
    _, _, settings = control
    left, right = socket.socketpair()
    try:
        assert wrapped(settings).get('/auth/login', environ_overrides={'gunicorn.socket': left}).status_code == 503
    finally:
        left.close(); right.close()


def test_non_permitted_peer(control, peer):
    _, _, settings = control
    settings['PROBE_UIDS'] = json.dumps([os.getuid() + 10])
    assert wrapped(settings).get('/auth/login', environ_overrides=peer).status_code == 503


def test_workers_and_same_connection_observe_atomic_replacements(control, peer):
    _, state, settings = control
    workers = [wrapped(settings), wrapped(settings)]
    for mode, expected in [('open', 200), ('closed', 503), ('open', 200), ('closed', 503)]:
        state(mode)
        for worker in workers:
            # Same existing socket, but a non-probe path. No cached admission state.
            assert worker.get('/ordinary', environ_overrides=peer).status_code == expected


def test_replacement_during_read_is_denied(control, monkeypatch):
    _, state, settings = control
    state('open')
    def changed(*args, **kwargs):
        state('closed')
        return os.stat(*args, **kwargs)
    monkeypatch.setattr(gate, 'os', SimpleNamespace(**{**vars(os), 'stat': changed}))
    assert wrapped(settings).get('/ordinary').status_code == 503


@pytest.mark.parametrize('key,value', [('GENERATION', None), ('STATE_FILE', '/tmp/../state'),
    ('PROBE_UIDS', '[true]'), ('PROBE_PATHS', '["/auth/logout"]'), ('PROBE_PATHS', '["/api/v1/execution-tracking/work"]')])
def test_bad_configuration_never_disables_control(control, key, value):
    _, state, settings = control
    state('open'); settings[key] = value
    assert wrapped(settings).get('/auth/login').status_code == 503


def test_session_is_not_opened_during_denial(portal, control, monkeypatch):
    app, users, store = portal
    _, _, settings = control
    client = app.test_client(); login(app, client)
    before = snapshot(store)
    gate.configure_ingress(app, {gate.PREFIX + k: v for k, v in settings.items()})
    def forbidden(*args): raise AssertionError('Session processing reached')
    monkeypatch.setattr(app.session_interface, 'open_session', forbidden)
    assert client.get('/auth/login').status_code == 503
    assert client.post('/protected').status_code == 503
    assert snapshot(store) == before


def test_probe_preserves_revocation_and_business_data(portal, control, peer):
    app, users, store = portal
    _, _, settings = control
    client = app.test_client(); login(app, client, legacy=True)
    before = snapshot(store)
    gate.configure_ingress(app, {gate.PREFIX + k: v for k, v in settings.items()})
    assert client.get('/auth/login', environ_overrides=peer).status_code == 401
    assert snapshot(store) == before
    assert app.test_client().get('/auth/login', environ_overrides=peer).status_code == 200


def test_service_auth_still_required_and_ingest_is_never_a_probe(api_app, tmp_dirs, control, peer):
    _, _, settings = control
    settings['PROBE_PATHS'] = '["/api/query/result"]'
    gate.configure_ingress(api_app, {gate.PREFIX + k: v for k, v in settings.items()})
    client = api_app.test_client()
    assert client.get('/api/query/result', environ_overrides=peer).status_code == 401
    response = client.get('/api/query/result', headers={'X-API-Key': API_KEY}, environ_overrides=peer)
    assert response.status_code == 400  # Authenticated; normal missing-query validation.
    assert client.post('/api/ingest/result', json={'FOM': 1}, headers={'X-API-Key': API_KEY}, environ_overrides=peer).status_code == 503
    assert all(not os.listdir(path) for path in tmp_dirs)


def test_open_preserves_api_and_browser_paths(api_app, control):
    _, state, settings = control
    state('open'); settings['PROBE_PATHS'] = '[]'
    client = api_app.test_client()
    before = client.get('/api/query/result').status_code
    gate.configure_ingress(api_app, {gate.PREFIX + k: v for k, v in settings.items()})
    assert client.get('/api/query/result').status_code == before == 401
    assert client.get('/api/query/result', headers={'X-API-Key': API_KEY}).status_code == 400


def test_factory_installs_gate_outside_session_processing(storage, control, monkeypatch, tmp_path):
    import redis
    from app import create_app
    from utils.cx_persistence import CxPersistence
    _, _, settings = control
    base = tmp_path / 'logical'
    roots = dict(results=str(base / 'received'), estimates=str(base / 'estimated_results'),
                 artifacts=str(base / 'received_padata'), inputs=str(base / 'received_estimation_artifacts'))
    for path in roots.values():
        Path(path).mkdir(mode=0o700, parents=True)
    store = CxPersistence(tmp_path / 'data/factory.db', storage.storage.key_file, roots=roots)
    store.initialize()
    for name in list(os.environ):
        if name.startswith('RESULT_SERVER_'):
            monkeypatch.delenv(name)
    for key, value in dict(FLASK_SECRET_KEY='s' * 64, FLASK_DEBUG='0',
                           RESULT_SERVER_KEYS='synthetic:' + 'x' * 40,
                           RESULT_SERVER_PERSISTENCE_DB=str(store.path),
                           RESULT_SERVER_PERSISTENCE_KEY=str(storage.storage.key_file)).items():
        monkeypatch.setenv(key, value)
    for key, value in settings.items():
        monkeypatch.setenv(gate.PREFIX + key, value)
    monkeypatch.setattr(redis, 'from_url', lambda *args, **kwargs: object())
    app = create_app(base_dir=str(base))
    assert isinstance(app.wsgi_app, gate.IngressControl)
    def forbidden(*args): raise AssertionError('Session reached before admission')
    monkeypatch.setattr(app.session_interface, 'open_session', forbidden)
    assert app.test_client().get('/auth/login').status_code == 503


def test_parent_symlink_is_rejected(control):
    path, _, settings = control
    link = path.parent / 'alias'
    link.symlink_to(path.parent, target_is_directory=True)
    settings['STATE_FILE'] = str(link / path.name)
    assert wrapped(settings).get('/auth/login').status_code == 503


def test_control_read_has_no_write_flags(control, monkeypatch):
    _, _, settings = control
    seen = []
    def readonly(path, flags, **kwargs):
        assert not flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC)
        seen.append(path)
        return os.open(path, flags, **kwargs)
    monkeypatch.setattr(gate, 'os', SimpleNamespace(**{**vars(os), 'open': readonly}))
    assert wrapped(settings).get('/ordinary').status_code == 503
    assert seen


def test_disabled_is_unchanged(portal):
    app, _, _ = portal
    original = app.wsgi_app
    gate.configure_ingress(app, {})
    assert app.wsgi_app == original
