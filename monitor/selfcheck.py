"""安装自检：只用临时空库，不接入账户，不加载用户的凭据。"""

import multiprocessing as mp
import secrets
import sys
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory


def _report(message):
    if sys.stdout is not None:
        print(message, flush=True)


def _load_extensions():
    import MetaTrader5
    import numpy

    if not MetaTrader5.__version__ or not numpy.__version__:
        raise RuntimeError("无法加载 MT5 组件")


def _verify_tls():
    import ssl
    from urllib.request import HTTPSHandler
    from .tls import create_context
    from .update_feed import _github_opener

    github_https, = (handler for handler in _github_opener().handlers if isinstance(handler, HTTPSHandler))
    for context in (create_context(), github_https._context):
        if (context is None or not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED
                or context.minimum_version < ssl.TLSVersion.TLSv1_2):
            raise RuntimeError('TLS 安全设置不正确')
        if sys.platform == 'win32':
            from truststore import SSLContext
            if not isinstance(context, SSLContext):
                raise RuntimeError('未使用 Windows 证书验证')


def _verify_spawn():
    worker = mp.get_context("spawn").Process(target=_load_extensions, daemon=True)
    try:
        worker.start()
        worker.join(40)
        if worker.exitcode != 0:
            raise RuntimeError("独立进程未能加载 MT5 及 NumPy")
    finally:
        if worker.pid is not None and worker.is_alive():
            worker.terminate()
            worker.join(3)
        worker.close()


def _verify_transfer(folder):
    from .cooldown import CooldownPolicy
    from .machine import machine_name
    from .notify import Vault
    from .presentation import format_percent, format_usd_profit
    from .store import Store
    from .transfer import export_settings, import_settings

    config = {"url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=" + secrets.token_hex(16)}
    file = folder / "自检.json"
    with closing(Store(folder / "source.db")) as source, closing(Store(folder / "destination.db")) as destination:
        source_vault, destination_vault = Vault(folder / "source"), Vault(folder / "destination")
        source_vault.create("selfcheck", "webhook", config)
        source.add_target("自检", "webhook", "selfcheck")
        direct_config = {'token': 'offline-' + secrets.token_hex(12), 'channels': ['voice', 'app']}
        source_vault.create('direct', 'spug_xsend', direct_config)
        source.add_target('直发自检', 'spug_xsend', 'direct')
        source.set_defaults("75", "200")
        source.set_cooldown_policy(CooldownPolicy('account', 7, 40))
        export_settings(source, source_vault, file)
        result = import_settings(destination, destination_vault, file)
        targets = {row['kind']: row['id'] for row in destination.targets()}
        if (result.added != 2 or destination.defaults() != source.defaults() or destination.accounts()
                or destination.cooldown_policy() != source.cooldown_policy()
                or destination.history() or destination.claim() or set(targets) != {'webhook', 'spug_xsend'}
                or destination_vault.load(targets['webhook'])['protocol'] != 'wecom'
                or destination_vault.load(targets['spug_xsend']) != source_vault.load('direct')):
            raise RuntimeError("通知配置 JSON 移植未通过")
        destination.queue_test(target_id=targets['spug_xsend'], expected_spug={targets['spug_xsend']})
        direct = destination.claim()
        if (not direct or direct['title'] != '通知测试' or not direct['text']
                or not destination.authorized(direct['id'], direct['credential_id'])):
            raise RuntimeError('Spug 直发的标题、正文或授权异常')
        destination.finish(direct['id'], '投递结果未知：离线自检')
        if destination.claim(now=time.time() + 3600):
            raise RuntimeError('Spug 未确认时不应自动重发')
        login, server = '12345678', 'Offline-Selfcheck'
        account = source.add_account('自检账户', str(folder / 'terminal64.exe'), login, server, '50')
        source.update_account(account, target_ids=['selfcheck'])
        source.sample(account, login, server, 'USC', '5120', margin='1', margin_level='9778.155')
        row, = source.accounts()
        if format_usd_profit(row['pnl_usd']) != '+51.20' or format_percent(row['margin_level']) != '9778.16%' or source.claim():
            raise RuntimeError('净浮盈或保证金比显示不正确')
        source.sample(account, login, server, 'USC', '-5000', margin='1', margin_level='9778.155')
        job = source.claim()
        if (format_usd_profit(source.accounts()[0]['pnl_usd']) != '-50.00' or not job or
                not job['text'].startswith(f'MT5 账号：{login}\nMT5 服务器：{server}\n监控 VPS：{machine_name()}\n') or
                '自检账户' in job['text'] or '账户备注：' in job['text']):
            raise RuntimeError('浮亏触线通知或账户身份不正确')


