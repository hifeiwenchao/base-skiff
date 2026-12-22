"""Desktop privacy details and explicit permission to send crash diagnostics."""
import sqlite3

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QMessageBox,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .dialog_layout import configure_buttons, fit_dialog


def ask_crash_consent(parent):
    t = parent.t
    question = QMessageBox(parent)
    question.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    question.setWindowTitle(t('隐私与诊断', 'Privacy and diagnostics'))
    question.setText(t('发现待发报告。允许自动发送崩溃与异常报告吗？',
                       'Allow BaseSkiff to send pending and future crash and error reports?'))
    question.setInformativeText(t(
        '报告包含随机安装编号、系统信息、异常类型和应用代码位置，发送至 api.feiwenchao.com。'
        '报告会排除 SQL、查询结果、路径和凭据。\n\n'
        '拒绝会清除当前待发报告，30 天内不再询问。你可以随时在「隐私与诊断」中更改选择。',
        'Reports sent to api.feiwenchao.com include a random installation ID, system details, error type '
        'and app code locations. They exclude SQL, results, paths and credentials.\n\n'
        'Declining clears pending reports and pauses prompts for 30 days. '
        'You can change this anytime in Privacy and diagnostics.'))
    allow = question.addButton(t('允许发送', 'Allow'), QMessageBox.ButtonRole.AcceptRole)
    decline = question.addButton(t('拒绝并清除', 'Decline and clear'), QMessageBox.ButtonRole.RejectRole)
    question.setDefaultButton(decline)

    def choose(button):
        try:
            parent.telemetry.configure(crashes=button == allow)
        except (OSError, sqlite3.Error):
            QMessageBox.warning(parent, question.windowTitle(), t(
                '无法保存选择，请在「隐私与诊断」中重试。',
                'Could not save your choice. Try again in Privacy and diagnostics.'))

    question.buttonClicked.connect(choose)
    question.open()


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
        form.addWidget(QLabel(t('启动统计', 'Startup statistics')))
        detail('每次成功启动时自动上报，用于统计安装量、启动次数和活跃情况。启动明细保留 30 天，安装和每日活跃记录长期保留。',
               'Successful launches are reported automatically to count installations, launches and activity. '
               'Launch details are kept for 30 days. Installation and daily activity records are retained long term.')
        form.addSpacing(6)
        self.original = current.get('crashes', False)
        self.crashes = QCheckBox(t('允许自动发送崩溃与异常报告', 'Automatically send crash and error reports'))
        self.crashes.setChecked(self.original)
        form.addWidget(self.crashes)
        detail('本机最多暂存 7 天的脱敏报告。允许后会补发有效报告，包含严重程度、异常类型、应用代码位置和运行时版本。'
               '服务端保留明细 30 天，长期保留问题汇总。',
               'Sanitized reports stay on this device for up to 7 days. Allowing sends pending reports with '
               'severity, error type, app code locations and runtime version. The server keeps details for '
               '30 days and issue totals long term.')
        detail('关闭并保存会清除当前待发报告，30 天内不再询问。你可以随时重新允许。两端共用同一数据目录时共享此选择。',
               'Turn off and save to clear pending reports and pause prompts for 30 days. '
               'You can allow sending anytime. Both editions share this choice in the same data directory.')
        form.addSpacing(6)
        detail('统计与诊断会向 api.feiwenchao.com 发送随机安装和事件编号、时间、应用版本、系统版本和处理器架构。'
               '报告会排除 SQL、查询结果、路径和凭据。',
               'Reports send random installation and event IDs, time, app and OS versions and architecture '
               'to api.feiwenchao.com. These reports exclude SQL, results, paths and credentials.')
        form.addStretch()
        outer.addWidget(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        self.crashes.setEnabled(bool(current))
        save = buttons.button(QDialogButtonBox.StandardButton.Save)
        save.setText(t('保存', 'Save'))
        save.setEnabled(False)
        self.crashes.toggled.connect(lambda checked: save.setEnabled(checked != self.original))
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(t('取消', 'Cancel'))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        configure_buttons(buttons)
        outer.addWidget(buttons)

    def accept(self):
        try:
            if self.crashes.isChecked() != self.original:
                self.telemetry.configure(crashes=self.crashes.isChecked())
        except (OSError, sqlite3.Error):
            self.error.setText(self.t('无法保存隐私设置，请检查本地存储并重试。',
                                      'Could not save privacy settings. Check local storage and try again.'))
            self.error.show()
            return
        super().accept()
