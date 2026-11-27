"""临时工作区中的设置页集成测试；不枚举 MT5，也不访问网络或真实收件人。"""

import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future
from datetime import datetime
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, Qt, QTime, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QMessageBox

from monitor.cooldown import CooldownPolicy
from monitor.dialogs import RoutingDialog, TargetDialog
from monitor.overview import PNL, STATE, UPDATED
from monitor.schedule import MonitorSchedule
from monitor.spug import XSendGroup, XSendReceipt
from monitor.store import Store
from monitor.transfer import ImportResult, export_settings
from monitor.ui import MainWindow
from tests.test_transfer import LEGACY_211, PASSPHRASE


URL = "https://receiver.invalid/fixture?key=LOCAL_TEST_MARKER"
SMTP = {"host": "mail.example.invalid", "port": 465, "security": "ssl", "user": "sender@example.invalid",
        "sender": "sender@example.invalid", "recipient": "first@example.invalid", "password": "local-fixture-smtp-code"}
QQ = {"app_id": "10739123", "app_secret": "local-fixture-qq-secret", "group_openid": "local-fixture-openid-one"}
SPUG = {"token": "OfflineFixtureToken001", "channels": ["app"]}
WINDOWS_DPAPI = unittest.skipUnless(os.name == "nt", "在 Windows 上使用当前用户 DPAPI 写入临时测试目录")


class SettingsAppTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.root / "迁移测试.json"
        self.enterContext(patch("monitor.pages.windows.autostart_enabled", return_value=False))
        self.enterContext(patch("monitor.notify.Dispatcher.start", autospec=True))
        hub = self.enterContext(patch("monitor.workspace.CollectorHub", autospec=True)).return_value
        hub.poll.return_value = []
        hub.wait_closed.return_value = True
        self.addCleanup(hub.watch.assert_not_called)
        self.addCleanup(hub.probe.assert_not_called)
        for name in ("monitor.discovery._native", "monitor.windows.set_autostart", "monitor.notify.send", "monitor.spug._post",
                     "monitor.qq.access_token", "socket.getaddrinfo", "socket.socket.connect", "socket.socket.connect_ex"):
            guard = self.enterContext(patch(name, side_effect=AssertionError("不允许外部操作")))
            self.addCleanup(guard.assert_not_called)

    def window(self, name, *, list_terminals=lambda: []):
        window = MainWindow(self.root / name, tray=False, list_terminals=list_terminals, check_running=lambda *_: False)
        self.addCleanup(self.dispose, window)
        window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        window.show()
        window.nav[2].click()
        self.app.processEvents()
        self.assertIs(window.stack.currentWidget(), window.settings_page)
        return window

    def wait_for(self, condition, timeout=12):
        deadline = time.monotonic() + timeout
        while not condition() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.assertTrue(condition(), "等待 Qt 回调或后台迁移完成超时")

    def dispose(self, window):
        window.shutdown()
        self.wait_for(window.workspace.drained)
        window.hide()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def open_dialog(self, window, kind):
        captures = [dialog for dialog in window._dialogs if isinstance(dialog, kind)]
        self.assertEqual(len(captures), 1)
        self.assertTrue(captures[0].isVisible())
        return captures[0]

    def choose(self, window, filename, *, importing):
        page = window.settings_page
        page.tabs.setCurrentIndex(1)
        button = page.import_button if importing else page.export_button
        self.assertTrue(button.isEnabled())
        with patch("monitor.ui.choose_file", return_value=filename) as choose_file:
            button.click()
        choose_file.assert_called_once_with(window, importing)

    def wait_transfer(self, window):
        self.assertFalse(window._dialogs)
        self.assertIsNotNone(window._active_transfer)
        self.assertFalse(window.settings_page.tabs.isEnabled())
        self.wait_for(lambda: window._active_transfer is None)
        self.assertTrue(window.settings_page.tabs.isEnabled())

    def save_defaults(self, window, threshold, margin):
        page = window.settings_page
        page.tabs.setCurrentIndex(1)
        page.threshold_edit.setText(threshold)
        page.margin_edit.setText(margin)
        page.save_defaults_button.click()
        self.assertIn("已保存", page.defaults_note.text())

    def save_policy(self, window, policy):
        page = window.settings_page
        page.tabs.setCurrentIndex(1)
        page.scope_box.setCurrentIndex(page.scope_box.findData(policy.scope))
        page.normal_minutes_edit.setText(str(policy.normal_minutes))
        page.spug_minutes_edit.setText(str(policy.spug_minutes))
        page.save_cooldown_button.click()
        self.assertEqual(window.workspace.store.cooldown_policy(), policy)
        self.assertIn('已保存', page.cooldown_note.text())

    def add_target_ui(self, window, kind, name, config):
        page = window.settings_page
        page.tabs.setCurrentIndex(0)
        {"qq": page.add_qq_button, "smtp": page.add_email_button, "spug_xsend": page.add_spug_button,
         "webhook": page.add_webhook_button}[kind].click()
        dialog = self.open_dialog(window, TargetDialog)
        dialog.name_edit.setText(name)
        if kind == "smtp":
            dialog.security_box.setCurrentIndex(dialog.security_box.findData(config["security"]))
        elif kind == "spug_xsend":
            for key, check in dialog.channel_checks.items():
                check.setChecked(key in config['channels'])
        for key, field in dialog.fields.items():
            if key in config:
                field.setText(str(config[key]))
        dialog.save_button.click()
        self.assertFalse(window._dialogs, "目标应已保存并关闭新建窗口")
        row, = [row for row in window.workspace.store.targets() if row["kind"] == kind and row["name"] == name]
        self.assertEqual(page._selected_id(), row["id"])
        return row["id"]

    def edit_target_ui(self, window, key, *, double=False):
        page = window.settings_page
        self.assertTrue(page.select_target(key))
        if double:
            at = page.table.visualItemRect(page.table.item(page.table.currentRow(), 0)).center()
            QTest.mouseClick(page.table.viewport(), Qt.MouseButton.LeftButton, pos=at)
            QTest.mouseDClick(page.table.viewport(), Qt.MouseButton.LeftButton, pos=at)
        else:
            edit = page.row_actions(key)[1]
            self.assertTrue(edit.isEnabled())
            edit.click()
        return self.open_dialog(window, TargetDialog)

    def account_with(self, window, number, targets):
        store = window.workspace.store
        key = store.add_account(f"测试账户{number}", str(self.root / str(number) / "terminal64.exe"),
                                str(900000 + number), "OfflineFixture", "50")
        store.update_account(key, target_ids=targets)
        return key

    def routing(self, window, key):
        row = window.workspace.account(key)
        return set(row["target_ids"])

    def confirm_new_recipient(self, window, dialog, target_id, field, changed):
        before = window.workspace.target_for_edit(target_id)
        routes = {row["id"]: self.routing(window, row["id"]) for row in window.workspace.store.accounts()}
        dialog.fields[field].setText(changed)
        with patch("monitor.ui._message", return_value=False) as confirm:
            dialog.save_button.click()
        confirm.assert_called_once()
        prompt, detail = confirm.call_args.args[1:3]
        self.assertIn("收件范围", prompt)
        self.assertIn("重新授权", detail)
        self.assertNotIn(changed, detail)
        self.assertIn("未更改", dialog.feedback.text())
        self.assertTrue(dialog.isVisible())
        self.assertEqual(window.workspace.target_for_edit(target_id), before)
        for account, routing in routes.items():
            self.assertEqual(self.routing(window, account), routing)
        with patch("monitor.ui._message", return_value=True) as confirm:
            dialog.save_button.click()
        confirm.assert_called_once()
        self.assertFalse(window._dialogs)
        self.assertIn("重新授权", window.note.text())
        new_key = window.settings_page._selected_id()
        self.assertIsNotNone(new_key)
        self.assertNotEqual(new_key, target_id)
        self.assertNotIn(target_id, {row["id"] for row in window.workspace.store.targets()})
        self.assertEqual(window.workspace.target_for_edit(new_key)["config"][field], changed)
        return new_key

    @WINDOWS_DPAPI
    def test_add_smtp_edit_double_click_then_restart_masked_password_still_works_for_rename(self):
        window = self.window("restart-edit")
        key = self.add_target_ui(window, "smtp", "原名称", SMTP)
        dialog = self.edit_target_ui(window, key, double=True)
        self.assertEqual(dialog.name_edit.text(), "原名称")
        self.assertEqual(dialog.fields["password"].echoMode(), QLineEdit.EchoMode.Password)
        self.assertNotIn(SMTP["password"], dialog.fields["password"].displayText())
        with patch("monitor.ui._message", return_value=False) as confirm:
            dialog.name_edit.setText("调整后邮箱")
            dialog.save_button.click()
            confirm.assert_not_called()
        self.assertIn("已保存", window.note.text())
        self.assertEqual(window.settings_page._selected_id(), key)
        window.shutdown()
        self.wait_for(window.workspace.drained)
        window.hide()

        reopened = self.window("restart-edit")
        editor = self.edit_target_ui(reopened, key)
        self.assertEqual(editor.name_edit.text(), "调整后邮箱")
        self.assertEqual(editor.fields["password"].echoMode(), QLineEdit.EchoMode.Password)
        self.assertNotIn(SMTP["password"], editor.fields["password"].displayText())
        editor.name_edit.setText("重启后再次改名")
        with patch("monitor.ui._message", return_value=False) as confirm:
            editor.save_button.click()
            confirm.assert_not_called()
        saved = reopened.workspace.target_for_edit(key)
        self.assertEqual((saved["name"], saved["config"]), ("重启后再次改名", SMTP))
        self.assertEqual(reopened.settings_page._selected_id(), key)
        blobs = list((self.root / "restart-edit" / "credentials").glob("*.dpapi"))
        self.assertTrue(blobs)
        for blob in blobs:
            self.assertNotIn(SMTP["password"].encode(), blob.read_bytes())

    @WINDOWS_DPAPI
    def test_cancel_and_duplicate_edit_keep_names_and_credentials_of_both_targets(self):
        window = self.window("edit-cancel")
        first = self.add_target_ui(window, "webhook", "目标甲", {"url": URL})
        second = self.add_target_ui(window, "webhook", "目标乙", {"url": "https://second.invalid/notify"})
        before = [window.workspace.target_for_edit(key) for key in (first, second)]
        dialog = self.edit_target_ui(window, first)
        dialog.fields["url"].setText("https://changed.invalid/private")
        dialog.reject()
        self.assertFalse(window._dialogs)
        dialog = self.edit_target_ui(window, first)
        self.assertEqual(dialog.fields["url"].text(), URL)
        dialog.name_edit.setText("目标乙")
        with patch("monitor.ui._message", return_value=False) as confirm:
            dialog.save_button.click()
            confirm.assert_not_called()
        self.assertTrue(dialog.isVisible())
        self.assertRegex(dialog.feedback.text(), "已存在|重复|重名")
        self.assertNotIn(URL, dialog.feedback.text())
        dialog.reject()
        self.assertEqual([window.workspace.target_for_edit(key) for key in (first, second)], before)
        self.assertEqual(window.workspace.store.history(), [])

    @WINDOWS_DPAPI
    def test_rotating_smtp_password_keeps_all_explicit_authorizations(self):
        window = self.window("rotate-code")
        mail = self.add_target_ui(window, "smtp", "旧目标", SMTP)
        group = self.add_target_ui(window, "qq", "本人群", QQ)
        direct = self.account_with(window, 1, [mail])
        shared = self.account_with(window, 2, [group, mail])
        dialog = self.edit_target_ui(window, mail)
        dialog.fields["password"].setText("rotated-offline-test-code")
        with patch("monitor.ui._message", return_value=False) as confirm:
            dialog.save_button.click()
            confirm.assert_not_called()
        self.assertFalse(window._dialogs)
        self.assertIn("绑定不变", window.note.text())
        self.assertEqual(window.settings_page._selected_id(), mail)
        self.assertEqual(self.routing(window, direct), {mail})
        self.assertEqual(self.routing(window, shared), {group, mail})
        self.assertEqual(window.workspace.target_for_edit(mail)["config"], dict(SMTP, password="rotated-offline-test-code"))

    @WINDOWS_DPAPI
    def test_switch_email_confirm_revokes_only_that_recipient(self):
        window = self.window("replace-email")
        mail = self.add_target_ui(window, "smtp", "待换邮箱", SMTP)
        group = self.add_target_ui(window, "qq", "另有授权的群", QQ)
        other = self.add_target_ui(window, "webhook", "另有授权的接口", {"url": URL})
        direct = self.account_with(window, 1, [mail, other])
        shared = self.account_with(window, 2, [group, mail])
        untouched = self.account_with(window, 3, [other])
        window.workspace.store.queue_test(target_id=mail)
        dialog = self.edit_target_ui(window, mail)
        replacement = self.confirm_new_recipient(window, dialog, mail, "recipient", "new-recipient@example.invalid")
        self.assertEqual(self.routing(window, direct), {other})
        self.assertEqual(self.routing(window, shared), {group})
        self.assertEqual(self.routing(window, untouched), {other})
        self.assertNotIn(replacement, window.workspace.account(direct)["target_ids"])
        self.assertIsNone(window.workspace.store.claim())
        self.assertIn("取消", window.workspace.store.history()[0]["result"])

    @WINDOWS_DPAPI
    def test_switch_qq_group_keeps_unaffected_group_and_its_mail_but_never_authorizes_new_group(self):
        window = self.window("replace-qq")
        old = self.add_target_ui(window, "qq", "将换收件群", QQ)
        kept = self.add_target_ui(window, "qq", "保留旧授权的群", dict(QQ, group_openid="unrelated-fixture-openid"))
        mail = self.add_target_ui(window, "smtp", "单独授权邮件", SMTP)
        single = self.account_with(window, 1, [old])
        multiple = self.account_with(window, 2, [old, kept, mail])
        unchanged = self.account_with(window, 3, [kept, mail])
        dialog = self.edit_target_ui(window, old)
        self.confirm_new_recipient(window, dialog, old, "group_openid", "new-fixture-group-openid")
        self.assertEqual(self.routing(window, single), set())
        self.assertEqual(self.routing(window, multiple), {kept, mail})
        self.assertEqual(self.routing(window, unchanged), {kept, mail})

    def test_settings_qq_active_test_is_accountless_and_never_uses_another_mailbox(self):
        window = self.window("qq")
        store = window.workspace.store
        store.add_target("直接测试的群", "qq", "selected-group")
        store.add_target("无关邮箱", "smtp", "unrelated-mail")
        store.add_target("其他群", "qq", "unrelated-group")
        window.refresh()
        page = window.settings_page
        self.assertEqual(store.accounts(), [])
        self.assertTrue(page.select_target("unrelated-mail"))
        test = page.row_actions("selected-group")[0]
        self.assertEqual(test.text(), "测试")
        self.assertIn("测试主动告警", test.accessibleName())
        test.click()
        self.assertIs(window.stack.currentWidget(), window.history_page)
        self.assertIn("已记录 1 个目标的测试请求", window.note.text())
        entry, = store.history()
        self.assertEqual((entry["actual"], entry["threshold"], entry["unit"]), (None, None, None))
        self.assertEqual(entry["account"], "渠道配置")
        self.assertIn("直接测试的群", entry["channel"])
        job = store.claim()
        self.assertEqual((job["kind"], job["target_id"]), ("qq", "selected-group"))
        self.assertNotRegex(job["text"], r"[0-9]|美元|%|余额|登录号")
        self.assertTrue(store.authorized(job["id"]))
        store.finish(job["id"], "测试替身：QQ HTTP 429")
        window.refresh()
        self.assertIn('HTTP 429', window.history_page.table.item(0, 6).text())
        self.assertNotIn('已送达', window.history_page.table.item(0, 6).text())
        self.assertIsNone(store.claim(now=time.time() + 300))
        self.assertEqual(len(store.history()), 1)
        self.assertTrue(all("无关邮箱" not in row["channel"] for row in store.history()))

    def paid_test_account(self, window, routes):
        store = window.workspace.store
        self.wait_for(lambda: "未发现" in window.workspace.discovery_status)
        for name, kind, key in (("当班直发", "spug_xsend", "paid"), ("其他直发", "spug_xsend", "other-paid"),
                                ("不使用的直发", "spug_xsend", "unbound"), ("授权邮箱", "smtp", "mail"),
                                ("授权群", "qq", "group")):
            store.add_target(name, kind, key)
        account_id = self.account_with(window, 1, routes)
        window.nav[0].click()
        self.assertEqual(window.overview.selected_id(), account_id)
        button = next(item for item in window.overview.selected_buttons if item.text() == "测试通知")
        self.assertTrue(button.isEnabled())
        return account_id, button

    def assert_paid_confirmation(self, prompt, count, *, account=False):
        prompt.assert_called_once()
        self.assertEqual(prompt.call_args.kwargs["confirm"], "确认付费测试")
        notice = prompt.call_args.args[2]
        self.assertIn(f"{count} 个", notice)
        self.assertRegex(notice, "收费|计费")
        self.assertIn("不限语音", notice)
        self.assertIn("只播报短标题", notice)
        self.assertIn("此账户的测试信息" if account else "不含账户信息", notice)
        self.assertIn("全部不发", notice)
        self.assertIn("每次确认都尝试发送", notice)
        self.assertIn("不受本机告警冷却限制，也不占用冷却", notice)

    @WINDOWS_DPAPI
    def test_spug_settings_even_app_only_requires_confirm_and_no_account_details(self):
        window = self.window("settings-spug-app")
        store = window.workspace.store
        selected = self.add_target_ui(window, 'spug_xsend', '只发 App', SPUG)
        other = self.add_target_ui(window, 'spug_xsend', '其他直发', {'token': 'FixtureOther', 'channels': ['voice', 'mail']})
        window.refresh()
        self.assertEqual(store.accounts(), [])
        page = window.settings_page
        for accepted in (False, True):
            self.assertTrue(page.select_target(other))
            button = page.row_actions(selected)[0]
            self.assertIn("可能计费", button.accessibleName())
            with patch("monitor.ui._message", return_value=accepted) as prompt:
                button.click()
            self.assert_paid_confirmation(prompt, 1)
            if not accepted:
                self.assertEqual(store.history(), [])
                self.assertIsNone(store.claim())
                self.assertIs(window.stack.currentWidget(), page)
        self.assertIs(window.stack.currentWidget(), window.history_page)
        entry, = store.history()
        self.assertEqual((entry["account"], entry["actual"], entry["threshold"]), ("渠道配置", None, None))
        job, = iter(store.claim, None)
        self.assertEqual((job["kind"], job["target_id"], job["title"]), ("spug_xsend", selected, "通知测试"))
        self.assertIn('不含账户数据', job['text'])
        self.assertNotRegex(job['text'], 'MT5 账号|MT5 服务器|监控 VPS|美元|%')
        self.assertIn("已记录 1 个目标的测试请求", window.note.text())
        self.assertIn("实际发送结果见下表", window.note.text())

    @WINDOWS_DPAPI
    def test_check_certificate_from_dirty_target_editor_does_not_change_grants_history_or_vault(self):
        window = self.window('spug-tls-only')
        key = self.add_target_ui(window, 'spug_xsend', '值班 App', SPUG)
        account = self.account_with(window, 1, [key])
        store = window.workspace.store
        editor = self.edit_target_ui(window, key)
        editor.name_edit.setText('未保存的目标备注')
        editor.fields['token'].clear()
        with patch('monitor.spug.check_tls', return_value='模拟证书验证通过。') as probe, patch('monitor.ui._message') as prompt:
            editor.tls_check_button.click()
            self.wait_for(editor.tls_check_button.isEnabled)
            probe.assert_called_once_with()
            prompt.assert_not_called()
        self.assertEqual(editor.tls_status.text(), '模拟证书验证通过。')
        self.assertEqual(editor.name_edit.text(), '未保存的目标备注')
        self.assertIs(window.stack.currentWidget(), window.settings_page)
        stored = window.workspace.target_for_edit(key)
        self.assertEqual((stored['name'], stored['config']), ('值班 App', SPUG))
        self.assertEqual(self.routing(window, account), {key})
        self.assertEqual(store.history(), [])
        self.assertIsNone(store.claim())
        editor.reject()

    def test_account_mixed_targets_cancel_all_or_record_xsend_with_separate_voice_title(self):
        window = self.window("account-paid")
        store = window.workspace.store
        account_id, button = self.paid_test_account(window, ["mail", "paid", "group", "other-paid"])
        for accepted in (False, True):
            with patch("monitor.ui._message", return_value=accepted) as prompt:
                button.click()
            self.assert_paid_confirmation(prompt, 2, account=True)
            if not accepted:
                self.assertIs(window.stack.currentWidget(), window.overview)
                self.assertEqual(store.history(), [])
                self.assertIsNone(store.claim())
        jobs = list(iter(store.claim, None))
        self.assertCountEqual([job["target_id"] for job in jobs], ["mail", "paid", "group", "other-paid"])
        account = window.workspace.account(account_id)
        for job in jobs:
            if job["kind"] == "spug_xsend":
                self.assertEqual(job["title"], "通知测试")
            self.assertIn(account["login"], job["text"])
            self.assertIn(account["server"], job["text"])
        self.assertIs(window.stack.currentWidget(), window.history_page)

    def test_paid_test_confirmation_defaults_to_cancel_for_keyboard_and_escape(self):
        window = self.window('charge-confirm-default')
        store = window.workspace.store
        store.add_target('值班直发', 'spug_xsend', 'paid')
        window.refresh()
        shown = []

        def dismiss():
            box = window.findChild(QMessageBox)
            shown.append((box.defaultButton().text(), box.escapeButton().text()))
            box.reject()

        QTimer.singleShot(0, dismiss)
        window.settings_page.row_actions('paid')[0].click()
        self.assertEqual(shown, [('取消', '取消')])
        self.assertEqual(store.history(), [])
        self.assertIsNone(store.claim())

    def test_paused_start_keeps_two_account_snapshots_manual_tests_and_waits_for_fresh_data_at_opening(self):
        clock = self.enterContext(patch('time.time', return_value=datetime(2025, 6, 3, 20, 10).timestamp()))
        folder = self.root / 'paused-ui'
        seed = Store(folder / 'live.sqlite3')
        try:
            accounts = []
            for number, pnl in ((1, '-78.95'), (2, '21.02')):
                login = str(600000 + number)
                key = seed.add_account(f'值班{number}', str(folder / str(number) / 'terminal64.exe'), login, 'OfflineFixture', '50')
                self.assertTrue(seed.sample(key, login, 'OfflineFixture', 'USD', pnl))
                accounts.append(key)
            seed.add_target('已授权邮箱', 'smtp', 'duty-mail')
            seed.update_account(accounts[1], target_ids=['duty-mail'])
            seed.set_schedule(MonitorSchedule('daily', '22:30', '06:15'))
        finally:
            seed.close()

        scan_entered, release = threading.Event(), threading.Event()

        def scan():
            scan_entered.set()
            release.wait(4)
            return []

        window = self.window('paused-ui', list_terminals=scan)
        self.addCleanup(release.set)
        window.nav[0].click()
        self.wait_for(lambda: '暂停' in window.workspace.discovery_status)
        self.assertFalse(scan_entered.is_set())
        overview = window.overview
        self.assertIn('时段外', overview.schedule_status.text())
        self.assertIn('次日', overview.schedule_summary.text())
        self.assertEqual(overview.count_labels['offline'].text(), '0')
        for key, pnl in zip(accounts, ('-78.95', '+21.02')):
            row = overview._ids.index(key)
            self.assertIn('时段外·已暂停', overview.table.item(row, STATE).text())
            self.assertEqual(overview.table.item(row, PNL).text(), pnl + '\n上次有效值')
        row = overview._ids.index(accounts[1])
        overview.table.setCurrentCell(row, 0)
        updated = overview.table.item(row, UPDATED).text()
        probe, test, _ = overview.selected_buttons
        with patch.object(window, 'probe_requested', side_effect=lambda path, login, server, cb: cb({'health': 'offline', 'detail': '手动测试替身'})) as request, patch('monitor.ui._message') as message:
            probe.click()
        request.assert_called_once()
        self.assertIn('手动测试替身', message.call_args.args[2])
        self.assertEqual(overview.table.item(row, UPDATED).text(), updated)
        test.click()
        self.assertIn('已记录 1 个', window.note.text())
        job = window.workspace.store.claim()
        self.assertEqual((job['target_id'], job['kind']), ('duty-mail', 'smtp'))
        self.assertIn('测试通知', job['text'])
        self.assertFalse(scan_entered.is_set())

        window.nav[0].click()
        clock.return_value = datetime(2025, 6, 3, 22, 30).timestamp()
        window._tick()
        self.assertIn('时段内', overview.schedule_status.text())
        self.assertEqual(overview.selected_id(), accounts[1])
        self.assertIn('等待新读数', overview.table.item(row, STATE).text())
        self.assertIn('上次有效值', overview.table.item(row, PNL).text())
        self.assertEqual(overview.table.item(row, UPDATED).text(), updated)
        self.assertTrue(window.workspace.store.sample(accounts[1], '600002', 'OfflineFixture', 'USD', '22.04'))
        window.refresh()
        self.assertEqual(overview.table.item(overview._ids.index(accounts[1]), PNL).text(), '+22.04')
        self.assertIn('上次有效值', overview.table.item(overview._ids.index(accounts[0]), PNL).text())

    def test_account_qq_only_test_bypasses_charge_prompt_and_never_enqueues_voice(self):
        window = self.window("account-qq-only")
        self.paid_test_account(window, ["mail", "paid", "group"])
        with patch("monitor.ui._message", return_value=False) as prompt:
            window.overview.qq_test_button.click()
        prompt.assert_not_called()
        job, = iter(window.workspace.store.claim, None)
        self.assertEqual((job["target_id"], job["kind"]), ("group", "qq"))
        self.assertIs(window.stack.currentWidget(), window.history_page)

    def test_repeated_settings_and_account_tests_ignore_and_do_not_consume_automatic_cooldown(self):
        window = self.window("independent-manual-tests")
        store = window.workspace.store
        account_id, account_test = self.paid_test_account(window, ["paid", "mail"])
        initial = time.time()
        clock = self.enterContext(patch('time.time', return_value=initial))

        def simulate_service_acceptance():
            attempted = []
            for job in iter(store.claim, None):
                if store.authorized(job["id"], job["credential_id"]):
                    attempted.append(job["kind"])
                    receipt = XSendReceipt((XSendGroup('text', 'accepted', request_id='local-fixture'),)) if job['kind'] == 'spug_xsend' else None
                    store.finish(job["id"], receipt)
            return attempted

        window.nav[2].click()
        paid_test = window.settings_page.row_actions("paid")[0]
        with patch("monitor.ui._message", return_value=False):
            paid_test.click()
        self.assertEqual(store.history(), [])
        for _repeat in range(2):
            window.nav[2].click()
            with patch("monitor.ui._message", return_value=True) as prompt:
                paid_test.click()
            self.assert_paid_confirmation(prompt, 1)
            self.assertEqual(simulate_service_acceptance(), ["spug_xsend"])

        account = window.workspace.account(account_id)
        def set_profit(profit):
            self.assertTrue(store.sample(account_id, account['login'], account['server'], 'USD', profit))

        set_profit('-55.00')
        self.assertCountEqual(simulate_service_acceptance(), ['spug_xsend', 'smtp'])
        clock.return_value = initial + 120
        for _repeat in range(2):
            window.nav[0].click()
            self.assertEqual(window.overview.selected_id(), account_id)
            with patch("monitor.ui._message", return_value=True) as prompt:
                account_test.click()
            self.assert_paid_confirmation(prompt, 1, account=True)
            self.assertIs(window.stack.currentWidget(), window.history_page)
            self.assertIn("已记录 2 个目标的测试请求", window.note.text())
            self.assertNotRegex(window.note.text(), "已排入|已发送|已呼叫|已送达")
            self.assertCountEqual(simulate_service_acceptance(), ['spug_xsend', 'smtp'])
            window.refresh()
            outcomes = [window.history_page.table.item(row, 6).text() for row in (0, 1)]
            for outcome in outcomes:
                self.assertNotIn('冷却', outcome)
                self.assertRegex(outcome, '受理|接受')

        set_profit('0')
        set_profit('-55.00')
        self.assertEqual(simulate_service_acceptance(), [])
        outcomes = store.history()[:2]
        self.assertEqual(len(outcomes), 2)
        for outcome in outcomes:
            self.assertIn('浮亏', outcome['reason'])
            self.assertIn('冷却', outcome['result'])
            self.assertIn('不补发', outcome['result'])
        for elapsed, expected in ((300, ['smtp']), (1800, ['spug_xsend', 'smtp'])):
            clock.return_value = initial + elapsed
            set_profit('0')
            set_profit('-55.00')
            self.assertCountEqual(simulate_service_acceptance(), expected)
        self.assertIsNone(store.claim(now=time.time() + 3600))

    def test_reentrant_test_and_equal_count_paid_recipient_swap_blocked_during_confirmation(self):
        window = self.window("modal-routes")
        store = window.workspace.store
        account_id, button = self.paid_test_account(window, ["mail", "paid", "group"])

        def change_while_asking(*args, **kwargs):
            window.overview.qq_test_button.click()
            store.update_account(account_id, target_ids=["mail", "other-paid", "group"])
            return True

        with patch("monitor.ui._message", side_effect=change_while_asking) as prompt:
            button.click()
        self.assert_paid_confirmation(prompt, 1, account=True)
        self.assertEqual(store.history(), [])
        self.assertIsNone(store.claim())
        self.assertIs(window.stack.currentWidget(), window.overview)
        self.assertIn("Spug 直发目标已变更", window.note.text())
        with patch("monitor.ui._message", return_value=True) as prompt:
            button.click()
        self.assert_paid_confirmation(prompt, 1, account=True)
        self.assertCountEqual([job["target_id"] for job in iter(store.claim, None)], ["mail", "other-paid", "group"])

    @WINDOWS_DPAPI
    def test_spug_alias_edit_preserves_grants_but_changed_credential_requires_explicit_reauthorization(self):
        window = self.window("edit-paid")
        key = self.add_target_ui(window, "spug_xsend", "值班直发", SPUG)
        mail = self.add_target_ui(window, "smtp", "单独授权邮箱", SMTP)
        account = self.account_with(window, 3, [key, mail])
        editor = self.edit_target_ui(window, key)
        self.assertEqual(editor.fields["token"].echoMode(), QLineEdit.EchoMode.Password)
        editor.name_edit.setText("夜班提醒")
        with patch("monitor.ui._message", return_value=False) as prompt:
            editor.save_button.click()
        prompt.assert_not_called()
        self.assertEqual(window.settings_page._selected_id(), key)
        self.assertEqual(window.workspace.target_for_edit(key)["config"], SPUG)
        self.assertEqual(self.routing(window, account), {key, mail})
        replacement = self.confirm_new_recipient(window, self.edit_target_ui(window, key), key, "token", "OfflineFixtureKey002")
        self.assertEqual(self.routing(window, account), {mail})
        window._route(account)
        router = self.open_dialog(window, RoutingDialog)
        item = next(router.choices.item(index) for index in range(router.choices.count())
                    if router.choices.item(index).data(Qt.ItemDataRole.UserRole) == replacement)
        self.assertEqual(item.checkState(), Qt.CheckState.Unchecked)
        item.setCheckState(Qt.CheckState.Checked)
        self.assertIn("可能立即发送并计费", router.feedback.text())
        router.save_button.click()
        self.assertEqual(self.routing(window, account), {mail, replacement})
        self.assertIsNone(window.workspace.store.claim())

    @WINDOWS_DPAPI
    def test_legacy_template_reconfigure_in_ui_never_reuses_old_secret_or_assigns_new_routes(self):
        window = self.window('legacy-paid')
        workspace = window.workspace
        store = workspace.store
        mail = self.add_target_ui(window, 'smtp', '保留绑定的邮箱', SMTP)
        account = self.account_with(window, 2, [mail])
        legacy = 'old-fixture'
        workspace.vault.restore_legacy_spug(legacy, {'url': 'https://push.spug.cc/send/LegacyTemplateMarker'})
        store.import_notification_settings([{'id': legacy, 'kind': 'spug', 'name': '原值班提醒'}], store.defaults())
        window.refresh()
        test, edit, _ = window.settings_page.row_actions(legacy)
        self.assertFalse(test.isEnabled())
        with patch('monitor.ui._message') as prompt:
            test.click()
            edit.click()
        prompt.assert_not_called()
        dialog = self.open_dialog(window, TargetDialog)
        self.assertEqual(dialog.name_edit.text(), '原值班提醒')
        self.assertEqual((dialog.fields['token'].text(), dialog.fields['token'].displayText()), ('', ''))
        replacement = self.confirm_new_recipient(window, dialog, legacy, 'token', SPUG['token'])
        self.assertEqual(workspace.target_for_edit(replacement)['kind'], 'spug_xsend')
        self.assertEqual(workspace.target_for_edit(replacement)['config'], SPUG)
        self.assertEqual(self.routing(window, account), {mail})
        self.assertTrue(window.settings_page.row_actions(replacement)[0].isEnabled())
        self.assertIsNone(store.claim())

    @WINDOWS_DPAPI
    def test_adding_voice_to_an_existing_app_target_must_revoke_account_authorization(self):
        window = self.window('new-scope-fee')
        key = self.add_target_ui(window, 'spug_xsend', '值班 App', SPUG)
        account = self.account_with(window, 7, [key])
        dialog = self.edit_target_ui(window, key)
        dialog.channel_checks['voice'].setChecked(True)
        with patch('monitor.ui._message', return_value=False) as prompt:
            dialog.save_button.click()
        self.assertIn('重新授权', prompt.call_args.args[2])
        self.assertEqual(self.routing(window, account), {key})
        self.assertEqual(window.workspace.target_for_edit(key)['config'], SPUG)
        with patch('monitor.ui._message', return_value=True):
            dialog.save_button.click()
        new_key = window.settings_page._selected_id()
        self.assertNotEqual(key, new_key)
        self.assertEqual(self.routing(window, account), set())
        self.assertEqual(window.workspace.target_for_edit(new_key)['config'], {**SPUG, 'channels': ['voice', 'app']})
        self.assertIsNone(window.workspace.store.claim())

    def test_default_thresholds_flow_to_future_identity_not_existing_accounts(self):
        window = self.window("defaults")
        store = window.workspace.store
        first_path = str(self.root / "A" / "terminal64.exe")
        second_path = str(self.root / "B" / "terminal64.exe")
        first = store.adopt_local(first_path, "900001", "UnitTest", {first_path})
        self.save_defaults(window, "70.5", "155.125")
        self.assertEqual(store.defaults(), {"threshold": "70.50", "margin_threshold": "155.125"})
        self.assertEqual(window.workspace.account(first)["threshold"], "50.00")
        self.assertIsNone(window.workspace.account(first)["margin_threshold"])
        second = store.adopt_local(second_path, "900002", "UnitTest", {first_path, second_path})
        next_account = window.workspace.account(second)
        self.assertEqual((next_account["threshold"], next_account["margin_threshold"], next_account["target_ids"]),
                         ("70.50", "155.125", []))
        self.save_defaults(window, "82.00", "")
        self.assertIsNone(store.defaults()["margin_threshold"])
        self.assertEqual(window.workspace.account(second)["margin_threshold"], "155.125")

    def test_completed_import_of_512_targets_refreshes_one_page_and_last_target_is_routable(self):
        window = self.window("import-many")
        page, store = window.settings_page, window.workspace.store
        account_id = self.account_with(window, 1, [])
        import_rows = [{"id": f"fixture-{index:03d}", "name": f"目标 {index:03d}", "kind": "qq"} for index in range(512)]
        store.import_notification_settings(import_rows, store.defaults())
        future = Future()
        future.set_result(ImportResult(512, 0, 0))
        window._active_transfer = (True, future)
        page.tabs.setEnabled(False)
        window._poll_transfer()
        self.assertIsNone(window._active_transfer)
        self.assertTrue(page.tabs.isEnabled())
        self.assertEqual(page.table.rowCount(), page.PAGE_SIZE)
        self.assertIn("512", page.target_counter.text())
        self.assertIn("512", window.note.text())
        tick = threading.Event()
        QTimer.singleShot(0, tick.set)
        self.wait_for(tick.is_set)
        self.assertTrue(page.select_target("fixture-511"))
        self.assertTrue(page.row_actions("fixture-511")[0].isEnabled())
        self.assertEqual(self.routing(window, account_id), set())
        window._route(account_id)
        router = self.open_dialog(window, RoutingDialog)
        router.search.setText("目标 511")
        last = router.choices.item(511)
        self.assertFalse(last.isHidden())
        last.setCheckState(Qt.CheckState.Checked)
        router.save_button.click()
        self.assertFalse(window._dialogs)
        self.assertEqual(self.routing(window, account_id), {"fixture-511"})
        store.queue_qq_test(account_id)
        job = store.claim()
        self.assertEqual(job["target_id"], "fixture-511")
        self.assertIsNone(store.claim())

    @WINDOWS_DPAPI
    def test_clicking_delete_on_another_row_decline_then_confirm_only_removes_clicked_target(self):
        window = self.window("delete-row")
        page, store = window.settings_page, window.workspace.store
        remove = self.add_target_ui(window, "smtp", "要删除的邮箱", SMTP)
        keep = self.add_target_ui(window, "webhook", "要保留的接口", {"url": URL})
        linked = self.account_with(window, 1, [remove, keep])
        store.queue_test(target_id=remove)
        for accepted in (False, True):
            self.assertTrue(page.select_target(keep))
            button = page.row_actions(remove)[2]
            self.assertEqual(button.text(), "删除")
            with patch("monitor.ui._message", return_value=accepted) as confirm:
                QTest.mouseClick(button, Qt.MouseButton.LeftButton)
            confirm.assert_called_once()
            self.assertEqual(confirm.call_args.kwargs["confirm"], "删除")
            self.assertIn("要删除的邮箱", confirm.call_args.args[2])
            self.assertNotIn("要保留的接口", confirm.call_args.args[2])
            if not accepted:
                self.assertIsNotNone(page.row_actions(remove))
                self.assertEqual(self.routing(window, linked), {remove, keep})
                self.assertEqual(window.workspace.target_for_edit(remove)["config"], SMTP)
        self.assertIn("已删除", window.note.text())
        self.assertIsNone(page.row_actions(remove))
        self.assertEqual([row["id"] for row in store.targets()], [keep])
        self.assertEqual(self.routing(window, linked), {keep})
        self.assertEqual(window.workspace.target_for_edit(keep)["config"]["url"], URL)
        self.assertIsNone(store.claim())

    def test_cancelling_file_picker_json_confirmation_or_old_password_does_not_start_work(self):
        window = self.window("cancel")
        with (patch.object(window._transfer_pool, "submit", side_effect=AssertionError("取消不得执行迁移")) as submit,
              patch("monitor.ui._message", return_value=False) as confirm,
              patch("monitor.ui.legacy_password", return_value=None) as legacy):
            self.choose(window, None, importing=False)
            self.choose(window, None, importing=True)
            confirm.assert_not_called()
            legacy.assert_not_called()
            self.choose(window, self.file, importing=True)
            confirm.assert_called_once()
            self.assertEqual(confirm.call_args.kwargs["confirm"], "导入")
            legacy.assert_not_called()
            self.choose(window, self.root / "旧配置.mt5cfg", importing=True)
            legacy.assert_called_once_with(window)
            confirm.assert_called_once()
            submit.assert_not_called()
        self.assertFalse(window._dialogs)
        self.assertIsNone(window._active_transfer)
        self.assertTrue(window.settings_page.tabs.isEnabled())
        self.assertFalse(self.file.exists())
        self.assertEqual(window.workspace.store.targets(), [])
        self.assertEqual(window.workspace.store.defaults(), {"threshold": "50.00", "margin_threshold": None})

    def test_policy_is_global_survives_restart_and_dirty_draft_blocks_update_and_transfer(self):
        window = self.window('policy-forms')
        page = window.settings_page
        defaults = window.workspace.store.defaults()
        page.tabs.setCurrentIndex(1)
        page.normal_minutes_edit.setText('16')
        self.assertFalse(window._safe_to_update())
        with patch('monitor.ui.choose_file') as picker:
            for importing in (True, False):
                window._choose_transfer(importing)
            picker.assert_not_called()
        window.nav[0].click()
        window.nav[2].click()
        self.assertEqual(page.normal_minutes_edit.text(), '16')
        page.threshold_edit.setText('105')
        policy = CooldownPolicy('account', 16, 70)
        self.save_policy(window, policy)
        self.assertEqual(page.threshold_edit.text(), '105')
        self.assertEqual(window.workspace.store.defaults(), defaults)
        self.assertFalse(window._safe_to_update())
        page.restore_defaults_button.click()
        self.assertTrue(window._safe_to_update())
        window.shutdown()
        self.wait_for(window.workspace.drained)
        window.hide()
        reopened = self.window('policy-forms')
        self.assertEqual(reopened.workspace.store.cooldown_policy(), policy)
        current = reopened.settings_page
        self.assertEqual((current.scope_box.currentData(), current.normal_minutes_edit.text(), current.spug_minutes_edit.text()), ('account', '16', '70'))

    def test_saved_scope_controls_only_shared_recipients_across_loss_and_margin_alerts(self):
        for scope in ('shared', 'account'):
            with self.subTest(scope=scope):
                window = self.window('scope-' + scope)
                self.wait_for(lambda: '未发现' in window.workspace.discovery_status)
                store = window.workspace.store
                self.save_policy(window, CooldownPolicy(scope, 9, 60))
                for name, key in (('当班邮箱', 'common'), ('单独授权', 'separate')):
                    store.add_target(name, 'smtp', key)
                first = self.account_with(window, 1, ['common'])
                second = self.account_with(window, 2, ['common', 'separate'])
                store.update_account(second, margin_threshold='100')

                def accepted_targets():
                    attempted = []
                    for job in iter(store.claim, None):
                        if store.authorized(job['id'], job['credential_id']):
                            attempted.append(job['target_id'])
                            store.finish(job['id'])
                    return attempted

                self.assertTrue(store.sample(first, '900001', 'OfflineFixture', 'USD', '-55'))
                self.assertEqual(accepted_targets(), ['common'])
                self.assertTrue(store.sample(second, '900002', 'OfflineFixture', 'USD', '10', margin='5', margin_level='75'))
                self.assertCountEqual(accepted_targets(), ['separate'] if scope == 'shared' else ['common', 'separate'])
                window.nav[1].click()
                self.assertEqual(window.history_page.table.rowCount(), 3)
                outcomes = [window.history_page.table.item(row, 6).text() for row in range(3)]
                self.assertEqual(sum('冷却' in outcome for outcome in outcomes), int(scope == 'shared'))

    @WINDOWS_DPAPI
    def test_plaintext_json_round_trip_has_no_password_prompt_keeps_qt_responsive_and_excludes_routes(self):
        source = self.window("source")
        key = self.add_target_ui(source, "webhook", "临时授权目标", {"url": URL})
        self.account_with(source, 2, [key])
        self.assertEqual(source.settings_page.table.rowCount(), 1)
        self.save_defaults(source, "87.65", "122.5")
        expected = source.workspace.store.defaults()
        policy = CooldownPolicy('account', 12, 72)
        self.save_policy(source, policy)
        source.nav[0].click()
        source.overview.schedule_button.click()
        edit = source.overview.schedule_dialog
        edit.mode.setCurrentIndex(edit.mode.findData('daily'))
        edit.start.setTime(QTime(22, 30))
        edit.end.setTime(QTime(6, 15))
        edit.apply_button.click()
        self.assertIsNone(source.overview.schedule_dialog)
        self.assertIn('时段已应用', source.note.text())
        self.assertEqual(source.workspace.store.schedule(), MonitorSchedule('daily', '22:30', '06:15'))
        source.nav[2].click()

        started, release, heartbeat = threading.Event(), threading.Event(), threading.Event()
        gui_thread = threading.get_ident()

        def gated(*args):
            if threading.get_ident() == gui_thread:
                raise AssertionError("配置文件读写不能在 GUI 线程内执行")
            started.set()
            if not release.wait(10):
                raise AssertionError("等待 UI 放行导出超时")
            return export_settings(*args)

        with (patch("monitor.ui.export_settings", side_effect=gated), patch("monitor.ui._message", return_value=False) as confirm,
              patch("monitor.ui.legacy_password", return_value=None) as legacy):
            try:
                self.choose(source, self.file, importing=False)
                self.wait_for(started.is_set)
                QTimer.singleShot(0, heartbeat.set)
                self.wait_for(heartbeat.is_set)
                self.assertTrue(source.timer.isActive())
                self.assertFalse(source.settings_page.tabs.isEnabled())
                self.assertFalse(source._dialogs)
                self.assertFalse(self.file.exists())
            finally:
                release.set()
            self.wait_transfer(source)
            confirm.assert_not_called()
            legacy.assert_not_called()
        self.assertIn("已导出 1 个", source.note.text())
        self.assertIn("明文凭据", source.note.text())
        document = json.loads(self.file.read_text(encoding="utf-8"))
        self.assertEqual(set(document), {"format", "version", "targets", "defaults", "schedule", "cooldown_policy"})
        self.assertEqual(document['version'], 3)
        self.assertEqual(document['cooldown_policy'], {'scope': 'account', 'normal_minutes': 12, 'spug_minutes': 72})
        self.assertEqual(document['schedule'], {'mode': 'daily', 'start': '22:30', 'end': '06:15'})
        self.assertEqual(document["defaults"], expected)
        record, = document["targets"]
        self.assertEqual((record["kind"], record["name"], record["config"]["url"]), ("webhook", "临时授权目标", URL))
        self.assertNotIn("900002", self.file.read_text(encoding="utf-8"))

        destination = self.window("destination")
        with (patch("monitor.ui._message", return_value=True) as confirm,
              patch("monitor.ui.legacy_password", return_value=None) as legacy):
            self.choose(destination, self.file, importing=True)
            self.wait_transfer(destination)
            confirm.assert_called_once()
            self.assertEqual(confirm.call_args.kwargs["confirm"], "导入")
            legacy.assert_not_called()
        self.assertIn("导入完成", destination.note.text())
        restored, = destination.workspace.store.targets()
        self.assertEqual((restored["kind"], restored["name"]), ("webhook", "临时授权目标"))
        self.assertEqual(destination.workspace.vault.load(restored["id"])["url"], URL)
        page = destination.settings_page
        self.assertEqual(destination.workspace.store.cooldown_policy(), policy)
        self.assertEqual((page.scope_box.currentData(), page.normal_minutes_edit.text(), page.spug_minutes_edit.text()), ('account', '12', '72'))
        self.assertEqual(page.table.rowCount(), 1)
        self.assertEqual((page.threshold_edit.text(), page.margin_edit.text()),
                         (expected["threshold"], expected["margin_threshold"]))
        self.assertEqual(destination.workspace.store.accounts(), [])
        self.assertEqual(destination.workspace.store.history(), [])
        destination.nav[0].click()
        self.assertIn('22:30 至 次日 06:15', destination.overview.schedule_summary.text())

    def test_json_v1_and_v2_keep_local_intervals_in_page_and_store(self):
        window = self.window('policy-older-files')
        policy = CooldownPolicy('account', 14, 63)
        self.save_policy(window, policy)
        base = {'format': 'MT5TradesMonitor.settings', 'targets': [], 'defaults': {'threshold': '75.00', 'margin_threshold': None}}
        for version in (1, 2):
            document = {**base, 'version': version}
            if version == 2:
                document['schedule'] = {'mode': 'all_day', 'start': '09:00', 'end': '18:00'}
            self.file.write_text(json.dumps(document), encoding='utf-8')
            with patch('monitor.ui._message', return_value=True):
                self.choose(window, self.file, importing=True)
                self.wait_transfer(window)
            self.assertIn('导入完成', window.note.text())
            self.assertEqual(window.workspace.store.cooldown_policy(), policy)
            page = window.settings_page
            self.assertEqual((page.scope_box.currentData(), page.normal_minutes_edit.text(), page.spug_minutes_edit.text()), ('account', '14', '63'))

    @WINDOWS_DPAPI
    def test_real_worker_imports_512_desktop_targets_without_rendering_all_rows(self):
        window = self.window('bulk-desktop-import')
        desktop = self.root / '重定向的桌面'
        desktop.mkdir()
        filename = desktop / '监控配置.JSON'
        targets = [{'name': f'目标 {number:03}', 'kind': 'webhook',
                    'config': {'url': f'https://receiver.invalid/fixture/{number}'}} for number in range(512)]
        filename.write_text(json.dumps({'format': 'MT5TradesMonitor.settings', 'version': 1,
                            'defaults': {'threshold': '89.00', 'margin_threshold': '150.00'},
                            'targets': targets}, ensure_ascii=False), encoding='utf-8-sig')
        with patch('monitor.ui._message', return_value=True):
            self.choose(window, filename, importing=True)
        self.assertIsNotNone(window._active_transfer)
        self.wait_for(lambda: window._active_transfer is None, timeout=60)
        self.assertIn('新增 512 个', window.note.text())
        page, store = window.settings_page, window.workspace.store
        imported = store.targets()
        self.assertEqual(len(imported), len(targets))
        self.assertTrue(page.tabs.isEnabled())
        self.assertEqual(page.table.rowCount(), page.PAGE_SIZE)
        last = next(row for row in imported if row['name'] == '目标 511')
        self.assertTrue(page.select_target(last['id']))
        self.assertEqual(page.row_actions(last['id'])[1].text(), '编辑')
        self.assertEqual(window.workspace.target_for_edit(last['id'])['config']['url'], targets[-1]['config']['url'])
        self.assertEqual((store.accounts(), store.history(), store.claim()), ([], [], None))

    def test_bad_json_reports_on_main_window_then_file_can_be_selected_again(self):
        window = self.window("bad-json")
        self.file.write_text('broken: {"Authorization":"DUMMY-SENSITIVE"', encoding="utf-8")
        with (patch("monitor.ui._message", return_value=True) as confirm,
              patch("monitor.ui.legacy_password", return_value=None) as legacy):
            self.choose(window, self.file, importing=True)
            self.wait_transfer(window)
            self.assertIn("JSON", window.note.text())
            self.assertNotIn("DUMMY-SENSITIVE", window.note.text())
            self.assertEqual(window.workspace.store.defaults(), {"threshold": "50.00", "margin_threshold": None})
            self.assertEqual(window.workspace.store.targets(), [])
            self.file.write_text(json.dumps({"format": "MT5TradesMonitor.settings", "version": 1, "targets": [],
                                             "defaults": {"threshold": "76.00", "margin_threshold": None}}), encoding="utf-8")
            self.choose(window, self.file, importing=True)
            self.wait_transfer(window)
            self.assertIn("导入完成", window.note.text())
            self.assertEqual(window.settings_page.threshold_edit.text(), "76.00")
            self.assertEqual(confirm.call_count, 2)
            legacy.assert_not_called()

    @WINDOWS_DPAPI
    def test_old_cfg_retry_reselects_file_and_uses_legacy_password_only_for_that_format(self):
        window = self.window("old-cfg")
        policy = CooldownPolicy('account', 55, 2)
        self.save_policy(window, policy)
        filename = self.root / "旧版.MT5CFG"
        filename.write_bytes(LEGACY_211)
        with (patch("monitor.ui._message", return_value=False) as confirm,
              patch("monitor.ui.legacy_password", side_effect=["wrong-legacy-fixture", PASSPHRASE]) as legacy):
            self.choose(window, filename, importing=True)
            self.wait_transfer(window)
            self.assertIn("口令", window.note.text())
            self.assertNotIn("wrong-legacy-fixture", window.note.text())
            self.assertEqual(window.workspace.store.defaults(), {"threshold": "50.00", "margin_threshold": None})
            self.assertEqual(window.workspace.store.targets(), [])
            self.choose(window, filename, importing=True)
            self.wait_transfer(window)
            confirm.assert_not_called()
            self.assertEqual([call.args for call in legacy.call_args_list], [(window,), (window,)])
        self.assertIn("导入完成", window.note.text())
        restored, = window.workspace.store.targets()
        self.assertEqual((restored["kind"], restored["name"]), ("qq", "旧版测试群"))
        self.assertEqual(window.settings_page.threshold_edit.text(), "32.75")
        self.assertEqual(window.workspace.store.cooldown_policy(), policy)
        self.assertEqual(filename.read_bytes(), LEGACY_211)