def _verify_delivery_history(folder):
    from .store import Store
    from .transfer_dialog import desktop_directory

    if not desktop_directory().is_absolute():
        raise RuntimeError('桌面起始目录不是绝对路径')
    with closing(Store(folder / 'history.db')) as store:
        account = store.add_account('历史自检', str(folder / 'terminal64.exe'), '888888', 'Offline-Check', '50')
        for _ in range(202):
            store.queue_test(account_id=account)
        store.add_target('测试群', 'qq', 'group')
        store.add_target('未勾选邮箱', 'smtp', 'mail')
        store.update_account(account, target_ids=['group'])
        store.queue_qq_test(account)
        job = store.claim()
        if not job or job['target_id'] != 'group' or not store.authorized(job['id']):
            raise RuntimeError('未取得预期的测试群任务')
        store.finish(job['id'], 'QQ 接口拒绝请求')
        if store.claim() is not None or len(store.history(1000)) != 200:
            raise RuntimeError('QQ 失败处理或历史记录上限异常')


def _verify_intervals(folder):
    from .cooldown import CooldownPolicy
    from .store import Store

    path = folder / 'intervals.db'
    with closing(Store(path)) as store:
        account = store.add_account('间隔自检', str(folder / 'terminal64.exe'), '810001', 'Offline', '50')
        other = store.add_account('间隔自检乙', str(folder / 'second' / 'terminal64.exe'), '810002', 'Offline', '50')
        for kind, target in (('smtp', 'mail'), ('spug_xsend', 'direct')):
            store.add_target('间隔自检', kind, target)
        store.update_account(account, target_ids=['mail', 'direct'])
        store.update_account(other, target_ids=['mail', 'direct'])
        if store.cooldown_policy() != CooldownPolicy('shared', 5, 30):
            raise RuntimeError('自动告警间隔默认设置异常')

    def manual_tests():
        with closing(Store(path)) as store:
            for scope, targets in (({'target_id': 'direct'}, ['direct']), ({'target_id': 'direct'}, ['direct']),
                                   ({'account_id': account}, ['direct', 'mail'])):
                store.queue_test(**scope, expected_spug={'direct'})
                admitted = []
                while job := store.claim():
                    if not store.authorized(job['id'], job['credential_id']):
                        raise RuntimeError('手动测试未获得预期授权')
                    admitted.append(job['target_id'])
                    store.finish(job['id'], '投递结果未知：离线自检')
                if sorted(admitted) != targets:
                    raise RuntimeError('手动测试不应被告警或上一次测试拦截')

    def event(offset, expected, *, other_account=False):
        when = start + offset
        with closing(Store(path)) as store:
            store.mark_waiting()
            account_id, login = (other, '810002') if other_account else (account, '810001')
            store.sample(account_id, login, 'Offline', 'USD', 0, now=when - 0.5)
            store.sample(account_id, login, 'Offline', 'USD', -50, now=when)
            allowed = []
            while job := store.claim(now=when):
                if store.authorized(job['id'], job['credential_id'], now=when):
                    allowed.append(job['kind'])
                    store.finish(job['id'], now=when)
            if sorted(allowed) != sorted(expected):
                raise RuntimeError('普通渠道或 Spug 间隔与预期不符')

    manual_tests()
    start = time.time()
    event(0, ['smtp', 'spug_xsend'])
    manual_tests()
    for offset, expected in ((299, []), (300, ['smtp']),
                             (1799, ['smtp']), (1800, ['spug_xsend'])):
        event(offset, expected)
    event(1801, [], other_account=True)
    with closing(Store(path)) as store:
        store.set_cooldown_policy(CooldownPolicy('account', 1, 2))
    event(1802, ['smtp', 'spug_xsend'], other_account=True)
    event(1862, ['smtp'], other_account=True)
    event(1922, ['smtp', 'spug_xsend'], other_account=True)


