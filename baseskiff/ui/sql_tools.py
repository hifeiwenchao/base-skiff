"""Explicit SQL script, language, actual-plan and migration operations."""
import json
from functools import partial

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from baseskiff.cancellation import CancellationToken
from baseskiff.sql_editor import tokens
from baseskiff.sql_scripts import script_statements

from .dialog_layout import fit_dialog
from .query_plan import QueryPlanDialog
from .theme import STYLE


class SqlToolsDialog(QDialog):
    def __init__(self, service, connection, parent=None, language='zh', submit=None):
        super().__init__(parent)
        self.service, self.connection, self.language = service, connection, language
        self._submit, self._alive, self._busy = submit, True, False
        self._script_id, self._token = None, None
        self._pages = {}
        self._current_plan = None
        self._previous_plan = None
        self._operations = []
        self.setObjectName('sqlToolsDialog')
        self.setWindowTitle(self._t('SQL 脚本与迁移', 'SQL scripts and migrations') + ' — ' + connection.name)
        self.setStyleSheet(STYLE)
        fit_dialog(self, 1080, 800, 600)
        self.finished.connect(self._finish)
        outer = QVBoxLayout(self)
        self.status = QLabel('')
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        outer.addWidget(self.status)
        self.tabs = QTabWidget()
        outer.addWidget(self.tabs, 1)
        page = QWidget()
        layout = QVBoxLayout(page)
        self.tabs.addTab(page, self._t('SQL', 'SQL'))
        self.editor = QPlainTextEdit()
        self.editor.setPlaceholderText(self._t('输入 SQL 脚本；自动模式每条语句分别提交。', 'Enter a SQL script; automatic mode commits each statement separately.'))
        layout.addWidget(self.editor, 2)
        self.parameters = QPlainTextEdit()
        self.parameters.setMaximumHeight(65)
        self.parameters.setPlaceholderText(self._t('可选参数：每条语句对应一个数组，例如 [[1], ["abc"]]', 'Optional parameters: one array per statement, e.g. [[1], ["abc"]]'))
        layout.addWidget(self.parameters)
        tools = QHBoxLayout()
        self.run_button = self._button(tools, self._t('运行脚本', 'Run script'), self.run_script)
        self._button(tools, self._t('诊断', 'Diagnose'), self.diagnose)
        self.format_button = self._button(tools, self._t('格式化', 'Format'), self.format_sql)
        self.analyze_button = self._button(tools, self._t('实际执行分析…', 'Analyze actual execution…'), self.actual_analyze)
        self.cancel_button = QPushButton(self._t('取消', 'Cancel'))
        self.cancel_button.setAutoDefault(False)
        self.cancel_button.clicked.connect(self.cancel_operation)
        self.cancel_button.setEnabled(False)
        tools.addWidget(self.cancel_button)
        self._button(tools, self._t('与上次计划比较', 'Compare with previous plan'), self.compare_plans)
        self._button(tools, self._t('导出所选缓存结果', 'Export selected cached result'), self.export_cached)
        layout.addLayout(tools)
        rename = QHBoxLayout()
        self.old_name = QLineEdit()
        self.old_name.setPlaceholderText(self._t('原物理表名', 'Old physical table name'))
        self.new_name = QLineEdit()
        self.new_name.setPlaceholderText(self._t('新物理表名', 'New physical table name'))
        rename.addWidget(self.old_name)
        rename.addWidget(self.new_name)
        self._button(rename, self._t('预览表名重构', 'Preview table rename'), self.refactor)
        self._button(rename, self._t('采用预览文本', 'Use preview text'), self.use_preview)
        layout.addLayout(rename)
        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setMaximumHeight(110)
        layout.addWidget(self.preview)
        self.results = QTabWidget()
        layout.addWidget(self.results, 2)
        migration_page = QWidget()
        migration_layout = QVBoxLayout(migration_page)
        self.tabs.addTab(migration_page, self._t('迁移项目', 'Migration project'))
        selection = QHBoxLayout()
        self.directory = QLineEdit()
        self.directory.setReadOnly(True)
        self.directory.setPlaceholderText(self._t('明确选择迁移项目目录', 'Choose the migration project directory'))
        selection.addWidget(self.directory, 1)
        self._button(selection, self._t('选择目录', 'Choose directory'), self.choose_directory)
        migration_layout.addLayout(selection)
        migration_tools = QHBoxLayout()
        self._button(migration_tools, self._t('创建空项目', 'Create empty project'), self.create_project)
        self._button(migration_tools, self._t('保存当前 SQL 为新版本', 'Save current SQL as new version'), self.write_migration)
        self._button(migration_tools, self._t('检查版本与校验和', 'Check versions and checksums'), self.list_migrations)
        self.apply_button = self._button(migration_tools, self._t('应用到此数据库…', 'Apply to this database…'), self.apply_migrations)
        self.apply_button.setEnabled(not connection.read_only)
        migration_layout.addLayout(migration_tools)
        notice = QLabel(self._t('仅在点击应用并确认后写入数据库。SQLite / PostgreSQL 按文件事务执行；MySQL / Oracle 的 DDL 可能部分提交。已执行版本不可改写。',
            'Only Apply followed by confirmation writes to the database. SQLite/PostgreSQL use one transaction per file; MySQL/Oracle DDL may partially commit. Applied versions are immutable.'))
        notice.setWordWrap(True)
        migration_layout.addWidget(notice)
        self.migration_output = QPlainTextEdit()
        self.migration_output.setReadOnly(True)
        migration_layout.addWidget(self.migration_output)

    def _t(self, zh, en):
        return zh if self.language == 'zh' else en

    def _button(self, layout, text, callback):
        button = QPushButton(text)
        button.setAutoDefault(False)
        button.clicked.connect(callback)
        layout.addWidget(button)
        self._operations.append(button)
        return button

    def _request(self, function, callback, *, token=None):
        if self._busy or not self._alive:
            return
        self._busy, self._token = True, token
        self.status.setText(self._t('处理中…', 'Working…'))
        for button in self._operations:
            button.setEnabled(False)
        self.cancel_button.setEnabled(token is not None)
        def reset():
            self._busy, self._token = False, None
            if self._alive:
                for button in self._operations:
                    button.setEnabled(button is not self.apply_button or not self.connection.read_only)
                self.cancel_button.setEnabled(False)
        def success(value):
            reset()
            if self._alive:
                self.status.setText('')
                callback(value)
            elif isinstance(value, dict) and value.get('script_id'):
                self.service.sql_release_result(value['script_id'])
        def failure(error):
            reset()
            if self._alive:
                self.status.setText(str(error))
        if self._submit is not None:
            self._submit(function, success, failure)
        else:
            try:
                success(function())
            except Exception as error:
                failure(error)

    def _confirm(self, text):
        return QMessageBox.question(self, self.windowTitle(), text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes

    def run_script(self):
        script = self.editor.toPlainText()
        try:
            text = self.parameters.toPlainText().strip()
            parameters = json.loads(text) if text else None
            if parameters is not None and (not isinstance(parameters, list) or any(not isinstance(row, list) for row in parameters)):
                raise ValueError(self._t('参数必须是数组的数组。', 'Parameters must be an array of arrays.'))
            statements = script_statements(script, self.connection.kind)
            words = [[token.text.upper() for token in tokens(statement) if token.kind == 'word'] for statement in statements]
            # Conservative confirmation only; AST/backend and server enforce SQL
            # validity and read-only policy, including native DB-API placeholders.
            writes = any(not values or values[0] != 'SELECT' or 'INTO' in values for values in words)
        except Exception as error:
            self.status.setText(str(error))
            return
        if writes and not self._confirm(self._t('此脚本包含写入或结构修改。自动模式每条语句独立提交，后续失败不会撤销此前成功的语句。继续？',
                'This script contains writes or schema changes. Automatic mode commits each statement separately; a later failure does not undo earlier successful statements. Continue?')):
            return
        token = CancellationToken()
        self._request(partial(self.service.sql_run_script, self.connection.id, script, parameters=parameters, cancel_token=token), self._show_run, token=token)

    def _release(self):
        if self._script_id is not None:
            try:
                self.service.sql_release_result(self._script_id)
            except (KeyError, RuntimeError):
                pass
            self._script_id = None

    def _show_run(self, result):
        self._release()
        self.results.clear()
        self._pages.clear()
        self._script_id = result['script_id']
        self.status.setText(self._t('状态：', 'State: ') + result['state'] + f' · {result["completed"]}')
        if result.get('failed'):
            self.status.setText(self.status.text() + ' · ' + result['failed']['error'])
        for index in range(result.get('cached_results', len(result.get('results', [])))):
            page = QWidget()
            layout = QVBoxLayout(page)
            table = QTableWidget()
            table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            layout.addWidget(table)
            controls = QHBoxLayout()
            label = QLabel('')
            controls.addWidget(label)
            previous = QPushButton(self._t('上一页', 'Previous'))
            following = QPushButton(self._t('下一页', 'Next'))
            previous.setAutoDefault(False)
            following.setAutoDefault(False)
            controls.addWidget(previous)
            controls.addWidget(following)
            layout.addLayout(controls)
            self._pages[index] = dict(table=table,label=label,previous=previous,following=following,offset=0)
            previous.clicked.connect(partial(self._move_page,index,-100))
            following.clicked.connect(partial(self._move_page,index,100))
            self.results.addTab(page, self._t('结果 ', 'Result ') + str(index+1))
        # First-page values already returned by the completed execution. No new
        # SQL is issued for a page; subsequent pages read immutable cache files.
        for index, value in enumerate(result.get('results', [])):
            if index in self._pages:
                self._show_page(index, 0, value, first=True)

    def _move_page(self, index, delta):
        if self._script_id is None or self._busy:
            return
        offset = max(0, self._pages[index]['offset'] + delta)
        self._request(partial(self.service.sql_result_page,self._script_id,index,offset,100), partial(self._show_page,index,offset))

    def _show_page(self, index, offset, result, first=False):
        page = self._pages[index]
        page['offset'] = offset
        table = page['table']
        table.setColumnCount(len(result.columns))
        table.setHorizontalHeaderLabels(result.columns)
        rows = result.rows[:100] if first else result.rows
        table.setRowCount(len(rows))
        for row_index, row in enumerate(rows):
            for column_index, name in enumerate(result.columns):
                value = row.get(name)
                item = QTableWidgetItem('NULL' if value is None else str(value))
                item.setToolTip(type(value).__name__)
                table.setItem(row_index,column_index,item)
        cached_total = len(result.rows) if first else result.total
        more = cached_total > 100 if first else result.has_more
        page['previous'].setEnabled(offset > 0)
        page['following'].setEnabled(more)
        page['label'].setText(f'{offset + (1 if rows else 0)}–{offset+len(rows)} / {cached_total}' + (' · '+self._t('已截断','truncated') if result.truncated else ''))

    def diagnose(self):
        self._request(partial(self.service.sql_diagnose,self.editor.toPlainText(),self.connection.kind),
            lambda value:self.preview.setPlainText(json.dumps(value,ensure_ascii=False,indent=2)))

    def format_sql(self):
        self._request(partial(self.service.sql_format,self.editor.toPlainText(),self.connection.kind),self.editor.setPlainText)

    def refactor(self):
        def show(value):
            self.preview.setPlainText(value['sql'])
            self.status.setText(self._t('仅预览，采用前请检查；修改数：', 'Preview only; review before using. Changes: ') + str(value['changes']))
        self._request(partial(self.service.sql_refactor,self.editor.toPlainText(),self.connection.kind,'table',self.old_name.text(),self.new_name.text()),show)

    def use_preview(self):
        if self.preview.toPlainText().strip():
            self.editor.setPlainText(self.preview.toPlainText())

    def actual_analyze(self):
        if not self._confirm(self._t('实际分析会真实运行 SELECT，可能产生较大负载，并执行其中的函数。继续？',
                'Actual analysis runs the SELECT, may create substantial load and executes functions in it. Continue?')):
            return
        token = CancellationToken()
        def show(value):
            if isinstance(value, dict) and not value.get('available',True):
                self.status.setText(value['reason'])
                return
            self._previous_plan = self._current_plan
            self._current_plan = value
            self._plan_dialog = QueryPlanDialog(value,self,self.language)
            self._plan_dialog.show()
        self._request(partial(self.service.sql_actual_analyze,self.connection.id,self.editor.toPlainText(),cancel_token=token),show,token=token)

    def compare_plans(self):
        if self._current_plan is None or self._previous_plan is None:
            self.status.setText(self._t('请先获取两次实际执行计划。','Capture two actual execution plans first.'))
            return
        self._request(partial(self.service.sql_compare_plans,self._previous_plan,self._current_plan),
            lambda result:self.preview.setPlainText(json.dumps(result,ensure_ascii=False,indent=2,default=str)))

    def export_cached(self):
        if self._script_id is None or self.results.currentIndex() < 0:
            self.status.setText(self._t('请先执行脚本并选择结果。','Run a script and select a result first.'))
            return
        destination, _ = QFileDialog.getSaveFileName(self,self._t('导出全部已缓存行（类型保真 JSON）','Export all cached rows (typed JSON)'), '', 'JSON (*.json)')
        if destination:
            self._request(partial(self.service.sql_export_result,self._script_id,self.results.currentIndex(),destination),
                lambda value:self.status.setText(self._t('已导出缓存行数：','Exported cached rows: ')+str(value['rows'])))

    def choose_directory(self):
        directory = QFileDialog.getExistingDirectory(self,self._t('选择迁移项目目录','Choose migration project directory'))
        if directory:
            self.directory.setText(directory)

    def _directory(self):
        if not self.directory.text():
            self.status.setText(self._t('请先明确选择项目目录。','Choose the project directory first.'))
            return None
        return self.directory.text()

    def create_project(self):
        directory = self._directory()
        if not directory:
            return
        name, accepted = QInputDialog.getText(self,self._t('项目名称','Project name'),self._t('名称','Name'))
        if accepted and name:
            self._request(partial(self.service.migration_create_project,directory,name,self.connection.kind),self._migration_result)

    def write_migration(self):
        directory = self._directory()
        if not directory:
            return
        name, accepted = QInputDialog.getText(self,self._t('迁移名称','Migration name'),self._t('字母、数字、下划线或连字符','Letters, numbers, underscores or hyphens'))
        if accepted and name:
            self._request(partial(self.service.migration_write,directory,name,self.editor.toPlainText()),self._migration_result)

    def list_migrations(self):
        directory = self._directory()
        if directory:
            self._request(partial(self.service.migration_list,directory),self._migration_result)

    def apply_migrations(self):
        directory = self._directory()
        if not directory or self.connection.read_only:
            return
        if not self._confirm(self._t('将此目录中未执行的迁移应用到当前连接。DDL 可能部分提交；已失败或校验和变化的版本会阻止继续。确认已检查 SQL 并继续？',
                'Apply pending migrations from this directory to the current connection. DDL may partially commit; failed or changed-checksum versions block continuation. Have you reviewed the SQL and want to continue?')):
            return
        token = CancellationToken()
        self._request(partial(self.service.migration_apply,self.connection.id,directory,cancel_token=token),self._migration_result,token=token)

    def _migration_result(self,value):
        self.migration_output.setPlainText(json.dumps(value,ensure_ascii=False,indent=2,default=str))

    def cancel_operation(self):
        if self._token is not None:
            self._token.cancel()

    def _finish(self,*_):
        self._alive = False
        self.cancel_operation()
        self._release()
