import sqlite3
from dataclasses import replace

import pytest

from baseskiff.models import Connection
from baseskiff.sql_sessions import SQLSessionRegistry


@pytest.fixture
def sessions(tmp_path):
    path = tmp_path / 'session.sqlite'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE items (id INTEGER PRIMARY KEY, value TEXT)')
    connection = Connection(name='test', path=str(path))
    registry = SQLSessionRegistry(lambda _: connection)
    yield registry, connection, path
    registry.close_all()


def test_transaction_isolation_commit_and_rollback(sessions):
    registry, connection, path = sessions
    sid = registry.open(connection.id)['session_id']
    registry.begin(sid)
    registry.execute(sid, 'INSERT INTO items(value) VALUES (?)', ('pending',))
    assert registry.execute(sid, 'SELECT * FROM items').rows[0]['value'] == 'pending'
    with sqlite3.connect(path) as other:
        assert other.execute('SELECT COUNT(*) FROM items').fetchone()[0] == 0
    registry.commit(sid)
    assert registry.describe(sid)['state'] == 'idle'
    registry.begin(sid)
    registry.execute(sid, 'INSERT INTO items(value) VALUES (?)', ('discard',))
    registry.rollback(sid)
    with sqlite3.connect(path) as other:
        assert other.execute('SELECT value FROM items').fetchall() == [('pending',)]


def test_savepoints_and_close_rollback(sessions):
    registry, connection, path = sessions
    sid = registry.open(connection.id)['session_id']
    registry.begin(sid)
    registry.execute(sid, 'INSERT INTO items(value) VALUES (?)', ('a',))
    registry.savepoint(sid, 'first')
    registry.execute(sid, 'INSERT INTO items(value) VALUES (?)', ('b',))
    registry.rollback_to(sid, 'first')
    registry.release_savepoint(sid, 'first')
    assert len(registry.execute(sid, 'SELECT * FROM items').rows) == 1
    registry.close(sid)
    with sqlite3.connect(path) as other:
        assert other.execute('SELECT COUNT(*) FROM items').fetchone()[0] == 0


def test_changed_connection_invalidates_session(sessions):
    registry, connection, _ = sessions
    sid = registry.open(connection.id)['session_id']
    connection.database = 'different'
    with pytest.raises(RuntimeError, match='changed'):
        registry.begin(sid)
    assert registry.describe(sid)['state'] == 'disconnected'


def test_rejects_transaction_escape_and_multi_statement(sessions):
    registry, connection, _ = sessions
    sid = registry.open(connection.id)['session_id']
    registry.begin(sid)
    for sql in ('COMMIT', 'ROLLBACK', 'SELECT 1; SELECT 2', 'ATTACH DATABASE ":memory:" AS extra'):
        with pytest.raises(ValueError):
            registry.execute(sid, sql)
    assert registry.describe(sid)['state'] == 'active'


def test_capacity_and_read_only(sessions):
    _, connection, _ = sessions
    readonly = replace(connection, read_only=True)
    registry = SQLSessionRegistry(lambda _: readonly, max_sessions=1)
    sid = registry.open(connection.id)['session_id']
    try:
        with pytest.raises(RuntimeError, match='capacity'):
            registry.open(connection.id)
        registry.begin(sid)
        with pytest.raises(PermissionError):
            registry.execute(sid, 'DELETE FROM items')
        assert registry.execute(sid, 'SELECT * FROM items').rows == []
    finally:
        registry.close_all()


def test_failed_commit_is_unknown_and_never_retried(sessions, monkeypatch):
    from baseskiff.adapters import SQLAdapter
    registry, connection, path = sessions
    original = SQLAdapter._open
    commits = []

    class LostAcknowledgement:
        def __init__(self, db):
            self.db = db
        def __getattr__(self, name):
            return getattr(self.db, name)
        def commit(self):
            commits.append(1)
            self.db.commit()
            raise OSError('lost commit acknowledgement')

    monkeypatch.setattr(SQLAdapter, '_open', lambda self: LostAcknowledgement(original(self)))
    sid = registry.open(connection.id)['session_id']
    registry.begin(sid)
    registry.execute(sid, 'INSERT INTO items(value) VALUES (?)', ('committed',))
    with pytest.raises(OSError):
        registry.commit(sid)
    assert registry.describe(sid)['state'] == 'unknown'
    with pytest.raises(RuntimeError, match='unknown'):
        registry.commit(sid)
    assert commits == [1]
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT value FROM items').fetchall() == [('committed',)]


