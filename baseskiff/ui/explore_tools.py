"""Desktop entry points for read-only data comparison and metadata search."""
import json

from PySide6.QtCore import QIODevice, QSaveFile, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..native.wire import encode
from .dialog_layout import fit_dialog
from .theme import STYLE

SQL_KINDS = {'SQLite', 'PostgreSQL', 'MySQL', 'Oracle'}


class ExploreToolsDialog(QDialog):
    def __init__(self, service, connections, connection_id, parent=None, language='zh', *,
                 table='', initial_mode='diff', submit=None):
        super().__init__(parent)
        self.service, self.language, self.submit = service, language, submit
        self.connection_id = connection_id
        self.report = None
        self.setWindowTitle(self.t('数据对账与元数据搜索', 'Data comparison and metadata search'))
        self.setStyleSheet(STYLE)
        fit_dialog(self, 860, 630, 510)
        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        layout.addWidget(self.output, 1)

        diff = QWidget()
        form = QFormLayout(diff)
        self.tabs.addTab(diff, self.t('数据对账', 'Data comparison'))
        self.left_table = QLineEdit(table)
        self.right_table = QLineEdit(table)
        self.target = QComboBox()
        self.target.addItem(self.t('选择连接', 'Choose a connection'), None)
        active_kind = next((connection.kind for connection in connections if connection.id == connection_id), None)
        for connection in connections:
            if connection.kind == active_kind and connection.kind in SQL_KINDS:
                self.target.addItem(connection.name, connection.id)
        form.addRow(self.t('源表', 'Source table'), self.left_table)
        form.addRow(self.t('目标连接', 'Target connection'), self.target)
        form.addRow(self.t('目标表', 'Target table'), self.right_table)
        self.filter_column, self.filter_value = QLineEdit(), QLineEdit()
        self.filter_null = QCheckBox(self.t('匹配 NULL', 'Match NULL'))
        self.filter_null.toggled.connect(self.filter_value.setDisabled)
        scope = QHBoxLayout()
        scope.addWidget(self.filter_column)
        scope.addWidget(self.filter_value)
        scope.addWidget(self.filter_null)
        self.filter_column.setPlaceholderText(self.t('列名', 'Column name'))
        self.filter_value.setPlaceholderText(self.t('精确值', 'Exact value'))
        form.addRow(self.t('可选范围', 'Optional filter'), scope)
        self.limit = QSpinBox()
        self.limit.setRange(1, 5000)
        self.limit.setValue(1000)
        form.addRow(self.t('每表行数上限', 'Row limit per table'), self.limit)
        diff_actions = QHBoxLayout()
        self.compare_button = QPushButton(self.t('比较', 'Compare'))
        self.compare_button.clicked.connect(self.compare)
        self.export_button = QPushButton(self.t('导出 JSON…', 'Export JSON…'))
        self.export_button.clicked.connect(self.export)
        self.export_button.setEnabled(False)
        diff_actions.addWidget(self.compare_button)
        diff_actions.addWidget(self.export_button)
        form.addRow(diff_actions)

        search = QWidget()
        form = QFormLayout(search)
        self.tabs.addTab(search, self.t('元数据搜索', 'Metadata search'))
        self.query = QLineEdit()
        self.query.returnPressed.connect(self.search)
        form.addRow(self.t('关键词', 'Search term'), self.query)
        self.fields = {}
        options = QHBoxLayout()
        for field, zh, en in (
            ('name', '对象名称', 'Object name'), ('column', '列名', 'Column name'),
            ('type', '列类型', 'Column type'), ('definition', '视图定义', 'View definition'),
        ):
            box = QCheckBox(self.t(zh, en))
            box.setChecked(True)
            self.fields[field] = box
            options.addWidget(box)
        form.addRow(options)
        self.search_button = QPushButton(self.t('搜索', 'Search'))
        self.search_button.clicked.connect(self.search)
        form.addRow(self.search_button)
        self.tabs.setCurrentIndex(int(initial_mode == 'search'))
        self.tabs.currentChanged.connect(self._clear)
        self._closed = False
        self.finished.connect(lambda _: setattr(self, '_closed', True))

    def t(self, zh, en):
        return zh if self.language == 'zh' else en

    def _request(self, operation, display):
        if not self.tabs.isEnabled():
            return
        self.tabs.setEnabled(False)
        self._clear()
        self.status.setText(self.t('正在读取…', 'Reading…'))

        def success(result):
            if not self._closed:
                self.tabs.setEnabled(True)
                display(result)

        def failure(error):
            if not self._closed:
                self.tabs.setEnabled(True)
                self.status.setText(str(error))

        if self.submit:
            self.submit(operation, success, failure)
        else:
            try:
                success(operation())
            except Exception as error:
                failure(error)

    def _clear(self):
        self.export_button.setEnabled(False)
        self.report = None
        self.output.clear()
        self.status.clear()

    def compare(self):
        target = self.target.currentData()
        left, right = self.left_table.text().strip(), self.right_table.text().strip()
        if not left or not right or target is None:
            self.status.setText(self.t('请选择连接并填写两张表名。', 'Choose a connection and enter both tables.'))
            return
        filter_column = self.filter_column.text().strip()
        filter_value = None if self.filter_null.isChecked() else self.filter_value.text()
        filters = {filter_column: filter_value} if filter_column else None
        limit = self.limit.value()
        self._request(lambda: self.service.table_data_diff(
            self.connection_id, left, target, right, filters=filters, limit=limit), self._display_diff)

    def _display_diff(self, result):
        self.report = result
        self.export_button.setEnabled(True)
        summary = result['summary']
        self.status.setText(self.t(
            '仅源端 {left_only} · 仅目标端 {right_only} · 已更改 {changed} · 相同 {equal}',
            'Source only {left_only} · Target only {right_only} · Changed {changed} · Equal {equal}',
        ).format(**summary))
        self.output.setPlainText(json.dumps(encode(result['rows']), ensure_ascii=False, indent=2))

    def search(self):
        query = self.query.text().strip()
        fields = [key for key, box in self.fields.items() if box.isChecked()]
        if not query or not fields:
            self.status.setText(self.t('输入关键词并勾选至少一个字段。', 'Enter a search term and choose at least one field.'))
            return
        self._request(lambda: self.service.metadata_search(
            self.connection_id, query, fields=fields), self._display_search)

    def _display_search(self, result):
        count = len(result['rows'])
        status = self.t(f'{count} 项匹配', f'{count} matches')
        if result['truncated']:
            status += self.t(' · 结果受目录或条数上限限制', ' · Results limited by catalog or result bounds')
        self.status.setText(status)
        self.output.setPlainText(json.dumps(result['rows'], ensure_ascii=False, indent=2))

    def export(self):
        if self.report is None:
            return
        path, _ = QFileDialog.getSaveFileName(self, self.t('导出差异', 'Export differences'),
                                              'data-diff.json', 'JSON (*.json)')
        if path:
            output = QSaveFile(path)
            payload = json.dumps(encode(self.report), ensure_ascii=False, indent=2).encode('utf-8')
            if not output.open(QIODevice.OpenModeFlag.WriteOnly) or output.write(payload) != len(payload) or not output.commit():
                self.status.setText(output.errorString())


