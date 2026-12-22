"""Feedback composer. Selection is local, submission is explicit and cancellable."""
import uuid
from functools import partial

from PySide6.QtCore import Qt, QThreadPool
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from baseskiff.cancellation import CancellationToken

from .dialog_layout import configure_buttons, fit_dialog
from .workers import Worker


class FeedbackDialog(QDialog):
    def __init__(self, parent, client):
        super().__init__(parent)
        self.t = t = parent.t
        self.client = client
        self.request_id = str(uuid.uuid4())
        self.submission = None
        self.images = []
        self.token = CancellationToken()
        self.busy = False
        self.conflict = False
        self.setWindowTitle(t('意见反馈', 'Send feedback'))
        fit_dialog(self, 560, 460)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 16, 20, 16)
        outer.setSpacing(12)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.form = QWidget()
        self.scroll.setWidget(self.form)
        self.form.setAutoFillBackground(False)
        outer.addWidget(self.scroll)
        layout = QVBoxLayout(self.form)
        layout.setContentsMargins(2, 2, 10, 6)
        layout.setSpacing(9)
        line = QHBoxLayout()
        line.addWidget(QLabel(t('反馈类型', 'Category')))
        self.category = QComboBox()
        for key, title in [('other', t('其他', 'Other')), ('bug', t('问题', 'Bug')),
                           ('suggestion', t('建议', 'Suggestion'))]:
            self.category.addItem(title, key)
        line.addWidget(self.category)
        line.addStretch()
        self.counter = QLabel()
        self.counter.setObjectName('muted')
        line.addWidget(self.counter)
        layout.addLayout(line)
        self.content = QPlainTextEdit()
        self.content.setPlaceholderText(t('遇到了什么问题，或有什么改进建议？',
                                          'What happened, or what could we improve?'))
        self.content.setMinimumHeight(110)
        self.content.setMaximumHeight(170)
        self.content.setTabChangesFocus(True)
        self.content.textChanged.connect(self._refresh)
        layout.addWidget(self.content)
        self.email = QLineEdit()
        self.email.setPlaceholderText(t('联系邮箱（选填）', 'Email for follow-up (optional)'))
        layout.addWidget(self.email)
        self.add = QPushButton(t('添加截图…', 'Add screenshot…'))
        self.add.setAutoDefault(False)
        self.add.clicked.connect(self._choose)
        layout.addWidget(self.add, alignment=Qt.AlignmentFlag.AlignLeft)
        self.previews = QHBoxLayout()
        layout.addLayout(self.previews)
        self.notice = QLabel(t(
            '原图和校验副本保存在私有存储中。发布后的 WebP 截图可由任何持有链接的人查看。请先遮挡账号、密钥和个人信息。'
            '下架后，别人保存的副本仍可能存在。',
            'Originals and verification copies stay private. Anyone with the link can view the published WebP. '
            'Hide accounts, keys and personal information first. Others may keep copies after removal.'))
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)
        self.confirm = QCheckBox(t('我已检查截图，同意公开展示', 'I agree to share these screenshots publicly'))
        self.confirm.toggled.connect(self._refresh)
        layout.addWidget(self.confirm)
        note = QLabel(t('最多 3 张静态 PNG、JPEG 或 WebP，每张 5 MiB。反馈提交至 api.feiwenchao.com，'
                        '截图直传至 BaseSkiff 专属存储桶，保留 90 天。邮箱仅用于联系。',
                        'Up to 3 still PNG, JPEG or WebP images, 5 MiB each. Feedback goes to api.feiwenchao.com '
                        'and images go directly to BaseSkiff’s private storage. Both are kept for 90 days. '
                        'Email is only for follow-up.'))
        note.setObjectName('muted')
        note.setWordWrap(True)
        layout.addWidget(note)
        layout.addStretch()
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.hide()
        outer.addWidget(self.status)
        receipt_row = QHBoxLayout()
        self.receipt = QLineEdit()
        self.receipt.setReadOnly(True)
        self.copy = QPushButton(t('复制回执号', 'Copy receipt'))
        self.copy.clicked.connect(lambda: QApplication.clipboard().setText(self.receipt.text()))
        for widget in (self.receipt, self.copy):
            widget.hide()
            receipt_row.addWidget(widget)
        outer.addLayout(receipt_row)
        buttons = QDialogButtonBox()
        self.cancel = buttons.addButton(t('取消', 'Cancel'), QDialogButtonBox.ButtonRole.RejectRole)
        self.send = buttons.addButton(t('提交反馈', 'Send feedback'), QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self._send)
        configure_buttons(buttons)
        outer.addWidget(buttons)
        self._refresh()
        self.content.setFocus()

    def _refresh(self):
        content = self.content.toPlainText()
        self.counter.setText(f'{len(content)} / 2000')
        self.form.setEnabled(not self.busy and not self.submission and not self.conflict)
        self.add.setEnabled(len(self.images) < 3)
        self.notice.setVisible(bool(self.images))
        self.confirm.setVisible(bool(self.images))
        ready = (content.strip() or self.images) and len(content) <= 2000
        confirmed = not self.images or self.confirm.isChecked()
        self.send.setEnabled(bool(ready and confirmed and not self.busy and not self.conflict))
        self.send.setText(self.t('重试提交', 'Retry submission') if self.submission
                          else self.t('提交反馈', 'Send feedback'))

    def _choose(self):
        path, _ = QFileDialog.getOpenFileName(self, self.t('选择截图', 'Choose screenshot'), '',
                                               'PNG, JPEG, WebP (*.png *.jpg *.jpeg *.webp)')
        if path:
            self.add_image(path)

    def add_image(self, path):
        self._run(partial(self.client.preview, path), self.t('正在生成本地预览…', 'Preparing local preview…'),
                  partial(self._preview, path))

    def _preview(self, path, result):
        self.images.append(({'path': path, 'digest': result['digest']}, result['thumbnail']))
        self._show_images()

    def remove_image(self, index):
        self.images.pop(index)
        self._show_images()

    def _show_images(self):
        self.confirm.setChecked(False)
        if len(self.images) == 1:
            fit_dialog(self, self.width(), max(self.height(), 610))
        while self.previews.count():
            card = self.previews.takeAt(0).widget()
            card.hide()
            card.deleteLater()
        for index, (_, thumbnail) in enumerate(self.images):
            card = QWidget()
            layout = QVBoxLayout(card)
            layout.setContentsMargins(0, 0, 0, 0)
            pixmap = QPixmap()
            pixmap.loadFromData(thumbnail)
            label = QLabel()
            label.setPixmap(pixmap.scaled(110, 64, Qt.AspectRatioMode.KeepAspectRatio,
                                          Qt.TransformationMode.SmoothTransformation))
            layout.addWidget(label, alignment=Qt.AlignmentFlag.AlignHCenter)
            remove = QPushButton(self.t('移除', 'Remove'))
            remove.setAutoDefault(False)
            remove.clicked.connect(lambda checked=False, i=index: self.remove_image(i))
            layout.addWidget(remove, alignment=Qt.AlignmentFlag.AlignHCenter)
            self.previews.addWidget(card)
        self._refresh()

    def _send(self):
        if self.submission:
            self._submit()
            return
        task = partial(self.client.prepare, self.request_id, self.category.currentData(),
                       self.content.toPlainText(), self.email.text(), [item for item, _ in self.images],
                       self.confirm.isChecked(), self.token)
        self._run(task, self.t('正在准备反馈…', 'Preparing feedback…'), self._prepared)

    def _prepared(self, result):
        self.submission = result['submission']
        self._submit()

    def _submit(self):
        self._run(partial(self.client.submit, self.submission, self.token),
                  self.t('正在提交反馈…', 'Sending feedback…'), self._received)

    def _received(self, result):
        self.scroll.hide()
        self.send.hide()
        self.cancel.setText(self.t('关闭', 'Close'))
        self.status.setText(self.t('已收到反馈', 'Feedback received'))
        self.status.show()
        self.receipt.setText(result['feedback_id'])
        self.receipt.show()
        self.copy.show()
        self.setMinimumHeight(0)
        self.adjustSize()

    def _run(self, task, message, callback):
        self.busy = True
        self._refresh()
        self.status.setText(message)
        self.status.show()
        self.callback = callback
        self.worker = Worker(task)
        self.worker.signals.result.connect(self._completed)
        self.worker.signals.error.connect(self._failed)
        QThreadPool.globalInstance().start(self.worker)

    def _completed(self, result):
        if self.token.cancelled:
            return
        self.busy = False
        if 'error' in result:
            self.conflict = result['error'] == 'conflict'
            if not result['locked']:
                self.submission = None
            self.status.setText(self.t(result['zh'], result['en']))
            self._refresh()
        else:
            self.status.hide()
            self.callback(result)

    def _failed(self):
        self.busy = False
        self.status.setText(self.t('操作未完成，请重试。', 'Could not finish. Please retry.'))
        self._refresh()

    def reject(self):
        self.token.cancel()
        super().reject()
