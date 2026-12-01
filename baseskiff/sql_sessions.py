"""Explicit SQL transactions on persistent, thread-confined driver connections.

A registry never reconnects or retries. A failed commit is deliberately reported
as unknown: an acknowledgement lost over the network cannot prove a rollback.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field, replace

from .adapters import SQLAdapter
from .cancellation import QueryCancelled
from .models import Connection
from .sql_editor import tokens


@dataclass
class _Session:
    id: str
    connection: Connection
    fingerprint: str
    adapter: SQLAdapter
    db: object
    stack: ExitStack
    state: str = 'idle'
    touched: float = field(default_factory=time.monotonic)


class SQLSessionRegistry:
    """Synchronous facade over one dedicated driver thread, with bounded sessions.

    ``connection_resolver`` must return the current, credential-hydrated Connection.
    Public status dictionaries intentionally contain no credentials or endpoints.
    Idle expiry is enforced on every registry call; callers may invoke ``expire``
    periodically when no other requests are arriving.
    """

    def __init__(self, connection_resolver, *, max_sessions=32, idle_ttl=1800):
        if max_sessions < 1 or idle_ttl <= 0:
            raise ValueError('Session capacity and idle TTL must be positive.')
        self._resolver = connection_resolver
        self._max_sessions = max_sessions
        self._idle_ttl = idle_ttl
        self._sessions = {}
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='sql-session')
        self._closed = False

    @staticmethod
    def _fingerprint(connection):
        # Includes credentials to invalidate a session after credential rotation,
        # but only the digest stays beside the private immutable snapshot.
        return hashlib.sha256(json.dumps(asdict(connection), sort_keys=True).encode()).hexdigest()

    @staticmethod
    def _status(session):
        return {'session_id': session.id, 'connection_id': session.connection.id,
                'database': session.connection.database, 'state': session.state}

    def _call(self, function, *args):
        if self._closed:
            raise RuntimeError('SQL session registry is closed.')
        return self._executor.submit(self._dispatch, function, args).result()

    def _dispatch(self, function, args):
        self._expire()
        return function(*args)

    def _dispose(self, session, state='disconnected'):
        db, session.db = session.db, None
        if db is not None:
            try:
                db.rollback()
            except BaseException:
                pass
            try:
                db.close()
            except BaseException:
                pass
        with session.adapter._active_db_lock:
            session.adapter._active_db = None
        try:
            session.stack.close()
        finally:
            session.state = state

    def _expire(self):
        now = time.monotonic()
        for session in self._sessions.values():
            if session.db is not None and now - session.touched >= self._idle_ttl:
                self._dispose(session)

    def expire(self):
        return self._call(lambda: None)

    def _get(self, session_id, *, validate=True):
        try:
            session = self._sessions[session_id]
        except KeyError:
            raise KeyError('Unknown SQL session.') from None
        if validate:
            if session.db is None:
                raise RuntimeError(f'SQL session is {session.state}; open a new session.')
            try:
                current = self._resolver(session.connection.id)
                matches = self._fingerprint(current) == session.fingerprint
            except BaseException:
                self._dispose(session)
                raise
            if not matches:
                self._dispose(session)
                raise RuntimeError('Connection configuration changed; open a new SQL session.')
        session.touched = time.monotonic()
        return session

    def open(self, connection_id):
        return self._call(self._open, connection_id)

    def _open(self, connection_id):
        if sum(session.db is not None for session in self._sessions.values()) >= self._max_sessions:
            raise RuntimeError('SQL session capacity reached; close an existing session.')
        connection = replace(self._resolver(connection_id))
        if connection.kind not in {'SQLite', 'PostgreSQL', 'MySQL', 'Oracle'}:
            raise ValueError('Manual transactions require a SQL connection.')
        stack = ExitStack()
        try:
            endpoint = None
            if connection.ssh_enabled:
                if connection.kind == 'SQLite':
                    raise ValueError('SSH tunnels are not supported for SQLite connections.')
                from .ssh import ssh_endpoint
                endpoint = stack.enter_context(ssh_endpoint(connection))
            adapter = SQLAdapter(connection, endpoint=endpoint)
            db = adapter._open()
            with adapter._active_db_lock:
                adapter._active_db = db
            session = _Session(uuid.uuid4().hex, connection, self._fingerprint(connection), adapter, db, stack)
            self._sessions[session.id] = session
            # Bound retained terminal statuses as well as live connections.
            for key in list(self._sessions):
                if len(self._sessions) <= self._max_sessions * 4:
                    break
                if self._sessions[key].db is None:
                    del self._sessions[key]
            return self._status(session)
        except BaseException:
            stack.close()
            raise

    def describe(self, session_id):
        return self._call(lambda: self._status(self._get(session_id, validate=False)))

    def begin(self, session_id):
        return self._call(self._begin, session_id)

    def _begin(self, session_id):
        session = self._get(session_id)
        if session.state != 'idle':
            raise RuntimeError('Transaction already active; commit or rollback first.')
        kind = session.connection.kind
        query = ('START TRANSACTION READ ONLY' if session.connection.read_only else 'START TRANSACTION') if kind == 'MySQL' else (
            'SET TRANSACTION READ ONLY' if session.connection.read_only else 'SET TRANSACTION READ WRITE') if kind in {'Oracle', 'PostgreSQL'} else 'BEGIN'
        self._run(session, lambda: session.adapter._query(session.db, query))
        session.state = 'active'
        return self._status(session)

    @staticmethod
    def _statement(session, query):
        if not isinstance(query, str):
            raise ValueError('Enter a single SQL statement.')
        lexed = tokens(query)
        significant = [token for token in lexed if token.kind not in {'space', 'comment'}]
        if significant and significant[-1].text == ';':
            query = query[:significant.pop().start].rstrip()
        if (not significant or any(token.text == ';' and token.kind == 'symbol' for token in significant)
                or any(token.kind == 'comment' and re.match(r'^/\*(?:!|m!)', token.text, re.I) for token in lexed)):
            raise ValueError('Enter a single SQL statement without executable comments.')
        verb = significant[0].text.upper()
        # DDL, CALL, session settings and transaction SQL may implicitly commit,
        # bypass read-only protections or make the displayed state dishonest.
        if verb not in {'SELECT', 'INSERT', 'UPDATE', 'DELETE', 'WITH', 'SHOW', 'DESCRIBE', 'DESC'}:
            raise ValueError('Use transaction controls for transaction statements; only queries and DML are allowed.')
        if session.connection.read_only:
            if verb != 'SELECT':
                raise PermissionError('Only SELECT is allowed in a read-only SQL session.')
            query = session.adapter._select_statement(query)
        elif verb == 'SELECT' and any(token.kind == 'word' and token.text.upper() == 'INTO' for token in significant):
            raise ValueError('SELECT INTO is not supported in manual transactions.')
        if session.connection.kind == 'MySQL' and ('\\' in query or any(
                token.kind == 'string' and token.text.startswith('$') or
                token.kind == 'identifier' and token.text.startswith('[') or
                token.kind == 'comment' and token.text.startswith('/*') and token.text.count('/*') > 1 or
                token.kind == 'comment' and token.text.startswith('--') and len(token.text) > 2 and ord(token.text[2]) > 32
                for token in lexed)):
            raise ValueError('Ambiguous MySQL quoting is not supported in manual transactions.')
        return query

    def _run(self, session, operation, cancel_token=None):
        callback = session.adapter.cancel
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()
            cancel_token.bind(callback)
        if session.connection.kind == 'SQLite':
            deadline = time.monotonic() + session.adapter._timeout()
            session.db.set_progress_handler(lambda: int(time.monotonic() > deadline or
                (cancel_token is not None and cancel_token.cancelled)), 5000)
        try:
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()
            result = operation()
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()
            return result
        except Exception:
            session.state = 'failed'
            if cancel_token is not None and cancel_token.cancelled:
                if session.connection.kind == 'MySQL':
                    self._dispose(session)
                raise QueryCancelled() from None
            raise
        finally:
            if session.connection.kind == 'SQLite' and session.db is not None:
                session.db.set_progress_handler(None, 0)
            if cancel_token is not None:
                cancel_token.unbind(callback)

    def execute(self, session_id, query, parameters=(), cancel_token=None):
        return self._call(self._execute, session_id, query, parameters, cancel_token)

    def _execute(self, session_id, query, parameters, cancel_token):
        session = self._get(session_id)
        if session.state != 'active':
            raise RuntimeError('Begin a transaction before executing; rollback a failed transaction first.')
        query = self._statement(session, query)
        if not isinstance(parameters, (list, tuple)):
            raise ValueError('SQL parameters must be an ordered list or tuple.')
        started = time.monotonic()
        result = self._run(session, lambda: session.adapter._query(session.db, query, parameters), cancel_token)
        result.elapsed_ms = (time.monotonic() - started) * 1000
        return result

    def commit(self, session_id, cancel_token=None):
        return self._call(self._commit, session_id, cancel_token)

    def _commit(self, session_id, cancel_token):
        session = self._get(session_id)
        if session.state != 'active':
            raise RuntimeError('Only an active transaction can commit; rollback failed transactions.')
        if cancel_token is not None:
            cancel_token.begin_commit()
        try:
            session.db.commit()
        except BaseException:
            self._dispose(session, 'unknown')
            raise
        session.state = 'idle'
        return self._status(session)

    def rollback(self, session_id):
        return self._call(self._rollback, session_id)

    def _rollback(self, session_id):
        session = self._get(session_id)
        try:
            session.db.rollback()
        except BaseException:
            self._dispose(session)
            raise
        session.state = 'idle'
        return self._status(session)

    def _savepoint(self, session_id, name, action):
        session = self._get(session_id)
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,29}', name):
            raise ValueError('Savepoint names must be simple identifiers of at most 30 characters.')
        if session.state not in ({'active', 'failed'} if action == 'ROLLBACK TO SAVEPOINT' else {'active'}):
            raise RuntimeError('Savepoint operation requires an active transaction.')
        if action == 'RELEASE SAVEPOINT' and session.connection.kind == 'Oracle':
            raise ValueError('Oracle does not support releasing savepoints.')
        self._run(session, lambda: session.adapter._query(session.db, f'{action} {name}'))
        session.state = 'active'
        return self._status(session)

    def savepoint(self, session_id, name):
        return self._call(self._savepoint, session_id, name, 'SAVEPOINT')

    def rollback_to(self, session_id, name):
        # Oracle accepts ROLLBACK TO name (without optional SAVEPOINT keyword).
        return self._call(self._savepoint, session_id, name, 'ROLLBACK TO SAVEPOINT')

    def release_savepoint(self, session_id, name):
        return self._call(self._savepoint, session_id, name, 'RELEASE SAVEPOINT')

    def close(self, session_id):
        return self._call(self._close, session_id)

    def _close(self, session_id):
        session = self._get(session_id, validate=False)
        self._dispose(session, session.state if session.state == 'unknown' else 'disconnected')
        return self._status(session)

    def close_connection(self, connection_id):
        return self._call(lambda: [self._close(session.id) for session in self._sessions.values()
                                  if session.connection.id == connection_id])

    def close_all(self):
        if self._closed:
            return
        try:
            self._call(lambda: [self._close(session.id) for session in self._sessions.values()])
        finally:
            self._closed = True
            self._executor.shutdown(wait=True)
