import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal, localcontext
from pathlib import Path

from monitor.store import Store, as_usd_loss, as_usd_profit


class SignedPnlTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'live.sqlite3'
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.close())
        self.login, self.server = '81230001', 'Synthetic'
        self.account = self.store.add_account('测试 A', r'C:\monitor-A\terminal64.exe', self.login, self.server, '50')

    def read(self, currency, raw, now, **margin):
        return self.store.sample(self.account, self.login, self.server, currency, raw, now, **margin)

    def row(self, key=None):
        return next(row for row in self.store.accounts() if row['id'] == (key or self.account))

    def downgrade_to_v5(self):
        self.store.close()
        with closing(sqlite3.connect(self.path)) as legacy:
            legacy.executescript('''ALTER TABLE deliveries DROP COLUMN title; DROP TABLE delivery_cooldowns; DROP TABLE delivery_destination_keys;
                DROP TRIGGER keep_delivery_history; DROP TRIGGER drop_finished_outbox; DROP TABLE delivery_history;
                ALTER TABLE accounts DROP COLUMN pnl_usd; PRAGMA user_version=5;''')

    def test_exact_signed_conversion_and_unchanged_loss_with_no_premature_rounding(self):
        cases = [('USD', '51.2000', '51.20', '0.00'), ('USC', 5120, '51.20', '0.00'),
                 ('usc ', -5120, '-51.20', '51.20'), ('USD', '-0.00000930', '-0.0000093', '0.0000093'),
                 ('USC', Decimal('0.00007'), '0.0000007', '0.00'), ('USC', '-4999.999', '-49.99999', '49.99999'),
                 ('USD', -0.0, '0.00', '0.00'), ('USC', '-0.000', '0.00', '0.00'),
                 ('USC', '123456789012345678901234567890123456789.98765',
                  '1234567890123456789012345678901234567.8998765', '0.00')]
        with localcontext() as decimal_context:
            decimal_context.prec = 5
            for currency, raw, pnl, loss in cases:
                with self.subTest(currency=currency, raw=raw):
                    self.assertEqual(as_usd_profit(currency, raw), pnl)
                    self.assertEqual(as_usd_loss(currency, raw), loss)
        for currency, raw in (('EUR', -50), ('ECN', 40), ('USD', 'NaN'), ('USC', 'Infinity'), ('USD', None)):
            with self.subTest(currency=currency, raw=raw), self.assertRaises(ValueError):
                as_usd_profit(currency, raw)

    def test_profit_loss_and_true_zero_survive_without_fabricating_a_breach(self):
        self.assertIsNone(self.row()['pnl_usd'])
        for stamp, raw, expected, expected_loss, crossed in (
                (100, '2499.90', '24.999', '0.00', False), (105, '-4999.999', '-49.99999', '49.99999', False),
                (110, '-5000', '-50.00', '50.00', True), (115, '20', '0.20', '0.00', False),
                (120, '-0.00', '0.00', '0.00', False)):
            self.assertTrue(self.read('USC', raw, stamp))
            row = self.row()
            self.assertEqual((row['pnl_usd'], row['loss'], row['breached'], row['last_ok']),
                             (expected, expected_loss, crossed, stamp))
            self.assertEqual(self.store._db.execute('SELECT typeof(pnl_usd) FROM accounts').fetchone()[0], 'text')

    def test_disconnection_mismatch_restart_and_bad_raw_preserve_latest_signed_value(self):
        self.read('USD', '7.125', 100, margin=5, margin_level='500')
        self.store.failure(self.account, 'offline', '连接中断', now=105)
        self.assertFalse(self.store.sample(self.account, '99999999', self.server, 'USC', '-10000', 110))
        self.assertEqual((self.row()['pnl_usd'], self.row()['last_ok'], self.row()['margin_level'], self.row()['health']),
                         ('7.125', 100, '500.00', 'mismatch'))
        self.store.close()
        self.store = Store(self.path)
        self.store.mark_waiting()
        self.assertEqual((self.row()['pnl_usd'], self.row()['last_ok']), ('7.125', 100))
        self.read('USD', 'NaN', 115, margin=1, margin_level='125.30')
        self.assertEqual((self.row()['pnl_usd'], self.row()['last_ok'], self.row()['margin_level']), ('7.125', 100, '125.30'))
        self.assertTrue(self.read('USC', '-0.50', 120))
        self.store.mark_waiting()
        self.assertEqual((self.row()['health'], self.row()['pnl_usd'], self.row()['last_ok']), ('waiting', '-0.005', 120))

    def test_foreign_currency_and_unbound_identity_never_make_up_usd_but_margin_still_evaluates(self):
        self.store.update_account(self.account, margin_threshold='150')
        self.assertFalse(self.store.sample(self.account, self.login, 'AnotherServer', 'USD', 0, 95))
        self.assertIsNone(self.row()['pnl_usd'])
        self.assertFalse(self.read('EUR', '89000', 100, margin=2, margin_level='140'))
        row = self.row()
        self.assertEqual((row['health'], row['pnl_usd'], row['last_ok'], row['margin_level'], row['margin_breached']),
                         ('unsupported', None, None, '140.00', True))
        self.read('USC', 500, 105)
        self.assertFalse(self.read('CNY', -99999, 110, margin=1, margin_level='460'))
        row = self.row()
        self.assertEqual((row['currency'], row['profit'], row['loss'], row['pnl_usd'], row['last_ok'], row['margin_breached']),
                         ('CNY', '-99999', '0.00', '5.00', 105, False))

    def test_switching_then_reattaching_identity_never_moves_signed_pnl_between_accounts(self):
        directory = r'C:\monitor-A\terminal64.exe'
        self.read('USC', '1001', 100)
        account_b = self.store.adopt_local(directory, '81230002', self.server, [directory])
        self.assertIsNone(self.row(account_b)['pnl_usd'])
        self.assertFalse(self.read('USD', 999, 101))
        self.store.sample(account_b, '81230002', self.server, 'USD', '-3.142', 105)
        self.assertEqual(self.store.adopt_local(directory, self.login, self.server, [directory]), self.account)
        self.assertEqual((self.row()['pnl_usd'], self.row(account_b)['pnl_usd']), ('10.01', '-3.142'))
        self.assertEqual((self.row()['last_ok'], self.row(account_b)['last_ok']), (100, 105))

    def test_v5_to_v6_backfills_only_provable_amounts_keeps_every_other_account_field_and_job(self):
        self.store.add_target('授权邮件', 'smtp', 'mail')
        self.store.update_account(self.account, target_ids=['mail'], margin_threshold='201.876')
        self.read('USC', '-5120.013', 100, margin=9, margin_level='200.25')
        history = self.store.history()
        self.assertTrue(self.row()['breached'] and self.row()['margin_breached'])
        known = {self.account: '-51.20013'}
        fixtures = [('USD', '10.317', '0.00', 0, 'ok', '10.317'), ('USC', '201', '0.00', 110, 'offline', '2.01'),
                    ('USD', '-0.00', '0.00', 111, 'waiting', '0.00'), ('USC', '-7.35', '0.0735', 112, 'mismatch', '-0.0735'),
                    ('EUR', '-999999', '2.01234', 113, 'unsupported', '-2.01234'), ('JPY', '700', '0.00', 114, 'offline', None),
                    ('EUR', '-5000', '0.00', None, 'unsupported', None), ('USD', '999', '0.00', None, 'waiting', None),
                    ('USD', 'NaN', '0.00', 115, 'offline', None), ('EUR', '900', '-1', 116, 'unsupported', None),
                    ('EUR', '900', '1e-342', 117, 'unsupported', '-0.' + '0' * 341 + '1')]
        for index, (currency, profit, loss, stamp, health, expected) in enumerate(fixtures):
            key = self.store.add_account('历史 ' + str(index), rf'C:\sim-{index}\terminal64.exe', str(900000 + index), self.server, '60')
            self.store._db.execute('UPDATE accounts SET currency=?,profit=?,loss=?,last_ok=?,health=? WHERE id=?',
                                   (currency, profit, loss, stamp, health, key))
            known[key] = expected
        others = [{field: value for field, value in row.items() if field != 'pnl_usd'} for row in self.store.accounts()]
        self.downgrade_to_v5()
        self.store = Store(self.path)
        self.assertEqual(self.store._db.execute('PRAGMA user_version').fetchone()[0], 11)
        self.assertEqual({row['id']: row['pnl_usd'] for row in self.store.accounts()}, known)
        self.assertEqual([{field: value for field, value in row.items() if field != 'pnl_usd'} for row in self.store.accounts()], others)
        self.assertEqual(self.store.history(), history)
        self.assertEqual(self.store.claim(100)['target_id'], 'mail')
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual({row['id']: row['pnl_usd'] for row in self.store.accounts()}, known)

    def test_v5_migration_error_rolls_back_column_version_and_existing_data(self):
        self.read('USC', 199, 105)
        self.downgrade_to_v5()
        with closing(sqlite3.connect(self.path)) as legacy:
            legacy.execute("CREATE TRIGGER fail_write BEFORE UPDATE ON accounts BEGIN SELECT RAISE(ABORT,'synthetic fault'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            Store(self.path)
        with closing(sqlite3.connect(self.path)) as legacy:
            self.assertEqual(legacy.execute('PRAGMA user_version').fetchone(), (5,))
            self.assertNotIn('pnl_usd', {column[1] for column in legacy.execute('PRAGMA table_info(accounts)')})
            self.assertEqual(legacy.execute('SELECT profit,last_ok FROM accounts').fetchone(), ('199', 105))
            legacy.execute('DROP TRIGGER fail_write')
        self.store = Store(self.path)
        self.assertEqual((self.row()['pnl_usd'], self.row()['loss']), ('1.99', '0.00'))


if __name__ == '__main__':
    unittest.main()
