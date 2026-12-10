"""Shared encrypted stores keep reader and writer authority separate."""

import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils.encrypted_sqlite import EncryptedDatabaseError, EncryptedSQLite  # noqa: E402
from utils.shared_db_access import SharedAccess, _access_from_policy  # noqa: E402


def test_roles_are_opt_in_and_v1_keeps_writer_only_access(tmp_path, monkeypatch):
    path = tmp_path / 'db'
    entry = {'writers': [2001]}
    value = {'version': 1, 'databases': {str(path): entry}}
    writer_only = _access_from_policy(value, path)
    monkeypatch.setattr(os, 'geteuid', lambda: 2001)
    writer_only.authorize(readonly=False)
    writer_only.authorize(readonly=True)
    monkeypatch.setattr(os, 'geteuid', lambda: 2002)
    with pytest.raises(EncryptedDatabaseError, match='outside explicit policy'):
        writer_only.authorize(readonly=True)
    entry['readers'] = [2002]
    with pytest.raises(EncryptedDatabaseError, match='Invalid shared database roles'):
        _access_from_policy(value, path)
    value['version'] = 2
    reader_access = _access_from_policy(value, path)
    reader_access.authorize(readonly=True)
    with pytest.raises(EncryptedDatabaseError, match='outside explicit policy'):
        reader_access.authorize(readonly=False)
    assert _access_from_policy(value, tmp_path / 'unrelated') is None


@pytest.mark.parametrize('readers', [[2001], [True], [0], ['2002'], None, '2002'])
def test_invalid_reader_roles_fail_closed(tmp_path, readers):
    path = tmp_path / 'db'
    value = {'version': 2, 'databases': {str(path): {'writers': [2001], 'readers': readers}}}
    with pytest.raises(EncryptedDatabaseError, match='Invalid shared database roles'):
        _access_from_policy(value, path)


@pytest.mark.parametrize('create', [False, True])
def test_reader_cannot_open_or_create_writable_db(tmp_path, monkeypatch, create):
    store = EncryptedSQLite(tmp_path / 'db', tmp_path / 'keys' / 'unused.key')
    access = SharedAccess(store.path, [2001], [2002])
    monkeypatch.setattr(os, 'geteuid', lambda: 2002)
    monkeypatch.setattr(store, '_shared_access', lambda: access)
    with pytest.raises(EncryptedDatabaseError, match='outside explicit policy'):
        with store.connect(create=create):
            pytest.fail('Unexpected writable connection')
    assert not store.path.exists()


@pytest.mark.skipif(not shutil.which('setfacl') or not Path('/usr/bin/getfacl').exists(),
                    reason='requires POSIX ACL tools')
def test_exact_reader_acl_and_inheritance(tmp_path):
    writer = os.geteuid()
    reader = 65534 if writer != 65534 else 65533
    uid_map = Path('/proc/self/uid_map')
    if uid_map.exists() and not any(start <= reader < start + count for start, _, count in
                                    (map(int, line.split()) for line in uid_map.read_text().splitlines())):
        pytest.skip('reader UID is outside this user namespace')
    parent = tmp_path / 'data'
    parent.mkdir(mode=0o700)
    path = parent / 'store'
    access = SharedAccess(path, [writer], [reader])

    def set_acl(target, acl):
        subprocess.run(['setfacl', '-m', acl, str(target)], check=True)

    directory_acl = f'u::rwx,u:{writer}:rwx,u:{reader}:r-x,g::---,m::rwx,o::---'
    set_acl(parent, directory_acl + ',' + ','.join('d:' + entry for entry in directory_acl.split(',')))
    access.validate(parent, parent.stat(), directory=True)
    for name in ('store', 'store-wal', 'store-shm'):
        file = parent / name
        os.close(os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o660))
        access.validate(file, file.stat())
        set_acl(file, f'u:{reader}:rw-')
        with pytest.raises(EncryptedDatabaseError, match='ACL differs'):
            access.validate(file, file.stat())
    set_acl(parent, f'd:u:{reader}:rwx')
    with pytest.raises(EncryptedDatabaseError, match='default ACL'):
        access.validate(parent, parent.stat(), directory=True)
