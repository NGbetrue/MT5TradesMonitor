from collections import Counter
import hashlib
import http.client
import json
from pathlib import Path
import smtplib
import tempfile
import unittest
from unittest.mock import Mock, patch

from monitor import notify
from monitor.cooldown import CooldownPolicy
from monitor.store import Store


VOICE = 'https://push.spug.cc/xsend/SYNTHETIC_PRIVATE_KEY'
FEISHU = 'https://open.feishu.cn/open-apis/bot/v2/hook/SYNTHETIC_PRIVATE_HOOK'
QQ = {'app_id': '12222221', 'app_secret': 'synthetic-secret', 'group_openid': 'SYNTHETIC_PRIVATE_GROUP'}
MAIL = {'host': 'smtp.example.invalid', 'port': 465, 'security': 'ssl', 'user': 'sender', 'password': 'fake-password',
        'sender': 'bot@example.invalid', 'recipient': 'Watch@Example.Invalid'}


class DeliveryCooldownTests(unittest.TestCase):
    def setUp(self):
        self.now = 1700100000.0
        self.start = self.now
        self.enterContext(patch.object(notify.time, 'time', new=lambda: self.now))
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.folder / 'live.db'
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.close())
        self.configs, self.identities, self.replies = {}, {}, {}
        self.requests, self.mails = [], []
        vault = Mock(spec=notify.Vault)
        vault.load.side_effect = self.configs.__getitem__
        self.dispatcher = notify.Dispatcher(self.path, vault)
        self.enterContext(patch.object(http.client, 'HTTPSConnection', side_effect=self.https))
        self.enterContext(patch.object(notify.smtplib, 'SMTP_SSL', side_effect=self.smtp))
        for symbol in ('socket.getaddrinfo', 'socket.socket.connect', 'socket.socket.connect_ex'):
            blocker = self.enterContext(patch(symbol, side_effect=AssertionError('不得实际联网、发信或拨号')))
            self.addCleanup(blocker.assert_not_called)

    def https(self, host, **options):
        def request(method, path, body, headers):
            self.assertEqual(method, 'POST')
            if host == 'push.spug.cc':
                self.assertTrue(path.startswith('/xsend/'))
                role = 'voice' if json.loads(body)['channel'] == 'voice' else 'spug-text'
                answer = {'code': 200, 'request_id': 'synthetic-request-id'}
            elif host == 'api.bot.qq.com' and path == '/app/getAppAccessToken':
                role, answer = 'token', {'access_token': 'synthetic-access-token'}
            elif host == 'api.bot.qq.com' and path.endswith('/messages'):
                role, answer = 'group', {'id': 'synthetic-group-message'}
            elif host == 'open.feishu.cn':
                role, answer = 'feishu', {'code': 0}
            elif host == 'notify.example.invalid':
                role, answer = 'webhook', {}
            else:
                self.fail('非预期测试目的地')
            self.requests.append((role, path, json.loads(body), self.now))
            def response():
                result = self.replies.get(role, answer)
                if callable(result):
                    result = result()
                if isinstance(result, BaseException):
                    raise result
                ack = Mock()
                ack.status = 200
                ack.read.return_value = json.dumps(result).encode()
                return ack
            connection.getresponse.side_effect = response
        connection = Mock()
        connection.request.side_effect = request
        return connection

    def smtp(self, host, port, **options):
        def submit(message, *, from_addr, to_addrs):
            self.mails.append((to_addrs[0], message.get_content(), self.now))
            result = self.replies.get('smtp', {})
            if isinstance(result, BaseException):
                raise result
            return result
        connection = Mock()
        connection.send_message.side_effect = submit
        return connection

    def target(self, key, kind, **config):
        self.store.add_target(key, kind, key)
        self.configs[key] = config

    def account(self, *keys, margin=None):
        number = str(1000010 + len(self.identities))
        key = self.store.add_account('账户' + number[-2:], str(self.folder / number / 'terminal64.exe'), number, 'Synthetic', '20')
        self.identities[key] = number
        self.store.update_account(key, target_ids=keys, margin_threshold=margin)
        return key

    def sample(self, account, profit, margin_level=200):
        self.store.sample(account, self.identities[account], 'Synthetic', 'USD', profit, now=self.now,
                          margin=10, margin_level=margin_level)

    def recross(self, account, profit=-25):
        self.sample(account, 0)
        self.sample(account, profit)
        self.drain()

    def drain(self):
        for _ in range(100):
            job = self.store.claim()
            if job is None:
                return
            receipt = self.dispatcher._deliver(self.store, job)
            if receipt:
                self.store.finish(*receipt)
        self.fail('冷却或失败任务不可在同一时刻反复领取')

    def restart(self):
        self.store.close()
        self.store = Store(self.path)
        self.store.mark_waiting()

    def counts(self):
        return Counter(row[0] for row in self.requests)

    def test_xsend_auto_aliases_across_channels_accounts_and_rebuilt_targets_share_30_minutes(self):
        self.target('first', 'spug_xsend', token=VOICE, channels=['voice'])
        self.target('alias', 'spug_xsend', token=VOICE.replace('push.spug.cc', 'PUSH.Spug.cc'), channels=['mail', 'app'])
        self.target('other', 'spug_xsend', token=VOICE + '-other', channels=['voice'])
        account = self.account('alias')
        another = self.account('first', 'other')
        self.sample(another, -22)
        self.drain()
        self.assertEqual(self.requests[0][2], {'title': '浮亏告警', 'channel': 'voice'})
        self.assertEqual([row[1] for row in self.requests], [VOICE.removeprefix('https://push.spug.cc'),
                                                             VOICE.removeprefix('https://push.spug.cc') + '-other'])
        self.assertEqual(self.requests[1][2], {'title': '浮亏告警', 'channel': 'voice'})
        self.store.remove_target('first')
        self.target('rebuilt', 'spug_xsend', token=VOICE.rsplit('/', 1)[-1], channels=['voice', 'app'])
        rebuilt_account = self.account('rebuilt')
        self.now = self.start + 1799.999
        self.sample(rebuilt_account, -23)
        self.sample(account, -23)
        self.drain()
        self.assertEqual(self.counts(), {'voice': 2})
        self.now = self.start + 1800
        self.sample(account, 0)
        self.sample(account, -23)
        self.drain()
        self.assertEqual((self.requests[-1][2]['title'], self.requests[-1][2]['channel'], self.requests[-1][3]),
                         ('浮亏告警', 'mail|app', self.now))
        self.assertIn('23.00 美元', self.requests[-1][2]['content'])
        self.assertEqual(self.counts(), {'voice': 2, 'spug-text': 1})
        dumped = '\n'.join(self.store._db.iterdump())
        self.assertNotIn('SYNTHETIC_PRIVATE_KEY', dumped)
        self.assertIn(hashlib.sha256(VOICE.encode()).hexdigest(), dumped)

    def test_xsend_settings_and_account_tests_each_send_packets_without_using_or_extending_auto_window(self):
        self.target('personal', 'spug_xsend', token=VOICE, channels=['voice', 'wx_mp', 'mail', 'app'])
        account = self.account('personal')
        for _ in range(2):
            self.store.queue_test(target_id='personal', expected_spug={'personal'})
        self.sample(account, -21)
        self.drain()
        self.assertEqual(self.counts(), {'voice': 3, 'spug-text': 3})
        self.now = self.start + 1799
        for _ in range(2):
            self.store.queue_test(account_id=account, expected_spug={'personal'})
        self.sample(account, 0)
        self.sample(account, -22)
        self.drain()
        self.assertEqual(self.counts(), {'voice': 5, 'spug-text': 5})
        self.now = self.start + 1800
        self.sample(account, 0)
        self.sample(account, -23)
        self.drain()
        self.assertEqual(self.counts(), {'voice': 6, 'spug-text': 6})
        titles = ['通知测试', '通知测试', '浮亏告警', '通知测试', '通知测试', '浮亏告警']
        packets = [row[2] for row in self.requests]
        self.assertEqual(packets[1::2], [{'title': title, 'channel': 'voice'} for title in titles])
        self.assertEqual([msg['title'] for msg in packets[::2]], titles)
        self.assertTrue(all(msg['channel'] == 'wx_mp|mail|app' for msg in packets[::2]))
        self.assertTrue(all(self.identities[account] not in msg['content'] for msg in packets[:4:2]))
        self.assertTrue(all(self.identities[account] in msg['content'] for msg in packets[4::2]))
        self.assertNotIn('22.00 美元', ''.join(msg['content'] for msg in packets[::2]))

    def test_rejected_unknown_or_inflight_voice_consumes_its_window_even_after_restart(self):
        for index, outcome in enumerate(('rejected', 'unknown', 'inflight')):
            with self.subTest(outcome=outcome):
                when = self.start + index * 4000
                self.now = when
                key, twin = 'voice-' + outcome, 'other-' + outcome
                self.target(key, 'spug_xsend', token=VOICE + outcome, channels=['voice'])
                self.target(twin, 'spug_xsend', token=VOICE + outcome, channels=['voice'])
                self.replies['voice'] = TimeoutError('lost response') if outcome == 'unknown' else (
                    {'code': 403} if outcome == 'rejected' else {'code': 200, 'request_id': 'synthetic-ack'})
                attempts = self.counts()['voice']
                first_account = self.account(key)
                twin_account = self.account(twin)
                self.sample(first_account, -22)
                if outcome == 'inflight':
                    self.dispatcher._deliver(self.store, self.store.claim())
                else:
                    self.drain()
                self.restart()
                self.now = when + 1799
                self.sample(twin_account, -23)
                self.drain()
                self.assertEqual(self.counts()['voice'], attempts + 1)
                self.now = when + 1800
                self.drain()
                self.assertEqual(self.counts()['voice'], attempts + 1, '窗口过期本身不能重拨未知、失败或处理中旧呼叫')
                self.sample(twin_account, 0)
                self.sample(twin_account, -24)
                self.drain()
                self.assertEqual(self.counts()['voice'], attempts + 2)

    def test_default_shares_smtp_mailbox_across_accounts_and_reasons_but_not_distinct_recipients(self):
        self.target('smtp1', 'smtp', **MAIL)
        self.target('smtp2', 'smtp', **{**MAIL, 'host': 'relay.example.invalid', 'user': 'different',
                                        'recipient': 'Watch@example.invalid', 'password': 'other-secret'})
        self.target('smtp3', 'smtp', **{**MAIL, 'recipient': 'Different@example.invalid'})
        account = self.account('smtp1', 'smtp2', 'smtp3', margin='100')
        another = self.account('smtp2')
        self.sample(account, -21)
        self.sample(another, -22)
        self.drain()
        self.assertEqual(Counter(row[0].lower() for row in self.mails), {'watch@example.invalid': 1, 'different@example.invalid': 1})
        self.assertTrue(all(self.identities[account] in row[1] and self.identities[another] not in row[1] for row in self.mails))
        self.sample(account, -24, margin_level=90)
        self.drain()
        self.assertEqual(len(self.mails), 2)
        self.now = self.start + 299.999
        self.sample(account, 0)
        self.sample(account, -23)
        self.drain()
        self.assertEqual(len(self.mails), 2)
        self.now = self.start + 300
        self.sample(account, 0)
        self.sample(account, -23)
        self.drain()
        self.assertEqual(len(self.mails), 4)
        self.assertTrue(all('23.00 美元' in row[1] for row in self.mails[-2:]))

    def test_qq_shared_alias_suppression_skips_token_and_group_request(self):
        self.target('qq1', 'qq', **QQ)
        self.target('qq2', 'qq', **{**QQ, 'app_secret': 'another-secret'})
        self.target('qq3', 'qq', **{**QQ, 'group_openid': 'SYNTHETIC_OTHER'})
        self.target('qq4', 'qq', **{**QQ, 'app_id': '12222222'})
        account = self.account('qq1', 'qq2', 'qq3', 'qq4')
        self.replies['group'] = {'code': 40034105}
        self.sample(account, -21)
        self.drain()
        self.assertEqual(self.counts(), {'token': 3, 'group': 3})
        self.now = self.start + 299
        self.sample(account, 0)
        self.sample(account, -22)
        self.drain()
        self.assertEqual(self.counts(), {'token': 3, 'group': 3})
        self.now = self.start + 300
        self.sample(account, 0)
        self.sample(account, -23)
        self.drain()
        self.assertEqual(self.counts(), {'token': 6, 'group': 6})
        self.assertNotIn(QQ['group_openid'], '\n'.join(self.store._db.iterdump()))

    def test_shared_normal_and_spug_windows_block_other_accounts_and_risk_types_at_separate_boundaries(self):
        self.store.set_cooldown_policy(CooldownPolicy('shared', 2, 3))
        self.target('mail', 'smtp', **MAIL)
        self.target('qq', 'qq', **QQ)
        self.target('hook', 'webhook', url='https://notify.example.invalid/alert')
        self.target('spug', 'spug_xsend', token=VOICE, channels=['voice', 'app', 'mail'])
        targets = ('mail', 'qq', 'hook', 'spug')
        first, second = self.account(*targets, margin='100'), self.account(*targets, margin='100')

        def assert_sent(normal, spug):
            self.assertEqual(len(self.mails), normal)
            self.assertEqual(self.counts(), {'token': normal, 'group': normal, 'webhook': normal, 'voice': spug, 'spug-text': spug})

        self.sample(first, -21)
        self.drain()
        assert_sent(1, 1)
        self.restart()
        self.now = self.start + 119.999
        self.sample(second, -1, margin_level=90)
        self.drain()
        assert_sent(1, 1)
        self.now = self.start + 120
        self.store.failure(second, 'offline', '本机合成断线事件', now=self.now)
        self.drain()
        assert_sent(2, 1)
        self.assertIn(self.identities[second], self.mails[-1][1])
        self.assertIn('数据中断', self.mails[-1][1])
        self.now = self.start + 179.999
        self.sample(second, -22)
        self.drain()
        assert_sent(2, 1)
        self.now = self.start + 180
        self.sample(second, -22, margin_level=85)
        self.drain()
        assert_sent(2, 2)
        text, voice = [row[2] for row in self.requests[-2:]]
        self.assertEqual(voice, {'channel': 'voice', 'title': '保证金告警'})
        self.assertEqual(text['channel'], 'mail|app')
        self.assertIn('85.00%', text['content'])
        self.assertIn(self.identities[second], text['content'])

    def test_switching_account_scope_preserves_each_sender_and_shared_mode_uses_most_recent_attempt(self):
        self.store.set_cooldown_policy(CooldownPolicy('shared', 1, 1))
        self.target('mail', 'smtp', **MAIL)
        self.target('personal', 'spug_xsend', token=VOICE, channels=['voice', 'app'])
        first, second = self.account('mail', 'personal'), self.account('mail', 'personal')
        self.recross(first)
        self.now = self.start + 30
        self.store.set_cooldown_policy(CooldownPolicy('account', 1, 1))
        self.recross(first)
        self.assertEqual(len(self.mails), 1)
        self.recross(second)
        self.assertEqual(len(self.mails), 2)
        self.assertEqual(self.counts(), {'voice': 2, 'spug-text': 2})
        self.assertIn(self.identities[second], self.mails[-1][1])
        self.store.failure(second, 'offline', '同一账户的不同告警原因', now=self.now)
        self.drain()
        self.assertEqual(len(self.mails), 2)
        self.assertEqual(self.counts(), {'voice': 2, 'spug-text': 2})
        self.now = self.start + 35
        self.store.set_cooldown_policy(CooldownPolicy('shared', 1, 1))
        self.restart()
        self.now = self.start + 89.999
        self.recross(first)
        self.assertEqual(len(self.mails), 2)
        self.assertEqual(self.counts(), {'voice': 2, 'spug-text': 2})
        self.now = self.start + 90
        self.recross(first)
        self.assertEqual(len(self.mails), 3)
        self.assertIn(self.identities[first], self.mails[-1][1])
        self.assertEqual(self.counts(), {'voice': 3, 'spug-text': 3})

    def test_live_minute_changes_measure_from_attempt_not_edit_or_restart_and_do_not_replay_suppressed_events(self):
        self.target('qq', 'qq', **QQ)
        self.target('spug', 'spug_xsend', token=VOICE, channels=['voice'])
        account = self.account('qq', 'spug')
        self.recross(account)
        self.now = self.start + 5
        self.store.set_cooldown_policy(CooldownPolicy('shared', 4, 2))
        self.now = self.start + 119.999
        self.recross(account)
        self.assertEqual(self.counts(), {'token': 1, 'group': 1, 'voice': 1})
        self.now = self.start + 120
        self.recross(account)
        self.assertEqual(self.counts(), {'token': 1, 'group': 1, 'voice': 2})
        self.now = self.start + 150
        self.store.set_cooldown_policy(CooldownPolicy('shared', 8, 5))
        self.restart()
        for elapsed in (240, 419.999):
            self.now = self.start + elapsed
            self.recross(account)
        self.assertEqual(self.counts(), {'token': 1, 'group': 1, 'voice': 2})
        self.now = self.start + 420
        self.drain()
        self.assertEqual(self.counts(), {'token': 1, 'group': 1, 'voice': 2})
        self.recross(account)
        self.assertEqual(self.counts(), {'token': 1, 'group': 1, 'voice': 3})
        self.now = self.start + 479.999
        self.store.queue_test(account_id=account, expected_spug={'spug'})
        self.recross(account)
        self.assertEqual(self.counts(), {'token': 2, 'group': 2, 'voice': 4})
        self.now = self.start + 480
        self.recross(account)
        self.assertEqual(self.counts(), {'token': 3, 'group': 3, 'voice': 4})

    def test_one_account_click_collapses_identical_spug_recipients_only_inside_that_click(self):
        self.target('first', 'spug_xsend', token=VOICE, channels=['voice', 'app'])
        self.target('alias', 'spug_xsend', token=VOICE.rsplit('/', 1)[-1], channels=['app', 'voice'])
        self.target('mail-only', 'spug_xsend', token=VOICE, channels=['mail'])
        account = self.account('first', 'alias', 'mail-only')
        for _ in range(2):
            self.store.queue_test(account_id=account, expected_spug={'first', 'alias', 'mail-only'})
        self.drain()
        groups = Counter(packet['channel'] for _, _, packet, _ in self.requests)
        self.assertEqual(groups, {'app': 2, 'mail': 2, 'voice': 2})
        self.assertTrue(all(packet['title'] == '通知测试' for _, _, packet, _ in self.requests))

    def test_smtp_manual_retry_backoff_is_per_job_not_a_barrier_to_a_new_click_or_risk_alert(self):
        self.target('mail', 'smtp', **MAIL)
        account = self.account('mail')
        self.replies['smtp'] = smtplib.SMTPDataError(452, b'synthetic response')
        self.store.queue_test(target_id='mail')
        self.drain()
        first = self.store._db.execute('SELECT id,state,attempts,due,result FROM deliveries').fetchone()
        self.assertEqual((first['state'], first['attempts']), ('pending', 1))
        self.assertIn('失败', first['result'])
        self.assertGreaterEqual(first['due'] - self.start, 300)
        self.replies.clear()
        self.store.queue_test(target_id='mail')
        self.sample(account, -21)
        self.drain()
        self.assertEqual(len(self.mails), 3)
        self.assertIn('21.00 美元', self.mails[-1][1])
        self.now = first['due'] - .001
        self.drain()
        self.assertEqual(len(self.mails), 3)
        self.now = first['due']
        self.drain()
        results = self.store._db.execute('SELECT attempts,state FROM deliveries ORDER BY id').fetchall()
        self.assertEqual([tuple(row) for row in results], [(2, 'sent'), (1, 'sent'), (1, 'sent')])
        self.assertEqual(len(self.mails), 4)
        self.assertEqual(self.mails[-1][1], self.mails[0][1])

    def test_manual_text_aliases_do_not_duplicate_requests_per_click_or_suppress_a_later_click(self):
        self.target('mail', 'smtp', **MAIL)
        self.target('mail-alias', 'smtp', **{**MAIL, 'recipient': 'Watch@example.invalid'})
        self.target('qq', 'qq', **QQ)
        self.target('qq-alias', 'qq', **{**QQ, 'app_secret': 'synthetic-new-secret'})
        account = self.account('mail', 'mail-alias', 'qq', 'qq-alias')
        for _ in range(2):
            self.store.queue_test(account_id=account)
        self.drain()
        self.assertEqual((len(self.mails), self.counts()), (2, {'token': 2, 'group': 2}))

    def test_qq_auth_response_does_not_grant_a_revoked_target_or_consume_message_cooldown(self):
        self.target('qq', 'qq', **QQ)
        account = self.account('qq')
        def revoke():
            self.store.update_account(account, target_ids=[])
            return {'access_token': 'fake-token'}
        self.replies['token'] = revoke
        self.store.queue_qq_test(account)
        self.drain()
        self.assertEqual(self.counts(), {'token': 1})
        self.store.update_account(account, target_ids=['qq'])
        self.replies.clear()
        self.store.queue_qq_test(account)
        self.drain()
        self.assertEqual(self.counts(), {'token': 2, 'group': 1})

    def test_qq_checks_current_policy_again_after_fetching_an_access_token(self):
        self.store.set_cooldown_policy(CooldownPolicy('account', 1, 2))
        self.target('group', 'qq', **QQ)
        first, second = self.account('group'), self.account('group')
        self.recross(first)
        def switch_to_shared():
            self.store.set_cooldown_policy(CooldownPolicy('shared', 1, 2))
            return {'access_token': 'synthetic-access-token'}
        self.now = self.start + 59
        self.replies['token'] = switch_to_shared
        self.recross(second)
        self.assertEqual(self.counts(), {'token': 2, 'group': 1}, '令牌成功不代表已授权发群消息')
        self.replies.clear()
        self.now = self.start + 60
        self.recross(second)
        self.assertEqual(self.counts(), {'token': 3, 'group': 2})

    def test_repeated_user_tests_send_smtp_webhook_and_qq_even_after_providers_reject_or_automatic_alerts(self):
        self.target('mail', 'smtp', **MAIL)
        self.target('hook', 'webhook', url='https://notify.example.invalid/alert')
        self.target('group', 'qq', **QQ)
        account = self.account('group', 'mail', 'hook')
        self.replies['group'] = {'code': 40034105}
        for _ in range(2):
            self.store.queue_qq_test(account)
        self.drain()
        self.assertEqual(self.counts(), {'token': 2, 'group': 2})
        self.assertEqual(len(self.mails), 0)
        results = [row['result'] for row in self.store.history()]
        self.assertEqual(len(results), 2)
        self.assertTrue(all('失败' in result and '已受理' not in result for result in results))
        self.replies.clear()
        self.sample(account, -21)
        self.drain()
        self.assertEqual((len(self.mails), self.counts()), (1, {'token': 3, 'group': 3, 'webhook': 1}))
        self.now = self.start + 299
        for _ in range(2):
            self.store.queue_test(account_id=account)
            for key in ('mail', 'hook', 'group'):
                self.store.queue_test(target_id=key)
        self.sample(account, 0)
        self.sample(account, -22)
        self.drain()
        self.assertEqual((len(self.mails), self.counts()), (5, {'token': 7, 'group': 7, 'webhook': 5}))
        self.now = self.start + 300
        self.sample(account, 0)
        self.sample(account, -23)
        self.drain()
        self.assertEqual((len(self.mails), self.counts()), (6, {'token': 8, 'group': 8, 'webhook': 6}))
        self.assertIn('23.00 美元', self.mails[-1][1])

    def test_legacy_feishu_webhook_alias_and_rotated_custom_headers_share_url_not_credentials(self):
        self.target('fs', 'feishu', url=FEISHU, secret='first-secret')
        self.target('fs2', 'webhook', url=FEISHU.replace('.cn/', '.cn:443/'), secret='rotated-secret')
        self.target('hook1', 'webhook', url='https://notify.example.invalid/a?key=SYNTHETIC_KEY', headers={'X-Auth': 'A'})
        self.target('hook2', 'webhook', url='https://NOTIFY.EXAMPLE.INVALID:443/a?key=SYNTHETIC_KEY', headers={'X-Auth': 'B'})
        self.target('hook3', 'webhook', url='https://notify.example.invalid/other')
        account = self.account('fs', 'fs2', 'hook1', 'hook2', 'hook3')
        self.sample(account, -21)
        self.drain()
        self.assertEqual(self.counts(), {'feishu': 1, 'webhook': 2})
        self.restart()
        self.store.failure(account, 'offline', '断线测试', now=self.now)
        self.drain()
        self.assertEqual(self.counts(), {'feishu': 1, 'webhook': 2}, '重启后断线与浮亏也共用实际目的地的窗口')
        self.now = self.start + 300
        self.sample(account, 0)
        self.store.failure(account, 'offline', '已恢复后再次断线', now=self.now)
        self.drain()
        self.assertEqual(self.counts(), {'feishu': 2, 'webhook': 4})

    def test_only_failed_email_retries_after_cooldown_successful_webhook_does_not_repeat(self):
        self.target('hook', 'webhook', url='https://notify.example.invalid/alert')
        self.target('mail', 'smtp', **MAIL)
        account = self.account('hook', 'mail')
        self.replies['smtp'] = smtplib.SMTPDataError(452, b'synthetic response')
        self.sample(account, -21)
        self.drain()
        self.assertEqual((len(self.mails), self.counts()), (1, {'webhook': 1}))
        due = self.store._db.execute("SELECT due FROM deliveries WHERE target_id='mail'").fetchone()[0]
        self.assertGreaterEqual(due - self.start, 300)
        self.now = due - 0.001
        self.replies.clear()
        self.drain()
        self.assertEqual(len(self.mails), 1)
        self.now = due
        self.drain()
        self.assertEqual((len(self.mails), self.counts()), (2, {'webhook': 1}))
        self.assertEqual(len(self.store.history()), 2)

    def test_changed_normal_interval_reschedules_existing_automatic_email_retry_from_last_attempt(self):
        self.target('mail', 'smtp', **MAIL)
        self.target('hook', 'webhook', url='https://notify.example.invalid/alert')
        account = self.account('mail', 'hook')
        self.replies['smtp'] = smtplib.SMTPDataError(452, b'synthetic rejection')
        self.recross(account)
        self.now = self.start + 30
        self.store.set_cooldown_policy(CooldownPolicy('shared', 1, 2))
        self.now = self.start + 59.999
        self.drain()
        self.assertEqual(len(self.mails), 1)
        self.now = self.start + 60
        self.drain()
        self.assertEqual(len(self.mails), 2)
        self.now = self.start + 61
        self.store.set_cooldown_policy(CooldownPolicy('shared', 4, 2))
        self.restart()
        self.replies.clear()
        self.now = self.start + 299.999
        self.drain()
        self.assertEqual(len(self.mails), 2)
        self.now = self.start + 300
        self.drain()
        self.assertEqual([row[2] - self.start for row in self.mails], [0, 60, 300])
        self.assertEqual(len({row[1] for row in self.mails}), 1)
        self.assertEqual(self.counts(), {'webhook': 1})

    def test_first_dispatch_after_v7_upgrade_links_old_feishu_alias_without_scanning_unused_credentials(self):
        self.target('used', 'feishu', url=FEISHU)
        self.target('new-alias', 'webhook', url=FEISHU)
        self.target('unreadable', 'feishu', url=FEISHU + '-unreadable')
        self.target('deleted', 'feishu', url=FEISHU + '-removed')
        self.target('never-used', 'feishu', url=FEISHU + '-unused')
        self.target('other-mail', 'smtp', **MAIL)
        self.now = self.start - 30
        account = self.account('used', 'unreadable', 'deleted')
        self.sample(account, -21)
        for _ in range(3):
            job = self.store.claim()
            self.assertTrue(self.store.authorized(job['id']))
            self.store.finish(job['id'])
        self.store.remove_target('deleted')
        self.sample(account, 0)
        self.store.update_account(account, target_ids=['new-alias', 'other-mail'])
        self.store._db.executescript('DROP TRIGGER IF EXISTS finish_manual_batch; DROP INDEX IF EXISTS open_manual_batch; '
                                     'DROP TABLE IF EXISTS manual_test_dispatches; ALTER TABLE deliveries DROP COLUMN retry_anchor; '
                                     'ALTER TABLE deliveries DROP COLUMN title; DROP TABLE delivery_cooldowns; '
                                     'DROP TABLE delivery_destination_keys; PRAGMA user_version=7;')
        self.now = self.start
        self.restart()
        self.sample(account, -22)

        def open_local(key):
            if key == 'unreadable':
                raise notify.DeliveryError('无法解密历史凭据。')
            self.assertNotIn(key, ('deleted', 'never-used'))
            return self.configs[key]

        original_claim = Store.claim
        def claim_then_stop(store):
            job = original_claim(store)
            if job is None:
                self.dispatcher.close()
            return job

        self.dispatcher._vault.load.side_effect = open_local
        with patch.object(Store, 'claim', new=claim_then_stop):
            self.dispatcher._run()
        self.assertEqual(self.counts()['feishu'], 0)
        self.assertEqual(len(self.mails), 1)
        reads = [call.args[0] for call in self.dispatcher._vault.load.call_args_list]
        self.assertIn('used', reads)
        self.assertIn('unreadable', reads)
        self.assertNotIn('never-used', reads)
        dumped = '\n'.join(self.store._db.iterdump())
        self.assertNotIn('SYNTHETIC_PRIVATE_HOOK', dumped)
        self.assertIn(hashlib.sha256(FEISHU.encode()).hexdigest(), dumped)


if __name__ == '__main__':
    unittest.main()
