"""Headless workspace integration; neither discovery nor IPC touches real terminals."""

import os
import json
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from monitor.workspace import Workspace


def path_key(path):
    return os.path.normcase(os.path.realpath(path))


class ProcessTable:
    def __init__(self):
        self._lock = threading.Lock()
        self._rows = []
        self._error = None
        self._calls = 0

    def show(self, *rows, error=None):
        with self._lock:
            self._rows = [dict(row) for row in rows]
            self._error = error

    def list(self):
        with self._lock:
            self._calls += 1
            if self._error is not None:
                raise self._error
            return [dict(row) for row in self._rows]

    def check(self, path, pid, started):
        with self._lock:
            return self._error is None and any(
                path_key(row['path']) == path_key(path) and (row['pid'], row['started']) == (pid, started)
                for row in self._rows)

    def scans(self):
        with self._lock:
            return self._calls


class TestHub:
    __test__ = False

    def __init__(self):
        self.probes = queue.Queue()
        self.watches = queue.Queue()
        self.stops = queue.Queue()
        self.events = queue.Queue()
        self.closed = threading.Event()
        self._poll_count = 0
        self._lock = threading.Lock()

    def probe(self, key, path, login=None, server=None):
        self.probes.put((key, path_key(path), login, server))

    def watch(self, key, path, login, server, *, halted=False):
        self.watches.put((key, path_key(path), login, server, halted))

    def stop(self, key):
        self.stops.put(key)

    def set_automatic_window(self, schedule, session):
        pass

    def poll(self):
        with self._lock:
            self._poll_count += 1
        batch = []
        while True:
            try:
                batch.append(self.events.get_nowait())
            except queue.Empty:
                return batch

    def polls(self):
        with self._lock:
            return self._poll_count

    def close(self):
        self.closed.set()

    def wait_closed(self, _timeout):
        return self.closed.is_set()


