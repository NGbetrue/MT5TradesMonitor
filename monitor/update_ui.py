"""本机更新偏好、后台下载与受控重启；网络工作不占用 Qt 线程。"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
from threading import Event, Lock
import time

from PySide6.QtCore import Qt, QTime
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFormLayout, QHBoxLayout, QLabel, QProgressBar,
    QPushButton, QTimeEdit, QVBoxLayout, QWidget,
)

from . import __version__


@dataclass(frozen=True)
class UpdateOptions:
    automatic: bool = True
    channel: str = 'stable'
    maintenance: bool = False
    start_minute: int = 180
    last_attempt: str = ''

    @classmethod
    def load(cls, path):
        try:
            with path.open('rb') as stream:
                raw = stream.read(4097)
        except FileNotFoundError:
            return cls()
        if len(raw) > 4096:
            raise ValueError('更新设置文件过大。')
        data = json.loads(raw.decode('utf-8'))
        if not isinstance(data, dict) or data.keys() != asdict(cls()).keys():
            raise ValueError('更新设置格式无效。')
        options = cls(**data)
        if (type(options.automatic) is not bool or type(options.maintenance) is not bool
                or options.channel not in ('stable', 'pilot') or type(options.start_minute) is not int
                or not 0 <= options.start_minute < 1440 or not isinstance(options.last_attempt, str)
                or (options.maintenance and not options.automatic)):
            raise ValueError('更新设置无效。')
        if options.last_attempt and date.fromisoformat(options.last_attempt).isoformat() != options.last_attempt:
            raise ValueError('上次维护日期无效。')
        return options

    def save(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(asdict(self), stream, separators=(',', ':'))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def window_day(self, now):
        minute = now.hour * 60 + now.minute
        if not (self.automatic and self.maintenance) or (minute - self.start_minute) % 1440 >= 15:
            return ''
        day = now.date() if minute >= self.start_minute else now.date() - timedelta(days=1)
        return day.isoformat()


def _unavailable(ordinary_session):
    if not ordinary_session or not getattr(sys, 'frozen', False):
        return '源码和自检模式不会联网检查或替换程序。请使用含更新器的 Windows 完整运行包。'
    from .update_runner import available
    from .update_trust import public_key_bytes
    try:
        public_key_bytes()
        if available():
            return ''
    except ValueError:
        return '此构建没有可用的发布签名公钥；已禁用软件更新。'
    except (OSError, RuntimeError):
        return '无法验证本机更新环境。请检查安装目录，监控不受影响。'
    return '未找到可用的独立更新程序。请重新完整解压官方 Windows 运行包。'


def _check(*args, **kwargs):
    from .update_feed import check_and_download
    return check_and_download(*args, **kwargs)


def _prepare(folder, version):
    from .update_runner import start_install
    start_install(folder, version)


def _last_result(folder):
    from .update_runner import last_result
    return last_result(folder)


def _label(text=''):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


class UpdatePage(QWidget):
    def __init__(self, parent, folder, *, ordinary_session, safe_to_install, confirm, lock_ui, exit_app, announce):
        super().__init__(parent)
        self._folder = Path(folder)
        self._prefs = self._folder / 'updates' / 'preferences.json'
        self._safe, self._confirm, self._lock_ui = safe_to_install, confirm, lock_ui
        self._exit_app, self._announce = exit_app, announce
        self._unavailable = _unavailable(ordinary_session)
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='MT5-update')
        self._closed = self._confirming = self.preparing = False
        self._future = self._cancel = None
        self._progress_lock = Lock()
        self._bytes = (0, 0)
        self.ready = ''
        self._next_check = time.monotonic() + 30
        try:
            self.options = UpdateOptions.load(self._prefs)
            pref_error = ''
        except (ValueError, OSError, RecursionError):
            self.options = UpdateOptions(automatic=False)
            pref_error = '无法读取更新设置，后台检查和维护安装已暂停。请重新选择并应用设置。'
        self._prefs_error = bool(pref_error)
        self._build()
        self._restore()
        self.status.setText(self._unavailable or pref_error or '尚未检查更新。')
        if not self._unavailable:
            try:
                previous = _last_result(self._folder)
            except (OSError, ValueError, RuntimeError):
                previous = '无法读取上次安装结果。'
            if previous:
                self.previous.setText('上次安装：' + previous)
                self.previous.show()
        self._controls()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(_label(f'当前版本 {__version__}  ·  Windows x64'))
        layout.addWidget(_label('更新来自 NGbetrue/MT5TradesMonitor 的 GitHub Releases。下载和签名验证期间，监控照常运行。'))
        self.status = _label()
        layout.addWidget(self.status)
        self.previous = _label()
        self.previous.hide()
        layout.addWidget(self.previous)
        self.progress = QProgressBar()
        self.progress.setAccessibleName('更新下载进度')
        self.progress.hide()
        layout.addWidget(self.progress)
        actions = QHBoxLayout()
        self.check_button = QPushButton('立即检查更新')
        self.check_button.clicked.connect(self.check)
        actions.addWidget(self.check_button)
        self.install_button = QPushButton('安装并重启监控…')
        self.install_button.clicked.connect(self._manual_install)
        actions.addWidget(self.install_button)
        actions.addStretch()
        layout.addLayout(actions)
        layout.addSpacing(12)
        form = QFormLayout()
        self.channel = QComboBox()
        self.channel.addItem('正式版（推荐）', 'stable')
        self.channel.addItem('试点：含预发布版', 'pilot')
        form.addRow('更新渠道', self.channel)
        self.auto = QCheckBox('启动后及每 6 小时在后台检查、下载')
        form.addRow('后台更新', self.auto)
        self.maintenance = QCheckBox('允许维护时段内自动重启监控（默认关闭）')
        form.addRow('无人值守安装', self.maintenance)
        self.start_time = QTimeEdit()
        self.start_time.setDisplayFormat('HH:mm')
        form.addRow('每日开始时间（本机）', self.start_time)
        layout.addLayout(form)
        layout.addWidget(_label('维护窗口为开始后的 15 分钟。错过则等次日；安装只重启监控，不关闭 MT5。切换期间不会采集或发送新告警。'))
        choices = QHBoxLayout()
        self.apply_button = QPushButton('应用更新设置')
        self.apply_button.clicked.connect(self._apply)
        self.restore_button = QPushButton('撤销修改')
        self.restore_button.clicked.connect(self._restore)
        choices.addWidget(self.apply_button)
        choices.addWidget(self.restore_button)
        choices.addStretch()
        layout.addLayout(choices)
        layout.addStretch()
        self.channel.currentIndexChanged.connect(self._controls)
        self.auto.toggled.connect(self._controls)
        self.maintenance.toggled.connect(self._controls)
        self.start_time.timeChanged.connect(self._controls)

    def _draft(self):
        start = self.start_time.time()
        return replace(self.options, automatic=self.auto.isChecked(), channel=self.channel.currentData(),
                       maintenance=self.auto.isChecked() and self.maintenance.isChecked(),
                       start_minute=start.hour() * 60 + start.minute())

    def _restore(self):
        self.auto.setChecked(self.options.automatic)
        self.channel.setCurrentIndex(self.channel.findData(self.options.channel))
        self.maintenance.setChecked(self.options.maintenance)
        self.start_time.setTime(QTime(*divmod(self.options.start_minute, 60)))
        self._controls()

    def _controls(self, *_):
        allowed = not (self._unavailable or self._closed or self.preparing or self._confirming)
        dirty = self._draft() != self.options
        self.check_button.setEnabled(allowed and not dirty and self._future is None)
        self.install_button.setEnabled(self.check_button.isEnabled() and bool(self.ready))
        self.channel.setEnabled(allowed)
        self.auto.setEnabled(allowed)
        self.maintenance.setEnabled(allowed and self.auto.isChecked())
        self.start_time.setEnabled(self.maintenance.isEnabled() and self.maintenance.isChecked())
        self.apply_button.setEnabled(allowed and (dirty or self._prefs_error))
        self.restore_button.setEnabled(allowed and dirty)

    def _ask(self, title, text, action):
        self._confirming = True
        self._controls()
        try:
            return self._confirm(title, text, action)
        finally:
            self._confirming = False
            self._controls()

    def _apply(self):
        if not self.apply_button.isEnabled():
            return
        old, new = self.options, self._draft()
        if new.maintenance and new != old and not self._ask('允许维护时段自动安装？',
                f'本机每天 {self.start_time.time().toString("HH:mm")} 起的 15 分钟内，有已验证的新版时可不经再次确认重启监控。'
                '切换期间会短暂中断采集和告警，MT5 不会关闭。', '允许维护时段安装'):
            self._restore()
            return
        try:
            new.save(self._prefs)
        except OSError:
            self.status.setText('未能保存更新设置。原设置不变；请检查目录权限和空间。')
            return
        self.options = new
        self._prefs_error = False
        if new.channel != old.channel or not new.automatic:
            if self._cancel is not None:
                self._cancel.set()
            if new.channel != old.channel:
                self.ready = ''
        if new.automatic and (not old.automatic or new.channel != old.channel):
            self._next_check = time.monotonic()
        self._restore()
        self._idle_status('更新设置已保存。')

    def _idle_status(self, message):
        self.status.setText(message + (f' 已准备版本 {self.ready}，可安装。' if self.ready else ''))

    def check(self):
        if not self.check_button.isEnabled() or self._closed:
            return
        self.ready = ''
        self._cancel = Event()
        self._report_bytes(0, 0)
        self._next_check = time.monotonic() + 6 * 3600
        self._future = self._pool.submit(_check, self._folder / 'updates' / 'cache', __version__, self._cancel,
                                         channel=self.options.channel, progress=self._report_bytes)
        self.status.setText('正在检查发布并验证更新；如有新版会在后台下载。')
        self.progress.setRange(0, 0)
        self.progress.show()
        self._controls()

    def _report_bytes(self, received, total):
        with self._progress_lock:
            self._bytes = received, total

    def _manual_install(self):
        if not self.install_button.isEnabled():
            return
        if not self._safe():
            self._idle_status('请先完成配置导入导出、保存修改并关闭打开的对话框。')
            return
        if self._ask('安装更新并重启监控？', f'将安装 {self.ready}。监控会短暂中断；不会关闭 MT5。是否继续？', '安装并重启监控'):
            self._install(self.options.window_day(datetime.now()))
        else:
            day = self.options.window_day(datetime.now())
            if day and day > self.options.last_attempt:
                self._mark_window(day)
                self._idle_status('已取消安装，本次维护窗口不会自动切换。')

    def _mark_window(self, day):
        self.options = replace(self.options, last_attempt=day)
        try:
            self.options.save(self._prefs)
            return True
        except OSError:
            self.status.setText('无法保存维护记录，已跳过本次安装，监控继续运行。')
            return False

    def _install(self, window_day=''):
        if not (self.install_button.isEnabled() and self._safe()):
            return
        if window_day and not self._mark_window(window_day):
            return
        self.preparing = True
        self._controls()
        self._lock_ui(True)
        self.status.setText('正在准备安全切换，监控仍在运行；准备成功后会自动退出并重启。')
        self._future = self._pool.submit(_prepare, self._folder, self.ready)

    def poll(self):
        if self._closed or self._unavailable:
            return
        if self._future is not None:
            if not self._future.done():
                if not self.preparing:
                    with self._progress_lock:
                        received, total = self._bytes
                    if total:
                        self.progress.setRange(0, 100)
                        self.progress.setValue(min(100, int(received * 100 / total)))
                return
            future, self._future = self._future, None
            cancel, self._cancel = self._cancel, None
            self.progress.hide()
            try:
                result = future.result()
            except Exception as error:
                detail = str(error)[:240] if isinstance(error, (ValueError, RuntimeError)) else '请检查网络、磁盘空间及目录权限。'
                if self.preparing:
                    self.preparing = False
                    self._lock_ui(False)
                    self._idle_status('未开始切换，监控继续运行。' + detail)
                elif not cancel.is_set():
                    self.status.setText('检查或下载未完成，继续运行当前版本。' + detail)
            else:
                if self.preparing:
                    self._exit_app()
                    return
                if not cancel.is_set():
                    if result is None:
                        self.status.setText('已检查：当前渠道没有可用的新版本。')
                    else:
                        self.ready = result.version
                        self._idle_status('更新包已下载并通过签名和文件校验。')
                        self._announce(f'版本 {self.ready} 已就绪，可在「软件更新」中安装。')
            self._controls()
        if self._confirming or self.preparing or self._closed or self._draft() != self.options:
            return
        if self.options.automatic and time.monotonic() >= self._next_check:
            self.check()
        elif self.ready and self.options.maintenance:
            day = self.options.window_day(datetime.now())
            if day and day > self.options.last_attempt:
                self._install(day)

    def stop(self):
        self._closed = True
        if self._cancel is not None:
            self._cancel.set()
        self._pool.shutdown(wait=False, cancel_futures=True)
