import ctypes
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from monitor import discovery


class DiscoveryPolicyTests(unittest.TestCase):
    def test_ignores_other_sessions_and_owners_before_querying_processes(self):
        native = object.__new__(discovery._Windows)
        session, owner = 7, b'current'
        entries = [SimpleNamespace(session=session, pid=5, name='TERMINAL64.EXE', sid=1),
                   SimpleNamespace(session=session, pid=6, name='terminal64.exe', sid=2),
                   SimpleNamespace(session=8, pid=7, name='terminal64.exe', sid=3),
                   SimpleNamespace(session=session, pid=8, name='terminal.exe', sid=4),
                   SimpleNamespace(session=session, pid=9, name=None, sid=5)]

        @contextmanager
        def tree():
            yield entries

        native.entries = tree
        native._sid_bytes = MagicMock(side_effect={1: owner, 2: b'different'}.__getitem__)
        self.assertEqual(native.candidates((session, owner)), [5])
        self.assertEqual([call.args[0] for call in native._sid_bytes.call_args_list], [1, 2])

    def test_enumeration_preserves_two_processes_even_if_path_is_identical(self):
        native = MagicMock()
        path = r'C:\Reader\terminal64.exe'
        native.candidates.return_value = [91, 3, 77]
        native.inspect.side_effect = [{'path': path, 'pid': 91, 'started': 145}, None,
                                      {'path': path, 'pid': 77, 'started': 146}]
        with patch.object(discovery, '_native', return_value=native):
            self.assertEqual(discovery.running_terminals(), [{'path': path, 'pid': 77, 'started': 146},
                                                            {'path': path, 'pid': 91, 'started': 145}])

    def test_process_disappearing_during_snapshot_does_not_drop_next(self):
        native = MagicMock()
        safe = {'path': r'C:\Broker\terminal64.exe', 'pid': 12, 'started': 1234567890}
        native.candidates.return_value = [10, 11, 12]
        native.inspect.side_effect = [ProcessLookupError('private'), FileNotFoundError('private'), safe]
        with patch.object(discovery, '_native', return_value=native):
            self.assertEqual(discovery.running_terminals(), [safe])

    def test_unverifiable_inventory_reports_permissions_and_recheck_fails_closed(self):
        native = MagicMock()
        native.viewer.side_effect = PermissionError('private diagnostic')
        with patch.object(discovery, '_native', return_value=native):
            with self.assertRaisesRegex(discovery.DiscoveryError, '同一.*会话') as caught:
                discovery.running_terminals()
            self.assertNotIn('private', str(caught.exception))
            self.assertFalse(discovery.is_running(r'C:\Local\terminal64.exe', 576, 1234))
        native.candidates.assert_not_called()
        native.inspect.assert_not_called()

    def test_current_session_zero_rejected(self):
        native = object.__new__(discovery._Windows)
        native.current_process, native.scope = MagicMock(), MagicMock(return_value=(0, b'sid'))
        with self.assertRaisesRegex(discovery.DiscoveryError, '服务会话'):
            native.viewer()

    def test_recheck_does_not_accept_network_paths_devices_or_invalid_process_tokens(self):
        paths = (r'\\remote\share\terminal64.exe', r'\\?\C:\unsafe\terminal64.exe', r'X:relative\terminal64.exe',
                 r'\dir\terminal64.exe', r'C:\base\..\else\terminal64.exe', 'C:\\private\0\\terminal64.exe',
                 r'C:\test:ads\terminal64.exe', r'C:\nul\terminal64.exe', r'C:\Terminal\metaeditor64.exe')
        with patch.object(discovery, '_native') as native:
            for path in paths:
                with self.subTest(path=path):
                    self.assertFalse(discovery.is_running(path, 123, 456))
            path = r'C:\Terminal\terminal64.exe'
            for pid, started in ((True, 25), (0, 25), (12, 0), (12, False), ('12', 25), (2**32, 25), (12, 2**64)):
                with self.subTest(pid=pid, started=started):
                    self.assertFalse(discovery.is_running(path, pid, started))
        native.assert_not_called()


@unittest.skipUnless(os.name == 'nt', 'Windows 原生进程与会话检查')
class Win32DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.native = discovery._Windows()
        system = Path(os.environ['SystemRoot']) / 'System32'
        self.sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(self.sandbox.cleanup)
        self.tool = Path(self.sandbox.name) / 'terminal64.exe'
        shutil.copyfile(system / 'sort.exe', self.tool)
        self.child = subprocess.Popen([str(self.tool)], cwd=self.tool.parent, shell=False,
                                      stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      creationflags=subprocess.CREATE_NO_WINDOW)
        self.addCleanup(self.end_child)

    def end_child(self):
        self.child.stdin.close()
        try:
            self.child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.child.kill()
            self.child.wait(timeout=5)

    def scoped_entries(self):
        original_entries = self.native.entries

        @contextmanager
        def only_this_child():
            with original_entries() as entries:
                yield (row for row in entries if row.pid == self.child.pid)

        return patch.object(self.native, 'entries', only_this_child)

    def test_real_wts_snapshot_filter_and_handle_owner_session_image_and_creation_time(self):
        with self.scoped_entries(), patch.object(discovery, '_native', return_value=self.native), \
                patch.object(self.native, 'mt5_version', return_value=True) as fixture_version:
            snapshot = discovery.running_terminals()
            self.assertEqual(len(snapshot), 1)
            item = snapshot[0]
            self.assertEqual(item['pid'], self.child.pid)
            self.assertEqual(Path(item['path']), self.tool)
            self.assertGreater(item['started'], 10**17)
            self.assertEqual(fixture_version.call_count, 1)
            self.assertTrue(discovery.is_running(item['path'], item['pid'], item['started']))
            self.assertFalse(discovery.is_running(item['path'], item['pid'], item['started'] + 1))
            wrong_path = self.tool.parent / 'different' / 'terminal64.exe'
            self.assertFalse(discovery.is_running(wrong_path, item['pid'], item['started']))
            scope = self.native.viewer()
            self.assertIsNone(self.native.inspect(item['pid'], (scope[0] + 1, scope[1])))
            self.assertIsNone(self.native.inspect(item['pid'], (scope[0], b'another owner')))
            self.child.stdin.close()
            self.child.wait(timeout=5)
            self.assertFalse(discovery.is_running(item['path'], item['pid'], item['started']))

    def test_renamed_real_windows_executable_rejected_without_fabricating_mt5_identity(self):
        with self.scoped_entries(), patch.object(discovery, '_native', return_value=self.native):
            viewer = self.native.viewer()
            self.assertEqual(self.native.candidates(viewer), [self.child.pid])
            self.assertFalse(self.native.mt5_version(str(self.tool)))
            self.assertEqual(discovery.running_terminals(), [])
            self.assertIsNone(self.native.inspect(self.child.pid, viewer))

    def test_candidate_path_refuses_directory_junction(self):
        import _winapi

        directory = Path(self.sandbox.name) / 'local'
        directory.mkdir()
        (directory / 'terminal64.exe').write_bytes(b'fixture')
        alias = Path(self.sandbox.name) / 'junction'
        _winapi.CreateJunction(str(directory), str(alias))
        try:
            self.assertFalse(self.native._regular_local_image(str(alias / 'terminal64.exe')))
        finally:
            alias.rmdir()
