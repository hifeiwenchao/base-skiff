
from baseskiff.ui.sql_catalog import SqlCatalogDialog, relationships_mermaid


class CatalogService:
    def catalog_objects(self, connection_id, types=None):
        return {'engine':'SQLite', 'rows':[{'schema':'', 'name':'v', 'kind':'view'}], 'truncated':False,
                'supported_types':['table','view','trigger','index']}
    def catalog_definition(self, connection_id, kind, name, schema=''):
        return {'sql':'CREATE VIEW v AS SELECT 1', 'available':True, 'definition_type':'ddl'}
    def schema_snapshot(self, connection_id):
        return {'engine':'SQLite', 'complete':True, 'objects':[]}
    def compare_schema_snapshots(self, left, right):
        return {'changes':[], 'statements':['ALTER TABLE t ADD COLUMN x TEXT'], 'manual':[]}
    def schema_relationships(self, connection_id):
        return {'nodes':[{'id':'parents'}, {'id':'children'}], 'edges':[{'source':'children','target':'parents','name':'fk','columns':['parent_id'],'reference_columns':['id']}], 'truncated':False}
    def object_references(self, *args):
        return {'available':False, 'rows':[], 'reason':'Not supported'}


def test_catalog_load_definition_and_explicit_console_draft(qtbot):
    loaded = []
    dialog = SqlCatalogDialog(CatalogService(), 'connection', language='en', load_sql=loaded.append)
    qtbot.addWidget(dialog)
    assert dialog.objects.topLevelItemCount() == 1
    dialog.objects.setCurrentItem(dialog.objects.topLevelItem(0))
    assert dialog.definition.toPlainText() == 'CREATE VIEW v AS SELECT 1'
    assert loaded == []
    dialog.edit_button.click()
    assert dialog.draft.toPlainText() == 'CREATE VIEW v AS SELECT 1'
    assert loaded == []
    dialog.load_button.click()
    assert loaded == ['CREATE VIEW v AS SELECT 1']


def test_readonly_catalog_cannot_create_or_drop(qtbot):
    dialog = SqlCatalogDialog(CatalogService(), 'connection', read_only=True)
    qtbot.addWidget(dialog)
    dialog.objects.setCurrentItem(dialog.objects.topLevelItem(0))
    assert not dialog.new_button.isEnabled()
    assert not dialog.edit_button.isEnabled()
    assert not dialog.drop_button.isEnabled()


def test_diagram_has_actual_edges_and_escapes_labels():
    graph = CatalogService().schema_relationships('connection')
    graph['nodes'][0]['id'] = 'parents"\n%% malicious'
    graph['edges'][0]['target'] = graph['nodes'][0]['id']
    output = relationships_mermaid(graph)
    assert output.startswith('flowchart LR\n')
    assert '-->' in output
    assert '\n%% malicious' not in output
    assert 'parent_id' in output


def test_stale_background_definition_does_not_replace_current(qtbot):
    pending = []
    def submit(function, callback=None, error=None):
        pending.append((function, callback))
    dialog = SqlCatalogDialog(CatalogService(), 'connection', submit=submit)
    qtbot.addWidget(dialog)
    function, callback = pending.pop(0)
    callback(function())
    dialog.objects.setCurrentItem(dialog.objects.topLevelItem(0))
    function, callback = pending.pop(0)
    dialog.reject()
    callback(function())
    assert dialog.definition.toPlainText() == ''


def test_catalog_service_mixin_uses_hydrated_connection(tmp_path):
    import sqlite3

    from baseskiff.catalog_service import CatalogServiceMixin
    from baseskiff.models import Connection
    path = tmp_path / 'service.sqlite'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE items(id INTEGER PRIMARY KEY)')
    connection = Connection(name='test', path=str(path))
    class Service(CatalogServiceMixin):
        def _connection(self, connection_id):
            assert connection_id == connection.id
            return connection
    service = Service()
    assert service.catalog_objects(connection.id)['rows'][0]['name'] == 'items'
    snapshot = service.schema_snapshot(connection.id)
    assert service.compare_schema_snapshots(snapshot, snapshot)['changes'] == []
    assert service.schema_relationships(connection.id)['edges'] == []
    assert service.catalog_definition(connection.id, 'table', 'items')['available']
    assert not service.object_references(connection.id, 'table', 'items')['available']


def test_unavailable_definition_never_becomes_sql_draft(qtbot):
    service = CatalogService()
    service.catalog_definition = lambda *args: {'available':False, 'sql':None, 'reason':'Exact DDL unavailable'}
    dialog = SqlCatalogDialog(service, 'connection')
    qtbot.addWidget(dialog)
    dialog.objects.setCurrentItem(dialog.objects.topLevelItem(0))
    dialog.edit_button.click()
    assert dialog.draft.toPlainText() == ''
