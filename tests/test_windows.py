import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from monitor import windows


class AutostartTests(unittest.TestCase):
    def test_quoted_absolute_pythonw_and_run_py_in_source_mode(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "My 项目"
            root.mkdir()
            pythonw, script = root / "pythonw.exe", root / "run.py"
            pythonw.touch()
            script.touch()
            self.assertEqual(windows._entry_command(root / "python.exe", script, frozen=False), f'"{pythonw}" "{script}"')

    def test_frozen_command_uses_only_current_exe(self):
        with tempfile.TemporaryDirectory() as folder:
            binary = Path(folder) / "My Monitor.exe"
            binary.touch()
            self.assertEqual(windows._entry_command(binary, None, frozen=True), f'"{binary}"')

    def test_missing_files_are_reported(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(windows.AutostartError):
                windows._entry_command(Path(folder) / "missing.exe", None, frozen=True)

    def test_enable_only_sets_this_users_one_string_then_disable_only_deletes_value(self):
        registry, command = MagicMock(), '"C:\\My App\\monitor.exe"'
        with patch.object(windows, "winreg", registry), patch.object(windows, "_command", return_value=command):
            windows.set_autostart(True)
            registry.CreateKeyEx.assert_called_once_with(registry.HKEY_CURRENT_USER, windows._RUN, 0, registry.KEY_SET_VALUE)
            registry.SetValueEx.assert_called_once_with(registry.CreateKeyEx.return_value.__enter__.return_value, windows._NAME, 0, registry.REG_SZ, command)
            windows.set_autostart(False)
            registry.OpenKey.assert_called_once_with(registry.HKEY_CURRENT_USER, windows._RUN, 0, registry.KEY_SET_VALUE)
            registry.DeleteValue.assert_called_once_with(registry.OpenKey.return_value.__enter__.return_value, windows._NAME)
            registry.DeleteKey.assert_not_called()

    def test_checks_current_program_not_a_stale_command(self):
        registry, command = MagicMock(), '"absolute.exe"'
        with patch.object(windows, "winreg", registry), patch.object(windows, "_command", return_value=command):
            registry.QueryValueEx.return_value = (command, registry.REG_SZ)
            self.assertTrue(windows.autostart_enabled())
            registry.QueryValueEx.return_value = ('"old.exe"', registry.REG_SZ)
            self.assertFalse(windows.autostart_enabled())
            registry.QueryValueEx.side_effect = FileNotFoundError
            self.assertFalse(windows.autostart_enabled())

    def test_failed_registry_operations_raise_useful_errors_without_writing_anything_else(self):
        registry = MagicMock()
        with patch.object(windows, "winreg", registry), patch.object(windows, "_command", return_value='"app.exe"'):
            registry.OpenKey.side_effect = PermissionError
            with self.assertRaisesRegex(windows.AutostartError, "读取"):
                windows.autostart_enabled()
            with self.assertRaisesRegex(windows.AutostartError, "移除"):
                windows.set_autostart(False)
            registry.SetValueEx.side_effect = PermissionError
            with self.assertRaisesRegex(windows.AutostartError, "写入"):
                windows.set_autostart(True)

    def test_disabling_when_missing_is_idempotent(self):
        registry = MagicMock()
        with patch.object(windows, "winreg", registry):
            registry.OpenKey.side_effect = FileNotFoundError
            windows.set_autostart(False)
            registry.CreateKeyEx.assert_not_called()
            registry.SetValueEx.assert_not_called()
