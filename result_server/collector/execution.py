"""Read-only pipeline/job traversal and bounded structured artifact selection."""
from datetime import datetime, timezone
from http.client import HTTPException
import io
import json
from pathlib import PurePosixPath
import re
import stat
import zipfile
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request

from .gitlab import RunnerClient, ObservationError, MAX_BYTES

STATES = frozenset(('created', 'waiting_for_resource', 'preparing', 'pending', 'running',
    'success', 'failed', 'canceled', 'skipped', 'manual', 'scheduled'))


def positive(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise ObservationError('invalid_response')
    return value


def text(value):
    if not isinstance(value, str) or not value or len(value) > 160 or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ObservationError('invalid_response')
    return value


def status(value):
    if not isinstance(value, str) or value not in STATES:
        raise ObservationError('invalid_response')
    return value


def timestamp(value):
    try:
        if not isinstance(value, str):
            raise ValueError
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.utcoffset() is None:
            raise ValueError
        return parsed.astimezone(timezone.utc).isoformat(timespec='microseconds')
    except (ValueError, OverflowError):
        raise ObservationError('artifact_invalid') from None


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


class ExecutionClient(RunnerClient):
    def rows(self, path, *, retried=False):
        result, seen, page = [], set(), 1
        while page:
            if page in seen or len(seen) >= 16:
                raise ObservationError('pagination_limit')
            seen.add(page)
            query = dict(page=page, per_page=100)
            if retried:
                query['include_retried'] = 'true'
            rows, page = self._get(path, query)
            if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
                raise ObservationError('invalid_response')
            result.extend(rows)
            if len(result) > 1024:
                raise ObservationError('response_too_large')
        return result

    def artifact_records(self, project, job):
        path = 'projects/' + quote(project, safe='') + '/jobs/' + str(job) + '/artifacts'
        remaining = self.deadline - __import__('time').monotonic()
        if remaining <= 0:
            raise ObservationError('collection_timeout')
        request = Request(self.target.server + '/api/v4/' + path, method='GET',
                          headers={'PRIVATE-TOKEN': self._token, 'Accept-Encoding': 'identity'})
        try:
            with self._opener().open(request, timeout=min(20, remaining)) as response:
                raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ObservationError('artifact_limit')
            return decode_artifacts(raw, job, self._token)
        except HTTPError as error:
            code = error.code
            error.close()
            if code == 404:
                return []
            raise ObservationError('http_' + str(code)) from None
        except (URLError, OSError, TimeoutError, HTTPException):
            raise ObservationError('connection_failed') from None


def decode_artifacts(raw, job_id, token=''):
    """Never extract or retain archives/logs. Read only recognized JSON records."""
    records, total = [], 0
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            if len(archive.infolist()) > 512:
                raise ObservationError('artifact_limit')
            for item in archive.infolist():
                path = PurePosixPath(item.filename)
                if path.is_absolute() or '..' in path.parts or '\\' in item.filename or stat.S_ISLNK(item.external_attr >> 16):
                    raise ObservationError('artifact_invalid')
                if item.is_dir() or path.name not in ('execution.json', 'scheduler.jsonl'):
                    continue
                total += item.file_size
                if total > MAX_BYTES or item.file_size > 1024 * 1024 or len(records) >= 128:
                    raise ObservationError('artifact_limit')
                data = archive.read(item).decode('utf-8')
                if token and token in data:
                    raise ObservationError('credential_echo')
                lines = data.splitlines() if path.name == 'scheduler.jsonl' else [data]
                if len(lines) > 256:
                    raise ObservationError('artifact_limit')
                for line in lines:
                    if not line.strip():
                        continue
                    record = json.loads(line, object_pairs_hook=unique)
                    if (not isinstance(record, dict) or type(record.get('schema_version')) is not int
                            or record.get('schema_version') != 1
                            or str(record.get('ci_job_id')) != str(job_id)):
                        raise ObservationError('artifact_invalid')
                    records.append(record)
                    if len(records) > 256:
                        raise ObservationError('artifact_limit')
        return records
    except ObservationError:
        raise
    except (ValueError, UnicodeError, zipfile.BadZipFile, RuntimeError, RecursionError, OSError, EOFError):
        raise ObservationError('artifact_invalid') from None


def computations(records, pipeline, observed_at):
    """Only explicit compute/accounting facts, never a GitLab timeout/exit code."""
    scheduler, execution = {}, []
    for record in sorted(records, key=lambda r: timestamp(r.get('observed_at'))):
        if str(record.get('ci_pipeline_id')) != str(pipeline):
            raise ObservationError('artifact_invalid')
        if timestamp(record.get('observed_at')) > observed_at:
            raise ObservationError('artifact_invalid')
        if record.get('kind') == 'scheduler_observation':
            jid = record.get('scheduler_job_id')
            if jid is None:
                continue
            if not isinstance(jid, str) or not re.fullmatch('[A-Za-z0-9_.-]{1,128}', jid):
                raise ObservationError('artifact_invalid')
            label = record.get('scheduler')
            if not isinstance(label, str) or not re.fullmatch('[A-Za-z0-9_-]{1,64}', label):
                raise ObservationError('artifact_invalid')
            item = scheduler.setdefault((label, jid), dict(scheduler=label, job_id=jid,
                started=None, status='unknown', exit_code=None, source='runner_record',
                observed_at=timestamp(record['observed_at'])))
            # Submission/wait timeout/cancel request do not establish compute lifecycle.
            if record.get('event') == 'accounting':
                state = record.get('detail')
                started_at = record.get('scheduler_started_at')
                ended_at = record.get('scheduler_ended_at')
                for value in (started_at, ended_at):
                    if value and timestamp(value) > timestamp(record['observed_at']):
                        raise ObservationError('artifact_invalid')
                if started_at and ended_at and timestamp(ended_at) < timestamp(started_at):
                    raise ObservationError('artifact_invalid')
                if record.get('scheduler_started_at'):
                    item['started'] = True
                if state in ('RUNNING', 'COMPLETED') and item['started'] is True:
                    item['status'] = 'running' if state == 'RUNNING' else 'completed'
                if state in ('FAILED', 'CANCELLED', 'TIMEOUT'):
                    item['status'] = {'FAILED': 'failed', 'CANCELLED': 'canceled', 'TIMEOUT': 'timeout'}[state]
                code = record.get('scheduler_exit_code')
                if (item['started'] is True and record.get('scheduler_ended_at') and isinstance(code, str)
                        and re.fullmatch('[0-9]+(?::0)?', code)):
                    item['exit_code'] = int(code.split(':')[0])
                item['source'] = 'scheduler_record'
                item['observed_at'] = timestamp(record['observed_at'])
        elif record.get('kind') == 'benchmark_execution':
            if record.get('status') not in ('running', 'completed', 'failed'):
                raise ObservationError('artifact_invalid')
            if timestamp(record.get('started_at')) > timestamp(record.get('observed_at')):
                raise ObservationError('artifact_invalid')
            code = record.get('exit_code')
            if code is not None and (type(code) is not int or not -(2**31) <= code < 2**31):
                raise ObservationError('artifact_invalid')
            if (record['status'] == 'running' and code is not None
                    or record['status'] == 'completed' and code not in (None, 0)
                    or record['status'] == 'failed' and code == 0):
                raise ObservationError('artifact_invalid')
            execution.append(record)
        else:
            raise ObservationError('artifact_invalid')
    values = list(scheduler.values())
    # Sharing a CI job is not proof that an execution belongs to a scheduler ID.
    values.extend(dict(scheduler='unknown', job_id=None, started=True,
        status=r['status'], exit_code=r['exit_code'], source='execution_record',
        observed_at=timestamp(r['observed_at'])) for r in execution)
    if len(values) > 64:
        raise ObservationError('artifact_limit')
    return values


def collect(task, clients, *, observed_at=None):
    """Traverse configured projects on their own tokens, ignoring returned URLs."""
    fixed_observed_at = observed_at
    observed_at = observed_at or datetime.now(timezone.utc).isoformat(timespec='microseconds')
    if task['project'] not in clients:
        raise ObservationError('project_not_allowed')
    catalog = {}
    for key, client in clients.items():
        if key.split('/')[0] != task['project'].split('/')[0]:
            continue
        row, _ = client._get('projects/' + quote(client.target.project, safe=''))
        if not isinstance(row, dict) or row.get('path_with_namespace') != client.target.project:
            raise ObservationError('invalid_response')
        catalog[positive(row.get('id'))] = key
    pipelines, jobs, seen_jobs = [], [], set()
    queue = [(task['project'], positive(task['pipeline_id']), None)]
    visited = set()
    while queue:
        project, pid, parent = queue.pop(0)
        if (project, pid) in visited or len(visited) >= 128:
            raise ObservationError('pagination_limit')
        visited.add((project, pid))
        client = clients[project]
        base = 'projects/' + quote(client.target.project, safe='') + '/pipelines/' + str(pid)
        row, _ = client._get(base)
        if not isinstance(row, dict) or row.get('id') != pid or catalog.get(row.get('project_id')) != project:
            raise ObservationError('invalid_response')
        pipelines.append(dict(project=project, id=pid, parent=parent, status=status(row.get('status'))))
        for job in client.rows(base + '/jobs', retried=True):
            jid = positive(job.get('id'))
            if job.get('pipeline', {}).get('id') != pid or (project, jid) in seen_jobs:
                raise ObservationError('invalid_response')
            seen_jobs.add((project, jid))
            if len(jobs) >= 1024:
                raise ObservationError('response_too_large')
            item = dict(project=project, pipeline_id=pid, id=jid, name=text(job.get('name')),
                        stage=text(job.get('stage')), phase='unknown', status=status(job.get('status')), compute=None)
            if item['status'] in ('success', 'failed', 'canceled'):
                try:
                    records = client.artifact_records(client.target.project, jid)
                    values = computations(records, pid, fixed_observed_at or datetime.now(timezone.utc).isoformat(timespec='microseconds'))
                    if len(values) == 1:
                        item['compute'] = values[0]
                    elif values:
                        item['computations'] = values
                except ObservationError as error:
                    item['compute_error'] = error.args[0] if error.args[0] in {
                        'http_401', 'http_403', 'http_404', 'artifact_limit', 'artifact_invalid',
                        'connection_failed', 'collection_timeout', 'credential_echo'} else 'artifact_invalid'
                except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                    item['compute_error'] = 'artifact_invalid'
            jobs.append(item)
        for bridge in client.rows(base + '/bridges'):
            downstream = bridge.get('downstream_pipeline')
            if downstream is None:
                continue
            child = catalog.get(downstream.get('project_id'))
            if child is None:
                raise ObservationError('project_not_allowed')
            queue.append((child, positive(downstream.get('id')), dict(project=project, id=pid)))
    return dict(version=1, **task, observed_at=fixed_observed_at or datetime.now(timezone.utc).isoformat(timespec='microseconds'),
                pipelines=pipelines, jobs=jobs)