class LocalMonitorTests(unittest.TestCase):
    server = 'Authorized-Test'
    alpha = '77000123'
    beta = '77000987'

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        directory = self.root / '本机终端'
        directory.mkdir()
        self.path = directory / 'terminal64.exe'
        self.path.touch()
        self.first = {'path': str(self.path), 'pid': 2100, 'started': 100000}
        self.table = ProcessTable()
        self.hub = TestHub()
        self.enterContext(patch('monitor.workspace.CollectorHub', return_value=self.hub))
        dispatcher = self.enterContext(patch('monitor.workspace.Dispatcher'))
        dispatcher.return_value.wait_closed.return_value = True
        self.enterContext(patch('monitor.workspace.Vault', return_value=Mock()))
        self.enterContext(patch('monitor.workspace._INTERVAL', .008))
        self.enterContext(patch('monitor.workspace._SCAN_INTERVAL', .05))

    def launch(self, *rows, error=None):
        self.table.show(*rows, error=error)
        self.ws = Workspace(self.root / 'monitor-data', list_terminals=self.table.list, check_running=self.table.check)
        self.addCleanup(self.shutdown)

    def shutdown(self):
        self.ws.close()
        self.until(self.ws.drained, '关闭后后台线程未结束')

    def until(self, condition, why, timeout=7):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = condition()
            if result:
                return result
            time.sleep(.008)
        self.fail(why)

    def after_scans(self, count=2):
        previous = self.table.scans()
        self.until(lambda: self.table.scans() >= previous + count, '没有继续后台发现终端')

    def applied(self):
        before = self.hub.polls()
        self.until(lambda: self.hub.polls() >= before + 2, '后台没有继续读取采集结果')

    def request(self):
        request, path, login, server = self.hub.probes.get(timeout=7)
        self.assertEqual(path, path_key(self.path))
        self.assertIsNone(login)
        self.assertIsNone(server)
        return request

    def emit(self, key, token, login, profit, *, probe, at=None):
        self.hub.events.put(dict(id=key, probe=probe, at=time.time() if at is None else at, health='ok', detail='',
                                 pid=token['pid'], started=token['started'], login=login, server=self.server,
                                 currency='USC', profit=str(profit), margin='10', margin_level='200.00'))

    def adopt(self, login, profit=-1000, token=None):
        token = token or self.first
        self.emit(self.request(), token, login, profit, probe=True)
        key, path, actual, server, halted = self.hub.watches.get(timeout=7)
        self.assertEqual((path, actual, server, halted), (path_key(self.path), login, self.server, False))
        account = self.until(lambda: self.account(login), '后台未自动建立经终端确认的账户')
        return account['id'], key

    def account(self, login):
        return next((row for row in self.ws.store.accounts() if row['login'] == login), None)

    def swapped(self, watch_id):
        self.hub.events.put(dict(id=watch_id, probe=False, at=time.time(), health='mismatch', detail='账户身份变更。'))
        self.assertEqual(self.hub.stops.get(timeout=7), watch_id)

    def test_empty_at_boot_later_running_process_is_adopted_without_gui_poll(self):
        self.launch()
        self.after_scans()
        self.assertEqual(self.ws.store.accounts(), [])
        self.assertTrue(self.hub.probes.empty())
        self.table.show(self.first)
        account_id, watch = self.adopt(self.alpha, -4999)
        self.assertEqual(self.account(self.alpha)['target_ids'], [])
        self.assertNotIn('fallback_id', self.account(self.alpha))
        self.assertEqual(self.account(self.alpha)['loss'], '49.99')
        self.emit(watch, self.first, self.alpha, -5120, probe=False)
        self.until(lambda: self.ws.account(account_id)['breached'], '没有在后台判断触线')
        self.assertEqual(self.ws.account(account_id)['loss'], '51.20')
        self.assertIsNone(self.ws.store.claim())
        self.after_scans()
        self.assertTrue(self.hub.probes.empty())

    def test_multiple_live_processes_with_one_image_path_are_not_probed(self):
        second = dict(self.first, pid=9888, started=100099)
        self.launch(self.first, second)
        self.after_scans()
        self.assertTrue(self.hub.probes.empty())
        self.assertEqual(self.ws.store.accounts(), [])
        self.table.show(self.first)
        self.adopt(self.alpha)

    def test_reused_pid_late_discovery_response_does_not_adopt_old_identity(self):
        self.launch(self.first)
        old_probe = self.request()
        replacement = dict(self.first, started=self.first['started'] + 1)
        self.table.show(replacement)
        self.emit(old_probe, self.first, self.alpha, -99900, probe=True)
        self.adopt(self.beta, 25, replacement)
        self.assertIsNone(self.account(self.alpha))
        self.assertEqual(self.account(self.beta)['loss'], '0.00')
        self.assertEqual(self.ws.store.history(), [])

    def test_exit_before_discovery_finishes_drops_successful_but_obsolete_snapshot(self):
        self.launch(self.first)
        request = self.request()
        self.table.show()
        self.emit(request, self.first, self.alpha, -99900, probe=True)
        self.applied()
        self.after_scans()
        self.assertEqual(self.ws.store.accounts(), [])
        self.assertEqual(self.ws.store.history(), [])
        self.assertTrue(self.hub.watches.empty())

    def test_logged_out_and_discovery_permission_failure_do_not_create_synthetic_rows(self):
        self.launch(error=PermissionError('sensitive-test-sentinel'))
        self.after_scans()
        self.assertTrue(self.ws.discovery_status)
        self.assertNotIn('sensitive-test-sentinel', self.ws.discovery_status + self.ws.last_error)
        self.assertEqual(self.ws.store.accounts(), [])
        self.table.show(self.first)
        self.hub.events.put(dict(id=self.request(), probe=True, at=time.time(), health='offline', detail='尚未登录。'))
        self.applied()
        self.assertEqual(self.ws.store.accounts(), [])
        self.assertTrue(self.hub.watches.empty())

    def test_changing_login_isolates_readings_latches_and_recipient_authority(self):
        self.launch(self.first)
        first_id, first_watch = self.adopt(self.alpha)
        self.ws.store.add_target('仅甲授权', 'smtp', 'mail-alpha')
        self.ws.store.add_target('甲群', 'qq', 'qq-alpha')
        self.ws.update(first_id, threshold='66', margin_threshold='180', target_ids=['qq-alpha'])
        self.emit(first_watch, self.first, self.alpha, -7100, probe=False)
        self.until(lambda: self.ws.account(first_id)['breached'], '原账户未触线')
        captured_before_switch = time.time()
        self.swapped(first_watch)
        second_id, second_watch = self.adopt(self.beta, -100)
        old, current = self.ws.account(first_id), self.ws.account(second_id)
        self.assertEqual((old['loss'], old['breached'], old['attached']), ('71.00', True, False))
        self.assertEqual(old['health'], 'mismatch')
        self.assertEqual((current['target_ids'], current['margin_threshold']), ([], None))
        self.assertNotEqual(current['threshold'], '66.00')
        self.assertEqual(current['loss'], '1.00')
        self.emit(first_watch, self.first, self.alpha, -999900, probe=False)
        self.applied()
        self.assertEqual(self.ws.account(first_id)['loss'], '71.00')
        self.assertEqual(self.ws.account(second_id)['loss'], '1.00')
        self.swapped(second_watch)
        restored, _ = self.adopt(self.alpha, -6800)
        self.assertEqual(restored, first_id)
        self.emit(first_watch, self.first, self.alpha, 0, probe=False, at=captured_before_switch)
        self.applied()
        previous = self.ws.account(restored)
        self.assertEqual((previous['loss'], previous['breached'], previous['threshold'], previous['target_ids'],
                          previous['margin_threshold']), ('68.00', True, '66.00', ['qq-alpha'], '180.00'))
        self.assertEqual(sum(record['unit'] == 'USD' for record in self.ws.store.history()), 1)

    def test_stop_then_explicit_rescan_does_not_restore_previous_recipient_authority(self):
        self.launch(self.first)
        original, watch = self.adopt(self.alpha)
        self.ws.store.add_target('授权邮箱', 'smtp', 'former')
        self.ws.update(original, target_ids=['former'])
        self.ws.remove_account(original)
        self.assertEqual(self.hub.stops.get(timeout=7), watch)
        self.emit(watch, self.first, self.alpha, -6000, probe=False)
        self.after_scans(3)
        self.assertEqual(self.ws.store.accounts(), [])
        self.assertTrue(self.hub.probes.empty())
        self.ws.rescan()
        restored, _watch = self.adopt(self.alpha)
        self.assertNotEqual(restored, original)
        self.assertEqual(self.ws.account(restored)['target_ids'], [])


