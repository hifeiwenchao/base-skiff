
import pytest

from baseskiff.models import Connection
from baseskiff.ui.redis_live import RedisLiveDialog


class Service:
    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class Queue:
    def __init__(self):
        self.calls = []

    def __call__(self, function, callback=None, error=None):
        self.calls.append((function, callback, error))


def make(qtbot, **kwargs):
    queue = Queue()
    connection = Connection('cache', kind='Redis', database='4', **kwargs)
    widget = RedisLiveDialog(Service(), connection, queue, language='en')
    qtbot.addWidget(widget)
    return widget, queue, connection


def subscribe(widget, queue):
    widget.channels_edit.setPlainText('events')
    widget.subscribe()
    queue.calls[-1][1]({'session_id': 'subscription', 'state': 'subscribed', 'scope': {'database': 4}})
    widget.poll_timer.stop()


def test_open_and_typing_do_not_read_or_write_and_capture_scope(qtbot):
    widget, queue, connection = make(qtbot)
    widget.channels_edit.setPlainText('events')
    widget.stream_key.setText('events:stream')
    assert not queue.calls
    widget.subscribe()
    function, callback, _ = queue.calls[-1]
    assert function.args == (connection.id, ['events'], [])
    assert function.keywords['database'] == '4'
    connection.database = '9'
    callback({'session_id': 'subscription', 'state': 'subscribed'})
    widget.poll_timer.stop()
    widget.poll()
    assert queue.calls[-1][0].args == ('subscription',)
    assert queue.calls[-1][0].keywords['timeout'] == 0


def test_pause_keeps_receiving_and_bounds_display_buffer(qtbot, monkeypatch):
    widget, queue, _ = make(qtbot)
    subscribe(widget, queue)
    monkeypatch.setattr(widget, 'MAX_MESSAGES', 2)
    widget.pause_check.setChecked(True)
    widget.poll()
    queue.calls[-1][1]({'session_id': 'subscription', 'state': 'subscribed', 'dropped': 5,
                       'messages': [{'channel': b'events', 'data': str(n)} for n in range(3)]})
    assert len(widget._messages) == 2
    assert widget.messages_table.rowCount() == 0
    assert '5' in widget.subscription_status.text()
    widget.pause_check.setChecked(False)
    assert widget.messages_table.rowCount() == 2
    assert 'receiving continues' in widget.pause_check.text()


def test_poll_preserves_existing_items_and_evicts_from_the_front(qtbot, monkeypatch):
    widget, queue, _ = make(qtbot)
    subscribe(widget, queue)
    monkeypatch.setattr(widget, 'MAX_MESSAGES', 2)

    def receive(*values):
        widget.poll()
        queue.calls[-1][1]({'session_id': 'subscription', 'state': 'subscribed',
                           'messages': [{'channel': 'events', 'data': value} for value in values]})

    receive('first', 'second')
    item = widget.messages_table.item(1, 2)
    receive()
    assert widget.messages_table.item(1, 2) is item
    receive('third')
    assert widget.messages_table.rowCount() == 2
    assert widget.messages_table.item(0, 2) is item
    assert 'third' in widget.messages_table.item(1, 2).text()


def test_close_waits_for_subscribe_then_stops_and_ignores_late_poll(qtbot):
    widget, queue, _ = make(qtbot)
    widget.channels_edit.setPlainText('events')
    widget.subscribe()
    subscribe_done = queue.calls[-1][1]
    assert not widget.request_close()
    subscribe_done({'session_id': 'subscription', 'state': 'subscribed'})
    stop_done = queue.calls[-1][1]
    assert queue.calls[-1][0].args == ('subscription',)
    stop_done({'session_id': 'subscription', 'state': 'stopped'})
    assert widget._closed and not widget.poll_timer.isActive()


def test_readonly_allows_subscription_and_stream_reads_only(qtbot):
    widget, queue, _ = make(qtbot, read_only=True)
    assert widget.subscribe_button.isEnabled()
    assert not widget.publish_button.isEnabled()
    widget.stream_key.setText('stream')
    widget.stream_operation.setCurrentIndex(widget.stream_operation.findData('ack'))
    assert not widget.stream_run_button.isEnabled()
    widget.run_stream()
    widget.publish()
    assert not queue.calls
    widget.stream_operation.setCurrentIndex(widget.stream_operation.findData('range'))
    widget.run_stream()
    assert queue.calls[-1][0].args[2] == 'range'
    assert queue.calls[-1][0].keywords['database'] == '4'


def test_stream_mutations_require_confirmation_and_preserve_literal_fields(qtbot, monkeypatch):
    widget, queue, _ = make(qtbot)
    widget.stream_key.setText('stream')
    widget.stream_operation.setCurrentIndex(widget.stream_operation.findData('add'))
    widget.stream_fields.setPlainText('{"$type": "literal", "binary": {"base64": "/w=="}}')
    monkeypatch.setattr(widget, '_confirm_write', lambda *args: False)
    widget.run_stream()
    assert not queue.calls
    monkeypatch.setattr(widget, '_confirm_write', lambda *args: True)
    widget.run_stream()
    function = queue.calls[-1][0]
    assert function.args[2] == 'add'
    assert function.keywords['args']['fields'] == {'$type': 'literal', 'binary': b'\xff'}


