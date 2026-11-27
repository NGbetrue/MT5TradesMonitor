"""在采集后台协调本机进程清单、只读探测和持久账户；不启动或登录终端。"""

from collections import defaultdict
from dataclasses import dataclass
import os
import time
from uuid import uuid4


def _path_key(path):
    return os.path.normcase(os.path.realpath(path))


@dataclass(frozen=True)
class Terminal:
    path: str
    pid: int
    started: int

    def matches(self, event):
        return (self.pid, self.started) == (event.get('pid'), event.get('started'))


@dataclass(frozen=True)
class Subscription:
    stream: str
    key: str
    process: Terminal
    login: str
    server: str


class LocalMonitor:
    def __init__(self, hub, check_running, record_sample):
        self.hub = hub
        self.check_running = check_running
        self.sample = record_sample
        self.candidates = {}
        self.live_paths = set()
        self.watches = {}
        self.streams = {}
        self.pending = {}
        self.issues = {}
        self.ambiguous = self.ignored = self.count = 0
        self.access_failed = False
        self.status = '正在识别本机当前 Windows 会话中的 MT5…'

    def reset_window(self, schedule, session):
        self.hub.set_automatic_window(schedule, session)
        self.candidates.clear()
        self.live_paths.clear()
        self.watches.clear()
        self.streams.clear()
        self.pending.clear()
        self.issues.clear()
        self.ambiguous = self.ignored = self.count = 0
        self.access_failed = False
        self.status = ('正在重新识别本机 MT5，等待本监控时段的新读数…' if session is not None else
                       '时段外，自动监控已暂停；保留上次有效读数，手动测试仍可用。')

    def stop_watch(self, account_id):
        watch = self.watches.pop(account_id, None)
        if watch is not None:
            self.streams.pop(watch.stream, None)
            self.hub.stop(watch.stream)
            self._describe()

    def _describe(self):
        if self.access_failed:
            self.status = '无法读取本机 MT5 进程清单，请检查 Windows 会话及访问权限；将自动重试。'
            return
        if not self.count:
            self.status = '未发现本机 MT5。请在同一 Windows 用户和会话中打开 MT5 并登录；无需填写账户密码。'
            return
        parts = [f'本机发现 {self.count} 个运行中的 MT5，已识别 {len(self.watches)} 个账户。']
        if self.ambiguous:
            parts.append('同一路径有多个实例，无法区分，暂不采集该路径。')
        if self.ignored:
            parts.append('已停止的终端不会自动加入。')
        if self.issues:
            parts.extend(dict.fromkeys(self.issues.values()))
        elif self.pending:
            parts.append('正在读取已登录账户…')
        self.status = ' '.join(parts)

    def scan(self, store, snapshot):
        groups = defaultdict(list)
        self.access_failed = snapshot is None
        for item in snapshot or ():
            path, pid, started = item['path'], item['pid'], item['started']
            if isinstance(path, str) and os.path.isabs(path) and all(type(value) is int and value > 0 for value in (pid, started)):
                groups[_path_key(path)].append(Terminal(path, pid, started))
        self.count = sum(map(len, groups.values()))
        self.live_paths = set(groups)
        self.ambiguous = sum(len(items) > 1 for items in groups.values())
        self.candidates = {key: items[0] for key, items in groups.items() if len(items) == 1}
        ignored = store.ignored_paths()
        self.ignored = len(ignored & self.live_paths)
        self.issues = {key: value for key, value in self.issues.items() if key in self.candidates and key not in ignored}
        self.pending = {key: request for key, request in self.pending.items()
                        if self.candidates.get(request[0]) == request[1] and request[0] not in ignored and request[2] > time.monotonic()}
        now_reading = {request[0] for request in self.pending.values()}
        rows = {row['id']: row for row in store.accounts() if row['attached']}
        for account_id, watch in list(self.watches.items()):
            if account_id not in rows or watch.key in ignored or self.candidates.get(watch.key) != watch.process:
                self.stop_watch(account_id)
        for row in rows.values():
            key = _path_key(row['path'])
            if key in self.candidates or row['health'] in ('offline', 'mismatch'):
                continue
            reason = ('不能核对本机 MT5 的进程或访问权限。' if self.access_failed else
                      '同一终端路径有多个运行实例，无法安全区分。' if key in groups else
                      '本机当前 Windows 会话中，该 MT5 已关闭或未运行。')
            store.failure(row['id'], 'offline', reason)
        watched_paths = {watch.key for watch in self.watches.values()}
        for key, process in self.candidates.items():
            if key in watched_paths or key in now_reading or key in ignored:
                continue
            request_id = 'local:' + uuid4().hex
            self.pending[request_id] = (key, process, time.monotonic() + 40)
            self.hub.probe(request_id, process.path, None, None)
        self._describe()

    def accept_probe(self, store, event):
        request = self.pending.get(event['id'])
        if request is None:
            return
        key, process, _ = request
        if self.candidates.get(key) == process and key not in store.ignored_paths():
            if event['health'] != 'ok':
                self.issues[key] = '有终端尚未取得有效读数，请检查 MT5 登录、连接和访问权限；将自动重试。'
            elif process.matches(event) and self.check_running(process.path, process.pid, process.started):
                try:
                    account_id = store.adopt_local(process.path, event['login'], event['server'], self.live_paths,
                                                   observed_at=event['at'])
                except ValueError:
                    self.issues[key] = '有终端未返回有效的账户身份；未绑定。'
                else:
                    if account_id is None:
                        self.issues[key] = '重复账户或已停止监控的账户不会重复加入。'
                    else:
                        self.stop_watch(account_id)
                        self.sample(store, account_id, event)
                        stream = 'watch:' + uuid4().hex
                        self.hub.watch(stream, process.path, event['login'], event['server'])
                        self.watches[account_id] = Subscription(stream, key, process, event['login'], event['server'])
                        self.streams[stream] = account_id
                        self.issues.pop(key, None)
            else:
                self.issues[key] = '终端运行实例已变化，旧读数已丢弃。'
        self.pending.pop(event['id'], None)
        self._describe()

    def accept_reading(self, store, event):
        account_id = self.streams.get(event['id'])
        watch = self.watches.get(account_id)
        if watch is None:
            return False
        key, process = watch.key, watch.process
        health = event['health']
        if health == 'ok':
            if self.candidates.get(key) != process or not process.matches(event) or not self.check_running(process.path, process.pid, process.started):
                store.failure(account_id, 'offline', '本机 MT5 已关闭或重新启动，已丢弃旧进程读数。')
            elif (event['login'], event['server']) != (watch.login, watch.server):
                store.failure(account_id, 'mismatch', '终端登录身份已变化；本次读数不记入原账户。')
            else:
                self.sample(store, account_id, event)
                return False
        else:
            store.failure(account_id, health, event['detail'], now=event['at'])
            if health != 'mismatch':
                return False
        self.stop_watch(account_id)
        self._describe()
        return True
