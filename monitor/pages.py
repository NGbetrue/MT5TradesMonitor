"""Local delivery history and per-user notification settings pages."""

from datetime import datetime
from html import escape

from PySide6.QtCore import QEvent, QSignalBlocker, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QFormLayout, QFrame, QGridLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox,
    QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QStackedWidget, QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
)

from . import windows
from .cooldown import CooldownPolicy
from .presentation import format_percent
from .store import normalize_margin_threshold, normalize_threshold


def _label(text, *, hint=False, wrap=False, bold=False):
    widget = QLabel()
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setText(text)
    widget.setWordWrap(wrap)
    if hint:
        widget.setObjectName("hint")
    if bold:
        font = widget.font()
        font.setBold(True)
        widget.setFont(font)
    return widget


def _panel():
    frame = QFrame()
    frame.setObjectName("panel")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(16, 14, 16, 14)
    layout.setSpacing(9)
    return frame, layout


def _table(headers, widths, name):
    widget = QTableWidget(0, len(headers))
    widget.setAccessibleName(name)
    widget.setHorizontalHeaderLabels(headers)
    widget.verticalHeader().hide()
    widget.verticalHeader().setDefaultSectionSize(34)
    widget.horizontalHeader().setMinimumSectionSize(62)
    widget.horizontalHeader().setStretchLastSection(True)
    widget.setShowGrid(False)
    widget.setWordWrap(False)
    widget.setTextElideMode(Qt.TextElideMode.ElideRight)
    widget.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    widget.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    widget.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    widget.setAlternatingRowColors(True)
    for column, width in enumerate(widths):
        widget.setColumnWidth(column, width)
    return widget


def _empty(title, explanation):
    area = QWidget()
    layout = QVBoxLayout(area)
    layout.addStretch()
    for text, header in ((title, True), (explanation, False)):
        line = _label(text, hint=not header, bold=header, wrap=True)
        line.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(line)
    layout.addStretch()
    return area


def _tooltip(text):
    return '<p style="white-space:pre-wrap">' + escape(text) + "</p>"


def _timestamp(value):
    try:
        return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError, OverflowError):
        return "—"


