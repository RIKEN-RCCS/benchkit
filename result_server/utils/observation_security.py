"""Open an existing standalone SQLCipher observation guard store."""

from contextlib import contextmanager
import json
import time

from .cx_security_state import EncryptedSecurityState
from .encrypted_sqlite import EncryptedDatabaseError, EncryptedSQLite, _driver


def _reported_journal_mode(connection):
    try:
        row = connection.execute("PRAGMA main.journal_mode").fetchone()
    except _driver().Error:
        return "unknown"
    mode = row[0] if row else None
    return mode if mode in ("delete", "truncate", "persist", "memory", "wal", "off") else "unknown"


class ObservationGuardStorage:
    def __init__(self, database, key):
        self.storage = EncryptedSQLite(database, key)

    @contextmanager
    def _connect(self, *, readonly=False):
        with self.storage.connect(readonly=readonly) as connection:
            columns = [(row[1], row[2], row[3], row[5])
                       for row in connection.execute("PRAGMA table_info(cx_values)")]
            if (connection.execute("PRAGMA user_version").fetchone()[0] != 1
                    or columns != [("namespace", "TEXT", 1, 1), ("key", "TEXT", 1, 2),
                                   ("value", "TEXT", 1, 0), ("expires", "REAL", 1, 0)]):
                raise EncryptedDatabaseError("Invalid observation security store")
            yield connection

    @contextmanager
    def transaction(self):
        with self._connect() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM cx_values WHERE rowid IN (SELECT rowid FROM cx_values WHERE expires <= ? LIMIT 256)",
                (time.time(),),
            )
            yield connection

    def value_get(self, namespace, key):
        with self._connect(readonly=True) as connection:
            row = connection.execute(
                "SELECT value FROM cx_values WHERE namespace=? AND key=? AND expires>?",
                (namespace, key, time.time()),
            ).fetchone()
        try:
            return json.loads(row[0]) if row else None
        except (TypeError, ValueError):
            raise EncryptedDatabaseError("Invalid observation security state value") from None

    def value_delete(self, namespace, key):
        with self.transaction() as connection:
            return connection.execute("DELETE FROM cx_values WHERE namespace=? AND key=?",
                                      (namespace, key)).rowcount > 0


def open_observation_security(database, key):
    storage = ObservationGuardStorage(database, key)
    with storage._connect(readonly=True) as connection:
        connection.execute("SELECT 1").fetchone()
        mode = _reported_journal_mode(connection)
    return EncryptedSecurityState(storage), mode