class LocalDesktopFlowTests(unittest.TestCase):
    def test_real_qt_hub_and_spawned_reader_produce_a_loss_alarm_and_preserve_it_offline(self):
        from importlib import import_module

        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtCore import QCoreApplication, QEvent, Qt
        from PySide6.QtWidgets import QApplication

        from monitor.collector import CollectorHub
        from monitor.ui import MainWindow

        fixtures = import_module(f'{__package__}.test_collector' if __package__ else 'test_collector')
        app = QApplication.instance() or QApplication([])

        def wait_for(check, description):
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                app.processEvents()
                if check():
                    return
                time.sleep(.015)
            self.fail(description)

        def texts(table):
            return [item.text() for row in range(table.rowCount()) for column in range(table.columnCount())
                    if (item := table.item(row, column)) is not None]

        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            terminals = folder / '操作系统清单替身'
            installed = terminals / '经纪商终端'
            (installed / 'runtime-data').mkdir(parents=True)
            (installed / 'terminal64.exe').touch()
            state_file = installed / 'state.json'
            state = dict(pid=5100, started=900083, login=70008413, server='Authorized-Test',
                         currency='USC', profit=-4999, connected=True, running=True, margin=20, margin_level=500)

            def update_market(**values):
                state.update(values)
                staged = installed / 'next-state.tmp'
                staged.write_text(json.dumps(state), encoding='utf-8')
                for attempt in range(50):
                    try:
                        staged.replace(state_file)
                        return
                    except PermissionError:
                        if attempt == 49:
                            raise
                        time.sleep(.01)

            update_market()
            inventory = fixtures.FileInventory(terminals)

            def create_hub():
                return CollectorHub(interval=.13, retry=.15, timeout=6, _factory=fixtures.FileAPI,
                                    _running=inventory.running, _is_running=inventory.verify)

            with (patch('monitor.workspace.CollectorHub', side_effect=create_hub),
                  patch('monitor.workspace._SCAN_INTERVAL', .09), patch('monitor.workspace._INTERVAL', .015),
                  patch('monitor.notify.Dispatcher.start'), patch('monitor.windows.autostart_enabled', return_value=False)):
                window = MainWindow(folder / '工作区', tray=False, list_terminals=inventory.running,
                                    check_running=inventory.verify)
                try:
                    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
                    window.show()
                    ws = window.workspace
                    wait_for(lambda: '-49.99' in texts(window.overview.table), '初次读取没有显示为净浮亏')
                    account = ws.store.accounts()[0]
                    self.assertEqual(account['login'], '70008413')
                    ws.store.add_target('本账户授权的测试目标', 'smtp', 'test-authorized-mail')
                    ws.update(account['id'], target_ids=['test-authorized-mail'])
                    update_market(profit=5120, margin_level=9778.155)
                    wait_for(lambda: '+51.20' in texts(window.overview.table) and '9778.16%' in texts(window.overview.table),
                             '浮盈和两位保证金比没有在总览显示')
                    self.assertFalse(ws.account(account['id'])['breached'])
                    self.assertIsNone(ws.store.claim())
                    update_market(profit=-5120)
                    wait_for(lambda: '-51.20' in texts(window.overview.table), '有效触线读数没有经后台到达桌面')
                    self.assertTrue(ws.account(account['id'])['breached'])
                    window.select_page(1)
                    wait_for(lambda: any('51.20' in value for value in texts(window.history_page.table)), '未显示真实存储的提醒记录')
                    job = ws.store.claim()
                    self.assertEqual(job['target_id'], 'test-authorized-mail')
                    self.assertIn('MT5 账号：70008413', job['text'])
                    self.assertIn('监控 VPS：', job['text'])
                    self.assertEqual(len([entry for entry in ws.store.history() if entry['unit'] == 'USD']), 1)
                    pids = {int(value) for value in (installed / 'workers').read_text(encoding='utf-8').splitlines()}
                    self.assertTrue(pids and os.getpid() not in pids)
                    update_market(running=False)
                    wait_for(lambda: ws.account(account['id'])['health'] == 'offline', '模拟终端关闭后仍显示有效')
                    last = ws.account(account['id'])
                    self.assertEqual((last['pnl_usd'], last['loss'], last['breached']), ('-51.20', '51.20', True))
                finally:
                    window.shutdown()
                    wait_for(window.workspace.drained, '退出后仍有后台任务')
                    window.hide()
                    window.deleteLater()
                    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
