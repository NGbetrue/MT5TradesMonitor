"""每个本机已运行的 MT5 独占一个只读采集子进程；不登录、不交易。"""

from __future__ import annotations

import multiprocessing as mp
import os
import queue
import re
import threading
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from multiprocessing.connection import Connection, wait
from pathlib import Path
from typing import Callable

from .schedule import MonitorSchedule


class _Failure(Exception):
    def __init__(self, detail: str, health: str = "offline"):
        super().__init__(detail)
        self.health = health


def _result(health: str, detail: str, **values) -> dict:
    return {"health": health, "detail": detail, "at": time.time(), **values}


def _mismatch(detail: str) -> _Failure:
    return _Failure(f"{detail}；已停止采集。请核对本机对应的 MT5 后点「测试连接」。", "mismatch")


def _path_key(value: str) -> str:
    return os.path.normcase(os.path.realpath(value))


def _server(value) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 256 and value == value.strip() and value.isprintable()


def _local_path(value) -> bool:
    return (isinstance(value, str) and bool(value) and value.isprintable() and os.path.isabs(value)
            and (os.name != 'nt' or re.fullmatch(r'[A-Za-z]:', Path(value).drive) is not None))


def _running_terminals():
    from .discovery import running_terminals

    return running_terminals()


def _is_running(path, pid, started):
    from .discovery import is_running

    return is_running(path, pid, started)


@dataclass(frozen=True)
class _Binding:
    path: str
    login: str | None
    server: str | None

    @classmethod
    def create(cls, path, login, server, *, probe=False):
        path = os.fspath(path)
        if not _local_path(path):
            raise _Failure("未能确认当前 Windows 会话中正在运行的 MT5。")
        if Path(path).name.lower() != "terminal64.exe":
            raise _Failure("未能确认本机运行的程序是 MT5 终端。")
        if login is not None:
            login = str(login)
        if not (probe and login is None and server is None):
            if login is None or not re.fullmatch(r"[1-9][0-9]{0,19}", login) or not _server(server):
                raise _Failure("重新核对已绑定终端时须提供原账号和原服务器。")
        path = _path_key(path)
        if not _local_path(path) or Path(path).name.lower() != 'terminal64.exe':
            raise _Failure("无法确认此路径是本机的 terminal64.exe。")
        return cls(path, login, server)


def _mt5_module():
    import MetaTrader5

    return MetaTrader5


def _code(api) -> str:
    try:
        number = int(api.last_error()[0])
    except (ValueError, TypeError, IndexError, AttributeError):
        return ""
    return f"（MT5 错误码 {number}）"


def _number(value):
    try:
        amount = Decimal(str(value))
        return str(amount) if amount.is_finite() else None
    except (TypeError, ValueError, InvalidOperation):
        return None


