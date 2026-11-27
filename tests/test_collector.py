"""Only local fakes: no MT5 installation, trading account or broker traffic."""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from monitor.collector import CollectorHub, _Binding, _Session


class StubAPI:
    def __init__(self):
        self.initializes = []
        self.terminal_reads = 0
        self.account_reads = 0
        self.ok = True
        self.extra = {}
        self.terminal_change = {}
        self.account_change = {}
        self.data_directory = None

    def initialize(self, path, **kwargs):
        self.initializes.append((path, kwargs))
        self.directory = os.path.dirname(path)
        return self.ok

    def terminal_info(self):
        self.terminal_reads += 1
        values = {"path": self.directory, "data_path": self.data_directory or self.directory, "connected": True}
        if self.terminal_reads == 2:
            values.update(self.terminal_change)
        return SimpleNamespace(**values)

    def account_info(self):
        self.account_reads += 1
        values = {"login": 123456789, "server": "VTmarkets-test", "currency": "USC", "profit": -5120.01, "trade_allowed": False}
        values.update(self.extra)
        if self.account_reads == 2:
            values.update(self.account_change)
        return SimpleNamespace(**values)

    def last_error(self):
        return -10001, "untrusted diagnostic containing private data"

    def shutdown(self):
        pass


class SessionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "terminal64.exe"
        self.path.touch()
        self.bind = _Binding.create(self.path, "123456789", "VTmarkets-test")
        self.process = {"path": str(self.path), "pid": 1308, "started": 1000}
        self.running = Mock(return_value=[self.process])
        self.verify = Mock(return_value=True)

    def session(self, api, binding=None):
        return _Session(binding or self.bind, lambda: api, self.running, self.verify)

    def test_specified_path_only_no_credentials_or_login_switch(self):
        api = StubAPI()
        session = self.session(api)
        first = session.read()
        self.assertEqual((first["health"], first["profit"], first["currency"]), ("ok", "-5120.01", "USC"))
        self.assertEqual(session.read()["health"], "ok")
        self.assertEqual(api.initializes, [(self.bind.path, {"timeout": 8000})])
        self.assertEqual((first['pid'], first['started']), (1308, 1000))
        self.verify.assert_called_with(self.bind.path, 1308, 1000)

    def test_does_not_search_for_missing_executable(self):
        api = StubAPI()
        self.path.unlink()
        result = self.session(api).read()
        self.assertEqual(result["health"], "offline")
        self.assertFalse(api.initializes)
        self.assertNotIn("profit", result)

    def test_margin_and_profit_are_read_from_the_same_verified_snapshot_in_native_units(self):
        api = StubAPI()
        api.extra = {"margin": 1.5, "margin_level": 500}
        api.account_change = {"margin": 432, "margin_level": 9778.16, "profit": -5120}
        snapshot = self.session(api).read()
        self.assertEqual((snapshot["margin"], snapshot["margin_level"], snapshot["currency"], snapshot["profit"]),
                         ("432", "9778.16", "USC", "-5120"))

    def test_unavailable_ratio_does_not_discard_profit_or_become_zero(self):
        api = StubAPI()
        api.extra = {"margin": 12, "margin_level": float("nan")}
        snapshot = self.session(api).read()
        self.assertEqual((snapshot["health"], snapshot["margin_level"], snapshot["profit"]), ("ok", None, "-5120.01"))

    def test_valid_margin_is_not_converted_or_discarded_when_dollars_are_unavailable(self):
        api = StubAPI()
        api.extra = {"margin": 120, "margin_level": -1.2, "profit": float("nan"), "currency": ""}
        snapshot = self.session(api).read()
        self.assertEqual((snapshot["health"], snapshot["margin_level"], snapshot["profit"], snapshot["currency"]),
                         ("ok", "-1.2", None, "未知"))

    def test_rejects_wrong_server_and_wrong_account(self):
        for changes in ({"server": "Other"}, {"login": 555555555}):
            with self.subTest(changes):
                api = StubAPI()
                api.extra = changes
                result = self.session(api).read()
                self.assertEqual(result["health"], "mismatch")
                self.assertNotIn("profit", result)
                self.assertNotIn("margin_level", result)
                self.assertNotIn("555555555", result["detail"])

    def test_rejects_terminal_switch_or_disconnect_during_read(self):
        for key, value, health in (("data_path", "C:\\wrong", "mismatch"), ("path", "", "mismatch"), ("connected", False, "offline")):
            with self.subTest(key=key):
                api = StubAPI()
                api.terminal_change[key] = value
                result = self.session(api).read()
                self.assertEqual(result["health"], health)
                self.assertEqual(api.account_reads, 2)
                self.assertNotIn("profit", result)

    def test_first_probe_rejects_server_switch_between_reads(self):
        bind = _Binding.create(self.path, None, None, probe=True)
        api = StubAPI()
        api.account_change = {"server": "SameLogin-DifferentServer"}
        self.assertEqual(self.session(api, bind).read()["health"], "mismatch")

    def test_unusable_data_is_not_a_zero_or_success(self):
        for change in ({"profit": float("nan")}, {"profit": float("-inf")}, {"currency": ""}, {"server": ""}, {"login": 0}):
            with self.subTest(change):
                api = StubAPI()
                api.extra = change
                result = self.session(api).read()
                self.assertEqual(result["health"], "offline")
                self.assertNotIn("profit", result)

    def test_connection_failure_does_not_expose_private_diagnostic(self):
        api = StubAPI()
        api.ok = False
        result = self.session(api).read()
        self.assertEqual(result["health"], "offline")
        self.assertIn("-10001", result["detail"])
        self.assertNotIn("private data", result["detail"])
        self.assertNotIn("profit", result)

    def test_absent_unrelated_or_ambiguous_running_instance_never_initializes(self):
        other = str(self.path.parent / 'other' / 'terminal64.exe')
        for found in ([], [dict(self.process, path=other)], [self.process, dict(self.process, pid=4100)],
                      [dict(self.process, started=None)], [dict(self.process, pid=True)]):
            with self.subTest(found=found):
                self.running.return_value = found
                api = StubAPI()
                answer = self.session(api).read()
                self.assertEqual(answer['health'], 'offline')
                self.assertNotIn('profit', answer)
                self.assertEqual(api.initializes, [])

    def test_running_check_failure_before_attach_never_calls_initialize(self):
        self.verify.return_value = False
        api = StubAPI()
        self.assertEqual(self.session(api).read()['health'], 'offline')
        self.assertEqual(api.initializes, [])

    def test_generation_change_between_lookup_and_attach_never_calls_initialize(self):
        self.running.side_effect = [[self.process], [dict(self.process, started=2000)]]
        api = StubAPI()
        self.assertEqual(self.session(api).read()['health'], 'offline')
        self.assertEqual(api.initializes, [])

    def test_pid_reuse_or_new_second_instance_during_read_discards_snapshot(self):
        for found in ([dict(self.process, started=2000)], [self.process, dict(self.process, pid=5010)]):
            with self.subTest(found=found):
                self.running.side_effect = [[self.process], [self.process], found]
                api = StubAPI()
                answer = self.session(api).read()
                self.assertEqual(api.account_reads, 2)
                self.assertEqual(answer['health'], 'offline')
                self.assertNotIn('login', answer)
                self.assertNotIn('profit', answer)

    def test_liveness_is_checked_after_snapshot_even_if_enumeration_looks_unchanged(self):
        self.verify.side_effect = [True, True, False]
        api = StubAPI()
        answer = self.session(api).read()
        self.assertEqual(api.account_reads, 2)
        self.assertEqual(answer['health'], 'offline')
        self.assertNotIn('profit', answer)

    def test_existing_normal_or_portable_install_reads_without_touching_trade_permissions(self):
        data = self.path.parent / 'AppData' / 'Terminal' / 'broker-data'
        data.mkdir(parents=True)
        for folder in (data, self.path.parent):
            for flag in (True, False, None):
                with self.subTest(folder=folder, flag=flag):
                    api = StubAPI()
                    api.extra = {'trade_allowed': flag}
                    api.data_directory = str(folder)
                    answer = self.session(api).read()
                    self.assertEqual((answer['health'], answer['profit']), ('ok', '-5120.01'))
                    self.assertEqual(api.initializes, [(self.bind.path, {'timeout': 8000})])
                    self.assertIs(api.extra['trade_allowed'], flag)

    def test_two_existing_data_directories_cannot_be_mixed(self):
        other = self.path.parent / 'other-data'
        other.mkdir()
        api = StubAPI()
        api.terminal_change = {'data_path': str(other)}
        answer = self.session(api).read()
        self.assertEqual(answer['health'], 'mismatch')
        self.assertNotIn('profit', answer)

    def test_discovery_errors_do_not_leak_os_diagnostics(self):
        self.running.side_effect = OSError('sensitive diagnostic sentinel')
        api = StubAPI()
        answer = self.session(api).read()
        self.assertNotIn('sentinel', str(answer))
        self.assertFalse(api.initializes)
        self.assertEqual(answer['health'], 'offline')


