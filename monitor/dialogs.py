"""本机监控的通知目标和逐账户授权对话框。"""

import json
from concurrent.futures import Future
from threading import Thread

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QPushButton, QToolButton, QVBoxLayout,
)
from . import spug
from .notify import normalize_config, validate
from .spug import reserved_for_voice
from .store import normalize_name
from .webhook import DEFAULT_TEMPLATE, detect_protocol


_tls_inflight = None


def _tls_check():
    """Called on the GUI thread; the worker owns no widgets or credentials."""
    global _tls_inflight
    if _tls_inflight is not None and not _tls_inflight.done():
        return _tls_inflight
    future = Future()

    def run():
        try:
            outcome = True, spug.check_tls()
        except spug.SpugError as error:
            outcome = False, str(error)
        except Exception:
            outcome = False, '未能完成证书检查，请稍后重试。'
        future.set_result(outcome)

    Thread(target=run, name='Spug-TLS-check', daemon=True).start()
    _tls_inflight = future
    return future


def _label(text="", *, muted=False):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    if muted:
        label.setStyleSheet("color: #526578;")
    return label


def _input(placeholder="", *, maximum=512, private=False):
    field = QLineEdit()
    field.setMaxLength(maximum)
    field.setPlaceholderText(placeholder)
    if private:
        field.setEchoMode(QLineEdit.EchoMode.Password)
    return field


def _header_inputs(text):
    if not text.strip():
        return {}
    message = '自定义请求头须为不重复的 JSON 字符串键值，例如 {"Authorization":"Bearer …"}。'

    def pairs(entries):
        headers = {}
        names = set()
        for key, value in entries:
            if key.casefold() in names or not isinstance(value, str):
                raise ValueError(message)
            headers[key] = value
            names.add(key.casefold())
        return headers

    try:
        result = json.loads(text, object_pairs_hook=pairs)
        if not isinstance(result, dict):
            raise ValueError
    except (ValueError, RecursionError):
        raise ValueError(message) from None
    return result


class _Dialog(QDialog):
    def __init__(self, parent, title):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.resize(510, 320)
        self.layout_box = QVBoxLayout(self)
        self.layout_box.setContentsMargins(20, 16, 20, 16)
        self.layout_box.setSpacing(9)
        self.form = QFormLayout()
        self.form.setVerticalSpacing(8)
        self.form.setHorizontalSpacing(12)
        self.form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.layout_box.addLayout(self.form)
        self.feedback = _label()
        self.feedback.hide()

    def _status(self, text, *, error=False):
        self.feedback.setText(text)
        self.feedback.setStyleSheet("color: #983d2c;" if error else "color: #345269;")
        self.feedback.setVisible(bool(text))

    def _help(self, text, title="填写说明"):
        self.help_text = _label(text, muted=True)
        self.help_text.hide()
        self.layout_box.addWidget(self.help_text)
        self.help_button = QToolButton()
        self.help_button.setText(title)
        self.help_button.setCheckable(True)
        self.help_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.help_button.setArrowType(Qt.ArrowType.RightArrow)
        self.help_button.setAutoRaise(True)

        def toggle(expanded):
            self.help_text.setVisible(expanded)
            self.help_button.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)
        self.help_button.toggled.connect(toggle)
        return self.help_button

    def _actions(self, save, callback, *, extra=None):
        self.layout_box.addWidget(self.feedback)
        row = QHBoxLayout()
        if extra is not None:
            row.addWidget(extra)
        row.addStretch()
        cancel = QPushButton("取消")
        cancel.setAutoDefault(False)
        cancel.clicked.connect(self.reject)
        row.addWidget(cancel)
        self.save_button = QPushButton(save)
        self.save_button.setObjectName("primary")
        self.save_button.setDefault(True)
        self.save_button.clicked.connect(callback)
        row.addWidget(self.save_button)
        self.layout_box.addLayout(row)


