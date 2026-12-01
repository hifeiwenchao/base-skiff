import sqlite3

import pytest

from baseskiff.models import Connection
from baseskiff.sql_catalog import CatalogTools


@pytest.fixture
def catalog(tmp_path):
    path = tmp_path / 'catalog.sqlite'
    with sqlite3.connect(path) as db:
        db.executescript('''CREATE TABLE parents(id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE children(id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES parents(id));
        CREATE VIEW parent_names AS SELECT name FROM parents;
        CREATE TRIGGER child_insert AFTER INSERT ON children BEGIN SELECT 1; END;''')
    connection = Connection(name='catalog', path=str(path))
    return CatalogTools(lambda _: connection), connection, path


def test_list_definition_and_actual_relationships(catalog):
    tools, connection, _ = catalog
    rows = tools.list_objects(connection.id)['rows']
    assert {(row['name'], row['kind']) for row in rows} == {
        ('parents', 'table'), ('children', 'table'), ('parent_names', 'view'), ('child_insert', 'trigger')}
    assert 'SELECT name FROM parents' in tools.definition(connection.id, 'view', 'parent_names')['sql']
    graph = tools.relationships(connection.id)
    assert len(graph['edges']) == 1
    assert graph['edges'][0]['columns'] == ['parent_id']
    assert graph['edges'][0]['reference_columns'] == ['id']
    assert graph['edges'][0]['target'] == 'parents'


def test_snapshot_diff_is_deterministic_and_never_drops(catalog):
    tools, connection, path = catalog
    before = tools.snapshot(connection.id)
    with sqlite3.connect(path) as db:
        db.execute('ALTER TABLE parents ADD COLUMN nickname TEXT')
        db.execute('DROP VIEW parent_names')
    after = tools.snapshot(connection.id)
    diff = tools.compare(before, after)
    assert diff == tools.compare(before, after)
    assert any(change['kind'] == 'column_added' for change in diff['changes'])
    assert any(change['kind'] == 'object_removed' for change in diff['changes'])
    assert any('ADD COLUMN "nickname" TEXT' in sql for sql in diff['statements'])
    assert not any('DROP ' in sql for sql in diff['statements'])
    assert diff['manual']


def test_definition_literal_identity_and_invalid_kind(catalog):
    tools, connection, _ = catalog
    with pytest.raises(LookupError):
        tools.definition(connection.id, 'view', "parent_names' OR 1=1 --")
    with pytest.raises(ValueError):
        tools.definition(connection.id, 'procedure', 'anything')
    with pytest.raises(ValueError):
        tools.compare({'engine': 'SQLite'}, {'engine': 'MySQL'})


def test_bound_truncation_is_explicit(catalog):
    tools, connection, _ = catalog
    tools.max_objects = 2
    listing = tools.list_objects(connection.id)
    assert len(listing['rows']) == 2
    assert listing['truncated']
    assert not tools.snapshot(connection.id)['complete']


@pytest.mark.parametrize('engine', ['PostgreSQL', 'MySQL', 'Oracle'])
def test_catalog_identity_uses_parameters_or_quoted_identifiers(engine, monkeypatch):
    from contextlib import contextmanager

    from baseskiff.adapters import SQLAdapter
    from baseskiff.models import QueryResult
    calls = []
    @contextmanager
    def session(self):
        assert self.connection.read_only
        yield object()
    def query(self, db, sql, values=(), limit=1000):
        calls.append((sql, values))
        return QueryResult(rows=[{'Create View' if engine == 'MySQL' else 'SQL': 'SELECT 1'}])
    monkeypatch.setattr(SQLAdapter, 'session', session)
    monkeypatch.setattr(SQLAdapter, '_query', query)
    connection = Connection(name='test', kind=engine, database='app')
    tools = CatalogTools(lambda _: connection)
    name = "strange'`; DROP TABLE data; --"
    definition = tools.definition(connection.id, 'view', name, 'app')
    assert definition['sql'] == 'SELECT 1'
    sql, values = calls[0]
    if engine == 'MySQL':
        assert '`' + name.replace('`', '``') + '`' in sql
    else:
        assert name in values
        assert name not in sql
    assert not connection.read_only


def test_compare_incomplete_snapshots_is_rejected():
    with pytest.raises(ValueError, match='Incomplete'):
        CatalogTools.compare({'engine':'SQLite', 'complete':False, 'objects':[]},
                             {'engine':'SQLite', 'complete':True, 'objects':[]})


def test_references_sqlite_does_not_invent_text_matches(catalog):
    tools, connection, _ = catalog
    result = tools.references(connection.id, 'table', 'parents')
    assert result['rows'] == []
    assert not result['available']
