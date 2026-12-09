import json
import sqlite3

import pytest

from baseskiff.migrations import MigrationManager
from baseskiff.models import Connection


@pytest.fixture
def migrations(tmp_path):
    path = tmp_path / 'target.sqlite'
    sqlite3.connect(path).close()
    connection = Connection(name='target', path=str(path))
    class Service:
        def _connection(self, connection_id):
            assert connection_id == connection.id
            return connection
    manager = MigrationManager(Service())
    directory = tmp_path / 'project'
    manager.create_project(directory, 'test', 'SQLite')
    return manager, directory, connection, path


def test_write_apply_and_idempotent_ledger(migrations):
    manager, directory, connection, path = migrations
    entry = manager.write_migration(directory, 'create_items', 'CREATE TABLE items(id INTEGER PRIMARY KEY); INSERT INTO items VALUES(1);')
    assert entry['version'] == '0001'
    assert manager.list_migrations(directory)[0]['checksum_valid']
    result = manager.apply(connection.id, directory)
    assert result['state'] == 'applied'
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT * FROM items').fetchall() == [(1,)]
        assert db.execute('SELECT state,completed,total FROM baseskiff_schema_migrations').fetchall() == [('applied',2,2)]
    assert manager.apply(connection.id, directory)['files'][0]['state'] == 'skipped'


def test_checksum_drift_never_reapplies(migrations):
    manager, directory, connection, _ = migrations
    entry = manager.write_migration(directory, 'create_items', 'CREATE TABLE items(id INTEGER);')
    manager.apply(connection.id, directory)
    (directory / entry['file']).write_text('DROP TABLE items;', encoding='utf-8')
    assert not manager.list_migrations(directory)[0]['checksum_valid']
    with pytest.raises(ValueError, match='checksum'):
        manager.apply(connection.id, directory)


def test_atomic_file_rollback_and_failure_ledger(migrations):
    manager, directory, connection, path = migrations
    manager.write_migration(directory, 'bad', 'CREATE TABLE items(id INTEGER); INSERT INTO nonexistent VALUES(1);')
    result = manager.apply(connection.id, directory)
    assert result['state'] == 'failed'
    assert result['files'][0]['completed'] == 0
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE name='items'").fetchall() == []
        assert db.execute('SELECT state,completed FROM baseskiff_schema_migrations').fetchall() == [('failed',0)]
    # Failed versions require explicit repair/new project instead of an automatic retry.
    with pytest.raises(RuntimeError, match='failed'):
        manager.apply(connection.id, directory)


def test_durable_project_lock_conflict(migrations):
    manager, directory, connection, path = migrations
    manager.write_migration(directory, 'one', 'CREATE TABLE one(id INTEGER);')
    manager.apply(connection.id, directory)
    project_id = json.loads((directory / 'manifest.json').read_text())['project_id']
    with sqlite3.connect(path) as db:
        db.execute('INSERT INTO baseskiff_migration_locks(project_id, acquired_at) VALUES (?,?)', (project_id, 'stale-lock'))
    with pytest.raises(RuntimeError, match='locked'):
        manager.apply(connection.id, directory)


def test_no_overwrite_or_path_escape_and_reject_routine_body(migrations):
    manager, directory, connection, _ = migrations
    with pytest.raises(FileExistsError):
        manager.create_project(directory, 'again', 'SQLite')
    with pytest.raises(ValueError):
        manager.write_migration(directory, '../escape', 'SELECT 1;')
    with pytest.raises(ValueError, match='routine|trigger'):
        manager.write_migration(directory, 'trigger', 'CREATE TRIGGER t AFTER INSERT ON items BEGIN SELECT 1; END;')
    manifest = json.loads((directory / 'manifest.json').read_text())
    manifest['migrations'] = [{'version':'0001','file':'../secret.sql','checksum':'x','name':'bad'}]
    (directory / 'manifest.json').write_text(json.dumps(manifest))
    with pytest.raises(ValueError):
        manager.list_migrations(directory)


