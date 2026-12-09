import sqlite3

import pytest

from baseskiff.explore_tools import ExploreToolsServiceMixin
from baseskiff.models import Connection


class Explorer(ExploreToolsServiceMixin):
    def __init__(self, paths):
        self.connections = {key: Connection(key, path=str(path)) for key, path in paths.items()}

    def _connection(self, connection_id):
        return self.connections[connection_id]


@pytest.fixture
def explorer(tmp_path):
    paths = {side: tmp_path / (side + '.sqlite') for side in ('left', 'right')}
    for side, path in paths.items():
        with sqlite3.connect(path) as db:
            db.executescript("""
                CREATE TABLE records (scope TEXT, id INTEGER, secret TEXT, payload BLOB,
                                      PRIMARY KEY (scope, id));
                CREATE VIEW summary AS SELECT secret AS projected_secret FROM records;
                CREATE TABLE unkeyed (id INTEGER);
            """)
            db.executemany('INSERT INTO records VALUES (?,?,?,?)', [
                ('scope', 1, 'one' if side == 'left' else 'updated', b'\x01'),
                ('scope', 2 if side == 'left' else 3, 'different', None),
                ('other', 1, 'excluded', None),
            ])
    return Explorer(paths)


def test_diff_uses_composite_primary_key_and_bound_filters(explorer):
    result = explorer.table_data_diff('left', 'records', 'right', 'records', filters={'scope': 'scope'})
    assert result['summary'] == {'left_only': 1, 'right_only': 1, 'changed': 1, 'equal': 0}
    changed = next(row for row in result['rows'] if row['kind'] == 'changed')
    assert changed['key'] == {'scope': 'scope', 'id': 1}
    assert changed['columns'] == ['secret']
    assert changed['left']['payload'] == b'\x01'
    assert explorer.table_data_diff('left', 'records', 'right', 'records',
                                    filters={'scope': "x' OR 1=1 --"})['rows'] == []


def test_diff_rejects_partial_scans_and_unkeyed_tables(explorer):
    with pytest.raises(ValueError, match='row limit'):
        explorer.table_data_diff('left', 'records', 'right', 'records', limit=2)
    with pytest.raises(ValueError, match='primary key'):
        explorer.table_data_diff('left', 'unkeyed', 'right', 'unkeyed')


def test_search_finds_columns_types_and_view_definitions(explorer):
    assert any(item['column'] == 'projected_secret' for item in
               explorer.metadata_search('left', 'PROJECTED_SECRET', fields=['column'])['rows'])
    assert any(item['name'] == 'records' and item['column'] == 'payload' for item in
               explorer.metadata_search('left', 'blob', fields=['type'])['rows'])
    result = explorer.metadata_search('left', 'FROM records', fields=['definition'])
    assert [(item['name'], item['kind']) for item in result['rows']] == [('summary', 'view')]
    assert explorer.metadata_search('left', 'secret', limit=1)['truncated']


def test_related_rows_dialog_reads_declared_target_with_real_sqlite(qtbot, tmp_path):
    from baseskiff.service import DatabaseService
    from baseskiff.ui.explore_tools import RelatedRowsDialog

    path = tmp_path / 'relationships.sqlite'
    with sqlite3.connect(path) as db:
        db.executescript("""
          CREATE TABLE parent(id INTEGER PRIMARY KEY, name TEXT);
          CREATE TABLE child(id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES parent(id));
          INSERT INTO parent VALUES (1,'chosen'), (2,'other');
          INSERT INTO child VALUES (1,1);
        """)
    service = DatabaseService(tmp_path / 'metadata')
    connection = service.save_connection(Connection('test', path=str(path)))
    dialog = RelatedRowsDialog(service, connection.id, 'child', {'id': 1, 'parent_id': 1}, language='en')
    qtbot.addWidget(dialog)
    assert dialog.links.count() == 1
    dialog.open_button.click()
    assert dialog.results.rowCount() == 1
    assert dialog.results.item(0, 1).text() == 'chosen'
    assert dialog.results.horizontalHeaderItem(1).text() == 'name'
