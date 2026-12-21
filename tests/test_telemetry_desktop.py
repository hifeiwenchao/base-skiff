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
    client.configure(False, True)
    with pytest.raises(ValueError, match='secret'):
        with client.monitor():
            client.start()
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
    assert reports.get(timeout=2)[1]['level'] == 'fatal'
    reopened.close()


@pytest.mark.parametrize('language', ['zh', 'en'])
def test_qt_settings_are_opt_in_cancelable_and_shared(qtbot, tmp_path, reports, language):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from baseskiff.ui.privacy import PrivacyDialog
    from baseskiff.ui.window import MainWindow

    client = telemetry.Telemetry(tmp_path)
    window = MainWindow(DatabaseService(tmp_path), language=language, telemetry=client)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: not window.busy)
    client.start()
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
            assert not dialog.startup.isChecked() and not dialog.crashes.isChecked()
            dialog.crashes.click()
            dialog.accept()
        finally:
            dialog.close()

    QTimer.singleShot(0, choose_privacy)
    window.display_settings_button.click()
    assert shown and client.settings() == {'startup': False, 'crashes': True}
    second = PrivacyDialog(window, telemetry.Telemetry(tmp_path))
    assert not second.startup.isChecked() and second.crashes.isChecked()
    second.startup.click()
    second.reject()
    assert not client.settings()['startup']
    assert reports.empty()
    window.close()
    client.close()


def test_query_errors_are_local_and_programming_failures_have_only_internal_frames(tmp_path, reports):
    client = telemetry.Telemetry(tmp_path)
    client.configure(False, True)
    client.start()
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
        assert worker.call('telemetry_settings', {}) == {'startup': False, 'crashes': False}
        worker.call('telemetry_configure', {'startup': True, 'crashes': False})
        assert reports.empty()
    finally:
        worker.close()
    for launch in (True, False):
        worker = Worker(tmp_path)
        try:
            worker.call('hello', {})
            assert reports.empty()
            for _ in range(2):
                worker.call('telemetry_start', {'launch': launch})
            if launch:
                assert reports.get(timeout=2)[0] == 'report'
            assert reports.empty()
        finally:
            worker.close()


def test_native_markers_only_accept_predefined_faults_and_obey_consent(tmp_path, reports):
    worker = Worker(tmp_path)
    try:
        options = worker.call('telemetry_configure', {'startup': False, 'crashes': True})
        path = Path(options['marker'] + '.exception')
        path.touch()
        assert reports.empty()
        assert path.is_relative_to(tmp_path)
    finally:
        worker.close()
    relaunched = Worker(tmp_path)
    try:
        options = relaunched.call('telemetry_start', {'launch': True})
        endpoint, event = reports.get(timeout=2)
        assert endpoint == 'crash' and event['level'] == 'fatal'
        assert event['exception']['type'] == 'NSException'
        assert not path.exists()
        marker = Path(options['marker'] + '.worker')
        marker.touch()
        relaunched.call('telemetry_configure', {'startup': False, 'crashes': False})
        assert not marker.exists()
        assert not marker.parent.exists()
        assert reports.empty()
    finally:
        relaunched.close()