def test_failed_statement_requires_rollback_and_connection_stays_usable(sessions):
    registry, connection, _ = sessions
    sid = registry.open(connection.id)['session_id']
    registry.begin(sid)
    with pytest.raises(sqlite3.OperationalError):
        registry.execute(sid, 'SELECT * FROM nonexistent')
    assert registry.describe(sid)['state'] == 'failed'
    with pytest.raises(RuntimeError):
        registry.commit(sid)
    registry.rollback(sid)
    registry.begin(sid)
    assert registry.execute(sid, 'SELECT 42 AS answer').rows == [{'answer': 42}]


def test_pre_cancel_does_not_execute_or_poison_transaction(sessions):
    from baseskiff.cancellation import CancellationToken, QueryCancelled
    registry, connection, _ = sessions
    sid = registry.open(connection.id)['session_id']
    registry.begin(sid)
    token = CancellationToken()
    token.cancel()
    with pytest.raises(QueryCancelled):
        registry.execute(sid, 'INSERT INTO items(value) VALUES (?)', ('no',), token)
    assert registry.describe(sid)['state'] == 'active'
    assert registry.execute(sid, 'SELECT * FROM items').rows == []


def test_expiry_rolls_back_without_reconnect(sessions, monkeypatch):
    registry, connection, path = sessions
    sid = registry.open(connection.id)['session_id']
    registry.begin(sid)
    registry.execute(sid, 'INSERT INTO items(value) VALUES (?)', ('expired',))
    session = registry._sessions[sid]
    session.touched -= 1801
    registry.expire()
    assert registry.describe(sid)['state'] == 'disconnected'
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT COUNT(*) FROM items').fetchone()[0] == 0


@pytest.mark.parametrize('kind,read_only,begin_sql', [
    ('PostgreSQL', False, 'SET TRANSACTION READ WRITE'), ('PostgreSQL', True, 'SET TRANSACTION READ ONLY'),
    ('MySQL', False, 'START TRANSACTION'), ('MySQL', True, 'START TRANSACTION READ ONLY'),
    ('Oracle', False, 'SET TRANSACTION READ WRITE'), ('Oracle', True, 'SET TRANSACTION READ ONLY'),
])
def test_driver_lifecycle_stays_on_dedicated_thread(kind, read_only, begin_sql, monkeypatch):
    import threading

    from baseskiff.adapters import SQLAdapter
    from baseskiff.models import QueryResult
    calls = []
    class FakeDB:
        def commit(self):
            calls.append(('commit', threading.get_ident()))
        def rollback(self):
            calls.append(('rollback', threading.get_ident()))
        def close(self):
            calls.append(('close', threading.get_ident()))
    def open_db(self):
        calls.append(('open', threading.get_ident()))
        return FakeDB()
    def query(self, db, sql, values=()):
        calls.append((sql, threading.get_ident()))
        return QueryResult()
    monkeypatch.setattr(SQLAdapter, '_open', open_db)
    monkeypatch.setattr(SQLAdapter, '_query', query)
    connection = Connection(name='fake', kind=kind, read_only=read_only)
    registry = SQLSessionRegistry(lambda _: connection)
    try:
        sid = registry.open(connection.id)['session_id']
        registry.begin(sid)
        registry.execute(sid, 'SELECT 1')
        registry.commit(sid)
        registry.close(sid)
        assert begin_sql in [entry[0] for entry in calls]
        assert len({entry[1] for entry in calls}) == 1
        assert calls[0][1] != threading.get_ident()
        assert [entry[0] for entry in calls][-2:] == ['rollback', 'close']
    finally:
        registry.close_all()


def test_running_sqlite_cancellation_then_rollback(sessions, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from baseskiff.adapters import SQLAdapter
    from baseskiff.cancellation import CancellationToken, QueryCancelled
    registry, connection, _ = sessions
    sid = registry.open(connection.id)['session_id']
    registry.begin(sid)
    entered = Event()
    original = SQLAdapter._query
    def query(self, db, sql, values=()):
        if 'RECURSIVE' in sql:
            entered.set()
        return original(self, db, sql, values)
    monkeypatch.setattr(SQLAdapter, '_query', query)
    token = CancellationToken()
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(registry.execute, sid,
            'WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n WHERE x<100000000) SELECT sum(x) FROM n', (), token)
        assert entered.wait(2)
        token.cancel()
        with pytest.raises(QueryCancelled):
            future.result(timeout=3)
    assert registry.describe(sid)['state'] == 'failed'
    registry.rollback(sid)
    registry.begin(sid)
    assert registry.execute(sid, 'SELECT 1 AS ok').rows == [{'ok': 1}]