class RelatedRowsDialog(QDialog):
    def __init__(self, service, connection_id, table, row, parent=None, language='zh', *, submit=None):
        super().__init__(parent)
        self.service, self.language, self.submit = service, language, submit
        self._closed = False
        self.finished.connect(lambda _: setattr(self, '_closed', True))
        self.setStyleSheet(STYLE)
        self.setWindowTitle(self.t('外键关联记录', 'Foreign-key related rows'))
        fit_dialog(self, 850, 560, 480)
        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        self.links = QComboBox()
        self.open_button = QPushButton(self.t('查看关联记录', 'Show related rows'))
        self.open_button.clicked.connect(self.open_link)
        self.open_button.setEnabled(False)
        controls.addWidget(self.links, 1)
        controls.addWidget(self.open_button)
        layout.addLayout(controls)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.results = QTableWidget()
        self.results.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.results, 1)
        self.connection_id = connection_id
        self._read(lambda: service.row_links(connection_id, table, row), self._show_links)

    def t(self, zh, en):
        return zh if self.language == 'zh' else en

    def _read(self, operation, callback):
        self.open_button.setEnabled(False)
        self.links.setEnabled(False)
        self.status.setText(self.t('正在读取…', 'Reading…'))

        def finished(result):
            if not self._closed:
                self.open_button.setEnabled(bool(self.links.count()))
                self.links.setEnabled(True)
                callback(result)

        if self.submit:
            self.submit(operation, finished, lambda error: finished(str(error)))
        else:
            try:
                finished(operation())
            except Exception as error:
                finished(str(error))

    def _show_links(self, result):
        if isinstance(result, str):
            self.status.setText(result)
            return
        for link in result['links']:
            direction = (self.t('此行引用', 'References') if link['direction'] == 'outgoing'
                         else self.t('引用此行', 'Referenced by'))
            label = f'{direction} · {link["table"]} ({", ".join(link["filters"])}) · {link["name"]}'
            self.links.addItem(label, link)
        self.open_button.setEnabled(bool(self.links.count()))
        if result['truncated']:
            self.status.setText(self.t('外键目录达到扫描上限。', 'The foreign-key catalog reached its scan limit.'))
        elif not self.links.count():
            self.status.setText(self.t('此行没有可查看的外键关联。', 'This row has no available foreign-key relationships.'))
        else:
            self.status.clear()

    def open_link(self):
        link = self.links.currentData()
        if link is None:
            return
        self.results.clear()
        self.results.setRowCount(0)
        self._read(lambda: self.service.linked_rows(self.connection_id, link['table'], link['filters']),
                   self._show_rows)

    def _show_rows(self, result):
        if isinstance(result, str):
            self.status.setText(result)
            return
        self.results.setColumnCount(len(result.columns))
        self.results.setHorizontalHeaderLabels(result.columns)
        self.results.setRowCount(len(result.rows))
        for index, row in enumerate(result.rows):
            for position, column in enumerate(result.columns):
                value = row.get(column)
                self.results.setItem(index, position, QTableWidgetItem('NULL' if value is None else str(value)))
        count = len(result.rows)
        message = self.t(f'{count} 条关联记录', f'{count} related rows')
        if result.truncated:
            message += self.t(' · 已达到显示上限', ' · Display limit reached')
        self.status.setText(message)
