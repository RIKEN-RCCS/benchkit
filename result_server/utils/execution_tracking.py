"""CX-owned work selection and atomic storage; never holds a GitLab token."""
import base64
from datetime import datetime, timezone
import json

from .execution_evidence import ExecutionEvidenceStore, _key, _time, _project, matches, validate_evidence
from .execution_history import list_execution_history, summarize_execution_history
from .execution_profiles import ExecutionProfileStore

NAMESPACE = 'execution_tracking_status'
ERRORS = frozenset(('http_401', 'http_403', 'http_404', 'http_429', 'http_500', 'http_502',
    'http_503', 'http_504', 'connection_failed', 'collection_timeout', 'invalid_response',
    'response_too_large', 'pagination_limit', 'project_not_allowed', 'artifact_invalid',
    'artifact_limit', 'credential_unavailable', 'credential_echo', 'collection_failed'))
TERMINAL = frozenset(('success', 'failed', 'canceled', 'skipped'))


def cursor_encode(value):
    return base64.urlsafe_b64encode(json.dumps(value, separators=(',', ':')).encode()).decode()


def cursor_decode(value):
    if not value:
        return None
    if not isinstance(value, str) or len(value) > 256:
        raise ValueError('Invalid tracking cursor')
    raw = base64.b64decode(value, altchars=b'-_', validate=True)
    data = json.loads(raw)
    if (not isinstance(data, list) or len(data) != 3 or not isinstance(data[0], str)
            or len(data[0]) > 64 or type(data[1]) is not int or data[1] <= 0
            or data[2] not in ('manual', 'runner')):
        raise ValueError('Invalid tracking cursor')
    return data


class TrackingStore:
    def __init__(self, persistence):
        self.evidence = ExecutionEvidenceStore(persistence)
        self.persistence = persistence
        self.profiles = ExecutionProfileStore(str(persistence.path), key_file=persistence.storage.key_file)

    def statuses(self, summaries):
        keys = [_key(s['source'], s['record_id']) for s in summaries]
        if not keys:
            return {}
        if len(keys) > 80:
            raise ValueError('Tracking page exceeds limit')
        with self.persistence._connect(readonly=True) as conn:
            rows = conn.execute('SELECT key,value FROM cx_values WHERE namespace=? AND key IN (' +
                                ','.join('?' for _ in keys) + ')', (NAMESPACE, *keys)).fetchall()
        values = {row[0]: json.loads(row[1]) for row in rows}
        return {key: values[key] for key, summary in zip(keys, summaries)
                if key in values and matches(values[key], summary)}

    def work(self, projects, cursor='', *, now=None):
        now = now or datetime.now(timezone.utc)
        runs = list_execution_history(self.profiles, status='submitted', limit=40, before=cursor_decode(cursor))
        summaries = [summarize_execution_history(r) for r in runs]
        statuses = self.statuses(summaries)
        tasks = []
        for summary in summaries:
            project = str(summary['gitlab_project']).removesuffix('.git')
            pipeline = str(summary['pipeline_id'])
            if (summary['dry_run'] or project not in projects
                    or not pipeline.isascii() or not pipeline.isdecimal() or int(pipeline) <= 0):
                continue
            prior = statuses.get(_key(summary['source'], summary['record_id']))
            if prior:
                age = (now - datetime.fromisoformat(prior['checked_at'])).total_seconds()
                if 0 <= age < 30 or prior.get('settled') is True and 0 <= age < 3600:
                    continue
            tasks.append(dict(source=summary['source'], record_id=summary['record_id'],
                              project=project, pipeline_id=int(pipeline)))
        next_cursor = ''
        if len(runs) == 40:
            last = summaries[-1]
            next_cursor = cursor_encode([runs[-1]['created_at'], last['record_id'], last['source']])
        return dict(tasks=tasks, cursor=next_cursor)

    def accept(self, result, projects, *, now=None):
        now = now or datetime.now(timezone.utc)
        if not isinstance(result, dict) or set(result) != {'task', 'checked_at', 'error', 'observation'}:
            raise ValueError('Invalid tracking result')
        task = result['task']
        if (not isinstance(task, dict) or set(task) != {'source', 'record_id', 'project', 'pipeline_id'}
                or _project(task['project']) not in projects or type(task['pipeline_id']) is not int
                or task['pipeline_id'] <= 0):
            raise ValueError('Tracking target outside scope')
        key = _key(task['source'], task['record_id'])
        checked = _time(result['checked_at'])
        age = (now - datetime.fromisoformat(checked)).total_seconds()
        if not -30 <= age <= 86400:
            raise ValueError('Tracking observation outside time window')
        error, evidence = result['error'], result['observation']
        if error is not None and (error not in ERRORS or evidence is not None):
            raise ValueError('Invalid tracking error')
        if error is None:
            evidence = validate_evidence(evidence)
            if (evidence.get('basis', 'direct_observation') != 'direct_observation'
                    or any(evidence[k] != task[k] for k in task)
                    or any(p['project'] not in projects for p in evidence['pipelines'])
                    or evidence['observed_at'] != checked):
                raise ValueError('Tracking observation binding differs')
        with self.persistence.transaction() as conn:
            runs = list_execution_history(self.profiles, source=task['source'], record_id=task['record_id'], limit=1)
            if not runs or not matches(task, summarize_execution_history(runs[0])):
                raise ValueError('Tracking result does not match submission')
            prior = conn.execute('SELECT value FROM cx_values WHERE namespace=? AND key=?', (NAMESPACE, key)).fetchone()
            old = json.loads(prior[0]) if prior else None
            if old and old['checked_at'] > checked:
                return dict(changed=False)
            if old and old['checked_at'] == checked:
                if old['error'] != error:
                    raise ValueError('Conflicting tracking result')
            changed = False
            terminal = False
            if evidence is not None:
                changed = self.evidence._import(conn, evidence, key, key + ':' + checked)
                terminal = (all(p['status'] in TERMINAL for p in evidence['pipelines'])
                            and all(j['status'] in TERMINAL for j in evidence['jobs']))
            first_terminal = old.get('first_terminal') if old and terminal else None
            if terminal and first_terminal is None:
                first_terminal = checked
            settled = bool(terminal and (now - datetime.fromisoformat(first_terminal)).total_seconds() >= 180)
            value = dict(task, checked_at=checked, error=error, first_terminal=first_terminal, settled=settled)
            conn.execute('INSERT INTO cx_values(namespace,key,value) VALUES(?,?,?) ON CONFLICT(namespace,key) '
                         'DO UPDATE SET value=excluded.value', (NAMESPACE, key, json.dumps(value)))
        return dict(changed=changed)
