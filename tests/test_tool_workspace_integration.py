from contextlib import contextmanager

import pytest
from PySide6.QtCore import QThreadPool

from baseskiff.models import Connection
from baseskiff.service import DatabaseService
from baseskiff.ui.window import MainWindow


class ModuleClient:
    def __init__(self):
        self.calls = []
        self.failure = False
    def set_response_callback(self, *args):
        pass
    def execute_command(self, *args):
        self.calls.append(args)
        if args[:2] == ('COMMAND', 'INFO'):
            return [[b'available']]
        if self.failure:
            raise RuntimeError('NOPERM data-secret')
        return b'OK'


@pytest.fixture
def module_service(tmp_path, monkeypatch):
    from baseskiff.adapters import RedisAdapter
    client = ModuleClient()
    @contextmanager
    def session(adapter):
        yield client
    monkeypatch.setattr(RedisAdapter, 'session', session)
    service = DatabaseService(tmp_path)
    connection = service.save_connection(Connection('module', kind='Redis', password='data-secret'))
    return service, connection, client


def test_module_service_scope_raw_values_readonly_and_failed_history(module_service):
    service, connection, client = module_service
    capabilities = service.redis_module_capabilities(connection.id, database=6)
    assert capabilities['database'] == 6 and capabilities['modules']['json']['available']
    result = service.redis_module_execute(connection.id, 'bloom', 'add', key=b'\xff', options={'items': [b'\x00']}, database=6)
    assert result['success'] and result['raw'] == b'OK' and result['database'] == 6
    client.failure = True
    result = service.redis_module_execute(connection.id, 'json', 'get', key='value', database=6)
    assert not result['success'] and result['error'] == 'NOPERM [redacted]'
    history = service.list_history()
    assert len(history) == 2 and history[0].database == '6'
    assert not history[0].success and history[1].success
    assert 'data-secret' not in str(history)
    connection.read_only = True
    service.save_connection(connection)
    count = len(client.calls)
    with pytest.raises(PermissionError):
        service.redis_module_execute(connection.id, 'json', 'set', key='value', options={'value': '{}'})
    assert len(client.calls) == count
    assert not service.list_history()[0].success


def test_native_worker_exposes_shared_module_endpoints(tmp_path):
    from baseskiff.native.worker import Worker
    worker = Worker(tmp_path)
    try:
        assert {'redis_module_capabilities', 'redis_module_execute'} <= set(worker.hello()['methods'])
    finally:
        worker.close()


def test_native_worker_dispatches_module_calls_with_raw_bytes_and_database(module_service):
    from baseskiff.native.wire import decode
    from baseskiff.native.worker import Worker
    service, connection, _client = module_service
    worker = Worker(service.data_dir)
    try:
        capabilities = worker.call('redis_module_capabilities', {'connection_id': connection.id, 'database': 5})
        assert capabilities['database'] == 5
        result = decode(worker.call('redis_module_execute', {'connection_id': connection.id, 'database': 5,
            'module': 'bloom', 'operation': 'add', 'key': b'\xff', 'options': {'items': [b'\x00']}}))
        assert result['success'] and result['key'] == b'\xff' and result['database'] == 5
    finally:
        worker.close()


def test_window_tool_entries_capture_source_and_catalog_loads_draft_only(qtbot, tmp_path, monkeypatch):
    window = MainWindow(DatabaseService(tmp_path), language='en')
    qtbot.addWidget(window)
    qtbot.waitUntil(lambda: not window.busy and QThreadPool.globalInstance().activeThreadCount() == 0, timeout=15000)
    calls = []
    monkeypatch.setattr(window, 'submit', lambda function, callback=None, error=None: calls.append(function))
    drafts = []
    monkeypatch.setattr(window, 'show_console', lambda connection, **kwargs: drafts.append((connection.id, kwargs)))
    source = window.connections[0]
    window.open_sql_catalog(source)
    catalog = window._tool_dialogs[-1]
    assert catalog.connection_id == source.id
    assert callable(calls[-1])
    count = len(calls)
    catalog._load_sql('SELECT 123')
    assert len(calls) == count
    assert drafts == [(source.id, {'content': 'SELECT 123'})]
    window.open_sql_tools(source)
    assert window._tool_dialogs[-1].connection.id == source.id
    redis = Connection('Redis', kind='Redis', database='3')
    window.open_redis_modules(redis, '8')
    assert window._tool_dialogs[-1].database == 8
    assert calls[-1].keywords['database'] == 8
    for dialog in window._tool_dialogs:
        dialog.reject()
    window.close()


@pytest.mark.parametrize('tool', ['sql', 'redis'])
def test_busy_tool_dialog_blocks_escape_close_and_main_shutdown(qtbot, tmp_path, monkeypatch, tool):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QCloseEvent
    window = MainWindow(DatabaseService(tmp_path), language='en')
    qtbot.addWidget(window)
    qtbot.waitUntil(lambda: not window.busy and QThreadPool.globalInstance().activeThreadCount() == 0, timeout=15000)
    callbacks = []
    if tool == 'sql':
        dialog = window.open_sql_tools(window.connections[0])
    else:
        monkeypatch.setattr(window, 'submit', lambda function, callback=None, error=None: callbacks.append(callback))
        dialog = window.open_redis_modules(Connection('Redis', kind='Redis'))
        callbacks[-1]({'modules': {}, 'errors': {}})
    dialog._busy = True
    dialog.reject()
    assert dialog.isVisible()
    qtbot.keyClick(dialog, Qt.Key.Key_Escape)
    assert dialog.isVisible()
    dialog.close()
    assert dialog.isVisible()
    event = QCloseEvent()
    window.closeEvent(event)
    assert not event.isAccepted() and not window._closed
    dialog._busy = False
    dialog.reject()
    assert not dialog.isVisible()
    window.close()
