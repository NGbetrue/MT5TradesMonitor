"""账户总览：金额列始终为美元；所有操作绑定账户 ID，而非会变动的行号。"""

from PySide6.QtCore import QEvent, QSignalBlocker, Qt, QTime
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QFormLayout, QFrame, QHBoxLayout, QHeaderView, QLabel,
    QInputDialog, QLineEdit, QPushButton, QSizePolicy, QTableWidget, QTableWidgetItem, QTimeEdit, QToolButton, QVBoxLayout, QWidget,
)

from .presentation import format_percent, format_time, format_usd_profit, mask_login, signed_usd_profit
from .schedule import MonitorSchedule


_HEADERS = ("账户 / 账号", "原币", "净浮动盈亏\n（美元）", "浮亏上限\n（美元）", "保证金比", "下限 · %", "监控状态", "盈亏更新时间", "提醒", "通知目标")
ACCOUNT, CURRENCY, PNL, LOSS_LIMIT, LEVEL, FLOOR, STATE, UPDATED, ENABLED, ROUTES = range(len(_HEADERS))
_INTERRUPTED = ("offline", "mismatch")


def _label(text, *, hint=False):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    if hint:
        label.setObjectName("hint")
    return label


def _last_status(account):
    risks = []
    if account['breached']:
        risks.append('浮亏')
    if account.get('margin_breached'):
        risks.append('保证金比')
    if risks:
        return '上次' + '、'.join(risks) + '触线'
    if account['health'] in ('mismatch', 'offline', 'unsupported'):
        return '上次' + {'mismatch': '身份不符', 'offline': '数据中断', 'unsupported': '币种不支持'}[account['health']]
    return '上次未触线' if account.get('last_ok') is not None else '尚无有效读数'


def _status(account, paused=False):
    health = account["health"]
    if paused:
        return '时段外·已暂停\n' + _last_status(account), '#59647d'
    margin_alarm = account.get("margin_breached", False)
    current_alarm = margin_alarm and account.get("margin_state") == "ok"
    if health == "mismatch":
        return "身份不符\n采集停止", "#8e3c26"
    if health == "offline":
        return "数据中断", "#9d5d15"
    if health == "unsupported":
        return ("金额暂停\n保证金比触线", "#a6352b") if current_alarm else ("币种不支持\n金额暂停", "#89591c")
    if health != "ok":
        return ('等待新读数\n' + _last_status(account) if account.get('last_ok') is not None else '等待采集'), '#526575'
    if account["breached"]:
        return ("双项触线" if current_alarm else "浮亏已超线"), "#a6352b"
    if margin_alarm:
        return ("保证金比触线" if current_alarm else "保证金比\n上次已触线"), "#a6352b"
    if account.get("margin_threshold") and account.get("margin_state") in ("stale", "invalid", "waiting"):
        return "浮亏线内\n保证金比待核", "#89591c"
    return ("线内" if account.get("margin_state") == "ok" and account.get("margin_threshold") else "浮亏线内"), "#176758"


def _rank(account):
    health = account["health"]
    rank = 0 if health in _INTERRUPTED else 1 if _in_alarm(account) else 2 if health == "unsupported" else 3
    return rank, account["currency"] != "USC", account["name"].casefold(), account["id"]


def _in_alarm(account):
    return bool(account["breached"] or account.get("margin_breached"))


def _pnl(account, paused=False):
    value = "—"
    if account.get("last_ok") is not None:
        if "pnl_usd" in account:
            value = format_usd_profit(account["pnl_usd"])
        elif account["health"] != "unsupported":
            value = signed_usd_profit(account.get("currency"), account.get("profit"))
    if value == "—":
        return value, "尚无已核实的美元净浮动盈亏。"
    if paused or account["health"] != "ok":
        return f"{value}\n上次有效值", f"上次有效净浮动盈亏：{value} 美元（非实时）。"
    return value, f"全账户净浮动盈亏：{value} 美元。正数为浮盈，负数为浮亏。"


def _level(account, paused=False):
    value, state = account.get("margin_level"), account.get("margin_state", "waiting")
    if state == "no_margin":
        return ('上次无占用', '上次确认无保证金占用；目前未采集。') if paused else ('无保证金占用', '无保证金占用；本次保证金比不适用。')
    formatted = format_percent(value)
    if formatted != "—":
        if state == "ok" and not paused:
            return formatted, f"终端保证金比：{formatted}。"
        reason = "本次无效" if state == "invalid" else "非实时"
        return f"{formatted}\n旧值 · {reason}", f"保留上次有效保证金比 {formatted}；{reason}，不能据此判断风险解除。"
    if state == "invalid" or value is not None:
        return "读数无效", "终端未返回有效保证金比；没有可用的比例。"
    return "暂无读数", "当前没有可用的保证金比。"


