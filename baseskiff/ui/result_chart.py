"""Interactive charts of the currently displayed result."""
import math
from collections import defaultdict

from PySide6.QtCharts import (
    QBarCategoryAxis,
    QBarSeries,
    QBarSet,
    QChart,
    QChartView,
    QLineSeries,
    QValueAxis,
)
from PySide6.QtCore import Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QComboBox, QDialog, QFormLayout, QVBoxLayout


def metric(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return result if math.isfinite(result) else None


class ResultChart(QDialog):
    def __init__(self, result, parent):
        super().__init__(parent)
        self.rows = result.rows
        t = parent.t
        self.setWindowTitle(t('当前结果图表', 'Displayed result chart'))
        self.resize(780, 530)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        self.x, self.y, self.group, self.kind = (QComboBox() for _ in range(4))
        self.x.addItems(result.columns)
        self.y.addItems([c for c in result.columns if any(metric(row.get(c)) is not None for row in self.rows)])
        self.group.addItem(t('无', 'None'), None)
        for col in result.columns:
            self.group.addItem(col, col)
        self.kind.addItems([t('折线图', 'Line'), t('柱状图', 'Bar')])
        for title, control in [(t('横轴', 'X axis'), self.x), (t('数值', 'Metric'), self.y),
                               (t('分组', 'Group'), self.group), (t('图表类型', 'Chart type'), self.kind)]:
            form.addRow(title, control)
            control.currentIndexChanged.connect(self.draw)
        self.canvas = QChartView()
        self.canvas.setRenderHint(QPainter.RenderHint.Antialiasing)
        layout.addWidget(self.canvas)
        self.draw()

    def draw(self):
        chart = QChart()
        groups = defaultdict(lambda: defaultdict(float))
        categories = {}
        for row in self.rows:
            value = metric(row.get(self.y.currentText()))
            if value is None:
                continue
            label = str(row.get(self.x.currentText()))
            categories.setdefault(label, len(categories))
            group = self.group.currentData()
            groups[str(row.get(group)) if group is not None else self.y.currentText()][label] += value
        if categories:
            axis = QBarCategoryAxis()
            axis.append(list(categories))
            chart.addAxis(axis, Qt.AlignmentFlag.AlignBottom)
            y_axis = QValueAxis()
            low = min(0, *(min(points.values()) for points in groups.values()))
            high = max(0, *(max(points.values()) for points in groups.values()))
            y_axis.setRange(low, high if high > low else low + 1)
            chart.addAxis(y_axis, Qt.AlignmentFlag.AlignLeft)
            bars = QBarSeries() if self.kind.currentIndex() else None
            series_list = []
            for name, points in groups.items():
                if bars is not None:
                    series = QBarSet(name)
                    series.append([points.get(label, 0) for label in categories])
                    bars.append(series)
                else:
                    series = QLineSeries()
                    series.setName(name)
                    series.setPointsVisible(True)
                    for label, index in categories.items():
                        if label in points:
                            series.append(index, points[label])
                    series_list.append(series)
            for series in ([bars] if bars is not None else series_list):
                chart.addSeries(series)
                series.attachAxis(axis)
                series.attachAxis(y_axis)
        else:
            chart.setTitle(self.parent().t('当前结果没有可绘制的数值', 'No numeric values in this result'))
        previous = self.canvas.chart()
        self.canvas.setChart(chart)
        previous.deleteLater()
