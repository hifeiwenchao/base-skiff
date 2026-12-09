"""Keyboard navigation across workspaces and the saved SQL library."""
import json
import uuid
from dataclasses import replace
from functools import partial

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from ..sql_favorites import SQL_ENGINES


class CommandPalette(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.t = window.t
        self.setWindowTitle(self.t('命令面板', 'Command palette'))
        self.resize(700, 500)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.local = []
        self.remote = []
        self.favorites = []
        self.actions = []
        self.search_generation = 0
        self.closed = False
        self.finished.connect(self.invalidate)
        layout = QVBoxLayout(self)
        self.search = QLineEdit(placeholderText=self.t('搜索连接、对象、标签页、SQL 收藏', 'Search connections, objects, tabs, SQL favorites'))
        self.search.textChanged.connect(self.render)
        self.search.returnPressed.connect(self.open_selected)
        self.search.installEventFilter(self)
        layout.addWidget(self.search)
        scopes = QHBoxLayout()
        self.scope = QComboBox()
        self.scope.addItem(self.t('选择搜索范围', 'Choose search scope'), None)
        for connection in window.connections:
            scope_name = connection.name
            if connection.kind == 'Redis':
                scope_name += f' · DB{connection.database or 0}'
            self.scope.addItem(scope_name, connection)
            if (window.current_connection and window.current_connection.kind == 'Redis'
                    and window.current_connection.id == connection.id
                    and str(window.current_connection.database or 0) != str(connection.database or 0)):
                self.scope.addItem(f'{connection.name} · DB{window.current_connection.database or 0}',
                                   window.current_connection)
        self.scope.currentIndexChanged.connect(self.scope_changed)
        scopes.addWidget(self.scope, 1)
        self.database = QSpinBox()
        self.database.setRange(0, 65535)
        self.database.setPrefix('DB ')
        self.database.setAccessibleName(self.t('Redis 数据库编号', 'Redis database index'))
        self.database.valueChanged.connect(self.invalidate_search)
        self.database.hide()
        scopes.addWidget(self.database)
        self.redis_mode = QComboBox()
        self.redis_mode.addItem(self.t('前缀', 'Prefix'), 'prefix')
        self.redis_mode.addItem(self.t('精确', 'Exact'), 'exact')
        self.redis_mode.currentIndexChanged.connect(self.invalidate_search)
        self.redis_mode.hide()
        scopes.addWidget(self.redis_mode)
        self.remote_button = QPushButton(self.t('搜索数据库对象', 'Search database objects'), autoDefault=False)
        self.remote_button.clicked.connect(self.search_database)
        self.remote_button.setEnabled(False)
        scopes.addWidget(self.remote_button)
        layout.addLayout(scopes)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.results = QListWidget()
        self.results.itemActivated.connect(self.open_selected)
        layout.addWidget(self.results, 1)
        self.favorite_button = QPushButton(self.t('SQL 收藏库…', 'SQL favorites…'), autoDefault=False)
        self.favorite_button.clicked.connect(self.open_library)
        layout.addWidget(self.favorite_button)
        self.build_local()
        self.refresh_favorites()
        self.render()
        self.search.setFocus()

    def build_local(self):
        for connection in self.window.connections:
            self.local.append((self.t('连接', 'Connection'), connection.name,
                               partial(self.window.activate_connection, connection)))
            if connection.kind in SQL_ENGINES:
                self.local.append((self.t('新建 Console', 'New Console'), connection.name,
                                   partial(self.new_console, connection)))
            for table in self.window._connection_tables.get(connection.id, ()):
                if connection.kind != 'Redis':
                    self.add_object(self.local, connection, table)
        for index in range(self.window.table_tabs.count()):
            identity = self.window.table_tabs.tabData(index)
            self.local.append((self.t('已打开标签页', 'Open tab'), self.window.table_tabs.tabText(index),
                               partial(self.activate_tab, identity)))
        for scope, state in self.window._console_workspaces.items():
            self.local.append(('Console', state.console_name or state.connection.name,
                               partial(self.window.show_console, state.connection, scope[1],
                                       document_id=scope[2] if len(scope) > 2 else '')))

    def new_console(self, connection):
        open_console_document(self.window, connection, self.t('新建 Console', 'New Console'), '')

    def activate_tab(self, identity):
        index = self.window._tab_index(identity)
        if index >= 0:
            if self.window.table_tabs.currentIndex() == index:
                self.window._table_tab_changed(index)
            else:
                self.window.table_tabs.setCurrentIndex(index)

    def add_object(self, destination, connection, table):
        name = table.qualified_name
        label = self.t('Redis 键', 'Redis key') if connection.kind == 'Redis' else table.kind
        destination.append((label, f'{name} · {connection.name}',
                            partial(self.window.activate_connection, connection, initial_table=name)))

    def scope_changed(self):
        scope = self.scope.currentData()
        is_redis = scope is not None and scope.kind == 'Redis'
        self.database.setVisible(is_redis)
        self.redis_mode.setVisible(is_redis)
        if is_redis:
            self.database.setValue(int(scope.database or 0))
            self.database.setEnabled(scope.redis_mode != 'cluster')
        self.remote_button.setEnabled(scope is not None)
        self.invalidate_search()

    def invalidate_search(self, *_):
        self.search_generation += 1
        self.remote = []
        self.status.clear()
        self.render()

    def invalidate(self):
        self.search_generation += 1
        self.closed = True

    def eventFilter(self, source, event):
        if source is self.search and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key in {Qt.Key.Key_Down, Qt.Key.Key_Up} and self.actions:
                offset = 1 if key == Qt.Key.Key_Down else -1
                self.results.setCurrentRow((self.results.currentRow() + offset) % len(self.actions))
                return True
        return super().eventFilter(source, event)

    def search_database(self):
        connection = self.scope.currentData()
        if connection is None:
            return
        query = self.search.text()
        if connection.kind == 'Redis' and not query:
            self.status.setText(self.t('请输入 Redis 键名或前缀。', 'Enter a Redis key or prefix.'))
            return
        self.search_generation += 1
        generation = self.search_generation
        self.remote = []
        self.render()
        self.status.setText(self.t('正在搜索…', 'Searching…'))

        def loaded(result):
            if generation != self.search_generation:
                return
            self.remote = []
            for table in result.keys if connection.kind == 'Redis' else result:
                self.add_object(self.remote, connection, table)
            self.status.setText(self.t('结果已截断，请缩小搜索范围。', 'Results are limited. Refine your search.')
                                if getattr(result, 'truncated', False) else '')
            self.render()

        def failed(message):
            if generation == self.search_generation:
                self.status.setText(message)

        if connection.kind == 'Redis':
            connection = replace(connection, database=str(self.database.value()))
            function = partial(self.window.service.search_redis_keys, connection.id, query,
                               self.redis_mode.currentData(), database=connection.database)
        else:
            function = partial(self.window.service.list_tables, connection.id)
        self.window.submit(function, loaded, failed)

    def refresh_favorites(self):
        self.window.submit(self.window.service.sql_favorites_list, self.set_favorites,
                           lambda message: None if self.closed else self.status.setText(message))

    def set_favorites(self, favorites):
        if self.closed:
            return
        self.favorites = favorites
        self.render()

    def render(self):
        self.results.clear()
        self.actions = []
        words = self.search.text().casefold().split()
        entries = self.local + self.remote + [
            (self.t('SQL 收藏', 'SQL favorite'), ' · '.join([row['name'], *row['tags']]),
             partial(self.open_library, favorite_id=row['id'])) for row in self.favorites
        ]
        seen = set()
        for category, name, action in entries:
            label = f'{category} · {name}'
            if label in seen or not all(word in label.casefold() for word in words):
                continue
            seen.add(label)
            self.results.addItem(label)
            self.actions.append(action)
            if len(self.actions) == 300:
                break
        if self.actions:
            self.results.setCurrentRow(0)

    def open_selected(self, *_):
        index = self.results.currentRow()
        if index >= 0:
            self.actions[index]()
            self.accept()

    def open_library(self, *, favorite_id=None):
        dialog = SQLFavoritesDialog(self.window, self.favorites, favorite_id)
        if not hasattr(self.window, '_tool_dialogs'):
            self.window._tool_dialogs = []
        self.window._tool_dialogs.append(dialog)
        try:
            dialog.exec()
        finally:
            self.window._tool_dialogs.remove(dialog)
        self.refresh_favorites()


class SQLFavoritesDialog(QDialog):
    def __init__(self, window, favorites, favorite_id=None):
        super().__init__(window)
        self.window = window
        self.t = window.t
        self.favorites = favorites
        self.setWindowTitle(self.t('SQL 收藏库', 'SQL favorites'))
        self.resize(760, 640)
        self._busy = False
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.choice = QComboBox()
        self.choice.currentIndexChanged.connect(self.load_selected)
        form.addRow(self.t('收藏', 'Favorite'), self.choice)
        self.name = QLineEdit()
        form.addRow(self.t('名称', 'Name'), self.name)
        self.tags = QLineEdit(placeholderText=self.t('以逗号分隔', 'Comma-separated'))
        form.addRow(self.t('标签', 'Tags'), self.tags)
        self.sql = QPlainTextEdit(placeholderText=self.t('使用 :名称 绑定参数', 'Use :name for bound values'))
        form.addRow('SQL', self.sql)
        self.parameters = QPlainTextEdit(placeholderText='[{"name":"id","type":"integer","default":"1"}]')
        self.parameters.setMaximumHeight(100)
        form.addRow(self.t('参数定义（JSON）', 'Parameter definitions (JSON)'), self.parameters)
        self.connection = QComboBox()
        for connection in window.connections:
            if connection.kind in SQL_ENGINES:
                self.connection.addItem(connection.name, connection.id)
                if window.current_connection and window.current_connection.id == connection.id:
                    self.connection.setCurrentIndex(self.connection.count() - 1)
        form.addRow(self.t('执行连接', 'Run on'), self.connection)
        layout.addLayout(form)
        row = QHBoxLayout()
        self.buttons = []
        for label, action in [
            (self.t('保存', 'Save'), self.save),
            (self.t('删除', 'Delete'), self.delete),
            (self.t('执行…', 'Run…'), self.run),
            (self.t('历史', 'History'), self.history),
            (self.t('在 Console 打开', 'Open in Console'), self.open_console),
        ]:
            button = QPushButton(label, autoDefault=False)
            button.clicked.connect(action)
            row.addWidget(button)
            self.buttons.append(button)
        layout.addLayout(row)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.table = QTableWidget()
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table, 1)
        self.populate(favorite_id)

    def populate(self, selected=None):
        self.choice.blockSignals(True)
        self.choice.clear()
        self.choice.addItem(self.t('新建收藏', 'New favorite'), None)
        for favorite in self.favorites:
            self.choice.addItem(favorite['name'], favorite)
            if favorite['id'] == selected:
                self.choice.setCurrentIndex(self.choice.count() - 1)
        self.choice.blockSignals(False)
        self.load_selected()

    def load_selected(self):
        favorite = self.choice.currentData() or {}
        self.name.setText(favorite.get('name', ''))
        self.tags.setText(', '.join(favorite.get('tags', ())))
        self.sql.setPlainText(favorite.get('sql', ''))
        self.parameters.setPlainText(json.dumps(favorite.get('parameters', []), ensure_ascii=False, indent=2))
        self.table.clear()
        self.table.setRowCount(0)
        self.status.clear()

    def submit(self, function, done):
        if self._busy:
            return
        self._busy = True
        for button in self.buttons:
            button.setEnabled(False)

        def finish(result=None, failure=None):
            self._busy = False
            for button in self.buttons:
                button.setEnabled(True)
            if failure is not None:
                self.status.setText(failure)
            else:
                done(result)
        self.window.submit(function, finish, lambda error: finish(failure=error))

    def reject(self):
        if self._busy:
            self.status.setText(self.t('请等待当前任务结束后关闭。', 'Wait for the current operation before closing.'))
            return
        super().reject()

    def closeEvent(self, event):
        if self._busy:
            event.ignore()
            self.reject()
            return
        super().closeEvent(event)

    def save(self):
        try:
            parameters = json.loads(self.parameters.toPlainText() or '[]')
        except ValueError as error:
            self.status.setText(str(error))
            return
        old = self.choice.currentData()
        function = partial(self.window.service.sql_favorites_save, self.name.text(), self.sql.toPlainText(),
                           self.tags.text().split(','), parameters, old['id'] if old else None)

        def saved(result):
            self.favorites = [result, *(row for row in self.favorites if row['id'] != result['id'])]
            self.populate(result['id'])

        self.submit(function, saved)

    def delete(self):
        favorite = self.choice.currentData()
        if not favorite or QMessageBox.question(self, self.windowTitle(), self.t('删除此收藏？', 'Delete this favorite?')) != QMessageBox.StandardButton.Yes:
            return

        def deleted(_):
            self.favorites = [row for row in self.favorites if row['id'] != favorite['id']]
            self.populate()

        self.submit(partial(self.window.service.sql_favorites_delete, favorite['id']), deleted)

    def run(self):
        favorite = self.choice.currentData()
        if not favorite or self.connection.currentData() is None:
            self.status.setText(self.t('请先保存收藏并选择连接。', 'Save the favorite and select a connection.'))
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(f"{favorite['name']} · {self.connection.currentText()}")
        layout = QFormLayout(dialog)
        preview = QPlainTextEdit(favorite['sql'], readOnly=True)
        preview.setMaximumHeight(150)
        layout.addRow('SQL', preview)
        inputs = {}
        for spec in favorite['parameters']:
            if spec['type'] == 'null':
                continue
            editor = QLineEdit()
            if spec.get('default') is not None:
                editor.setText(str(spec['default']))
            editor.setPlaceholderText(spec['type'])
            # Keep explicit NULL independent of an empty string.
            null = QComboBox()
            null.addItem(self.t('值', 'Value'), False)
            null.addItem('NULL', True)
            null.setCurrentIndex(int('default' in spec and spec['default'] is None))
            fields = QHBoxLayout()
            fields.addWidget(editor, 1)
            fields.addWidget(null)
            layout.addRow(spec['name'], fields)
            inputs[spec['name']] = (editor, null)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText(self.t('执行', 'Run'))
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        params = {name: None if null.currentData() else editor.text() for name, (editor, null) in inputs.items()}
        self.submit(partial(self.window.service.sql_favorites_run, self.connection.currentData(), favorite['id'], params),
                    self.show_result)

    def show_result(self, result):
        self.show_rows(result.columns, result.rows)
        self.status.setText(self.t(f'{result.affected} 行', f'{result.affected} rows'))

    def history(self):
        favorite = self.choice.currentData()
        if favorite:
            self.submit(partial(self.window.service.sql_favorites_history, favorite['id']),
                        lambda rows: self.show_rows(
                            ['timestamp', 'connection_name', 'success', 'elapsed_ms', 'affected', 'error'], rows))

    def open_console(self):
        connection_id = self.connection.currentData()
        connection = next((item for item in self.window.connections if item.id == connection_id), None)
        if not connection or not self.sql.toPlainText().strip():
            return
        open_console_document(self.window, connection, self.name.text() or 'SQL', self.sql.toPlainText())
        self.accept()

    def show_rows(self, columns, rows):
        self.table.clear()
        self.table.setColumnCount(len(columns))
        self.table.setHorizontalHeaderLabels(columns)
        self.table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            for column, name in enumerate(columns):
                value = row.get(name)
                display = 'NULL' if value is None else str(value)
                self.table.setItem(index, column, QTableWidgetItem(display[:2000] + ('…' if len(display) > 2000 else '')))


def open_console_document(window, connection, name, sql):
    connection_id, database = window._console_scope_for(connection)
    document_id = uuid.uuid4().hex
    save = partial(window.service.save_console_document, connection_id, database, document_id, name, sql)
    window.submit(save, lambda _: window.show_console(connection, database, document_id=document_id,
                                                       document_name=name), window.show_error)
