import sqlite3

import pytest

from baseskiff.models import Connection
from baseskiff.service import DatabaseService


def test_favorite_persists_and_runs_bound_values(tmp_path):
    file = tmp_path / 'favorites.sqlite'
    with sqlite3.connect(file) as db:
        db.execute('CREATE TABLE items(id INTEGER PRIMARY KEY, name TEXT)')
    directory = tmp_path / 'metadata'
    service = DatabaseService(directory)
    connection = service.save_connection(Connection('Fixture', path=str(file)))
    favorite = service.sql_favorites_save(
        'Insert item', 'INSERT INTO items VALUES (:id, :name)', ['test', 'test'],
        [{'name': 'id', 'type': 'integer', 'default': '7'}, {'name': 'name', 'type': 'text'}],
    )
    service = DatabaseService(directory)
    assert service.sql_favorites_list() == [favorite]
    assert favorite['tags'] == ['test']
    payload = "O'Connor'); SELECT 'input"
    result = service.sql_favorites_run(connection.id, favorite['id'], {'name': payload})
    assert result.affected == 1
    with sqlite3.connect(file) as db:
        assert db.execute('SELECT id, name FROM items').fetchall() == [(7, payload)]
    history = service.sql_favorites_history(favorite['id'])
    assert len(history) == 1 and history[0]['success']
    assert payload not in repr(history)
    service.sql_favorites_delete(favorite['id'])
    assert service.sql_favorites_list() == []


def test_favorite_skips_literals_comments_and_reuses_parameter(tmp_path):
    service = DatabaseService(tmp_path)
    connection = service.list_connections()[0]
    favorite = service.sql_favorites_save(
        'Echo', "SELECT ':ignored' AS literal, :value + :value AS result /* :hidden */",
        [], [{'name': 'value', 'type': 'integer'}],
    )
    result = service.sql_favorites_run(connection.id, favorite['id'], {'value': '5'})
    assert result.rows == [{'literal': ':ignored', 'result': 10}]
    with pytest.raises(ValueError, match='Missing'):
        service.sql_favorites_run(connection.id, favorite['id'], {})
    read_only = service.save_connection(Connection('Read only', path=connection.path, read_only=True))
    write = service.sql_favorites_save('Write', 'DELETE FROM customers', [], [])
    with pytest.raises(PermissionError):
        service.sql_favorites_run(read_only.id, write['id'], {})


def test_qt_palette_searches_favorites_and_respects_redis_scope(qtbot, tmp_path):
    from PySide6.QtWidgets import QTabBar, QWidget

    from baseskiff.models import RedisKeyPage, TableInfo
    from baseskiff.ui.command_palette import CommandPalette

    calls = []

    class FixtureWindow(QWidget):
        def __init__(self):
            super().__init__()
            self.service = DatabaseService(tmp_path)
            sqlite = self.service.list_connections()[0]
            redis = Connection('Redis fixture', kind='Redis', database='0')
            self.connections = [sqlite, redis]
            self.current_connection = sqlite
            self.table_tabs = QTabBar(self)
            self._console_workspaces = {}
            self._connection_tables = {sqlite.id: [TableInfo('sales', kind='view')]}
            self.service.search_redis_keys = lambda cid, text, mode, *, database: (
                calls.append((cid, text, mode, database)) or RedisKeyPage([TableInfo('order:one')])
            )
            self.service.sql_favorites_save('Order query', 'SELECT 1', ['reporting'], [])

        @staticmethod
        def t(_zh, en):
            return en

        def activate_connection(self, connection, initial_table=''):
            calls.append((connection.id, connection.database, initial_table))

        @staticmethod
        def submit(function, done, _failed):
            done(function())

    window = FixtureWindow()
    qtbot.addWidget(window)
    palette = CommandPalette(window)
    qtbot.addWidget(palette)
    palette.search.setText('reporting')
    assert palette.results.count() == 1
    assert 'Order query' in palette.results.item(0).text()
    palette.search.setText('sales')
    assert palette.results.count() == 1
    assert 'view' in palette.results.item(0).text()
    palette.search.setText('order:')
    palette.scope.setCurrentIndex(2)
    palette.database.setValue(3)
    palette.search_database()
    assert calls == [(window.connections[1].id, 'order:', 'prefix', '3')]
    assert palette.results.count() == 1
    palette.open_selected()
    assert calls[-1] == (window.connections[1].id, '3', 'order:one')
