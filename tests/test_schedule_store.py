"""Recurring windows, persisted risk state and the real SQLite outbox, with a local fake clock."""

from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from monitor.schedule import MonitorSchedule
from monitor.store import Store


def local(day, hour, minute=0, second=0):
    return datetime(2026, 1, day, hour, minute, second).timestamp()


DAY = MonitorSchedule('daily', '09:00', '18:00')
NIGHT = MonitorSchedule('daily', '21:30', '05:30')


class LocalTimeTests(unittest.TestCase):
    def test_strict_clock_and_explicit_all_day(self):
        self.assertEqual(MonitorSchedule().mode, 'all_day')
        for values in [('all-day', '09:00', '18:00'), ('daily', '09:00', '09:00'),
                       ('daily', '9:00', '18:00'), ('daily', '24:00', '18:00'), ('daily', '12:60', '18:00'),
                       ('daily', '０９:００', '18:00'), ('daily', '09:00', None), ('all_day', '09:00 ', '18:00')]:
            with self.subTest(values=values), self.assertRaises(ValueError):
                MonitorSchedule(*values)
        always = MonitorSchedule('all_day', '09:00', '09:00')
        self.assertEqual(always.session_at(local(1, 0)), always.session_at(local(31, 23, 59, 59)))

    def test_exact_edges_and_sleep_to_new_day(self):
        self.assertFalse(DAY.active_at(local(2, 9) - 0.001))
        self.assertTrue(DAY.active_at(local(2, 9)))
        self.assertEqual(DAY.session_at(local(2, 18) - 0.001), DAY.session_at(local(2, 9)))
        self.assertIsNone(DAY.session_at(local(2, 18)))
        self.assertNotEqual(DAY.session_at(local(3, 9)), DAY.session_at(local(2, 9)))

    def test_midnight_and_year_change_share_the_start_date(self):
        start = datetime(2025, 12, 31, 21, 30).timestamp()
        self.assertFalse(NIGHT.active_at(start - 0.001))
        self.assertEqual(NIGHT.session_at(start), NIGHT.session_at(local(1, 0)))
        self.assertEqual(NIGHT.session_at(start), NIGHT.session_at(local(1, 5, 29, 59)))
        self.assertFalse(NIGHT.active_at(local(1, 5, 30)))
        self.assertNotEqual(NIGHT.session_at(start), NIGHT.session_at(local(1, 21, 30)))


