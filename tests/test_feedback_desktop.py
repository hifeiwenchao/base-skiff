import json
import uuid

from PySide6.QtWidgets import QApplication

from baseskiff import feedback
from baseskiff.native.worker import Worker
from baseskiff.service import DatabaseService
from baseskiff.ui.window import MainWindow
from tests.test_user_feedback import image_at, reply


def test_feedback_worker_contract_without_statistics(tmp_path, monkeypatch):
    worker = Worker(tmp_path)
    key, receipt = str(uuid.uuid4()), str(uuid.uuid4())
    calls = []

    def post(endpoint, body, **kwargs):
        calls.append((endpoint, json.loads(body)))
        return reply({'feedback_id': receipt})

    monkeypatch.setattr(feedback.http, 'post_json', post)
    try:
        info = worker.call('feedback_preview', {'path': image_at(tmp_path)})
        assert info['thumbnail']['$type'] == 'bytes' and info['digest']
        prepared = worker.call('feedback_prepare', {
            'request_id': key, 'content': 'UI feedback',
            'email': '', 'screenshots': [], 'confirmed': False,
        })
        assert not calls
        assert worker.call('feedback_submit', prepared) == {'feedback_id': receipt}
        assert calls == [('feedback/submit', {'app_id': 'base-skiff', 'request_id': key,
                                              'content': 'UI feedback'})]
        assert not (tmp_path / 'telemetry.sqlite').exists()
    finally:
        worker.close()


def test_qt_preview_removal_retry_and_copy_receipt(qtbot, tmp_path, monkeypatch):
    from baseskiff.ui.user_feedback import FeedbackDialog

    window = MainWindow(DatabaseService(tmp_path), language='zh')
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: not window.busy)
    dialog = FeedbackDialog(window, window.feedback_client)
    qtbot.addWidget(dialog)
    dialog.show()
    compact_height = dialog.height()
    assert not dialog.counter.text() and not dialog.notice.isVisible()
    assert '5 MiB' in dialog.add.toolTip()
    dialog.content.setPlainText('字' * 2000)
    assert dialog.counter.text() == '2000 / 2000' and dialog.send.isEnabled()
    dialog.content.setPlainText('字' * 2001)
    assert dialog.counter.text() == '2001 / 2000' and not dialog.send.isEnabled()
    dialog.content.clear()
    receipt = str(uuid.uuid4())
    sent = []

    def post(endpoint, body, **kwargs):
        assert endpoint == 'feedback/submit'
        sent.append(body)
        if len(sent) == 1:
            return 200, b'invalid reply', None
        return reply({'feedback_id': receipt})

    monkeypatch.setattr(feedback.http, 'post_json', post)
    dialog.add_image(image_at(tmp_path))
    qtbot.waitUntil(lambda: dialog.confirm.isVisible())
    assert '1/3' in dialog.add.text()
    assert dialog.notice.isVisible() and not dialog.send.isEnabled()
    dialog.confirm.click()
    assert dialog.send.isEnabled()
    dialog.remove_image(0)
    assert dialog.height() == compact_height
    assert not dialog.notice.isVisible() and not dialog.counter.text()
    assert not dialog.confirm.isVisible() and not dialog.confirm.isChecked()
    assert not sent
    dialog.content.setPlainText('记住筛选条件')
    dialog.send.click()
    qtbot.waitUntil(lambda: dialog.send.isEnabled() and len(sent) == 1)
    assert not dialog.content.isEnabled()
    dialog.send.click()
    qtbot.waitUntil(lambda: dialog.receipt.isVisible())
    assert len(sent) == 2 and sent[0] == sent[1]
    assert dialog.receipt.text() == receipt
    dialog.copy.click()
    assert QApplication.clipboard().text() == receipt
    assert not (tmp_path / 'telemetry.sqlite').exists()
    dialog.close()
    window.close()
