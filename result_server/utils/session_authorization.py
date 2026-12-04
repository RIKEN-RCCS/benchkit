"""Resolve browser authority from the current identity, never a login snapshot."""

import hashlib
import hmac
import json

from flask import abort, current_app, request, session

from .user_store import get_user_store


def session_authorization_stamp(user):
    """Bind a session to this environment and the current account generation."""
    if (not isinstance(user, dict) or not isinstance(user.get('email'), str)
            or not user['email'] or not isinstance(user.get('affiliations'), list)
            or any(not isinstance(item, str) for item in user['affiliations'])
            or not isinstance(user.get('totp_secret'), str)):
        raise ValueError('Invalid identity record')
    payload = json.dumps([
        current_app.config.get('SESSION_COOKIE_NAME'),
        current_app.config.get('REDIS_PREFIX'),
        user['email'], user.get('session_generation'),
        user['totp_secret'], sorted(user['affiliations']),
    ], separators=(',', ':'), ensure_ascii=True).encode()
    key = current_app.secret_key
    if isinstance(key, str):
        key = key.encode()
    if not key:
        raise ValueError('Session signing key required')
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def current_session_user():
    """Validate against the current identity at each authorization boundary."""
    if not session.get('authenticated'):
        return None
    email = session.get('user_email')
    if not isinstance(email, str) or not email:
        session.clear()
        abort(401)
    try:
        user = get_user_store().get_user(email)
        expected = session_authorization_stamp(user) if user is not None else None
        if user is not None and user['email'] != email:
            raise ValueError('Identity binding differs')
    except Exception:
        abort(503, description='Identity service is unavailable')
    stamp = session.get('authorization_stamp')
    if (expected is None or not isinstance(stamp, str) or len(stamp) != 64
            or any(c not in '0123456789abcdef' for c in stamp)
            or not hmac.compare_digest(stamp, expected)):
        session.clear()
        abort(401)
    session['user_affiliations'] = list(user['affiliations'])
    return user


def register_session_authorization(app):
    @app.before_request
    def validate_browser_session():
        # Service APIs retain their independent key/mTLS authentication contract.
        if request.blueprint not in {'api', 'runner_observation_ingest', 'execution_tracking'}:
            current_session_user()