def test_target_ledger_checksum_drift_is_not_replayed(migrations):
    manager, directory, connection, path = migrations
    manager.write_migration(directory, 'one', 'CREATE TABLE one(id INTEGER);')
    manager.apply(connection.id, directory)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE baseskiff_schema_migrations SET checksum='tampered'")
    with pytest.raises(ValueError, match='drift'):
        manager.apply(connection.id, directory)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT COUNT(*) FROM baseskiff_migration_locks').fetchone()[0] == 0


def test_pre_cancel_does_not_create_target_ledger(migrations):
    from baseskiff.cancellation import CancellationToken, QueryCancelled
    manager, directory, connection, path = migrations
    manager.write_migration(directory, 'one', 'CREATE TABLE one(id INTEGER);')
    token = CancellationToken()
    token.cancel()
    with pytest.raises(QueryCancelled):
        manager.apply(connection.id, directory, token)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT name FROM sqlite_master').fetchall() == []


def test_literal_semicolons_and_comments_split_safely(migrations):
    manager, directory, connection, path = migrations
    manager.write_migration(directory, 'one', "-- create; ignored\nCREATE TABLE strings(value TEXT); INSERT INTO strings VALUES('a;b'); /* end; */")
    result = manager.apply(connection.id, directory)
    assert result['files'][0]['total'] == 2
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT value FROM strings').fetchone() == ('a;b',)


def test_mysql_partial_ddl_reports_committed_prefix(tmp_path, monkeypatch):
    from contextlib import contextmanager

    connection = Connection(name='mysql', kind='MySQL')
    class Service:
        def _connection(self, _):
            return connection
    manager = MigrationManager(Service())
    directory = tmp_path / 'mysql'
    manager.create_project(directory, 'mysql', 'MySQL')
    manager.write_migration(directory, 'partial', 'CREATE TABLE first(id INTEGER); CREATE TABLE broken(id INTEGER);')
    # SQLite implements the fake transport/ledger, while DDL simulates MySQL's
    # implicit commit before raising on a later statement.
    underlying = sqlite3.connect(':memory:')
    from baseskiff.adapters import SQLAdapter
    adapter = SQLAdapter(connection)
    adapter._open = lambda: underlying
    actual = SQLAdapter(Connection(name='sqlite'))
    def query(db, sql, values=()):
        if 'CREATE TABLE first' in sql:
            result = actual._query(db, sql)
            db.commit()
            return result
        if 'CREATE TABLE broken' in sql:
            raise RuntimeError('DDL denied')
        return actual._query(db, sql.replace('%s', '?'), values)
    adapter._query = query
    @contextmanager
    def route(_):
        yield adapter
    monkeypatch.setattr('baseskiff.migrations.adapter_scope', route)
    result = manager.apply(connection.id, directory)
    file = result['files'][0]
    assert file['state'] == 'failed'
    assert file['completed'] == 1
    assert file['partial']
    assert file['statements'][0]['state'] == 'committed'
    assert file['statements'][1]['state'] == 'unknown'


def test_cancel_between_statements_rolls_back_atomic_file(migrations, monkeypatch):
    from baseskiff.adapters import SQLAdapter
    from baseskiff.cancellation import CancellationToken
    manager, directory, connection, path = migrations
    manager.write_migration(directory, 'one', 'CREATE TABLE one(id INTEGER); INSERT INTO one VALUES(1);')
    token = CancellationToken()
    original = SQLAdapter._query
    def query(self, db, sql, values=(), **kwargs):
        result = original(self, db, sql, values, **kwargs)
        if sql.startswith('CREATE TABLE one'):
            token.cancel()
        return result
    monkeypatch.setattr(SQLAdapter, '_query', query)
    result = manager.apply(connection.id, directory, token)
    assert result['state'] == 'cancelled'
    assert result['files'][0]['completed'] == 0
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE name='one'").fetchall() == []
        assert db.execute('SELECT state FROM baseskiff_schema_migrations').fetchone() == ('cancelled',)
        assert db.execute('SELECT COUNT(*) FROM baseskiff_migration_locks').fetchone() == (0,)
