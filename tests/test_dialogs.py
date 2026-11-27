import os
import threading
import time
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, Qt, QTimer
from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QWidget

from monitor.dialogs import RoutingDialog, TargetDialog
from monitor.notify import validate
from monitor.spug import SpugError


_URL = "https://receiver.invalid/notice?token=edit-fixture-url"
_FEISHU = "https://open.feishu.cn/open-apis/bot/v2/hook/edit-fixture"
_SPUG = "https://push.spug.cc/send/TestOnly0123456789"
_SPUG_KEY = "OfflineFixtureToken0123456789"
_SMTP = {"host": "smtp.example.invalid", "port": 2465, "security": "ssl", "user": "sender@example.invalid",
         "sender": "sender@example.invalid", "recipient": "initial@example.invalid", "password": "fixture-mail-pass"}
_QQ = {"app_id": "1029384", "app_secret": "fixture-qq-secret", "group_openid": "fixture-group-openid"}
_CUSTOM = {"url": _URL, "protocol": "custom", "template": '{"auth":"fixture-template-secret","body":"{{text}}"}',
           "headers": {"X-Auth": "fixture-header-secret"}}


class DialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.host = QWidget()
        self.saved = Mock(return_value=None)
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError("configuration must stay offline")))

    def tearDown(self):
        self.host.close()
        self.host.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def webhook(self, url):
        dialog = TargetDialog(self.host, "webhook", self.saved)
        dialog.name_edit.setText("获准收件目标")
        dialog.fields["url"].setText(url)
        return dialog

    def edit(self, kind, config):
        existing = {"name": "旧备注", "kind": kind, "id": "target-for-edit", "config": config}
        return TargetDialog(self.host, kind, self.saved, existing=existing)

    def wait_until(self, predicate):
        deadline = time.monotonic() + 3
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.005)
        self.assertTrue(predicate(), '等待 Qt 回调超时')

    def forbid_notify(self):
        for name in ('monitor.spug._post', 'monitor.notify.send', 'socket.socket.connect', 'socket.socket.connect_ex'):
            guard = self.enterContext(patch(name, side_effect=AssertionError('不得外发或付费测试')))
            self.addCleanup(guard.assert_not_called)

    def test_certificate_check_accepts_empty_form_and_returns_without_blocking_or_pushing(self):
        self.forbid_notify()
        main_thread = threading.get_ident()
        started, release, heartbeat = threading.Event(), threading.Event(), threading.Event()
        dialog = TargetDialog(self.host, 'spug_xsend', self.saved)
        dialog.show()
        worker_threads = []

        def handshake():
            worker_threads.append(threading.get_ident())
            started.set()
            return '证书链验证通过。' if release.wait(3) else '测试超时'

        with patch('monitor.spug.check_tls', side_effect=handshake) as check:
            try:
                self.assertEqual(dialog.tls_check_button.text(), '检查证书（不发通知）')
                self.assertEqual((dialog.name_edit.text(), dialog.fields['token'].text()), ('', ''))
                QTimer.singleShot(0, heartbeat.set)
                dialog.tls_check_button.click()
                self.wait_until(lambda: started.is_set() and heartbeat.is_set())
                self.assertNotEqual(worker_threads, [main_thread])
                self.assertFalse(dialog.tls_check_button.isEnabled())
                dialog.tls_check_button.click()
                dialog.fields['token'].setText(_SPUG_KEY)
                dialog.name_edit.setText('未保存的值班目标')
                self.assertTrue(dialog.save_button.isEnabled())
            finally:
                release.set()
            self.wait_until(dialog.tls_check_button.isEnabled)
            check.assert_called_once_with()
        self.assertEqual(dialog.tls_status.text(), '证书链验证通过。')
        self.assertEqual(dialog.fields['token'].text(), _SPUG_KEY)
        self.assertEqual(dialog.name_edit.text(), '未保存的值班目标')
        self.saved.assert_not_called()

    def test_certificate_check_shows_safe_error_retries_and_does_not_exist_for_other_channels(self):
        self.forbid_notify()
        dialog = self.edit('spug_xsend', {'token': _SPUG_KEY, 'channels': ['mail']})
        with patch('monitor.spug.check_tls', side_effect=[SpugError('证书链验证失败，请核对 VPS 时间。'),
                                                       OSError('must-not-display'), '证书检查成功。']) as check:
            for expected in ('证书链验证失败，请核对 VPS 时间。', '未能完成证书检查，请稍后重试。', '证书检查成功。'):
                dialog.tls_check_button.click()
                self.wait_until(dialog.tls_check_button.isEnabled)
                self.assertEqual(dialog.tls_status.text(), expected)
                self.assertNotIn(_SPUG_KEY, dialog.tls_status.text())
            self.assertEqual([call.args for call in check.call_args_list], [(), (), ()])
        self.assertEqual([key for key, box in dialog.channel_checks.items() if box.isChecked()], ['mail'])
        self.assertEqual(dialog.fields['token'].text(), _SPUG_KEY)
        for kind in ('qq', 'smtp', 'webhook'):
            self.assertFalse(hasattr(TargetDialog(self.host, kind, self.saved), 'tls_check_button'))
        self.saved.assert_not_called()

    def test_close_and_delete_dialog_during_certificate_check_allows_reopen_without_second_handshake(self):
        self.forbid_notify()
        first = self.edit('spug_xsend', {'token': _SPUG_KEY, 'channels': ['voice']})
        first.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        first.show()
        started, release = threading.Event(), threading.Event()

        def handshake():
            started.set()
            return '验证完成。' if release.wait(3) else '测试超时'

        with patch('monitor.spug.check_tls', side_effect=handshake) as check:
            try:
                first.tls_check_button.click()
                self.wait_until(started.is_set)
                first.close()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                second = TargetDialog(self.host, 'spug_xsend', self.saved)
                second.tls_check_button.click()
                self.assertFalse(second.tls_check_button.isEnabled())
            finally:
                release.set()
            self.wait_until(second.tls_check_button.isEnabled)
            self.assertEqual(second.tls_status.text(), '验证完成。')
            check.assert_called_once_with()
        self.saved.assert_not_called()

    def test_three_new_forms_share_compact_title_actions_and_collapsed_help(self):
        for kind, title in (("webhook", "新增 Webhook"), ("smtp", "新增邮箱"), ("qq", "新增 QQ 官方机器人")):
            with self.subTest(kind=kind):
                dialog = TargetDialog(self.host, kind, self.saved)
                self.assertEqual(dialog.windowTitle(), title)
                visible = [label.text() for label in dialog.findChildren(QLabel) if not label.isHidden()]
                self.assertNotIn(title, visible)
                self.assertTrue(any('不会自动分配' in text for text in visible))
                self.assertTrue(dialog.help_text.isHidden())
                self.assertTrue(all(len(text) < 36 for text in visible))
                self.assertEqual((dialog.help_button.text(), dialog.save_button.text()), ('填写说明', '保存目标'))
                self.assertEqual(dialog.save_button.objectName(), 'primary')
                dialog.help_button.click()
                self.assertFalse(dialog.help_text.isHidden())
                dialog.help_button.click()
                dialog.save_button.click()
                self.assertFalse(dialog.feedback.isHidden())
                self.assertTrue(dialog.help_text.isHidden())
                self.saved.assert_not_called()

    def test_basic_email_uses_sender_as_username_without_opening_advanced(self):
        dialog = TargetDialog(self.host, 'smtp', self.saved)
        dialog.name_edit.setText('值班邮箱')
        self.assertTrue(dialog.security_box.isHidden())
        for key in ('port', 'user'):
            self.assertTrue(dialog.fields[key].isHidden())
        for key in ('host', 'sender', 'recipient', 'password'):
            self.assertFalse(dialog.fields[key].isHidden())
            dialog.fields[key].setText(_SMTP[key])
        dialog.save_button.click()
        self.saved.assert_called_once_with('值班邮箱', 'smtp', {**_SMTP, 'security': 'ssl', 'port': 465})

    def test_spug_new_defaults_to_app_shows_charge_and_masks_token(self):
        dialog = TargetDialog(self.host, 'spug_xsend', self.saved)
        self.assertEqual(dialog.windowTitle(), '新增 Spug 直发')
        self.assertEqual(set(dialog.fields), {'token'})
        self.assertEqual(len(dialog.findChildren(QLineEdit)), 2)
        checkboxes = dialog.channel_checks
        self.assertEqual(list(checkboxes), ['wx_mp', 'voice', 'mail', 'app'])
        self.assertEqual([key for key, check in checkboxes.items() if check.isChecked()], ['app'])
        visible = ' '.join(label.text() for label in dialog.findChildren(QLabel) if not label.isHidden())
        self.assertIn('付费渠道', visible)
        self.assertIn('每次确认都可能计费', visible)
        self.assertIn('同一凭证的自动告警间隔默认 30 分钟', visible)
        self.assertIn('手动测试不受此限', visible)
        self.assertTrue(dialog.help_text.isHidden())
        dialog.help_button.click()
        for part in ('出口 IP', '白名单', 'App Key', '权限', '微信公众号', '绑定', '完整账户提醒', '短标题', '30 分钟', '不补发', '手动测试不占用冷却'):
            self.assertIn(part, dialog.help_text.text())
        dialog.name_edit.setText('本人值班提示')
        field = dialog.fields['token']
        self.assertEqual(field.echoMode(), QLineEdit.EchoMode.Password)
        field.setText(_SPUG)
        dialog.save_button.click()
        self.saved.assert_not_called()
        self.assertNotIn('TestOnly', dialog.feedback.text())
        field.setText(_SPUG_KEY)
        self.assertNotIn(_SPUG_KEY, field.displayText())
        checkboxes['app'].click()
        dialog.save_button.click()
        self.saved.assert_not_called()
        self.assertIn('至少', dialog.feedback.text())
        for key in ('mail', 'app', 'voice', 'wx_mp'):
            checkboxes[key].click()
        dialog.save_button.click()
        self.saved.assert_called_once_with('本人值班提示', 'spug_xsend', {'token': _SPUG_KEY, 'channels': list(checkboxes)})
        self.assertFalse(field.text())

    def test_old_template_edit_is_fresh_xsend_with_no_token_or_previous_grants(self):
        with self.assertRaisesRegex(ValueError, '不支持'):
            TargetDialog(self.host, 'spug', self.saved)
        dialog = self.edit('spug', {'url': _SPUG})
        self.assertIn('重配为 Spug 直发', dialog.windowTitle())
        self.assertEqual(dialog.name_edit.text(), '旧备注')
        self.assertEqual(set(dialog.fields), {'token'})
        self.assertEqual(dialog.fields['token'].text(), '')
        self.assertEqual([key for key, check in dialog.channel_checks.items() if check.isChecked()], ['app'])
        dialog.save_button.click()
        self.saved.assert_not_called()
        labels = ' '.join(label.text() for label in dialog.findChildren(QLabel))
        self.assertNotIn('TestOnly', labels)
        self.assertIn('重新授权', labels)
        dialog.fields['token'].setText(_SPUG_KEY)
        dialog.save_button.click()
        self.saved.assert_called_once_with('旧备注', 'spug_xsend', {'token': _SPUG_KEY, 'channels': ['app']})

    def test_spug_template_and_direct_endpoints_cannot_be_saved_as_generic_webhooks(self):
        for stem in ('send', 'xsend'):
            dialog = self.webhook(f'https://push.spug.cc/{stem}/TestOnly0123456789')
            self.assertIn('新增 Spug 直发', dialog.protocol_label.text())
            dialog.save_button.click()
            self.saved.assert_not_called()
            self.assertNotIn('TestOnly', dialog.feedback.text())

    def test_spug_xsend_selection_is_per_account_and_hides_stopped_legacy_templates(self):
        targets = [{'id': 'paid', 'kind': 'spug_xsend', 'name': '值班', 'token': _SPUG_KEY},
                   {'id': 'old', 'kind': 'spug', 'name': '遗留语音', 'url': _SPUG},
                   {'id': 'mail', 'kind': 'smtp', 'name': '值班'}]
        first = RoutingDialog(self.host, {'name': '账户甲', 'target_ids': ['paid', 'old']}, targets, self.saved)
        second = RoutingDialog(self.host, {'name': '账户乙', 'target_ids': ['mail']}, targets, self.saved)
        self.assertEqual(first._selected(), ['paid'])
        self.assertEqual(second.choices.count(), 2)
        self.assertNotIn('立即发送', first.feedback.text())
        self.assertEqual(second._selected(), ['mail'])
        self.assertNotIn('立即发送', second.feedback.text())
        captions = '\n'.join(label.text() for label in second.findChildren(QLabel) if not label.isHidden())
        self.assertIn('Spug 文字通道接收完整账户提醒，语音只播报短标题', captions)
        self.assertEqual(second.choices.item(0).checkState(), Qt.CheckState.Unchecked)
        self.assertIn('Spug 直发（付费）', second.choices.item(0).text())
        self.assertNotIn(_SPUG_KEY, captions + second.choices.item(0).text())
        second.choices.item(0).setCheckState(Qt.CheckState.Checked)
        self.assertIn('可能立即发送并计费', second.feedback.text())
        self.assertIn('未冷却', second.feedback.text())
        self.assertFalse(second.feedback.isHidden())
        second.choices.item(0).setCheckState(Qt.CheckState.Unchecked)
        self.assertNotIn('立即发送', second.feedback.text())
        second.choices.item(0).setCheckState(Qt.CheckState.Checked)
        second.save_button.click()
        self.saved.assert_called_once_with(['paid', 'mail'])

    def test_advanced_email_preserves_custom_login_port_and_masked_password_after_collapse(self):
        dialog = self.edit('smtp', {**_SMTP, 'user': 'smtp-service-user'})
        self.assertFalse(dialog.advanced.isChecked())
        dialog.advanced.click()
        self.assertFalse(dialog.fields['port'].isHidden())
        self.assertEqual(dialog.fields['user'].text(), 'smtp-service-user')
        self.assertEqual(dialog.fields['port'].text(), '2465')
        dialog.security_box.setCurrentIndex(dialog.security_box.findData('starttls'))
        self.assertFalse(dialog.fields['password'].text())
        self.assertEqual(dialog.fields['port'].text(), '2465')
        dialog.fields['password'].setText('fixture-rotated')
        dialog.advanced.click()
        dialog.save_button.click()
        self.saved.assert_called_once_with('旧备注', 'smtp', {**_SMTP, 'security': 'starttls',
                                                          'password': 'fixture-rotated', 'user': 'smtp-service-user'})

    def test_default_smtp_username_follow_sender_never_carries_password_to_new_login(self):
        dialog = TargetDialog(self.host, 'smtp', self.saved)
        dialog.fields['sender'].setText('first@example.invalid')
        dialog.fields['password'].setText('fixture-for-first-user')
        dialog.fields['recipient'].setText('alerts@example.invalid')
        self.assertTrue(dialog.fields['password'].text())
        dialog.fields['sender'].setText('another@example.invalid')
        self.assertFalse(dialog.fields['password'].text())

    def test_rename_every_channel_without_reentering_or_revealing_credentials(self):
        for kind, source, masked in (
            ("webhook", _CUSTOM, ("url", "template", "headers")),
            ("webhook", {"url": _FEISHU, "secret": "fixture-sign"}, ("url", "secret")),
            ("webhook", {"url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=edit-fixture"}, ("url",)),
            ("feishu", {"url": _FEISHU, "secret": "fixture-sign"}, ("url", "secret")),
            ("qq", _QQ, ("app_secret", "group_openid")),
            ("spug_xsend", {"token": _SPUG_KEY, "channels": ["wx_mp", "mail"]}, ("token",)),
            ("smtp", _SMTP, ("password",)),
        ):
            with self.subTest(kind=kind, fields=masked):
                dialog = self.edit(kind, source)
                self.assertEqual(dialog.name_edit.text(), "旧备注")
                self.assertIn("编辑", dialog.windowTitle())
                for key in masked:
                    field = dialog.fields[key]
                    self.assertTrue(field.text())
                    self.assertEqual(field.echoMode(), QLineEdit.EchoMode.Password)
                    self.assertNotIn(field.text(), field.displayText() + field.toolTip())
                dialog.name_edit.setText("新备注")
                dialog.save_button.click()
                self.saved.assert_called_once_with("新备注", kind, validate(kind, source))
                self.assertFalse(dialog.name_edit.text())
                self.assertTrue(all(not field.text() for field in dialog.fields.values()))
                self.saved.reset_mock()

    def test_edit_custom_template_reveal_is_explicit_and_changing_url_drops_old_body_and_auth(self):
        dialog = self.edit("webhook", _CUSTOM)
        dialog.advanced.click()
        field = dialog.fields["template"]
        self.assertNotIn("fixture-template-secret", field.displayText())
        self.assertFalse(dialog.show_template.isHidden())
        dialog.show_template.click()
        self.assertIn("fixture-template-secret", field.displayText())
        dialog.advanced.click()
        self.assertEqual(field.echoMode(), QLineEdit.EchoMode.Password)
        dialog.fields["url"].setText("https://elsewhere.invalid/notice")
        self.assertEqual((dialog.fields["headers"].text(), field.text()), ("", ""))
        dialog.save_button.click()
        config = self.saved.call_args.args[2]
        self.assertEqual(config["template"], '{"text":"{{text}}"}')
        self.assertEqual(config["headers"], {})
        self.assertNotIn("fixture", str(config))

    def test_can_clear_optional_fields_on_same_endpoint_and_keep_legacy_kind(self):
        dialog = self.edit("webhook", _CUSTOM)
        dialog.advanced.click()
        dialog.fields["headers"].clear()
        dialog.fields["template"].clear()
        dialog.save_button.click()
        self.assertEqual(self.saved.call_args.args[2]["headers"], {})
        self.assertEqual(self.saved.call_args.args[2]["template"], '{"text":"{{text}}"}')
        dialog = self.edit("feishu", {"url": _FEISHU, "secret": "fixture-key"})
        dialog.fields["secret"].clear()
        dialog.save_button.click()
        self.saved.assert_called_with("旧备注", "feishu", {"url": _FEISHU, "secret": ""})

    def test_legacy_feishu_rejects_wrong_provider_and_never_carries_signing_key_after_url_change(self):
        dialog = self.edit("feishu", {"url": _FEISHU, "secret": "fixture-sign"})
        dialog.fields["url"].setText(_URL)
        self.assertFalse(dialog.fields["secret"].text())
        dialog.save_button.click()
        self.saved.assert_not_called()
        self.assertNotIn("edit-fixture", dialog.feedback.text())
        dialog.fields["url"].setText(_FEISHU + "-other")
        dialog.fields["secret"].setText("reentered-new-signature")
        dialog.save_button.click()
        self.saved.assert_called_once_with("旧备注", "feishu", {"url": _FEISHU + "-other", "secret": "reentered-new-signature"})

    def test_smtp_change_of_authentication_scope_drops_saved_password_and_requires_new_one(self):
        for key, value in (("host", "other.example.invalid"), ("port", "3465"), ("user", "other@example.invalid"), ("security", "starttls")):
            with self.subTest(key=key):
                dialog = self.edit("smtp", _SMTP)
                if key == "security":
                    dialog.security_box.setCurrentIndex(dialog.security_box.findData(value))
                else:
                    dialog.fields[key].setText(value)
                self.assertFalse(dialog.fields["password"].text())
                dialog.save_button.click()
                self.saved.assert_not_called()
                self.assertNotIn(_SMTP["password"], dialog.feedback.text())
                dialog.fields["password"].setText("fixture-code-for-new-identity")
                dialog.save_button.click()
                self.assertEqual(self.saved.call_args.args[2]["password"], "fixture-code-for-new-identity")
                self.saved.reset_mock()

    def test_new_qq_application_must_supply_both_its_own_secret_and_group_openid(self):
        dialog = self.edit("qq", _QQ)
        dialog.fields["app_id"].setText("1029387")
        self.assertEqual((dialog.fields["app_secret"].text(), dialog.fields["group_openid"].text()), ("", ""))
        dialog.fields["app_secret"].setText("new-fixture-secret")
        dialog.save_button.click()
        self.saved.assert_not_called()
        dialog.fields["group_openid"].setText("affiliated-fixture-openid")
        dialog.save_button.click()
        self.assertEqual(self.saved.call_args.args[2], {"app_id": "1029387", "app_secret": "new-fixture-secret",
                                                       "group_openid": "affiliated-fixture-openid"})

    def test_cancel_or_declined_second_confirmation_does_not_change_caller_values(self):
        original = dict(_SMTP)
        self.saved.side_effect = ValueError("尚未保存；原配置和授权未更改。")
        dialog = self.edit("smtp", original)
        dialog.fields["recipient"].setText("new@example.invalid")
        dialog.save_button.click()
        self.assertIn("未更改", dialog.feedback.text())
        self.assertEqual(dialog.fields["password"].echoMode(), QLineEdit.EchoMode.Password)
        dialog.reject()
        self.assertEqual(original, _SMTP)
        self.assertTrue(all(not field.text() for field in dialog.fields.values()))
        self.assertIsNone(dialog._on_saved)

    def test_never_renders_an_existing_target_under_a_different_kind(self):
        with self.assertRaisesRegex(ValueError, "渠道不符"):
            TargetDialog(self.host, "webhook", self.saved, existing={"kind": "smtp", "name": "旧", "config": _SMTP})
        self.saved.assert_not_called()

    def test_url_only_auto_selects_feishu_wecom_and_default_generic_without_revealing_url(self):
        for url, protocol, label in (("https://open.feishu.cn/open-apis/bot/v2/hook/TEST_FIXTURE", "feishu", "飞书"),
                                     ("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=TEST_FIXTURE", "wecom", "企业微信"),
                                     ("https://receiver.invalid/notify?auth=TEST_FIXTURE", "custom", "自定义")):
            with self.subTest(protocol=protocol):
                dialog = self.webhook(url)
                self.assertFalse(dialog.advanced.isChecked())
                self.assertEqual(dialog.protocol_box.currentData(), "auto")
                self.assertTrue(dialog.protocol_box.isHidden())
                self.assertIn(label, dialog.protocol_label.text())
                self.assertNotIn("TEST_FIXTURE", dialog.protocol_label.text())
                for key in ("url", "secret", "headers"):
                    self.assertEqual(dialog.fields[key].echoMode(), QLineEdit.EchoMode.Password)
                dialog.save_button.click()
                name, kind, config = self.saved.call_args.args
                self.assertEqual((name, kind), ("获准收件目标", "webhook"))
                self.assertEqual(config, {"url": url, "protocol": protocol, "secret": "", "headers": {},
                                          "template": '{"text":"{{text}}"}' if protocol == "custom" else ""})
                self.assertTrue(all(not field.text() for field in dialog.fields.values()))

    def test_signed_feishu_secret_not_reused_when_switching_endpoint_or_protocol(self):
        url = "https://open.feishu.cn/open-apis/bot/v2/hook/FEISHU_FIXTURE"
        dialog = self.webhook(url)
        dialog.advanced.click()
        self.assertFalse(dialog.fields["secret"].isHidden())
        self.assertTrue(dialog.fields["headers"].isHidden())
        dialog.fields["secret"].setText("fictitious-signing-secret")
        dialog.fields["url"].setText("https://receiver.invalid/hook")
        self.assertTrue(dialog.fields["secret"].isHidden())
        self.assertEqual(dialog.fields["secret"].text(), "")
        dialog.fields["headers"].setText('{"Authorization":"Bearer fake"}')
        dialog.fields["url"].setText(url)
        self.assertFalse(dialog.fields["headers"].text())
        dialog.fields["secret"].setText("fictitious-signing-secret")
        dialog.advanced.click()
        dialog.save_button.click()
        self.assertEqual(self.saved.call_args.args[2]["secret"], "fictitious-signing-secret")

    def test_custom_advanced_json_template_and_masked_headers_pass_structured_values(self):
        dialog = self.webhook("https://receiver.invalid/accept")
        dialog.advanced.click()
        self.assertTrue(dialog.fields["secret"].isHidden())
        self.assertFalse(dialog.fields["template"].isHidden())
        dialog.protocol_box.setCurrentIndex(dialog.protocol_box.findData("custom"))
        template = '{"body":{"message":"{{text}}"}}'
        dialog.fields["template"].setText(template)
        dialog.fields["headers"].setText('{"Authorization":"Bearer DUMMY"}')
        self.assertNotIn("DUMMY", dialog.fields["headers"].displayText())
        dialog.save_button.click()
        config = self.saved.call_args.args[2]
        self.assertEqual((config["protocol"], config["template"], config["headers"]),
                         ("custom", template, {"Authorization": "Bearer DUMMY"}))
        self.assertTrue(all(not field.text() for field in dialog.fields.values()))

    def test_webhook_validation_never_echoes_header_values_and_rejects_duplicate_headers(self):
        dialog = self.webhook("https://receiver.invalid/accept")
        dialog.advanced.click()
        for text in ('{"Authorization":"SENSITIVE", bad}', '[]', '{"key":["SENSITIVE"]}',
                     '{"X-key":"SENSITIVE","x-key":"other"}'):
            with self.subTest(text=text):
                dialog.fields["headers"].setText(text)
                dialog.save_button.click()
                self.saved.assert_not_called()
                self.assertIn("JSON", dialog.feedback.text())
                self.assertNotIn("SENSITIVE", dialog.feedback.text())
        dialog.fields["headers"].clear()
        dialog.fields["template"].setText('{"message":"SENSITIVE"}')
        dialog.save_button.click()
        self.saved.assert_not_called()
        self.assertNotIn("SENSITIVE", dialog.feedback.text())
        dialog.reject()
        self.assertTrue(all(not field.text() for field in dialog.fields.values()))

    def test_explicit_protocol_must_match_actual_endpoint(self):
        dialog = self.webhook("https://receiver.invalid/accept?token=NO_ECHO")
        dialog.advanced.click()
        dialog.protocol_box.setCurrentIndex(dialog.protocol_box.findData("wecom"))
        self.assertTrue(dialog.fields["template"].isHidden())
        self.assertTrue(dialog.fields["secret"].isHidden())
        dialog.save_button.click()
        self.assertFalse(self.saved.called)
        self.assertNotIn("NO_ECHO", dialog.feedback.text())
        self.assertIn("协议", dialog.feedback.text())

    def test_email_dialog_one_recipient_and_secure_mode_port_pair(self):
        dialog = TargetDialog(self.host, "smtp", self.saved)
        self.assertEqual(dialog.fields["password"].echoMode(), QLineEdit.EchoMode.Password)
        self.assertEqual(dialog.fields["port"].text(), "465")
        dialog.security_box.setCurrentIndex(1)
        self.assertEqual(dialog.fields["port"].text(), "587")
        dialog.name_edit.setText("私人邮箱")
        for key, value in {"host": "smtp.example.invalid", "user": "sender@example.invalid",
                           "password": "not-a-real-code", "sender": "sender@example.invalid",
                           "recipient": "a@example.invalid,b@example.invalid"}.items():
            dialog.fields[key].setText(value)
        dialog.save_button.click()
        self.saved.assert_not_called()
        self.assertIn("单个邮箱", dialog.feedback.text())
        dialog.fields["recipient"].setText("a@example.invalid")
        dialog.save_button.click()
        cfg = self.saved.call_args.args[2]
        self.assertEqual((cfg["port"], cfg["security"], cfg["recipient"]), (587, "starttls", "a@example.invalid"))
        self.assertFalse(dialog.fields["password"].text())

    def test_official_robot_uses_application_credentials_and_binding_openid_not_visible_group_number(self):
        dialog = TargetDialog(self.host, "qq", self.saved)
        self.assertEqual(set(dialog.fields), {"app_id", "app_secret", "group_openid"})
        self.assertTrue(all(not field.isHidden() for field in dialog.fields.values()))
        for key in ("app_secret", "group_openid"):
            self.assertEqual(dialog.fields[key].echoMode(), QLineEdit.EchoMode.Password)
        self.assertTrue(dialog.help_text.isHidden())
        instructions = dialog.help_text.text()
        self.assertIn("无需群成员先发消息", instructions)
        self.assertIn("个人 QQ", instructions)
        dialog.name_edit.setText("甲的授权群")
        dialog.fields["app_id"].setText("102938475")
        dialog.fields["app_secret"].setText("test-secret-not-a-credential")
        dialog.fields["group_openid"].setText("12345678")
        dialog.save_button.click()
        self.saved.assert_not_called()
        self.assertNotIn("test-secret-", dialog.feedback.text())
        dialog.fields["group_openid"].setText("0123456789ABCDEF0123456789ABCDEF")
        dialog.save_button.click()
        name, kind, config = self.saved.call_args.args
        self.assertEqual((name, kind), ("甲的授权群", "qq"))
        self.assertEqual(config["group_openid"], "0123456789ABCDEF0123456789ABCDEF")
        self.assertTrue(all(not field.text() for field in dialog.fields.values()))

    def test_route_defaults_to_none_and_never_inherits_other_account_routes(self):
        targets = [{"id": "t1", "kind": "smtp", "name": "本人邮箱"},
                   {"id": "t2", "kind": "webhook", "name": "企微授权群"},
                   {"id": "t3", "kind": "feishu", "name": "旧版授权群"}]
        first = RoutingDialog(self.host, {"name": "账户 A", "target_ids": ["t1"]}, targets, self.saved)
        self.assertEqual(first._selected(), ["t1"])
        second = RoutingDialog(self.host, {"name": "账户 B", "target_ids": []}, targets, self.saved)
        self.assertFalse(second._selected())
        self.assertIn("Webhook", second.choices.item(1).text())
        self.assertIn("飞书（已有）", second.choices.item(2).text())
        second.choices.item(1).setCheckState(Qt.CheckState.Checked)
        second.save_button.click()
        self.saved.assert_called_once_with(["t2"])
        self.assertEqual(first._selected(), ["t1"])

    def test_only_checked_recipients_are_saved_and_email_never_depends_on_group(self):
        targets = [dict(id="gg", kind="qq", name="甲的群"), dict(id="mm", kind="smtp", name="甲的邮箱"),
                   dict(id="ff", kind="feishu", name="另一授权目标")]
        dialog = RoutingDialog(self.host, {"name": "账户甲", "target_ids": []}, targets, self.saved)
        group, mail = dialog.choices.item(0), dialog.choices.item(1)
        group.setCheckState(Qt.CheckState.Checked)
        self.assertEqual(dialog._selected(), ["gg"])
        mail.setCheckState(Qt.CheckState.Checked)
        self.assertEqual(dialog._selected(), ["gg", "mm"])
        group.setCheckState(Qt.CheckState.Unchecked)
        dialog.save_button.click()
        self.saved.assert_called_once_with(["mm"])

    def test_large_authorization_list_filters_without_changing_hidden_grants_or_exposing_config(self):
        targets = [dict(id=f"item{number}", name=f"目标{number:03d}", kind="qq", password="PRIVATE-FIXTURE") for number in range(512)]
        targets[-1].update(name="目标000", kind="smtp")
        dialog = RoutingDialog(self.host, {"name": "账户甲", "target_ids": ["item0", "removed"]}, targets, self.saved)
        dialog.search.setText("邮件")
        self.assertTrue(dialog.choices.item(0).isHidden())
        self.assertFalse(dialog.choices.item(511).isHidden())
        dialog.choices.item(511).setCheckState(Qt.CheckState.Checked)
        self.assertNotIn("PRIVATE", dialog.choices.item(511).text())
        dialog.save_button.click()
        self.saved.assert_called_once_with(["item0", "item511"])

    def test_no_targets_explains_how_to_add_and_can_save_empty(self):
        dialog = RoutingDialog(self.host, {"name": "账户 A"}, [], self.saved)
        texts = "\n".join(label.text() for label in dialog.findChildren(QLabel))
        self.assertIn("通知设置", texts)
        self.assertIn("不向外发送", texts)
        dialog.save_button.click()
        self.saved.assert_called_once_with([])

    def test_routing_privacy_is_visible_and_help_is_optional(self):
        targets = [dict(id='g', kind='qq', name='授权群'), dict(id='mail', kind='smtp', name='值班邮箱')]
        dialog = RoutingDialog(self.host, {'name': '账户甲'}, targets, self.saved)
        direct = '\n'.join(label.text() for label in dialog.findChildren(QLabel) if not label.isHidden())
        self.assertIn('账户甲', direct)
        self.assertIn('仅勾选获准接收此账户数据', direct)
        self.assertIn('完整账号、券商服务器和本机名', direct)
        self.assertTrue(dialog.help_text.isHidden())
        dialog.choices.item(0).setCheckState(Qt.CheckState.Checked)
        dialog.help_button.click()
        self.assertFalse(dialog.help_text.isHidden())
        for scope in ('同一实际收件目标', '默认所有账号共用', '不区分告警类型', '5 分钟', '同一凭证', '30 分钟', '冷却中的自动告警', '手动测试不受此限，也不占用冷却'):
            self.assertIn(scope, dialog.help_text.text())
        self.assertEqual(dialog._selected(), ['g'])