def _verify_schedule(folder):
    from .schedule import MonitorSchedule
    from .store import Store

    night = MonitorSchedule('daily', '22:00', '06:00')
    start = night.session_at(datetime(2026, 1, 20, 22).timestamp())
    if (start is None or night.session_at(datetime(2026, 1, 21, 5, 59).timestamp()) != start
            or night.active_at(datetime(2026, 1, 21, 6).timestamp())):
        raise RuntimeError('跨午夜时段边界异常')
    path = folder / 'schedule.db'
    hour = datetime.now().hour
    outside = MonitorSchedule('daily', f'{(hour + 6) % 24:02d}:00', f'{(hour + 7) % 24:02d}:00')
    with closing(Store(path)) as store:
        if store.schedule() != MonitorSchedule():
            raise RuntimeError('首次启动应全天监控')
        account = store.add_account('时段自检', str(folder / 'terminal64.exe'), '111222', 'Offline', '50')
        store.add_target('临时自检目标', 'qq', 'group')
        store.update_account(account, target_ids=['group'])
        store.sample(account, '111222', 'Offline', 'USD', -60)
        last = store.accounts()[0]['last_ok']
        store.set_schedule(outside)
    with closing(Store(path)) as store:
        store.mark_waiting()
        if store.schedule() != outside or store.sync_schedule() is not None:
            raise RuntimeError('重启后监控时段未保留')
        store.sample(account, '111222', 'Offline', 'USD', 20)
        row, = store.accounts()
        if store.claim() or row['last_ok'] != last or row['pnl_usd'] != '-60.00' or not row['breached']:
            raise RuntimeError('暂停不应覆盖读数、解除风险或补发旧通知')
        store.queue_test(target_id='group')
        test = store.claim()
        if not test or not store.authorized(test['id']):
            raise RuntimeError('手动测试不应被自动监控时段拦截')
        store.finish(test['id'])
        store.set_schedule(MonitorSchedule())
        store.sample(account, '111222', 'Offline', 'USD', 20)
        if store.accounts()[0]['breached'] or store.accounts()[0]['pnl_usd'] != '20.00':
            raise RuntimeError('恢复监控后未采用新的有效读数')


def run_self_check(app):
    from PySide6.QtCore import QCoreApplication, QEvent, Qt
    from .dialogs import TargetDialog
    from .ui import MainWindow

    stage = "本机空账户库和三个桌面页面"
    try:
        with TemporaryDirectory(prefix="MT5Monitor-check-") as temporary:
            window = MainWindow(Path(temporary), tray=False, list_terminals=lambda: [], check_running=lambda *_: False)
            try:
                window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
                window.show()
                store = window.workspace.store
                if store.accounts() or store.targets() or store.history():
                    raise RuntimeError("新账户库应为空")
                for index in range(3):
                    window.select_page(index)
                    app.processEvents()
                    if window.grab().isNull():
                        raise RuntimeError("无法渲染页面")
                stage = "设置页重新打开和保存已有通知目标"
                config = {'app_id': '1', 'app_secret': secrets.token_hex(20), 'group_openid': 'selfcheck_group'}
                target_id = window.workspace.save_target('安装自检', 'qq', config)
                window.refresh()
                window.settings_page.select_target(target_id)
                window.settings_page.row_actions(target_id)[1].click()
                dialog = next(item for item in window._dialogs if isinstance(item, TargetDialog))
                if dialog.name_edit.text() != '安装自检' or dialog.fields['app_secret'].text() != config['app_secret']:
                    raise RuntimeError("未回填原配置")
                dialog.name_edit.setText('已编辑')
                dialog.save_button.click()
                saved = window.workspace.target_for_edit(target_id)
                if saved['name'] != '已编辑' or saved['config'] != config or store.history():
                    raise RuntimeError("已有目标未正确更新")
            finally:
                window.shutdown()
                deadline = time.monotonic() + 5
                while not window.workspace.drained() and time.monotonic() < deadline:
                    time.sleep(0.02)
                window.hide()
                window.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            stage = "JSON 迁移、Spug 直发队列、净盈亏、保证金比和通知身份"
            _verify_transfer(Path(temporary))
            stage = '桌面路径、直接通知目标和最近 200 条历史'
            _verify_delivery_history(Path(temporary))
            stage = '连续手动测试、跨账户共享与独立计时、自定义间隔和重启边界'
            _verify_intervals(Path(temporary))
            stage = '全局时段、跨午夜、重启与手动测试'
            _verify_schedule(Path(temporary))
        stage = "独立进程加载 MT5 组件"
        _verify_spawn()
        stage = '离线检查 Spug 和 GitHub 更新器的证书验证设置'
        _verify_tls()
    except Exception as error:
        _report(f"自检失败：{stage}（{type(error).__name__}）。")
        return 1
    _report("自检通过：连续手动测试、自动告警间隔、监控时段、跨午夜、配置迁移、200 条记录上限及独立 MT5 组件；未连接账户、发送通知或拨打电话。")
    return 0
