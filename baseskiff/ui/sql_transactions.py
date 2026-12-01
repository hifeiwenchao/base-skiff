"""A persistent SQL session with explicit transaction and shutdown controls."""
import json
from functools import partial

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from baseskiff.cancellation import CancellationToken
from baseskiff.redis_codec import json_safe
from baseskiff.ui.editor import QueryHighlighter


class SqlTransactionDialog(QDialog):
    """Only this workspace uses its session; ordinary Console stays independent."""

    def __init__(self, service, connection, submit, parent=None, language='zh'):
        super().__init__(parent)
        self.service, self.submit, self.language = service, submit, language
        self.connection_id = connection.id
        self.session_id = None
        self.state = 'idle'
        self._busy = False
        self._token = None
        self._closing = False
        self._on_closed = None
        self.setWindowTitle(self._t('事务控制台', 'Transaction Console') + f' — {connection.name} / {connection.database or connection.path}')
        self.resize(960, 720)
        outer = QVBoxLayout(self)
        notice = QLabel(self._t('独立手动事务：不会自动提交。只允许单条查询和 DML；DDL 与普通控制台独立。参数使用驱动占位符，并以 JSON 数组绑定。', 'Independent manual transaction; never commits automatically. Single queries and DML only; DDL uses the ordinary Console. Use driver placeholders and bind values as a JSON array.'))
        notice.setWordWrap(True)
        outer.addWidget(notice)
        self.state_label = QLabel()
        outer.addWidget(self.state_label)
        controls = QHBoxLayout()
        self.begin_button = QPushButton(self._t('开始事务', 'Begin'))
        self.begin_button.clicked.connect(self.begin)
        self.commit_button = QPushButton(self._t('提交', 'Commit'))
        self.commit_button.clicked.connect(self.commit)
        self.rollback_button = QPushButton(self._t('回滚', 'Rollback'))
        self.rollback_button.clicked.connect(self.rollback)
        self.cancel_button = QPushButton(self._t('中断查询', 'Cancel query'))
        self.cancel_button.clicked.connect(self.cancel)
        for widget in (self.begin_button, self.commit_button, self.rollback_button, self.cancel_button):
            controls.addWidget(widget)
        outer.addLayout(controls)
        self.editor = QPlainTextEdit()
        self.editor.setPlaceholderText('SELECT …')
        self.highlighter = QueryHighlighter(self.editor.document())
        outer.addWidget(self.editor)
        controls = QHBoxLayout()
        controls.addWidget(QLabel(self._t('绑定参数', 'Bound parameters')))
        self.parameters = QLineEdit('[]')
        controls.addWidget(self.parameters)
        self.run_button = QPushButton(self._t('运行选区 / 全文', 'Run selection / text'))
        self.run_button.clicked.connect(self.run)
        controls.addWidget(self.run_button)
        outer.addLayout(controls)
        controls = QHBoxLayout()
        self.savepoint_name = QLineEdit()
        self.savepoint_name.setPlaceholderText(self._t('保存点名称', 'Savepoint name'))
        controls.addWidget(self.savepoint_name)
        self.savepoint_buttons = []
        for zh, en, action in [('创建保存点', 'Savepoint', 'savepoint'), ('回到保存点', 'Rollback to', 'rollback_to'), ('释放保存点', 'Release', 'release_savepoint')]:
            button = QPushButton(self._t(zh, en))
            button.clicked.connect(partial(self.savepoint, action))
            self.savepoint_buttons.append(button)
            controls.addWidget(button)
        outer.addLayout(controls)
        self.results = QTableWidget(0, 0)
        self.results.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.results.horizontalHeader().setStretchLastSection(True)
        outer.addWidget(self.results)
        self.message = QLabel('')
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        outer.addWidget(self.message)
        close = QPushButton(self._t('关闭', 'Close'))
        close.clicked.connect(self.reject)
        outer.addWidget(close)
        for keys in ('Ctrl+Return', 'Meta+Return'):
            shortcut = QShortcut(QKeySequence(keys), self)
            shortcut.activated.connect(self.run)
        self._update()

    def _t(self, zh, en):
        return zh if self.language == 'zh' else en

    def _update(self):
        names = {'idle': ('空闲', 'Idle'), 'active': ('事务活动中', 'Active transaction'),
                 'failed': ('失败，需要回滚', 'Failed; rollback required'),
                 'unknown': ('结果不明；禁止重试提交', 'Outcome unknown; do not retry commit'),
                 'disconnected': ('已断开', 'Disconnected'), 'closed': ('已关闭', 'Closed')}
        name = names.get(self.state, (self.state, self.state))[0 if self.language == 'zh' else 1]
        self.state_label.setText(self._t('状态：', 'State: ') + name + (self._t(' · 正在处理', ' · Working') if self._busy else ''))
        available = not self._busy and not self._closing
        self.begin_button.setEnabled(available and self.state == 'idle')
        self.run_button.setEnabled(available and self.state == 'active')
        self.commit_button.setEnabled(available and self.state == 'active')
        self.rollback_button.setEnabled(available and self.state in {'active', 'failed'})
        for button in self.savepoint_buttons:
            button.setEnabled(available and self.state == 'active')
        self.cancel_button.setEnabled(self._busy and self._token is not None)

    def _status(self, value):
        self.session_id = value.get('session_id', self.session_id)
        self.state = value.get('state', self.state)
        self._update()

    def _call(self, action, args=(), callback=None, *, cancellable=False, describe_error=True):
        if self._busy or self.state == 'closed':
            return
        self._busy = True
        self._token = CancellationToken() if cancellable else None
        kwargs = {'cancel_token': self._token} if self._token else {}
        self._update()
        def done(value):
            self._busy, self._token = False, None
            if callback:
                callback(value)
            else:
                self._status(value)
            self._update()
        def failed(error):
            self._busy, self._token = False, None
            self._closing = False
            self.message.setText(error)
            if self.session_id and describe_error:
                self._call('describe', (self.session_id,), self._status, describe_error=False)
            elif self.session_id:
                self.state = 'disconnected'
            self._update()
        self.submit(partial(getattr(self.service, 'sql_session_' + action), *args, **kwargs), done, failed)

    def begin(self):
        if self._busy or self.state != 'idle':
            return
        if self.session_id is None:
            def opened(value):
                self._status(value)
                self._call('begin', (self.session_id,))
            self._call('open', (self.connection_id,), opened)
        else:
            self._call('begin', (self.session_id,))

    def run(self):
        if self._busy or self.state != 'active':
            return
        query = self.editor.textCursor().selectedText().replace('\u2029', '\n') or self.editor.toPlainText()
        try:
            parameters = json.loads(self.parameters.text() or '[]')
            if not isinstance(parameters, list):
                raise ValueError(self._t('参数必须是 JSON 数组。', 'Parameters must be a JSON array.'))
        except (ValueError, TypeError) as error:
            self.message.setText(str(error))
            return
        if not query.strip():
            return
        def loaded(result):
            self.results.setColumnCount(len(result.columns))
            self.results.setHorizontalHeaderLabels(result.columns)
            self.results.setRowCount(len(result.rows))
            for row, record in enumerate(result.rows):
                for column, name in enumerate(result.columns):
                    value = record.get(name)
                    text = 'NULL' if value is None else json.dumps(json_safe(value), ensure_ascii=False, default=str) if isinstance(value, (bytes, dict, list)) else str(value)
                    self.results.setItem(row, column, QTableWidgetItem(text))
            self.message.setText(self._t('受影响：', 'Affected: ') + str(result.affected) + f' · {result.elapsed_ms:.1f} ms' + (self._t(' · 结果已截断', ' · Result truncated') if result.truncated else ''))
        # Preserve the partial's service method for the existing background task registry.
        self._busy, self._token = True, CancellationToken()
        token = self._token
        self._update()
        def done(result):
            self._busy, self._token = False, None
            loaded(result)
            self._update()
        def failed(error):
            self._busy, self._token = False, None
            self.message.setText(error)
            self._call('describe', (self.session_id,), self._status, describe_error=False)
        self.submit(partial(self.service.sql_session_execute, self.session_id, query,
                            parameters=parameters, cancel_token=token), done, failed)

    def commit(self):
        if not self._busy and self.state == 'active':
            self._call('commit', (self.session_id,))

    def rollback(self):
        if not self._busy and self.state in {'active', 'failed'}:
            self._call('rollback', (self.session_id,))

    def savepoint(self, action):
        if self._busy or self.state != 'active':
            return
        name = self.savepoint_name.text()
        if not name.strip():
            self.message.setText(self._t('请输入保存点名称。', 'Enter a savepoint name.'))
            return
        self._call(action, (self.session_id, name))

    def cancel(self):
        if self._token:
            self._token.cancel(lambda callback: self.submit(callback, lambda _: None, lambda _: None))

    def _confirm_rollback(self):
        return QMessageBox.question(self, self._t('关闭事务', 'Close transaction'), self._t('回滚未提交事务并关闭？选择取消将保留工作区。', 'Roll back the uncommitted transaction and close? Cancel keeps the workspace open.'), QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Cancel) == QMessageBox.StandardButton.Yes

    def request_close(self, on_closed=None):
        if self.state == 'closed':
            return True
        if self._busy:
            self.message.setText(self._t('请等待当前操作完成后关闭；不会终止提交。', 'Wait for the current operation before closing; a commit is never terminated.'))
            return False
        if self.state in {'active', 'failed'} and not self._confirm_rollback():
            return False
        self._on_closed = on_closed
        self._closing = True
        def closed(_=None):
            self.state = 'closed'
            self._closing = False
            super(SqlTransactionDialog, self).reject()
            if self._on_closed and self.session_id:
                QTimer.singleShot(0, self._on_closed)
        def close_session(value=None):
            if value:
                self._status(value)
            if self.session_id:
                self._call('close', (self.session_id,), closed)
            else:
                closed()
        if self.state in {'active', 'failed'}:
            self._call('rollback', (self.session_id,), close_session)
        else:
            close_session()
        return self.state == 'closed'

    def reject(self):
        self.request_close()

    def closeEvent(self, event):
        if self.request_close():
            event.accept()
        else:
            event.ignore()