class HistoryPage(QWidget):
    HEADERS = ("触发时间（本机）", "账户", "触发原因", "实际值", "阈值", "渠道 / 目标", "发送结果")
    KEYS = ("time", "account", "reason", "actual", "threshold", "channel", "result")

    def __init__(self, parent):
        super().__init__(parent)
        self._rows = None
        self._messages = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        frame, body = _panel()
        heading = QHBoxLayout()
        heading.addWidget(_label("投递明细", bold=True))
        heading.addStretch()
        self.counter = _label("", hint=True)
        heading.addWidget(self.counter)
        body.addLayout(heading)
        self.table = _table(self.HEADERS, (154, 98, 138, 108, 100, 122, 185), "提醒投递记录")
        self.table.horizontalHeaderItem(6).setToolTip("冷却中的自动告警不补发，不代表风险解除。手动测试不受告警冷却限制。接口受理不代表手机收到或电话接听。")
        self.table.itemSelectionChanged.connect(self._update_details)
        self.table.cellDoubleClicked.connect(self._open_detail)
        self.stack = QStackedWidget()
        self.stack.addWidget(_empty("尚无提醒记录", "预警和测试通知会显示在这里。"))
        self.stack.addWidget(self.table)
        body.addWidget(self.stack, 1)
        layout.addWidget(frame, 1)

        self.details_frame, details_body = _panel()
        details_body.addWidget(_label("所选记录", bold=True))
        self.detail = _label("", wrap=True)
        self.detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self.detail.setMinimumHeight(36)
        details_body.addWidget(self.detail)
        layout.addWidget(self.details_frame)
        self.refresh([])

    @staticmethod
    def _cells(row):
        return (_timestamp(row[0]), *(str(value) if value is not None else "—" for value in row[1:]))

    def _description(self, index):
        cells = self._cells(self._rows[index])
        summary = "\n".join(f"{title}：{value}" for title, value in zip(self.HEADERS, cells))
        message, title = self._messages[index]
        if title:
            return (f'{summary}\n\n语音短标题（仅勾选语音时使用）：{title}'
                    f'\n文字正文快照（仅勾选文字通道时使用，不作语音播报）：\n{message}')
        return f'{summary}\n\n通知正文：\n{message}' if message else summary

    def _update_details(self):
        index = self.table.currentRow()
        if not self._rows or not self.table.selectedItems() or not 0 <= index < len(self._rows):
            self.detail.setText("请选择一条记录。")
            return
        row = self._rows[index]
        self.detail.setText(f"{row[1]}  ·  {row[2]}  ·  {row[5]}\n{row[6]}")

    def _open_detail(self, index, _column):
        if not self._rows or not 0 <= index < len(self._rows):
            return
        popup = QDialog(self)
        popup.setWindowTitle("提醒记录详情")
        popup.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        layout = QVBoxLayout(popup)
        field = QPlainTextEdit()
        field.setAccessibleName("完整提醒记录，可选中复制")
        field.setReadOnly(True)
        field.setPlainText(self._description(index))
        layout.addWidget(field)
        button = QPushButton("关闭")
        button.clicked.connect(popup.close)
        layout.addWidget(button, alignment=Qt.AlignmentFlag.AlignRight)
        popup.resize(470, 305)
        popup.open()

    def refresh(self, rows):
        records, messages = [], []
        for row in sorted(rows, key=lambda item: item.get('time') or 0, reverse=True)[:200]:
            values = dict(row)
            for key in ('actual', 'threshold'):
                if row.get(key) is not None:
                    if row.get('unit') == '%':
                        values[key] = format_percent(row[key])
                    else:
                        unit = ' 美元' if row.get('unit') == 'USD' else '（单位未知）'
                        values[key] = f'{row[key]}{unit}'
            records.append(tuple(values.get(key) for key in self.KEYS))
            messages.append((row.get('message', ''), row.get('title')))
        if self._rows == records and self._messages == messages:
            return
        old_selection = None
        index = self.table.currentRow()
        if self._rows and self.table.selectedItems() and 0 <= index < len(self._rows):
            old_selection = self._rows[index][:-1]
        vertical = self.table.verticalScrollBar().value()
        horizontal = self.table.horizontalScrollBar().value()
        self._rows = records
        self._messages = messages
        self.counter.setText(f"最近 {len(records)} 条")
        self.counter.setToolTip("仅保留最近 200 条提醒记录，按触发时间排序。更早的未完成任务仍在后台按授权处理，不会重新列入此页。")
        self.stack.setCurrentIndex(1 if records else 0)
        self.details_frame.setVisible(bool(records))
        self.table.setUpdatesEnabled(False)
        try:
            with QSignalBlocker(self.table):
                self.table.setRowCount(len(records))
                selected = None
                for number, row in enumerate(records):
                    tooltip = _tooltip(self._description(number))
                    if row[:-1] == old_selection:
                        selected = number
                    for column, value in enumerate(self._cells(row)):
                        item = QTableWidgetItem(value)
                        item.setToolTip(tooltip)
                        if column in (3, 4):
                            item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                        if column == 6:
                            if "冷却" in value:
                                item.setForeground(QColor("#526575"))
                            elif "失败" in value or "未知" in value:
                                item.setForeground(QColor("#9C491C"))
                            elif "受理" in value or "渠道已接受" in value:
                                item.setForeground(QColor("#146553"))
                        self.table.setItem(number, column, item)
                if records:
                    self.table.setCurrentCell(selected if selected is not None else 0, 0)
                self.table.verticalScrollBar().setValue(vertical)
                self.table.horizontalScrollBar().setValue(horizontal)
        finally:
            self.table.setUpdatesEnabled(True)
        self._update_details()


class _AddTargetButtons(QWidget):
    def __init__(self, buttons):
        super().__init__()
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum)
        self._buttons = buttons
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setSpacing(6)
        self._columns = 0
        self._arrange(2)

    def _arrange(self, columns):
        if columns == self._columns:
            return
        if self._columns:
            self._grid.setColumnStretch(self._columns, 0)
            for button in self._buttons:
                self._grid.removeWidget(button)
        self._columns = columns
        for index, button in enumerate(self._buttons):
            row, column = divmod(index, columns)
            self._grid.addWidget(button, row, column, Qt.AlignmentFlag.AlignLeft)
        self._grid.setColumnStretch(columns, 1)

    def resizeEvent(self, event):
        width = sum(button.sizeHint().width() for button in self._buttons) + self._grid.spacing() * (len(self._buttons) - 1)
        self._arrange(len(self._buttons) if event.size().width() >= width else 2)
        super().resizeEvent(event)


