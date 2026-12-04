"""Scoped Redis topology, bounded Pub/Sub and explicit Stream administration."""
import base64
import json
from collections import deque
from functools import partial
from itertools import islice

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from baseskiff.redis_codec import json_safe


class RedisLiveDialog(QDialog):
    MAX_MESSAGES = 1000
    MAX_MESSAGE_BYTES = 16 * 1024 * 1024
    STREAM_WRITES = {'add', 'delete', 'trim', 'ack', 'claim', 'groupcreate', 'groupdelete'}

    def __init__(self, service, connection, submit, parent=None, language='zh', database=None):
        super().__init__(parent)
        self.service, self.submit, self.language = service, submit, language
        self.connection_id = connection.id
        self.database = str(database if database is not None else connection.database or '0')
        self.read_only = connection.read_only
        self.session_id = None
        self._busy = self._polling = self._stopping = self._closing = self._closed = False
        self._subscribed = False
        self._subscription_state = 'none'
        self._generation = 0
        self._messages = deque()
        self._buffer_bytes = self._display_dropped = 0
        self._server_dropped = self._archive_dropped = 0
        self._on_closed = None
        self._notify_closed = False
        self._range_next = None
        self.setWindowTitle(self._t('Redis 拓扑 / 消息 / Stream', 'Redis topology / messages / Stream') + f' — {connection.name} / DB{self.database}')
        self.resize(1020, 760)
        outer = QVBoxLayout(self)
        scope = QLabel(self.windowTitle())
        scope.setTextFormat(Qt.TextFormat.PlainText)
        outer.addWidget(scope)
        self.tabs = QTabWidget()
        outer.addWidget(self.tabs)
        page = QWidget()
        layout = QVBoxLayout(page)
        self.topology_button = QPushButton(self._t('刷新拓扑', 'Refresh topology'))
        self.topology_button.clicked.connect(self.refresh_topology)
        layout.addWidget(self.topology_button)
        self.topology_text = QPlainTextEdit()
        self.topology_text.setReadOnly(True)
        layout.addWidget(self.topology_text)
        self.tabs.addTab(page, self._t('拓扑', 'Topology'))
        self._build_pubsub()
        self._build_stream()
        self.message = QLabel('')
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        outer.addWidget(self.message)
        close = QPushButton(self._t('关闭并停止订阅', 'Close and stop subscription'))
        close.clicked.connect(self.reject)
        outer.addWidget(close)
        self.poll_timer = QTimer(self)
        self.poll_timer.setInterval(500)
        self.poll_timer.timeout.connect(self.poll)
        self._update()

    def _t(self, zh, en):
        return zh if self.language == 'zh' else en

    @staticmethod
    def _json(value):
        return json.dumps(json_safe(value), ensure_ascii=False, indent=2, default=str)

    def _build_pubsub(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        controls = QHBoxLayout()
        self.channels_edit = QPlainTextEdit()
        self.channels_edit.setMaximumHeight(70)
        self.channels_edit.setPlaceholderText(self._t('频道：每行一个（保留空格）', 'Channels: one per line (spaces preserved)'))
        self.patterns_edit = QPlainTextEdit()
        self.patterns_edit.setMaximumHeight(70)
        self.patterns_edit.setPlaceholderText(self._t('模式：每行一个', 'Patterns: one per line'))
        controls.addWidget(self.channels_edit)
        controls.addWidget(self.patterns_edit)
        layout.addLayout(controls)
        controls = QHBoxLayout()
        self.subscribe_button = QPushButton(self._t('订阅', 'Subscribe'))
        self.subscribe_button.clicked.connect(self.subscribe)
        self.stop_button = QPushButton(self._t('停止', 'Stop'))
        self.stop_button.clicked.connect(self.stop)
        self.pause_check = QCheckBox(self._t('暂停显示（仍在接收）', 'Pause display (receiving continues)'))
        self.pause_check.toggled.connect(self._pause_changed)
        self.export_button = QPushButton(self._t('导出最近消息…', 'Export recent messages…'))
        self.export_button.clicked.connect(self.export_messages)
        for widget in (self.subscribe_button, self.stop_button, self.pause_check, self.export_button):
            controls.addWidget(widget)
        layout.addLayout(controls)
        self.subscription_status = QLabel(self._t('尚未订阅', 'Not subscribed'))
        self.subscription_status.setWordWrap(True)
        self.subscription_status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.subscription_status)
        self.messages_table = QTableWidget(0, 4)
        self.messages_table.setHorizontalHeaderLabels(self._t(['频道', '模式', '数据', '接收时间 (ms)'], ['Channel', 'Pattern', 'Data', 'Received (ms)']))
        self.messages_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.messages_table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.messages_table)
        bounded = QLabel(self._t('仅保留最近 1,000 条 / 16 MiB；单元格最多显示 2,000 字符。导出为有界消息归档，保留原始字节。', 'Retains the latest 1,000 messages / 16 MiB; cells show up to 2,000 characters. Export preserves original bytes from the bounded archive.'))
        bounded.setWordWrap(True)
        layout.addWidget(bounded)
        controls = QHBoxLayout()
        self.publish_channel = QLineEdit()
        self.publish_channel.setPlaceholderText(self._t('发布频道', 'Publish channel'))
        self.publish_message = QLineEdit()
        self.publish_message.setPlaceholderText(self._t('消息原文', 'Message text'))
        self.publish_base64 = QCheckBox(self._t('消息为 Base64', 'Base64 message'))
        self.publish_button = QPushButton(self._t('发布…', 'Publish…'))
        self.publish_button.clicked.connect(self.publish)
        for widget in (self.publish_channel, self.publish_message, self.publish_base64, self.publish_button):
            controls.addWidget(widget)
        layout.addLayout(controls)
        self.tabs.addTab(page, 'Pub/Sub')

    def _spin(self, value, minimum=0, maximum=2147483647):
        widget = QSpinBox()
        widget.setRange(minimum, maximum)
        widget.setValue(value)
        return widget

    def _build_stream(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        controls = QHBoxLayout()
        self.stream_key = QLineEdit()
        self.stream_key.setPlaceholderText(self._t('完整 Stream 键', 'Complete Stream key'))
        self.stream_key_base64 = QCheckBox(self._t('键为 Base64', 'Base64 key'))
        self.stream_operation = QComboBox()
        for zh, en, operation in [('读取范围', 'Read range', 'range'), ('信息', 'Info', 'info'),
                ('消费组', 'Groups', 'groups'), ('消费者', 'Consumers', 'consumers'),
                ('待确认', 'Pending', 'pending'), ('添加消息', 'Add message', 'add'),
                ('删除消息', 'Delete messages', 'delete'), ('裁剪', 'Trim', 'trim'),
                ('确认消息', 'Acknowledge', 'ack'), ('认领消息', 'Claim', 'claim'),
                ('创建消费组', 'Create group', 'groupcreate'), ('删除消费组', 'Delete group', 'groupdelete')]:
            self.stream_operation.addItem(self._t(zh, en), operation)
        self.stream_operation.currentIndexChanged.connect(self._update)
        self.stream_run_button = QPushButton(self._t('执行', 'Execute'))
        self.stream_run_button.clicked.connect(self.run_stream)
        self.stream_next_button = QPushButton(self._t('下一页', 'Next page'))
        self.stream_next_button.clicked.connect(self.next_stream_page)
        for widget in (self.stream_key, self.stream_key_base64, self.stream_operation, self.stream_run_button, self.stream_next_button):
            controls.addWidget(widget)
        layout.addLayout(controls)
        form = QFormLayout()
        self.stream_group = QLineEdit()
        self.stream_consumer = QLineEdit()
        self.stream_ids = QLineEdit()
        self.stream_ids.setPlaceholderText(self._t('多个 ID 用空格分隔', 'Separate message IDs with spaces'))
        self.stream_id = QLineEdit()
        self.stream_id.setPlaceholderText(self._t('XADD 默认 *；创建消费组默认 $', 'XADD defaults to *; create group defaults to $'))
        self.stream_min = QLineEdit('-')
        self.stream_max = QLineEdit('+')
        self.stream_count = self._spin(100, 1, 1000)
        self.stream_idle = self._spin(60000)
        self.stream_maxlen = self._spin(1000)
        self.stream_reverse = QCheckBox(self._t('反向读取', 'Reverse'))
        self.stream_detail = QCheckBox(self._t('Pending 明细', 'Pending details'))
        self.stream_mkstream = QCheckBox(self._t('创建 Stream（MKSTREAM）', 'Create Stream (MKSTREAM)'))
        self.stream_approximate = QCheckBox(self._t('近似裁剪', 'Approximate trim'))
        for zh, en, field in [('消费组', 'Group', self.stream_group), ('消费者', 'Consumer', self.stream_consumer),
                ('消息 ID 列表', 'Message IDs', self.stream_ids), ('新增 / 消费组 ID', 'Add / group ID', self.stream_id)]:
            form.addRow(self._t(zh, en), field)
        controls = QHBoxLayout()
        for field in (self.stream_min, self.stream_max, self.stream_count, self.stream_reverse):
            controls.addWidget(field)
        form.addRow(self._t('范围起止 / 条数', 'Range start / end / count'), controls)
        controls = QHBoxLayout()
        controls.addWidget(self.stream_idle)
        controls.addWidget(self.stream_maxlen)
        form.addRow(self._t('最小空闲毫秒 / 最大长度', 'Minimum idle ms / maximum length'), controls)
        controls = QHBoxLayout()
        for field in (self.stream_detail, self.stream_mkstream, self.stream_approximate):
            controls.addWidget(field)
        form.addRow('', controls)
        layout.addLayout(form)
        self.stream_fields = QPlainTextEdit('{}')
        self.stream_fields.setMaximumHeight(85)
        self.stream_fields.setPlaceholderText('{"field":"text", "binary":{"base64":"/w=="}}')
        layout.addWidget(QLabel(self._t('XADD 字段：JSON 对象；值为文本或 {"base64":"…"}。字段名称按字面保留。也支持 [[字段, 值]] 二进制字段列表。', 'XADD fields: JSON object; values are text or {"base64":"…"}. Field names stay literal. [[field, value]] pairs also support binary field names.')))
        layout.addWidget(self.stream_fields)
        self.stream_result = QPlainTextEdit()
        self.stream_result.setReadOnly(True)
        layout.addWidget(self.stream_result)
        self.tabs.addTab(page, 'Stream')

    def _update(self, *_):
        if not hasattr(self, 'publish_button') or not hasattr(self, 'stream_run_button'):
            return
        free = not (self._busy or self._closing or self._closed)
        self.topology_button.setEnabled(free)
        self.subscribe_button.setEnabled(free and not self._subscribed and not self._stopping)
        self.stop_button.setEnabled(not self._closed and self.session_id is not None and self._subscription_state in {'subscribed', 'starting', 'stopping'} and not self._stopping)
        self.export_button.setEnabled(free and self.session_id is not None)
        self.publish_button.setEnabled(free and not self.read_only)
        self.stream_run_button.setEnabled(free and not (self.read_only and self.stream_operation.currentData() in self.STREAM_WRITES))
        self.stream_next_button.setEnabled(free and self._range_next is not None)

    def _call(self, method, arguments=(), callback=None, **kwargs):
        if self._busy or self._closed or self._closing:
            return
        self._busy = True
        self._update()
        def done(value):
            self._busy = False
            if callback:
                callback(value)
            self._update()
            if self._closing:
                self._finish_close()
        def failed(error):
            self._busy = False
            self.message.setText(error)
            self._update()
            if self._closing:
                self._finish_close()
        self.submit(partial(getattr(self.service, method), *arguments, **kwargs), done, failed)

    def refresh_topology(self):
        self._call('redis_topology', (self.connection_id,), lambda result: self.topology_text.setPlainText(self._json(result)), database=self.database)

    def subscribe(self):
        if self._subscribed or self._busy or self._closed or self._closing:
            return
        channels = [line for line in self.channels_edit.toPlainText().splitlines() if line]
        patterns = [line for line in self.patterns_edit.toPlainText().splitlines() if line]
        if not channels and not patterns:
            self.message.setText(self._t('请输入频道或模式。', 'Enter channels or patterns.'))
            return
        self._generation += 1
        self._polling = False
        self._messages.clear()
        self._buffer_bytes = self._display_dropped = self._server_dropped = self._archive_dropped = 0
        self._render_messages()
        def opened(result):
            self.session_id = result['session_id']
            self._subscription_state = result.get('state', '')
            self._subscribed = result.get('state') in {'subscribed', 'starting'}
            self.subscription_status.setText(result.get('state', ''))
            if not self._closing and self._subscribed:
                self.poll_timer.start()
        self._call('redis_subscribe', (self.connection_id, channels, patterns), opened, database=self.database)

    def poll(self):
        if self._polling or not self._subscribed or self._stopping or self._closing or self._closed:
            return
        self._polling = True
        generation, session_id = self._generation, self.session_id
        def done(result):
            if self._closed or self._closing or generation != self._generation or session_id != self.session_id:
                return
            self._polling = False
            if result.get('session_id') != session_id:
                return
            evicted = 0
            for message in result.get('messages', []):
                size = self._message_size(message)
                if size > self.MAX_MESSAGE_BYTES:
                    self._display_dropped += 1
                    continue
                while self._messages and (len(self._messages) >= self.MAX_MESSAGES or self._buffer_bytes + size > self.MAX_MESSAGE_BYTES):
                    self._buffer_bytes -= self._message_size(self._messages.popleft())
                    self._display_dropped += 1
                    evicted += 1
                self._messages.append(message)
                self._buffer_bytes += size
            self._server_dropped = result.get('dropped', 0)
            self._archive_dropped = result.get('archive_dropped', 0)
            self._subscription_state = result.get('state', '')
            self.subscription_status.setText(f"{result.get('state', '')} · " + self._t('服务端队列丢弃 / 显示淘汰 / 归档淘汰：', 'Receive queue drops / display evictions / archive evictions: ') + f'{self._server_dropped} / {self._display_dropped} / {self._archive_dropped}' + ('\n' + result['error'] if result.get('error') else ''))
            if not self.pause_check.isChecked():
                self._render_messages(evicted)
            if result.get('state') in {'stopped', 'failed'}:
                self._subscribed = False
                self.poll_timer.stop()
            self._update()
        def failed(error):
            if generation == self._generation and not self._closed and not self._closing:
                self._polling = False
                self.message.setText(error)
                self.poll_timer.stop()
        self.submit(partial(self.service.redis_poll, session_id, limit=500, timeout=0), done, failed)

    @staticmethod
    def _message_size(message):
        return 256 + sum(len(value.encode('utf-8')) if isinstance(value, str) else len(value) if isinstance(value, bytes) else 0 for key, value in message.items() if key in {'data', 'channel', 'pattern'})

    def _render_messages(self, evicted=None):
        if evicted is None:
            self.messages_table.setRowCount(0)
        else:
            for _ in range(min(evicted, self.messages_table.rowCount())):
                self.messages_table.removeRow(0)
        first_new_row = self.messages_table.rowCount()
        if first_new_row == len(self._messages):
            return
        self.messages_table.setRowCount(len(self._messages))
        for row, message in enumerate(islice(self._messages, first_new_row, None), first_new_row):
            for column, field in enumerate(('channel', 'pattern', 'data', 'received_at_ms')):
                text = self._json(message.get(field))
                self.messages_table.setItem(row, column, QTableWidgetItem(text[:2000] + ('…' if len(text) > 2000 else '')))

    def _pause_changed(self, paused):
        if not paused:
            self._render_messages()

    def stop(self):
        if self._stopping or not self.session_id or self._closed:
            return
        self._generation += 1
        self._subscribed = False
        self.poll_timer.stop()
        self._stopping = True
        session_id = self.session_id
        self._update()
        def done(result):
            if session_id != self.session_id:
                return
            self._stopping = False
            self._subscription_state = result.get('state', '')
            self.subscription_status.setText(result.get('state', ''))
            if result.get('state') not in {'stopped', 'failed'}:
                self._stopping = True
                def retry_stop():
                    self._stopping = False
                    self.stop()
                QTimer.singleShot(500, retry_stop)
            elif self._closing:
                self._finish_close()
            self._update()
        def failed(error):
            self._stopping = False
            self._closing = False
            self.message.setText(error)
            self._update()
        self.submit(partial(self.service.redis_stop, session_id), done, failed)

    def _confirm_write(self, operation, key):
        return QMessageBox.question(self, self._t('确认写入', 'Confirm write'), f'{operation} · DB{self.database}\n{key}', QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Cancel) == QMessageBox.StandardButton.Yes

    @staticmethod
    def _binary(value):
        if isinstance(value, str):
            return value
        if isinstance(value, dict) and set(value) == {'base64'} and isinstance(value['base64'], str):
            return base64.b64decode(value['base64'], validate=True)
        raise ValueError('Values must be text or {"base64":"…"}.')

    def publish(self):
        if self.read_only or self._busy or self._closing or self._closed:
            return
        try:
            channel = self.publish_channel.text()
            message = base64.b64decode(self.publish_message.text(), validate=True) if self.publish_base64.isChecked() else self.publish_message.text()
            if not channel:
                raise ValueError(self._t('请输入发布频道。', 'Enter a publish channel.'))
        except ValueError as error:
            self.message.setText(str(error))
            return
        if self._confirm_write('PUBLISH', channel):
            self._call('redis_publish', (self.connection_id, channel, message), lambda result: self.message.setText(self._json(result)), database=self.database)

    def export_messages(self):
        if self.session_id is None or self._busy:
            return
        destination, _ = QFileDialog.getSaveFileName(self, self._t('导出最近消息', 'Export recent messages'), 'redis-messages.ndjson', 'NDJSON (*.ndjson)')
        if destination:
            self._call('redis_export_messages', (self.session_id, destination), lambda result: self.message.setText(self._json(result)))

    def _stream_args(self, operation):
        result = {'count': self.stream_count.value()}
        if operation in {'range', 'pending'}:
            result.update(min=self.stream_min.text(), max=self.stream_max.text(), reverse=self.stream_reverse.isChecked())
        if operation in {'consumers', 'pending', 'ack', 'claim', 'groupcreate', 'groupdelete'}:
            result['group'] = self.stream_group.text()
            if not result['group']:
                raise ValueError(self._t('请输入消费组。', 'Enter a consumer group.'))
        if operation in {'consumers', 'claim'}:
            result['consumer'] = self.stream_consumer.text()
        if operation == 'pending':
            result['detail'] = self.stream_detail.isChecked()
            if self.stream_consumer.text():
                result['consumer'] = self.stream_consumer.text()
        if operation in {'delete', 'ack', 'claim'}:
            result['ids'] = self.stream_ids.text().split()
        if operation == 'claim':
            result['min_idle_ms'] = self.stream_idle.value()
        if operation == 'trim':
            result.update(maxlen=self.stream_maxlen.value(), approximate=self.stream_approximate.isChecked())
        if operation in {'add', 'groupcreate'}:
            result['id'] = self.stream_id.text() or ('*' if operation == 'add' else '$')
        if operation == 'groupcreate':
            result['mkstream'] = self.stream_mkstream.isChecked()
        if operation == 'add':
            value = json.loads(self.stream_fields.toPlainText())
            pairs = value.items() if isinstance(value, dict) else value
            if not isinstance(value, (dict, list)):
                raise ValueError(self._t('字段必须是 JSON 对象或二元组列表。', 'Fields must be a JSON object or pair list.'))
            fields = {}
            for pair in pairs:
                if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                    raise ValueError('Each field needs a name and value.')
                key, field = map(self._binary, pair)
                if key in fields:
                    raise ValueError('Duplicate Stream fields are not allowed.')
                fields[key] = field
            result['fields'] = fields
        return result

    def run_stream(self):
        operation = self.stream_operation.currentData()
        if self._busy or self._closing or self._closed or self.read_only and operation in self.STREAM_WRITES:
            return
        try:
            key = base64.b64decode(self.stream_key.text(), validate=True) if self.stream_key_base64.isChecked() else self.stream_key.text()
            if not key:
                raise ValueError(self._t('请输入 Stream 键。', 'Enter a Stream key.'))
            args = self._stream_args(operation)
        except (ValueError, TypeError) as error:
            self.message.setText(str(error))
            return
        if operation in self.STREAM_WRITES and not self._confirm_write(operation.upper(), self.stream_key.text()):
            return
        self._range_next = None
        self._call('redis_stream', (self.connection_id, key, operation),
                   lambda result: self._stream_loaded(key, operation, args, result), args=args, database=self.database)

    def _stream_loaded(self, key, operation, args, result):
        self.stream_result.setPlainText(self._json(result))
        self._range_next = None
        rows = result.get('result')
        if operation == 'range' and isinstance(rows, list) and len(rows) == args['count']:
            try:
                identifier = rows[-1][0]
                if isinstance(identifier, bytes):
                    identifier = identifier.decode('ascii')
                milliseconds, sequence = map(int, identifier.split('-'))
                if args.get('reverse'):
                    if sequence == 0:
                        milliseconds, sequence = milliseconds - 1, 2**64 - 1
                    else:
                        sequence -= 1
                    bound = 'max'
                else:
                    if sequence == 2**64 - 1:
                        milliseconds, sequence = milliseconds + 1, 0
                    else:
                        sequence += 1
                    bound = 'min'
                if 0 <= milliseconds < 2**64:
                    self._range_next = (key, dict(args, **{bound: f'{milliseconds}-{sequence}'}))
            except (ValueError, TypeError, IndexError, AttributeError):
                pass
        self._update()

    def next_stream_page(self):
        if self._range_next is None or self._busy or self._closed or self._closing:
            return
        key, args = self._range_next
        self._range_next = None
        self._call('redis_stream', (self.connection_id, key, 'range'),
                   lambda result: self._stream_loaded(key, 'range', args, result), args=args, database=self.database)

    def request_close(self, on_closed=None):
        if self._closed:
            return True
        self._closing = True
        self._notify_closed = self._notify_closed or self._busy or self.session_id is not None
        self._on_closed = on_closed or self._on_closed
        self.poll_timer.stop()
        self._update()
        self._finish_close()
        return self._closed

    def _finish_close(self):
        if self._busy or self._stopping:
            return
        if self.session_id and self._subscription_state not in {'stopped', 'failed'}:
            self.stop()
            return
        self._closed = True
        self._generation += 1
        super().reject()
        if self._on_closed and self._notify_closed:
            QTimer.singleShot(0, self._on_closed)

    def reject(self):
        self.request_close()

    def closeEvent(self, event):
        if self.request_close():
            event.accept()
        else:
            event.ignore()
