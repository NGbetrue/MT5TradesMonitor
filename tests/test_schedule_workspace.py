"""时段切换回归：真实 SQLite、线程／子进程，合成终端与临时目录。"""

from contextlib import closing
from datetime import datetime
import json
import multiprocessing
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from monitor.collector import CollectorHub
from monitor.schedule import MonitorSchedule
from monitor.store import Store
from monitor.workspace import Workspace
from tests.test_collector import FileAPI, FileInventory
from tests.test_local_monitor import ProcessTable
from tests.test_workspace import SimulatedHub


def instant(day, hour, minute=0, second=0):
    return datetime(2026, 1, day, hour, minute, second).timestamp()


def until(predicate, timeout=6):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(.008)
    raise AssertionError('预期的测试状态未在时限内出现。')


class ScheduledWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = instant(6, 8, 59)
        self.enterContext(patch('monitor.workspace.time.time', new=lambda: self.now))
        self.table = ProcessTable()
        self.process = {'path': str(self.folder / 'A' / 'terminal64.exe'), 'pid': 4321, 'started': 123456789}
        self.table.show(self.process)
        self.hub = SimulatedHub()
        self.enterContext(patch('monitor.workspace.CollectorHub', return_value=self.hub))
        dispatcher = self.enterContext(patch('monitor.workspace.Dispatcher'))
        dispatcher.return_value.wait_closed.return_value = True
        self.enterContext(patch('monitor.workspace._INTERVAL', .008))
        self.enterContext(patch('monitor.workspace._SCAN_INTERVAL', .035))
        self.enterContext(patch('monitor.workspace._WATCHDOG', .025))
        self.daily = MonitorSchedule('daily', '09:00', '18:00')

    def launch(self, schedule=None, inventory=None):
        if schedule is not None:
            with closing(Store(self.folder / 'live.sqlite3')) as store:
                store.set_schedule(schedule)
        self.ws = Workspace(self.folder, list_terminals=inventory or self.table.list, check_running=self.table.check)
        self.addCleanup(self.close_workspace)

    def close_workspace(self):
        self.ws.close()
        until(self.ws.drained)

    def probe(self, skip=()):
        return until(lambda: next((key for key in self.hub.probes.copy() if key.startswith('local:') and key not in skip), None))

    def emit(self, token, profit, *, probe=False, login='123456789'):
        self.hub.events.put(dict(id=token, probe=probe, at=self.now, health='ok', detail='',
                                 pid=self.process['pid'], started=self.process['started'], login=login, server='Isolated',
                                 currency='USD', profit=profit, margin='10', margin_level='150'))

    def adopt(self, profit):
        token = self.probe()
        self.emit(token, profit, probe=True)
        stream = until(lambda: next(iter(self.hub.watches.copy()), None))
        return self.ws.store.accounts()[0]['id'], stream, token

    def test_start_outside_never_enumerates_manual_probe_and_notification_test_remain_available(self):
        self.launch(self.daily)
        until(lambda: '已暂停' in self.ws.discovery_status)
        self.ws.rescan()
        callback = Mock()
        self.ws.request_probe(self.process['path'], '123456789', 'Isolated', callback)
        token, = self.hub.probes
        self.assertFalse(token.startswith('local:'))
        self.emit(token, -99999, probe=True)
        until(lambda: not self.ws._worker.probes.empty())
        self.ws.poll()
        callback.assert_called_once()
        self.assertEqual(callback.call_args.args[0]['profit'], -99999)
        self.ws.store.add_target('合成目标', 'smtp', 'manual')
        self.ws.store.queue_test(target_id='manual')
        job = self.ws.store.claim()
        self.assertTrue(self.ws.store.authorized(job['id'], job['credential_id']))
        self.assertFalse(self.ws.store.accounts())
        self.assertEqual(self.table.scans(), 0)

    def test_boundary_retains_latch_without_watchdog_then_fresh_recovery_and_second_crossing(self):
        self.now = instant(6, 17, 59, 55)
        self.launch(self.daily)
        key, old_watch, first_probe = self.adopt(-60)
        old_stamp = self.ws.account(key)['last_ok']
        self.ws.store.add_target('合成目标', 'smtp', 'mail')
        self.ws.update(key, target_ids=['mail'])
        self.now = instant(6, 18)
        until(lambda: '已暂停' in self.ws.discovery_status and not self.hub.watches)
        scans = self.table.scans()
        self.ws.update(key, threshold='100')
        self.ws.update(key, threshold='50')
        self.emit(old_watch, 0)
        self.emit(first_probe, -999, probe=True, login='99999')
        self.ws.rescan()
        time.sleep(.10)
        row = self.ws.account(key)
        self.assertEqual((self.table.scans(), row['loss'], row['last_ok'], row['breached']), (scans, '60.00', old_stamp, True))
        self.assertEqual(len(self.ws.store.accounts()), 1)
        before = len(self.ws.store.history())
        self.now = instant(7, 9)
        new_probe = self.probe(skip={first_probe})
        self.emit(old_watch, 0)
        self.emit(first_probe, 0, probe=True)
        self.emit(new_probe, -65, probe=True)
        new_watch = until(lambda: next(iter(self.hub.watches.copy()), None))
        self.assertNotEqual(old_watch, new_watch)
        self.assertEqual(self.ws.account(key)['loss'], '65.00')
        self.assertEqual(len(self.ws.store.history()), before)
        self.emit(new_watch, 0)
        until(lambda: not self.ws.account(key)['breached'])
        self.emit(new_watch, -80)
        until(lambda: self.ws.account(key)['loss'] == '80.00')
        self.assertEqual(len(self.ws.store.history()), before + 1)

    def test_midnight_in_same_session_continues_but_sleep_across_closed_window_requires_new_probe(self):
        self.now = instant(6, 23, 59, 58)
        self.launch(MonitorSchedule('daily', '22:00', '06:00'))
        key, stream, first_probe = self.adopt(-60)
        self.now = instant(7, 0)
        self.emit(stream, -65)
        until(lambda: self.ws.account(key)['loss'] == '65.00')
        self.assertEqual(list(self.hub.watches), [stream])
        self.now = instant(7, 23)
        self.emit(stream, 0)
        new_probe = self.probe(skip={first_probe})
        self.assertFalse(self.hub.watches)
        self.assertEqual(self.ws.account(key)['loss'], '65.00')
        self.assertTrue(self.ws.account(key)['breached'])
        self.emit(new_probe, -70, probe=True)
        until(lambda: self.ws.account(key)['loss'] == '70.00')
        self.assertNotIn(stream, self.hub.watches)
        self.assertEqual(len(self.ws.store.history()), 1)

    def test_inflight_enumeration_is_discarded_and_does_not_block_schedule_save(self):
        entered, release = threading.Event(), threading.Event()
        def slow_list():
            entered.set()
            release.wait(3)
            return self.table.list()
        self.launch(inventory=slow_list)
        self.assertTrue(entered.wait(3))
        try:
            started = time.monotonic()
            self.ws.set_schedule(self.daily)
            self.assertLess(time.monotonic() - started, .7)
            self.assertIn('已暂停', self.ws.discovery_status)
        finally:
            release.set()
        until(lambda: self.table.scans() == 1)
        time.sleep(.06)
        self.assertFalse(self.hub.probes)
        self.assertFalse(self.ws.store.accounts())

    def test_rapid_external_edits_back_to_same_rule_invalidate_outstanding_generation(self):
        self.launch()
        key, stream, first_probe = self.adopt(-63)
        with closing(Store(self.ws.path)) as importing, self.ws._guard:
            importing.set_schedule(self.daily)
            importing.set_schedule(MonitorSchedule())
            self.emit(stream, 0)
            self.emit(first_probe, 0, probe=True, login='1111')
        next_probe = self.probe(skip={first_probe})
        self.emit(next_probe, -69, probe=True)
        until(lambda: self.ws.account(key)['loss'] == '69.00')
        self.assertNotIn(stream, self.hub.watches)
        self.assertTrue(self.ws.account(key)['breached'])
        self.assertEqual(len(self.ws.store.accounts()), 1)
        self.assertEqual(len(self.ws.store.history()), 1)

    def test_preference_lock_contention_does_not_freeze_ui_or_pretend_saved(self):
        self.launch(self.daily)
        until(lambda: '已暂停' in self.ws.discovery_status)
        with closing(sqlite3.connect(self.ws.path)) as locked:
            locked.execute('BEGIN IMMEDIATE')
            started = time.monotonic()
            with self.assertRaises((sqlite3.OperationalError, ValueError)):
                self.ws.set_schedule(MonitorSchedule())
            self.assertLess(time.monotonic() - started, 1)
            self.assertEqual(self.ws.store.schedule(), self.daily)
        self.ws.set_schedule(MonitorSchedule())
        self.assertIsNotNone(self.probe())