class ScheduleStoreTests(unittest.TestCase):
    terminal = r'C:\synthetic-schedule\terminal64.exe'
    login = '70001342'
    server = 'Offline-Fixture'

    def setUp(self):
        self.now = local(3, 12)
        self.enterContext(patch('time.time', new=lambda: self.now))
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.database = Path(directory) / 'test-only.sqlite3'
        self.store = Store(self.database)
        self.addCleanup(lambda: self.store.close())
        self.account = self.store.add_account('测试账户甲', self.terminal, self.login, self.server, '50', margin_threshold='100')

    def reopen(self):
        self.store.close()
        self.store = Store(self.database)
        self.store.mark_waiting()

    def routes(self, *kinds):
        for index, kind in enumerate(kinds):
            self.store.add_target('合成目标' + str(index), kind, kind)
        self.store.update_account(self.account, target_ids=kinds)

    def sample(self, profit=-60, level=500, **kwargs):
        return self.store.sample(self.account, self.login, self.server, 'USD', profit, margin=1, margin_level=level, **kwargs)

    def account_row(self):
        return next(row for row in self.store.accounts() if row['id'] == self.account)

    def jobs(self):
        return [dict(row) for row in self.store._db.execute('SELECT id,category,state,due,result FROM deliveries ORDER BY id')]

    def test_v9_default_migration_preserves_pending_job_and_latch(self):
        self.routes('smtp')
        self.sample()
        self.assertEqual(self.store.schedule_snapshot(), ('all_day', 0))
        self.store._db.executescript('''DROP TRIGGER finish_manual_batch; DROP INDEX open_manual_batch; DROP TABLE manual_test_dispatches;
            ALTER TABLE deliveries DROP COLUMN retry_anchor; DROP TABLE delivery_cooldowns;
            CREATE TABLE delivery_cooldowns(route_key TEXT NOT NULL,family TEXT NOT NULL,account_key TEXT NOT NULL,
            category TEXT NOT NULL,until REAL NOT NULL,owner INTEGER NOT NULL,
            PRIMARY KEY(route_key,family,account_key,category)) WITHOUT ROWID; PRAGMA user_version=9;''')
        self.reopen()
        self.assertEqual(self.store._db.execute('PRAGMA user_version').fetchone()[0], 12)
        self.assertEqual(self.store.schedule(), MonitorSchedule())
        self.assertTrue(self.account_row()['breached'])
        self.assertEqual(self.account_row()['target_ids'], ['smtp'])
        self.assertEqual(self.store.claim()['target_id'], 'smtp')
        self.sample()
        self.assertEqual(len(self.jobs()), 1)

    def test_persisted_epochs_and_no_writer_lock_on_steady_reads(self):
        self.store.set_schedule(DAY)
        initial = self.store.schedule_snapshot()
        self.assertEqual(initial[0], DAY.session_at(self.now))
        self.store.set_schedule(DAY)
        self.reopen()
        self.assertEqual(self.store.schedule_snapshot(), initial)
        self.assertEqual(self.store.schedule(), DAY)
        timeout = self.store._db.execute('PRAGMA busy_timeout').fetchone()[0]
        with closing(sqlite3.connect(self.database)) as writer:
            writer.execute('BEGIN IMMEDIATE')
            self.assertEqual(self.store.schedule_snapshot(), initial)
            for operation in (lambda: self.store.set_schedule(NIGHT), lambda: self.store.sync_schedule(local(3, 19))):
                started = time.monotonic()
                with self.assertRaises(sqlite3.OperationalError):
                    operation()
                self.assertLess(time.monotonic() - started, 2)
                self.assertEqual(self.store._db.execute('PRAGMA busy_timeout').fetchone()[0], timeout)
        self.store.set_schedule(NIGHT)
        self.assertEqual(self.store.schedule_snapshot(), (None, initial[1] + 1))
        self.store.set_schedule(DAY)
        self.assertEqual(self.store.schedule_snapshot(), (initial[0], initial[1] + 2))

    def test_pause_drops_samples_failure_mismatch_and_adoption_without_zeroing_values(self):
        self.store.set_schedule(DAY)
        self.routes('smtp')
        self.sample(-63, 99)
        previous = self.account_row()
        self.now = local(3, 18)
        self.assertFalse(self.sample(10, 900))
        self.assertFalse(self.store.sample(self.account, '77777', 'Other', 'USD', 0, margin=0))
        self.assertFalse(self.store.sample(self.account, self.login, self.server, 'EUR', 0, margin=0))
        self.store.failure(self.account, 'offline', 'synthetic failure')
        self.store.failure(self.account, 'mismatch', 'synthetic identity change')
        self.assertIsNone(self.store.adopt_local(self.terminal, '77777', self.server, [self.terminal]))
        paused = self.account_row()
        for field in ('pnl_usd', 'currency', 'profit', 'loss', 'last_ok', 'last_seen', 'margin_level',
                      'margin_last_ok', 'breached', 'margin_breached', 'attached', 'target_ids'):
            self.assertEqual(paused[field], previous[field], field)
        self.assertEqual((paused['health'], paused['margin_state']), ('waiting', 'stale'))
        self.assertEqual(len(self.store.accounts()), 1)
        self.assertEqual([(job['category'], job['state']) for job in self.jobs()], [('loss', 'cancelled'), ('margin', 'cancelled')])
        self.now = local(4, 9)
        self.assertFalse(self.sample(0, 500, now=local(3, 17, 59)))
        self.assertIsNone(self.store.adopt_local(self.terminal, '77777', self.server, [self.terminal], observed_at=local(3, 17)))
        self.store.failure(self.account, 'mismatch', 'late result', now=local(3, 17))
        self.assertTrue(self.account_row()['attached'])
        self.assertTrue(self.sample(-63, 99))
        self.assertEqual(len(self.jobs()), 2)
        self.assertTrue(self.sample(0, 200))
        self.assertFalse(self.account_row()['breached'])
        self.assertFalse(self.account_row()['margin_breached'])
        self.assertTrue(self.sample(-63, 99))
        self.assertEqual([job['state'] for job in self.jobs()], ['cancelled', 'cancelled', 'pending', 'pending'])

    def test_outage_stays_latched_while_paused_and_first_new_valid_sample_rearms(self):
        self.store.set_schedule(DAY)
        self.routes('smtp')
        self.sample(0, 150)
        self.store.failure(self.account, 'offline', 'terminal unavailable')
        self.now = local(3, 19)
        self.assertFalse(self.sample(0, 200))
        self.assertEqual(self.account_row()['health'], 'offline')
        self.now = local(4, 9)
        self.reopen()
        self.store.failure(self.account, 'offline', 'terminal still unavailable')
        self.assertEqual(len(self.jobs()), 1)
        self.assertTrue(self.sample(0, 200))
        self.store.failure(self.account, 'offline', 'new outage')
        self.assertEqual([(job['category'], job['state']) for job in self.jobs()], [('outage', 'cancelled'), ('outage', 'pending')])

    def test_invalid_currency_keeps_last_margin_breach_and_no_margin_only_resets_while_active(self):
        self.store.set_schedule(DAY)
        self.routes('smtp')
        self.assertFalse(self.store.sample(self.account, self.login, self.server, 'EUR', -500, margin=1, margin_level=40))
        self.assertTrue(self.account_row()['margin_breached'])
        self.now = local(3, 22)
        self.assertFalse(self.store.sample(self.account, self.login, self.server, 'EUR', 0, margin=0))
        paused = self.account_row()
        self.assertEqual((paused['margin_breached'], paused['margin_state'], paused['margin_level']), (True, 'stale', '40.00'))
        self.now = local(4, 9)
        self.assertFalse(self.store.sample(self.account, self.login, self.server, 'EUR', 0, margin=0))
        self.assertEqual((self.account_row()['margin_breached'], self.account_row()['margin_state']), (False, 'no_margin'))

    def test_outside_threshold_edits_and_new_route_wait_for_a_fresh_sample(self):
        self.store.set_schedule(DAY)
        self.sample(-55, 110)
        self.assertEqual([(job['category'], job['state']) for job in self.jobs()], [('loss', 'local')])
        self.now = local(3, 18)
        self.routes('smtp')
        self.store.update_account(self.account, threshold=51, margin_threshold=120, enabled=True)
        self.assertTrue(self.account_row()['breached'])
        self.assertFalse(self.account_row()['margin_breached'])
        self.assertEqual(len(self.jobs()), 1)
        self.now = local(4, 9)
        self.store.update_account(self.account, threshold=52)
        self.assertEqual(len(self.jobs()), 1)
        self.assertTrue(self.sample(-54, 119))
        self.assertEqual([(job['category'], job['state']) for job in self.jobs()], [('loss', 'local'), ('loss', 'pending'), ('margin', 'pending')])
        self.assertEqual(self.store.history()[1]['actual'], '54.00')

    def test_jump_while_claimed_pending_retry_and_sending_does_not_replay(self):
        self.store.set_schedule(DAY)
        self.routes('smtp', 'webhook', 'spug_xsend', 'qq')
        self.sample()
        jobs = {job['target_id']: job for job in (self.store.claim() for _ in range(4))}
        self.assertTrue(self.store.authorized(jobs['smtp']['id']))
        self.store.finish(jobs['smtp']['id'], '临时失败')
        self.assertTrue(self.store.authorized(jobs['spug_xsend']['id']))
        self.assertTrue(self.store.preflight_qq(jobs['qq']['id']))
        self.now = local(4, 12)
        self.assertFalse(self.store.authorized(jobs['qq']['id']))
        self.assertFalse(self.store.xsend_still_authorized(jobs['spug_xsend']['id'], 'spug_xsend'))
        self.reopen()
        self.assertIsNone(self.store.claim())
        self.assertCountEqual([job['state'] for job in self.jobs()], ['cancelled', 'cancelled', 'cancelled', 'unknown'])
        self.sample()
        self.assertIsNone(self.store.claim())

    def test_claim_as_first_operation_after_sleep_overnight_preserves_only_same_window(self):
        self.now = local(3, 22)
        self.store.set_schedule(NIGHT)
        self.routes('smtp', 'webhook')
        self.sample()
        epoch = self.store.schedule_snapshot()[1]
        self.now = local(4, 2)
        self.assertEqual(self.store.schedule_snapshot()[1], epoch)
        first = self.store.claim()
        self.assertTrue(self.store.authorized(first['id']))
        self.store.finish(first['id'])
        self.now = local(4, 23)
        self.assertIsNone(self.store.claim())
        self.assertEqual([job['state'] for job in self.jobs()], ['sent', 'cancelled'])
        self.assertTrue(self.account_row()['breached'])

    def test_startup_as_first_operation_tomorrow_does_not_requeue_old_claim(self):
        self.store.set_schedule(DAY)
        self.routes('smtp')
        self.sample()
        self.assertIsNotNone(self.store.claim())
        self.now = local(4, 12)
        self.reopen()
        self.assertIsNone(self.store.claim())
        self.assertEqual(self.jobs()[0]['state'], 'cancelled')

    def test_retry_due_exactly_at_close_cancelled_and_manual_retry_can_cross(self):
        self.now = local(3, 17, 55)
        self.store.set_schedule(DAY)
        self.routes('smtp')
        self.sample()
        automatic = self.store.claim()
        self.assertTrue(self.store.authorized(automatic['id']))
        self.store.finish(automatic['id'], '邮件暂时失败')
        self.assertEqual(self.jobs()[0]['state'], 'cancelled')
        self.assertIn('超出本监控时段', self.jobs()[0]['result'])
        self.store.queue_test(target_id='smtp')
        manual = self.store.claim()
        self.assertTrue(self.store.authorized(manual['id']))
        self.store.finish(manual['id'], '邮件暂时失败')
        self.assertEqual(self.jobs()[1]['due'], local(3, 18))
        self.now = local(3, 18)
        self.assertEqual(self.store.claim()['id'], manual['id'])
        self.assertTrue(self.store.authorized(manual['id']))
        self.store.finish(manual['id'])
        self.assertEqual(self.jobs()[1]['state'], 'sent')

    def test_retry_one_second_before_close_is_sent_and_never_duplicates(self):
        self.now = local(3, 17, 54, 59)
        self.store.set_schedule(DAY)
        self.routes('smtp')
        self.sample()
        job = self.store.claim()
        self.assertTrue(self.store.authorized(job['id']))
        self.store.finish(job['id'], '邮件暂时失败')
        self.now += 300
        self.assertEqual(self.store.claim()['id'], job['id'])
        self.assertTrue(self.store.authorized(job['id']))
        self.now += 1
        self.store.finish(job['id'])
        self.assertEqual(self.jobs()[0]['state'], 'sent')
        self.assertIsNone(self.store.claim())

    def test_configuration_overlap_keeps_pending_claimed_and_sending_not_pre_edit_samples(self):
        self.routes('smtp', 'webhook', 'spug_xsend')
        self.sample(-55)
        by_target = {row['target_id']: row['id'] for row in self.store._db.execute('SELECT id,target_id FROM deliveries')}
        claimed_ids = [self.store.claim()['id'], self.store.claim()['id']]
        self.assertIn(by_target['spug_xsend'], claimed_ids)
        self.assertTrue(self.store.authorized(by_target['spug_xsend'], 'spug_xsend'))
        self.now += 60
        self.store.set_schedule(DAY)
        self.assertTrue(self.store.xsend_still_authorized(by_target['spug_xsend'], 'spug_xsend'))
        self.assertFalse(self.sample(0, 500, now=self.now - 30))
        self.assertEqual(self.account_row()['health'], 'waiting')
        self.assertTrue(self.account_row()['breached'])
        pending = self.store.claim()
        self.assertNotIn(pending['id'], claimed_ids)
        for target in ('smtp', 'webhook'):
            self.assertTrue(self.store.authorized(by_target[target], target))
            self.store.finish(by_target[target])
        self.assertCountEqual([job['state'] for job in self.jobs()], ['sent', 'sent', 'sending'])
        self.assertTrue(self.sample(-55))
        self.assertEqual(len(self.jobs()), 3)

    def test_shrink_active_window_filters_by_event_and_retry_due(self):
        self.now = local(3, 8)
        self.routes('smtp')
        self.sample()
        self.now = local(3, 12)
        self.store.set_schedule(DAY)
        self.assertIsNone(self.store.claim())
        self.assertEqual(self.jobs()[0]['state'], 'cancelled')
        self.assertTrue(self.sample(0))
        self.assertTrue(self.sample(-60))
        current = self.store.claim()
        self.assertTrue(self.store.authorized(current['id']))
        self.store.finish(current['id'], '邮件暂时失败')
        self.now += 60
        self.store.set_schedule(MonitorSchedule('daily', '11:00', '12:05'))
        self.assertEqual(self.jobs()[-1]['state'], 'cancelled')

    def test_after_sleep_edit_to_all_day_cannot_rescue_old_job(self):
        self.store.set_schedule(DAY)
        self.routes('smtp')
        self.sample()
        self.now = local(4, 12)
        self.store.set_schedule(MonitorSchedule())
        self.assertIsNone(self.store.claim())
        self.assertEqual(self.jobs()[0]['state'], 'cancelled')

    def test_same_target_cooldown_survives_close_and_reopen_while_manual_qq_works(self):
        self.store.set_schedule(DAY)
        self.routes('smtp', 'qq')
        self.sample()
        for _ in range(2):
            job = self.store.claim()
            self.assertTrue(self.store.authorized(job['id']))
            self.store.finish(job['id'])
        self.now += 45
        self.store.set_schedule(NIGHT)
        self.assertEqual(self.store.queue_qq_test(self.account), 1)
        manual = self.store.claim()
        self.assertTrue(self.store.preflight_qq(manual['id']))
        self.assertTrue(self.store.authorized(manual['id']))
        self.store.finish(manual['id'])
        self.now += 45
        self.store.set_schedule(DAY)
        self.sample(0)
        self.sample(-55)
        self.assertIsNone(self.store.claim())
        self.assertCountEqual([job['state'] for job in self.jobs()], ['sent', 'sent', 'sent', 'suppressed', 'suppressed'])

    def test_migration_import_atomicity_and_old_files_keep_existing_schedule(self):
        self.store.set_schedule(DAY)
        self.routes('smtp')
        self.sample()
        defaults = {'threshold': '91.00', 'margin_threshold': '98'}
        targets = [{'id': 'mine', 'name': '本机新目标', 'kind': 'webhook'}]
        before = self.store.schedule_snapshot()
        self.store._db.execute("""CREATE TRIGGER reject_window BEFORE UPDATE OF value ON meta
            WHEN OLD.key='monitor_schedule' BEGIN SELECT RAISE(ABORT,'fixture rollback'); END;""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.import_notification_settings(targets, defaults, schedule=NIGHT)
        self.store._db.execute('DROP TRIGGER reject_window')
        self.assertEqual(self.jobs()[0]['state'], 'pending')
        self.assertEqual(self.account_row()['health'], 'ok')
        self.assertEqual(self.store.defaults()['threshold'], '50.00')
        self.assertEqual(self.store.schedule_snapshot(), before)
        self.assertFalse(self.store.target_key_used('mine'))
        with self.assertRaises(ValueError):
            self.store.import_notification_settings(targets, defaults, schedule={'mode': 'daily'})
        self.assertFalse(self.store.target_key_used('mine'))
        self.store.import_notification_settings(targets, defaults)
        self.assertEqual(self.store.schedule_snapshot(), before)
        self.assertEqual(self.store.defaults()['threshold'], '91.00')
        self.store.import_notification_settings([], defaults, schedule=NIGHT)
        self.assertEqual(self.store.schedule_snapshot(), (None, before[1] + 1))
        self.assertEqual(self.account_row()['target_ids'], ['smtp'])
        self.assertEqual(self.jobs()[0]['state'], 'cancelled')

    def test_corrupt_schedule_fails_closed_without_echoing_raw_content(self):
        self.store._db.execute("INSERT INTO meta(key,value) VALUES('monitor_schedule',?)",
                               ('["daily","09:00","18:00","bogus-private-value",1,1]',))
        for action in (self.store.schedule, self.store.sync_schedule, self.sample, self.store.claim):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, '监控时段记录损坏') as error:
                action()
            self.assertNotIn('bogus-private-value', str(error.exception))
        self.assertIsNone(self.account_row()['last_ok'])
