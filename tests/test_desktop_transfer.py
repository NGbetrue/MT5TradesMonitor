"""使用临时桌面、模拟原生选择器和后台任务；不弹系统窗口，不访问真实桌面。"""

from concurrent.futures import Future
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, call, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QCoreApplication, QEvent, QStandardPaths
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox

from monitor import transfer_dialog
from monitor.ui import MainWindow


class DesktopFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.desktop = self.root / '重定向文件夹' / '监控台桌面'
        self.desktop.mkdir(parents=True)
        self.location = self.enterContext(patch.object(QStandardPaths, 'writableLocation', return_value=str(self.desktop)))
        self.home = self.enterContext(patch.object(Path, 'home', return_value=self.root / '合成用户'))
        for action in ('warning', 'question', 'critical', 'information'):
            self.enterContext(patch.object(QMessageBox, action, return_value=QMessageBox.StandardButton.No))
        self.enterContext(patch.object(QDialog, 'exec', side_effect=AssertionError('不得显示真实原生窗口')))


class DesktopChooserTests(DesktopFixture):
    def setUp(self):
        super().setUp()
        self.dialog = Mock(spec=QFileDialog)
        self.dialog.exec.return_value = QDialog.DialogCode.Accepted
        self.dialog.selectedFiles.return_value = []
        self.factory = Mock(return_value=self.dialog)
        for enum in ('Option', 'FileMode', 'AcceptMode', 'DialogCode'):
            setattr(self.factory, enum, getattr(QFileDialog, enum))
        self.enterContext(patch.object(transfer_dialog, 'QFileDialog', self.factory))

    def choose(self, importing, selected):
        self.dialog.selectedFiles.return_value = selected
        return transfer_dialog.choose_file(None, importing)

    def filters(self):
        return [value for invocation in self.dialog.setNameFilters.call_args_list for value in invocation.args[0]] + [
            invocation.args[0] for invocation in self.dialog.setNameFilter.call_args_list]

    def assert_standard(self, importing):
        self.dialog.setDirectory.assert_called_with(str(self.desktop))
        self.dialog.exec.assert_called_once()
        for option in (QFileDialog.Option.DontUseNativeDialog, QFileDialog.Option.DontConfirmOverwrite):
            for setting in self.dialog.setOption.call_args_list:
                self.assertFalse(setting.args[0] == option and (len(setting.args) == 1 or setting.args[1]))
            for setting in self.dialog.setOptions.call_args_list:
                self.assertFalse(setting.args[0] & option)
        if importing:
            self.dialog.setFileMode.assert_called_with(QFileDialog.FileMode.ExistingFile)
        else:
            self.dialog.setAcceptMode.assert_called_with(QFileDialog.AcceptMode.AcceptSave)
            self.dialog.setDefaultSuffix.assert_called_with('json')

    def test_uses_system_desktop_without_appending_desktop_or_using_working_directory(self):
        self.assertEqual(transfer_dialog.desktop_directory(), self.desktop)
        self.location.assert_called_once_with(QStandardPaths.StandardLocation.DesktopLocation)
        self.home.assert_not_called()

    def test_empty_or_relative_system_location_returns_home_desktop_without_creating_it(self):
        for invalid in ('', '相对路径/Desktop'):
            with self.subTest(invalid=invalid):
                self.location.return_value = invalid
                fallback = self.root / '合成用户' / 'Desktop'
                self.assertEqual(transfer_dialog.desktop_directory(), fallback)
                self.assertFalse(fallback.exists())

    def test_import_starts_at_redirected_desktop_but_accepts_another_folder_and_mixed_case(self):
        folder = self.root / '用户选取的位置'
        folder.mkdir()
        for filename in ('导入.JsOn', '旧版.Mt5CfG'):
            with self.subTest(filename=filename):
                self.dialog.reset_mock()
                target = folder / filename
                target.write_bytes(b'synthetic-file')
                self.assertEqual(self.choose(True, [str(target)]), target)
                self.assert_standard(importing=True)
                filters = ' '.join(self.filters()).casefold()
                self.assertIn('*.json', filters)
                self.assertIn('*.mt5cfg', filters)
                self.assertRegex(filters, r'\(\*(?:\.\*)?\)')
                self.assertEqual(target.read_bytes(), b'synthetic-file')
        self.assertEqual(self.location.call_count, 2)

    def test_export_has_standard_native_overwrite_check_default_name_and_nonexistent_json_suffix(self):
        for entered, expected in (('另存', '另存.json'), ('手选.JSON', '手选.JSON')):
            with self.subTest(filename=entered):
                self.dialog.reset_mock()
                self.assertEqual(self.choose(False, [str(self.desktop / entered)]), self.desktop / expected)
                self.assert_standard(importing=False)
                self.assertEqual(Path(self.dialog.selectFile.call_args.args[0]).name, 'MT5TradesMonitor.json')
                self.assertIn('*.json', ' '.join(self.filters()).casefold())
                self.assertEqual(list(self.desktop.iterdir()), [])

    def test_post_selection_suffix_normalization_cannot_silently_choose_an_existing_file(self):
        existing = self.desktop / '老配置.json'
        existing.write_bytes(b'existing-file-must-survive')
        try:
            chosen = self.choose(False, [str(existing.with_suffix(''))])
        except ValueError:
            chosen = None
        self.assertIsNone(chosen)
        self.assertEqual(existing.read_bytes(), b'existing-file-must-survive')

    def test_cancel_accepted_with_no_selection_or_blank_does_not_choose_the_start_folder(self):
        self.dialog.exec.return_value = QDialog.DialogCode.Rejected
        self.assertIsNone(self.choose(False, [str(self.desktop / 'unselected.json')]))
        self.dialog.exec.return_value = QDialog.DialogCode.Accepted
        for selected in ([], [''], [str(self.desktop / 'a.json'), str(self.desktop / 'b.json')]):
            for importing in (True, False):
                with self.subTest(selected=selected, importing=importing):
                    self.assertIsNone(self.choose(importing, selected))
        for importing in (True, False):
            try:
                whitespace = self.choose(importing, ['   '])
            except ValueError:
                whitespace = None
            self.assertIsNone(whitespace)
        self.assertFalse(list(self.desktop.iterdir()))

    def test_failed_native_exec_disposes_picker_and_allows_a_new_attempt(self):
        self.dialog.exec.side_effect = [OSError('synthetic native picker failure'), QDialog.DialogCode.Accepted]
        with self.assertRaises(OSError):
            self.choose(False, [])
        self.dialog.deleteLater.assert_called_once()
        output = self.desktop / '重试.json'
        self.assertEqual(self.choose(False, [str(output)]), output)
        self.assertEqual(self.factory.call_count, 2)
        self.assertFalse(output.exists())

    def test_unsupported_import_and_export_suffix_do_not_sneak_through_all_files_filter(self):
        existing = self.desktop / 'nonconfig.exe'
        existing.write_bytes(b'not a config')
        for importing in (True, False):
            with self.subTest(importing=importing), self.assertRaises(ValueError):
                self.choose(importing, [str(existing)])
        self.assertEqual(existing.read_bytes(), b'not a config')

    def test_each_chooser_uses_current_system_desktop_and_does_not_remember_last_browsed_location(self):
        next_desktop = self.root / '重定向后的第二个桌面'
        next_desktop.mkdir()
        self.location.side_effect = [str(self.desktop), str(next_desktop)]
        self.dialog.exec.return_value = QDialog.DialogCode.Rejected
        self.assertIsNone(self.choose(True, []))
        self.assertIsNone(self.choose(False, []))
        self.assertEqual(self.dialog.setDirectory.call_args_list, [call(str(self.desktop)), call(str(next_desktop))])