class _Session:
    def __init__(self, binding: _Binding, factory: Callable, running=_running_terminals, verify=_is_running):
        self.binding = binding
        self.factory = factory
        self.api = None
        self.initialized = False
        self.running, self.verify = running, verify
        self.token = None
        self.data_directory = None

    def _process(self):
        try:
            candidates = [row for row in self.running() if _local_path(row.get('path'))
                          and _path_key(row['path']) == self.binding.path]
        except (OSError, TypeError, AttributeError, ValueError):
            raise _Failure('无法核对当前 Windows 用户会话的 MT5 进程；未使用这次读取。') from None
        if not candidates:
            raise _Failure('当前 Windows 用户会话中未发现此 MT5 正在运行；请先打开并登录终端。')
        if len(candidates) != 1:
            raise _Failure('同一终端路径有多个运行实例，无法区分；未连接或使用这次读取。')
        token = candidates[0].get('pid'), candidates[0].get('started')
        if any(type(field) is not int or field <= 0 for field in token):
            raise _Failure('无法验证本机终端进程身份；未使用这次读取。')
        return token

    def _check_process(self, *, unique=False):
        if (unique and self._process() != self.token) or not self.verify(self.binding.path, *self.token):
            raise _Failure('MT5 进程已退出、重新启动或无法核实；已丢弃本次读数。')

    def _terminal(self) -> None:
        info = self.api.terminal_info()
        if info is None:
            raise _Failure("无法读取终端状态，请检查该 MT5 是否在运行。" + _code(self.api))
        installed = getattr(info, 'path', None)
        if not _local_path(installed) or _path_key(installed) != os.path.dirname(self.binding.path):
            raise _mismatch('实际连接的不是这个正在运行的 MT5')
        data = getattr(info, 'data_path', None)
        if not _local_path(data):
            raise _mismatch('终端未返回可验证的本机数据目录')
        data = _path_key(data)
        if not _local_path(data) or not os.path.isdir(data):
            raise _mismatch('终端未返回可验证的本机数据目录')
        if self.data_directory is not None and self.data_directory != data:
            raise _mismatch('读取期间 MT5 数据目录发生变化，已丢弃本次读数')
        self.data_directory = data
        if getattr(info, 'connected', None) is not True:
            raise _Failure('MT5 未连接到券商；请检查本机终端的登录与连接状态。')

    def _identity(self, account) -> tuple[str, str]:
        if account is None:
            raise _Failure("终端未返回账户信息；请检查是否已连接券商并登录。" + _code(self.api))
        login, server = str(account.login), account.server
        if not re.fullmatch(r'[1-9][0-9]{0,19}', login) or not _server(server):
            raise _Failure("账户尚未就绪，未取得有效账号和服务器。")
        if self.binding.login is not None and login != self.binding.login:
            raise _mismatch("实际账号与绑定账号不一致，已丢弃本次读数")
        if self.binding.server is not None and server != self.binding.server:
            raise _mismatch("实际服务器与绑定服务器不一致，已丢弃本次读数")
        return login, server

    def read(self) -> dict:
        try:
            if not self.initialized:
                if not os.path.isfile(self.binding.path):
                    raise _Failure("未找到所选的 terminal64.exe；只会尝试这个路径。")
                self.token = self._process()
                self.api = self.factory()
                self._check_process(unique=True)
                self.initialized = bool(self.api.initialize(self.binding.path, timeout=8000))
                if not self.initialized:
                    raise _Failure('无法读取本机正在运行的 MT5；请核对终端与连接状态。' + _code(self.api))
            self._check_process()
            self._terminal()
            identity = self._identity(self.api.account_info())
            account = self.api.account_info()
            login, server = self._identity(account)
            if identity != (login, server):
                raise _mismatch("读取过程中账户身份发生变化，已丢弃本次读数")
            self._terminal()
            profit = _number(getattr(account, "profit", None))
            margin = _number(getattr(account, "margin", None))
            level = _number(getattr(account, "margin_level", None))
            usable_margin = margin is not None and (Decimal(margin) == 0 or (Decimal(margin) > 0 and level is not None))
            if profit is None and not usable_margin:
                raise _Failure("终端未返回有效的浮动盈亏或保证金比，已保留最后有效读数。")
            currency = getattr(account, "currency", None)
            if not isinstance(currency, str) or not currency.strip() or len(currency) > 32 or not currency.isprintable():
                if usable_margin:
                    currency = "未知"
                else:
                    raise _Failure("终端未返回有效的账户币种，无法核对金额。")
            self._check_process(unique=True)
            return _result('ok', '已核对本机进程、终端、账号及服务器', login=login, server=server, currency=currency,
                           profit=profit, margin=margin, margin_level=level, pid=self.token[0], started=self.token[1])
        except _Failure as error:
            return _result(error.health, str(error))
        except (ModuleNotFoundError, ImportError):
            return _result("offline", "无法加载官方 MetaTrader5 组件；请使用完整 x64 安装包。")
        except (InvalidOperation, ValueError, TypeError, AttributeError):
            return _result("offline", "终端返回的数据不完整或格式无效；未使用本次读数。")
        except Exception:
            return _result("offline", "读取指定 MT5 时发生错误，请检查本机终端及其连接。")

    def close(self) -> None:
        if self.api is not None:
            try:
                self.api.shutdown()
            except Exception:
                pass


def _leave_if_parent_exits() -> None:
    parent = mp.parent_process()
    if parent is not None:
        wait([parent.sentinel])
        os._exit(0)


