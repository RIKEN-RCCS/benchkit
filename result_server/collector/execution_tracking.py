"""Standalone tracking loop: HTTPS only, no CX database/key or submission client."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import ssl
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, ProxyHandler, HTTPSHandler, build_opener

from .execution import ExecutionClient, collect, positive
from .gitlab import MonitorTarget, ObservationError, validate_target, MAX_BYTES
from .state import private_directory, _read, _check, read_delivery_key
from .transport import _NoRedirect


def load(path):
    path = Path(path)
    with private_directory(path.parent) as directory:
        value = json.loads(_read(directory, path.name, 65536), object_pairs_hook=unique)
    if (not isinstance(value, dict) or set(value) - {'ca_file'} != {
            'endpoint', 'key_file', 'state_directory', 'targets'}
            or not isinstance(value['targets'], list) or not 1 <= len(value['targets']) <= 32):
        raise ValueError('Invalid tracking configuration')
    endpoint = urlsplit(value['endpoint'])
    if (endpoint.scheme != 'https' or not endpoint.hostname or endpoint.username or endpoint.password
            or endpoint.query or endpoint.fragment or '%' in value['endpoint'] or '\\' in value['endpoint']
            or any(part in ('.', '..') for part in endpoint.path.split('/'))
            or not endpoint.path.endswith('/api/v1/execution-tracking')
            or not re.fullmatch('[A-Za-z0-9.-]+(?::[0-9]+)?', endpoint.netloc)):
        raise ValueError('Invalid tracking endpoint')
    for name in ('key_file', 'state_directory', 'ca_file'):
        if name in value and (not isinstance(value[name], str) or not Path(value[name]).is_absolute()
                              or '..' in Path(value[name]).parts):
            raise ValueError('Invalid private path')
    projects = set()
    for item in value['targets']:
        if not isinstance(item, dict) or set(item) != {'server', 'project', 'token_file'}:
            raise ValueError('Invalid tracking target')
        target = MonitorTarget('tracking', item['server'], item['project'], Path(item['token_file']))
        validate_target(target)
        key = urlsplit(target.server).netloc + '/' + target.project
        if key in projects or target.token_file == Path(value['key_file']):
            raise ValueError('Invalid tracking credentials')
        projects.add(key)
    return value


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate tracking field')
        result[key] = value
    return result


class Transport:
    def __init__(self, config):
        self.endpoint = config['endpoint']
        self.key = read_delivery_key(config['key_file'])
        context = ssl.create_default_context()
        if config.get('ca_file'):
            context.load_verify_locations(cafile=config['ca_file'])
        self.opener = build_opener(ProxyHandler({}), _NoRedirect(), HTTPSHandler(context=context))

    def request(self, route, *, data=None, cursor='', timeout=20):
        if route not in ('work', 'results') or route == 'work' and data is not None:
            raise ValueError('Invalid tracking route')
        url = self.endpoint + '/' + route + ('?' + urlencode(dict(cursor=cursor)) if cursor else '')
        req = Request(url, method='GET' if data is None else 'POST',
            data=None if data is None else json.dumps(data).encode(), headers={
                'X-Collector-Key': self.key, 'Content-Type': 'application/json',
                'Accept': 'application/json', 'Accept-Encoding': 'identity'})
        try:
            with self.opener.open(req, timeout=timeout) as response:
                if response.headers.get_content_type() != 'application/json' or response.headers.get('Content-Encoding', 'identity') != 'identity':
                    raise ValueError('Invalid tracking response')
                raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES or self.key.encode() in raw:
                raise ValueError('Invalid tracking response')
            return json.loads(raw, object_pairs_hook=unique)
        except HTTPError as error:
            error.close()
            raise RuntimeError('tracking_delivery_failed') from None
        except (URLError, TimeoutError, OSError):
            raise RuntimeError('tracking_connection_failed') from None


def run_once(config, *, transport=None, client_factory=ExecutionClient, clock=time.monotonic):
    """One bounded scan page. The next invocation continues its stable keyset cursor."""
    binding = dict(endpoint=config['endpoint'], targets=sorted(
        item['server'] + '/' + item['project'] for item in config['targets']))
    state_dir = Path(config['state_directory'])
    with private_directory(state_dir) as directory:
        fd = os.open('tracking.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
        with os.fdopen(fd, 'rb') as lock:
            _check(os.fstat(lock.fileno()), 0o600)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                state = json.loads(_read(directory, 'tracking.json', 65536), object_pairs_hook=unique)
            except FileNotFoundError:
                state = dict(binding=binding, cursor='')
            if (not isinstance(state, dict) or set(state) != {'binding', 'cursor'} or state['binding'] != binding
                    or not isinstance(state['cursor'], str) or len(state['cursor']) > 256):
                raise ValueError('Tracking state binding differs')
            deadline = clock() + 240
            transport = transport or Transport(config)
            page = transport.request('work', cursor=state['cursor'])
            if (not isinstance(page, dict) or set(page) != {'tasks', 'cursor'}
                    or not isinstance(page['tasks'], list) or len(page['tasks']) > 40
                    or not isinstance(page['cursor'], str) or len(page['cursor']) > 256):
                raise ValueError('Invalid tracking work page')
            targets = {urlsplit(t['server']).netloc + '/' + t['project']: t for t in config['targets']}
            clients, errors = {}, {}
            for project, target in targets.items():
                try:
                    client = client_factory(MonitorTarget('tracking', target['server'], target['project'], Path(target['token_file'])))
                    client.deadline = deadline
                    clients[project] = client
                except ObservationError:
                    errors[project] = 'credential_unavailable'
            counts = dict(observed=0, failed=0)
            for task in page['tasks']:
                if (not isinstance(task, dict) or set(task) != {'source', 'record_id', 'project', 'pipeline_id'}
                        or task['project'] not in targets or task['source'] not in ('manual', 'runner')):
                    raise ValueError('Tracking work target outside scope')
                positive(task['record_id']); positive(task['pipeline_id'])
                if clock() >= deadline:
                    raise RuntimeError('tracking_cycle_timeout')
                observation, error = None, errors.get(task['project'])
                if error is None:
                    try:
                        observation = collect(task, clients)
                        if len(json.dumps(dict(task=task, checked_at=observation['observed_at'],
                                error=None, observation=observation)).encode()) > 1024 * 1024:
                            observation = None
                            raise ObservationError('response_too_large')
                    except ObservationError as failure:
                        allowed = {'http_401', 'http_403', 'http_404', 'http_429', 'http_500', 'http_502',
                            'http_503', 'http_504', 'connection_failed', 'collection_timeout',
                            'invalid_response', 'response_too_large', 'pagination_limit', 'project_not_allowed'}
                        error = failure.args[0] if failure.args and failure.args[0] in allowed else 'collection_failed'
                    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                        error = 'invalid_response'
                from datetime import datetime, timezone
                checked = observation['observed_at'] if observation else datetime.now(timezone.utc).isoformat(timespec='microseconds')
                ack = transport.request('results', data=dict(task=task, checked_at=checked, error=error,
                                                            observation=observation), timeout=max(.1, min(20, deadline-clock())))
                if not isinstance(ack, dict) or ack.get('status') != 'accepted' or type(ack.get('changed')) is not bool:
                    raise ValueError('Tracking acknowledgement not confirmed')
                counts['failed' if error else 'observed'] += 1
            # Commit the scan cursor only after every result was acknowledged.
            payload = json.dumps(dict(binding=binding, cursor=page['cursor'])).encode()
            name = '.tracking-' + uuid.uuid4().hex
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(payload); stream.flush(); os.fsync(stream.fileno())
            os.replace(name, 'tracking.json', src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
            return counts


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--interval', type=int, default=0, help='0: one cycle; otherwise 30-3600 seconds')
    args = parser.parse_args(argv)
    if args.interval != 0 and not 30 <= args.interval <= 3600:
        parser.error('interval must be 0 or 30-3600')
    try:
        config = load(args.config)
        while True:
            print(json.dumps(dict(status='complete', **run_once(config))), flush=True)
            if not args.interval:
                return 0
            time.sleep(args.interval)
    except Exception:
        print(json.dumps(dict(status='stopped', retry_performed=False)), flush=True)
        return 1
