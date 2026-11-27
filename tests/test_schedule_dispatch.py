"""实际队列与发送线程入口；仅用可控时钟和替身渠道。"""

from contextlib import closing
from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from monitor import notify, spug
from monitor.schedule import MonitorSchedule
from monitor.store import Store


class ScheduledDeliveryTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = datetime(2026, 1, 20, 17, 59, 59).timestamp()
        self.enterContext(patch('time.time', new=lambda: self.now))
        self.path = folder / 'live.sqlite3'
        self.store = self.enterContext(closing(Store(self.path)))
        self.store.set_schedule(MonitorSchedule('daily', '09:00', '18:00'))
        self.account = self.store.add_account('离线验证', str(folder / 'terminal64.exe'), '100008', 'Offline', 50)
        self.vault = Mock(spec=notify.Vault)
        self.dispatcher = notify.Dispatcher(self.path, self.vault)
        for symbol in ('socket.getaddrinfo', 'socket.socket.connect', 'socket.socket.connect_ex'):
            guard = self.enterContext(patch(symbol, side_effect=AssertionError('不可联网')))
            self.addCleanup(guard.assert_not_called)

    def loss(self, kind, config):
        self.vault.load.return_value = config
        self.store.add_target('我的目标', kind, 'mine')
        self.store.update_account(self.account, target_ids=['mine'])
        self.store.sample(self.account, '100008', 'Offline', 'USD', -100)
        job = self.store.claim()
        self.assertIsNotNone(job)
        return job

    def test_spug_automatic_msg_accepted_at_end_does_not_continue_with_voice_or_replay_tomorrow(self):
        job = self.loss('spug_xsend', {'token': 'unused-local-key', 'channels': ['app', 'voice']})

        def accepted_then_closes(_token, group, _payload):
            self.now += 1
            return spug.XSendGroup(group, 'accepted', request_id='offline-request')

        with patch('monitor.spug._post', side_effect=accepted_then_closes) as post:
            receipt = self.dispatcher._deliver(self.store, job)
            post.assert_called_once()
            self.assertEqual([(group.group, group.status) for group in receipt[1].groups],
                             [('text', 'accepted'), ('voice', 'skipped')])
            self.store.finish(*receipt)
            self.now += 15 * 3600
            self.assertIsNone(self.store.claim())
        self.assertTrue(self.store.accounts()[0]['breached'])

    def test_qq_token_back_after_close_cannot_send_group_message(self):
        job = self.loss('qq', {'app_id': '12345', 'app_secret': 'offline-key', 'group_openid': 'offline_group'})

        def token_after_close(_config):
            self.now += 1
            return 'unused-token'

        with patch('monitor.qq.access_token', side_effect=token_after_close), patch('monitor.qq.send_group') as send:
            self.assertIsNone(self.dispatcher._deliver(self.store, job))
            send.assert_not_called()
        self.now += 15 * 3600
        self.assertIsNone(self.store.claim())
        self.assertTrue(self.store.accounts()[0]['breached'])

    def test_manual_spug_test_outside_hours_can_reach_both_groups_but_not_another_account(self):
        self.now += 1
        self.store.add_target('本人测试', 'spug_xsend', 'mine')
        self.store.add_target('其他目标', 'spug_xsend', 'other')
        self.vault.load.return_value = {'token': 'unused-local-key', 'channels': ['app', 'voice']}
        self.store.queue_test(target_id='mine', expected_spug={'mine'})
        job = self.store.claim()
        self.assertEqual(job['target_id'], 'mine')
        with patch('monitor.spug._post', side_effect=lambda _token, group, _payload:
                   spug.XSendGroup(group, 'accepted', request_id='offline-' + group)) as post:
            self.store.finish(*self.dispatcher._deliver(self.store, job))
            self.assertEqual([call.args[1] for call in post.call_args_list], ['text', 'voice'])
        self.vault.load.assert_called_once_with('mine')
        self.assertIsNone(self.store.claim())