class ScheduledChildTests(unittest.TestCase):
    def test_boundary_kills_only_owned_children_and_keeps_a_manual_probe_available_outside(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        now = instant(6, 17, 59, 58)
        self.enterContext(patch('monitor.schedule.time.time', new=lambda: now))
        schedule = MonitorSchedule('daily', '09:00', '18:00')
        for name, login, hang in (('watched', 1234, False), ('identifying', 9876, True)):
            root = folder / name
            root.mkdir()
            (root / 'runtime-data').mkdir()
            (root / 'terminal64.exe').touch()
            (root / 'state.json').write_text(json.dumps(dict(login=login, server='Isolated', profit=-51,
                currency='USD', connected=True, pid=login, started=100, hang=hang)), encoding='utf-8')
        watched, identifying = (folder / name / 'terminal64.exe' for name in ('watched', 'identifying'))
        inventory = FileInventory(folder)
        hub = CollectorHub(interval=60, retry=.12, timeout=8, _factory=FileAPI,
                           _running=inventory.running, _is_running=inventory.verify)
        try:
            hub.set_automatic_window(schedule, schedule.session_at(now))
            hub.watch('watch:owned', watched, '1234', 'Isolated')
            hub.probe('local:owned', identifying)
            def children():
                if not all((path.parent / 'workers').exists() for path in (watched, identifying)):
                    return None
                pids = {int(line) for path in (watched, identifying)
                        for line in (path.parent / 'workers').read_text().splitlines()}
                owned = [process for process in multiprocessing.active_children() if process.pid in pids]
                return owned if len(owned) == 2 else None
            owned = until(children, 10)
            until(lambda: any(event['id'] == 'watch:owned' for event in hub.poll()))
            hub.probe('manual-inside', watched, '1234', 'Isolated')
            answers = []
            def replied():
                answers.extend(hub.poll())
                return any(event['id'] == 'manual-inside' and event['health'] == 'ok' for event in answers)
            until(replied)
            self.assertNotIn('watch:owned', [event['id'] for event in answers])
            now = instant(6, 18)
            def ended(process):
                try:
                    return not process.is_alive()
                except ValueError:
                    return True
            until(lambda: all(ended(process) for process in owned))
            hub.poll()
            hub.watch('watch:late', watched, '1234', 'Isolated')
            hub.probe('local:late', identifying)
            hub.probe('user-test', watched, '1234', 'Isolated')
            manual = until(lambda: next((event for event in hub.poll() if event['id'] == 'user-test'), None), 10)
            self.assertEqual((manual['health'], manual['probe'], manual['profit']), ('ok', True, '-51'))
            self.assertEqual(len((watched.parent / 'workers').read_text().splitlines()), 2)
            self.assertEqual(len((identifying.parent / 'workers').read_text().splitlines()), 1)
            self.assertEqual(len(inventory.running()), 2)
        finally:
            hub.close()
            self.assertTrue(hub.wait_closed(6))


if __name__ == '__main__':
    unittest.main()
