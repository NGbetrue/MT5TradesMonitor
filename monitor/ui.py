"""本机桌面工作区：一个窗口，一套明确标识的资金数据来源。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QFrame, QHBoxLayout, QLabel, QLineEdit, QMainWindow,
    QMenu, QMessageBox, QPushButton, QStackedWidget, QSystemTrayIcon,
    QVBoxLayout, QWidget,
)

from . import __version__
from .dialogs import RoutingDialog, TargetDialog
from .machine import machine_name
from .notify import destination_changed
from .overview import OverviewPage
from .pages import HistoryPage, SettingsPage
from .presentation import margin_preview, mask_login, signed_usd_profit
from .store import Store
from .theme import app_icon
from .transfer import TransferError, export_settings, import_settings
from .transfer_dialog import choose_file, legacy_password
from .update_ui import UpdatePage
from .workspace import Workspace


PAGES = ("账户总览", "提醒记录", "通知设置", "软件更新")


def _label(text, style):
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setObjectName(style)
    return widget


def _message(parent, title, text, *, confirm=None):
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(text)
    if confirm is None:
        box.addButton("知道了", QMessageBox.ButtonRole.AcceptRole)
        box.exec()
        return True
    yes = box.addButton(confirm, QMessageBox.ButtonRole.AcceptRole)
    cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
    box.setEscapeButton(cancel)
    box.setDefaultButton(cancel)
    box.exec()
    return box.clickedButton() is yes


class MainWindow(QMainWindow):
    def __init__(self, data_dir, *, tray=True, list_terminals=None, check_running=None):
        super().__init__()
        self._quitting = False
        self._next_history = 0.0
        self._note_until = 0.0
        self.tray = None
        self._dialogs = set()
        self._transfer_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="MT5-config")
        self._active_transfer = None
        self._choosing_transfer = False
        self._confirming_paid_test = False
        self._schedule_marker = None
        self._ordinary_session = list_terminals is None and check_running is None
        self.setWindowIcon(app_icon())
        self.resize(1180, 735)
        self.setMinimumSize(820, 570)
        self.workspace = Workspace(data_dir, list_terminals=list_terminals, check_running=check_running)
        try:
            self._build()
            self._set_pages()
            if tray and QSystemTrayIcon.isSystemTrayAvailable():
                self._make_tray()
            self.timer = QTimer(self)
            self.timer.setInterval(200)
            self.timer.timeout.connect(self._tick)
            self.timer.start()
        except BaseException:
            self.workspace.close()
            raise

    def _build(self):
        central = QWidget()
        central.setObjectName("workspace")
        self.setCentralWidget(central)
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        rail = QFrame()
        rail.setObjectName("rail")
        rail.setFixedWidth(154)
        left = QVBoxLayout(rail)
        left.setContentsMargins(13, 21, 13, 14)
        left.setSpacing(7)
        mark = QLabel()
        mark.setPixmap(app_icon().pixmap(36, 36))
        left.addWidget(mark)
        left.addWidget(_label("交易监控台", "brand"))
        left.addWidget(_label("MT5TradesMonitor", "railHint"))
        left.addSpacing(30)
        self.nav_group = QButtonGroup(self)
        self.nav = []
        for index, title in enumerate(PAGES):
            button = QPushButton(title)
            button.setObjectName("nav")
            button.setCheckable(True)
            self.nav_group.addButton(button, index)
            button.clicked.connect(lambda checked=False, page=index: self.select_page(page))
            self.nav.append(button)
            left.addWidget(button)
        left.addStretch()
        left.addWidget(_label("本机名称", "railHint"))
        hostname = machine_name()
        self.host_label = _label("", "machineName")
        self.host_label.setText(self.host_label.fontMetrics().elidedText(hostname, Qt.TextElideMode.ElideMiddle,
            rail.width() - left.contentsMargins().left() - left.contentsMargins().right()))
        self.host_label.setToolTip(hostname)
        self.host_label.setAccessibleName("本机名称：" + hostname)
        left.addWidget(self.host_label)
        self.version_label = _label(f"软件版本：{__version__}", "railHint")
        left.addWidget(self.version_label)
        root.addWidget(rail)

        body = QVBoxLayout()
        body.setContentsMargins(20, 17, 20, 11)
        body.setSpacing(10)
        self.title = _label("", "pageTitle")
        body.addWidget(self.title)
        self.stack = QStackedWidget()
        body.addWidget(self.stack, 1)
        self.note = _label("", "hint")
        self.note.setWordWrap(True)
        self.note.hide()
        body.addWidget(self.note)
        root.addLayout(body, 1)

    def _set_pages(self):
        self.overview = OverviewPage(self, {
            "add": self._rescan, "rename": self._rename, "probe": self._probe_account, "test": self._test_account,
            "route": self._route, "remove": self._remove_account, "threshold": self._threshold,
            "enabled": self._enabled, "qq_test": self._test_qq, "margin_threshold": self._margin_threshold,
            "schedule": self._apply_schedule,
        })
        self.history_page = HistoryPage(self)
        self.settings_page = SettingsPage(self, self._add_target, self._test_target, self._remove_target,
            on_edit=self._edit_target, on_defaults=self._defaults, on_cooldown=self._save_cooldown, on_export=lambda: self._choose_transfer(False),
            on_import=lambda: self._choose_transfer(True))
        self.update_page = UpdatePage(self, self.workspace.path.parent, ordinary_session=self._ordinary_session,
            safe_to_install=self._safe_to_update, lock_ui=self._lock_for_update, exit_app=self._exit,
            confirm=lambda title, text, action: _message(self, title, text, confirm=action),
            announce=lambda text: self._flash(text, 20))
        for page in (self.overview, self.history_page, self.settings_page, self.update_page):
            self.stack.addWidget(page)
        self.setWindowTitle("MT5TradesMonitor  ·  本机 MT5 监控")
        self.select_page(0)

    def select_page(self, index):
        if self._quitting:
            return
        self.stack.setCurrentIndex(index)
        self.nav[index].setChecked(True)
        self.title.setText(PAGES[index])
        self.refresh()

    def refresh(self):
        if self._quitting:
            return
        store = self.workspace.store
        page = self.stack.currentIndex()
        if page == 0:
            schedule = store.schedule()
            stamp = time.time()
            session = schedule.session_at(stamp)
            if self._schedule_marker != (schedule, session):
                session = store.sync_schedule(stamp)
                self._schedule_marker = schedule, session
            self.overview.refresh(store.accounts(), store.targets(), schedule=schedule, active=session is not None)
            self.overview.set_discovery_status(self.workspace.discovery_status)
        elif page == 1:
            self.history_page.refresh(store.history())
        elif page == 2:
            self.settings_page.refresh(store.targets(), store.defaults(), store.cooldown_policy())

    def _flash(self, message, duration=7):
        self.note.setText(message)
        self.note.setVisible(bool(message))
        self._note_until = time.monotonic() + duration

    def _tick(self):
        if self._quitting:
            return
        try:
            self._poll_transfer()
            self.update_page.poll()
            if self._quitting:
                return
            changed = self.workspace.poll()
            now = time.monotonic()
            history_due = self.stack.currentIndex() == 1 and now >= self._next_history
            boundary = (self.stack.currentIndex() == 0 and self._schedule_marker is not None and
                        self._schedule_marker[0].session_at() != self._schedule_marker[1])
            if changed or history_due or boundary:
                self.refresh()
            if history_due:
                self._next_history = now + 1
            warning = getattr(self.workspace, "last_error", "") or (
                self.workspace.dispatcher.last_error if self.workspace.dispatcher else "")
            if warning:
                self._flash(warning)
            elif now >= self._note_until:
                self.note.clear()
                self.note.hide()
        except (sqlite3.Error, OSError):
            self._flash("本机数据无法更新：请检查磁盘空间和目录权限。表内读数可能已过期。")

    def _safe_to_update(self):
        return not (self._quitting or self._dialogs or self._active_transfer is not None or self._choosing_transfer
                    or self._confirming_paid_test or self.settings_page.has_unsaved_settings()
                    or QApplication.activeModalWidget() or QApplication.activePopupWidget()
                    or any(edit.isModified() for edit in self.overview.table.findChildren(QLineEdit)))

    def _lock_for_update(self, locked):
        self.centralWidget().setEnabled(not locked)
        if locked:
            self.select_page(3)

    def _present(self, dialog):
        self._dialogs.add(dialog)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.finished.connect(lambda _: self._dialogs.discard(dialog))
        dialog.open()

    def _make_tray(self):
        self.tray = QSystemTrayIcon(self.windowIcon(), self)
        self.tray.setToolTip(self.windowTitle())
        menu = QMenu(self)
        menu.addAction("打开监控窗口", self._restore)
        menu.addSeparator()
        menu.addAction("退出并停止监控…", self._tray_exit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._tray_activate)
        self.tray.show()

    def _tray_activate(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self._restore()

    def _restore(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _tray_exit(self):
        if self.update_page.preparing:
            return
        self._restore()
        if _message(self, "退出监控", "退出后不再采集或发送通知，确定停止吗？", confirm="退出并停止监控"):
            self._exit()

    def shutdown(self):
        if self._quitting:
            return
        self._quitting = True
        self.timer.stop()
        self.update_page.stop()
        self._transfer_pool.shutdown(wait=True)
        self.workspace.close()
        if self.tray is not None:
            self.tray.hide()

    def _exit(self):
        self.shutdown()
        QApplication.instance().quit()

    def closeEvent(self, event):
        if self._quitting:
            event.accept()
            return
        if self.update_page.preparing:
            event.ignore()
            return
        box = QMessageBox(self)
        box.setWindowTitle("关闭监控窗口")
        box.setText("关闭窗口后，要继续监控吗？")
        box.setInformativeText("保留在托盘时按监控时段运行。退出程序、注销 Windows 或关闭 VPS 后，不会再发提醒。")
        keep = box.addButton("最小化到托盘，继续监控", QMessageBox.ButtonRole.ActionRole)
        keep.setEnabled(self.tray is not None and self.tray.isSystemTrayAvailable())
        quit_button = box.addButton("退出并停止监控", QMessageBox.ButtonRole.DestructiveRole)
        cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(keep if keep.isEnabled() else cancel)
        box.setEscapeButton(cancel)
        box.exec()
        if box.clickedButton() is quit_button:
            event.accept()
            self._exit()
        else:
            event.ignore()
            if box.clickedButton() is keep and keep.isEnabled():
                self.hide()

    def _commit(self, operation, message):
        try:
            result = operation()
        except (sqlite3.Error, OSError):
            self.refresh_after_error()
            raise ValueError("无法更新本机数据，请检查磁盘和目录权限后重试。") from None
        self.refresh()
        self._flash(message + self.workspace.credential_warning)
        self.workspace.credential_warning = ""
        return result

    def refresh_after_error(self):
        self._flash("本次更新未确认。请检查数据目录权限、剩余空间及当前设置。")

    def _row_update(self, key, message, **values):
        try:
            self._commit(lambda: self.workspace.update(key, **values), message)
        except ValueError as error:
            self._flash(str(error), 12)

    def _threshold(self, key, text):
        self._row_update(key, "预警金额已保存；有有效数据时立即重新判断。", threshold=text)

    def _margin_threshold(self, key, text):
        self._row_update(key, "保证金比下限已保存；有效读数低于或等于下限即触发。" if text else
                         "已关闭该账户的保证金比报警；浮亏报警设置不变。", margin_threshold=text or None)

    def _enabled(self, key, enabled):
        self._row_update(key, '已开启此账户提醒。' if enabled else '已关闭此账户提醒，仍按监控时段采集。', enabled=enabled)

    def _defaults(self, threshold, margin_threshold):
        self._commit(lambda: self.workspace.store.set_defaults(threshold, margin_threshold),
                     "通用阈值已保存。只对以后首次识别的账户生效，已有账户不变。")

    def _save_cooldown(self, policy):
        self._commit(lambda: self.workspace.store.set_cooldown_policy(policy), '自动告警间隔已保存。手动测试不受限制。')

    def _apply_schedule(self, schedule):
        self._commit(lambda: self.workspace.set_schedule(schedule), '监控时段已应用，对本机所有账户生效。')

    def _choose_transfer(self, importing):
        if self._quitting or self._choosing_transfer or self._active_transfer is not None:
            return
        if self.settings_page.has_unsaved_settings():
            self._flash(self.settings_page.transfer_note.text())
            return
        self._choosing_transfer = True
        try:
            filename = choose_file(self, importing)
            if filename is None or self._quitting:
                return
            password = None
            if importing and filename.suffix.lower() == '.mt5cfg':
                password = legacy_password(self)
                if password is None:
                    return
            elif importing and not _message(self, "导入配置", "合并通知目标并更新默认阈值；文件中的监控时段和自动告警间隔也会生效。缺少的设置保留本机值，已有账户授权不变。", confirm="导入"):
                return
            if self._quitting:
                return
            if self.settings_page.has_unsaved_settings():
                self._flash(self.settings_page.transfer_note.text())
                return
            db_path, vault = self.workspace.path, self.workspace.vault

            def work():
                with closing(Store(db_path)) as store:
                    return import_settings(store, vault, filename, password) if importing else export_settings(store, vault, filename)

            self._active_transfer = (importing, self._transfer_pool.submit(work))
        except TransferError as error:
            self._flash(str(error), 20)
            return
        except (OSError, RuntimeError, ValueError, MemoryError):
            self._flash('未开始配置迁移。请检查桌面是否可访问，或重新选择本机文件。', 20)
            return
        finally:
            self._choosing_transfer = False
        self.settings_page.tabs.setEnabled(False)
        self._flash("正在导入配置…" if importing else "正在导出配置…")

    def _poll_transfer(self):
        if self._active_transfer is None:
            return
        importing, future = self._active_transfer
        if not future.done():
            return
        self._active_transfer = None
        self.settings_page.tabs.setEnabled(True)
        try:
            result = future.result()
        except ValueError as error:
            self._flash(str(error), 20)
            return
        except MemoryError:
            self._flash('内存不足，未完成配置迁移。请关闭其他应用后重试。', 20)
            return
        except FileNotFoundError:
            self._flash('文件或目录不存在，请重新选择。', 20)
            return
        except PermissionError:
            self._flash('无法访问所选文件。请检查目录权限和文件占用情况。', 20)
            return
        except (sqlite3.Error, OSError):
            self._flash("未完成：请检查文件、磁盘空间和目录权限。", 20)
            return
        except Exception:
            self._flash("无法处理配置，请核对文件和版本。", 20)
            return
        self.refresh()
        if importing:
            self._flash(f"导入完成：新增 {result.added} 个，跳过 {result.skipped} 个，重名另存 {result.renamed} 个。", 12)
        else:
            self._flash(f"已导出 {result} 个目标、默认阈值、监控时段及自动告警间隔。JSON 含明文凭据，请妥善保管。", 12)

    def probe_requested(self, path, login, server, callback):
        self.workspace.request_probe(path, login, server, callback)

    def _rescan(self):
        if self.workspace.store.ignored_count() and not _message(self, "重新识别本机 MT5",
                "这也会允许先前停止监控的账户重新加入。重新加入不会恢复其已撤销的收件人授权。继续吗？", confirm="重新识别"):
            return
        active = self.workspace.store.schedule().active_at()
        self._commit(self.workspace.rescan, '正在重新识别本机已登录的 MT5。' if active else '已登记重新识别请求，进入监控时段后执行。')

    def _rename(self, key, name):
        try:
            self._commit(lambda: self.workspace.rename_account(key, name), "备注已更新，今后新触发的通知将使用新备注。")
        except ValueError as error:
            self._flash(str(error), 12)

    def _probe_account(self, key):
        row = self.workspace.account(key)
        if not row['attached']:
            self._flash("此账户当前未在原终端中登录。请在 MT5 中登录后重新识别。")
            return

        def show_probe(event):
            if event["health"] == "ok":
                usd = signed_usd_profit(event['currency'], event.get('profit'))
                profit = f"{usd} 美元" if usd != '—' else '暂无有效美元读数'
                if event.get('profit') is not None and event['currency'] != 'USD':
                    profit += f"（原值 {event['profit']} {event['currency']}）"
                text = (f"服务器：{event['server']}\n实际账号：{mask_login(event['login'])}\n"
                        f"账户币种：{event['currency']}\n全账户净浮动盈亏：{profit}\n保证金比：{margin_preview(event)}")
            else:
                text = f"未通过：{event['detail']}\n未将失败读数记为零。"
            _message(self, "只读连接测试", f"{row['name']}\n{text}")

        self._flash("正在核对所选账户，其他账户继续采集。")
        self.probe_requested(row["path"], row["login"], row["server"], show_probe)

    def _route(self, key):
        row = self.workspace.account(key)
        def save(targets):
            self._commit(lambda: self.workspace.update(key, target_ids=targets),
                         "已保存此账户的通知授权，不影响其他账户。")

        self._present(RoutingDialog(self, row, self.workspace.store.targets(), save))

    def _remove_account(self, key):
        row = self.workspace.account(key)
        if _message(self, "停止本机账户监控", f"停止监控「{row['name']}」，移除本账户设置和收件授权，并取消尚未发出的通知？历史保留，不关闭或修改 MT5。之后可点「重新识别本机 MT5」加回。",
                    confirm="停止监控"):
            self._commit(lambda: self.workspace.remove_account(key), "已停止该账户监控，不会自动加回。")

    def _test_account(self, key):
        self._test(account_id=key)

    def _test_target(self, key):
        self._test(target_id=key)

    def _test_qq(self, key):
        self._test(qq_only=True, account_id=key)

    def _test(self, qq_only=False, **destination):
        if self._confirming_paid_test or self._quitting:
            return
        try:
            store = self.workspace.store
            if qq_only:
                count = store.queue_qq_test(**destination)
            else:
                paid_targets = store.test_spug_targets(**destination)
                if paid_targets:
                    self._confirming_paid_test = True
                    try:
                        scope = ('文字通道含此账户的测试信息；若勾选语音，只播报短标题。' if destination.get('account_id')
                                 else '文字通道不含账户信息；若勾选语音，只播报短标题。')
                        if not _message(self, '确认 Spug 付费测试',
                                f'本次含 {len(paid_targets)} 个 Spug 直发目标。所有勾选通道都可能计费，不限语音。{scope}\n'
                                '每次确认都尝试发送，不受本机告警冷却限制，也不占用冷却。取消则本次测试全部不发。', confirm='确认付费测试'):
                            return
                    finally:
                        self._confirming_paid_test = False
                if self._quitting:
                    return
                count = store.queue_test(**destination, expected_spug=paid_targets)
        except ValueError as error:
            self._flash(str(error), 12)
            return
        except (sqlite3.Error, OSError):
            self._flash("未能记录本次测试。请核对目标和本机数据目录。")
            return
        self.select_page(1)
        if count:
            self._flash(f"已记录 {count} 个目标的测试请求。实际发送结果见下表。", 15)
        elif qq_only:
            self._flash("未发送：请在该账户的「通知目标」中绑定获授权的 QQ 群。", 12)
        else:
            self._flash("测试未发送：请在「通知设置」新增目标，再由账户行选择获授权的目标。", 12)

    def _add_target(self, kind):
        def save(*args):
            key = self._commit(lambda: self.workspace.save_target(*args),
                               "目标已保存，双击可再次编辑，也可直接测试。真实账户报警须在账户行授权目标。")
            self.settings_page.select_target(key)

        self._present(TargetDialog(self, kind, save))

    def _edit_target(self, key):
        try:
            existing = self.workspace.target_for_edit(key)
        except ValueError as error:
            _message(self, "无法打开通知目标", str(error))
            return
        except (sqlite3.Error, OSError):
            _message(self, "无法打开通知目标", "无法读取本机配置，请确认当前 Windows 用户和目录权限。")
            return

        def save(name, kind, config):
            changing = existing['kind'] != kind or destination_changed(kind, existing['config'], config)
            if changing and not _message(dialog, "确认更改收件范围",
                    "修改后，原目标的账户绑定和待发通知将撤销，已在发送的消息无法撤回。"
                    "新目标不会收到任何账户数据，直到你在账户行重新授权。是否保存？", confirm="保存并撤销旧授权"):
                raise ValueError("尚未保存；原配置和授权未更改。")
            saved = self._commit(lambda: self.workspace.edit_target(existing, name, kind, config,
                        confirm_destination=changing), "已保存新的收件设置；可先测试，再到相应账户行重新授权。" if changing else
                        "修改已保存，原有账户绑定不变。可点测试核对。")
            self.settings_page.select_target(saved)

        dialog = TargetDialog(self, existing['kind'], save, existing=existing)
        dialog.finished.connect(lambda _: existing.clear())
        self._present(dialog)

    def _remove_target(self, key):
        targets = {target["id"]: target for target in self.workspace.store.targets()}
        if key in targets and _message(self, "删除通知目标", f"删除「{targets[key]['name']}」并撤销它的账户授权？已发出的消息无法撤回。",
                                       confirm="删除"):
            self._commit(lambda: self.workspace.remove_target(key), "目标已删除，待发通知已取消。")