class FileAPI:
    """Loaded inside each actual Windows child process, with its own state file."""

    def initialize(self, path, *, timeout):
        assert timeout > 0
        self.folder = Path(path).parent
        with (self.folder / "workers").open("a", encoding="utf-8") as stream:
            stream.write(f"{os.getpid()}\n")
        return True

    def state(self):
        return json.loads((self.folder / "state.json").read_text(encoding="utf-8"))

    def terminal_info(self):
        state = self.state()
        if state.get("crash"):
            os._exit(17)
        if state.get("hang"):
            time.sleep(60)
        return SimpleNamespace(path=str(self.folder), data_path=str(self.folder / 'runtime-data'), connected=state["connected"])

    def account_info(self):
        state = self.state()
        return SimpleNamespace(login=state["login"], server=state["server"], currency=state["currency"], profit=state["profit"],
                               trade_allowed=True, margin=state.get("margin"), margin_level=state.get("margin_level"))

    def shutdown(self):
        pass


class FileInventory:
    def __init__(self, root):
        self.root = root

    def running(self):
        result = []
        for cfg in self.root.glob('*/state.json'):
            state = json.loads(cfg.read_text(encoding='utf-8'))
            if state.get('running', True):
                result.append({'path': str(cfg.parent / 'terminal64.exe'), 'pid': state['pid'], 'started': state['started']})
        return result

    def verify(self, path, pid, started):
        return any(Path(row['path']) == Path(path) and (row['pid'], row['started']) == (pid, started)
                   for row in self.running())


class ProcessTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.events = []

    def hub(self, **kwargs):
        fake = FileInventory(self.folder)
        hub = CollectorHub(interval=0.08, retry=0.2, timeout=2.5, _factory=FileAPI,
                           _running=fake.running, _is_running=fake.verify, **kwargs)
        self.addCleanup(self.stop_hub, hub)
        return hub

    def stop_hub(self, hub):
        hub.close()
        self.assertTrue(hub.wait_closed(6))

    def terminal(self, name, login, profit, currency="USD"):
        folder = self.folder / name
        folder.mkdir()
        (folder / 'runtime-data').mkdir()
        path = folder / "terminal64.exe"
        path.touch()
        self.change(path, login=login, server="VT-test", currency=currency, profit=profit, connected=True,
                    pid=login + 1000, started=1000)
        return path

    def change(self, path, **changes):
        config = path.parent / "state.json"
        values = json.loads(config.read_text(encoding="utf-8")) if config.exists() else {}
        values.update(changes)
        staged = config.with_suffix(".tmp")
        staged.write_text(json.dumps(values), encoding="utf-8")
        for attempt in range(20):
            try:
                staged.replace(config)
                return
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.01)

    def take(self, hub, key, health="ok", timeout=10, **expected):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.events.extend(hub.poll())
            for index, event in enumerate(self.events):
                if event["id"] == key and event["health"] == health and all(event.get(k) == v for k, v in expected.items()):
                    return self.events.pop(index)
            time.sleep(0.02)
        self.fail(f"没有收到 {key}/{health}/{expected}；相邻事件：{self.events[-5:]}")

    def test_two_processes_isolate_accounts_hang_and_crash(self):
        first = self.terminal("A", 111, -5120, currency="USC")
        second = self.terminal("B", 222, -10)
        self.change(first, margin=500, margin_level=9778.16)
        self.change(second, margin=10, margin_level=321.00)
        hub = self.hub()
        hub.watch("A", first, "111", "VT-test")
        hub.watch("B", second, "222", "VT-test")
        self.take(hub, "A", login="111", currency="USC", profit="-5120", margin_level="9778.16")
        self.take(hub, "B", login="222", currency="USD", profit="-10", margin_level="321.0")
        pids = [(path.parent / "workers").read_text(encoding="utf-8").splitlines() for path in (first, second)]
        self.assertNotEqual(pids[0], pids[1])
        self.assertNotIn(str(os.getpid()), pids[0] + pids[1])
        self.change(first, hang=True)
        self.change(second, profit=-12.25)
        self.take(hub, "B", profit="-12.25")
        failure = self.take(hub, "A", "offline")
        self.assertIn("无响应", failure["detail"])
        self.assertNotIn("profit", failure)
        self.change(first, hang=False, profit=-3000)
        self.take(hub, "A", profit="-3000")
        self.change(first, crash=True)
        self.take(hub, "A", "offline")
        self.change(second, profit=-7)
        self.take(hub, "B", profit="-7")

    def test_wrong_identity_after_reconnect_halts_until_explicit_fresh_probe(self):
        path = self.terminal("A", 111, -12)
        hub = self.hub()
        hub.watch("A", path, "111", "VT-test")
        self.take(hub, "A")
        self.change(path, connected=False)
        self.take(hub, "A", "offline")
        self.change(path, connected=True, server="Other-Server", profit=-9999)
        self.assertNotIn("profit", self.take(hub, "A", "mismatch"))
        self.change(path, server="VT-test", profit=-18)
        self.events.clear()
        time.sleep(0.5)
        self.assertFalse(hub.poll(), "身份发生变化后不得自动重连或自行恢复。")
        self.change(path, connected=False)
        hub.probe("failed-check", path, "111", "VT-test")
        self.take(hub, "failed-check", "offline", probe=True)
        self.assertFalse(any(event['id'] == 'A' for event in self.events + hub.poll()),
                         '手动连接测试不能用新读数或故障覆盖原监控状态。')
        self.change(path, connected=True)
        hub.probe("manual", path, "111", "VT-test")
        self.take(hub, "manual", probe=True, profit="-18")
        self.change(path, profit=-19)
        self.take(hub, "A", probe=False, profit="-19")

    def test_bound_path_unique_and_probe_reads_fresh_using_same_process(self):
        path = self.terminal("A", 111, -12)
        hub = self.hub()
        hub.watch("A", path, "111", "VT-test")
        self.take(hub, "A")
        hub.watch("Alias", path, "111", "VT-test")
        self.take(hub, "Alias", "mismatch")
        hub.probe("wrong-probe", path, "222", "VT-test")
        self.take(hub, "wrong-probe", "mismatch", probe=True)
        hub.probe('unbound-probe', path)
        self.take(hub, 'unbound-probe', 'mismatch', probe=True)
        self.change(path, profit=-23.5)
        hub.probe("request", path, "111", "VT-test")
        self.take(hub, "request", probe=True, profit="-23.5")
        self.assertEqual(len((path.parent / "workers").read_text(encoding="utf-8").splitlines()), 1)

    def test_restart_stays_halted_until_user_rechecks(self):
        path = self.terminal("A", 111, 19)
        hub = self.hub()
        hub.watch("A", path, "111", "VT-test", halted=True)
        time.sleep(0.3)
        self.assertFalse((path.parent / "workers").exists())
        hub.probe("manual", path, "111", "VT-test")
        self.take(hub, "manual", profit="19", probe=True)
        self.change(path, profit=21)
        self.take(hub, "A", profit="21", probe=False)

    def test_first_probe_returns_candidate_and_is_one_shot(self):
        path = self.terminal("new", 333, -123.45, currency="EUR")
        hub = self.hub()
        hub.probe("new", path)
        self.take(hub, "new", login='333', server="VT-test", currency="EUR", profit="-123.45", probe=True,
                  pid=1333, started=1000)
        self.change(path, profit=0)
        time.sleep(0.3)
        self.assertFalse(hub.poll())

    def test_invalid_path_fails_without_starting_worker(self):
        hub = self.hub()
        hub.probe("invalid", "")
        self.take(hub, "invalid", "offline", probe=True)

    def test_stopped_or_replaced_process_does_not_initialize_until_running_and_cannot_cross_accounts(self):
        path = self.terminal('A', 111, -12)
        other = self.terminal('B', 222, -10)
        self.change(path, running=False)
        hub = self.hub()
        hub.watch('A', path, '111', 'VT-test')
        hub.watch('B', other, '222', 'VT-test')
        self.take(hub, 'B', profit='-10')
        self.take(hub, 'A', 'offline')
        self.assertFalse((path.parent / 'workers').exists())
        self.change(path, running=True, started=2000)
        self.take(hub, 'A', started=2000, profit='-12')
        self.change(path, started=3000, login=333, profit=-9999)
        self.take(hub, 'A', 'offline')
        self.assertNotIn('profit', self.take(hub, 'A', 'mismatch'))
        self.change(other, profit=-15)
        self.take(hub, 'B', profit='-15')
        self.assertFalse(any(event.get('profit') == '-9999' for event in self.events))


if __name__ == "__main__":
    unittest.main()