def _interval(start, end):
    return f"{start} 至 {'次日 ' if end < start else ''}{end}"


class _ScheduleDialog(QDialog):
    def __init__(self, parent, schedule, save):
        super().__init__(parent)
        self.setWindowTitle('监控时段')
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(370, 245)
        self.save = save
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        self.mode = QComboBox()
        self.mode.setAccessibleName('监控时段模式')
        self.mode.addItem('全天', 'all_day')
        self.mode.addItem('自定义（每天）', 'daily')
        self.mode.setCurrentIndex(self.mode.findData(schedule.mode))
        form.addRow('监控模式', self.mode)
        self.start, self.end = QTimeEdit(), QTimeEdit()
        for control, title, value in ((self.start, '开始', schedule.start), (self.end, '结束', schedule.end)):
            control.setAccessibleName(title + '时间')
            control.setDisplayFormat('HH:mm')
            control.setTime(QTime.fromString(value, 'HH:mm'))
            form.addRow(title + '（HH:mm）', control)
        self.hint = _label('', hint=True)
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        self.error = _label('')
        self.error.setStyleSheet('color:#973c29;')
        self.error.setWordWrap(True)
        self.error.hide()
        layout.addWidget(self.error)
        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = QPushButton('取消')
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        self.apply_button = QPushButton('应用')
        self.apply_button.setObjectName('primary')
        self.apply_button.setDefault(True)
        self.apply_button.clicked.connect(self._apply)
        buttons.addWidget(self.apply_button)
        layout.addLayout(buttons)
        self.mode.currentIndexChanged.connect(self._preview)
        self.start.timeChanged.connect(self._preview)
        self.end.timeChanged.connect(self._preview)
        self._preview()

    def _times(self):
        return self.start.time().toString('HH:mm'), self.end.time().toString('HH:mm')

    def _preview(self):
        daily = self.mode.currentData() == 'daily'
        self.start.setEnabled(daily)
        self.end.setEnabled(daily)
        start, end = self._times()
        span = '每天 ' + _interval(start, end) + '（结束时暂停）。' if daily else '全天自动监控。'
        self.hint.setText('按 VPS 本机时间。' + span + '手动测试不受时段限制。')
        self.error.hide()

    def _apply(self):
        try:
            start, end = self._times()
            if self.mode.currentData() == 'daily' and start == end:
                raise ValueError('开始与结束不能相同。如要整天监控，请选「全天」。')
            candidate = MonitorSchedule(self.mode.currentData(), start, end)
            self.save(candidate)
        except ValueError as error:
            self.error.setText(str(error))
            self.error.show()
            return
        self.accept()


class _MarginLimitEdit(QLineEdit):
    def __init__(self):
        super().__init__()
        self._exact = ""

    def set_saved(self, value):
        self._exact = value or ""
        self._render(self.hasFocus())

    def _render(self, editing):
        if self.isModified():
            return
        text = self._exact if editing or not self._exact else format_percent(self._exact).removesuffix("%")
        if text != self.text():
            self.setText(text)

    def focusInEvent(self, event):
        self._render(True)
        super().focusInEvent(event)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self._render(False)