def _worker(pipe: Connection, binding: _Binding, factory: Callable, running, verify) -> None:
    threading.Thread(target=_leave_if_parent_exits, name="parent-lifetime", daemon=True).start()
    session = _Session(binding, factory, running, verify)
    try:
        while pipe.recv_bytes(16) == b"read":
            answer = session.read()
            pipe.send(answer)
            if answer["health"] != "ok":
                break
    except (OSError, EOFError):
        pass
    finally:
        pipe.close()
        session.close()


@dataclass
class _Slot:
    binding: _Binding
    account: str | None = None
    halted: bool = False
    next_read: float = 0.0
    pending_probes: list[str] = field(default_factory=list)
    active_probes: list[str] = field(default_factory=list)
    worker: mp.Process | None = None
    pipe: Connection | None = None
    deadline: float = 0.0


class _Supervisor:
    """Exclusively owns child processes and pipes on the hub's background thread."""

    def __init__(self, commands, answers, interval, retry, timeout, factory, running, verify):
        self.commands, self.answers = commands, answers
        self.interval, self.retry, self.timeout, self.factory = interval, retry, timeout, factory
        self.slots: dict[str, _Slot] = {}
        self.ctx = mp.get_context("spawn")
        self.running, self.verify = running, verify
        self.schedule, self.session = MonitorSchedule(), 'all_day'

    def _emit(self, key, probe, answer):
        self.answers.put({**answer, "id": key, "probe": probe})

    def _dispose(self, slot: _Slot):
        if slot.pipe is not None:
            slot.pipe.close()
            slot.pipe = None
        process, slot.worker = slot.worker, None
        if process is not None:
            try:
                if process.is_alive():
                    process.terminate()
                process.join(0.3)
                if process.is_alive():
                    process.kill()
                    process.join(0.3)
                if not process.is_alive():
                    process.close()
            except (OSError, ValueError):
                pass
        slot.deadline = 0

    def _drop(self, slot: _Slot):
        self._dispose(slot)
        for request in slot.pending_probes + slot.active_probes:
            self._emit(request, True, _result("offline", "连接测试已取消。"))
        self.slots.pop(slot.binding.path, None)

    def _remove_automatic(self, slot):
        slot.account = None
        slot.pending_probes = [item for item in slot.pending_probes if not item.startswith('local:')]
        slot.active_probes = [item for item in slot.active_probes if not item.startswith('local:')]
        if not slot.active_probes and not slot.pending_probes:
            self._drop(slot)

    def _window_open(self):
        return self.session is not None and self.schedule.session_at() == self.session

    def _set_window(self, schedule, session):
        self.schedule, self.session = schedule, session
        for slot in list(self.slots.values()):
            self._remove_automatic(slot)

    def _configure(self, kind, key, path, login, server, halted):
        probe = kind == "probe"
        if (not probe or key.startswith('local:')) and not self._window_open():
            return
        try:
            binding = _Binding.create(path, login, server, probe=probe)
        except (_Failure, ValueError, OSError, TypeError) as error:
            detail = str(error) if isinstance(error, _Failure) else "请选择有效的本机终端路径。"
            self._emit(key, probe, _result("offline", detail))
            return
        slot = self.slots.get(binding.path)
        if not probe and any(other.account == key and other is not slot for other in self.slots.values()):
            self._emit(key, False, _result("mismatch", "该账户已绑定另一目录，未更换终端。"))
            return
        if slot is not None:
            current = slot.binding
            if (current.login, current.server) != (binding.login, binding.server):
                self._emit(key, probe, _result('mismatch', '此终端已在读取或监控，只能按原账号和原服务器核对；未更换绑定。'))
                return
            if not probe and slot.account not in (None, key):
                self._emit(key, False, _result("mismatch", "此终端目录已在监控，不能重复绑定。"))
                return
        else:
            slot = _Slot(binding)
            self.slots[binding.path] = slot
        if probe:
            slot.pending_probes.append(key)
        elif slot.account is None:
            slot.account, slot.halted = key, halted

    def _finish(self, slot, answer):
        healthy = answer["health"] == "ok"
        for_probe = bool(slot.active_probes)
        if not healthy:
            self._dispose(slot)
        else:
            slot.deadline = 0
        if slot.account is not None and not for_probe:
            self._emit(slot.account, False, answer)
        for request in slot.active_probes:
            self._emit(request, True, answer)
        if answer["health"] == "mismatch" and not for_probe:
            slot.halted = True
        elif healthy and for_probe:
            slot.halted = False
        slot.active_probes = []
        if not for_probe:
            slot.next_read = time.monotonic() + (self.interval if healthy else self.retry)
        if slot.account is None and not slot.pending_probes:
            self._drop(slot)

    def _read(self, slot, now):
        slot.active_probes, slot.pending_probes = slot.pending_probes, []
        if slot.worker is None:
            parent, child = self.ctx.Pipe()
            slot.pipe = parent
            process = self.ctx.Process(target=_worker, args=(child, slot.binding, self.factory, self.running, self.verify),
                                       name='MT5-readonly', daemon=True)
            try:
                process.start()
                slot.worker = process
            finally:
                child.close()
        slot.pipe.send_bytes(b"read")
        slot.deadline = now + self.timeout

    def _tick(self, slot):
        now = time.monotonic()
        try:
            if not self._window_open():
                self._remove_automatic(slot)
                if slot.binding.path not in self.slots:
                    return
            if slot.deadline:
                if now >= slot.deadline:
                    self._finish(slot, _result("offline", "采集进程无响应，已中断本次读取，将重新连接。"))
                elif slot.pipe.poll():
                    self._finish(slot, slot.pipe.recv())
                elif not slot.worker.is_alive():
                    self._finish(slot, _result("offline", "采集进程已退出，将重新连接指定的 MT5。"))
            elif slot.worker is not None and not slot.worker.is_alive():
                self._finish(slot, _result("offline", "采集进程已退出，将重新连接指定的 MT5。"))
            elif slot.pending_probes or (slot.account is not None and not slot.halted and now >= slot.next_read):
                self._read(slot, now)
        except (OSError, EOFError, RuntimeError, ValueError):
            self._finish(slot, _result("offline", "采集进程通信中断，将重新连接指定的 MT5。"))

    def run(self):
        try:
            while True:
                try:
                    command = self.commands.get(timeout=0.05)
                except queue.Empty:
                    command = None
                if command:
                    kind = command[0]
                    if kind == "close":
                        return
                    if kind == 'window':
                        self._set_window(*command[1:])
                    elif kind == "stop":
                        for slot in list(self.slots.values()):
                            if slot.account == command[1]:
                                self._drop(slot)
                    else:
                        self._configure(*command)
                for slot in list(self.slots.values()):
                    self._tick(slot)
        finally:
            for slot in list(self.slots.values()):
                self._dispose(slot)


