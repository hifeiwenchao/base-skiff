"""BaseSkiff installation, local crash consent and bounded diagnostic backlog."""
from __future__ import annotations

import sqlite3
import stat
import time
import uuid
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path

from . import telemetry_payload as payload

CRASH_TTL = 7 * 86400
DECLINE_COOLDOWN = 30 * 86400
MAX_CRASHES = 20
REPLAY_LIMIT = 5


@dataclass(frozen=True)
class Consent:
    installation_id: str
    # Local namespace for native markers and rate limits, independent of permission to send.
    crash_key: str
    allowed: bool = False
    declined_at: int | None = None

    def can_ask(self):
        return not self.allowed and (
            self.declined_at is None or time.time() >= self.declined_at + DECLINE_COOLDOWN)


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
        row = db.execute('''SELECT installation_id, crash_key, allowed, declined_at
                            FROM consent WHERE app_id=?''', (payload.APP_ID,)).fetchone()
        if not row or not payload.valid_id(row[0]) or not payload.valid_id(row[1]):
            return None
        declined_at = row[3] if type(row[3]) is int else None
        return Consent(row[0], row[1], row[2] == 1 and row[3] is None, declined_at)

    def _initialize(self, db):
        columns = {row[1] for row in db.execute('PRAGMA table_info(consent)')}
        if 'app_id' in columns:
            state = self._read(db)
            if state:
                return state

        self.path.chmod(0o600)
        db.execute('''CREATE TABLE IF NOT EXISTS crashes (
            event_id TEXT PRIMARY KEY, occurred INTEGER NOT NULL, body BLOB NOT NULL,
            retry_at REAL NOT NULL DEFAULT 0)''')
        db.execute('''CREATE TABLE IF NOT EXISTS cooldowns (
            grant_id TEXT PRIMARY KEY, until REAL NOT NULL)''')
        legacy = None
        if 'startup' in columns:
            legacy = db.execute('SELECT installation_id, startup, crashes FROM consent WHERE id=1').fetchone()
            db.execute('DROP TABLE consent')
        db.execute('''CREATE TABLE IF NOT EXISTS consent (
            app_id TEXT PRIMARY KEY, installation_id TEXT NOT NULL, crash_key TEXT NOT NULL,
            allowed INTEGER NOT NULL, declined_at INTEGER)''')
        if legacy and payload.valid_id(legacy[0]):
            # The old crash grant also names the directory containing unimported native faults.
            installation, startup, grant = legacy
            allowed = payload.valid_id(grant)
            state = Consent(installation, grant if allowed else str(uuid.uuid4()), allowed)
            if payload.valid_id(startup):
                db.execute('UPDATE cooldowns SET grant_id=? WHERE grant_id=?', (installation, startup))
        else:
            state = Consent(str(uuid.uuid4()), str(uuid.uuid4()))
            db.execute('DELETE FROM crashes')
            db.execute('DELETE FROM cooldowns')
        db.execute('INSERT OR REPLACE INTO consent VALUES(?, ?, ?, ?, NULL)',
                   (payload.APP_ID, state.installation_id, state.crash_key, state.allowed))
        return state

    def consent(self):
        # Serialize first use (including exceptions before the desktop has opened) across processes.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._open(write=True) as db:
            return self._initialize(db)

    def configure(self, crashes):
        if type(crashes) is not bool:
            raise ValueError('Crash consent must be a boolean.')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._open(write=True) as db:
            old = self._initialize(db)
            state = replace(old, allowed=crashes, declined_at=None if crashes else int(time.time()))
            if not crashes:
                db.execute('DELETE FROM crashes')
                try:
                    for path, *_ in self.native_markers(state.crash_key):
                        path.unlink(missing_ok=True)
                except OSError:
                    # A locked marker must never undo a refusal or reappear after a later opt-in.
                    state = replace(state, crash_key=str(uuid.uuid4()))
                    db.execute('UPDATE cooldowns SET grant_id=? WHERE grant_id=?',
                               (state.crash_key, old.crash_key))
            db.execute('UPDATE consent SET crash_key=?, allowed=?, declined_at=? WHERE app_id=?',
                       (state.crash_key, state.allowed, state.declined_at, payload.APP_ID))
        return state, old.allowed

    def _marker_dir(self, key):
        return self.path.parent / f'telemetry-{key}'

    def marker_prefix(self, key, version):
        directory = self._marker_dir(key)
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink():
            return None
        return str(directory.absolute() / f'{uuid.uuid4()}_{version}')

    def native_markers(self, key):
        directory = self._marker_dir(key)
        if not directory.is_dir() or directory.is_symlink():
            return
        for path in directory.iterdir():
            event_id, _, version = path.stem.partition('_')
            if not payload.valid_id(event_id) or path.suffix not in payload.NATIVE_FAULTS:
                continue
            with suppress(OSError):
                info = path.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_size == 0:
                    yield path, event_id, version, int(info.st_mtime)

    @staticmethod
    def _insert(db, event_id, occurred, body):
        db.execute('INSERT OR IGNORE INTO crashes(event_id,occurred,body) VALUES(?,?,?)',
                   (event_id, occurred, body))

    @staticmethod
    def _prune(db, now):
        db.execute('''DELETE FROM crashes WHERE occurred < ? OR occurred > ?
            OR typeof(occurred) != 'integer' OR typeof(retry_at) != 'real'
            OR typeof(body) != 'blob' OR length(body) > ?''', (now - CRASH_TTL, now + 300, payload.MAX_CRASH_BYTES))
        db.execute('''DELETE FROM crashes WHERE rowid NOT IN (
            SELECT rowid FROM crashes ORDER BY occurred DESC, rowid DESC LIMIT ?)''', (MAX_CRASHES,))

    def save(self, state, event_id, occurred, body):
        with self._open(write=True) as db:
            if self._read(db) != state:
                return False
            self._insert(db, event_id, occurred, body)
            self._prune(db, int(time.time()))
            return True

    def pending(self, state):
        """Only validated, retryable events can trigger a prompt or consume a replay slot."""
        with self._open(write=True) as db:
            if self._read(db) != state:
                return []
            now = int(time.time())
            markers = list(self.native_markers(state.crash_key))
            for path, event_id, version, occurred in markers:
                if payload.VERSION.fullmatch(version) and now - CRASH_TTL <= occurred <= now + 300:
                    level, kind, message = payload.NATIVE_FAULTS[path.suffix]
                    body = payload.encode(state.installation_id, event_id, occurred, version,
                                          os='macos', level=level, exception={'type': kind, 'message': message})
                    self._insert(db, event_id, occurred, body)
            self._prune(db, now)
            rows = db.execute('''SELECT event_id, occurred, body, retry_at FROM crashes
                                 ORDER BY retry_at, occurred, rowid''').fetchall()
            pending = []
            for event_id, occurred, body, due in rows:
                if not payload.valid_crash(body, state.installation_id, event_id, occurred):
                    db.execute('DELETE FROM crashes WHERE event_id=?', (event_id,))
                elif due <= occurred + CRASH_TTL:
                    pending.append((event_id, occurred, body, due))
        # Delete only after commit. A failed import must leave the empty marker recoverable.
        for path, *_ in markers:
            with suppress(OSError):
                path.unlink(missing_ok=True)
        return pending[:REPLAY_LIMIT]

    def claim(self, key, event_id, *, startup):
        """Return None if revoked, a future deadline to wait for, or zero to send."""
        with self._open(write=not startup) as db:
            state = self._read(db)
            if not state or key != (state.installation_id if startup else state.crash_key):
                return None
            if not startup and not state.allowed:
                return None
            row = db.execute('SELECT until FROM cooldowns WHERE grant_id=?', (key,)).fetchone()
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

    def defer(self, key, event_id, due, *, throttled=False):
        with self._open(write=True) as db:
            state = self._read(db)
            if not state or key not in (state.installation_id, state.crash_key):
                return False
            if key == state.crash_key:
                if not state.allowed:
                    return False
                updated = db.execute('UPDATE crashes SET retry_at=? WHERE event_id=?', (due, event_id))
                if not updated.rowcount:
                    return False
            if throttled:
                db.execute('''INSERT INTO cooldowns VALUES(?, ?) ON CONFLICT(grant_id)
                    DO UPDATE SET until=max(until, excluded.until)''', (key, due))
            return True

    def finish(self, event_id):
        with self._open(write=True) as db:
            db.execute('DELETE FROM crashes WHERE event_id=?', (event_id,))
