"""Explicit RedisJSON, Bloom/Cuckoo, Search and TimeSeries forms."""
import json
import math
from functools import partial

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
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
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .dialog_layout import fit_dialog
from .theme import STYLE

_OPERATIONS = {
    'json':['get','set','create'], 'bloom':['info','check','add','create'],
    'cuckoo':['info','check','add','create'], 'search':['list','info','search'],
    'timeseries':['info','range','add','create'],
}


def _display(value):
    if isinstance(value,bytes):
        try:
            return value.decode('utf-8')
        except UnicodeDecodeError:
            return repr(value)
    return str(value)


def _json_display(value):
    return json.dumps(value,ensure_ascii=False,indent=2,default=lambda item:repr(item))


class TimeSeriesChart(QWidget):
    def __init__(self,parent=None):
        super().__init__(parent)
        self.samples = []
        self.setMinimumHeight(180)

    def set_samples(self,rows):
        self.samples = [(row['timestamp'],row['value']) for row in rows
                        if isinstance(row.get('timestamp'),(int,float)) and isinstance(row.get('value'),(int,float))
                        and math.isfinite(row['timestamp']) and math.isfinite(row['value'])][:1000]
        self.update()

    def paintEvent(self,event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rectangle = self.rect().adjusted(60,20,-25,-40)
        painter.setPen(QPen(QColor('#9ca9a0'),1))
        painter.drawLine(rectangle.bottomLeft(),rectangle.bottomRight())
        painter.drawLine(rectangle.bottomLeft(),rectangle.topLeft())
        if not self.samples:
            painter.drawText(self.rect(),Qt.AlignmentFlag.AlignCenter,'—')
            return
        xs,ys = zip(*self.samples)
        low_x,high_x,low_y,high_y = min(xs),max(xs),min(ys),max(ys)
        def position(x,y):
            return QPointF(rectangle.left() + (x-low_x)/(high_x-low_x or 1)*rectangle.width(),
                           rectangle.bottom() - (y-low_y)/(high_y-low_y or 1)*rectangle.height())
        painter.setPen(QPen(QColor('#527c65'),2))
        polygon = QPolygonF([position(x,y) for x,y in self.samples])
        if len(polygon)>1:
            painter.drawPolyline(polygon)
        else:
            painter.drawEllipse(polygon[0],3,3)
        painter.setPen(QColor('#536157'))
        painter.drawText(3,rectangle.top()+10,f'{high_y:.5g}')
        painter.drawText(3,rectangle.bottom(),f'{low_y:.5g}')
        painter.drawText(rectangle.left(),rectangle.bottom()+23,str(low_x))
        painter.drawText(max(rectangle.left(),rectangle.right()-100),rectangle.bottom()+23,str(high_x))


class QtRedisModulesDialog(QDialog):
    def __init__(self,service,connection,database=None,parent=None,language='zh',submit=None):
        super().__init__(parent)
        self.service,self.connection,self.language = service,connection,language
        self.database = int((connection.database or 0) if database is None else database)
        self._submit,self._busy,self._alive = submit,False,True
        self._capabilities,self._last_raw = {},None
        self.setObjectName('redisModulesDialog')
        self.setWindowTitle(self._t('Redis 模块','Redis modules') + f' — {connection.name} / DB{self.database}')
        self.setStyleSheet(STYLE)
        fit_dialog(self,1000,820,600)
        self.finished.connect(lambda _:setattr(self,'_alive',False))
        outer = QVBoxLayout(self)
        toolbar = QHBoxLayout()
        self.module = QComboBox()
        for name in _OPERATIONS:
            self.module.addItem(name,name)
        self.operation = QComboBox()
        toolbar.addWidget(self.module)
        toolbar.addWidget(self.operation)
        self.refresh_button = QPushButton(self._t('检查模块能力','Check capabilities'))
        self.refresh_button.setAutoDefault(False)
        self.refresh_button.clicked.connect(self.load_capabilities)
        toolbar.addWidget(self.refresh_button)
        outer.addLayout(toolbar)
        self.capability = QLabel('')
        self.capability.setTextFormat(Qt.TextFormat.PlainText)
        self.capability.setWordWrap(True)
        outer.addWidget(self.capability)
        self.status = QLabel('')
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        outer.addWidget(self.status)
        form = QFormLayout()
        self._fields = {}
        self.key = QLineEdit()
        self._field(form,'key',self._t('键 / Search 索引','Key / Search index'),self.key)
        self.path = QLineEdit('$')
        self._field(form,'path',self._t('JSON 路径','JSON path'),self.path)
        self.value = QPlainTextEdit()
        self.value.setMaximumHeight(100)
        self._field(form,'value',self._t('JSON 文本 / TimeSeries 数值','JSON text / TimeSeries value'),self.value)
        self.items = QPlainTextEdit()
        self.items.setMaximumHeight(70)
        self.items.setPlaceholderText(self._t('每行一个文本项；保留空格','One text item per line; spaces are preserved'))
        self._field(form,'items',self._t('Bloom / Cuckoo 项','Bloom / Cuckoo items'),self.items)
        self.query = QLineEdit('*')
        self._field(form,'query',self._t('Search 查询','Search query'),self.query)
        self.offset = QSpinBox()
        self.offset.setRange(0,10000)
        self._field(form,'offset',self._t('偏移','Offset'),self.offset)
        self.count = QSpinBox()
        self.count.setRange(1,1000)
        self.count.setValue(100)
        self._field(form,'count',self._t('最多返回','Result count'),self.count)
        self.from_time,self.to_time = QLineEdit('-'),QLineEdit('+')
        self._field(form,'from',self._t('开始时间戳','From timestamp'),self.from_time)
        self._field(form,'to',self._t('结束时间戳','To timestamp'),self.to_time)
        self.timestamp = QLineEdit('*')
        self._field(form,'timestamp',self._t('写入时间戳','Sample timestamp'),self.timestamp)
        self.labels = QLineEdit('{}')
        self._field(form,'labels',self._t('标签 JSON 对象','Labels JSON object'),self.labels)
        self.retention = QLineEdit('0')
        self._field(form,'retention',self._t('保留时间（毫秒，0 为永久）','Retention (ms; 0 means forever)'),self.retention)
        self.capacity = QSpinBox()
        self.capacity.setRange(1,1000000000)
        self.capacity.setValue(10000)
        self._field(form,'capacity',self._t('容量','Capacity'),self.capacity)
        self.error_rate = QLineEdit('0.01')
        self._field(form,'error_rate',self._t('Bloom 误判率','Bloom error rate'),self.error_rate)
        outer.addLayout(form)
        controls = QHBoxLayout()
        self.execute_button = QPushButton(self._t('执行当前操作','Execute selected operation'))
        self.execute_button.setAutoDefault(False)
        self.execute_button.clicked.connect(self.execute_operation)
        controls.addWidget(self.execute_button)
        self.use_result_button = QPushButton(self._t('将 JSON 结果复制到编辑框','Copy JSON result into editor'))
        self.use_result_button.setAutoDefault(False)
        self.use_result_button.clicked.connect(self.use_json_result)
        controls.addWidget(self.use_result_button)
        outer.addLayout(controls)
        self.results = QTabWidget()
        self.raw = QPlainTextEdit()
        self.raw.setReadOnly(True)
        self.results.addTab(self.raw,self._t('原始结果','Raw result'))
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels([self._t('字段 / 项','Field / item'),self._t('值','Value')])
        self.results.addTab(self.tree,self._t('JSON 结构','JSON structure'))
        self.table = QTableWidget()
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.results.addTab(self.table,self._t('结果表','Result table'))
        self.chart = TimeSeriesChart()
        self.results.addTab(self.chart,self._t('时间序列图','TimeSeries chart'))
        outer.addWidget(self.results,1)
        self.module.currentIndexChanged.connect(self._module_changed)
        self.operation.currentIndexChanged.connect(self._operation_changed)
        self._module_changed()
        self.load_capabilities()

    def _t(self,zh,en):
        return zh if self.language=='zh' else en

    def _field(self,form,key,title,widget):
        label = QLabel(title)
        form.addRow(label,widget)
        self._fields[key] = (label,widget)

    def _module_changed(self):
        self.operation.blockSignals(True)
        self.operation.clear()
        for operation in _OPERATIONS[self.module.currentData()]:
            self.operation.addItem(operation,operation)
        self.operation.blockSignals(False)
        self._operation_changed()

    def _operation_changed(self):
        module,operation = self.module.currentData(),self.operation.currentData()
        visible = {'key'}
        if module=='json':
            visible |= {'path'} | ({'value'} if operation in {'set','create'} else set())
        elif module in {'bloom','cuckoo'}:
            if operation in {'check','add'}:
                visible.add('items')
            elif operation=='create':
                visible.add('capacity')
                if module=='bloom':
                    visible.add('error_rate')
        elif module=='search':
            if operation=='list':
                visible.clear()
            elif operation=='search':
                visible |= {'query','offset','count'}
        elif operation=='range':
            visible |= {'from','to','count'}
        elif operation=='add':
            visible |= {'timestamp','value','labels'}
        elif operation=='create':
            visible |= {'retention','labels'}
        for key,widgets in self._fields.items():
            for widget in widgets:
                widget.setVisible(key in visible)
        self.execute_button.setEnabled(not self._busy and not (self.connection.read_only and operation in {'set','add','create'}))
        self.use_result_button.setVisible(module=='json')
        details = self._capabilities.get('modules',{}).get(module,{})
        state = details.get('available')
        text = self._t('可用','Available') if state is True else self._t('未报告支持','Not reported as supported') if state is False else self._t('能力未知；可手动重试','Capability unknown; manual retry is available')
        self.capability.setText(text + (' · '+_json_display(details.get('errors')) if details.get('errors') else ''))

    def _request(self,function,callback):
        if self._busy:
            return
        self._busy = True
        self.execute_button.setEnabled(False)
        self.refresh_button.setEnabled(False)
        self.module.setEnabled(False)
        self.operation.setEnabled(False)
        self.status.setText(self._t('处理中…','Working…'))
        def reset():
            self._busy = False
            if self._alive:
                self.refresh_button.setEnabled(True)
                self.module.setEnabled(True)
                self.operation.setEnabled(True)
                self._operation_changed()
        def done(value):
            reset()
            if self._alive:
                self.status.setText('')
                callback(value)
        def failed(error):
            reset()
            if self._alive:
                self.status.setText(str(error))
        if self._submit is not None:
            self._submit(function,done,failed)
        else:
            try:
                done(function())
            except Exception as error:
                failed(error)

    def load_capabilities(self):
        def show(value):
            self._capabilities = value
            self._operation_changed()
            if value.get('errors'):
                self.status.setText(_json_display(value['errors']))
        self._request(partial(self.service.redis_module_capabilities,self.connection.id,database=self.database),show)

    @staticmethod
    def _time(value):
        return value if value in {'-','+','*'} else int(value)

    def _options(self,module,operation):
        if module=='json':
            options = {'path':self.path.text()}
            if operation in {'set','create'}:
                options['value'] = self.value.toPlainText()
            return options
        if module in {'bloom','cuckoo'}:
            if operation in {'add','check'}:
                return {'items':self.items.toPlainText().split('\n')}
            if operation=='create':
                result = {'capacity':self.capacity.value()}
                if module=='bloom':
                    result['error_rate'] = float(self.error_rate.text())
                return result
        if module=='search' and operation=='search':
            return {'query':self.query.text(),'offset':self.offset.value(),'count':self.count.value()}
        if module=='timeseries':
            if operation=='range':
                return {'from':self._time(self.from_time.text()),'to':self._time(self.to_time.text()),'count':self.count.value()}
            if operation=='add':
                return {'timestamp':self._time(self.timestamp.text()),'value':self.value.toPlainText(),'labels':json.loads(self.labels.text())}
            if operation=='create':
                return {'retention':int(self.retention.text()),'labels':json.loads(self.labels.text())}
        return {}

    def execute_operation(self):
        module,operation = self.module.currentData(),self.operation.currentData()
        if self.connection.read_only and operation in {'set','add','create'}:
            return
        try:
            options = self._options(module,operation)
        except (ValueError,TypeError) as error:
            self.status.setText(str(error))
            return
        if operation in {'set','add','create'}:
            text = self._t('此操作会修改当前数据库。继续？','This operation writes to the selected database. Continue?')
            if QMessageBox.question(self,self.windowTitle(),text,QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:
                return
        self._request(partial(self.service.redis_module_execute,self.connection.id,module,operation,key=self.key.text(),options=options,database=self.database),self._show_result)

    def _show_result(self,result):
        self.raw.setPlainText(_json_display(result))
        self.tree.clear()
        self.table.clear()
        self.table.setRowCount(0)
        self.chart.set_samples([])
        self._last_raw = None
        if not result.get('success'):
            self.status.setText(result.get('error',''))
            return
        if result['module']=='json' and result['operation']=='get':
            self._last_raw = result.get('raw')
            try:
                value = json.loads(self._last_raw)
                self._fill_tree(value)
                self.results.setCurrentWidget(self.tree)
            except (ValueError,TypeError,UnicodeDecodeError,RecursionError):
                self.status.setText(self._t('结果不是可显示的 JSON；原始结果保留。','Result is not displayable JSON; raw response is retained.'))
        rows = result.get('rows',[])
        if rows:
            columns = ['timestamp','value'] if result['module']=='timeseries' else ['id','fields']
            self.table.setColumnCount(len(columns))
            self.table.setHorizontalHeaderLabels(columns)
            self.table.setRowCount(len(rows))
            for index,row in enumerate(rows):
                for column,name in enumerate(columns):
                    self.table.setItem(index,column,QTableWidgetItem(_display(row.get(name,''))))
            if result['module']=='timeseries':
                self.chart.set_samples(rows)
                self.results.setCurrentWidget(self.chart)
            else:
                self.results.setCurrentWidget(self.table)
        if result.get('changed') is False:
            self.status.setText(self._t('未修改：键不存在，或创建时键已存在。','No change: the key is missing, or already exists for Create.'))
        if result.get('limited') or result.get('truncated'):
            self.status.setText(self._t('已达到本次返回上限；结果可能不完整。','The request limit was reached; results may be incomplete.'))

    def _fill_tree(self,value):
        remaining = [1000]
        def add(parent,name,item,depth):
            if remaining[0]<=0:
                return
            remaining[0]-=1
            container = isinstance(item,(dict,list))
            node = QTreeWidgetItem([str(name),('…' if depth>=20 else '') if container else _display(item)[:2000]])
            (parent.addChild(node) if parent is not None else self.tree.addTopLevelItem(node))
            if container and depth<20:
                values = item.items() if isinstance(item,dict) else enumerate(item)
                for key,child in values:
                    if remaining[0]<=0:
                        break
                    add(node,key,child,depth+1)
        add(None,'$',value,0)
        self.tree.expandToDepth(2)
        if remaining[0]<=0:
            self.status.setText(self._t('结构预览最多显示 1000 项。','Structured preview is limited to 1000 items.'))

    def use_json_result(self):
        if self._last_raw is not None:
            try:
                text = self._last_raw.decode('utf-8') if isinstance(self._last_raw,bytes) else self._last_raw
                json.loads(text)
                self.value.setPlainText(text)
            except (ValueError,TypeError,UnicodeDecodeError):
                pass
