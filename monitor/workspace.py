"""每台机器独立识别当前会话中的 MT5，持久化本机风险与投递记录。"""

import queue
import sqlite3
import threading
import time
from collections import deque
from pathlib import Path
from uuid import uuid4

from .collector import CollectorHub
from .discovery import running_terminals, is_running
from .local_monitor import LocalMonitor
from .notify import DeliveryError, Dispatcher, Vault, destination_changed, normalize_config, validate
from .store import Store, normalize_name


STALE_SECONDS = 25
_INTERVAL = 0.10
_WATCHDOG = 1.0
_SCAN_INTERVAL = 5.0
_RETRY = 1.0
_DB_ERROR = "采集记录暂时无法更新；表中读数可能已过期。请检查磁盘空间、目录权限和其他占用程序。"
_STALE_DETAIL = "未在时限内取得新的有效数据，请检查终端或 VPS 时间。"


def _fresh(stamp):
    try:
        return -2 <= time.time() - float(stamp) < STALE_SECONDS
    except (ValueError, TypeError, OverflowError):
        return False


def _timely(event):
    if event.get("health") == "ok" and not _fresh(event.get("at")):
        return {"id": event.get("id"), "probe": event.get("probe"), "at": time.time(), "health": "offline",
                "detail": "读数已过期，已丢弃；请等待终端返回新读数。"}
    return event


def _mark_stale(store, watched):
    changed = False
    for row in store.accounts():
        if row['id'] not in watched:
            continue
        observed = row["last_seen"] if row["last_seen"] is not None else row["last_ok"]
        if (row["health"] in ("ok", "unsupported") or row["margin_state"] in ("ok", "no_margin")) and not _fresh(observed):
            store.failure(row["id"], "offline", _STALE_DETAIL)
            changed = True
    return changed


def _record_sample(store, key, event):
    store.sample(key, event["login"], event["server"], event["currency"], event["profit"], now=event["at"],
                 margin=event.get("margin"), margin_level=event.get("margin_level"))


class _Evaluator:
    """Sole consumer of collector events; owns a separate SQLite connection."""

    def __init__(self, path, hub, guard, list_terminals, check_running):
        self.path, self.hub, self.guard = path, hub, guard
        self.list_terminals = list_terminals
        self.local = LocalMonitor(hub, check_running, _record_sample)
        self.scan_requested = threading.Event()
        self.wake = threading.Event()
        self.window = None
        self._status = self.local.status
        self.probes = queue.SimpleQueue()
        self._signals = threading.Lock()
        self._changed = False
        self._error = ""
        self.exit = threading.Event()
        self.thread = threading.Thread(target=self._run, name="MT5-alert-evaluator", daemon=True)
        self.thread.start()

    def _signal(self, changed=False, error=None):
        with self._signals:
            if error is not None and error != self._error:
                self._error = error
                changed = True
            self._changed |= bool(changed)

    def changed(self):
        with self._signals:
            value, self._changed = self._changed, False
            return value

    @property
    def error(self):
        with self._signals:
            return self._error

    @property
    def status(self):
        with self._signals:
            return self._status

    def _publish(self):
        with self._signals:
            if self._status != self.local.status:
                self._status = self.local.status
                self._changed = True

    def sync_window(self, store):
        window = store.schedule_snapshot()
        if self.window != window:
            self.local.reset_window(store.schedule(), window[0])
            self.window = window
            if window[0] is not None:
                self.scan_requested.set()
            self._publish()
            self._signal(changed=True)
        return window

    def _apply(self, store, event):
        event = _timely(event)
        if event['probe']:
            self.local.accept_probe(store, event)
        elif self.local.accept_reading(store, event):
            self.scan_requested.set()
        self._publish()

    def _scan(self, store, window):
        try:
            snapshot = self.list_terminals()
        except (OSError, ValueError):
            snapshot = None
        with self.guard:
            if not self.exit.is_set() and self.sync_window(store) == window:
                self.local.scan(store, snapshot)
                self._publish()

    def _run(self):
        store = None
        pending = deque()
        freshness_due = scan_due = 0.0
        try:
            while not self.exit.is_set():
                try:
                    self.wake.clear()
                    if store is None:
                        store = Store(self.path)
                    with self.guard:
                        window = self.sync_window(store)
                        scan = window[0] is not None and (time.monotonic() >= scan_due or self.scan_requested.is_set())
                        if scan:
                            self.scan_requested.clear()
                    if scan and not self.exit.is_set():
                        self._scan(store, window)
                        scan_due = time.monotonic() + _SCAN_INTERVAL
                    if not pending:
                        for event in self.hub.poll():
                            if event["probe"] and not event['id'].startswith('local:'):
                                self.probes.put(event)
                            else:
                                pending.append(event)
                    while pending and not self.exit.is_set():
                        with self.guard:
                            if self.exit.is_set():
                                return
                            if self.sync_window(store)[0] is not None:
                                self._apply(store, pending[0])
                        pending.popleft()
                        self._signal(changed=True)
                    if not self.exit.is_set() and time.monotonic() >= freshness_due:
                        with self.guard:
                            if self.exit.is_set():
                                return
                            if self.sync_window(store)[0] is not None and self.local.watches:
                                self._signal(changed=_mark_stale(store, self.local.watches))
                        freshness_due = time.monotonic() + _WATCHDOG
                    self._signal(error="")
                    self.wake.wait(_INTERVAL)
                except (sqlite3.Error, OSError):
                    self._signal(error=_DB_ERROR)
                    self.wake.wait(_RETRY)
        except Exception:
            self._signal(error="后台采集评估已中断，读数可能已过期；请退出并重新启动本软件。")
        finally:
            if store is not None:
                store.close()