class CollectorHub:
    """Call from one UI thread. Keep polling even when the window is in the tray."""

    def __init__(self, *, interval=5.0, retry=5.0, timeout=15.0, _factory=_mt5_module,
                 _running=_running_terminals, _is_running=_is_running):
        self._commands, self._answers = queue.Queue(), queue.SimpleQueue()
        self._closed = False
        supervisor = _Supervisor(self._commands, self._answers, interval, retry, timeout, _factory, _running, _is_running)
        self._thread = threading.Thread(target=supervisor.run, name="MT5-supervisor", daemon=True)
        self._thread.start()

    def watch(self, id, path, login, server, *, halted=False):
        if not self._closed:
            self._commands.put(("watch", id, path, login, server, halted))

    def probe(self, request_id, path, login=None, server=None):
        if not self._closed:
            self._commands.put(("probe", request_id, path, login, server, False))

    def set_automatic_window(self, schedule, session):
        """Retire the previous generation, leaving explicitly requested connection tests intact."""
        if not self._closed:
            self._commands.put(('window', schedule, session))

    def stop(self, id):
        if not self._closed:
            self._commands.put(("stop", id))

    def poll(self) -> list[dict]:
        results = []
        while True:
            try:
                results.append(self._answers.get_nowait())
            except queue.Empty:
                return results

    def close(self):
        if not self._closed:
            self._closed = True
            self._commands.put(("close",))

    def wait_closed(self, timeout=3.0) -> bool:
        """Optionally call after the GUI event loop has ended, not from a slot."""
        self._thread.join(timeout)
        return not self._thread.is_alive()
