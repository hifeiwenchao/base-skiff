from baseskiff.models import Connection, QueryResult
from baseskiff.ui.sql_tools import SqlToolsDialog


class Service:
    def __init__(self):
        self.calls = []
    def sql_diagnose(self, query, engine):
        return {'valid':True,'errors':[]}
    def sql_format(self, query, engine):
        return query.upper()
    def sql_run_script(self, connection_id, script, parameters=None, session_id=None, cancel_token=None):
        self.calls.append((script, parameters))
        return {'script_id':'one', 'state':'completed', 'completed':1, 'cached_results':1,
                'results':[QueryResult(columns=['x'],rows=[{'x':1}],total=1)], 'failed':None}
    def sql_result_page(self, *args):
        return QueryResult(columns=['x'],rows=[{'x':1}],total=1)
    def sql_release_result(self, script_id):
        self.calls.append(('release', script_id))


def test_tools_bound_parameters_and_cached_release(qtbot):
    service = Service()
    connection = Connection(name='test')
    dialog = SqlToolsDialog(service, connection, language='en')
    qtbot.addWidget(dialog)
    dialog.editor.setPlainText('SELECT ? AS x')
    dialog.parameters.setPlainText('[[1]]')
    assert service.calls == []
    dialog.run_button.click()
    assert service.calls[0] == ('SELECT ? AS x', [[1]])
    assert dialog.results.count() == 1
    dialog.reject()
    assert ('release','one') in service.calls


def test_readonly_disables_migration_apply_and_format_does_not_execute(qtbot):
    service = Service()
    dialog = SqlToolsDialog(service, Connection(name='readonly',read_only=True), language='en')
    qtbot.addWidget(dialog)
    assert not dialog.apply_button.isEnabled()
    dialog.editor.setPlainText('select 1')
    dialog.format_button.click()
    assert dialog.editor.toPlainText() == 'SELECT 1'
    assert service.calls == []


def test_bad_parameters_never_execute(qtbot):
    service = Service()
    dialog = SqlToolsDialog(service, Connection(name='test'), language='en')
    qtbot.addWidget(dialog)
    dialog.editor.setPlainText('SELECT ?')
    dialog.parameters.setPlainText('not json')
    dialog.run_button.click()
    assert service.calls == []
    assert dialog.status.text()


def test_result_next_page_uses_cache_and_never_executes_script_again(qtbot):
    service = Service()
    def run(*args, **kwargs):
        service.calls.append(('execute',kwargs.get('parameters')))
        return {'script_id':'one','state':'completed','completed':1,'cached_results':1,
                'results':[QueryResult(columns=['x'],rows=[{'x':i} for i in range(150)],total=150)]}
    def page(script_id, index, offset=0, limit=100):
        service.calls.append(('page',offset))
        return QueryResult(columns=['x'],rows=[{'x':i} for i in range(offset,150)],total=150)
    service.sql_run_script = run
    service.sql_result_page = page
    dialog = SqlToolsDialog(service,Connection(name='test'),language='en')
    qtbot.addWidget(dialog)
    dialog.editor.setPlainText('SELECT 1')
    dialog.run_button.click()
    dialog._pages[0]['following'].click()
    assert service.calls == [('execute',None),('page',100)]
    assert dialog._pages[0]['table'].item(0,0).text() == '100'


def test_changed_migration_file_is_rejected_without_execution(qtbot, tmp_path, monkeypatch):
    import sqlite3
    from threading import RLock

    from baseskiff.sql_tools_service import SQLToolsServiceMixin
    path = tmp_path/'target.sqlite'
    sqlite3.connect(path).close()
    connection = Connection(name='target',path=str(path))
    class ActualService(SQLToolsServiceMixin):
        _lock = RLock()
        def _connection(self, _):
            return connection
    service = ActualService()
    directory = tmp_path/'migration'
    service.migration_create_project(directory,'project','SQLite')
    entry = service.migration_write(directory,'one','CREATE TABLE one(id INTEGER)')
    (directory/entry['file']).write_text('CREATE TABLE changed(id INTEGER)',encoding='utf-8')
    dialog = SqlToolsDialog(service,connection,language='en')
    qtbot.addWidget(dialog)
    dialog.directory.setText(str(directory))
    monkeypatch.setattr(dialog,'_confirm',lambda _:True)
    dialog.apply_button.click()
    assert 'checksum' in dialog.status.text()
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT name FROM sqlite_master').fetchall() == []