class TargetDialog(_Dialog):
    def __init__(self, parent, kind, on_saved, *, existing=None):
        titles = {"webhook": "新增 Webhook", "smtp": "新增邮箱", "qq": "新增 QQ 官方机器人", "spug_xsend": "新增 Spug 直发"}
        converting = existing is not None and kind == "spug"
        if existing is not None:
            titles = {"webhook": "编辑 Webhook", "feishu": "编辑飞书（已有）", "smtp": "编辑邮箱", "qq": "编辑 QQ 官方机器人",
                      "spug_xsend": "重配为 Spug 直发" if converting else "编辑 Spug 直发"}
            if not isinstance(existing, dict) or existing.get("kind") != kind:
                raise ValueError("目标与所选渠道不符；请关闭后重新选择。")
            if converting:
                kind = "spug_xsend"
            else:
                config = normalize_config(kind, existing.get("config"))
        if kind not in titles:
            raise ValueError("不支持此通知渠道。")
        super().__init__(parent, titles[kind])
        self._kind = kind
        self._on_saved = on_saved
        self.name_edit = _input("例如：我的私人提醒", maximum=64)
        self.name_edit.setToolTip("名称会显示在本机提醒记录中，不要把地址、链接或密钥填作名称。")
        self.form.addRow("目标名称", self.name_edit)
        self.fields = {}
        if kind == "webhook":
            self._webhook_fields()
            hint = "粘贴群机器人的完整链接即可识别飞书或企业微信。其他 HTTPS 地址默认发送 JSON；签名、报文模板和请求头可在高级选项中配置。"
        elif kind == "feishu":
            self._field("url", "飞书 Webhook", "粘贴飞书群机器人的完整 HTTPS 地址", private=True, maximum=4096)
            self._field("secret", "飞书签名密钥", "仅飞书启用签名校验时填写", private=True)
            hint = "此已有目标仍按飞书协议发送；修改链接后请根据新群机器人的设置重新填写签名密钥。"
        elif kind == "qq":
            self._field("app_id", "AppID", "QQ 开放平台的应用编号")
            self._field("app_secret", "AppSecret", "该应用的密钥", private=True)
            self._field("group_openid", "群 OpenID", "该机器人获授权群的 OpenID，不是 QQ 群号", private=True)
            hint = ("在 QQ 开放平台取得 AppID 和 AppSecret，并向管理员索取该应用的群 OpenID。请勿填写个人 QQ 登录信息。"
                    "机器人须获批主动发送权限且有额度。可用「测试主动告警」验证，无需群成员先发消息或 @ 机器人。")
        elif kind == "spug_xsend":
            self._spug_fields()
            hint = ("在 Spug 控制台取得开发者 Token 或有直发权限的 App Key；按平台要求将本机 VPS 出口 IP 加入白名单。"
                    "请先绑定所选通道的收件人，如关注并绑定微信公众号，只启用获授权的号码、邮箱和设备。\n"
                    "文字通道会收到完整账户提醒；语音只播报短标题。接口受理不代表送达或接听。"
                    "同一凭证的自动告警间隔默认为 30 分钟，可在「通用设置与移植」调整。冷却期间只记录，不补发。手动测试不占用冷却。")
        else:
            self._smtp_fields()
            hint = ("先在发件邮箱开启 SMTP 并获取授权码。默认以发件邮箱登录，使用隐式 TLS（465）；不同用户名、STARTTLS 或自定义端口可在高级选项中设置。"
                    "每个目标只填写一个获授权的收件邮箱。")
        if converting:
            self.name_edit.setText(normalize_name(existing["name"]))
            self.layout_box.addWidget(_label("旧模板已停用。请填写新的直发凭证；保存后需在账户行重新授权。"))
        elif existing is not None:
            self._prefill(existing["name"], config)
            if kind == "webhook":
                self.fields["template"].setEchoMode(QLineEdit.EchoMode.Password)
                self.show_template = QCheckBox("显示 JSON 模板（可能包含机密）")
                self.show_template.toggled.connect(lambda show: self.fields["template"].setEchoMode(
                    QLineEdit.EchoMode.Normal if show else QLineEdit.EchoMode.Password))
                self.form.addRow(self.show_template)
                self._webhook_options()
        if kind == "smtp":
            for key in ("host", "port"):
                self.fields[key].textChanged.connect(lambda _: self._clear_fields("password"))
            self.security_box.currentIndexChanged.connect(lambda _: self._clear_fields("password"))
            self._last_login = self._mail_login()
            for key in ("user", "sender"):
                self.fields[key].textChanged.connect(self._mail_login_changed)
            hint += " 更改登录信息后请重新输入授权码。"
        elif kind == "qq":
            self.fields["app_id"].textChanged.connect(lambda _: self._clear_fields("app_secret", "group_openid"))
            hint += " 更换 AppID 后须填写对应的密钥和群 OpenID。"
        elif kind == "feishu":
            self.fields["url"].textChanged.connect(lambda _: self._clear_fields("secret"))
        self.layout_box.addStretch()
        policy = "凭据仅在本机加密保存；更换收件人须重新授权。" if existing is not None else "凭据仅在本机加密保存；新目标不会自动分配给账户。"
        self.layout_box.addWidget(_label(policy, muted=True))
        self._actions("保存修改" if existing is not None else "保存目标", self._save, extra=self._help(hint))
        self.name_edit.setFocus()

    def _prefill(self, name, config):
        self.name_edit.setText(normalize_name(name))
        if self._kind == "smtp":
            self.security_box.setCurrentIndex(self.security_box.findData(config["security"]))
        elif self._kind == "spug_xsend":
            for key, check in self.channel_checks.items():
                check.setChecked(key in config["channels"])
        for key, field in self.fields.items():
            if key == "headers":
                value = json.dumps(config[key], ensure_ascii=True) if config[key] else ""
            else:
                value = str(config[key])
            field.setText(value)

    def _clear_fields(self, *keys):
        for key in keys:
            self.fields[key].setText("")

    def _field(self, key, title, placeholder, *, private=False, maximum=512):
        field = _input(placeholder, private=private, maximum=maximum)
        self.fields[key] = field
        self.form.addRow(title, field)
        return field

    def _spug_fields(self):
        self._field("token", "开发者 Token / App Key", "粘贴直发凭证，不是模板链接", private=True)
        options = QHBoxLayout()
        self.channel_checks = {}
        for key, title in (("wx_mp", "微信公众号"), ("voice", "语音"), ("mail", "邮件"), ("app", "App")):
            check = QCheckBox(title)
            check.setChecked(key == "app")
            self.channel_checks[key] = check
            options.addWidget(check)
        options.addStretch()
        self.form.addRow("发送通道（可多选）", options)
        notice = _label("付费渠道；同一凭证的自动告警间隔默认 30 分钟。手动测试不受此限，每次确认都可能计费。")
        notice.setStyleSheet("color: #884819; font-weight: 600;")
        self.form.addRow(notice)
        self.tls_check_button = QPushButton('检查证书（不发通知）')
        self.tls_check_button.setAutoDefault(False)
        self.tls_check_button.setToolTip('只验证本机到 push.spug.cc 的 TLS 证书，不读取 Token，不测试推送权限。')
        self.tls_check_button.clicked.connect(self._start_tls)
        self.tls_status = _label('无需填写 Token。', muted=True)
        self.tls_status.setAccessibleName('Spug 证书检查结果')
        self.form.addRow(self.tls_check_button, self.tls_status)
        self._tls_future = None
        self._tls_timer = QTimer(self)
        self._tls_timer.setInterval(80)
        self._tls_timer.timeout.connect(self._poll_tls)

    def _start_tls(self):
        if self._tls_future is not None or self._on_saved is None:
            return
        try:
            self._tls_future = _tls_check()
        except RuntimeError:
            self.tls_status.setText('无法启动证书检查，请稍后重试。')
            return
        self.tls_check_button.setEnabled(False)
        self.tls_status.setStyleSheet('color: #526578;')
        self.tls_status.setText('正在验证 push.spug.cc 的证书…')
        self._tls_timer.start()

    def _poll_tls(self):
        if self._tls_future is None or not self._tls_future.done():
            return
        ok, text = self._tls_future.result()
        self._tls_future = None
        self._tls_timer.stop()
        self.tls_status.setText(text)
        self.tls_status.setStyleSheet('color: #176758;' if ok else 'color: #983d2c;')
        self.tls_check_button.setEnabled(True)

    def _smtp_fields(self):
        self._field("host", "SMTP 服务器", "邮箱服务商的 SMTP 主机名")
        self._field("sender", "发件邮箱", "默认也用此地址登录 SMTP")
        self._field("recipient", "收件邮箱", "一个获授权的邮箱地址")
        self._field("password", "SMTP 授权码", "邮箱服务商提供的授权码", private=True)
        self.advanced = QCheckBox("高级选项")
        self.advanced.setToolTip("设置 SMTP 登录用户名、加密方式和端口。")
        self.form.addRow(self.advanced)
        user = self._field("user", "登录用户名", "留空表示与发件邮箱相同")
        self.security_box = QComboBox()
        self.security_box.addItem("隐式 TLS（通常为 465）", "ssl")
        self.security_box.addItem("STARTTLS（通常为 587）", "starttls")
        self.form.addRow("连接加密", self.security_box)
        port = self._field("port", "端口", "按服务商设置填写")
        port.setText("465")
        self.security_box.currentIndexChanged.connect(self._mode_changed)

        def show_options(expanded):
            for field in (user, self.security_box, port):
                self.form.setRowVisible(field, expanded)
        self.advanced.toggled.connect(show_options)
        show_options(False)

    def _mail_login(self):
        return self.fields['user'].text().strip() or self.fields['sender'].text().strip()

    def _mail_login_changed(self):
        login = self._mail_login()
        if login != self._last_login:
            self._last_login = login
            self._clear_fields('password')

    def _webhook_fields(self):
        url = self._field("url", "Webhook 地址", "粘贴获授权的完整 HTTPS 链接", private=True, maximum=4096)
        self.protocol_label = _label("", muted=True)
        self.form.addRow("识别结果", self.protocol_label)
        self.advanced = QCheckBox("高级选项")
        self.advanced.setToolTip("按需设置签名、协议、JSON 模板和请求头。")
        self.form.addRow(self.advanced)
        self.protocol_box = QComboBox()
        for name, value in (("自动识别（推荐）", "auto"), ("飞书群机器人", "feishu"),
                            ("企业微信群机器人", "wecom"), ("自定义 JSON POST", "custom")):
            self.protocol_box.addItem(name, value)
        self.form.addRow("协议", self.protocol_box)
        self._field("secret", "飞书签名密钥", "仅飞书启用签名校验时填写", private=True)
        self._field("template", "JSON 报文模板", DEFAULT_TEMPLATE, maximum=8192).setToolTip(
            '留空使用默认格式；在 JSON 的字符串值里写 {{text}}，例如 {"message":"{{text}}"}。')
        self._field("headers", "请求头 JSON", '可选，例如 {"Authorization":"Bearer …"}', private=True, maximum=32768)
        self._webhook_options()
        self.advanced.toggled.connect(self._webhook_options)
        self.protocol_box.currentIndexChanged.connect(self._webhook_options)
        url.textChanged.connect(self._endpoint_changed)

    def _endpoint_changed(self):
        self._clear_fields("secret", "headers", "template")
        self._webhook_options()

    def _webhook_options(self):
        try:
            detected = detect_protocol(self.fields["url"].text())
        except ValueError:
            detected = None
        label = {"feishu": "飞书群机器人", "wecom": "企业微信群机器人", "custom": "自定义 · HTTPS JSON POST"}.get(detected, "")
        reserved = detected is not None and reserved_for_voice(self.fields['url'].text())
        if reserved:
            label = 'Spug 地址不能用作 Webhook。请点「新增 Spug 直发」，填写开发者 Token 或 App Key。'
        self.protocol_label.setText(label)
        self.form.setRowVisible(self.protocol_label, detected is not None or reserved)
        selected = self.protocol_box.currentData()
        self._request_protocol = detected if selected == "auto" else selected
        expanded = self.advanced.isChecked()
        self.form.setRowVisible(self.protocol_box, expanded)
        for key, applicable in (("secret", "feishu"), ("template", "custom"), ("headers", "custom")):
            field = self.fields[key]
            if self._request_protocol != applicable:
                field.setText("")
            self.form.setRowVisible(field, expanded and self._request_protocol == applicable)
        if hasattr(self, "show_template"):
            visible = expanded and self._request_protocol == "custom"
            if not visible:
                self.show_template.setChecked(False)
            self.form.setRowVisible(self.show_template, visible)

    def _mode_changed(self):
        port = self.fields["port"]
        if port.text() in ("", "465", "587"):
            port.setText("465" if self.security_box.currentData() == "ssl" else "587")

    def _save(self):
        try:
            name = normalize_name(self.name_edit.text())
            if self._kind == "webhook":
                values = {"url": self.fields["url"].text(), "protocol": self.protocol_box.currentData()}
                if self._request_protocol == "feishu":
                    values["secret"] = self.fields["secret"].text()
                elif self._request_protocol == "custom":
                    values.update(template=self.fields["template"].text(), headers=_header_inputs(self.fields["headers"].text()))
            else:
                values = {key: field.text() for key, field in self.fields.items()}
                if self._kind == "smtp":
                    values["security"] = self.security_box.currentData()
                    values["user"] = self._mail_login()
                elif self._kind == "spug_xsend":
                    values["channels"] = [key for key, check in self.channel_checks.items() if check.isChecked()]
                    if not values["channels"]:
                        raise ValueError("请至少勾选一个 Spug 直发通道。")
            accepted = self._on_saved(name, self._kind, validate(self._kind, values))
        except ValueError as error:
            self._status(str(error), error=True)
            return
        if accepted is False:
            self._status("未保存；请检查本机凭据保存设置。", error=True)
            return
        self.accept()

    def done(self, result):
        if self._kind == 'spug_xsend':
            self._tls_timer.stop()
            self._tls_future = None
        self.name_edit.setText("")
        for field in self.fields.values():
            field.setText("")
        self._on_saved = None
        super().done(result)