class OverviewPage(QWidget):
    def __init__(self, parent, actions):
        super().__init__(parent)
        self.actions = actions
        self._accounts, self._targets = {}, {}
        self._ids = []
        self._updating = False
        self._controls = {}
        self._schedule = MonitorSchedule()
        self._paused = False
        self.schedule_dialog = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        schedule_bar = QHBoxLayout()
        schedule_bar.addWidget(_label('监控时段', hint=True))
        self.schedule_summary = _label('全天')
        self.schedule_summary.setAccessibleName('已保存的监控时段，按 VPS 本机时间')
        schedule_bar.addWidget(self.schedule_summary)
        self.schedule_status = _label('')
        schedule_bar.addWidget(self.schedule_status)
        schedule_bar.addStretch()
        self.schedule_button = QPushButton('修改时段')
        self.schedule_button.setAccessibleName('修改监控时段')
        self.schedule_button.setToolTip('设置按 VPS 本机时间每天自动监控的时段。')
        self.schedule_button.clicked.connect(self._edit_schedule)
        schedule_bar.addWidget(self.schedule_button)
        layout.addLayout(schedule_bar)
        cards = QHBoxLayout()
        cards.setSpacing(10)
        self.count_labels = {}
        for key, caption, note, color in (
            ("all", "账户总数", "本机监控的账户", "#23485a"),
            ("breach", "已超线账户", "两项按账户去重，含上次触线", "#a04436"),
            ("offline", "数据中断", "断连、无响应或绑定不符", "#985d1d"),
        ):
            frame = QFrame()
            frame.setObjectName("card")
            box = QVBoxLayout(frame)
            box.setContentsMargins(16, 10, 16, 10)
            box.setSpacing(3)
            box.addWidget(_label(caption))
            value = _label("0")
            value.setStyleSheet(f"font-size: 26px; font-weight: bold; color: {color};")
            box.addWidget(value)
            frame.setToolTip(note)
            self.count_labels[key] = value
            cards.addWidget(frame, 1)
        layout.addLayout(cards)

        panel = QFrame()
        panel.setObjectName("panel")
        table_box = QVBoxLayout(panel)
        table_box.setContentsMargins(12, 10, 12, 9)
        table_box.setSpacing(8)
        toolbar = QHBoxLayout()
        title = _label("账户列表")
        title.setStyleSheet("font-size: 16px; font-weight: bold;")
        toolbar.addWidget(title)
        toolbar.addStretch()
        self.add_button = QPushButton("重新识别本机 MT5")
        self.add_button.setObjectName("primary")
        self.add_button.clicked.connect(lambda: self.actions["add"]())
        toolbar.addWidget(self.add_button)
        self.selected_buttons = []
        for key, title in (("probe", "测试连接"), ("test", "测试通知"), ("qq_test", "测试主动告警"), ("remove", "停止监控")):
            button = QPushButton(title)
            if key == "remove":
                button.setToolTip("只停止监控该账户，不退出 MT5；需要时可重新识别加入。")
            button.clicked.connect(lambda checked=False, action=key: self._selected_action(action))
            toolbar.addWidget(button)
            if key == "qq_test":
                self.qq_test_button = button
            else:
                self.selected_buttons.append(button)
        table_box.addLayout(toolbar)
        self.discovery_label = _label("等待识别本机 MT5。")
        self.discovery_label.setAccessibleName("本机终端识别状态")
        self.discovery_label.setWordWrap(True)
        table_box.addWidget(self.discovery_label)
        self.table = QTableWidget(0, len(_HEADERS))
        self.table.setAccessibleName("账户监控列表")
        self.table.setHorizontalHeaderLabels(_HEADERS)
        self.table.horizontalHeaderItem(PNL).setToolTip("全账户净浮动盈亏（美元）：＋为浮盈，－为浮亏。")
        self.table.horizontalHeaderItem(LOSS_LIMIT).setToolTip("填写正数美元金额；只有浮亏达到或超过此上限才触发金额提醒。")
        self.table.horizontalHeaderItem(LEVEL).setToolTip("保证金比显示到两位小数；预警比较使用未经舍入的读数。")
        self.table.horizontalHeaderItem(FLOOR).setToolTip("保证金比低于或等于下限时提醒。点击编辑完整精度；留空关闭。")
        self.table.horizontalHeaderItem(UPDATED).setToolTip("最近一次核实美元净浮动盈亏的本机时间。中断后保留原时间。")
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(54)
        header = self.table.horizontalHeader()
        header.setHighlightSections(False)
        header.setMinimumSectionSize(44)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column, width in enumerate((140, 45, 99, 88, 95, 88, 98, 102, 58, 88)):
            self.table.setColumnWidth(column, width)
        self.table.setMinimumHeight(145)
        self.table.currentCellChanged.connect(self._selection_changed)
        self.table.cellDoubleClicked.connect(self._edit_name)
        table_box.addWidget(self.table, 1)
        self.empty = _label("暂无账户，请先在本机登录 MT5。", hint=True)
        self.empty.setToolTip("请使用运行 MT5 的同一 Windows 用户和会话，不用填写 MT5 密码。")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setWordWrap(True)
        table_box.addWidget(self.empty, 1)
        self.detail_toggle = QToolButton()
        self.detail_toggle.setText("账户详情")
        self.detail_toggle.setCheckable(True)
        self.detail_toggle.setAutoRaise(True)
        self.detail_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.detail_toggle.setArrowType(Qt.ArrowType.RightArrow)
        table_box.addWidget(self.detail_toggle, 0, Qt.AlignmentFlag.AlignLeft)
        self.detail = _label("", hint=True)
        self.detail.setWordWrap(True)
        self.detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.detail.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        table_box.addWidget(self.detail)
        self.detail_toggle.toggled.connect(self._expand_details)
        layout.addWidget(panel, 1)

        self.refresh([], [])

    def _edit_schedule(self):
        if self.schedule_dialog is not None:
            self.schedule_dialog.raise_()
            return
        opened = self._schedule

        def save(candidate):
            if self._schedule != opened:
                raise ValueError('已保存的监控时段有变。请取消并重新打开，核对后再应用。')
            self.actions['schedule'](candidate)

        self.schedule_dialog = _ScheduleDialog(self, opened, save)
        self.schedule_dialog.finished.connect(self._schedule_closed)
        self.schedule_dialog.open()

    def _schedule_closed(self, _result):
        self.schedule_dialog = None

    def set_discovery_status(self, text):
        status = str(text) if text else "等待识别本机 MT5。"
        self.discovery_label.setToolTip(status)
        if self._paused:
            status = '自动识别已暂停；手动测试仍可用。'
            self.discovery_label.setToolTip('到下一个监控时段会重新识别本机 MT5；暂停时不自动采集或触发报警。')
        elif status.startswith('未发现本机 MT5。'):
            status = '未发现本机 MT5'
        self.discovery_label.setText(status)

    def _expand_details(self, expanded):
        self.detail_toggle.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)
        self.detail.setVisible(expanded and self.selected_id() is not None)

    def _edit_name(self, row, column):
        if column != ACCOUNT or not 0 <= row < len(self._ids):
            return
        account_id = self._ids[row]
        account = self._accounts.get(account_id)
        if account is None:
            return
        name, accepted = QInputDialog.getText(
            self, "修改账户备注", "备注会出现在通知中，请勿填写完整账号或个人资料。", text=account["name"])
        if accepted and name.strip() != account["name"] and account_id in self._accounts:
            self._row_action("rename", account_id, name.strip())

    def selected_id(self):
        row = self.table.currentRow()
        return self._ids[row] if 0 <= row < len(self._ids) else None

    def _select(self, account_id):
        if account_id in self._ids and self.selected_id() != account_id:
            self.table.setCurrentCell(self._ids.index(account_id), 0)

    def _selected_action(self, action, *args):
        account_id = self.selected_id()
        if account_id in self._accounts:
            self.actions[action](account_id, *args)

    def _row_action(self, action, account_id, *args):
        if not self._updating and account_id in self._accounts:
            self._select(account_id)
            self.actions[action](account_id, *args)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.FocusIn and not self._updating:
            account_id = watched.property("boundRow")
            if account_id:
                self._select(account_id)
        return super().eventFilter(watched, event)

    def _commit(self, account_id, editor, key):
        if self._updating or not editor.isModified():
            return
        value = editor.text().strip()
        if key == "margin_threshold" and not value:
            value = None
        editor.setModified(False)
        if account_id in self._accounts and value != self._accounts[account_id].get(key):
            self._row_action(key, account_id, value)
            if account_id in self._controls:
                saved = self._accounts[account_id].get(key)
                if key == "margin_threshold":
                    self._controls[account_id][3].set_saved(saved)
                else:
                    self._controls[account_id][0].setText(saved or "")

    def _build_rows(self, ids, keep_edit=False):
        if keep_edit:
            for row in reversed(range(len(self._ids))):
                key = self._ids[row]
                if key not in self._accounts:
                    self.table.removeRow(row)
                    del self._controls[key]
        else:
            self.table.setRowCount(0)
            self._controls.clear()
        self._ids = ids
        self.table.setRowCount(len(ids))
        for row, account_id in enumerate(ids):
            if account_id in self._controls:
                continue
            for column in (ACCOUNT, CURRENCY, PNL, LEVEL, STATE, UPDATED):
                item = QTableWidgetItem()
                item.setTextAlignment(Qt.AlignmentFlag.AlignVCenter | (Qt.AlignmentFlag.AlignLeft if column in (0, 2) else Qt.AlignmentFlag.AlignHCenter))
                self.table.setItem(row, column, item)
            editor = QLineEdit()
            editor.setAccessibleName("浮亏预警上限（美元）")
            editor.setMaxLength(32)
            editor.setToolTip("以正数填写浮亏上限（美元），按回车或离开此格保存。浮盈不会触发浮亏预警。")
            editor.setAlignment(Qt.AlignmentFlag.AlignCenter)
            editor.editingFinished.connect(lambda key=account_id, field=editor: self._commit(key, field, "threshold"))
            floor = _MarginLimitEdit()
            floor.setAccessibleName("保证金比预警下限（%）")
            floor.setPlaceholderText("未启用")
            floor.setMaxLength(128)
            floor.setAlignment(Qt.AlignmentFlag.AlignCenter)
            floor.setToolTip("显示到两位小数，点击可编辑完整下限；留空关闭。启用后保证金比也会发给此账户已勾选的目标。")
            floor.editingFinished.connect(lambda key=account_id, field=floor: self._commit(key, field, "margin_threshold"))
            toggle = QCheckBox()
            toggle.setAccessibleName("开启或关闭此账户提醒")
            toggle.clicked.connect(lambda active, key=account_id: self._row_action("enabled", key, active))
            route = QPushButton()
            route.setAccessibleName("选择此账户的授权通知目标")
            route.clicked.connect(lambda checked=False, key=account_id: self._row_action("route", key))
            for column, control in ((LOSS_LIMIT, editor), (FLOOR, floor), (ENABLED, toggle), (ROUTES, route)):
                cell = QWidget()
                box = QHBoxLayout(cell)
                box.setContentsMargins(4, 4, 4, 4)
                box.addWidget(control)
                control.setProperty("boundRow", account_id)
                control.installEventFilter(self)
                self.table.setCellWidget(row, column, cell)
            self._controls[account_id] = editor, toggle, route, floor

    def _paint_row(self, row, account):
        health = account["health"]
        current = health == "ok" and not self._paused
        moment = format_time(account["last_ok"]) if account["last_ok"] is not None else "尚无读数"
        note = account["detail"] or ("最近一次采集已核对终端、账号及服务器。" if current else "等待新的有效读数。")
        if self._paused:
            note = '当前在监控时段外；' + _last_status(account) + '。' + (account['detail'] or '')
        pnl_text, pnl_note = _pnl(account, self._paused)
        level_text, level_note = _level(account, self._paused)
        if account.get("margin_last_ok") is not None:
            level_note += " 最近有效确认：" + format_time(account["margin_last_ok"])
        status, color = _status(account, self._paused)
        masked = mask_login(account["login"])
        for column, text, tooltip in (
            (ACCOUNT, f"{account['name']}\n{masked}", f"{account['name']} · {masked}\n双击修改备注"),
            (CURRENCY, account["currency"] or "—", "MT5 返回的原始账户币种"),
            (PNL, pnl_text, pnl_note),
            (LEVEL, level_text, level_note), (STATE, status, note),
            (UPDATED, moment.replace(" ", "\n", 1), moment),
        ):
            item = self.table.item(row, column)
            item.setText(text)
            item.setToolTip(tooltip)
        for column in (PNL, LEVEL, STATE):
            item = self.table.item(row, column)
            font = item.font()
            font.setBold(True)
            item.setFont(font)
            reading_alarm = ((column == PNL and current and account["breached"]) or
                             (column == LEVEL and not self._paused and account.get("margin_state") == "ok" and account.get("margin_breached")))
            reading_color = "#176758" if column == PNL and current and pnl_text.startswith("+") else "#253e50"
            item.setForeground(QBrush(QColor(color if column == STATE else "#a6352b" if reading_alarm else reading_color)))
        editor, toggle, route, floor = self._controls[account["id"]]
        if not editor.isModified() and editor.text() != account["threshold"]:
            editor.setText(account["threshold"])
        floor.set_saved(account.get("margin_threshold"))
        with QSignalBlocker(toggle):
            toggle.setChecked(bool(account["enabled"]))
            toggle.setText("开" if account["enabled"] else "关")
        direct = self._direct(account)
        groups = sum(target["kind"] == "qq" for target in direct)
        route.setText(f"QQ 群 {groups}" if groups else f"已选 {len(direct)}" if direct else "未分配")
        tip = "直接授权：" + "、".join(target["name"] for target in direct) if direct else "点此选择经授权的通知目标；默认不外发。"
        route.setToolTip(tip)

    def _direct(self, account):
        return [self._targets[key] for key in account["target_ids"] if key in self._targets]

    def _selection_changed(self, *ignored):
        if self._updating:
            return
        account = self._accounts.get(self.selected_id())
        for button in self.selected_buttons:
            button.setEnabled(account is not None)
        groups = [target["name"] for target in self._direct(account) if target["kind"] == "qq"] if account else []
        self.qq_test_button.setEnabled(bool(groups))
        self.qq_test_button.setToolTip("主动测试所选账户授权的 QQ 群，无需群成员先发消息或 @机器人。" if groups else
                                       "先选中账户，在该行「通知目标」中绑定获授权的 QQ 群。")
        self.detail_toggle.setVisible(account is not None)
        self.detail.setVisible(account is not None and self.detail_toggle.isChecked())
        if account is None:
            return
        note = account["detail"] or ("已取得有效数据。" if account["health"] == "ok" else "等待新的有效读数。")
        if self._paused:
            note = '监控时段外，已暂停。' + _last_status(account) + '。' + (account['detail'] or '')
        if account["health"] == "unsupported":
            note += " 当前没有有效美元读数。"
        if (self._paused or account["health"] != "ok") and account["last_ok"] is not None:
            note += f" 最后有效：{format_time(account['last_ok'])}。"
        if account["health"] != "ok" and account["breached"]:
            note += " 上次已超线，尚无有效数据确认恢复。"
        level_note = _level(account, self._paused)[1]
        if account.get("margin_last_ok") is not None:
            level_note += " 最近有效确认：" + format_time(account["margin_last_ok"]) + "。"
        if account.get("margin_breached") and account.get("margin_state") != "ok":
            level_note += " 上次保证金比已触线，尚未确认恢复。"
        note += "\n" + _pnl(account, self._paused)[1] + "\n" + level_note
        if groups:
            note += "\n已授权 QQ 群：" + "、".join(groups) + "。"
        else:
            note += "\n未绑定 QQ 群；如需测试主动告警，请先在此账户行分配目标。"
        self.detail.setText(f"当前选中：{account['name']}  ·  {mask_login(account['login'])}  ｜  {note}")

    def refresh(self, accounts, targets, *, schedule=None, active=None):
        selected = self.selected_id()
        if schedule is not None:
            self._schedule = schedule
        self._paused = not (self._schedule.active_at() if active is None else active)
        span = '全天' if self._schedule.mode == 'all_day' else _interval(self._schedule.start, self._schedule.end)
        self.schedule_summary.setText(span + '（本机时间）')
        self.schedule_summary.setToolTip('按 VPS 本机时间。' + span)
        self.schedule_status.setText('时段外·已暂停' if self._paused else '时段内·监控中')
        self.schedule_status.setStyleSheet(f"color: {'#88551e' if self._paused else '#176758'}; font-weight: bold;")
        self.schedule_status.setToolTip('自动监控是否在开放时段；实际数据状态请看各账户行。')
        self._accounts = {account["id"]: account for account in accounts}
        self._targets = {target["id"]: target for target in targets}
        ordered = [account["id"] for account in sorted(accounts, key=_rank)]
        counts = (len(accounts), sum(_in_alarm(account) for account in accounts),
                  0 if self._paused else sum(account["health"] in _INTERRUPTED for account in accounts))
        self.count_labels['offline'].parentWidget().setToolTip('时段外不统计当前数据中断；上次故障见账户行。' if self._paused else '断连、无响应或绑定不符。')
        for label, value in zip(self.count_labels.values(), counts):
            label.setText(str(value))
        focused = QApplication.focusWidget()
        keep_edit = (isinstance(focused, QLineEdit) and self.table.isAncestorOf(focused)
                     and focused.isModified() and focused.property("boundRow") in self._accounts)
        if keep_edit:
            ordered = [key for key in self._ids if key in self._accounts] + [key for key in ordered if key not in self._controls]
        self._updating = True
        try:
            with QSignalBlocker(self.table):
                if ordered != self._ids:
                    self._build_rows(ordered, keep_edit)
                for row, account_id in enumerate(self._ids):
                    self._paint_row(row, self._accounts[account_id])
                if ordered:
                    self._select(selected if selected in self._accounts else ordered[0])
        finally:
            self._updating = False
        self.table.setVisible(bool(accounts))
        self.empty.setText('时段外已暂停，下个时段自动识别本机 MT5。' if self._paused else '暂无账户，请先在本机登录 MT5。')
        self.empty.setVisible(not accounts)
        self._selection_changed()
