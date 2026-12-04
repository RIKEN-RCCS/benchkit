"""Synthetic accounts only: revocation precedes browser side effects."""

import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_cx_persistence import storage
from test_support import build_portal_route_app
from utils.cx_identity import EncryptedUserStore
from utils.session_authorization import (
    current_session_user, register_session_authorization, session_authorization_stamp,
)

EMAIL = 'synthetic-admin@example.invalid'


@pytest.fixture
def portal(storage, tmp_path):
    users = EncryptedUserStore(storage)
    users.create_user(EMAIL, 'synthetic-not-an-otp-secret', ['admin'])
    app = build_portal_route_app(
        templates_dir=str(Path(__file__).resolve().parents[1] / 'templates'),
        received_dir=str(tmp_path), estimated_dir=str(tmp_path), user_store=users,
    )
    app.config.update(REDIS_PREFIX='synthetic-main:', SESSION_COOKIE_NAME='synthetic-main')
    register_session_authorization(app)
    from routes.budget_registry import register_budget_registry
    from routes.runner_monitor import register_runner_monitor
    register_budget_registry(app)
    register_runner_monitor(app)
    app.config['EXECUTION_PROFILE_DB_PATH'] = str(storage.path)

    @app.route('/protected', methods=['POST'])
    def protected():
        user = current_session_user()
        if user is None:
            return 'Authentication required', 401
        return json.dumps({'email': user['email'], 'affiliations': user['affiliations']})

    return app, users, storage


def login(app, client, *, legacy=False):
    with app.app_context():
        user = app.config['USER_STORE'].get_user(EMAIL)
        stamp = session_authorization_stamp(user)
    with client.session_transaction() as sess:
        sess.update(authenticated=True, user_email=EMAIL, user_affiliations=['admin'])
        if not legacy:
            sess['authorization_stamp'] = stamp
    return user


def snapshot(storage):
    with storage._connect(readonly=True) as conn:
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {name: conn.execute('SELECT * FROM "' + name.replace('"', '""') + '"').fetchall()
                for name in tables}


@pytest.mark.parametrize('change', ['demote', 'delete', 'recreate', 'restore_admin', 'reset_totp'])
def test_old_sessions_rejected_without_business_writes_or_network(portal, monkeypatch, change):
    app, users, storage = portal
    clients = [app.test_client(), app.test_client()]
    original = login(app, clients[0])
    login(app, clients[1])
    if change == 'demote':
        users.update_affiliations(EMAIL, ['member'])
    elif change in ('delete', 'recreate'):
        users.delete_user(EMAIL)
        if change == 'recreate':
            users.create_user(EMAIL, original['totp_secret'], ['admin'])
    elif change == 'restore_admin':
        users.update_affiliations(EMAIL, ['member'])
        users.update_affiliations(EMAIL, ['admin'])
    else:
        users.clear_totp_secret(EMAIL)
    before = snapshot(storage)

    def forbidden(*args, **kwargs):
        raise AssertionError('No external call after revocation')

    monkeypatch.setattr('urllib.request.urlopen', forbidden)
    monkeypatch.setattr('subprocess.run', forbidden)
    monkeypatch.setattr('utils.gitlab_pipeline.submit_pipeline_plan', forbidden)
    monkeypatch.setattr('socket.socket.connect', forbidden)
    # Each probe starts with the original session, not one already cleared by a denial.
    saved = []
    for client in clients:
        with client.session_transaction() as sess:
            saved.append(dict(sess))
    for client, original_session in zip(clients, saved):
        for rule in app.url_map.iter_rules():
            if rule.endpoint.split('.')[0] not in ('admin', 'profile_requests', 'budget_registry', 'runner_monitor'):
                continue
            values = {arg: (1 if arg in ('record_id', 'request_id') else 'synthetic')
                      for arg in rule.arguments}
            url = rule.build(values)[1]
            with client.session_transaction() as sess:
                sess.clear()
                sess.update(original_session)
            method = 'POST' if 'POST' in rule.methods else 'GET'
            assert client.open(url, method=method).status_code == 401, rule.endpoint
        with client.session_transaction() as sess:
            sess.clear()
            sess.update(original_session)
        assert client.post('/protected').status_code == 401
    assert snapshot(storage) == before


def test_current_permissions_override_session_snapshot(portal):
    app, users, storage = portal
    users.update_affiliations(EMAIL, ['member'])
    client = app.test_client()
    login(app, client)
    assert client.get('/admin/users').status_code == 403
    response = client.post('/protected')
    assert response.status_code == 200
    assert json.loads(response.data)['affiliations'] == ['member']


def test_valid_admin_and_legacy_account_login(portal):
    app, users, storage = portal
    # Legacy user records do not need a migration or a write on authorization.
    record = users.get_user(EMAIL)
    record.pop('session_generation')
    storage.value_set('users', EMAIL, record)
    client = app.test_client()
    login(app, client)
    before = snapshot(storage)
    assert client.get('/admin/users').status_code == 200
    assert client.post('/protected').status_code == 200
    assert snapshot(storage) == before
    users.update_affiliations(EMAIL, ['member'])
    assert client.post('/protected').status_code == 401


