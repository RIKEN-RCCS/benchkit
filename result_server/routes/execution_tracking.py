"""Opt-in, project-scoped Collector work/results; never a submission endpoint."""
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import sqlite3

from flask import Blueprint, current_app, jsonify, request
from werkzeug.exceptions import HTTPException

from utils.execution_evidence import MAX_BYTES, _project
from utils.execution_tracking import TrackingStore
from utils.runner_observation_auth import ObservationSource, authenticate_observation_key
from utils.runner_observation_protocol import ProtocolError
from utils.rate_limit import enforce_rate_limit
from utils.encrypted_sqlite import EncryptedDatabaseError

tracking_bp = Blueprint('execution_tracking', __name__)


@dataclass(frozen=True)
class Policy:
    source_id: str
    projects: tuple[str, ...]


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate tracking field')
        result[key] = value
    return result


def register_execution_tracking(app, prefix='', *, env=None):
    env = os.environ if env is None else env
    raw = env.get('RESULT_SERVER_EXECUTION_TRACKING_SOURCES', '')
    if not raw or app.config.get('PUBLIC_PORTAL_MODE'):
        return
    sources = []
    try:
        if len(raw) > 65536:
            raise ValueError
        value = json.loads(raw, object_pairs_hook=unique)
        if not isinstance(value, dict) or not 1 <= len(value) <= 32:
            raise ValueError
        forbidden = {hashlib.sha256(k.encode()).hexdigest() for k in app.config.get('INGEST_KEYS', {})}
        forbidden.update(s.key_sha256 for s in app.config.get('RUNNER_OBSERVATION_SOURCES') or ())
        for name, item in value.items():
            if (not re.fullmatch('[A-Za-z0-9_-]{1,64}', name) or not isinstance(item, dict)
                    or set(item) != {'key_sha256', 'projects'}
                    or not re.fullmatch('[a-f0-9]{64}', item['key_sha256'])
                    or item['key_sha256'] in forbidden or not isinstance(item['projects'], list)
                    or not 1 <= len(item['projects']) <= 32):
                raise ValueError
            projects = tuple(_project(p) for p in item['projects'])
            if len(set(projects)) != len(projects):
                raise ValueError
            sources.append(ObservationSource(Policy(name, projects), item['key_sha256']))
            forbidden.add(item['key_sha256'])
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ValueError('Invalid execution tracking configuration') from None
    app.config['EXECUTION_TRACKING_SOURCES'] = tuple(sources)
    app.register_blueprint(tracking_bp, url_prefix=prefix)


@tracking_bp.after_request
def no_store(response):
    response.headers['Cache-Control'] = 'no-store'
    return response


@tracking_bp.errorhandler(HTTPException)
def http_error(error):
    return jsonify(error='tracking_request_rejected'), error.code


@tracking_bp.before_request
def authorize():
    if current_app.config.get('PUBLIC_PORTAL_MODE'):
        return jsonify(error='not_found'), 404
    if not request.is_secure:
        return jsonify(error='https_required'), 400
    try:
        policy = authenticate_observation_key(request.headers.get('X-Collector-Key'),
            current_app.config.get('EXECUTION_TRACKING_SOURCES') or ())
        enforce_rate_limit(redis_conn=current_app.config.get('REDIS_CONN'),
            key_suffix='tracking:' + policy.source_id, max_per_minute=180, scope='execution_tracking')
        persistence = current_app.extensions.get('cx_persistence')
        if persistence is None or str(persistence.path) != os.path.abspath(current_app.config['EXECUTION_PROFILE_DB_PATH']):
            return jsonify(error='tracking_storage_unavailable'), 503
        request.tracking_policy = policy
        request.tracking_store = TrackingStore(persistence)
    except ProtocolError as error:
        return jsonify(error=error.code), error.status
    except (EncryptedDatabaseError, OSError, ValueError, KeyError, sqlite3.Error):
        return jsonify(error='tracking_storage_unavailable'), 503


@tracking_bp.route('/api/v1/execution-tracking/work', methods=['GET'])
def work():
    try:
        if set(request.args) - {'cursor'}:
            raise ValueError
        return jsonify(request.tracking_store.work(request.tracking_policy.projects,
                                                   request.args.get('cursor', '')))
    except (ValueError, TypeError, KeyError, UnicodeError):
        return jsonify(error='invalid_tracking_cursor'), 400
    except (EncryptedDatabaseError, OSError, sqlite3.Error):
        return jsonify(error='tracking_storage_unavailable'), 503


@tracking_bp.route('/api/v1/execution-tracking/results', methods=['POST'])
def results():
    if request.mimetype != 'application/json' or request.headers.get('Content-Encoding', 'identity') != 'identity':
        return jsonify(error='unsupported_media_type'), 415
    if request.content_length is not None and request.content_length > MAX_BYTES:
        return jsonify(error='payload_too_large'), 413
    try:
        raw = request.stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return jsonify(error='payload_too_large'), 413
        value = json.loads(raw, object_pairs_hook=unique)
        update = request.tracking_store.accept(value, request.tracking_policy.projects,
                                              now=datetime.now(timezone.utc))
        return jsonify(status='accepted', **update)
    except (ValueError, TypeError, KeyError, UnicodeError, RecursionError):
        return jsonify(error='invalid_tracking_result'), 400
    except (EncryptedDatabaseError, OSError, sqlite3.Error):
        return jsonify(error='tracking_storage_unavailable'), 503
