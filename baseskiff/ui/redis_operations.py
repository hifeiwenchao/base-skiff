"""Explicit, scoped Redis analysis and frozen batch previews.

All network work uses the owner's asynchronous submitter and task registry. Closing
cancels analysis; writes retain their task and finish with per-key results.
"""
import json
from functools import partial

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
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

from baseskiff.cancellation import CancellationToken
from baseskiff.redis_codec import json_safe, safe_text


class RedisOperationsDialog(QDialog):
    def __init__(self, service, connection, submit, parent=None, language='zh', database=None):
        super().__init__(parent)
        self.service, self.submit, self.language = service, submit, language
        self.connection_id = connection.id
        self.database = str(database if database is not None else connection.database or '0')
        self.read_only = connection.read_only
        self._closed = False
        self._busy = False
        self._writing = False
        self._generation = 0
        self._token = None
        self._items = []
        self._cursor = 0
        self._complete = True
        self._prefix = ''
        self._plan = None
        self._operation_id = None
        self.setWindowTitle(self._t('Redis 运维与批量操作', 'Redis operations') + f' — {connection.name} / DB{self.database}')
        self.resize(980, 680)
        outer = QVBoxLayout(self)
        scope = QLabel(self.windowTitle())
        scope.setTextFormat(Qt.TextFormat.PlainText)
        outer.addWidget(scope)
        self.tabs = QTabWidget()
        outer.addWidget(self.tabs)
        overview = QWidget()
        layout = QVBoxLayout(overview)
        self.refresh_button = QPushButton(self._t('刷新 INFO / Slowlog', 'Refresh INFO / Slowlog'))
        self.refresh_button.clicked.connect(self.load_overview)
        layout.addWidget(self.refresh_button)
        self.overview_text = QPlainTextEdit()
        self.overview_text.setReadOnly(True)
        layout.addWidget(self.overview_text)
        self.tabs.addTab(overview, self._t('概览', 'Overview'))
        analysis = QWidget()
        layout = QVBoxLayout(analysis)
        controls = QHBoxLayout()
        self.prefix_edit = QLineEdit()
        self.prefix_edit.setPlaceholderText(self._t('字面前缀；空白扫描整个 DB', 'Literal prefix; empty scans this DB'))
        self.prefix_edit.returnPressed.connect(self.start_analysis)
        self.scan_button = QPushButton(self._t('开始分析', 'Start analysis'))
        self.scan_button.clicked.connect(self.start_analysis)
        self.more_button = QPushButton(self._t('继续（最多 500 键）', 'Continue (up to 500 keys)'))
        self.more_button.clicked.connect(self.continue_analysis)
        for widget in (self.prefix_edit, self.scan_button, self.more_button):
            controls.addWidget(widget)
        layout.addLayout(controls)
        self.coverage = QLabel(self._t('尚未扫描；仅在点击后读取服务端。', 'Not scanned; reads start only on request.'))
        self.coverage.setWordWrap(True)
        layout.addWidget(self.coverage)
        self.keys_table = QTableWidget(0, 5)
        self.keys_table.setHorizontalHeaderLabels(self._t(['键', '类型', 'TTL (ms)', '内存 (bytes)', '长度'], ['Key', 'Type', 'TTL (ms)', 'Memory (bytes)', 'Length']))
        self.keys_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.keys_table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.keys_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.keys_table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.keys_table)
        self.export_button = QPushButton(self._t('导出选中键原始快照…', 'Export selected raw snapshots…'))
        self.export_button.clicked.connect(self.export_selected)
        layout.addWidget(self.export_button)
        self.tabs.addTab(analysis, self._t('键与内存分析', 'Key / memory analysis'))
        slowlog = QWidget()
        layout = QVBoxLayout(slowlog)
        layout.addWidget(QLabel(self._t('Slowlog 可能包含命令参数；权限错误单独显示。', 'Slowlog may include command arguments; permission errors appear separately.')))
        self.slowlog_text = QPlainTextEdit()
        self.slowlog_text.setReadOnly(True)
        layout.addWidget(self.slowlog_text)
        self.tabs.addTab(slowlog, 'Slowlog')
        batch = QWidget()
        layout = QVBoxLayout(batch)
        notice = QLabel(self._t('仅处理分析表中选中的已加载键。先预览冻结目标，再确认执行；中断不会撤销已完成项。', 'Only selected loaded keys are targeted. Preview freezes targets before confirmation. Cancellation does not undo completed items.'))
        notice.setWordWrap(True)
        layout.addWidget(notice)
        controls = QHBoxLayout()
        self.action_combo = QComboBox()
        for text, value in [(self._t('修改 TTL', 'Set TTL'), 'ttl'), (self._t('重命名：添加前缀', 'Rename: prepend prefix'), 'rename'), (self._t('删除', 'Delete'), 'delete')]:
            self.action_combo.addItem(text, value)
        self.ttl_seconds = QSpinBox()
        self.ttl_seconds.setRange(1, 2147483647)
        self.ttl_seconds.setValue(3600)
        self.ttl_seconds.setSuffix(' s')
        self.persist_check = QCheckBox(self._t('移除过期时间', 'Remove expiry'))
        self.rename_prefix = QLineEdit()
        self.rename_prefix.setPlaceholderText(self._t('重命名前缀', 'Rename prefix'))
        self.backup_check = QCheckBox(self._t('删除前快照（用于尝试恢复）', 'Snapshot before delete (for recovery attempt)'))
        for widget in (self.action_combo, self.ttl_seconds, self.persist_check, self.rename_prefix):
            controls.addWidget(widget)
        layout.addLayout(controls)
        layout.addWidget(self.backup_check)
        self.preview_button = QPushButton(self._t('预览选中键', 'Preview selected keys'))
        self.preview_button.clicked.connect(self.preview_batch)
        self.apply_button = QPushButton(self._t('确认并执行…', 'Confirm and execute…'))
        self.apply_button.clicked.connect(self.apply_batch)
        self.undo_button = QPushButton(self._t('尝试补偿上次操作…', 'Attempt compensation…'))
        self.undo_button.clicked.connect(self.compensate)
        controls = QHBoxLayout()
        for widget in (self.preview_button, self.apply_button, self.undo_button):
            controls.addWidget(widget)
        layout.addLayout(controls)
        self.batch_text = QPlainTextEdit()
        self.batch_text.setReadOnly(True)
        layout.addWidget(self.batch_text)
        self.tabs.addTab(batch, self._t('批量操作', 'Batch operations'))
        self.status = QLabel('')
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        outer.addWidget(self.status)
        controls = QHBoxLayout()
        self.cancel_button = QPushButton(self._t('中断当前任务', 'Cancel current task'))
        self.cancel_button.clicked.connect(self.cancel_current)
        close = QPushButton(self._t('关闭', 'Close'))
        close.clicked.connect(self.reject)
        controls.addWidget(self.cancel_button)
        controls.addWidget(close)
        outer.addLayout(controls)
        self.action_combo.currentIndexChanged.connect(self.invalidate_plan)
        self.ttl_seconds.valueChanged.connect(self.invalidate_plan)
        self.persist_check.toggled.connect(self.invalidate_plan)
        self.rename_prefix.textChanged.connect(self.invalidate_plan)
        self.backup_check.toggled.connect(self.invalidate_plan)
        self._update_controls()

    def _t(self, zh, en):
        return zh if self.language == 'zh' else en

    @staticmethod
    def _json(value):
        return json.dumps(json_safe(value), ensure_ascii=False, indent=2, default=str)

    def _update_controls(self):
        for widget in (self.scan_button, self.refresh_button, self.export_button):
            widget.setEnabled(not self._busy)
        self.more_button.setEnabled(not self._busy and not self._complete)
        self.preview_button.setEnabled(not self._busy and not self.read_only)
        self.apply_button.setEnabled(not self._busy and not self.read_only and self._plan is not None)
        self.undo_button.setEnabled(not self._busy and not self.read_only and self._operation_id is not None)
        self.cancel_button.setEnabled(self._busy and self._token is not None)

    def _run(self, name, args=(), callback=None, *, writing=False, cancellable=False, **kwargs):
        if self._busy or self._closed:
            return
        self._busy, self._writing = True, writing
        self._generation += 1
        generation = self._generation
        self._token = CancellationToken() if cancellable else None
        token = self._token
        if token is not None:
            kwargs['cancel_token'] = token
        kwargs['database'] = self.database
        self._update_controls()
        self.status.setText(self._t('正在处理…', 'Working…'))
        def finish(value=None, error=None):
            if generation != self._generation:
                return
            self._busy, self._writing, self._token = False, False, None
            if self._closed or (token and token.cancelled and not writing):
                self._update_controls()
                return
            self.status.setText(error or self._t('任务已完成。', 'Task finished.'))
            if not error and callback:
                callback(value)
            self._update_controls()
        function = partial(getattr(self.service, name), self.connection_id, *args, **kwargs)
        self.submit(function, lambda value: finish(value), lambda error: finish(error=error))

    def load_overview(self):
        def loaded(value):
            self.overview_text.setPlainText(self._json({'sections': value.get('sections', {}), 'errors': value.get('errors', {})}))
            self.slowlog_text.setPlainText(self._json(value.get('slowlog', [])))
        self._run('redis_overview', callback=loaded, slowlog_limit=100)

    def start_analysis(self):
        if self._busy:
            return
        self._items, self._cursor, self._complete = [], 0, False
        self._prefix = self.prefix_edit.text()
        self.keys_table.setRowCount(0)
        self.invalidate_plan()
        self.continue_analysis()

    def continue_analysis(self):
        if self._busy or self._complete:
            return
        def loaded(value):
            seen = {item['key'] for item in self._items}
            for item in value.get('items', []):
                if item['key'] not in seen:
                    self._items.append(item)
                    seen.add(item['key'])
            self._cursor, self._complete = value.get('cursor', 0), value.get('complete', False)
            self.keys_table.setSortingEnabled(False)
            self.keys_table.setRowCount(len(self._items))
            for row, item in enumerate(self._items):
                values = [safe_text(item['key']), item.get('kind'), item.get('ttl_ms'), item.get('memory_bytes'), item.get('length')]
                for column, cell in enumerate(values):
                    table_item = QTableWidgetItem()
                    if isinstance(cell, (int, float)):
                        table_item.setData(Qt.ItemDataRole.DisplayRole, cell)
                    else:
                        table_item.setText(self._t('未知', 'Unknown') if cell is None else str(cell))
                    table_item.setData(Qt.ItemDataRole.UserRole, item['key'])
                    self.keys_table.setItem(row, column, table_item)
            self.keys_table.setSortingEnabled(True)
            coverage = self._t('前缀 SCAN 完成（非原子快照）', 'Prefix SCAN complete (not an atomic snapshot)') if self._complete else self._t('部分扫描；未扫描数量未知', 'Partial scan; unscanned count unknown')
            self.coverage.setText(f'{coverage} · {len(self._items)} ' + self._t('个已加载键；内存为服务端采样估算值，可点击列标题排序。', 'loaded keys; memory uses server sample estimates. Click a column to sort.') + '\n' + self._json(value.get('errors', {})))
        self._run('analyze_redis_keys', callback=loaded, cancellable=True, prefix=self._prefix, cursor=self._cursor, limit=500, scan_budget=8, sample_size=5)

    def selected_keys(self):
        return [self.keys_table.item(index.row(), 0).data(Qt.ItemDataRole.UserRole)
                for index in self.keys_table.selectionModel().selectedRows()]

    def invalidate_plan(self, *_):
        self._plan = None
        self._update_controls()

    def preview_batch(self):
        if self.read_only or self._busy:
            return
        keys = self.selected_keys()
        if not keys:
            self.status.setText(self._t('请先在分析表中选择键。', 'Select keys in the analysis table first.'))
            return
        action = self.action_combo.currentData()
        options = {}
        if action == 'ttl':
            options['seconds'] = None if self.persist_check.isChecked() else self.ttl_seconds.value()
        elif action == 'delete':
            options['backup'] = self.backup_check.isChecked()
        elif action == 'rename':
            prefix = self.rename_prefix.text()
            if not prefix:
                self.status.setText(self._t('请输入非空重命名前缀。', 'Enter a nonempty rename prefix.'))
                return
            options['targets'] = [[key, prefix.encode('utf-8') + key if isinstance(key, bytes) else prefix + key] for key in keys]
        self._plan = None
        def loaded(value):
            self.batch_text.setPlainText(self._json(value))
            if value.get('writable', True) and not any(item.get('conflict') for item in value.get('items', [])):
                self._plan = value
            self.tabs.setCurrentIndex(3)
        self._run('preview_redis_batch', (keys, action), loaded, options=options)

    def _confirm(self):
        return QMessageBox.question(self, self._t('确认操作', 'Confirm operation'), self._t('执行当前冻结预览？已完成的操作不会因中断而撤销。', 'Execute this frozen preview? Cancellation does not undo completed items.') + f'\nDB{self.database}', QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes

    def _batch_done(self, value):
        self._plan = None
        self._operation_id = value.get('operation_id') if value.get('undo_available') else None
        self.batch_text.setPlainText(self._json(value))
        self.status.setText(self._t('已返回逐项结果；补偿会检查冲突，不保证撤销。', 'Per-key results returned; compensation checks conflicts and is not guaranteed.'))

    def apply_batch(self):
        if self._busy or self.read_only or self._plan is None or not self._confirm():
            return
        plan_id = self._plan['plan_id']
        self._plan = None
        self._run('apply_redis_batch', (plan_id,), self._batch_done, writing=True, cancellable=True)

    def compensate(self):
        if self._busy or self.read_only or self._operation_id is None or not self._confirm():
            return
        operation_id = self._operation_id
        self._operation_id = None
        self._run('compensate_redis_batch', (operation_id,), self._batch_done, writing=True, cancellable=True)

    def export_selected(self):
        if self._busy:
            return
        keys = self.selected_keys()
        if not keys:
            return
        destination, _ = QFileDialog.getSaveFileName(self, self._t('导出 Redis 原始快照', 'Export raw Redis snapshots'), '', 'Redis snapshots (*.ndjson)')
        if destination:
            self._run('export_redis_keys', (keys, destination), lambda value: self.status.setText(self._json(value)), cancellable=True)

    def cancel_current(self):
        if self._token:
            self._token.cancel()
            if not self._writing:
                self._generation += 1
                self._busy, self._token = False, None
                self._update_controls()
            self.status.setText(self._t('已请求中断；已完成的写入仍然有效。', 'Cancellation requested; completed writes remain applied.'))

    def reject(self):
        self._closed = True
        if not self._writing:
            self.cancel_current()
        super().reject()

    def closeEvent(self, event):
        self.reject()
        event.accept()
