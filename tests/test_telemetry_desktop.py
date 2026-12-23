import json
import sys
import threading
from pathlib import Path
from queue import Queue

import pytest

from baseskiff import telemetry
from baseskiff.native.worker import Worker
from baseskiff.service import DatabaseService


@pytest.fixture
def reports(monkeypatch):
    requests = Queue()

    def post(endpoint, body):
        requests.put((endpoint, json.loads(body)))
        return 200, b'{"code":0}', None

    monkeypatch.setattr(telemetry.http, 'post_json', post)
    return requests


def test_uncaught_exceptions_chain_previous_hooks_and_fatal_waits_for_relaunch(tmp_path, reports, monkeypatch):
    previous = []
    monkeypatch.setattr(sys, 'excepthook', lambda *args: previous.append(args[1]))
    monkeypatch.setattr(threading, 'excepthook', lambda args: previous.append(args.exc_value))
    before = sys.excepthook, threading.excepthook
    client = telemetry.Telemetry(tmp_path)
    client.configure(crashes=True)
    with pytest.raises(ValueError, match='secret'):
        with client.monitor():
            client.start()
            assert reports.get(timeout=2)[0] == 'report'
            sys.excepthook(KeyError, KeyError('secret SQL'), None)
            thread = threading.Thread(target=lambda: 1 / 0)
            thread.start()
            thread.join(timeout=2)
            errors = [reports.get(timeout=2)[1] for _ in range(2)]
            assert all(event['level'] == 'error' for event in errors)
            assert 'secret' not in str(errors)
            raise ValueError('secret password')
    assert (sys.excepthook, threading.excepthook) == before
    assert [type(error) for error in previous] == [KeyError, ZeroDivisionError]
    assert reports.empty()
    reopened = telemetry.Telemetry(tmp_path)
    reopened.start()
    assert reports.get(timeout=2)[0] == 'report'
    assert reports.get(timeout=2)[1]['level'] == 'fatal'
    reopened.close()


@pytest.mark.parametrize('language', ['zh', 'en'])
def test_qt_settings_control_only_crashes_and_are_cancelable_and_shared(qtbot, tmp_path, reports, language):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QCheckBox

    from baseskiff.ui.privacy import PrivacyDialog
    from baseskiff.ui.window import MainWindow

    client = telemetry.Telemetry(tmp_path)
    window = MainWindow(DatabaseService(tmp_path), language=language, telemetry=client)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: not window.busy)
    client.start()
    assert reports.get(timeout=2)[0] == 'report'
    shown = []

    def choose_privacy():
        menu = QApplication.activePopupWidget()
        menu.close()
        QTimer.singleShot(0, choose_crashes)
        next(item for item in menu.actions() if item.text() in (
            '隐私与诊断…', 'Privacy and diagnostics…')).trigger()

    def choose_crashes():
        dialog = QApplication.activeModalWidget()
        shown.append(dialog.windowTitle())
        try:
            assert dialog.findChildren(QCheckBox) == [dialog.crashes]
            assert not dialog.details.isVisible()
            dialog.disclosure.click()
            assert dialog.details.isVisible() and '90' in dialog.details.text()
            dialog.disclosure.click()
            assert not dialog.details.isVisible()
            assert not dialog.crashes.isChecked()
            dialog.crashes.click()
            dialog.accept()
        finally:
            dialog.close()

    QTimer.singleShot(0, choose_privacy)
    window.display_settings_button.click()
    assert shown and client.settings() == {'crashes': True}
    second = PrivacyDialog(window, telemetry.Telemetry(tmp_path))
    assert second.crashes.isChecked()
    second.crashes.click()
    second.reject()
    assert client.settings()['crashes']
    assert reports.empty()
    window.close()
    client.close()


@pytest.mark.parametrize(('language', 'allow'), [('zh', True), ('en', False)])
def test_qt_startup_prompt_runs_on_ui_thread_and_applies_choice(
        qtbot, tmp_path, reports, language, allow):
    from PySide6.QtWidgets import QApplication, QMessageBox

    from baseskiff.ui.window import MainWindow

    previous = telemetry.Telemetry(tmp_path)
    previous.exception(ValueError('private data'), fatal=True)
    previous.close()
    client = telemetry.Telemetry(tmp_path)
    window = MainWindow(DatabaseService(tmp_path), language=language, telemetry=client)
    qtbot.addWidget(window)
    window.show()
    window.start_telemetry()
    qtbot.waitUntil(lambda: isinstance(QApplication.activeModalWidget(), QMessageBox))
    question = QApplication.activeModalWidget()
    assert question.thread() == window.thread()
    assert 'private data' not in question.informativeText()
    assert '30' in question.informativeText()
    assert reports.get(timeout=2)[0] == 'report'
    assert reports.empty()
    role = QMessageBox.ButtonRole.AcceptRole if allow else QMessageBox.ButtonRole.RejectRole
    next(button for button in question.buttons() if question.buttonRole(button) == role).click()
    assert client.settings()['crashes'] is allow
    if allow:
        assert reports.get(timeout=2)[1]['exception']['type'] == 'ValueError'
    else:
        state = client.store.consent()
        assert state.declined_at is not None
        assert client.store.pending(state) == []
    assert reports.empty()
    window.close()
    client.close()