class SettingsPage(QWidget):
    _ACTION_SCALE = 1.25
    PAGE_SIZE = 32
    CHANNELS = {"webhook": "Webhook", "feishu": "飞书（已有）", "smtp": "SMTP 邮件", "qq": "QQ 官方机器人",
                "spug_xsend": "Spug 直发", "spug": "Spug 旧模板已停用"}

    def __init__(self, parent, on_add, on_test, on_remove, *, on_edit=None, on_defaults=None, on_cooldown=None, on_export=None, on_import=None):
        super().__init__(parent)
        self._on_add = on_add
        self._on_edit = on_edit
        self._on_test = on_test
        self._on_remove = on_remove
        self._on_defaults = on_defaults
        self._on_cooldown = on_cooldown
        self._policy = None
        self._transfer_actions = on_export, on_import
        self._defaults = None
        self._targets = None
        self._row_buttons = {}
        self._positions = {}
        self._page = 0
        self._visible = None
        self._startup = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.tabs = QTabWidget()
        self.tabs.setAccessibleName("通知设置分区")
        layout.addWidget(self.tabs)
        frame, body = _panel()
        body.setContentsMargins(8, 14, 8, 14)
        self.tabs.addTab(frame, "通知目标")
        heading = QHBoxLayout()
        heading.addWidget(_label("收件目标", bold=True))
        heading.addStretch()
        self.target_counter = _label("", hint=True)
        heading.addWidget(self.target_counter)
        body.addLayout(heading)
        self.add_webhook_button = QPushButton("新增 Webhook")
        self.add_webhook_button.setToolTip("支持企业微信群机器人、飞书群机器人和接收 JSON 的 HTTPS Webhook。")
        self.add_email_button = QPushButton("新增邮箱")
        self.add_qq_button = QPushButton("新增 QQ 官方机器人")
        self.add_spug_button = QPushButton("新增 Spug 直发")
        self.add_spug_button.setToolTip("用开发者 Token 或 App Key 配置付费通道：微信公众号、语音、邮件、App。")
        adds = (("smtp", self.add_email_button), ("qq", self.add_qq_button), ("spug_xsend", self.add_spug_button), ("webhook", self.add_webhook_button))
        for kind, button in adds:
            button.setObjectName("primary")
            button.clicked.connect(lambda _checked=False, channel=kind: self._on_add(channel))
        body.addWidget(_AddTargetButtons([button for kind, button in adds]))
        self.table = _table(("目标名称", "渠道", "操作"), (220, 110, round(195 * self._ACTION_SCALE)), "通知目标列表")
        header = self.table.horizontalHeader()
        header.setMinimumSectionSize(36)
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.table.verticalHeader().setDefaultSectionSize(round(max(38, self.fontMetrics().height() + 18) * self._ACTION_SCALE))
        self.table.cellDoubleClicked.connect(lambda row, column: self._edit(self._target_at(row)) if column < 2 else None)
        self.table.installEventFilter(self)
        self.stack = QStackedWidget()
        self.stack.addWidget(_empty("尚无通知目标", "添加目标后，请在账户行分配收件人。"))
        self.stack.addWidget(self.table)
        body.addWidget(self.stack, 1)
        self.pager = QWidget()
        pager = QHBoxLayout(self.pager)
        pager.setContentsMargins(0, 0, 0, 0)
        pager.addStretch()
        self.prev_page = QPushButton("上一页")
        self.prev_page.clicked.connect(lambda: self._show_targets(self._page - 1))
        self.page_label = _label("", hint=True)
        self.next_page = QPushButton("下一页")
        self.next_page.clicked.connect(lambda: self._show_targets(self._page + 1))
        for control in (self.prev_page, self.page_label, self.next_page):
            pager.addWidget(control)
        body.addWidget(self.pager)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        general = QWidget()
        general_layout = QVBoxLayout(general)
        general_layout.setContentsMargins(8, 8, 8, 8)
        general_layout.setSpacing(8)
        scroll.setWidget(general)
        self.tabs.addTab(scroll, "通用设置与移植")

        defaults_frame, defaults_body = _panel()
        defaults_body.addWidget(_label("新账户的默认阈值", bold=True))
        defaults_frame.setToolTip("默认阈值只用于新识别的账户，不会更改已有账户。")
        form = QFormLayout()
        self.threshold_edit = QLineEdit()
        self.threshold_edit.setAccessibleName("默认浮亏上限（美元）")
        self.threshold_edit.setMaxLength(64)
        self.margin_edit = QLineEdit()
        self.margin_edit.setAccessibleName("默认保证金比下限（%）")
        self.margin_edit.setPlaceholderText("留空关闭此项，例如 150 表示 150%")
        self.margin_edit.setMaxLength(64)
        form.addRow("浮亏上限（美元）", self.threshold_edit)
        form.addRow("保证金比下限（%）", self.margin_edit)
        defaults_body.addLayout(form)
        self.defaults_note = _label("", hint=True, wrap=True)
        self.defaults_note.hide()
        defaults_body.addWidget(self.defaults_note)
        buttons = QHBoxLayout()
        self.save_defaults_button = QPushButton("保存默认阈值")
        self.save_defaults_button.setObjectName("primary")
        self.save_defaults_button.setEnabled(on_defaults is not None)
        self.save_defaults_button.clicked.connect(self._save_defaults)
        buttons.addWidget(self.save_defaults_button)
        self.restore_defaults_button = QPushButton("撤销修改")
        self.restore_defaults_button.setToolTip("重新载入已保存的通用默认阈值。")
        self.restore_defaults_button.clicked.connect(self._restore_defaults)
        buttons.addWidget(self.restore_defaults_button)
        buttons.addStretch()
        defaults_body.addLayout(buttons)
        general_layout.addWidget(defaults_frame)

        interval_frame, interval_body = _panel()
        interval_body.addWidget(_label('自动告警间隔', bold=True))
        interval_body.addWidget(_label('同一收件目标按间隔发送，不区分告警类型。不同目标互不影响；手动测试不限。', hint=True, wrap=True))
        interval_form = QFormLayout()
        self.scope_box = QComboBox()
        self.scope_box.setAccessibleName('自动告警间隔的账号范围')
        self.scope_box.addItem('所有账号共用（默认）', 'shared')
        self.scope_box.addItem('每个账号独立', 'account')
        self.scope_box.setToolTip('共用：不同账号发往同一收件目标时共用间隔；独立：每个账号分别计时。Spug 按实际凭证识别。')
        interval_form.addRow('计时范围', self.scope_box)
        self.normal_minutes_edit, self.spug_minutes_edit = QLineEdit(), QLineEdit()
        for field, name in ((self.normal_minutes_edit, '普通渠道'), (self.spug_minutes_edit, 'Spug 直发')):
            field.setAccessibleName(name + '的自动告警间隔（分钟）')
            field.setMaxLength(32)
            field.setPlaceholderText('1–1440 整分钟')
            interval_form.addRow(name + '（分钟）', field)
        interval_body.addLayout(interval_form)
        self.cooldown_note = _label('', hint=True, wrap=True)
        self.cooldown_note.hide()
        interval_body.addWidget(self.cooldown_note)
        interval_buttons = QHBoxLayout()
        self.save_cooldown_button = QPushButton('保存告警间隔')
        self.save_cooldown_button.setObjectName('primary')
        self.save_cooldown_button.setEnabled(on_cooldown is not None)
        self.save_cooldown_button.clicked.connect(self._save_policy)
        interval_buttons.addWidget(self.save_cooldown_button)
        self.restore_cooldown_button = QPushButton('撤销间隔修改')
        self.restore_cooldown_button.clicked.connect(self._restore_policy)
        interval_buttons.addWidget(self.restore_cooldown_button)
        interval_buttons.addStretch()
        interval_body.addLayout(interval_buttons)
        general_layout.addWidget(interval_frame)

        transfer_frame, transfer_body = _panel()
        transfer_body.addWidget(_label("配置文件", bold=True))
        warning = _label("导出文件包含明文凭据，请妥善保管。", wrap=True)
        warning.setStyleSheet("color: #88511e;")
        transfer_body.addWidget(warning)
        transfer_row = QHBoxLayout()
        self.export_button = QPushButton("导出 JSON")
        self.import_button = QPushButton("导入配置")
        for button, handler in ((self.export_button, on_export), (self.import_button, on_import)):
            button.setEnabled(handler is not None)
            if handler is not None:
                button.clicked.connect(lambda _checked=False, callback=handler: callback())
            transfer_row.addWidget(button)
        transfer_row.addStretch()
        transfer_body.addLayout(transfer_row)
        self.transfer_note = _label("请先保存或撤销未保存的阈值、告警间隔，再导出或导入配置。", hint=True, wrap=True)
        self.transfer_note.hide()
        transfer_body.addWidget(self.transfer_note)
        self.threshold_edit.textChanged.connect(self._update_transfer_actions)
        self.margin_edit.textChanged.connect(self._update_transfer_actions)
        self.scope_box.currentIndexChanged.connect(self._update_transfer_actions)
        self.normal_minutes_edit.textChanged.connect(self._update_transfer_actions)
        self.spug_minutes_edit.textChanged.connect(self._update_transfer_actions)
        general_layout.addWidget(transfer_frame)

        startup_frame, startup_body = _panel()
        startup_body.addWidget(_label("运行与登录", bold=True))
        startup_row = QHBoxLayout()
        self.autostart = QCheckBox("当前 Windows 用户登录后自动启动")
        self.autostart.clicked.connect(self._change_autostart)
        startup_row.addWidget(self.autostart)
        startup_row.addStretch()
        refresh_button = QPushButton("重查启动项")
        refresh_button.clicked.connect(self._read_autostart)
        startup_row.addWidget(refresh_button)
        startup_body.addLayout(startup_row)
        self.autostart_note = _label("", hint=True, wrap=True)
        startup_body.addWidget(self.autostart_note)
        self.autostart.setToolTip("仅在此用户登录后启动。断开远程桌面通常不影响监控；注销、关机或睡眠会中断。")
        general_layout.addWidget(startup_frame)
        general_layout.addStretch()
        self.refresh([], {"threshold": "50.00", "margin_threshold": None}, CooldownPolicy())
        self._read_autostart()

    def _target_at(self, row):
        item = self.table.item(row, 0) if 0 <= row < self.table.rowCount() else None
        return item.data(Qt.ItemDataRole.UserRole) if item is not None else None

    def _selected_id(self):
        selected = self.table.selectedItems()
        return self._target_at(selected[0].row()) if selected else None

    def select_target(self, target_id):
        if target_id in self._positions:
            page, row = divmod(self._positions[target_id], self.PAGE_SIZE)
            self.tabs.setCurrentIndex(0)
            if page != self._page:
                self._show_targets(page, target_id)
            self.table.selectRow(row)
            self.table.scrollToItem(self.table.item(row, 0))
            self.table.setFocus(Qt.FocusReason.OtherFocusReason)
            return True
        self.table.clearSelection()
        self.table.setCurrentCell(-1, -1)
        return False

    def eventFilter(self, watched, event):
        if (watched is self.table and event.type() == QEvent.Type.KeyPress
                and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)):
            if not event.isAutoRepeat():
                self._edit(self._selected_id())
            return True
        return super().eventFilter(watched, event)

    def _edit(self, target_id):
        if self._on_edit is not None and self._kind(target_id) in self.CHANNELS:
            self._on_edit(target_id)

    def row_actions(self, target_id):
        return self._row_buttons.get(target_id)

    def _action_cell(self, target_id, name, kind):
        cell = QWidget(self.table)
        box = QHBoxLayout(cell)
        box.setContentsMargins(4, 2, 4, 2)
        box.setSpacing(5)
        test_name = "测试主动告警" if kind == "qq" else "测试通知"
        test_tip = ("测试主动告警：仅测试此 QQ 群，不含账户信息，无需先发消息或 @机器人。"
                    if kind == "qq" else "仅测试此目标，不含账户信息。")
        edit_tip = "也可双击目标或选中后按回车编辑。"
        if kind == "spug_xsend":
            test_name = "测试 Spug 直发，可能计费"
            test_tip = "每次确认都尝试发送，所选通道都可能计费，包括不选语音的测试。手动测试不受本机告警冷却限制，也不占用冷却。"
        elif kind == "spug":
            test_tip = "旧模板已停用，不能测试。请点「编辑」重配为 Spug 直发。"
            edit_tip = "重配为 Spug 直发。旧模板不再发送，新目标须重新授权。"
        else:
            test_tip += " 每次点击都尝试发送，不受本机告警冷却限制，也不占用冷却。"
        buttons = []
        for label, description, tip, supported in (
            ("测试", test_name, test_tip, kind in self.CHANNELS and kind != 'spug'),
            ("编辑", "编辑", edit_tip, self._on_edit is not None and kind in self.CHANNELS),
            ("删除", "删除", "确认后，撤销此目标已分配的授权。", True),
        ):
            button = QPushButton(label, cell)
            scaled_size = button.sizeHint() * self._ACTION_SCALE
            font = button.font()
            if font.pointSizeF() > 0:
                font.setPointSizeF(font.pointSizeF() * self._ACTION_SCALE)
            else:
                font.setPixelSize(max(1, round(font.pixelSize() * self._ACTION_SCALE)))
            button.setFont(font)
            button.setMinimumSize(scaled_size.expandedTo(button.sizeHint()))
            button.setAccessibleName(f"{name} · {description}")
            button.setToolTip(tip if supported or kind == 'spug' else "此渠道不支持此操作。")
            button.setEnabled(supported)
            button.setProperty("targetKey", target_id)
            if supported:
                button.clicked.connect(self._click_row)
            box.addWidget(button)
            buttons.append(button)
        self._row_buttons[target_id] = tuple(buttons)
        return cell

    def _click_row(self):
        button = self.sender()
        target_id = button.property("targetKey") if button is not None else None
        buttons = self._row_buttons.get(target_id, ())
        if button in buttons and self.select_target(target_id):
            callback = (self._on_test, self._on_edit, self._on_remove)[buttons.index(button)]
            if callback is not None:
                callback(target_id)

    def _kind(self, selected):
        index = self._positions.get(selected)
        return self._targets[index][2] if index is not None else None

    def _defaults_status(self, message):
        self.defaults_note.setText(message)
        self.defaults_note.setVisible(bool(message))

    def _dirty_defaults(self):
        return self._defaults is not None and self._defaults != (self.threshold_edit.text(), self.margin_edit.text() or None)

    def _dirty_policy(self):
        policy = self._policy
        return policy is not None and ((policy.scope, str(policy.normal_minutes), str(policy.spug_minutes)) !=
            (self.scope_box.currentData(), self.normal_minutes_edit.text(), self.spug_minutes_edit.text()))

    def has_unsaved_settings(self):
        return self._dirty_defaults() or self._dirty_policy()

    def _policy_status(self, message):
        self.cooldown_note.setText(message)
        self.cooldown_note.setVisible(bool(message))

    def _restore_policy(self):
        if self._policy is not None:
            self.scope_box.setCurrentIndex(self.scope_box.findData(self._policy.scope))
            self.normal_minutes_edit.setText(str(self._policy.normal_minutes))
            self.spug_minutes_edit.setText(str(self._policy.spug_minutes))
            self._policy_status('')
            self._update_transfer_actions()

    def _save_policy(self):
        if self._on_cooldown is None:
            return
        minutes = []
        try:
            for field, name in ((self.normal_minutes_edit, '普通渠道'), (self.spug_minutes_edit, 'Spug')):
                value = field.text().strip()
                if not value.isascii() or not value.isdecimal() or not 1 <= int(value) <= 1440:
                    raise ValueError(name + '的间隔须为 1–1440 的整分钟数。')
                minutes.append(int(value))
            policy = CooldownPolicy(self.scope_box.currentData(), *minutes)
            result = self._on_cooldown(policy)
        except ValueError as error:
            self._policy_status(str(error))
            return
        if result is False:
            self._policy_status('告警间隔未保存。可保留当前输入后重试。')
            return
        self._policy = policy
        self._restore_policy()
        self._policy_status('告警间隔已保存。')

    def _update_transfer_actions(self):
        dirty = self.has_unsaved_settings()
        self.transfer_note.setVisible(dirty)
        self.restore_defaults_button.setEnabled(self._dirty_defaults())
        self.restore_cooldown_button.setEnabled(self._dirty_policy())
        tips = ("导出通知目标、凭据、通用阈值、监控时段与告警间隔，不含账户授权。", "新版 JSON 可同步告警间隔；旧 JSON 或 .mt5cfg 未提供的设置保留本机值。")
        for button, handler, tip in zip((self.export_button, self.import_button), self._transfer_actions, tips):
            button.setEnabled(not dirty and handler is not None)
            button.setToolTip(self.transfer_note.text() if dirty else tip)

    def _restore_defaults(self):
        if self._defaults is not None:
            self.threshold_edit.setText(self._defaults[0])
            self.margin_edit.setText(self._defaults[1] or "")
            self._update_transfer_actions()
            self._defaults_status("")

    def _save_defaults(self):
        if self._on_defaults is None:
            return
        loss = self.threshold_edit.text().strip()
        floor = self.margin_edit.text().strip() or None
        try:
            values = normalize_threshold(loss), normalize_margin_threshold(floor)
            result = self._on_defaults(loss, floor)
        except ValueError as error:
            self._defaults_status(str(error))
            return
        if result is False:
            self._defaults_status("未保存默认阈值。可保留当前输入后重试。")
            return
        self._defaults = values
        self._restore_defaults()
        self._defaults_status("默认阈值已保存，仅对以后首次识别的账户生效。")

    def refresh(self, targets, defaults=None, policy=None):
        if policy is not None and policy != self._policy:
            dirty = self._dirty_policy()
            self._policy = policy
            if dirty and self._dirty_policy():
                self._update_transfer_actions()
                self._policy_status('已保存的间隔有变；保留你的草稿。可撤销间隔修改以重新载入。')
            else:
                self._restore_policy()
        if defaults is not None:
            values = defaults["threshold"], defaults["margin_threshold"]
            if values != self._defaults:
                dirty = self._dirty_defaults()
                self._defaults = values
                if dirty and self._dirty_defaults():
                    self._update_transfer_actions()
                    self._defaults_status("已保存的默认值已更新；保留了你正在编辑的草稿。点「撤销修改」可重新载入。")
                else:
                    self._restore_defaults()
        records = [(target["id"], target["name"], target["kind"]) for target in targets]
        if records == self._targets:
            return
        current = self._selected_id()
        self._targets = records
        self._positions = {record[0]: index for index, record in enumerate(records)}
        self.target_counter.setText(f"共 {len(records)} 个目标")
        self.stack.setCurrentIndex(1 if records else 0)
        page = self._positions[current] // self.PAGE_SIZE if current in self._positions else self._page
        self._show_targets(page, current)

    def _show_targets(self, page, current=None):
        total = max(1, (len(self._targets) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        self._page = max(0, min(page, total - 1))
        self.pager.setVisible(total > 1)
        self.prev_page.setEnabled(self._page > 0)
        self.next_page.setEnabled(self._page + 1 < total)
        self.page_label.setText(f"第 {self._page + 1} / {total} 页")
        first = self._page * self.PAGE_SIZE
        records = self._targets[first:first + self.PAGE_SIZE]
        if records == self._visible:
            return
        self._visible = records
        self._row_buttons.clear()
        with QSignalBlocker(self.table):
            self.table.setRowCount(len(records))
            self.table.clearSelection()
            selected = None
            for row, (target_id, name, kind) in enumerate(records):
                channel = self.CHANNELS.get(kind, "未知渠道")
                for column, value in enumerate((name, channel)):
                    item = QTableWidgetItem(value)
                    item.setToolTip(_tooltip(f"{name} · {channel}"))
                    if column == 0:
                        item.setData(Qt.ItemDataRole.UserRole, target_id)
                    self.table.setItem(row, column, item)
                self.table.setCellWidget(row, 2, self._action_cell(target_id, name, kind))
                if target_id == current:
                    selected = row
            if selected is not None:
                self.table.setCurrentCell(selected, 0)
            else:
                self.table.setCurrentCell(-1, -1)

    def _read_autostart(self):
        try:
            self._startup = windows.autostart_enabled()
        except OSError as error:
            self.autostart.setEnabled(False)
            self.autostart_note.setText(f"启动项状态未知：{error}")
            self.autostart_note.show()
            return
        self.autostart.setEnabled(True)
        self.autostart.setChecked(self._startup)
        self.autostart_note.clear()
        self.autostart_note.hide()

    def _confirm_autostart(self, wanted):
        box = QMessageBox(self)
        box.setWindowTitle("更改登录启动项")
        box.setIcon(QMessageBox.Icon.Question)
        box.setText("开启当前用户登录后自动启动？" if wanted else "关闭当前用户登录后自动启动？")
        box.setInformativeText("只更改当前 Windows 用户的登录启动项；不会影响其他用户，也不会在未登录时运行。")
        confirm = box.addButton("确认开启" if wanted else "确认关闭", QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        return box.clickedButton() is confirm

    def _change_autostart(self, wanted):
        if not self._confirm_autostart(wanted):
            self.autostart.setChecked(self._startup)
            return
        try:
            windows.set_autostart(wanted)
        except OSError as error:
            self.autostart.setChecked(self._startup)
            self.autostart_note.setText(f"未能更改登录启动项：{error} 可点「重查启动项」核对当前状态。")
            self.autostart_note.show()
            return
        self._read_autostart()