@pytest.mark.parametrize('stamp', [None, '', 'x' * 64, '\u00e9' * 64])
def test_legacy_or_malformed_session_requires_login(portal, stamp):
    app, users, storage = portal
    client = app.test_client()
    login(app, client, legacy=True)
    if stamp is not None:
        with client.session_transaction() as sess:
            sess['authorization_stamp'] = stamp
    before = snapshot(storage)
    assert client.post('/protected').status_code == 401
    assert snapshot(storage) == before


def test_identity_failure_is_503_without_session_privilege_fallback(portal, monkeypatch):
    app, users, storage = portal
    client = app.test_client()
    login(app, client)
    before = snapshot(storage)
    def unavailable(*args):
        raise RuntimeError('synthetic private backend detail')
    monkeypatch.setattr(users, 'get_user', unavailable)
    response = client.post('/protected')
    assert response.status_code == 503
    assert b'private backend detail' not in response.data
    assert client.get('/admin/users').status_code == 503
    assert snapshot(storage) == before


@pytest.mark.parametrize('environment', ['dev1', 'dev2'])
def test_environment_binding_rejects_copied_session(portal, environment):
    app, users, storage = portal
    client = app.test_client()
    login(app, client)
    # Keep the signing key and account identical to test the explicit scope binding.
    app.config['REDIS_PREFIX'] = 'synthetic-' + environment + ':'
    assert client.post('/protected').status_code == 401


def test_legacy_session_checked_without_application_hook(portal):
    app, users, storage = portal
    app.before_request_funcs.clear()
    client = app.test_client()
    login(app, client, legacy=True)
    assert client.get('/admin/users').status_code == 401


@pytest.mark.parametrize('change', ['demote', 'delete', 'recreate', 'restore_admin', 'reset_totp'])
def test_redis_revocation_and_environment_isolation(change):
    import fakeredis
    from flask import Flask
    from utils.user_store import UserStore

    redis = fakeredis.FakeRedis(decode_responses=True)
    apps, clients, stores = [], [], []
    for environment in ('main', 'dev1', 'dev2'):
        app = Flask(environment)
        app.config.update(SECRET_KEY='synthetic-shared-key', TESTING=True,
                          REDIS_PREFIX=environment + ':', SESSION_COOKIE_NAME=environment)
        users = UserStore(redis, environment + ':')
        users.create_user(EMAIL, 'synthetic-secret', ['admin'])
        app.config['USER_STORE'] = users
        register_session_authorization(app)
        app.add_url_rule('/protected', 'protected', lambda: current_session_user()['email'], methods=['POST'])
        client = app.test_client()
        login(app, client)
        apps.append(app)
        clients.append(client)
        stores.append(users)
    users = stores[0]
    if change == 'demote':
        users.update_affiliations(EMAIL, ['member'])
    elif change in ('delete', 'recreate'):
        users.delete_user(EMAIL)
        if change == 'recreate':
            users.create_user(EMAIL, 'synthetic-secret', ['admin'])
    elif change == 'restore_admin':
        users.update_affiliations(EMAIL, ['member'])
        users.update_affiliations(EMAIL, ['admin'])
    else:
        users.clear_totp_secret(EMAIL)
    before = {key: redis.dump(key) for key in redis.keys('*')}
    assert clients[0].post('/protected').status_code == 401
    assert clients[1].post('/protected').status_code == 200
    assert clients[2].post('/protected').status_code == 200
    assert {key: redis.dump(key) for key in redis.keys('*')} == before


def test_real_login_issues_stamp(portal, monkeypatch):
    app, users, storage = portal
    monkeypatch.setattr('routes.auth.verify_code', lambda *args: True)
    client = app.test_client()
    response = client.post('/auth/login', data={'email': EMAIL, 'totp_code': '123456'})
    assert response.status_code == 302
    with client.session_transaction() as sess:
        assert len(sess['authorization_stamp']) == 64
    assert client.post('/protected').status_code == 200


def test_encrypted_invitation_replacement_rotates_generation(portal):
    app, users, storage = portal
    client = app.test_client()
    old = login(app, client)
    token = users.create_invitation(EMAIL, ['admin'])
    assert users.register_invited_user(token, EMAIL, old['totp_secret'], ['admin'])
    assert users.get_user(EMAIL)['session_generation'] != old['session_generation']
    assert client.post('/protected').status_code == 401


def test_persisted_encrypted_session_is_revoked(portal):
    from utils.cx_identity import EncryptedSessionCache, EncryptedSessionInterface
    app, users, storage = portal
    app.session_interface = EncryptedSessionInterface(app, client=EncryptedSessionCache(storage), use_signer=True)
    client = app.test_client()
    login(app, client)
    assert client.post('/protected').status_code == 200
    users.update_affiliations(EMAIL, ['member'])
    user_after_change = users.get_user(EMAIL)
    assert client.post('/protected').status_code == 401
    assert users.get_user(EMAIL) == user_after_change
    with client.session_transaction() as sess:
        assert not sess.get('authenticated')
