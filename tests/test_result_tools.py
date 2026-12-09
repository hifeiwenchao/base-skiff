import json
import zipfile
from decimal import Decimal

from baseskiff.models import Connection
from baseskiff.service import DatabaseService


def test_presets_persist_by_target(tmp_path):
    service = DatabaseService(tmp_path)
    preset = dict(encoding='gb18030', delimiter=';', null_value='NA', headers=['b', 'a'], mapping=['name', 'id'])
    service.save_transfer_preset('c', 'db', 'items', 'weekly', preset)
    assert DatabaseService(tmp_path).transfer_presets('c', 'db', 'items') == {'weekly': preset}
    assert service.transfer_presets('c', 'db', 'other') == {}


def test_composite_fk_both_directions_and_null(tmp_path):
    import sqlite3
    path = tmp_path / 'example.sqlite'
    with sqlite3.connect(path) as db:
        db.executescript("""CREATE TABLE parent(a TEXT, b INT, PRIMARY KEY(b,a));
            CREATE TABLE child(id INTEGER PRIMARY KEY, b INT, a TEXT, FOREIGN KEY(b,a) REFERENCES parent);
            INSERT INTO parent VALUES('a',2),('b',2);
            INSERT INTO child VALUES(1,2,'a'),(2,2,'b');""")
    service = DatabaseService(tmp_path)
    cid = service.save_connection(Connection('sample', path=str(path))).id
    for table, row, want in [('parent', {'a':'b','b':2}, {'id':2,'b':2,'a':'b'}),
                             ('child', {'id':1,'a':'a','b':2}, {'a':'a','b':2})]:
        link, = service.row_links(cid, table, row)['links']
        result = service.linked_rows(cid, link['table'], link['filters'])
        assert result.rows == [want]
    assert not service.row_links(cid, 'child', {'a':None,'b':2})['links']


def test_result_exports_keep_data_literal_and_exact(tmp_path):
    service = DatabaseService(tmp_path)
    rows = [{'text':'=1+1','n':Decimal('123456789012345678.01'),'raw':b'x','empty':None}]
    dest = tmp_path / 'r.ndjson'
    service.export_displayed(str(dest), 'ndjson', list(rows[0]), rows)
    assert json.loads(dest.read_text())['n']['value'] == str(rows[0]['n'])
    dest = tmp_path / 'r.xlsx'
    service.export_displayed(str(dest), 'xlsx', list(rows[0]), rows)
    with zipfile.ZipFile(dest) as archive:
        xml = archive.read('xl/worksheets/sheet1.xml')
        assert b'<f>' not in xml and b'=1+1' in xml and b'123456789012345678.01' in xml


def test_chart_groups_and_switches_between_line_and_bar(qtbot):
    from PySide6.QtWidgets import QWidget

    from baseskiff.models import QueryResult
    from baseskiff.ui.result_chart import ResultChart

    parent = QWidget()
    qtbot.addWidget(parent)
    parent.t = lambda zh, en: en
    result = QueryResult(columns=['day', 'amount', 'team'], rows=[
        {'day': 'Mon', 'amount': 2, 'team': 'one'}, {'day': 'Mon', 'amount': 3, 'team': 'one'},
        {'day': 'Tue', 'amount': 7, 'team': 'one'}, {'day': 'Tue', 'amount': None, 'team': 'two'}])
    chart = ResultChart(result, parent)
    chart.group.setCurrentIndex(chart.group.findData('team'))
    assert [p.y() for p in chart.canvas.chart().series()[0].points()] == [5, 7]
    chart.kind.setCurrentIndex(1)
    assert chart.canvas.chart().series()[0].barSets()[0].at(0) == 5
    chart = ResultChart(QueryResult(columns=['label'], rows=[{'label': 'abc'}]), parent)
    assert 'No numeric' in chart.canvas.chart().title()