def test_query_errors_are_local_and_programming_failures_have_only_internal_frames(tmp_path, reports):
    client = telemetry.Telemetry(tmp_path)
    client.configure(crashes=True)
    client.start()
    assert reports.get(timeout=2)[0] == 'report'
    service = DatabaseService(tmp_path)
    connection = service.list_connections()[0]
    try:
        service.execute(connection.id, 'SELECT secret_user_data FROM missing')
    except Exception as error:
        client.unexpected(error)
    assert reports.empty()
    try:
        service.save_connection('secret_user_data')
    except AttributeError as error:
        client.unexpected(error)
    event = reports.get(timeout=2)[1]
    assert event['exception']['type'] == 'AttributeError'
    trace = event['exception']['stack_trace']
    assert 'baseskiff.service.save_connection:' in trace
    assert 'test_telemetry' not in trace and 'secret_user_data' not in str(event)
    client.close()


def test_native_worker_never_counts_health_checks_or_reconnection(tmp_path, reports):
    worker = Worker(tmp_path)
    try:
        assert 'telemetry_start' in worker.hello()['methods']
        assert not (tmp_path / 'telemetry.sqlite').exists()
        assert reports.empty()
    finally:
        worker.close()
    for launch in (True, False):
        worker = Worker(tmp_path)
        try:
            worker.call('hello', {})
            assert reports.empty()
            for _ in range(2):
                options = worker.call('telemetry_start', {'launch': launch})
                assert not options['ask_crashes'] and 'startup' not in options
            if launch:
                assert reports.get(timeout=2)[0] == 'report'
            assert reports.empty()
        finally:
            worker.close()


def test_native_markers_only_accept_predefined_faults_and_obey_consent(tmp_path, reports):
    worker = Worker(tmp_path)
    try:
        options = worker.call('telemetry_start', {'launch': True})
        assert reports.get(timeout=2)[0] == 'report'
        assert not options['crashes'] and not options['ask_crashes']
        path = Path(options['marker'] + '.exception')
        path.touch()
        assert reports.empty()
        assert path.is_relative_to(tmp_path)
    finally:
        worker.close()
    relaunched = Worker(tmp_path)
    try:
        options = relaunched.call('telemetry_start', {'launch': True})
        assert reports.get(timeout=2)[0] == 'report'
        assert options['ask_crashes'] and reports.empty()
        assert not relaunched.call('telemetry_start', {'launch': True})['ask_crashes']
        options = relaunched.call('telemetry_configure', {'crashes': True})
        endpoint, event = reports.get(timeout=2)
        assert endpoint == 'crash' and event['level'] == 'fatal'
        assert event['exception']['type'] == 'NSException'
        assert not path.exists()
        marker = Path(options['marker'] + '.worker')
        marker.touch()
        options = relaunched.call('telemetry_configure', {'crashes': False})
        assert not marker.exists()
        marker = Path(options['marker'] + '.worker')
        marker.touch()
        assert reports.empty()
    finally:
        relaunched.close()

    another = Worker(tmp_path)
    try:
        options = another.call('telemetry_start', {'launch': True})
        assert not options['ask_crashes'] and not options['crashes']
        assert reports.get(timeout=2)[0] == 'report'
        assert reports.empty()
        another.call('telemetry_configure', {'crashes': True})
        assert reports.get(timeout=2)[1]['exception']['type'] == 'WorkerDisconnected'
    finally:
        another.close()


def test_refusal_survives_native_marker_cleanup_error(tmp_path, reports, monkeypatch):
    client = telemetry.Telemetry(tmp_path)
    options = client.configure(crashes=True, native=True)
    marker = Path(options['marker'] + '.exception')
    marker.touch()
    client.exception(AssertionError(), fatal=True)

    def denied(self, **kwargs):
        raise PermissionError('Unable to delete marker')

    with monkeypatch.context() as blocked:
        blocked.setattr(Path, 'unlink', denied)
        client.configure(crashes=False)
    assert client.store.consent().declined_at is not None
    options = client.configure(crashes=True, native=True)
    assert marker.parent != Path(options['marker']).parent
    assert not client.store.pending(client.store.consent())
    assert reports.empty()
    client.close()


def test_reconnection_imports_marker_but_only_a_new_launch_can_prompt(tmp_path, reports):
    client = telemetry.Telemetry(tmp_path)
    marker = Path(client.settings(native=True)['marker'] + '.worker')
    marker.touch()
    client.close()
    worker = Worker(tmp_path)
    try:
        assert not worker.call('telemetry_start', {'launch': False})['ask_crashes']
        assert not marker.exists() and reports.empty()
    finally:
        worker.close()
    reopened = telemetry.Telemetry(tmp_path)
    assert reopened.start()
    assert reports.get(timeout=2)[0] == 'report'
    assert reports.empty()
    reopened.close()