def test_replaced_subscription_result_cannot_update_current_messages(qtbot):
    widget, queue, _ = make(qtbot)
    subscribe(widget, queue)
    widget.poll()
    stale = queue.calls[-1][1]
    widget.stop()
    queue.calls[-1][1]({'session_id': 'subscription', 'state': 'stopped'})
    widget.subscribe()
    queue.calls[-1][1]({'session_id': 'new', 'state': 'subscribed'})
    widget.poll_timer.stop()
    stale({'session_id': 'subscription', 'state': 'subscribed', 'messages': [{'data': b'stale'}]})
    assert not widget._messages


@pytest.fixture(autouse=True)
def no_modal_teardown(monkeypatch):
    monkeypatch.setattr(RedisLiveDialog, '_confirm_write', lambda *args: False)


def test_stream_next_page_uses_frozen_key_and_excludes_last_id(qtbot):
    widget, queue, connection = make(qtbot)
    widget.stream_key.setText('first-stream')
    widget.stream_count.setValue(2)
    widget.run_stream()
    queue.calls[-1][1]({'operation': 'range', 'result': [(b'1000-0', {b'field': b'value'}), (b'1000-1', {b'field': b'value'})]})
    assert widget.stream_next_button.isEnabled()
    widget.stream_key.setText('draft-other-stream')
    connection.database = '9'
    widget.next_stream_page()
    function = queue.calls[-1][0]
    assert function.args[1] == 'first-stream'
    assert function.keywords['database'] == '4'
    assert function.keywords['args']['min'] == '1000-2'


def test_multibyte_messages_enforce_byte_cap_and_binary_stream_fields(qtbot, monkeypatch):
    widget, queue, _ = make(qtbot)
    subscribe(widget, queue)
    monkeypatch.setattr(widget, 'MAX_MESSAGE_BYTES', 600)
    widget.poll()
    queue.calls[-1][1]({'session_id': 'subscription', 'state': 'subscribed',
        'messages': [{'data': '好' * 100}, {'data': '好' * 100}]})
    assert len(widget._messages) == 1 and widget._buffer_bytes <= 600
    widget.stream_fields.setPlainText('[[{"base64":"/w=="}, {"base64":"AA=="}]]')
    assert widget._stream_args('add')['fields'] == {b'\xff': b'\x00'}


def test_stopping_ack_blocks_resubscribe_and_close_waits(qtbot):
    widget, queue, _ = make(qtbot)
    subscribe(widget, queue)
    assert not widget.request_close()
    queue.calls[-1][1]({'session_id': 'subscription', 'state': 'stopping'})
    assert not widget.subscribe_button.isEnabled() and not widget._closed
    qtbot.waitUntil(lambda: len(queue.calls) >= 3, timeout=2000)
    queue.calls[-1][1]({'session_id': 'subscription', 'state': 'stopped'})
    assert widget._closed


def test_main_window_waits_for_subscription_stop(qtbot, tmp_path, monkeypatch):
    from PySide6.QtCore import QThreadPool
    from PySide6.QtGui import QCloseEvent

    from baseskiff.service import DatabaseService
    from baseskiff.ui.window import MainWindow
    window = MainWindow(DatabaseService(tmp_path), language='en')
    qtbot.addWidget(window)
    qtbot.waitUntil(lambda: not window.busy and QThreadPool.globalInstance().activeThreadCount() == 0, timeout=15000)
    queue = Queue()
    monkeypatch.setattr(window, 'submit', queue)
    window.open_redis_live(Connection('cache', kind='Redis'), '12')
    widget = window._redis_live_dialogs[-1]
    assert widget.database == '12'
    subscribe(widget, queue)
    event = QCloseEvent()
    window.closeEvent(event)
    assert not event.isAccepted() and not window._closed
    queue.calls[-1][1]({'session_id': 'subscription', 'state': 'stopped'})
    qtbot.waitUntil(lambda: window._closed, timeout=2000)


def test_real_service_subscription_delivers_binary_and_closes_session(qtbot, tmp_path, monkeypatch):
    from contextlib import contextmanager

    import fakeredis

    from baseskiff.adapters import RedisAdapter
    from baseskiff.service import DatabaseService
    server = fakeredis.FakeServer()
    @contextmanager
    def session(adapter, **kwargs):
        with fakeredis.FakeRedis(server=server, db=int(adapter.connection.database or 0)) as client:
            yield client
    monkeypatch.setattr(RedisAdapter, 'session', session)
    service = DatabaseService(tmp_path)
    connection = service.save_connection(Connection('messages', kind='Redis', database='4'))
    queue = Queue()
    widget = RedisLiveDialog(service, connection, queue, language='en')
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
        widget.channels_edit.setPlainText('events')
        widget.subscribe()
        drain()
        widget.poll_timer.stop()
        assert widget._subscribed
        monkeypatch.setattr(widget, '_confirm_write', lambda *args: True)
        widget.publish_channel.setText('events')
        widget.publish_message.setText('/wA=')
        widget.publish_base64.setChecked(True)
        widget.publish()
        drain()
        def received():
            widget.poll()
            drain()
            return bool(widget._messages)
        qtbot.waitUntil(received, timeout=3000)
        assert widget._messages[-1]['data'] == b'\xff\x00'
        identifier = widget.session_id
        widget.request_close()
        drain()
        assert widget._closed
        assert service.redis_poll(identifier)['state'] == 'stopped'
    finally:
        service.redis_sessions.close()
        widget._closed = True
        widget.poll_timer.stop()
