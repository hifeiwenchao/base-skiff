import pytest
from PySide6.QtGui import QTextCursor

from baseskiff.models import Connection, QueryResult
from baseskiff.ui.sql_transactions import SqlTransactionDialog


@pytest.fixture(autouse=True)
def no_modal_teardown(monkeypatch):
    monkeypatch.setattr(SqlTransactionDialog, "_confirm_rollback", lambda self: False)


class Service:
    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class Queue:
    def __init__(self):
        self.calls = []

    def __call__(self, function, callback=None, error=None):
        self.calls.append((function, callback, error))


def make(qtbot):
    queue = Queue()
    widget = SqlTransactionDialog(Service(), Connection('db', kind='SQLite', id='connection'), queue, language='en')
    qtbot.addWidget(widget)
    return widget, queue


def begin(widget, queue):
    widget.begin()
    queue.calls[-1][1]({'session_id': 'session', 'state': 'idle'})
    queue.calls[-1][1]({'session_id': 'session', 'state': 'active'})


def test_begin_opens_only_on_request_and_buttons_follow_state(qtbot):
    widget, queue = make(qtbot)
    assert not queue.calls
    assert not widget.run_button.isEnabled()
    widget.begin()
    assert queue.calls[-1][0].args == ('connection',)
    queue.calls[-1][1]({'session_id': 'session', 'state': 'idle'})
    assert queue.calls[-1][0].args == ('session',)
    queue.calls[-1][1]({'session_id': 'session', 'state': 'active'})
    assert widget.run_button.isEnabled()
    assert widget.commit_button.isEnabled()
    assert not widget.begin_button.isEnabled()


def test_selection_and_parameters_are_driver_bound_and_results_retained(qtbot):
    widget, queue = make(qtbot)
    begin(widget, queue)
    widget.editor.setPlainText('SELECT ?;\nSELECT 2')
    cursor = widget.editor.textCursor()
    cursor.setPosition(0)
    cursor.setPosition(8, QTextCursor.MoveMode.KeepAnchor)
    widget.editor.setTextCursor(cursor)
    widget.parameters.setText('["value"]')
    widget.run()
    function, callback, _ = queue.calls[-1]
    assert function.args == ('session', 'SELECT ?')
    assert function.keywords['parameters'] == ['value']
    assert function.keywords['cancel_token'] is not None
    callback(QueryResult(columns=['value'], rows=[{'value': 'value'}], total=1))
    assert widget.results.item(0, 0).text() == 'value'
    assert widget.state == 'active'


def test_invalid_parameter_json_never_executes(qtbot):
    widget, queue = make(qtbot)
    begin(widget, queue)
    widget.editor.setPlainText('SELECT 1')
    widget.parameters.setText('{"x": 1}')
    count = len(queue.calls)
    widget.run()
    assert len(queue.calls) == count
    assert 'array' in widget.message.text()


def test_failed_execute_describes_authoritative_state_and_requires_rollback(qtbot):
    widget, queue = make(qtbot)
    begin(widget, queue)
    widget.editor.setPlainText('SELECT missing')
    widget.run()
    queue.calls[-1][2]('relation missing')
    queue.calls[-1][1]({'session_id': 'session', 'state': 'failed'})
    assert widget.state == 'failed'
    assert not widget.commit_button.isEnabled()
    assert widget.rollback_button.isEnabled()
    assert 'relation missing' in widget.message.text()


def test_close_active_requires_rollback_and_never_commit(qtbot, monkeypatch):
    widget, queue = make(qtbot)
    begin(widget, queue)
    monkeypatch.setattr(widget, '_confirm_rollback', lambda: False)
    count = len(queue.calls)
    assert widget.request_close() is False
    assert len(queue.calls) == count
    monkeypatch.setattr(widget, '_confirm_rollback', lambda: True)
    assert widget.request_close() is False
    queue.calls[-1][1]({'session_id': 'session', 'state': 'idle'})
    queue.calls[-1][1]({'session_id': 'session', 'state': 'disconnected'})
    assert widget.state == 'closed'
    assert widget.request_close() is True


def test_commit_unknown_is_not_retried_or_cancelled_on_close(qtbot):
    widget, queue = make(qtbot)
    begin(widget, queue)
    widget.commit()
    assert not widget.cancel_button.isEnabled()
    assert widget.request_close() is False
    queue.calls[-1][2]('connection lost')
    queue.calls[-1][1]({'session_id': 'session', 'state': 'unknown'})
    assert widget.state == 'unknown'
    assert not widget.commit_button.isEnabled()
    assert not widget.run_button.isEnabled()


def test_savepoint_uses_session_and_restores_active_state(qtbot):
    widget, queue = make(qtbot)
    begin(widget, queue)
    widget.savepoint_name.setText('checkpoint')
    widget.savepoint('savepoint')
    assert queue.calls[-1][0].args == ('session', 'checkpoint')
    queue.calls[-1][1]({'session_id': 'session', 'state': 'active'})
    widget.savepoint('rollback_to')
    assert queue.calls[-1][0].args == ('session', 'checkpoint')


def test_main_window_does_not_exit_with_active_transaction(qtbot, tmp_path, monkeypatch):
    from PySide6.QtCore import QThreadPool
    from PySide6.QtGui import QCloseEvent

    from baseskiff.service import DatabaseService
    from baseskiff.ui.window import MainWindow
    window = MainWindow(DatabaseService(tmp_path), language='en')
    qtbot.addWidget(window)
    qtbot.waitUntil(lambda: not window.busy and QThreadPool.globalInstance().activeThreadCount() == 0, timeout=15000)
    queue = Queue()
    monkeypatch.setattr(window, 'submit', queue)
    window.open_sql_transaction(Connection('sql', kind='SQLite'))
    widget = window._sql_transaction_dialogs[-1]
    begin(widget, queue)
    event = QCloseEvent()
    window.closeEvent(event)
    assert not event.isAccepted()
    assert not window._closed
    widget.state = 'closed'
    window.close()


def test_real_sqlite_dialog_keeps_changes_uncommitted_until_commit(qtbot, tmp_path):
    from baseskiff.service import DatabaseService
    service = DatabaseService(tmp_path / 'metadata')
    (tmp_path / 'db.sqlite').touch()
    connection = service.save_connection(Connection('transactions', kind='SQLite', path=str(tmp_path / 'db.sqlite')))
    service.execute(connection.id, 'CREATE TABLE items (id INTEGER PRIMARY KEY, value TEXT)')
    queue = Queue()
    widget = SqlTransactionDialog(service, connection, queue, language='en')
    qtbot.addWidget(widget)
    position = 0
    def drain():
        nonlocal position
        while position < len(queue.calls):
            function, callback, error = queue.calls[position]
            position += 1
            try:
                result = function()
            except Exception as exc:
                error(str(exc))
            else:
                callback(result)
    try:
        widget.begin()
        drain()
        assert widget.state == 'active'
        widget.editor.setPlainText('INSERT INTO items (value) VALUES (?)')
        widget.parameters.setText('["kept private"]')
        widget.run()
        drain()
        assert service.execute(connection.id, 'SELECT count(*) AS count FROM items').rows[0]['count'] == 0
        widget.commit()
        drain()
        assert widget.state == 'idle'
        assert service.execute(connection.id, 'SELECT value FROM items').rows == [{'value': 'kept private'}]
        widget.request_close()
        drain()
        assert widget.state == 'closed'
    finally:
        widget.state = 'closed'
        service.sql_sessions.close_all()