class DesktopTransferWindowTests(DesktopFixture):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.enterContext(patch('monitor.pages.windows.autostart_enabled', return_value=False))
        self.enterContext(patch('monitor.workspace.Dispatcher.start', autospec=True))
        hub = self.enterContext(patch('monitor.workspace.CollectorHub', autospec=True)).return_value
        hub.poll.return_value = []
        hub.wait_closed.return_value = True
        self.window = MainWindow(self.root / 'workspace', tray=False, list_terminals=lambda: [], check_running=lambda *_: False)
        self.addCleanup(self.dispose)
        self.window.timer.stop()
        self.chooser = self.enterContext(patch('monitor.ui.choose_file'))
        self.confirm = self.enterContext(patch('monitor.ui._message', return_value=True))
        self.password = self.enterContext(patch('monitor.ui.legacy_password', return_value=None))
        self.submit = self.enterContext(patch.object(self.window._transfer_pool, 'submit'))
        self.future = Future()
        self.submit.return_value = self.future
        self.path = self.desktop / 'config.JSON'

    def dispose(self):
        self.window.shutdown()
        deadline = time.monotonic() + 4
        while not self.window.workspace.drained() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.assertTrue(self.window.workspace.drained())
        self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def idle(self):
        self.assertIsNone(self.window._active_transfer)
        self.assertTrue(self.window.settings_page.tabs.isEnabled())

    def test_chooser_errors_and_cancel_do_not_queue_and_next_attempt_can_start(self):
        self.chooser.side_effect = [OSError('synthetic file dialog error'), None,
                                   RuntimeError('synthetic native picker error'), self.path]
        for importing in (True, False, False):
            self.window._choose_transfer(importing)
            self.idle()
            self.submit.assert_not_called()
        self.window._choose_transfer(False)
        self.submit.assert_called_once()
        self.assertIsNotNone(self.window._active_transfer)
        self.assertFalse(self.path.exists())

    def test_import_confirmation_and_legacy_password_fail_or_cancel_then_retry(self):
        self.chooser.return_value = self.path
        self.confirm.side_effect = [RuntimeError('test blocked confirmation'), False]
        for _ in range(2):
            self.window._choose_transfer(True)
            self.idle()
        self.chooser.return_value = self.desktop / 'old.MT5CFG'
        self.password.side_effect = [OSError('test password dialog failed'), None, 'fixture-legacy-password']
        for _ in range(2):
            self.window._choose_transfer(True)
            self.idle()
        self.submit.assert_not_called()
        self.window._choose_transfer(True)
        self.submit.assert_called_once()

    def test_reentrant_calls_while_picker_confirming_or_submitting_plus_second_click_start_one_job(self):
        def during_picker(parent, importing):
            if self.chooser.call_count == 1:
                parent._choose_transfer(False)
            return self.path

        def while_confirming(*args, **kwargs):
            if self.confirm.call_count == 1:
                self.window._choose_transfer(False)
            return True

        def while_submitting(work):
            if self.submit.call_count == 1:
                self.window._choose_transfer(True)
            return self.future

        self.chooser.side_effect = during_picker
        self.confirm.side_effect = while_confirming
        self.submit.side_effect = while_submitting
        self.window._choose_transfer(True)
        self.window._choose_transfer(True)
        self.window._choose_transfer(False)
        self.chooser.assert_called_once_with(self.window, True)
        self.confirm.assert_called_once()
        self.submit.assert_called_once()
        self.assertFalse(self.window.settings_page.tabs.isEnabled())

    def test_executor_submission_and_worker_errors_each_release_state_and_allow_retry(self):
        self.chooser.return_value = self.path
        self.submit.side_effect = [RuntimeError('executor unavailable'), self.future, Future()]
        self.window._choose_transfer(False)
        self.idle()
        self.window._choose_transfer(False)
        self.assertIsNotNone(self.window._active_transfer)
        self.future.set_exception(PermissionError('synthetic IO failure'))
        self.window._poll_transfer()
        self.idle()
        self.window._choose_transfer(False)
        self.assertEqual(self.submit.call_count, 3)
        self.assertIsNotNone(self.window._active_transfer)


if __name__ == '__main__':
    unittest.main()
