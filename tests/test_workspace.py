import queue
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from monitor.workspace import Workspace


class SimulatedHub:
    def __init__(self):
        self.events = queue.SimpleQueue()
        self.watches = {}
        self.probes = {}
        self.closed = False
        self.reader_threads = set()

    def watch(self, key, path, login, server, *, halted=False):
        self.watches[key] = (path, login, server, halted)

    def probe(self, key, path, login, server=None):
        self.probes[key] = (path, login, server)

    def stop(self, key):
        self.watches.pop(key, None)

    def set_automatic_window(self, schedule, session):
        self.watches.clear()
        self.probes = {key: value for key, value in self.probes.items() if not key.startswith('local:')}

    def poll(self):
        self.reader_threads.add(threading.get_ident())
        batch = []
        while True:
            try:
                batch.append(self.events.get_nowait())
            except queue.Empty:
                return batch

    def close(self):
        self.closed = True

    def wait_closed(self, timeout):
        return self.closed


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.folder = Path(tmp.name)
        self.addCleanup(tmp.cleanup)
        self.factory = self.enterContext(patch("monitor.workspace.CollectorHub", side_effect=SimulatedHub))
        self.dispatch = self.enterContext(patch("monitor.workspace.Dispatcher"))
        self.dispatch.return_value.wait_closed.return_value = True
        self.vault = self.enterContext(patch("monitor.workspace.Vault"))
        self.enterContext(patch("monitor.workspace._INTERVAL", 0.008))
        self.enterContext(patch("monitor.workspace._WATCHDOG", 0.025))
        self.enterContext(patch("monitor.workspace._SCAN_INTERVAL", 0.04))
        self.enterContext(patch("monitor.workspace._RETRY", 0.020))
        self.process = dict(path=str(self.folder / "test" / "terminal64.exe"), pid=1234, started=133000000000000000)
        self.inventory = ()
        self.ws = None
        self.launch()

    def launch(self):
        self.used_probes = set()
        self.ws = Workspace(self.folder, list_terminals=lambda: list(self.inventory),
                            check_running=lambda path, pid, started: dict(path=path, pid=pid, started=started) in self.inventory)
        self.hub = self.ws.hub
        self.addCleanup(self.stop, self.ws)

    def until(self, condition, timeout=4):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = condition()
            if value:
                return value
            time.sleep(.006)
        self.fail(f"预期的后台状态未及时出现：{self.ws.discovery_status} {self.ws.last_error}")

    def stop(self, workspace):
        workspace.close()
        self.until(workspace.drained)

    def event(self, key, profit, **edits):
        return dict(dict(id=key, probe=False, at=time.time(), health="ok", detail="", login="12345678",
                         server="Broker-Test", currency="USC", profit=profit,
                         pid=self.process['pid'], started=self.process['started']), **edits)

    def next_probe(self, *, local):
        request = self.until(lambda: next((key for key in self.hub.probes.copy() if key not in self.used_probes
                                           and key.startswith('local:') == local), None))
        self.used_probes.add(request)
        return request

    def find_stream(self, path, login, server):
        return next((key for key, fields in self.hub.watches.copy().items() if fields[:3] == (path, login, server)), None)

    def stream(self, account_id):
        row = self.ws.account(account_id)
        token = self.find_stream(row['path'], row['login'], row['server'])
        self.assertIsNotNone(token, '此账户尚无已核对的本机采集订阅。')
        return token

    def send_reading(self, account_id, profit, **changes):
        self.hub.events.put(self.event(self.stream(account_id), profit, **changes))

    def create(self, profit=-4999, **changes):
        self.inventory = (self.process,)
        request = self.next_probe(local=True)
        path = self.process['path']
        self.assertEqual(self.hub.probes[request], (path, None, None))
        event = self.event(request, profit, probe=True, **changes)
        self.hub.events.put(event)
        self.until(lambda: self.find_stream(path, event['login'], event['server']))
        matches = [row['id'] for row in self.ws.store.accounts()
                   if (row['path'], row['login'], row['server']) == (path, event['login'], event['server'])]
        self.assertEqual(len(matches), 1)
        return matches[0]

    def history(self):
        return self.ws.store.history()

    def test_crossing_recovery_retrigger_in_background_without_ui_poll_or_real_io(self):
        key = self.create()
        self.ws.store.add_target("本机模拟", "feishu", "simulated")
        self.ws.update(key, target_ids=["simulated"])
        for raw in (-5000, -5120, -4999, -5000, -6000):
            self.send_reading(key, raw)
        self.until(lambda: self.ws.account(key)["loss"] == "60.00")
        self.assertTrue(self.ws.account(key)["breached"])
        self.assertEqual(len(self.history()), 2)
        self.assertEqual({item["actual"] for item in self.history()}, {"50.00"})
        self.assertTrue(all(item["channel"].startswith("飞书") for item in self.history()))
        self.assertNotIn(threading.get_ident(), self.hub.reader_threads)
        self.assertTrue(self.ws.poll())
        self.assertFalse(self.ws.poll())
        self.vault.return_value.load.assert_not_called()

    def test_mismatch_freezes_ledger_across_restart_and_new_identity_is_watched_separately(self):
        key = self.create(-5120)
        stamp = self.ws.account(key)["last_ok"]
        previous_stream = self.stream(key)
        self.hub.events.put(self.event(previous_stream, 123456, login="55443321", server="OtherBroker"))
        self.until(lambda: self.ws.account(key)["health"] == "mismatch")
        self.hub.events.put(self.event(previous_stream, None, health="offline", detail="中断"))
        self.stop(self.ws)
        self.launch()
        current = self.ws.account(key)
        self.assertEqual((current["health"], current["last_ok"], current["loss"], current["breached"]),
                         ("mismatch", stamp, "51.20", True))
        other = self.create(-500, login='55443321', server='OtherBroker')
        self.assertNotEqual(other, key)
        current = self.ws.account(key)
        self.assertEqual((current['attached'], current['last_ok'], current['loss'], current['breached']),
                         (False, stamp, '51.20', True))
        self.assertEqual(self.ws.account(other)['loss'], '5.00')
        self.assertEqual(len(self.history()), 2)

    def test_stale_watchdog_retains_last_value_and_no_risk_recovery_until_new_sample(self):
        with patch("monitor.workspace.STALE_SECONDS", 0.35):
            key = self.create(-5120)
            last = self.ws.account(key)["last_ok"]
            self.until(lambda: self.ws.account(key)["health"] == "offline")
            current = self.ws.account(key)
            self.assertEqual((current["loss"], current["breached"], current["last_ok"]), ("51.20", True, last))
            self.send_reading(key, 10000, at=time.time() - 4)
            self.ws.update(key, threshold="100")
            self.assertTrue(self.ws.account(key)["breached"])
            self.send_reading(key, -5500)
            self.until(lambda: self.ws.account(key)["loss"] == "55.00")
            self.assertFalse(self.ws.account(key)["breached"])
            self.assertEqual(len(self.history()), 2)

    def test_threshold_edit_never_uses_expired_data_even_just_before_watchdog(self):
        key = self.create(-4900)
        with patch("monitor.workspace.STALE_SECONDS", 0):
            self.ws.update(key, threshold="40")
        current = self.ws.account(key)
        self.assertEqual((current["threshold"], current["health"], current["breached"]), ("40.00", "offline", False))
        self.assertTrue(all(row["actual"] is None for row in self.history()))

    def test_margin_alarm_independent_of_dollar_currency_and_ui_poll(self):
        key = self.create(currency="EUR", margin="30", margin_level="9778.16")
        self.ws.update(key, margin_threshold="850")
        self.assertEqual(self.ws.account(key)["margin_level"], "9778.16")
        for level in ("850.00", "600.1", "900", "849.98"):
            self.send_reading(key, -4999, currency="EUR", margin="31", margin_level=level)
        self.until(lambda: self.ws.account(key)["margin_level"] == "849.98")
        self.assertEqual([row['actual'] for row in self.history() if row['unit'] == '%'], ['849.98', '850.00'])
        self.assertEqual(self.ws.account(key)["health"], "unsupported")
        with patch("monitor.workspace.STALE_SECONDS", 0):
            self.ws.update(key, margin_threshold="500")
            self.assertEqual(self.ws.account(key)["margin_state"], "stale")
            self.assertTrue(self.ws.account(key)["margin_breached"])

    def test_no_used_margin_never_creates_a_low_margin_alarm_from_mt5_zero(self):
        key = self.create(margin=0, margin_level=0)
        self.ws.update(key, margin_threshold="10000")
        row = self.ws.account(key)
        self.assertEqual((row["margin_state"], row["margin_level"], row["margin_breached"]), ("no_margin", None, False))
        self.assertFalse(self.history())

    def test_probe_callback_only_runs_on_ui_poll_and_age_is_rechecked_on_display(self):
        results = []
        self.inventory = (self.process,)
        self.next_probe(local=True)
        self.ws.request_probe(self.process['path'], "12345678", None,
                              lambda event: results.append((event, threading.get_ident())))
        request = self.next_probe(local=False)
        self.hub.events.put(self.event(request, -1234, probe=True))
        self.until(lambda: not self.ws._worker.probes.empty())
        self.assertEqual(results, [])
        with patch("monitor.workspace.STALE_SECONDS", 0):
            self.ws.poll()
        self.assertEqual(len(results), 1)
        event, thread = results[0]
        self.assertEqual(thread, threading.get_ident())
        self.assertEqual(event["health"], "offline")
        self.assertNotIn("profit", event)
        self.assertNotIn("login", event)
        self.assertFalse(self.ws.poll())

    def test_late_events_cannot_recreate_removed_account_or_pollute_rebound_account(self):
        removed = self.create()
        old_stream = self.stream(removed)
        self.ws.remove_account(removed)
        self.assertEqual(self.ws.store.ignored_count(), 1)
        self.ws.rescan()
        new = self.create()
        self.assertNotEqual(removed, new)
        self.assertNotEqual(old_stream, self.stream(new))
        self.hub.events.put(self.event(old_stream, -900000))
        self.hub.events.put(self.event(old_stream, None, health="mismatch", detail="终端不匹配"))
        self.send_reading(new, -4998)
        self.until(lambda: self.ws.account(new)["loss"] == "49.98")
        self.assertEqual(len(self.ws.store.accounts()), 1)
        self.assertEqual(self.history(), [])

    def test_db_failure_is_sanitized_and_pending_sample_retried_in_order(self):
        key = self.create()
        self.until(lambda: bool(self.hub.reader_threads))
        path = self.ws.path
        with closing(sqlite3.connect(path)) as db:
            db.execute("""CREATE TRIGGER failing BEFORE UPDATE OF loss ON accounts
                BEGIN SELECT RAISE(ABORT,'fake-sensitive-error-sentinel'); END;""")
        self.send_reading(key, -5120)
        self.send_reading(key, -6000)
        self.until(lambda: bool(self.ws.last_error))
        self.assertIn("磁盘", self.ws.last_error)
        self.assertNotIn("sentinel", self.ws.last_error)
        self.assertFalse(self.ws.account(key)["breached"])
        with closing(sqlite3.connect(path)) as db:
            db.execute("DROP TRIGGER failing")
        self.until(lambda: self.ws.account(key)["loss"] == "60.00" and not self.ws.last_error)
        self.assertEqual(len(self.history()), 1)
        self.assertEqual(self.history()[0]["actual"], "51.20")

    def test_close_nonblocking_and_drained_waits_for_worker_and_drops_queued_callbacks(self):
        entered, release = threading.Event(), threading.Event()
        callback = Mock()
        self.ws.request_probe(self.process['path'], "12345678", None, callback)
        request = self.next_probe(local=False)

        def blocked_poll():
            entered.set()
            release.wait(3)
            return [self.event(request, -1234, probe=True)]

        with patch.object(self.hub, "poll", side_effect=blocked_poll):
            self.assertTrue(entered.wait(3))
            try:
                start = time.monotonic()
                self.ws.close()
                self.assertLess(time.monotonic() - start, 0.5)
                self.assertFalse(self.ws.drained())
                self.assertFalse(self.ws.poll())
            finally:
                release.set()
        self.until(self.ws.drained)
        callback.assert_not_called()
        self.assertTrue(self.hub.closed)
        self.dispatch.return_value.close.assert_called_once()

    def test_reopen_preserves_only_the_bound_account_and_its_last_known_value(self):
        key = self.create()
        old_stream = self.stream(key)
        self.send_reading(key, -6000)
        self.until(lambda: self.ws.account(key)["loss"] == "60.00")
        self.stop(self.ws)
        self.launch()
        self.assertEqual(len(self.ws.store.accounts()), 1)
        self.assertEqual(self.ws.account(key)["health"], "waiting")
        self.assertEqual(self.ws.account(key)["loss"], "60.00")
        self.assertTrue(self.ws.account(key)["breached"])
        self.assertEqual(self.create(-6200), key)
        self.assertEqual(list(self.hub.watches), [self.stream(key)])
        self.assertNotEqual(self.stream(key), old_stream)
        self.assertEqual(self.ws.account(key)['loss'], '62.00')
        self.assertEqual(self.ws.account(key)['health'], 'ok')
        self.assertEqual(len(self.history()), 1)


if __name__ == "__main__":
    unittest.main()
