"""Explicit, independent consent for desktop statistics and diagnostics."""
import sqlite3

from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .dialog_layout import configure_buttons, fit_dialog


class PrivacyDialog(QDialog):
    def __init__(self, parent, telemetry):
        super().__init__(parent)
        self.telemetry = telemetry
        self.t = t = parent.t
        self.setWindowTitle(t('隐私与诊断', 'Privacy and diagnostics'))
        fit_dialog(self, 540, 390)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 18, 20, 16)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        outer.addWidget(scroll)
        content = QWidget()
        scroll.setWidget(content)
        content.setAutoFillBackground(False)
        form = QVBoxLayout(content)
        form.setContentsMargins(2, 2, 12, 6)
        form.setSpacing(8)

        def detail(zh, en):
            label = QLabel(t(zh, en))
            label.setObjectName('muted')
            label.setWordWrap(True)
            form.addWidget(label)

        self.error = QLabel()
        self.error.setObjectName('error')
        self.error.setWordWrap(True)
        self.error.hide()
        try:
            current = telemetry.settings()
        except (OSError, sqlite3.Error):
            current = {}
            self.error.setText(t('无法读取隐私设置，请检查本地存储并重试。',
                                 'Could not read privacy settings. Check local storage and try again.'))
            self.error.show()
        self.startup = QCheckBox(t('分享启动统计', 'Share startup statistics'))
        self.startup.setChecked(current.get('startup', False))
        form.addWidget(self.startup)
        detail('从下次成功启动起统计安装量、启动次数和活跃情况。启动明细保留 30 天，安装和每日活跃记录长期保留。',
               'Count installations, launches and activity from the next successful launch. '
               'Launch details are kept for 30 days. Installation and daily activity records are retained long term.')
        form.addSpacing(6)
        self.crashes = QCheckBox(t('分享崩溃与异常报告', 'Share crash and error reports'))
        self.crashes.setChecked(current.get('crashes', False))
        form.addWidget(self.crashes)
        detail('帮助定位故障，发送严重程度、异常类别、应用代码位置和运行时版本。'
               '待发报告在本机最多保留 7 天，服务端明细保留 30 天，问题汇总长期保留。',
               'Help diagnose failures with severity, error category, app code locations and runtime version. '
               'Pending reports are kept locally for up to 7 days. The server keeps details for 30 days and issue totals long term.')
        form.addSpacing(6)
        detail('开启的项目会向 api.feiwenchao.com 发送随机安装和事件编号、时间、应用版本、系统版本和处理器架构。'
               '统计与诊断会排除 SQL、查询结果、路径和凭据。',
               'Enabled reports send random installation and event IDs, time, app and OS versions and architecture '
               'to api.feiwenchao.com. These reports exclude SQL, results, paths and credentials.')
        detail('两端共用同一数据目录时共享设置。随时在此取消勾选并保存，即可停止对应上报并清除待发记录。',
               'Both editions share these choices. Uncheck and save here at any time to stop reporting and clear pending events.')
        form.addStretch()
        outer.addWidget(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        if not current:
            self.startup.setEnabled(False)
            self.crashes.setEnabled(False)
            buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(False)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText(t('保存', 'Save'))
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(t('取消', 'Cancel'))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        configure_buttons(buttons)
        outer.addWidget(buttons)

    def accept(self):
        try:
            self.telemetry.configure(self.startup.isChecked(), self.crashes.isChecked())
        except (OSError, sqlite3.Error):
            self.error.setText(self.t('无法保存隐私设置，请检查本地存储并重试。',
                                      'Could not save privacy settings. Check local storage and try again.'))
            self.error.show()
            return
        super().accept()
