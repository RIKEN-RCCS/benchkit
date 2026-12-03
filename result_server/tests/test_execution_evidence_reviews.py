"""Historical record gaps remain explicit throughout storage and rendering."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import pytest

from test_execution_evidence import bound, observation, summaries
from test_cx_persistence import storage
from test_execution_profiles import _admin_app, _cleanup, _login_admin, _login_user
from utils.execution_evidence import validate_evidence, presentation, CURRENT, HISTORY


@pytest.mark.parametrize('explicit_first', [True, False])
def test_default_basis_reimport_is_idempotent(bound, explicit_first):
    profiles, store, implicit = bound
    original = copy.deepcopy(implicit)
    explicit = copy.deepcopy(implicit)
    explicit['basis'] = 'direct_observation'
    first, second = (explicit, implicit) if explicit_first else (implicit, explicit)
    assert store.import_observation(first)
    assert not store.import_observation(second)
    assert implicit == original
    shown = next(iter(store.current(summaries(profiles)).values()))['observation']
    assert shown['basis'] == 'direct_observation'
    assert len(store.observations(summaries(profiles)[0])) == 1


def test_legacy_omitted_basis_reimport_preserves_stored_envelopes(bound):
    profiles, store, data = bound
    assert store.import_observation(data)
    with store.persistence.transaction() as conn:
        rows = conn.execute('SELECT namespace,key,value FROM cx_values WHERE namespace IN (?,?)',
            (CURRENT, HISTORY)).fetchall()
        for namespace, key, raw in rows:
            envelope = json.loads(raw)
            envelope['observation'].pop('basis', None)
            conn.execute('UPDATE cx_values SET value=? WHERE namespace=? AND key=?',
                (json.dumps(envelope), namespace, key))
        before = conn.execute('SELECT namespace,key,value FROM cx_values WHERE namespace IN (?,?) ORDER BY namespace,key',
            (CURRENT, HISTORY)).fetchall()
    explicit = copy.deepcopy(data)
    explicit['basis'] = 'direct_observation'
    assert not store.import_observation(explicit)
    assert not store.import_observation(data)
    shown = next(iter(store.current(summaries(profiles)).values()))['observation']
    assert shown['basis'] == 'direct_observation'
    assert len(store.observations(summaries(profiles)[0])) == 1
    with store.persistence._connect(readonly=True) as conn:
        after = conn.execute('SELECT namespace,key,value FROM cx_values WHERE namespace IN (?,?) ORDER BY namespace,key',
            (CURRENT, HISTORY)).fetchall()
    assert before == after


def review(value):
    value = copy.deepcopy(value)
    value['basis'] = 'saved_record_review'
    value['pipelines'][0]['status'] = 'unknown'
    value['jobs'][0].update(name=None, stage=None, phase='unknown')
    value['jobs'][0]['compute']['observed_at'] = None
    return value


def test_saved_review_roundtrip_retains_gaps_and_separate_review_time(bound):
    profiles, store, data = bound
    data = review(data)
    assert store.import_observation(data)
    assert not store.import_observation(data)
    envelope = next(iter(store.current(summaries(profiles)).values()))
    shown = presentation(envelope)
    assert shown['saved_record_review']
    assert shown['status'] == 'unknown'
    assert shown['stages'] == 'Stage unknown: failed'
    assert shown['observation']['jobs'][0]['compute']['observed_at'] is None
    assert shown['observation']['jobs'][0]['compute']['started'] is None


@pytest.mark.parametrize('review_first', [True, False])
def test_new_review_does_not_displace_direct_observation(bound, review_first):
    profiles, store, direct = bound
    historical = review(direct)
    historical['observed_at'] = '2026-12-02T00:00:00Z'
    for data in ((historical, direct) if review_first else (direct, historical)):
        assert store.import_observation(data)
    shown = next(iter(store.current(summaries(profiles)).values()))['observation']
    assert shown['pipelines'][0]['status'] == 'failed'
    assert shown.get('basis', 'direct_observation') == 'direct_observation'
    assert len(store.observations(summaries(profiles)[0])) == 2


@pytest.mark.parametrize('module', [True, False])
def test_review_cli_in_separate_process(bound, tmp_path, module):
    profiles, store, data = bound
    plan, incoming = tmp_path / 'plan.json', tmp_path / 'incoming.json'
    plan.write_text(json.dumps(dict(database=str(store.persistence.path),
        key_file=str(store.persistence.storage.key_file))))
    incoming.write_text(json.dumps(review(data)))
    for path in (plan, incoming): path.chmod(0o600)
    target = ['-m', 'result_server.execution_evidence'] if module else ['result_server/execution_evidence.py']
    result = subprocess.run([sys.executable, '-B', *target, '--plan', str(plan), '--input', str(incoming)],
        cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout
    assert json.loads(result.stdout) == dict(status='success', changed=True)
    assert next(iter(store.current(summaries(profiles)).values()))['observation']['basis'] == 'saved_record_review'


@pytest.mark.parametrize('field', ['basis', 'pipeline', 'name', 'stage', 'compute_time'])
def test_direct_observations_keep_existing_strict_contract(field):
    value = observation()
    if field == 'basis': value['basis'] = 'guessed'
    elif field == 'pipeline': value['pipelines'][0]['status'] = 'unknown'
    elif field in ('name', 'stage'): value['jobs'][0][field] = None
    else: value['jobs'][0]['compute']['observed_at'] = None
    with pytest.raises(ValueError): validate_evidence(value)


@pytest.mark.parametrize('mutation', ['start', 'exit', 'graph', 'unknown_field', 'time', 'identity'])
def test_review_does_not_relax_compute_graph_or_identity_checks(bound, mutation):
    profiles, store, data = bound
    data = review(data)
    if mutation == 'start': data['jobs'][0]['compute'].update(status='completed', started=None)
    elif mutation == 'exit': data['jobs'][0]['compute'].update(exit_code=1, started=False)
    elif mutation == 'graph': data['jobs'][0]['pipeline_id'] = 999
    elif mutation == 'unknown_field': data['trace'] = 'not accepted'
    elif mutation == 'time': data['observed_at'] = '2026-11-20T01:00:00'
    else: data['project'] = data['pipelines'][0]['project'] = data['jobs'][0]['project'] = 'other.example.org/group/park'
    with pytest.raises(ValueError): store.import_observation(data)
    assert not store.current(summaries(profiles))


def test_review_renders_unknown_metadata_with_existing_admin_boundary(bound, monkeypatch):
    profiles, store, data = bound
    data = review(data)
    store.import_observation(data)
    app, paths = _admin_app(profiles.db_path)
    app.extensions['cx_persistence'] = store.persistence
    def forbidden(*args, **kwargs): raise AssertionError('No Result scan')
    monkeypatch.setattr('routes.admin.execution_result_links', forbidden)
    try:
        client = app.test_client()
        url = f'/admin/execution-profiles/history/manual/{data["record_id"]}/evidence'
        assert client.get(url).status_code in (302, 401, 403)
        _login_user(client)
        assert client.get(url).status_code in (302, 403)
        _login_admin(client)
        response = client.get(url)
        assert response.status_code == 200
        text = response.get_data(as_text=True)
        for label in ('Saved records reviewed at', 'Stage unknown', 'Observation time unknown', 'Job #90'):
            assert label in text
        assert '>None<' not in text
        runs = client.get('/admin/execution-profiles?tab=runs')
        assert runs.status_code == 200
        assert 'CI recorded: unknown' in runs.get_data(as_text=True)
    finally:
        _cleanup(paths)