class RoutingDialog(_Dialog):
    def __init__(self, parent, account, targets, on_saved):
        super().__init__(parent, "选择通知目标")
        self.form.addRow("账户", _label(account['name']))
        self._on_saved = on_saved
        self.choices = QListWidget()
        self.choices.setAccessibleName("此账户的直接收件目标")
        self.choices.setUniformItemSizes(True)
        self._chosen = set()
        channels = {"webhook": "Webhook", "feishu": "飞书（已有）", "smtp": "邮件", "qq": "QQ 官方群机器人", "spug_xsend": "Spug 直发（付费）"}
        existing = set(account.get("target_ids", ()))
        self._new_paid_ids = {target['id'] for target in targets if target['kind'] == 'spug_xsend' and target['id'] not in existing}
        privacy = "文本通知含完整账号、券商服务器和本机名。仅勾选获准接收此账户数据的目标。"
        if any(target['kind'] == 'spug_xsend' for target in targets):
            privacy += "\nSpug 文字通道接收完整账户提醒，语音只播报短标题。"
        self.layout_box.addWidget(_label(privacy))
        for target in targets:
            kind = channels.get(target["kind"])
            if kind is None:
                continue
            key = target["id"]
            item = QListWidgetItem(f"{target['name']}  ｜  {kind}")
            item.setData(Qt.ItemDataRole.UserRole, key)
            if target['kind'] == 'spug_xsend':
                item.setToolTip("付费直发；同一凭证按本机设置的告警间隔计时（默认 30 分钟）。手动测试不受此限，也不占用冷却。")
            item.setCheckState(Qt.CheckState.Checked if key in existing else Qt.CheckState.Unchecked)
            self.choices.addItem(item)
            if key in existing:
                self._chosen.add(key)
        self.search = QLineEdit()
        self.search.setPlaceholderText("按名称或渠道筛选")
        self.search.setAccessibleName("查找通知目标")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter)
        self.search.setVisible(self.choices.count() > 12)
        self.layout_box.addWidget(self.search)
        self.layout_box.addWidget(self.choices, 1)
        self.choices.itemChanged.connect(self._changed)
        if not self.choices.count():
            self.choices.hide()
            self.layout_box.addWidget(_label("尚无可分配的目标，请先到「通知设置」添加；旧 Spug 模板须编辑重配。"))
            self.layout_box.addStretch()
        help_button = self._help("自动告警发往同一实际收件目标（Spug 为同一凭证）时共用间隔，不区分告警类型。默认所有账号共用，普通渠道 5 分钟、Spug 30 分钟；可在「通用设置与移植」改为逐账号或调整间隔。"
                                 "冷却中的自动告警只记录，不补发。手动测试不受此限，也不占用冷却。筛选不会改变勾选。", "分配说明")
        self._actions("保存分配", self._save, extra=help_button)
        self._show_count()

    def _selected(self):
        return [self.choices.item(row).data(Qt.ItemDataRole.UserRole) for row in range(self.choices.count())
                if self.choices.item(row).checkState() == Qt.CheckState.Checked]

    def _filter(self, text):
        needle = text.strip().casefold()
        for row in range(self.choices.count()):
            item = self.choices.item(row)
            item.setHidden(needle not in item.text().casefold())

    def _changed(self, item):
        key = item.data(Qt.ItemDataRole.UserRole)
        if item.checkState() == Qt.CheckState.Checked:
            self._chosen.add(key)
        else:
            self._chosen.discard(key)
        self._show_count()

    def _show_count(self):
        text = f"已选 {len(self._chosen)} 个目标。" if self._chosen else "未选目标：仅本机记录，不向外发送。"
        if not self._chosen.isdisjoint(self._new_paid_ids):
            text += " 若已超线且本轮尚未提醒，未冷却的 Spug 通道可能立即发送并计费。"
        self._status(text)

    def _save(self):
        try:
            accepted = self._on_saved(self._selected())
        except ValueError as error:
            self._status(str(error), error=True)
            return
        if accepted is not False:
            self.accept()
        else:
            self._status("未保存，请检查目标是否仍然有效。", error=True)
