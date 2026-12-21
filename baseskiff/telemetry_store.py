"""BaseSkiff-only consent and bounded crash backlog, isolated from database content."""
from __future__ import annotations

import sqlite3
import stat
import time
import uuid
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from .telemetry_payload import MAX_CRASH_BYTES, NATIVE_FAULTS, valid_id

CRASH_TTL = 7 * 86400
MAX_CRASHES = 20


@dataclass(frozen=True)
class Consent:
    installation_id: str = ''
    # Rotate the grant on each opt-in. Old work stays revoked even after re-enabling.
    startup: str = ''
    crashes: str = ''


class TelemetryStore:
    def __init__(self, data_dir):
        self.path = Path(data_dir) / 'telemetry.sqlite'

    @contextmanager
    def _open(self, *, write=False):
        with closing(sqlite3.connect(self.path, timeout=0.5)) as db, db:
            if write:
                db.execute('PRAGMA secure_delete=ON')
                db.execute('BEGIN IMMEDIATE')
            yield db

    @staticmethod
    def _read(db):
        row = db.execute('SELECT installation_id, startup, crashes FROM consent WHERE id=1').fetchone()
        if row is None or not valid_id(row[0]):
            return Consent()
        return Consent(row[0], *(grant if valid_id(grant) else '' for grant in row[1:]))

    def consent(self):
        if not self.path.exists():
            return Consent()
        with self._open() as db:
            return self._read(db)

    def configure(self, startup, crashes):
        if type(startup) is not bool or type(crashes) is not bool:
            raise ValueError('Reporting preferences must be booleans.')
        if not (startup or crashes or self.path.exists()):
            return Consent()
        with self._open(write=True) as db:
            self.path.chmod(0o600)
            db.execute('''CREATE TABLE IF NOT EXISTS consent (
                id INTEGER PRIMARY KEY CHECK(id=1), installation_id TEXT NOT NULL,
                startup TEXT NOT NULL, crashes TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS crashes (
                event_id TEXT PRIMARY KEY, occurred INTEGER NOT NULL, body BLOB NOT NULL,
                retry_at REAL NOT NULL DEFAULT 0)''')
            db.execute('''CREATE TABLE IF NOT EXISTS cooldowns (
                grant_id TEXT PRIMARY KEY, until REAL NOT NULL)''')
            old = self._read(db)
            state = Consent(
                old.installation_id or (str(uuid.uuid4()) if startup or crashes else ''),
                (old.startup or str(uuid.uuid4())) if startup else '',
                (old.crashes or str(uuid.uuid4())) if crashes else '',
            )
            db.execute('INSERT OR REPLACE INTO consent VALUES(1, ?, ?, ?)',
                       (state.installation_id, state.startup, state.crashes))
            db.execute('DELETE FROM cooldowns WHERE grant_id NOT IN (?, ?)', (state.startup, state.crashes))
            if not crashes or state.crashes != old.crashes:
                db.execute('DELETE FROM crashes')
        if old.crashes and not state.crashes:
            directory = self._marker_dir(old.crashes)
            with suppress(OSError):
                for marker, *_ in self.native_markers(old.crashes):
                    marker.unlink(missing_ok=True)
                directory.rmdir()
        return state

    def _marker_dir(self, grant):
        return self.path.parent / f'telemetry-{grant}'

    def marker_prefix(self, grant, version):
        # The native handler can create a file only in an existing consent directory.
        # Revoking consent removes that directory, even for other running processes.
        with self._open(write=True) as db:
            if not grant or self._read(db).crashes != grant:
                return None
            directory = self._marker_dir(grant)
            directory.mkdir(mode=0o700, exist_ok=True)
            if directory.is_symlink():
                return None
            return str(directory.absolute() / f'{uuid.uuid4()}_{version}')

    def native_markers(self, grant):
        directory = self._marker_dir(grant)
        if not directory.is_dir() or directory.is_symlink():
            return
        for path in directory.iterdir():
            event_id, _, version = path.stem.partition('_')
            if not valid_id(event_id) or path.suffix not in NATIVE_FAULTS:
                continue
            with suppress(OSError):
                info = path.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_size == 0:
                    yield path, event_id, version, int(info.st_mtime)

    def save(self, grant, event_id, occurred, body):
        with self._open(write=True) as db:
            if not grant or self._read(db).crashes != grant:
                return False
            db.execute('INSERT OR IGNORE INTO crashes(event_id,occurred,body) VALUES(?,?,?)',
                       (event_id, occurred, body))
            db.execute('DELETE FROM crashes WHERE occurred < ?', (int(time.time()) - CRASH_TTL,))
            db.execute('''DELETE FROM crashes WHERE rowid NOT IN (
                SELECT rowid FROM crashes ORDER BY occurred DESC, rowid DESC LIMIT ?)''', (MAX_CRASHES,))
            return True

    def pending(self, grant):
        with self._open(write=True) as db:
            if not grant or self._read(db).crashes != grant:
                return []
            now = int(time.time())
            db.execute('''DELETE FROM crashes WHERE occurred < ? OR occurred > ?
                OR typeof(occurred) != 'integer' OR typeof(retry_at) != 'real'
                OR typeof(body) != 'blob' OR length(body) > ?''', (now - CRASH_TTL, now + 300, MAX_CRASH_BYTES))
            return db.execute('''SELECT event_id, occurred, body, retry_at FROM crashes
                WHERE retry_at <= occurred + ? ORDER BY retry_at, occurred, rowid LIMIT 5''',
                              (CRASH_TTL,)).fetchall()

    def claim(self, grant, event_id, *, startup):
        """Return None if revoked, a future deadline to wait for, or zero to send."""
        with self._open(write=not startup) as db:
            state = self._read(db)
            if not grant or grant != (state.startup if startup else state.crashes):
                return None
            row = db.execute('SELECT until FROM cooldowns WHERE grant_id=?', (grant,)).fetchone()
            allowed = row[0] if row else 0
            now = time.time()
            if startup:
                return allowed if allowed > now else 0
            row = db.execute('SELECT retry_at FROM crashes WHERE event_id=?', (event_id,)).fetchone()
            if row is None:
                return None
            due = max(allowed, row[0])
            if due > now:
                return due
            # A dead sender cannot prevent a later launch from recovering the same event.
            db.execute('UPDATE crashes SET retry_at=? WHERE event_id=?', (now + 30, event_id))
            return 0

    def defer(self, grant, event_id, due, *, throttled=False):
        with self._open(write=True) as db:
            state = self._read(db)
            if grant not in (state.startup, state.crashes):
                return False
            if throttled:
                db.execute('''INSERT INTO cooldowns VALUES(?, ?) ON CONFLICT(grant_id)
                    DO UPDATE SET until=max(until, excluded.until)''', (grant, due))
            if grant == state.crashes:
                db.execute('UPDATE crashes SET retry_at=? WHERE event_id=?', (due, event_id))
            return True

    def finish(self, event_id):
        with self._open(write=True) as db:
            db.execute('DELETE FROM crashes WHERE event_id=?', (event_id,))
