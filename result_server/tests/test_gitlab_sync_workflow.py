"""Exercise GitLab.com mirror pushes without contacting the mirror."""

import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest


WORKFLOW = Path(__file__).resolve().parents[2] / '.github/workflows/sync-to-gitlab.yml'
SYNTHETIC_DEPLOY_KEY = 'synthetic deploy key only'


def job(name):
    text = WORKFLOW.read_text().split('  ' + name + ':\n', 1)[1]
    return text.split('\n  sync-', 1)[0]


def push_script(name):
    lines = job(name).splitlines()
    start = next(i for i, line in enumerate(lines) if line == '        run: |'
                 and any('Push protected branches' in x for x in lines[max(0, i - 8):i]))
    return textwrap.dedent('\n'.join(lines[start + 1:]))


@pytest.fixture
def mirrors(tmp_path):
    tools = tmp_path / 'tools'
    tools.mkdir()
    ssh_tmp = tmp_path / 'ssh-tmp'
    ssh_tmp.mkdir()
    fake_git = tools / 'git'
    fake_git.write_text('#!' + sys.executable + '\n' + textwrap.dedent('''
        import json, os, pathlib, shlex, stat, sys, time
        args = sys.argv[1:]
        target = os.environ['TEST_MIRROR']
        if args[:2] == ['remote', 'add']:
            assert len(args) == 4
            assert args[2] == 'gitlab-com'
            assert args[3].startswith('git@gitlab.com:') and args[3].endswith('.git')
            assert 'GITLAB_COM_DEPLOY_KEY' not in os.environ
            ssh = shlex.split(os.environ['GIT_SSH_COMMAND'])
            assert ssh[:3] == ['ssh', '-F', '/dev/null']
            key = pathlib.Path(ssh[ssh.index('-i') + 1])
            options = {value for flag, value in zip(ssh, ssh[1:]) if flag == '-o'}
            assert {'IdentityAgent=none', 'IdentitiesOnly=yes', 'BatchMode=yes',
                    'StrictHostKeyChecking=yes', 'HostKeyAlgorithms=ssh-ed25519'} <= options
            known_hosts, = (pathlib.Path(value.split('=', 1)[1]) for value in options
                            if value.startswith('UserKnownHostsFile='))
            assert key.parent.parent == pathlib.Path(os.environ['TMPDIR'])
            assert known_hosts.parent == key.parent
            assert stat.S_IMODE(key.parent.stat().st_mode) == 0o700
            assert stat.S_IMODE(key.stat().st_mode) == stat.S_IMODE(known_hosts.stat().st_mode) == 0o600
            assert key.read_text() == os.environ['TEST_EXPECTED_KEY'] + '\\n'
            host, algorithm, public_key = known_hosts.read_text().split()
            assert (host, algorithm) == ('gitlab.com', 'ssh-ed25519') and public_key
            raise SystemExit(0)
        assert args[0] == 'push'
        with open(os.environ['TEST_CALLS'], 'a') as out:
            out.write(json.dumps(args) + '\\n')
        failure = os.environ.get('TEST_FAIL', '')
        raise SystemExit(1 if failure == 'all' or (failure == 'tags' and '--tags' in args) else 0)
    '''))
    fake_git.chmod(0o700)
    yield tmp_path, dict(PATH=str(tools) + os.pathsep + os.defpath, HOME=str(tmp_path),
                         TMPDIR=str(ssh_tmp), TEST_EXPECTED_KEY=SYNTHETIC_DEPLOY_KEY,
                         GITLAB_COM_DEPLOY_KEY=SYNTHETIC_DEPLOY_KEY)
    assert not list(ssh_tmp.iterdir())


def command(mirrors, target, **overrides):
    root, env = mirrors
    return ['bash', '-c', push_script('sync-gitlab-com')], {
        **env, 'TEST_MIRROR': target, 'TEST_CALLS': str(root / (target + '.jsonl')), **overrides}


def run(mirrors, target, **overrides):
    args, env = command(mirrors, target, **overrides)
    return subprocess.run(args, env=env, capture_output=True, text=True, timeout=10)


def calls(mirrors, target):
    path = mirrors[0] / (target + '.jsonl')
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def test_gitlab_com_fetches_protected_refs():
    for name in ('sync-gitlab-com',):
        text = job(name)
        assert 'needs:' not in text
        assert 'continue-on-error:' not in text
        assert 'fetch-depth: 0' in text
        assert 'git fetch origin +refs/heads/develop:refs/remotes/origin/develop +refs/heads/main:refs/remotes/origin/main' in text
    assert 'steps.refs.outcome' not in job('sync-gitlab-com')
    assert 'prepare-gitlab-repo' not in job('sync-gitlab-com')


def test_github_credentials_are_read_only_and_not_persisted():
    workflow = WORKFLOW.read_text()
    assert '\npermissions:\n  contents: read\n' in workflow
    for name in ('sync-gitlab-com',):
        text = job(name)
        assert 'permissions:' not in text
        assert 'persist-credentials: false' in text


@pytest.mark.parametrize('target', ['com'])
def test_push_targets_ci_skip_tags_and_force_policy(mirrors, target):
    assert run(mirrors, target).returncode == 0
    remote = 'gitlab-com'
    branch = ['push', '-o', 'ci.skip', remote,
              'refs/remotes/origin/develop:refs/heads/develop',
              'refs/remotes/origin/main:refs/heads/main']
    tags = ['push', '-o', 'ci.skip', remote, '--tags']
    assert calls(mirrors, target) == [branch, tags]


@pytest.mark.parametrize('target', ['com'])
@pytest.mark.parametrize('failure', ['all', 'tags'])
def test_push_failure_remains_a_failure(mirrors, target, failure):
    assert run(mirrors, target, TEST_FAIL=failure).returncode != 0
    assert len(calls(mirrors, target)) == (1 if failure == 'all' else 2)


def test_gitlab_com_deploy_key_is_required(mirrors):
    result = run(mirrors, 'com', GITLAB_COM_DEPLOY_KEY='')
    assert result.returncode != 0
    assert 'GITLAB_COM_DEPLOY_KEY is required' in result.stdout
    assert calls(mirrors, 'com') == []


def test_retired_mirror_is_not_configured():
    workflow = WORKFLOW.read_text()
    assert 'sync-swc:' not in workflow
    assert 'secrets.GITLAB_TOKEN' not in workflow
    assert 'secrets.GITLAB_REPO' not in workflow
