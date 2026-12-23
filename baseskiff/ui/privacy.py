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
    QToolButton,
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
        fit_dialog(self, 540, 270)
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
        form.setContentsMargins(2, 2, 4, 6)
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
        detail('应用启动成功后自动上报，用于统计安装量、启动次数和活跃情况。',
               'BaseSkiff automatically reports successful launches to measure installs and activity.')
        form.addSpacing(6)
        self.original = current.get('crashes', False)
        self.crashes = QCheckBox(t('允许自动发送崩溃与异常报告', 'Automatically send crash and error reports'))
        self.crashes.setChecked(self.original)
        form.addWidget(self.crashes)
        detail('开启后会补发本机近 7 天的脱敏报告。关闭并保存会清除待发报告，30 天内不再询问。',
               'Enabling sends pending reports from the last 7 days. Turning it off and saving clears '
               'pending reports and pauses prompts for 30 days.')
        detail('统计和诊断不含 SQL、查询结果、路径或凭据。',
               'Statistics and diagnostics exclude SQL, results, paths and credentials.')
        self.disclosure = QToolButton(objectName='textButton')
        self.disclosure.setText(t('数据与保留期限', 'Data and retention'))
        self.disclosure.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.disclosure.setArrowType(Qt.ArrowType.RightArrow)
        self.disclosure.setCheckable(True)
        form.addWidget(self.disclosure, alignment=Qt.AlignmentFlag.AlignLeft)
        self.details = QLabel(t(
            '统计和诊断会向 api.feiwenchao.com 发送随机安装和事件编号、时间、应用和系统版本、处理器架构。'
            '诊断还包含严重程度、异常类型、应用代码位置和运行时版本。\n\n'
            '本机暂存报告最多 7 天，共用数据目录的客户端共享此设置。服务端保留启动和诊断明细 30 天，'
            '长期保留安装记录、每日活跃记录和问题汇总。\n\n'
            '反馈提交至 api.feiwenchao.com，邮箱仅用于联系。截图直传至 BaseSkiff 私有存储，'
            '仅发布后的 WebP 可通过链接查看。反馈和截图保留 90 天，已保存的副本无法收回。',
            'Statistics and diagnostics send random installation and event IDs, time, app and OS versions '
            'and architecture to api.feiwenchao.com. Diagnostics also include severity, error type, '
            'app code locations and runtime version.\n\n'
            'Reports stay on this device for up to 7 days. Clients using the same data folder share this '
            'setting. The server keeps launch and diagnostic details for 30 days and retains installation '
            'records, daily activity and issue totals long term.\n\n'
            'Feedback goes to api.feiwenchao.com. Email is for follow-up only. Screenshots go directly to '
            'private BaseSkiff storage. Anyone with the link can view the published WebP. Feedback and '
            'screenshots are kept for 90 days. Saved copies cannot be recalled.'))
        self.details.setWordWrap(True)
        self.details.hide()
        form.addWidget(self.details)

        def show_details(expanded):
            self.disclosure.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)
            self.details.setVisible(expanded)
            height = self.height() - scroll.height() + form.heightForWidth(scroll.viewport().width())
            fit_dialog(self, self.width(), max(270, height))

        self.disclosure.toggled.connect(show_details)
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
