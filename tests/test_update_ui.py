import os
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, get_ident
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication
from monitor import __version__
from monitor.update_ui import UpdateOptions, UpdatePage, _unavailable


class UpdatePreferencesTests(unittest.TestCase):
    def test_window_wraps_midnight_and_uses_original_local_day(self):
        options = UpdateOptions(maintenance=True, start_minute=23 * 60 + 55)
        for stamp, day in [('2026-11-26 23:54', ''), ('2026-11-26 23:55', '2026-11-26'),
                           ('2026-11-27 00:09', '2026-11-26'), ('2026-11-27 00:10', '')]:
            with self.subTest(stamp=stamp):
                now = datetime.fromisoformat(stamp)
                self.assertEqual(options.window_day(now), day)
                self.assertEqual(replace(options, maintenance=False).window_day(now), '')

    def test_options_roundtrip_and_malformed_boolean_is_rejected(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / 'updates' / 'preferences.json'
            self.assertEqual(UpdateOptions.load(path), UpdateOptions())
            options = UpdateOptions(channel='pilot', maintenance=True, last_attempt='2026-11-27')
            options.save(path)
            self.assertEqual(UpdateOptions.load(path), options)
            path.write_text(path.read_text('utf-8').replace('"maintenance":true', '"maintenance":"true"'), 'utf-8')
            with self.assertRaises(ValueError):
                UpdateOptions.load(path)

    def test_sources_and_selfcheck_do_not_reach_trust_or_network(self):
        with patch('monitor.update_ui.sys.frozen', False, create=True):
            self.assertIn('不会联网', _unavailable(True))
        with patch('monitor.update_ui.sys.frozen', True, create=True):
            self.assertIn('不会联网', _unavailable(False))


class UpdatePageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.prefs = self.folder / 'updates' / 'preferences.json'
        self.confirm, self.lock, self.exit, self.announce = (Mock() for _ in range(4))
        self.confirm.return_value = True
        self.safe = Mock(return_value=True)
        self.check = self.enterContext(patch('monitor.update_ui._check', return_value=SimpleNamespace(version='9.0.0')))
        self.prepare = self.enterContext(patch('monitor.update_ui._prepare'))
        self.enterContext(patch('monitor.update_ui._last_result', return_value=''))
        self.enterContext(patch('socket.socket.connect', side_effect=AssertionError('不允许真实联网')))

    def page(self, *, previous=None, disabled=''):
        with patch('monitor.update_ui._unavailable', return_value=disabled), patch('monitor.update_ui._last_result', return_value=previous):
            page = UpdatePage(None, self.folder, ordinary_session=True, safe_to_install=self.safe,
                              confirm=self.confirm, lock_ui=self.lock, exit_app=self.exit, announce=self.announce)
        self.addCleanup(page.deleteLater)
        self.addCleanup(page.stop)
        return page

    def finished(self, page):
        until = time.monotonic() + 3
        while page._future is not None and not page._future.done() and time.monotonic() < until:
            time.sleep(0.005)
        self.assertTrue(page._future is not None and page._future.done())
        page.poll()

    def test_automatic_check_downloads_in_worker_and_never_exits_by_default(self):
        page = self.page(previous='恢复旧版，未触碰数据。')
        self.assertIn('恢复旧版', page.previous.text())
        owner = get_ident()
        def fetch(folder, version, cancel, *, channel, progress):
            self.assertNotEqual(get_ident(), owner)
            self.assertEqual((folder, version, channel), (self.folder / 'updates' / 'cache', __version__, 'stable'))
            progress(32, 64)
            return SimpleNamespace(version='9.0.0')
        self.check.side_effect = fetch
        page.poll()
        self.check.assert_not_called()
        page._next_check = 0
        page.poll()
        self.finished(page)
        self.assertTrue(page.install_button.isEnabled())
        self.assertIn('9.0.0', page.status.text())
        page.poll()
        self.check.assert_called_once()
        self.assertGreaterEqual(page._next_check - time.monotonic(), 6 * 3600 - 5)
        self.announce.assert_called_once()
        self.prepare.assert_not_called()
        self.exit.assert_not_called()

    def test_deny_manual_install_and_defer_busy_state_then_handoff_once(self):
        page = self.page()
        page.check()
        self.finished(page)
        self.safe.return_value = False
        page.install_button.click()
        self.confirm.assert_not_called()
        self.safe.return_value = True
        self.confirm.return_value = False
        page.install_button.click()
        self.prepare.assert_not_called()
        self.exit.assert_not_called()
        self.confirm.return_value = True
        started, release = Event(), Event()
        owner = get_ident()
        def prepare(folder, version):
            self.assertNotEqual(get_ident(), owner)
            self.assertEqual((folder, version), (self.folder, '9.0.0'))
            started.set()
            self.assertTrue(release.wait(3))
        self.prepare.side_effect = prepare
        try:
            page.install_button.click()
            self.assertTrue(started.wait(2))
            self.lock.assert_called_once_with(True)
            page.poll()
            page._manual_install()
            self.assertTrue(page.preparing)
            self.exit.assert_not_called()
        finally:
            release.set()
        self.finished(page)
        page.poll()
        self.exit.assert_called_once()
        self.prepare.assert_called_once()

    def test_prepare_failure_reenables_ui_without_exit(self):
        page = self.page()
        page.check()
        self.finished(page)
        self.prepare.side_effect = ValueError('更新目录只读。')
        page.install_button.click()
        self.finished(page)
        self.assertIn('目录只读', page.status.text())
        self.assertTrue(page.install_button.isEnabled())
        self.assertEqual([call.args for call in self.lock.call_args_list], [(True,), (False,)])
        self.exit.assert_not_called()

    def test_changed_channel_discards_inflight_even_if_worker_returns_after_cancel(self):
        page = self.page()
        started, release = Event(), Event()
        def fetch(folder, version, cancel, *, channel, progress):
            started.set()
            self.assertTrue(release.wait(3))
            self.assertTrue(cancel.is_set())
            return SimpleNamespace(version='9.0.0')
        self.check.side_effect = fetch
        try:
            page.check()
            self.assertTrue(started.wait(2))
            page.auto.setChecked(False)
            page.channel.setCurrentIndex(1)
            page.apply_button.click()
        finally:
            release.set()
        self.finished(page)
        self.assertFalse(page.ready)
        self.assertEqual((UpdateOptions.load(self.prefs).channel, UpdateOptions.load(self.prefs).automatic), ('pilot', False))
        page._next_check = 0
        page.poll()
        self.check.assert_called_once()
        self.assertTrue(page.check_button.isEnabled())
        self.check.side_effect = None
        self.check.return_value = None
        page.check_button.click()
        self.finished(page)
        self.assertEqual(self.check.call_args.kwargs['channel'], 'pilot')
        self.assertIn('没有可用', page.status.text())

    def test_maintenance_needs_consent_and_persists_failed_attempt_across_restart(self):
        now = self.enterContext(patch('monitor.update_ui.datetime'))
        now.now.return_value = datetime(2026, 11, 27, 3, 12)
        page = self.page()
        self.confirm.return_value = False
        page.maintenance.setChecked(True)
        page.apply_button.click()
        self.assertFalse(self.prefs.exists())
        self.assertFalse(page.maintenance.isChecked())
        self.confirm.return_value = True
        page.maintenance.setChecked(True)
        page.apply_button.click()
        self.assertTrue(UpdateOptions.load(self.prefs).maintenance)
        self.safe.return_value = False
        page.check()
        self.finished(page)
        self.prepare.assert_not_called()
        self.assertEqual(UpdateOptions.load(self.prefs).last_attempt, '')
        self.safe.return_value = True
        self.prepare.side_effect = ValueError('不可写')
        page.poll()
        self.finished(page)
        page.poll()
        self.assertEqual(UpdateOptions.load(self.prefs).last_attempt, '2026-11-27')
        replacement = self.page()
        replacement.check()
        self.finished(replacement)
        self.prepare.assert_called_once()
        self.assertEqual(self.confirm.call_count, 2)
        self.exit.assert_not_called()

    def test_missing_key_or_corrupt_preferences_never_start_automatically(self):
        disabled = self.page(disabled='签名公钥不可用')
        disabled._next_check = 0
        disabled.poll()
        disabled.check_button.click()
        self.assertFalse(disabled.install_button.isEnabled())
        self.assertIn('公钥', disabled.status.text())
        self.prefs.parent.mkdir(parents=True, exist_ok=True)
        self.prefs.write_bytes(b'{')
        page = self.page()
        self.assertFalse(page.auto.isChecked())
        page._next_check = 0
        page.poll()
        self.assertIn('暂停', page.status.text())
        self.check.assert_not_called()

    def test_withdrawn_pilot_or_offline_recheck_disarms_existing_maintenance_candidate(self):
        now = self.enterContext(patch('monitor.update_ui.datetime'))
        page = self.page()
        page.channel.setCurrentIndex(1)
        page.maintenance.setChecked(True)
        page.apply_button.click()
        self.assertTrue(self.prefs.is_file())
        self.assertEqual(self.prefs.relative_to(self.folder).as_posix(), 'updates/preferences.json')
        for result in (None, ValueError('更新源暂时不可用')):
            with self.subTest(outcome=result):
                now.now.return_value = datetime(2026, 11, 27, 2, 0)
                self.check.side_effect = [SimpleNamespace(version='9.0.0'), result]
                page.check()
                self.finished(page)
                self.assertTrue(page.install_button.isEnabled())
                now.now.return_value = datetime(2026, 11, 27, 3, 0)
                page.check()
                self.assertFalse(page.ready)
                self.finished(page)
                self.assertFalse(page.install_button.isEnabled())
                now.now.return_value = datetime(2026, 11, 27, 3, 14)
                page.poll()
                self.prepare.assert_not_called()
                self.assertEqual(UpdateOptions.load(self.prefs).last_attempt, '')

    def test_cancel_inside_maintenance_suppresses_the_window_across_restart(self):
        now = self.enterContext(patch('monitor.update_ui.datetime'))
        now.now.return_value = datetime(2026, 11, 27, 2, 59)
        page = self.page()
        page.maintenance.setChecked(True)
        page.apply_button.click()
        page.check()
        self.finished(page)
        self.confirm.return_value = False
        now.now.return_value = datetime(2026, 11, 27, 3, 0)
        page.install_button.click()
        page.poll()
        self.assertEqual(UpdateOptions.load(self.prefs).last_attempt, '2026-11-27')
        replacement = self.page()
        replacement.check()
        self.finished(replacement)
        self.prepare.assert_not_called()
        self.exit.assert_not_called()

    def test_download_failure_does_not_offer_install_or_stop_monitor(self):
        self.check.side_effect = ValueError('签名无效。')
        page = self.page()
        page.check()
        self.finished(page)
        self.assertIn('签名无效', page.status.text())
        self.assertFalse(page.install_button.isEnabled())
        self.prepare.assert_not_called()
        self.exit.assert_not_called()
