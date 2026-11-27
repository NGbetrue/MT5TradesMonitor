"""仅在用户选择时写当前 Windows 用户的登录启动项。"""

import sys
from pathlib import Path

try:
    import winreg
except ImportError:
    winreg = None


_RUN = r"Software\Microsoft\Windows\CurrentVersion\Run"
_NAME = "MT5TradesMonitor"


class AutostartError(OSError):
    pass


def _entry_command(executable, entry_script, *, frozen):
    binary = Path(executable).absolute()
    paths = (binary,) if frozen else (binary.with_name("pythonw.exe"), Path(entry_script).absolute())
    if not all(path.is_file() for path in paths):
        raise AutostartError("找不到当前程序文件，无法设置登录启动；请将软件放在固定目录。")
    command = " ".join(f'"{path}"' for path in paths)
    if len(command.encode("utf-16-le")) // 2 > 260:
        raise AutostartError("登录启动命令超过 Windows 长度限制，请缩短软件所在路径。")
    return command


def _command():
    return _entry_command(sys.executable, Path(__file__).resolve().parent.parent / "run.py", frozen=getattr(sys, "frozen", False))


def _registry():
    if winreg is None:
        raise AutostartError("登录后自动启动仅支持 Windows。")
    return winreg


def autostart_enabled() -> bool:
    registry = _registry()
    try:
        with registry.OpenKey(registry.HKEY_CURRENT_USER, _RUN, 0, registry.KEY_QUERY_VALUE) as key:
            value, kind = registry.QueryValueEx(key, _NAME)
    except FileNotFoundError:
        return False
    except OSError as error:
        raise AutostartError("无法读取当前用户的登录启动项，请检查权限或系统策略。") from error
    return kind == registry.REG_SZ and value == _command()


def set_autostart(enabled) -> None:
    registry = _registry()
    if enabled:
        command = _command()
        try:
            with registry.CreateKeyEx(registry.HKEY_CURRENT_USER, _RUN, 0, registry.KEY_SET_VALUE) as key:
                registry.SetValueEx(key, _NAME, 0, registry.REG_SZ, command)
        except OSError as error:
            raise AutostartError("无法写入当前用户的登录启动项，请检查权限或系统策略。") from error
    else:
        try:
            with registry.OpenKey(registry.HKEY_CURRENT_USER, _RUN, 0, registry.KEY_SET_VALUE) as key:
                registry.DeleteValue(key, _NAME)
        except FileNotFoundError:
            pass
        except OSError as error:
            raise AutostartError("无法移除当前用户的登录启动项，请检查权限或系统策略。") from error
