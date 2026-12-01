
from baseskiff.models import Connection
from baseskiff.ui.redis_operations import RedisOperationsDialog


class Queue:
    def __init__(self):
        self.calls = []

    def __call__(self, function, callback=None, error=None):
        self.calls.append((function, callback, error))


class Service:
    def __getattr__(self, name):
        return lambda *a, **kw: None


def dialog(qtbot, **kwargs):
    queue = Queue()
    connection = Connection('cache', kind='Redis', database='3', **kwargs)
    widget = RedisOperationsDialog(Service(), connection, queue, language='en')
    qtbot.addWidget(widget)
    return widget, queue, connection


def test_scan_requires_submission_and_captures_database(qtbot):
    widget, queue, connection = dialog(qtbot)
    widget.prefix_edit.setText('orders:*')
    assert not queue.calls
    widget.start_analysis()
    function, done, _ = queue.calls[-1]
    assert function.keywords['prefix'] == 'orders:*'
    assert function.keywords['database'] == '3'
    assert function.keywords['limit'] == 500
    connection.database = '9'
    done(dict(items=[dict(key=b'\xff', kind='string', ttl_ms=-1, memory_bytes=None, length=99)], cursor=7, complete=False, scanned=8, errors={}))
    assert widget.keys_table.item(0, 3).text() == 'Unknown'
    widget.continue_analysis()
    assert queue.calls[-1][0].keywords['database'] == '3'
    assert queue.calls[-1][0].keywords['cursor'] == 7


def test_cancelled_and_closed_read_results_are_ignored(qtbot):
    widget, queue, _ = dialog(qtbot)
    widget.start_analysis()
    function, done, _ = queue.calls[-1]
    widget.cancel_current()
    assert function.keywords['cancel_token'].cancelled
    done(dict(items=[dict(key='late')], cursor=0, complete=True, scanned=1, errors={}))
    assert widget.keys_table.rowCount() == 0
    widget.start_analysis()
    done = queue.calls[-1][1]
    widget.reject()
    done(dict(items=[dict(key='later')], cursor=0, complete=True, scanned=1, errors={}))
    assert widget.keys_table.rowCount() == 0


def test_read_only_allows_analysis_and_export_but_no_write_preview(qtbot):
    widget, queue, _ = dialog(qtbot, read_only=True)
    assert widget.scan_button.isEnabled()
    assert not widget.preview_button.isEnabled()
    assert not widget.apply_button.isEnabled()
    widget.preview_batch()
    assert not queue.calls


def test_preview_freezes_binary_targets_and_requires_confirm(qtbot, monkeypatch):
    widget, queue, _ = dialog(qtbot)
    widget.start_analysis()
    queue.calls[-1][1](dict(items=[dict(key=b'\xff', kind='string', ttl_ms=1000, memory_bytes=22)], cursor=4, complete=False, scanned=1, errors={}))
    widget.keys_table.selectRow(0)
    widget.preview_batch()
    function, done, _ = queue.calls[-1]
    assert function.args[1] == [b'\xff']
    done(dict(plan_id='frozen', scope={'database': '3'}, items=[dict(key=b'\xff', ttl_ms=1000, conflict=False)]))
    assert widget.apply_button.isEnabled()
    monkeypatch.setattr(widget, '_confirm', lambda: False)
    count = len(queue.calls)
    widget.apply_batch()
    assert len(queue.calls) == count
    monkeypatch.setattr(widget, '_confirm', lambda: True)
    widget.apply_batch()
    assert queue.calls[-1][0].args[1] == 'frozen'
    assert queue.calls[-1][0].keywords['database'] == '3'
    widget.reject()
    assert not queue.calls[-1][0].keywords['cancel_token'].cancelled


def test_conflicting_preview_blocks_apply_and_partial_results_offer_only_real_compensation(qtbot):
    widget, queue, _ = dialog(qtbot)
    widget.start_analysis()
    queue.calls[-1][1](dict(items=[dict(key='key')], cursor=0, complete=True))
    widget.keys_table.selectRow(0)
    widget.preview_batch()
    queue.calls[-1][1](dict(plan_id='conflict', items=[dict(key='key', conflict='target exists')]))
    assert not widget.apply_button.isEnabled()
    assert 'target exists' in widget.batch_text.toPlainText()
    widget._batch_done(dict(operation_id='partial', success_count=1, failed_count=1, unexecuted_count=2, undo_available=False))
    widget._update_controls()
    assert not widget.undo_button.isEnabled()
    assert 'unexecuted_count' in widget.batch_text.toPlainText()


def test_window_entry_keeps_explicit_database_without_starting_reads(qtbot, tmp_path, monkeypatch):
    from PySide6.QtCore import QThreadPool

    from baseskiff.service import DatabaseService
    from baseskiff.ui.window import MainWindow
    window = MainWindow(DatabaseService(tmp_path), language='en')
    qtbot.addWidget(window)
    qtbot.waitUntil(lambda: not window.busy and QThreadPool.globalInstance().activeThreadCount() == 0, timeout=15000)
    queue = Queue()
    monkeypatch.setattr(window, 'submit', queue)
    connection = Connection('cache', kind='Redis', database='3')
    window.open_redis_operations(connection, '12')
    widget = window._redis_operations_dialogs[-1]
    assert widget.database == '12'
    assert not queue.calls
    widget.close()
    window.close()


def test_sorted_big_key_selection_preserves_raw_identity(qtbot):
    from PySide6.QtCore import Qt
    widget, queue, _ = dialog(qtbot)
    widget.start_analysis()
    queue.calls[-1][1](dict(items=[dict(key=b'small', memory_bytes=20), dict(key=b'\xff', memory_bytes=100)], cursor={'scan_cursor': 9, 'pending': [b'next']}, complete=False))
    widget.keys_table.sortItems(3, Qt.SortOrder.DescendingOrder)
    widget.keys_table.selectRow(0)
    assert widget.selected_keys() == [b'\xff']
    widget.continue_analysis()
    assert queue.calls[-1][0].keywords['cursor'] == {'scan_cursor': 9, 'pending': [b'next']}
