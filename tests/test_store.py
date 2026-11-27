import concurrent.futures
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from monitor.store import Store, as_usd_loss, normalize_login, normalize_name, normalize_threshold


class MoneyTests(unittest.TestCase):
    def test_conversion_keeps_subcent_precision_and_ignores_account_labels(self):
        for currency, profit, expected in (
            ("USD", -51.20, "51.20"), ("USC", -5120, "51.20"), ("USC", "-4999", "49.99"),
            ("USC", -5000, "50.00"), ("USC", "-4999.99", "49.9999"),
            ("USD", "-0.001", "0.001"), ("USC", 2600, "0.00"), ("USD", -0.0, "0.00"),
        ):
            with self.subTest(currency=currency, profit=profit):
                self.assertEqual(as_usd_loss(currency, profit), expected)
        for currency in ("EUR", "ECN", "", "CENTS", None):
            with self.subTest(currency=currency), self.assertRaises(ValueError):
                as_usd_loss(currency, -100)

    def test_invalid_profit_does_not_silently_become_zero(self):
        for value in (None, "", "NaN", float("-inf"), "1e99999999", "-1e-999999", "invalid"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                as_usd_loss("USD", value)

    def test_threshold_and_identity_validation(self):
        for text, normalized in (("50", "50.00"), (Decimal("0.010"), "0.01"),
                                 ("9999999999999999.99", "9999999999999999.99")):
            self.assertEqual(normalize_threshold(text), normalized)
        for text in ("0", "-1", "NaN", "Inf", "1e2", "50.009", "10000000000000000", "50\n25", "五十"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                normalize_threshold(text)
        for value in (0, "00", "123\n456", "０１１", "1.0"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_login(value)
        for value in ("", "跨\n行", "\u202e正文"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_name(value)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "state.sqlite3"
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.close())
        self.login = "800001234"
        self.server = "VT-Synthetic"
        self.account = self.store.add_account("账户甲", self.root / "alpha" / "terminal64.exe",
                                              self.login, self.server, "50")

    def destinations(self, *kinds):
        targets = [self.store.add_target("授权 " + kind, kind, kind + "01") for kind in kinds]
        self.store.update_account(self.account, target_ids=targets)
        return targets

    def read(self, raw_profit, code="USC", now=100):
        return self.store.sample(self.account, self.login, self.server, code, raw_profit, now=now)

    def row(self):
        return next(row for row in self.store.accounts() if row["id"] == self.account)

    def restart(self):
        self.store.close()
        self.store = Store(self.path)
        self.store.mark_waiting()

    def test_first_valid_reading_exactly_on_line_and_repeated_crossings(self):
        self.destinations("feishu")
        self.read(-5000)
        self.assertTrue(self.row()["breached"])
        self.assertEqual(self.row()["loss"], "50.00")
        self.read(-5120, now=105)
        self.assertEqual(self.row()["loss"], "51.20")
        self.assertEqual(len(self.store.history()), 1)
        for amount in (-4999.99, -4999, 100, 0):
            self.read(amount, now=110)
            self.assertFalse(self.row()["breached"])
        self.assertEqual(len(self.store.history()), 1)
        self.read(-52, code="USD", now=115)
        self.assertEqual(len(self.store.history()), 2)
        self.assertEqual(self.store.history()[0]["actual"], "52.00")

    def test_notifies_from_first_valid_usd_sample_and_not_from_profit(self):
        self.destinations("smtp")
        self.read(9524, code="USD")
        self.assertEqual(self.row()["loss"], "0.00")
        self.assertIsNone(self.store.claim(105))
        self.read(-51.20, code="USD", now=110)
        self.assertIsNotNone(self.store.claim(110))

    def test_outages_are_separate_not_recovery_including_across_restart(self):
        self.destinations("smtp")
        self.read(-5120)
        self.store.failure(self.account, "offline", "无连接", 105)
        self.store.failure(self.account, "offline", "工作进程超时", 110)
        self.assertEqual((self.row()["health"], self.row()["last_ok"], self.row()["loss"], self.row()["breached"]),
                         ("offline", 100, "51.20", True))
        self.restart()
        self.store.failure(self.account, "offline", "仍无连接", 111)
        self.read(-5100, now=115)
        self.assertEqual(len(self.store.history()), 2)
        outage = next(row for row in self.store.history() if "数据中断" in row["reason"])
        self.assertIsNone(outage["actual"])
        self.assertIsNone(outage["threshold"])
        self.store.failure(self.account, "offline", "又一次中断", 120)
        self.assertEqual(len(self.store.history()), 3)
        self.read(50, now=125)
        self.assertFalse(self.row()["breached"])

    def test_delayed_outage_message_reports_detection_time_even_after_recovery(self):
        self.destinations("smtp")
        self.store.failure(self.account, "offline", "连接断开", now=101)
        first = self.store.claim(101)
        self.assertTrue(self.store.authorized(first["id"], now=101))
        self.store.finish(first["id"], error="连接失败", now=101)
        self.read(100, now=104)
        self.assertIsNone(self.store.claim(400))
        retry = self.store.claim(401)
        self.assertEqual(self.row()["health"], "ok")
        self.assertIn(datetime.fromtimestamp(101).strftime("%Y-%m-%d %H:%M:%S"), retry["text"])
        self.assertIn("检测时间", retry["text"])
        self.assertNotIn("当前数据不可用", retry["text"])

    def test_restart_mid_breach_preserves_latch_and_shows_waiting_not_live(self):
        self.destinations("smtp")
        self.read(-5120)
        job = self.store.claim(100)
        self.assertTrue(self.store.authorized(job["id"], now=100))
        self.store.finish(job["id"], now=101)
        self.restart()
        self.assertEqual((self.row()["health"], self.row()["loss"], self.row()["last_ok"]), ("waiting", "51.20", 100))
        self.read(-6000, now=105)
        self.assertEqual(len(self.store.history()), 1)
        self.assertIsNone(self.store.claim(105))
        self.read(-4900, now=110)
        self.read(-5000, now=400)
        self.assertIsNotNone(self.store.claim(400))

    def test_foreign_account_or_server_cannot_overwrite_any_reading(self):
        self.destinations("feishu")
        self.read(-5120)
        for login, server in (("987654321", self.server), (self.login, self.server.lower())):
            self.assertFalse(self.store.sample(self.account, login, server, "EUR", 5000000, 105))
            self.assertEqual((self.row()["currency"], self.row()["profit"], self.row()["last_ok"], self.row()["loss"]),
                             ("USC", "-5120", 100, "51.20"))
            self.assertEqual((self.row()["health"], self.row()["breached"]), ("mismatch", True))
        self.store.failure(self.account, "offline", "例行重连", 108)
        self.restart()
        self.assertEqual(self.row()["health"], "mismatch")
        self.read(-5100, now=110)
        self.assertEqual(len(self.store.history()), 2)
        self.assertEqual(self.row()["health"], "ok")

    def test_unsupported_or_invalid_values_never_turn_last_loss_to_zero(self):
        self.read(-500, "EUR")
        self.assertEqual(("unsupported", None, None), (self.row()["health"], self.row()["loss"], self.row()["last_ok"]))
        self.read(-501, "EUR")
        self.assertEqual(len(self.store.history()), 1)
        self.read(-5120, now=105)
        self.assertFalse(self.read(10000, "GBP", now=110))
        self.assertEqual((self.row()["currency"], self.row()["health"], self.row()["last_ok"], self.row()["loss"]),
                         ("GBP", "unsupported", 105, "51.20"))
        self.assertTrue(self.row()["breached"])
        self.read("NaN", now=115)
        self.assertEqual(self.row()["health"], "offline")
        self.assertTrue(self.row()["breached"])
        self.assertEqual(self.row()["last_ok"], 105)

    def test_threshold_edit_uses_latest_valid_value_but_never_reassures_from_stale_data(self):
        self.destinations("feishu")
        self.read(-4500)
        self.store.update_account(self.account, threshold="45")
        self.assertTrue(self.row()["breached"])
        self.assertEqual(len(self.store.history()), 1)
        self.store.update_account(self.account, threshold="44")
        self.assertEqual(len(self.store.history()), 1)
        self.store.failure(self.account, "offline", "连接中断", 101)
        self.store.update_account(self.account, threshold="60")
        self.assertTrue(self.row()["breached"])
        self.read(-4500, now=105)
        self.assertFalse(self.row()["breached"])
        self.store.update_account(self.account, threshold="45")
        self.assertEqual(len([row for row in self.store.history() if "浮亏" in row["reason"]]), 2)

    def test_terminal_alias_and_duplicate_identity_rejected(self):
        other = self.root / "alpha" / "sub" / ".." / "TERMINAL64.EXE"
        with self.assertRaisesRegex(ValueError, "已经绑定"):
            self.store.add_account("另一份", other, "800002222", self.server, 10)
        with self.assertRaisesRegex(ValueError, "已经添加"):
            self.store.add_account("同账户", self.root / "beta" / "terminal64.exe", self.login, self.server, 10)

    def test_rejects_duplicate_account_names_or_colliding_redacted_notification_names(self):
        with self.assertRaisesRegex(ValueError, "不同的备注"):
            self.store.add_account("账户甲", self.root / "beta" / "terminal64.exe", "910001111", self.server, 50)
        self.store.add_account("A-800009999", self.root / "beta" / "terminal64.exe", "800009999", self.server, 50)
        with self.assertRaisesRegex(ValueError, "不同的备注"):
            self.store.add_account("a-900009999", self.root / "gamma" / "terminal64.exe", "900009999", self.server, 50)
        self.assertEqual(len(self.store.accounts()), 2)

    def test_unrecognized_file_is_refused_without_import_or_changes(self):
        foreign = self.root / 'foreign.sqlite3'
        with closing(sqlite3.connect(foreign)) as db:
            db.execute('CREATE TABLE other_data(value TEXT)')
            db.execute("INSERT INTO other_data VALUES('unrelated')")
            db.commit()
        with self.assertRaisesRegex(ValueError, '未导入'):
            Store(foreign)
        with closing(sqlite3.connect(foreign)) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [('other_data',)])
            self.assertEqual(db.execute('SELECT * FROM other_data').fetchone(), ('unrelated',))

    def test_no_default_recipient_late_authorization_only_sends_latest_once(self):
        self.assertEqual(self.row()["target_ids"], [])
        target = self.store.add_target("已授权", "feishu", "feishu1")
        self.read(-5120)
        self.assertIn("未分配", self.store.history()[0]["result"])
        self.read(-6000, now=105)
        self.store.update_account(self.account, target_ids=[target])
        job = self.store.claim()
        self.assertEqual(job["target_id"], target)
        self.assertIn("持续超线", self.store.history()[0]["reason"])
        self.assertNotIn("持续超线", job["text"])
        self.assertIn("60.00", job["text"])
        self.assertNotIn("51.20", job["text"])
        self.assertTrue(self.store.authorized(job["id"]))
        self.store.finish(job["id"])
        another = self.store.add_target("另一组", "smtp", "other")
        self.store.update_account(self.account, target_ids=[target, another])
        self.read(-6500, now=110)
        self.assertIsNone(self.store.claim())
        self.assertEqual(len(self.store.history()), 2)

    def test_enable_notifications_after_outage_only_sends_if_still_current(self):
        self.destinations("feishu")
        self.store.update_account(self.account, enabled=False)
        self.read(-5000)
        self.store.failure(self.account, "offline", "中断", 101)
        self.store.update_account(self.account, enabled=True)
        self.assertIsNone(self.store.claim())
        self.read(-4200, now=105)
        self.assertIsNone(self.store.claim())
        self.store.update_account(self.account, enabled=False)
        self.read(-5500, now=110)
        self.read(-6000, now=115)
        self.store.update_account(self.account, enabled=True)
        job = self.store.claim()
        self.assertIn("60.00", job["text"])
        self.assertIn("持续超线", self.store.history()[0]["reason"])
        self.assertNotIn("持续超线", job["text"])

    def test_routing_and_disconnection_do_not_cross_accounts(self):
        self.destinations("feishu")
        beta = self.store.add_account("账户乙", self.root / "beta" / "terminal64.exe", "900001234", self.server, 1)
        self.store.add_target("乙的邮箱", "smtp", "beta-mail")
        self.store.update_account(beta, target_ids=["beta-mail"])
        self.read(-6000)
        self.store.failure(self.account, "offline", "中断", 101)
        self.store.sample(beta, "900001234", self.server, "USD", -1, now=102)
        self.store.sample(beta, "900001234", self.server, "USD", 1, now=107)
        for expected_target, ours, others in (("feishu01", self.login, '900001234'), ("beta-mail", '900001234', self.login)):
            job = self.store.claim(110)
            self.assertEqual(job["target_id"], expected_target)
            for alias in ('账户备注', '账户甲', '账户乙'):
                self.assertNotIn(alias, job['text'])
            self.assertIn('MT5 账号：' + ours, job['text'])
            self.assertIn('MT5 服务器：' + self.server, job['text'])
            self.assertNotIn(others, job['text'])
            self.assertTrue(self.store.authorized(job["id"], now=110))
            self.store.finish(job["id"], now=110)
        self.assertIsNone(self.store.claim())
        outage, = [item for item in self.store.history() if '中断' in item['reason']]
        self.assertIn('不补发', outage['result'])
        self.assertEqual(self.row()["health"], "offline")
        self.assertEqual(next(row for row in self.store.accounts() if row["id"] == beta)["last_ok"], 107)

    def test_cancels_prepared_and_pending_jobs_immediately_on_revocation(self):
        first, second = self.destinations("feishu", "smtp")
        self.read(-5000)
        job = self.store.claim()
        self.assertEqual(job["target_id"], first)
        self.store.update_account(self.account, target_ids=[second])
        self.store.update_account(self.account, target_ids=[first, second])
        self.assertFalse(self.store.authorized(job["id"]))
        self.store.remove_target(second)
        self.assertEqual(self.row()["target_ids"], [first])
        self.assertIsNone(self.store.claim())
        self.assertTrue(all("取消" in row["result"] for row in self.store.history()))

    def test_revoking_inflight_job_does_not_resend_after_later_new_authorization(self):
        target, = self.destinations("smtp")
        self.read(-5000)
        job = self.store.claim()
        self.assertTrue(self.store.authorized(job["id"]))
        self.store.update_account(self.account, target_ids=[])
        self.store.update_account(self.account, target_ids=[target])
        self.store.finish(job["id"], "连接失败", now=105)
        self.assertIn("授权已变更", self.store.history()[0]["result"])
        self.assertIsNone(self.store.claim())

    def test_removal_preserves_history_without_inheriting_authorization(self):
        self.destinations("smtp")
        self.read(-5100)
        self.store.remove_account(self.account)
        self.assertFalse(self.store.sample(self.account, self.login, self.server, "USD", -5))
        self.assertEqual(self.store.accounts(), [])
        self.assertIn("已取消", self.store.history()[0]["result"])
        self.assertIsNone(self.store.claim())
        self.account = self.store.add_account("重新核对", self.root / "alpha" / "terminal64.exe", self.login, self.server, 50)
        self.assertEqual(self.row()["target_ids"], [])
        self.assertIsNone(self.row()["loss"])

    def test_channel_partial_failure_only_retries_failed_channel_with_limit(self):
        self.destinations("feishu", "smtp")
        self.read(-5120)
        for expected_kind in ("feishu", "smtp"):
            job = self.store.claim(100)
            self.assertEqual(job["kind"], expected_kind)
            self.assertTrue(self.store.authorized(job["id"], now=100))
            self.store.finish(job["id"], None if expected_kind == "feishu" else "连接失败", now=100)
        self.assertIsNone(self.store.claim(399.99))
        for timestamp in (400, 700):
            job = self.store.claim(timestamp)
            self.assertEqual(job["kind"], "smtp")
            self.assertTrue(self.store.authorized(job["id"], now=timestamp))
            self.store.finish(job["id"], "连接失败", now=timestamp)
            self.assertIsNone(self.store.claim(timestamp + 299))
        self.assertIsNone(self.store.claim())
        self.assertEqual(len(self.store.history()), 2)
        for item in self.store.history():
            self.assertIn("第 1 次" if "飞书" in item["channel"] else "已尝试 3 次", item["result"])

    def test_retry_can_succeed_after_restart_without_creating_second_event(self):
        self.destinations("smtp")
        self.read(-5000)
        job = self.store.claim(100)
        self.store.finish(job["id"], "凭据不可用", now=100)
        self.restart()
        self.read(-6600, now=105)
        self.assertIsNone(self.store.claim(399))
        retry = self.store.claim(400)
        self.assertEqual(retry["id"], job["id"])
        self.assertTrue(self.store.authorized(retry["id"], now=400))
        self.store.finish(retry["id"], now=400)
        self.assertEqual(len(self.store.history()), 1)
        self.assertIn("第 2 次", self.store.history()[0]["result"])

    def test_interrupted_before_network_retries_but_during_network_is_unknown(self):
        self.destinations("smtp")
        self.read(-5000)
        claimed = self.store.claim(101)
        self.restart()
        after_restart = self.store.claim(102)
        self.assertEqual(after_restart["id"], claimed["id"])
        self.assertTrue(self.store.authorized(after_restart["id"]))
        self.restart()
        self.assertIn("结果未知", self.store.history()[0]["result"])
        self.assertIsNone(self.store.claim())
        self.read(-6000, now=105)
        self.assertIsNone(self.store.claim())

    def test_unconfirmed_network_result_is_not_reported_as_delivered_or_retried(self):
        self.destinations("feishu")
        self.read(-5000)
        job = self.store.claim()
        self.assertTrue(self.store.authorized(job["id"]))
        self.store.finish(job["id"], "投递结果未知：等待响应超时", now=101)
        self.assertIsNone(self.store.claim())
        self.assertIn("未自动重发", self.store.history()[0]["result"])

    def test_configuration_test_or_account_test_never_contains_financial_data(self):
        target = self.store.add_target("授权邮箱", "smtp", "testmail")
        self.assertEqual(self.store.queue_test(account_id=self.account), 0)
        self.assertIn("未分配", self.store.history()[0]["result"])
        self.assertEqual(self.store.queue_test(target_id=target), 1)
        self.store.update_account(self.account, enabled=False, target_ids=[target])
        self.assertEqual(self.store.queue_test(account_id=self.account), 1)
        for includes_identity in (False, True):
            job = self.store.claim()
            self.assertIn("测试", job["text"])
            for field in (self.login, self.server, "监控 VPS："):
                self.assertEqual(field in job['text'], includes_identity)
            for field in ('账户甲', '账户备注', '美元', '浮亏：', '阈值：', '保证金比：'):
                self.assertNotIn(field, job['text'])
            self.assertTrue(self.store.authorized(job["id"]))
            self.store.finish(job["id"])
        for row in self.store.history():
            self.assertIsNone(row["actual"])
            self.assertIsNone(row["threshold"])

    def test_outbox_and_latch_commit_together_or_not_at_all(self):
        self.destinations("feishu", "smtp")
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("""CREATE TRIGGER fail_second BEFORE INSERT ON deliveries WHEN NEW.kind='smtp'
                BEGIN SELECT RAISE(ABORT,'synthetic write fault'); END;""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.read(-5000)
        self.assertFalse(self.row()["breached"])
        self.assertIsNone(self.row()["last_ok"])
        self.assertEqual(self.store.history(), [])
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("DROP TRIGGER fail_second")
        self.read(-5100)
        self.assertTrue(self.row()["breached"])
        self.assertEqual(len(self.store.history()), 2)

    def test_concurrent_threads_use_independent_connections_and_claim_once(self):
        self.destinations("smtp")
        barrier = threading.Barrier(2)

        def worker():
            store = Store(self.path)
            try:
                barrier.wait(timeout=5)
                store.sample(self.account, self.login, self.server, "USC", -5120, now=100)
                return store.claim(101)
            finally:
                store.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(worker) for _ in range(2)]
            claimed = [future.result(timeout=10) for future in futures]
        self.assertEqual(len([job for job in claimed if job is not None]), 1)
        self.assertEqual(len(self.store.history()), 1)


if __name__ == "__main__":
    unittest.main()
