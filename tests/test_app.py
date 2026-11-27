"""真实 Qt 控件与临时 SQLite 的应用级测试；不使用用户账户或通知凭据。"""

import os
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QCloseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox, QPushButton

import run
from monitor import __version__, windows
from monitor.ui import MainWindow


class ApplicationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.context = self.enterContext(ExitStack())
        self.folder = Path(self.context.enter_context(tempfile.TemporaryDirectory()))
        self.denied = []
        self.context.enter_context(patch.object(windows, "autostart_enabled", return_value=False))
        for operation in ("monitor.windows.set_autostart", "monitor.notify.send", "monitor.collector._mt5_module",
                          "monitor.collector.CollectorHub.watch", "socket.socket.connect", "socket.socket.connect_ex"):
            guard = self.context.enter_context(patch(operation, side_effect=AssertionError(f"不允许真实外部操作：{operation}")))
            self.denied.append(guard)

    def tearDown(self):
        for guard in self.denied:
            guard.assert_not_called()

    def window(self, *, list_terminals=lambda: []):
        window = MainWindow(self.folder, tray=False, list_terminals=list_terminals, check_running=lambda *_: False)
        self.addCleanup(self.dispose, window)
        window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        window.show()
        self.app.processEvents()
        return window

    def wait_for(self, condition, timeout=5):
        deadline = time.monotonic() + timeout
        while not condition() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.assertTrue(condition(), "等待工作区状态迁移超时")

    def dispose(self, window):
        window.shutdown()
        self.wait_for(window.workspace.drained)
        window.hide()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_fresh_install_starts_with_no_accounts_targets_or_messages(self):
        window = self.window()
        self.assertEqual(window.workspace.store.accounts(), [])
        self.assertEqual(window.workspace.store.targets(), [])
        self.assertEqual(window.workspace.store.history(), [])
        self.assertTrue(window.overview.empty.isVisible())
        self.assertEqual(list(self.folder.glob("*.sqlite3")), [self.folder / "live.sqlite3"])

    def test_compact_home_shows_local_machine_without_guide_or_idle_status_paragraph(self):
        with patch('monitor.ui.machine_name', return_value='VPS-01'):
            window = self.window()
        self.assertEqual(window.host_label.text(), 'VPS-01')
        self.assertEqual(window.host_label.accessibleName(), '本机名称：VPS-01')
        self.assertEqual(window.version_label.text(), f'软件版本：{__version__}')
        self.assertTrue(window.version_label.isVisible() and window.host_label.isVisible())
        self.assertFalse(any('使用指南' in button.text() for button in window.findChildren(QPushButton)))
        self.assertFalse(any('仅监控' in label.text() for label in window.findChildren(QLabel) if label.isVisible()))
        self.assertFalse(window.note.isVisible())
        window._flash('反馈可见', duration=0)
        self.assertTrue(window.note.isVisible())
        window._tick()
        self.assertFalse(window.note.isVisible())

    def test_sidebar_keeps_full_long_machine_name_available_across_pages(self):
        hostname = 'LONG-VPS-NAME-' * 4 + '01'
        with patch('monitor.ui.machine_name', return_value=hostname):
            window = self.window()
        self.assertNotEqual(window.host_label.text(), hostname)
        self.assertTrue(window.host_label.text().endswith('01'))
        self.assertEqual(window.host_label.toolTip(), hostname)
        window.select_page(3)
        self.assertTrue(window.host_label.isVisible() and window.version_label.isVisible())
        self.assertIn(f'当前版本 {__version__}  ·  Windows x64', [label.text() for label in window.update_page.findChildren(QLabel)])

    def test_account_qq_button_records_official_failure_without_queuing_any_mail(self):
        from monitor.notify import DeliveryError, Dispatcher

        self.context.enter_context(patch.object(Dispatcher, "start"))
        window = self.window()
        store = window.workspace.store
        key = store.add_account("账户甲", str(self.folder / "A" / "terminal64.exe"), "123456", "Broker", "50")
        for name, kind, target in (("甲授权群", "qq", "group"), ("甲邮箱", "smtp", "mail"), ("乙邮箱", "smtp", "other")):
            store.add_target(name, kind, target)
        store.update_account(key, target_ids=["group", "mail"])
        window.refresh()
        from PySide6.QtWidgets import QPushButton
        button = next(item for item in window.overview.findChildren(QPushButton) if item.text() == "测试主动告警")
        self.assertTrue(button.isEnabled())
        button.click()
        self.assertEqual(window.stack.currentIndex(), 1)
        vault = Mock()
        vault.load.return_value = {'app_id': '123', 'app_secret': 'offline-secret', 'group_openid': 'offline_group'}
        dispatcher = Dispatcher(window.workspace.path, vault)
        with (patch("monitor.qq.access_token", return_value="test-token"),
              patch("monitor.notify.send", side_effect=[DeliveryError("QQ 主动消息权限不足"), None]) as network):
            first = store.claim()
            self.assertEqual(first["target_id"], "group")
            store.finish(*dispatcher._deliver(store, first))
            self.assertEqual(network.call_count, 1)
        self.assertIsNone(store.claim())
        entries = store.history()
        self.assertEqual(len(entries), 1)
        self.assertTrue(any("权限" in entry["result"] for entry in entries))

    def test_inline_threshold_persists_or_explains_invalid_input(self):
        window = self.window()
        key = window.workspace.store.add_account("账户甲", str(self.folder / "A" / "terminal64.exe"), "123456", "Broker", "50")
        window.refresh()
        field = window.overview._controls[key][0]
        field.setFocus()
        for typed, saved, confirmation in (("100", "100.00", "已保存"), ("0", "100.00", "正数")):
            field.selectAll()
            QTest.keyClicks(field, typed)
            QTest.keyClick(field, Qt.Key.Key_Return)
            self.app.processEvents()
            self.assertEqual(window.workspace.account(key)["threshold"], saved)
            self.assertIn(confirmation, window.note.text())
            self.assertEqual(field.text(), saved)

    def close_choice(self, window, choice):
        event = QCloseEvent()

        def answer(box):
            button = next(button for button in box.buttons() if button.text() == choice)
            self.assertTrue(button.isEnabled())
            button.click()
            return 0

        with patch.object(QMessageBox, "exec", new=answer):
            window.closeEvent(event)
        return event

    def test_edit_percentage_on_overview_records_an_independent_percentage_alert(self):
        from PySide6.QtWidgets import QLineEdit

        terminal = str(self.folder / "A" / "terminal64.exe")
        self.enterContext(patch("monitor.collector.CollectorHub.probe", autospec=True))
        window = self.window(list_terminals=lambda: [{"path": terminal, "pid": 41, "started": 1}])
        store = window.workspace.store
        key = store.add_account("账户甲", terminal, "123456", "Broker", "50")
        self.assertTrue(store.sample(key, "123456", "Broker", "USC", "-100", margin="50", margin_level="9778.16"))
        window.refresh()
        editor = next(field for field in window.overview.findChildren(QLineEdit) if "保证金比" in field.accessibleName())
        editor.setFocus()
        QTest.keyClicks(editor, "9778.16")
        QTest.keyClick(editor, Qt.Key.Key_Return)
        row = window.workspace.account(key)
        self.assertEqual((row["margin_threshold"], row["margin_breached"], row["breached"]), ("9778.16", True, False))
        window.select_page(1)
        self.assertEqual(window.history_page.table.rowCount(), 1)
        self.assertIn("9778.16%", window.history_page.table.item(0, 3).text().replace(" ", ""))

    def test_hide_to_tray_does_not_stop_background_workers(self):
        window = self.window()
        window.tray = Mock()
        window.tray.isSystemTrayAvailable.return_value = True
        event = self.close_choice(window, "最小化到托盘，继续监控")
        self.assertFalse(event.isAccepted())
        self.assertFalse(window.isVisible())
        self.assertTrue(window.timer.isActive())
        self.assertFalse(window.workspace.stopped)
        self.assertFalse(window.workspace.drained())
        window._restore()
        self.assertTrue(window.isVisible())

    def test_exit_is_explicit_stops_workspace_and_does_not_quit_shared_test_app(self):
        window = self.window()
        with patch.object(QApplication, "quit") as quit_requested:
            self.assertFalse(self.close_choice(window, "取消").isAccepted())
            self.assertFalse(window.workspace.stopped)
            quit_requested.assert_not_called()
            self.assertTrue(self.close_choice(window, "退出并停止监控").isAccepted())
            quit_requested.assert_called_once()
        self.assertTrue(window.workspace.stopped)
        self.assertFalse(window.timer.isActive())
        window.shutdown()

    def test_entry_always_opens_account_database_and_releases_lock(self):
        app = Mock()
        app.exec.return_value = 0
        app.primaryScreen.return_value.availableGeometry.return_value.width.return_value = 1400
        app.primaryScreen.return_value.availableGeometry.return_value.height.return_value = 1000
        fake = Mock()
        fake.width.return_value, fake.height.return_value = 1180, 735
        with (patch("PySide6.QtWidgets.QApplication", return_value=app), patch("monitor.theme.apply_theme"),
              patch("PySide6.QtCore.QTranslator"), patch("monitor.preferences.data_folder", return_value=self.folder),
              patch("monitor.ui.MainWindow", return_value=fake) as opened):
            with patch.object(sys, "argv", ["run.py"]):
                self.assertEqual(run.main(), 0)
            opened.assert_called_once_with(self.folder)
            self.assertFalse((self.folder / "monitor.lock").exists())
