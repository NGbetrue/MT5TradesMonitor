import concurrent.futures
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from monitor.store import SCHEMA, Store, normalize_margin_threshold


class MarginTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.path = self.folder / 'live.sqlite3'
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.close())
        self.login = '254005123'
        self.server = 'ReadOnly-Test'
        self.account = self.store.add_account('账户甲', self.folder / 'Alpha/terminal64.exe', self.login, self.server, '50')

    def row(self):
        return self.store.accounts()[0]

    def sample(self, level, used=10, *, profit=0, currency='USC', now=100):
        return self.store.sample(self.account, self.login, self.server, currency, profit, now, margin_level=level, margin=used)

    def config(self, level='150', targets=('smtp',)):
        for kind in targets:
            self.store.add_target('仅甲-' + kind, kind, kind)
        self.store.update_account(self.account, margin_threshold=level, target_ids=list(targets))

    def counts(self):
        records = self.store.history()
        return tuple(sum(row['unit'] == unit for row in records) for unit in ('USD', '%', None))

    def restart(self):
        self.store.close()
        self.store = Store(self.path)
        self.store.mark_waiting()

    def test_optional_positive_decimal_threshold_validation_without_rounding(self):
        for text in (None, '', '   '):
            self.assertIsNone(normalize_margin_threshold(text))
        for value, result in ((100, '100.00'), ('.00025', '0.00025'), ('00150.0000001', '150.0000001'),
                              (Decimal('1E-8'), '0.00000001')):
            self.assertEqual(normalize_margin_threshold(value), result)
        for invalid in ('NaN', '-2.3', '0', '-0', 'inf', '95%', '15元', 'x', '150\n135'):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, '百分数'):
                self.store.update_account(self.account, margin_threshold=invalid)

    def test_raw_percentage_displayed_while_disabled_then_exact_boundary_alerts(self):
        self.sample('9778.16', '10', profit=13001)
        self.assertEqual((self.row()['margin_level'], self.row()['margin_state'], self.row()['margin_threshold']),
                         ('9778.16', 'ok', None))
        self.assertFalse(self.row()['margin_breached'])
        self.assertEqual(self.counts(), (0, 0, 0))
        self.config('9778.1599999')
        self.assertEqual(self.counts(), (0, 0, 0))
        self.store.update_account(self.account, margin_threshold=Decimal('9778.16000'))
        self.assertTrue(self.row()['margin_breached'])
        self.assertFalse(self.row()['breached'])
        self.assertEqual(self.counts(), (0, 1, 0))
        job = self.store.claim(time.time()+1)
        stamp = datetime.fromtimestamp(100).strftime('%Y-%m-%d %H:%M:%S')
        self.assertIn('MT5 账号：' + self.login, job['text'].splitlines())
        self.assertEqual(job['text'].splitlines()[-3:], ['保证金比：9778.16%', '阈值：9778.16%', '时间：' + stamp])
        history = self.store.history()[0]
        self.assertEqual((history['actual'], history['threshold'], history['unit']), ('9778.16', '9778.16', '%'))

    def test_both_latches_clear_and_rearm_independently_in_one_account(self):
        self.config()
        self.sample(150, profit=-5000)
        self.sample(100, profit=-5120, now=105)
        self.assertEqual(self.counts(), (1, 1, 0))
        self.assertTrue(self.row()['margin_breached'] and self.row()['breached'])
        self.sample('150.0000000001', profit=-5130, now=110)
        self.assertTrue(self.row()['breached'])
        self.assertFalse(self.row()['margin_breached'])
        self.sample(150, profit=200, now=115)
        self.assertTrue(self.row()['margin_breached'])
        self.assertFalse(self.row()['breached'])
        self.sample(-15, profit=-6000, now=120)
        self.assertEqual(self.counts(), (2, 2, 0))

    def test_zero_and_negative_percentage_with_positive_margin_are_valid_not_missing(self):
        self.config('100')
        for level, formatted, stamp in ((0, '0.00', 100), ('-3.004', '-3.004', 110)):
            self.sample(level, used='0.001', now=stamp)
            current = self.row()
            self.assertEqual((current['margin_level'], current['margin_state'], current['margin_last_ok']),
                             (formatted, 'ok', stamp))
            self.assertTrue(current['margin_breached'])
            self.sample(1000, used=10, now=stamp+1)
        self.assertEqual(self.counts(), (0, 2, 0))

    def test_verified_no_used_margin_overrides_broker_placeholder_and_clears_only_margin(self):
        self.config()
        self.sample(100, profit=-5120)
        self.sample('NaN', used='-0.0', profit=-5120, now=105)
        current = self.row()
        self.assertEqual((current['margin_level'], current['margin_last_ok'], current['margin_state'],
                          current['margin_breached'], current['breached']), (None, 105, 'no_margin', False, True))
        self.sample(0, used=0, profit=-5120, now=110)
        self.assertEqual(self.counts(), (1, 1, 0))
        self.sample(0, used=10, profit=-5120, now=115)
        self.assertEqual(self.counts(), (1, 2, 0))

    def test_missing_or_invalid_ratio_and_used_margin_preserve_last_valid_value_and_latch(self):
        self.config()
        self.sample('28.001')
        for stamp, (used, level) in enumerate(((None, 10000), (-1, 10000), ('NaN', 10000), ('Infinity', 10000),
                                               ('bad', 10000), (10, 'NaN'), (10, 'Infinity'), (10, None), (10, 'bad')), 105):
            with self.subTest(used=used, level=level):
                self.assertTrue(self.sample(level, used, profit=-5120, now=stamp))
                current = self.row()
                self.assertEqual((current['margin_state'], current['margin_level'], current['margin_last_ok'],
                                  current['last_seen'], current['last_ok']), ('invalid', '28.001', 100, stamp, stamp))
                self.assertTrue(current['breached'] and current['margin_breached'])
        self.store.update_account(self.account, margin_threshold='1')
        self.assertTrue(self.row()['margin_breached'])
        self.sample(2, profit=-5120, now=120)
        self.assertFalse(self.row()['margin_breached'])
        self.assertEqual(self.counts(), (1, 1, 0))

    def test_missing_margin_never_becomes_zero_in_new_or_unconfigured_account(self):
        self.config('500')
        self.assertEqual(self.row()['margin_state'], 'waiting')
        self.sample(None, None, now=105)
        current = self.row()
        self.assertEqual((current['margin_level'], current['margin_state'], current['margin_last_ok']), (None, 'invalid', None))
        self.assertFalse(current['margin_breached'])
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_unknown_currency_pauses_only_dollars_keeps_margin_and_connection_freshness(self):
        self.config()
        self.sample(1000, profit=-5120)
        self.assertFalse(self.sample(80, profit=5000, currency='CHF', now=105))
        current = self.row()
        self.assertEqual((current['health'], current['last_ok'], current['last_seen'], current['margin_last_ok'],
                          current['loss'], current['margin_level']), ('unsupported', 100, 105, 105, '51.20', '80.00'))
        self.assertTrue(current['margin_breached'] and current['breached'])
        self.store.update_account(self.account, margin_threshold='25')
        self.assertFalse(self.row()['margin_breached'])
        self.assertTrue(self.row()['breached'])
        self.store.failure(self.account, 'offline', '超时', 130)
        self.store.update_account(self.account, margin_threshold=150)
        self.assertFalse(self.row()['margin_breached'])
        self.assertEqual((self.row()['margin_state'], self.row()['last_seen']), ('stale', 105))
        self.sample(80, currency='CHF', now=135)
        self.assertTrue(self.row()['margin_breached'])

    def test_foreign_identity_cannot_use_zero_margin_to_clear_existing_breach(self):
        self.config()
        self.sample(80, profit=-5120)
        for login, server in ((self.login, 'other'), ('37821508', self.server)):
            self.assertFalse(self.store.sample(self.account, login, server, 'USD', 0, 105, margin=0, margin_level=None))
        current = self.row()
        self.assertEqual((current['health'], current['margin_state'], current['margin_level'], current['margin_last_ok'],
                          current['last_seen']), ('mismatch', 'stale', '80.00', 100, 100))
        self.assertTrue(current['margin_breached'] and current['breached'])
        self.restart()
        self.sample(75, profit=-5100, now=110)
        self.assertEqual(self.counts(), (1, 1, 1))

    def test_restart_or_connection_loss_marks_ratio_stale_but_does_not_rearm(self):
        self.config()
        self.sample(100)
        self.restart()
        current = self.row()
        self.assertEqual((current['margin_state'], current['margin_last_ok'], current['margin_level'],
                          current['margin_breached']), ('stale', 100, '100.00', True))
        self.store.update_account(self.account, margin_threshold=50)
        self.assertTrue(self.row()['margin_breached'])
        self.sample(40, now=105)
        self.store.failure(self.account, 'offline', '无网络', 110)
        self.store.failure(self.account, 'offline', '无网络', 115)
        self.sample(40, now=120)
        self.assertEqual(self.counts(), (0, 1, 1))
        self.sample(75, now=125)
        self.sample(40, now=130)
        self.assertEqual(self.counts(), (0, 2, 1))

    def test_master_switch_and_authorization_catch_up_once_from_latest_valid_level(self):
        self.config(level=150, targets=())
        self.store.update_account(self.account, enabled=False)
        self.sample(100)
        self.assertTrue(self.row()['margin_breached'])
        self.assertIsNone(self.store.claim())
        self.store.add_target('甲邮箱', 'smtp', 'mail')
        self.store.update_account(self.account, target_ids=['mail'], enabled=True)
        job = self.store.claim()
        self.assertIn('100.00%', job['text'])
        self.assertTrue(self.store.authorized(job['id']))
        self.store.finish(job['id'])
        self.sample(70, now=110)
        self.assertIsNone(self.store.claim())
        self.assertTrue(any('首次发送' in record['reason'] for record in self.store.history()))

    def test_duplicate_readings_in_parallel_connections_create_one_per_metric(self):
        self.config()
        gate = threading.Barrier(2)

        def sample_on_own_connection():
            with closing(Store(self.path)) as store:
                gate.wait(timeout=5)
                store.sample(self.account, self.login, self.server, 'USC', -5120, 100, margin=10, margin_level=100)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(sample_on_own_connection) for _ in range(2)]
            for future in futures:
                future.result(timeout=10)
        self.assertEqual(self.counts(), (1, 1, 0))

    def test_both_risks_and_delivery_jobs_roll_back_as_one_snapshot_on_failure(self):
        self.config()
        with closing(sqlite3.connect(self.path)) as database:
            database.execute("""CREATE TRIGGER fail_one BEFORE INSERT ON deliveries WHEN NEW.category='margin'
                BEGIN SELECT RAISE(ABORT,'synthetic write failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.sample(10, profit=-5120)
        self.assertEqual(self.counts(), (0, 0, 0))
        self.assertEqual((self.row()['breached'], self.row()['margin_breached'], self.row()['last_seen'],
                          self.row()['margin_last_ok']), (False, False, None, None))

    def test_clearing_rule_cancels_claimed_margin_email_but_neither_direct_loss_alert(self):
        self.config(targets=('qq', 'smtp'))
        self.sample(100)
        primary = self.store.claim(100)
        self.store.finish(primary['id'], error='QQ 限频', now=101)
        mail = self.store.claim(101)
        self.assertEqual((mail['kind'], mail['text']), ('smtp', primary['text']))
        self.assertTrue(all(item['unit'] == '%' for item in self.store.history()))
        self.sample(100, profit=-5120, now=105)
        self.store.update_account(self.account, margin_threshold='')
        self.assertIsNone(self.row()['margin_threshold'])
        self.assertFalse(self.row()['margin_breached'])
        self.assertFalse(self.store.authorized(mail['id']))
        for channel in ('qq', 'smtp'):
            remaining = self.store.claim(105)
            self.assertEqual(remaining['kind'], channel)
            self.assertIn('51.20 美元', remaining['text'])
            self.store.finish(remaining['id'], now=106)
        self.assertIsNone(self.store.claim(1000))
        self.store.update_account(self.account, margin_threshold=150)
        self.assertTrue(self.row()['margin_breached'])
        replacement = self.store.claim(time.time()+1)
        self.assertIn('保证金比', replacement['text'])

    def test_clear_and_reenable_separates_inflight_old_qq_request_without_sending_mail(self):
        self.enterContext(patch('monitor.store.time.time', return_value=105))
        self.config(targets=('qq',))
        self.store.add_target('未选邮箱', 'smtp', 'mail')
        self.sample(80)
        old = self.store.claim(100)
        self.assertTrue(self.store.authorized(old['id'], now=100))
        self.store.update_account(self.account, margin_threshold=None)
        self.store.update_account(self.account, margin_threshold=150)
        self.store.finish(old['id'], '投递结果未知', now=105)
        self.assertTrue(all(row['channel'].startswith('QQ ') for row in self.store.history()))
        self.assertIsNone(self.store.claim(400))
        self.assertTrue(any('冷却' in row['result'] for row in self.store.history()))
        self.sample(151, now=401)
        self.sample(80, now=402)
        new = self.store.claim(402)
        self.assertNotEqual(old['id'], new['id'])
        self.assertEqual(new['kind'], 'qq')
        self.assertTrue(self.store.authorized(new['id'], now=402))
        self.store.finish(new['id'], 'QQ 被拒绝', now=402)
        self.assertIsNone(self.store.claim(time.time()+1000))

    def test_old_v2_upgrades_without_fake_margin_and_never_promotes_deprecated_backup(self):
        legacy = self.folder / 'oldv2.sqlite3'
        with closing(sqlite3.connect(legacy)) as database:
            database.executescript(SCHEMA + """
                INSERT INTO meta VALUES('mode','live');
                ALTER TABLE accounts ADD COLUMN fallback_id TEXT REFERENCES targets(id);
                ALTER TABLE accounts ADD COLUMN fallback_rev INTEGER NOT NULL DEFAULT 0;
                ALTER TABLE deliveries ADD COLUMN event_id TEXT;
                ALTER TABLE deliveries ADD COLUMN fallback_id TEXT;
                ALTER TABLE deliveries ADD COLUMN fallback_rev INTEGER NOT NULL DEFAULT 0;
                ALTER TABLE deliveries ADD COLUMN is_fallback INTEGER NOT NULL DEFAULT 0;
                CREATE UNIQUE INDEX one_fallback_per_event ON deliveries(event_id,target_id) WHERE is_fallback=1;
                INSERT INTO targets VALUES('group','旧群','qq',1),('email','旧备用邮箱','smtp',1);
                INSERT INTO accounts(id,name,path,terminal_key,login,server,threshold,health,loss,profit,last_ok,
                    breached,loss_routed,fallback_id,fallback_rev) VALUES('bound','旧户','path','key','123','VT',
                    '50.00','ok','60.00','-6000',100,1,1,'email',2);
                INSERT INTO routes VALUES('bound','group');
                INSERT INTO deliveries(event_time,account_id,account,category,reason,actual,threshold,target_id,kind,
                    channel,text,state,result,due,event_id,fallback_id,fallback_rev) VALUES(100,'bound','旧户','loss',
                    '浮亏达到预警金额','60.00','50.00','group','qq','QQ · 旧群','原通知','pending','等待发送',100,'old-event','email',2);
                PRAGMA user_version=2;
            """)
        with closing(Store(legacy)) as migrated:
            account = migrated.accounts()[0]
            self.assertEqual((account['margin_level'], account['margin_threshold'], account['margin_last_ok'],
                              account['margin_state'], account['margin_breached']), (None, None, None, 'waiting', False))
            self.assertEqual((account['last_seen'], account['breached'], account['target_ids']), (100, True, ['group']))
            self.assertNotIn('fallback_id', account)
            job = migrated.claim(100)
            migrated.finish(job['id'], '限频', now=101)
            self.assertIsNone(migrated.claim(101))
            self.assertTrue(all(row['unit'] == 'USD' for row in migrated.history()))


if __name__ == '__main__':
    unittest.main()