class Workspace:
    def __init__(self, folder, *, list_terminals=None, check_running=None):
        self.path = Path(folder) / "live.sqlite3"
        self.hub = self.vault = self.dispatcher = None
        self._worker = None
        self.credential_warning = ""
        self._guard = threading.Lock()
        self.stopped = False
        self._callbacks = {}
        self.store = Store(self.path)
        try:
            self.store.mark_waiting()
            self.vault = Vault(self.path.parent / "credentials")
            self.hub = CollectorHub()
            self.dispatcher = Dispatcher(self.path, self.vault)
            self.dispatcher.start()
            self._worker = _Evaluator(self.path, self.hub, self._guard, list_terminals or running_terminals, check_running or is_running)
        except BaseException:
            self.close()
            raise

    @property
    def discovery_status(self):
        return self._worker.status

    @property
    def last_error(self):
        return self._worker.error if self._worker is not None else ""

    def account(self, key):
        for row in self.store.accounts():
            if row["id"] == key:
                return row
        raise ValueError("此账户已移除。")

    def request_probe(self, path, login, server, callback):
        if self.stopped:
            raise ValueError("监控已停止，不能测试终端。")
        request = uuid4().hex
        self._callbacks[request] = callback
        self.hub.probe(request, path, login, server)

    def rescan(self):
        if not self.stopped:
            self.store.allow_local_again()
            self._worker.scan_requested.set()
            self._worker.wake.set()

    def set_schedule(self, schedule):
        if self.stopped:
            raise ValueError('监控已停止，不能修改时段。')
        if not self._guard.acquire(timeout=0.15):
            raise ValueError('本机采集正在更新；监控时段尚未更改，请稍后重试。')
        try:
            self.store.set_schedule(schedule)
            self._worker.sync_window(self.store)
            self._worker.wake.set()
        finally:
            self._guard.release()

    def rename_account(self, key, name):
        self.store.rename_account(key, name)

    def remove_account(self, key):
        if not self._guard.acquire(timeout=0.20):
            raise ValueError('正在核对本机读数，请稍后再试。')
        try:
            self.store.stop_local(key)
            self._worker.local.stop_watch(key)
            self._worker.scan_requested.set()
        finally:
            self._guard.release()

    def save_target(self, name, kind, config):
        if self.stopped:
            raise ValueError("监控已停止，不能保存凭据。")
        key = self._stage_credential(kind, config)
        try:
            self.store.add_target(name, kind, key)
        except BaseException:
            self._discard_credential(key)
            raise
        return key

    def _stage_credential(self, kind, config):
        key = uuid4().hex
        if self.store.target_key_used(key):
            raise ValueError("新凭据标识冲突，未覆盖已有目标；请重试。")
        self.vault.create(key, kind, config)
        return key

    def _discard_credential(self, key):
        try:
            self.vault.remove(key)
        except (OSError, DeliveryError):
            self.credential_warning = " 部分不再使用的本机加密文件未能清理，请检查目录权限。"

    def target_for_edit(self, key):
        if self.stopped:
            raise ValueError("监控已停止，无法编辑目标。")
        row = self.store.target_details(key)
        return {**row, "config": normalize_config(row['kind'], self.vault.load(row['credential_id']))}

    def edit_target(self, expected, name, kind, config, *, confirm_destination=False):
        current = self.target_for_edit(expected['id'])
        converting = current['kind'] == 'spug' and kind == 'spug_xsend'
        if current != expected or (kind != current['kind'] and not converting):
            raise ValueError("目标已被更改。请关闭编辑窗口后重新打开。")
        name, config = normalize_name(name), validate(kind, config)
        original = current.pop('config')
        if not converting and config == original:
            return self.store.commit_target_edit(current, name)
        replacing = converting or destination_changed(kind, original, config)
        if replacing and not confirm_destination:
            raise ValueError("收件范围有变，请先确认撤销旧目标的授权。")
        staged = self._stage_credential(kind, config)
        try:
            if converting:
                key = self.store.commit_target_edit(current, name, replacement_id=staged, new_kind=kind)
            elif replacing:
                key = self.store.commit_target_edit(current, name, replacement_id=staged)
            else:
                key = self.store.commit_target_edit(current, name, new_credential_id=staged)
        except BaseException:
            self._discard_credential(staged)
            raise
        self._discard_credential(current['credential_id'])
        return key

    def remove_target(self, key):
        credential_id = self.store.target_details(key)['credential_id']
        self.store.remove_target(key)
        self._discard_credential(credential_id)

    def update(self, key, **values):
        if self.stopped:
            raise ValueError("此工作区已停止。")
        if not self._guard.acquire(timeout=0.20):
            raise ValueError("本机采集记录暂时繁忙；本次修改尚未应用，请稍后重试。")
        try:
            if self._worker.sync_window(self.store)[0] is not None and key in self._worker.local.watches:
                _mark_stale(self.store, {key})
            self.store.update_account(key, **values)
        finally:
            self._guard.release()

    def poll(self):
        if self.stopped:
            return False
        changed = self._worker.changed()
        while not self.stopped:
            try:
                event = self._worker.probes.get_nowait()
            except queue.Empty:
                break
            callback = self._callbacks.pop(event["id"], None)
            if callback is not None:
                callback(_timely(event))
        return changed

    def close(self):
        if self.stopped:
            return
        self.stopped = True
        self._callbacks.clear()
        if self._worker is not None:
            self._worker.exit.set()
            self._worker.wake.set()
        if self.dispatcher is not None:
            self.dispatcher.close()
        if self.hub is not None:
            self.hub.close()
        self.store.close()

    def drained(self):
        return ((self._worker is None or not self._worker.thread.is_alive()) and
                (self.hub is None or self.hub.wait_closed(0)) and
                (self.dispatcher is None or self.dispatcher.wait_closed(0)))
