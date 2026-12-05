"""Local admission only; authentication and deployment remain separate concerns."""
import json
import os
from pathlib import PurePosixPath
import re
import socket
import stat
import struct


PREFIX = 'RESULT_SERVER_INGRESS_'
FIELDS = ('STATE_FILE', 'GENERATION', 'PROBE_UIDS', 'PROBE_PATHS')
PROBE_ENDPOINTS = frozenset(('home', 'about', 'auth.login', 'results.results', 'api.query_result'))
BODY = b'Service unavailable\n'


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate control field')
        result[key] = value
    return result


def protected(info, *, directory=False):
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if info.st_uid != 0 or info.st_mode & 0o022 or not kind(info.st_mode):
        raise ValueError('Unprotected admission control')
    if not directory and info.st_nlink != 1:
        raise ValueError('Linked admission control')


def read_state(path, generation):
    """Read a bounded, root-owned regular file through protected directories."""
    directories = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    parent = os.open('/', directories)
    try:
        protected(os.fstat(parent), directory=True)
        parts = PurePosixPath(path).parts[1:]
        for part in parts[:-1]:
            child = os.open(part, directories, dir_fd=parent)
            try:
                protected(os.fstat(child), directory=True)
            except Exception:
                os.close(child)
                raise
            os.close(parent)
            parent = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
        with os.fdopen(fd, 'rb') as stream:
            before = os.fstat(stream.fileno())
            protected(before)
            if not 0 < before.st_size <= 4096:
                raise ValueError('Control size rejected')
            raw = stream.read(4097)
            after = os.fstat(stream.fileno())
            selected = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            identity = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)
            if identity(before) != identity(after) or identity(after) != identity(selected) or len(raw) != before.st_size:
                raise ValueError('Control changed during read')
        value = json.loads(raw, object_pairs_hook=unique)
        if (type(value) is not dict or set(value) != {'version', 'generation', 'state'}
                or type(value['version']) is not int or value['version'] != 1
                or value['generation'] != generation or value['state'] not in ('open', 'closed')):
            raise ValueError('Control rejected')
        return value['state']
    finally:
        os.close(parent)


def peer_uid(environ):
    connection = environ.get('gunicorn.socket')
    if (not isinstance(connection, socket.socket) or connection.family != socket.AF_UNIX
            or connection.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM):
        return None
    pid, uid, _gid = struct.unpack('iII', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('iII')))
    return uid if pid > 0 else None


class IngressControl:
    def __init__(self, application, settings, routes):
        self.application = application
        self.policy = None
        try:
            path, generation = settings['STATE_FILE'], settings['GENERATION']
            parsed = PurePosixPath(path)
            if (not path.startswith('/') or str(parsed) != path or '..' in parsed.parts
                    or len(parsed.parts) < 3 or len(parsed.parts) > 16 or len(path) > 1024
                    or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', generation)):
                raise ValueError()
            if any(type(settings[key]) is not str or len(settings[key]) > 8192
                   for key in ('PROBE_UIDS', 'PROBE_PATHS')):
                raise ValueError()
            uids = json.loads(settings['PROBE_UIDS'])
            paths = json.loads(settings['PROBE_PATHS'])
            if (type(uids) is not list or not 0 <= len(uids) <= 16
                    or any(type(uid) is not int or not 0 <= uid < 2**32 for uid in uids)
                    or len(set(uids)) != len(uids) or type(paths) is not list or not 0 <= len(paths) <= 16
                    or any(type(item) is not str or len(item) > 512 for item in paths)
                    or len(set(paths)) != len(paths) or not set(paths) <= routes):
                raise ValueError()
            self.policy = (path, generation, frozenset(uids), frozenset(paths))
        except (ValueError, TypeError, KeyError, RecursionError):
            # Partial or malformed configuration enables a permanently closed gate.
            pass

    def __call__(self, environ, start_response):
        allowed = False
        try:
            if self.policy is not None:
                path, generation, uids, paths = self.policy
                state = read_state(path, generation)
                allowed = state == 'open'
                if not allowed and environ.get('REQUEST_METHOD') == 'GET' and not environ.get('QUERY_STRING'):
                    route = environ.get('SCRIPT_NAME', '') + environ.get('PATH_INFO', '')
                    if route in paths:
                        uid = peer_uid(environ)
                        allowed = uid is not None and uid != os.geteuid() and uid in uids
        except (OSError, ValueError, TypeError, KeyError, AttributeError, struct.error, RecursionError):
            allowed = False
        if allowed:
            return self.application(environ, start_response)
        start_response('503 Service Unavailable', [('Content-Type', 'text/plain; charset=utf-8'),
                       ('Content-Length', str(len(BODY))), ('Cache-Control', 'no-store'), ('Retry-After', '5')])
        return [BODY]


def configure_ingress(app, source=None):
    source = os.environ if source is None else source
    if not any(PREFIX + key in source for key in FIELDS):
        return
    # Only reviewed read-only views, never arbitrary GETs such as logout/setup/work.
    routes = {rule.rule for rule in app.url_map.iter_rules()
              if rule.endpoint in PROBE_ENDPOINTS and not rule.arguments and 'GET' in rule.methods}
    app.wsgi_app = IngressControl(app.wsgi_app, {key: source.get(PREFIX + key) for key in FIELDS}, routes)
