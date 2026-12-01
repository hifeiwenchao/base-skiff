"""SQL catalogs, local schema comparison and declared relationship inspection."""
import json
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .dialog_layout import fit_dialog
from .theme import STYLE


def _json(value):
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def relationships_mermaid(graph):
    """Use generated node IDs and escaped labels, never executable identifiers."""
    identities = sorted({node['id'] for node in graph.get('nodes', [])} |
                        {edge[key] for edge in graph.get('edges', []) for key in ('source', 'target')})
    ids = {identity:f'n{index}' for index, identity in enumerate(identities)}
    def label(value):
        return str(value).replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;').replace('>', '&gt;').replace('\r', ' ').replace('\n', ' ')
    lines = ['flowchart LR']
    for identity in identities:
        lines.append(f'  {ids[identity]}["{label(identity)}"]')
    for edge in graph.get('edges', []):
        columns = ', '.join(edge.get('columns', []))
        targets = ', '.join(edge.get('reference_columns', []))
        text = label(f'{edge.get("name", "")} ({columns} → {targets})')
        lines.append(f'  {ids[edge["source"]]} -->|"{text}"| {ids[edge["target"]]}')
    return '\n'.join(lines) + '\n'


class SqlCatalogDialog(QDialog):
    def __init__(self, service, connection_id, parent=None, language='zh', *,
                 submit=None, load_sql=None, read_only=False):
        super().__init__(parent)
        self.service, self.connection_id = service, connection_id
        self.language, self.read_only = language, read_only
        self._submit, self._load_sql = submit, load_sql
        self._alive = True
        self._requests = {}
        self._snapshot = None
        self._comparison = None
        self._graph = None
        self._definition_result = None
        self.engine = ''
        self.setObjectName('sqlCatalogDialog')
        self.setStyleSheet(STYLE)
        self.setWindowTitle(self._t('数据库对象与模式工具', 'Database objects and schema tools'))
        fit_dialog(self, 1050, 760, 600)
        self.finished.connect(lambda _: setattr(self, '_alive', False))
        outer = QVBoxLayout(self)
        self.status = QLabel('')
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        outer.addWidget(self.status)
        self.tabs = QTabWidget()
        outer.addWidget(self.tabs, 1)
        objects_page, layout = self._page(self._t('对象', 'Objects'))
        toolbar = QHBoxLayout()
        self.object_type = QComboBox()
        self.object_type.addItem(self._t('全部类型', 'All types'), None)
        self.object_type.currentIndexChanged.connect(self.refresh_objects)
        toolbar.addWidget(self.object_type)
        self._button(toolbar, self._t('刷新', 'Refresh'), self.refresh_objects)
        layout.addLayout(toolbar)
        split = QSplitter(Qt.Orientation.Horizontal)
        self.objects = QTreeWidget()
        self.objects.setHeaderLabels([self._t('名称', 'Name'), self._t('类型', 'Type'), self._t('模式', 'Schema')])
        self.objects.currentItemChanged.connect(self._selected)
        split.addWidget(self.objects)
        right = QWidget()
        right_layout = QVBoxLayout(right)
        self.definition = QPlainTextEdit()
        self.definition.setReadOnly(True)
        right_layout.addWidget(self.definition, 1)
        definition_tools = QHBoxLayout()
        self._button(definition_tools, self._t('复制定义', 'Copy definition'), lambda: self._copy(self.definition.toPlainText()))
        self._button(definition_tools, self._t('查找引用', 'Find references'), self.load_references)
        right_layout.addLayout(definition_tools)
        split.addWidget(right)
        layout.addWidget(split, 1)
        drafts = QHBoxLayout()
        self.new_button = self._button(drafts, self._t('新建 SQL 草稿', 'New SQL draft'), self.new_draft)
        self.edit_button = self._button(drafts, self._t('编辑定义草稿', 'Edit definition draft'), self.edit_draft)
        self.drop_button = self._button(drafts, self._t('删除 SQL 草稿', 'Draft DROP SQL'), self.drop_draft)
        layout.addLayout(drafts)
        self.draft = QPlainTextEdit()
        self.draft.setPlaceholderText(self._t('在此检查 SQL；数据库写入由 Console 执行。', 'Review SQL here; execute changes from the Console.'))
        self.draft.setMaximumHeight(140)
        layout.addWidget(self.draft)
        self.load_button = QPushButton(self._t('载入 Console 待检查', 'Load into Console for review'))
        self.load_button.clicked.connect(self.load_draft)
        self.load_button.setEnabled(load_sql is not None and not read_only)
        layout.addWidget(self.load_button)
        for button in (self.new_button, self.edit_button, self.drop_button):
            button.setEnabled(not read_only)
        self.draft.setReadOnly(read_only)
        _, snapshot_layout = self._page(self._t('快照与比较', 'Snapshots and comparison'))
        snapshot_tools = QHBoxLayout()
        self._button(snapshot_tools, self._t('获取当前快照', 'Capture current snapshot'), self.capture_snapshot)
        self._button(snapshot_tools, self._t('保存快照', 'Save snapshot'), self.save_snapshot)
        self._button(snapshot_tools, self._t('与文件比较', 'Compare with file'), self.compare_file)
        self._button(snapshot_tools, self._t('复制迁移 SQL', 'Copy migration SQL'), self.copy_migration)
        snapshot_layout.addLayout(snapshot_tools)
        self.snapshot_text = QPlainTextEdit()
        self.snapshot_text.setReadOnly(True)
        snapshot_layout.addWidget(self.snapshot_text)
        _, graph_layout = self._page(self._t('关系图', 'Relationships'))
        graph_tools = QHBoxLayout()
        self._button(graph_tools, self._t('读取外键关系', 'Load foreign-key relationships'), self.load_relationships)
        self._button(graph_tools, self._t('导出 Mermaid', 'Export Mermaid'), self.export_mermaid)
        self._button(graph_tools, self._t('复制', 'Copy'), lambda: self._copy(self.graph_text.toPlainText()))
        graph_layout.addLayout(graph_tools)
        self.graph_text = QPlainTextEdit()
        self.graph_text.setReadOnly(True)
        graph_layout.addWidget(self.graph_text)
        _, reference_layout = self._page(self._t('引用', 'References'))
        self.reference_text = QPlainTextEdit()
        self.reference_text.setReadOnly(True)
        reference_layout.addWidget(self.reference_text)
        self.refresh_objects()

    def _t(self, zh, en):
        return zh if self.language == 'zh' else en

    def _page(self, title):
        page = QWidget()
        layout = QVBoxLayout(page)
        self.tabs.addTab(page, title)
        return page, layout

    @staticmethod
    def _button(layout, title, action):
        button = QPushButton(title)
        button.setAutoDefault(False)
        button.clicked.connect(action)
        layout.addWidget(button)
        return button

    def _request(self, channel, function, callback):
        generation = self._requests.get(channel, 0) + 1
        self._requests[channel] = generation
        self.status.setText(self._t('正在读取…', 'Loading…'))
        def success(result):
            if self._alive and self._requests.get(channel) == generation:
                self.status.setText('')
                callback(result)
        def failure(error):
            if self._alive and self._requests.get(channel) == generation:
                self.status.setText(str(error))
        if self._submit is not None:
            self._submit(function, success, failure)
        else:
            try:
                success(function())
            except Exception as error:
                failure(error)

    def refresh_objects(self):
        kinds = self.object_type.currentData()
        self._request('objects', lambda: self.service.catalog_objects(self.connection_id, [kinds] if kinds else None), self._show_objects)

    def _show_objects(self, result):
        self.engine = result['engine']
        self._requests['definition'] = self._requests.get('definition', 0) + 1
        self.objects.clear()
        self.definition.clear()
        if self.object_type.count() == 1:
            self.object_type.blockSignals(True)
            for kind in result.get('supported_types', []):
                self.object_type.addItem(kind, kind)
            self.object_type.blockSignals(False)
        for row in result['rows']:
            item = QTreeWidgetItem([row['name'], row['kind'], row.get('schema', '')])
            item.setData(0, Qt.ItemDataRole.UserRole, row)
            self.objects.addTopLevelItem(item)
        if result.get('truncated'):
            self.status.setText(self._t('对象列表已截断；此列表不代表完整模式。', 'Object listing is truncated; this is not a complete schema.'))

    def _identity(self):
        item = self.objects.currentItem()
        return item.data(0, Qt.ItemDataRole.UserRole) if item else None

    def _selected(self, current, previous=None):
        self._definition_result = None
        self.definition.clear()
        row = self._identity()
        if row:
            self._request('definition', lambda: self.service.catalog_definition(self.connection_id, row['kind'], row['name'], row.get('schema', '')),
                          self._show_definition)

    def _show_definition(self, result):
        self._definition_result = result
        self.definition.setPlainText(result.get('sql') or result.get('reason', ''))

    def new_draft(self):
        if not self.read_only:
            self.draft.clear()
            self.draft.setFocus()

    def edit_draft(self):
        if not self.read_only and self._identity() and self._definition_result and self._definition_result.get('available'):
            self.draft.setPlainText(self._definition_result.get('sql') or '')

    def drop_draft(self):
        row = self._identity()
        if self.read_only or not row:
            return
        kind = row['kind']
        if kind in {'function', 'procedure', 'trigger'}:
            self.status.setText(self._t('例程重载与触发器语法因数据库而异；请在 Console 编写并检查删除语句。', 'Routine overloads and trigger syntax vary; author and review the DROP statement in Console.'))
            return
        if kind not in {'table', 'view', 'materialized_view', 'sequence', 'index'}:
            return
        mark = '`' if self.engine == 'MySQL' else '"'
        def quote(value):
            return mark + value.replace(mark, mark * 2) + mark
        target = '.'.join(quote(value) for value in (row.get('schema'), row['name']) if value)
        self.draft.setPlainText(f'DROP {kind.replace("_", " ").upper()} {target};')

    def load_draft(self):
        if not self.read_only and self._load_sql and self.draft.toPlainText().strip():
            self._load_sql(self.draft.toPlainText())

    @staticmethod
    def _copy(text):
        QApplication.clipboard().setText(text)

    def capture_snapshot(self):
        def show(result):
            self._snapshot = result
            self._comparison = None
            self.snapshot_text.setPlainText(_json(result))
        self._request('snapshot', lambda: self.service.schema_snapshot(self.connection_id), show)

    def save_snapshot(self):
        if self._snapshot is None:
            self.status.setText(self._t('请先获取快照。', 'Capture a snapshot first.'))
            return
        path, _ = QFileDialog.getSaveFileName(self, self._t('保存快照', 'Save snapshot'), '', 'JSON (*.json)')
        if path:
            self._write(path, _json(self._snapshot))

    def compare_file(self):
        if self._snapshot is None:
            self.status.setText(self._t('请先获取当前快照，再选择目标快照文件。', 'Capture the current snapshot, then choose a target snapshot file.'))
            return
        path, _ = QFileDialog.getOpenFileName(self, self._t('选择目标快照', 'Choose target snapshot'), '', 'JSON (*.json)')
        if not path:
            return
        try:
            if Path(path).stat().st_size > 20 * 1024 * 1024:
                raise ValueError(self._t('快照文件超过 20 MiB。', 'Snapshot exceeds 20 MiB.'))
            target = json.loads(Path(path).read_text(encoding='utf-8'))
        except (OSError, ValueError) as error:
            self.status.setText(str(error))
            return
        current = self._snapshot
        def show(result):
            self._comparison = result
            self.snapshot_text.setPlainText(self._t('方向：当前模式 → 文件中的目标模式；SQL 尚未执行。\n', 'Direction: current schema → target file; SQL has not been executed.\n') + _json(result))
        self._request('comparison', lambda: self.service.compare_schema_snapshots(current, target), show)

    def copy_migration(self):
        if self._comparison is not None:
            self._copy(';\n'.join(self._comparison.get('statements', [])))

    def load_relationships(self):
        def show(graph):
            self._graph = graph
            self.graph_text.setPlainText(relationships_mermaid(graph))
            if graph.get('truncated'):
                self.status.setText(self._t('关系图已截断。', 'Relationship graph is truncated.'))
        self._request('relationships', lambda: self.service.schema_relationships(self.connection_id), show)

    def export_mermaid(self):
        if self._graph is None:
            self.status.setText(self._t('请先读取外键关系。', 'Load relationships first.'))
            return
        path, _ = QFileDialog.getSaveFileName(self, self._t('导出关系图', 'Export relationships'), '', 'Mermaid (*.mmd)')
        if path:
            self._write(path, relationships_mermaid(self._graph))

    def _write(self, path, text):
        try:
            Path(path).write_text(text, encoding='utf-8')
        except OSError as error:
            self.status.setText(str(error))

    def load_references(self):
        row = self._identity()
        if row:
            self.tabs.setCurrentIndex(3)
            self._request('references', lambda: self.service.object_references(self.connection_id, row['kind'], row['name'], row.get('schema', '')),
                          lambda result: self.reference_text.setPlainText(_json(result)))
