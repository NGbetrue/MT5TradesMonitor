import base64
import json
import os
from pathlib import Path
import sqlite3
import smtplib
import ssl
import tempfile
import threading
import time
import unittest
from unittest.mock import ANY, MagicMock, call, patch

from monitor import notify


def robot_config():
    return {"url": "https://open.feishu.cn/open-apis/bot/v2/hook/unit-test-not-a-real-hook",
            "secret": "not-a-real-signature"}


def mail_config():
    return {"host": "smtp.example.invalid", "port": "465", "security": "ssl",
            "user": "sender@example.invalid", "password": "fictional-authorization-value",
            "sender": "sender@example.invalid", "recipient": "recipient@example.invalid"}


class ValidationTests(unittest.TestCase):
    def test_robot_only_accepts_fixed_origin_and_path(self):
        hook = robot_config()["url"]
        self.assertEqual(notify.validate("feishu", {"url": hook}), {"url": hook, "secret": ""})
        for invalid in (hook.replace("https:", "http:"), hook.replace(".cn", ".cn.example.invalid"),
                        hook.replace(".cn", ".cn@example.invalid"), hook.replace(".cn", ".cn:443"),
                        hook + "?next=private-token", hook + "#fragment", hook + "/more",
                        hook.replace("/hook/", "/other/"), hook + "\r\nHost: other", hook + "%0d"):
            with self.subTest(url_style=invalid), self.assertRaises(notify.DeliveryError) as error:
                notify.validate("feishu", {"url": invalid})
            self.assertNotIn("unit-test-not-a-real-hook", str(error.exception))

    def test_email_one_recipient_tls_only_no_header_injection(self):
        cfg = mail_config()
        self.assertEqual(notify.validate("smtp", cfg)["port"], 465)
        for field, invalid in (("sender", "From Name <sender@example.invalid>"),
                               ("recipient", cfg["recipient"] + ",another@example.invalid"),
                               ("recipient", cfg["recipient"] + "\r\nBcc: another@example.invalid"),
                               ("recipient", "not-an-email"), ("recipient", ".a@example.invalid"),
                               ("port", False), ("port", "65536"), ("port", "0"),
                               ("security", "plain"), ("user", "has\nnewline"),
                               ("host", "https://smtp.example.invalid"), ("password", "")):
            with self.subTest(field=field, value=invalid), self.assertRaises(notify.DeliveryError):
                notify.validate("smtp", {**cfg, field: invalid})


class FeishuTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(notify.http.client, "HTTPSConnection", autospec=True)
        self.connection_type = patcher.start()
        self.addCleanup(patcher.stop)
        self.connection = self.connection_type.return_value
        self.response = self.connection.getresponse.return_value
        self.response.status = 200
        self.response.read.return_value = b'{"code":0,"msg":"success"}'

    def test_signed_text_uses_known_vector_and_verified_https(self):
        cfg = robot_config()
        with patch.object(notify.time, "time", return_value=1700000000):
            notify.send("feishu", cfg, "测试通知，不含账户金额")
        args, kwargs = self.connection_type.call_args
        self.assertEqual(args, ("open.feishu.cn",))
        self.assertTrue(0 < kwargs["timeout"] < 60)
        self.assertTrue(kwargs["context"].check_hostname)
        self.assertEqual(kwargs["context"].verify_mode, ssl.CERT_REQUIRED)
        args, kwargs = self.connection.request.call_args
        self.assertEqual(args, ("POST", cfg["url"].removeprefix("https://open.feishu.cn")))
        body = json.loads(kwargs["body"])
        self.assertEqual(body, {"msg_type": "text", "content": {"text": "测试通知，不含账户金额"},
                                "timestamp": "1700000000", "sign": "sEhIKp+3YRY1HDvHjY/ZuWZC8ZSsSsXHW4L5NWRY9gU="})
        self.assertNotIn(cfg["secret"].encode(), kwargs["body"])
        self.connection.close.assert_called_once()

    def test_unsigned_robot_and_no_redirects(self):
        cfg = {**robot_config(), "secret": ""}
        self.response.status = 307
        with self.assertRaisesRegex(notify.DeliveryError, "拒绝跳转"):
            notify.send("feishu", cfg, "测试")
        self.connection.request.assert_called_once()
        self.response.read.assert_not_called()
        self.assertNotIn("sign", json.loads(self.connection.request.call_args.kwargs["body"]))

    def test_http_ok_is_not_enough_no_remote_body_in_error(self):
        for body in (b'{}', b'null', b'{"code":false}', b'{"code":"0"}', b'not json',
                     b'{"code":19021,"msg":"do-not-echo-secret"}', b'a' * (32 * 1024 + 1)):
            with self.subTest(body=body[:50]), self.assertRaises(notify.DeliveryError) as error:
                self.response.read.return_value = body
                notify.send("feishu", robot_config(), "测试")
            self.assertNotIn("do-not-echo-secret", str(error.exception))

    def test_certificate_failure_is_user_readable_and_redacted(self):
        self.connection.connect.side_effect = ssl.SSLCertVerificationError("do-not-echo-secret")
        with self.assertRaisesRegex(notify.DeliveryError, "证书校验失败") as error:
            notify.send("feishu", robot_config(), "测试")
        self.assertNotIn("do-not-echo-secret", str(error.exception))

    def test_lost_ack_distinguished_from_definite_rejection(self):
        self.connection.getresponse.side_effect = TimeoutError("not for history")
        with self.assertRaisesRegex(notify.DeliveryError, "^投递结果未知：") as error:
            notify.send("feishu", robot_config(), "测试")
        self.assertNotIn("not for history", str(error.exception))
        self.connection.getresponse.side_effect = None
        self.response.status = 429
        with self.assertRaisesRegex(notify.DeliveryError, "^飞书.*429"):
            notify.send("feishu", robot_config(), "测试")


class SmtpTests(unittest.TestCase):
    @patch.object(notify.smtplib, "SMTP_SSL", autospec=True)
    def test_ssl_uses_one_recipient_and_validating_context(self, smtp_type):
        client = smtp_type.return_value
        client.send_message.return_value = {}
        cfg = mail_config()
        notify.send("smtp", cfg, "阈值 50.00 美元")
        args, kwargs = smtp_type.call_args
        self.assertEqual(args, (cfg["host"], 465))
        self.assertEqual(kwargs["context"].verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(kwargs["context"].check_hostname)
        self.assertTrue(0 < kwargs["timeout"] < 60)
        client.login.assert_called_once_with(cfg["user"], cfg["password"])
        args, kwargs = client.send_message.call_args
        self.assertEqual(kwargs, {"from_addr": cfg["sender"], "to_addrs": [cfg["recipient"]]})
        self.assertEqual(str(args[0]["To"]), cfg["recipient"])
        self.assertIsNone(args[0]["Bcc"])
        self.assertIsNone(args[0]["Cc"])
        self.assertIn("阈值 50.00 美元", args[0].get_content())
        self.assertNotIn(cfg["password"], args[0].as_string())

    @patch.object(notify.smtplib, "SMTP", autospec=True)
    def test_starttls_before_authentication_and_message(self, smtp_type):
        client = smtp_type.return_value
        client.send_message.return_value = {}
        cfg = {**mail_config(), "security": "starttls", "port": 587}
        notify.send("smtp", cfg, "测试")
        self.assertEqual(client.method_calls[:4], [call.ehlo(), call.starttls(context=ANY),
                                                   call.ehlo(), call.login(cfg["user"], cfg["password"])])
        context = client.starttls.call_args.kwargs["context"]
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertGreaterEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)

    @patch.object(notify.smtplib, "SMTP", autospec=True)
    def test_no_downgrade_if_starttls_unsupported(self, smtp_type):
        client = smtp_type.return_value
        client.starttls.side_effect = smtplib.SMTPNotSupportedError("some private debug text")
        with self.assertRaisesRegex(notify.DeliveryError, "未在明文连接中发送"):
            notify.send("smtp", {**mail_config(), "security": "starttls"}, "测试")
        client.login.assert_not_called()
        client.send_message.assert_not_called()

    @patch.object(notify.smtplib, "SMTP_SSL", autospec=True)
    def test_auth_error_hides_credentials_and_server_response(self, smtp_type):
        cfg = mail_config()
        client = smtp_type.return_value
        client.login.side_effect = smtplib.SMTPAuthenticationError(535, cfg["password"].encode("ascii"))
        with self.assertRaisesRegex(notify.DeliveryError, "认证失败") as error:
            notify.send("smtp", cfg, "测试")
        self.assertNotIn(cfg["password"], str(error.exception))
        self.assertNotIn(cfg["user"], str(error.exception))
        client.send_message.assert_not_called()

    @patch.object(notify.smtplib, "SMTP_SSL", autospec=True)
    def test_server_quit_after_data_does_not_duplicate_accepted_message(self, smtp_type):
        client = smtp_type.return_value
        client.send_message.return_value = {}
        client.quit.side_effect = smtplib.SMTPServerDisconnected("late disconnect")
        notify.send("smtp", mail_config(), "测试")
        client.send_message.assert_called_once()
        client.close.assert_called_once()

    @patch.object(notify.smtplib, "SMTP_SSL", autospec=True)
    def test_uncertain_smtp_data_vs_explicit_server_rejection(self, smtp_type):
        client = smtp_type.return_value
        client.send_message.side_effect = smtplib.SMTPServerDisconnected("private diagnostic")
        with self.assertRaisesRegex(notify.DeliveryError, "^投递结果未知："):
            notify.send("smtp", mail_config(), "测试")
        client.send_message.side_effect = smtplib.SMTPDataError(452, b"private diagnostic")
        with self.assertRaisesRegex(notify.DeliveryError, "452") as error:
            notify.send("smtp", mail_config(), "测试")
        self.assertNotIn("private diagnostic", str(error.exception))


@unittest.skipUnless(os.name == "nt", "Windows 当前用户 DPAPI 专项")
class WindowsVaultTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.vault = notify.Vault(self.directory)

    def test_real_dpapi_round_trip_and_no_plaintext_files(self):
        for key, kind, cfg in [("r1", "feishu", robot_config()), ("m1", "smtp", mail_config())]:
            self.vault.save(key, kind, cfg)
            self.assertEqual(notify.Vault(self.directory).load(key), notify.validate(kind, cfg))
        files = list(self.directory.iterdir())
        self.assertEqual(len(files), 2)
        for path in files:
            encrypted = path.read_bytes()
            self.assertEqual(path.suffix, ".dpapi")
            for value in (robot_config()["secret"], robot_config()["url"], mail_config()["password"],
                          mail_config()["sender"], mail_config()["recipient"], mail_config()["host"]):
                self.assertNotIn(value.encode(), encrypted)
                self.assertNotIn(base64.b64encode(value.encode()), encrypted)
        self.vault.remove("m1")
        self.vault.remove("m1")
        with self.assertRaisesRegex(notify.DeliveryError, "未找到"):
            self.vault.load("m1")

    def test_blob_cannot_be_swapped_between_targets(self):
        self.vault.save("first", "feishu", robot_config())
        first = next(self.directory.iterdir())
        self.vault.save("second", "smtp", mail_config())
        second = next(path for path in self.directory.iterdir() if path != first)
        first.write_bytes(second.read_bytes())
        with self.assertRaisesRegex(notify.DeliveryError, "DPAPI"):
            self.vault.load("first")
        self.assertEqual(self.vault.load("second")["recipient"], mail_config()["recipient"])

    def test_qq_app_and_group_and_secret_are_all_dpapi_protected(self):
        cfg = {"app_id": "102938475", "app_secret": "not-a-real-app-secret", "group_openid": "GROUP_PRIVATE_123"}
        self.vault.save("qq-group", "qq", cfg)
        self.assertEqual(self.vault.load("qq-group"), cfg)
        stored = next(self.directory.iterdir()).read_bytes()
        for private_value in cfg.values():
            self.assertNotIn(private_value.encode(), stored)

    def test_failed_atomic_replace_keeps_old_file_and_no_temp(self):
        self.vault.save("target", "feishu", robot_config())
        with patch.object(notify.os, "replace", side_effect=OSError("private directory")):
            with self.assertRaisesRegex(notify.DeliveryError, "保存"):
                self.vault.save("target", "smtp", mail_config())
        self.assertEqual(len(list(self.directory.iterdir())), 1)
        self.assertEqual(self.vault.load("target"), robot_config())


class DispatcherTests(unittest.TestCase):
    def setUp(self):
        self.vault = MagicMock(spec=notify.Vault)
        self.vault.load.return_value = robot_config()
        self.store = MagicMock()
        self.store.authorized.return_value = True
        self.dispatcher = notify.Dispatcher("unused", self.vault)
        self.job = {"id": 42, "kind": "feishu", "target_id": "robot", "text": "测试通知"}

    @patch.object(notify, "send")
    def test_each_dispatch_uses_only_selected_target(self, send):
        cfg = robot_config()
        self.vault.load.return_value = cfg
        self.assertEqual(self.dispatcher._deliver(self.store, self.job), (42, None))
        self.vault.load.assert_called_once_with("robot")
        send.assert_called_once_with("feishu", cfg, "测试通知")

    @patch.object(notify, "send")
    def test_authorization_is_rechecked_right_before_network(self, send):
        self.store.authorized.return_value = False
        self.assertIsNone(self.dispatcher._deliver(self.store, self.job))
        self.vault.load.assert_called_once_with("robot")
        send.assert_not_called()
        self.store.finish.assert_not_called()

    @patch.object(notify, "send")
    def test_delivery_error_set_on_this_job_only(self, send):
        send.side_effect = notify.DeliveryError("SMTP 认证失败。")
        self.assertEqual(self.dispatcher._deliver(self.store, self.job), (42, "SMTP 认证失败。"))


class QueueDispatchIntegrationTests(unittest.TestCase):
    @patch.object(notify, "_STORAGE_RETRY", 0.05)
    @patch.object(notify, "send")
    def test_transient_finalization_failure_retries_db_not_network_even_after_close(self, send):
        self.check_storage_retry(send, "finish")

    @patch.object(notify, "_STORAGE_RETRY", 0.05)
    @patch.object(notify, "send")
    def test_transient_preflight_write_failure_preserves_claim(self, send):
        self.check_storage_retry(send, "authorized")

    def check_storage_retry(self, send, stage):
        from monitor.store import Store

        failed, recovered = threading.Event(), threading.Event()
        original = getattr(Store, stage)
        calls = []
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "alerts.sqlite3"
            store = Store(path)
            try:
                store.add_target("授权群", "feishu", "robot")
                store.queue_test(target_id="robot")
                vault = MagicMock(spec=notify.Vault)
                vault.load.return_value = robot_config()
                dispatcher = notify.Dispatcher(path, vault)

                def flaky_write(connection, *args, **kwargs):
                    calls.append((args, kwargs))
                    if len(calls) == 1:
                        failed.set()
                        if stage == "finish":
                            dispatcher.close()
                        raise sqlite3.OperationalError("database is locked")
                    result = original(connection, *args, **kwargs)
                    recovered.set()
                    return result

                with patch.object(Store, stage, flaky_write):
                    dispatcher.start()
                    try:
                        self.assertTrue(failed.wait(4))
                        self.assertTrue(recovered.wait(4))
                    finally:
                        dispatcher.close()
                        self.assertTrue(dispatcher.wait_closed(4))
                send.assert_called_once()
                self.assertEqual(calls[0], calls[1])
                self.assertIn("渠道已接受（第 1 次尝试）", store.history()[0]["result"])
            finally:
                store.close()

    @patch.object(notify, "send")
    def test_close_is_pollable_does_not_abandon_inflight_or_send_next_job(self, send):
        from monitor.store import Store

        started, release = threading.Event(), threading.Event()
        def wait_for_delivery(kind, config, text):
            started.set()
            release.wait(5)
        send.side_effect = wait_for_delivery
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "alerts.sqlite3"
            store = Store(db_path)
            vault = MagicMock(spec=notify.Vault)
            vault.load.return_value = robot_config()
            dispatcher = notify.Dispatcher(db_path, vault)
            try:
                store.add_target("授权群", "feishu", "robot")
                store.queue_test(target_id="robot")
                store.queue_test(target_id="robot")
                self.assertTrue(dispatcher.wait_closed())
                dispatcher.start()
                self.assertTrue(started.wait(3))
                dispatcher.close()
                self.assertFalse(dispatcher.wait_closed(0))
                release.set()
                self.assertTrue(dispatcher.wait_closed(3))
                self.assertEqual(send.call_count, 1)
                self.assertEqual(sum("渠道已接受" in item["result"] for item in store.history()), 1)
            finally:
                dispatcher.close()
                release.set()
                dispatcher.wait_closed(3)
                store.close()

    @patch.object(notify, "send")
    def test_actual_store_state_transition_retry_only_failed_destination(self, send):
        from monitor.store import Store

        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "alerts.sqlite3")
            try:
                account_id = store.add_account("账户 A", r"C:\ReadOnly\Alpha\terminal64.exe", "1001", "Test", "50")
                store.add_target("私人群", "feishu", "robot")
                store.add_target("私人邮箱", "smtp", "mail")
                store.update_account(account_id, target_ids=["robot", "mail"])
                vault = MagicMock(spec=notify.Vault)
                vault.load.side_effect = {"robot": robot_config(), "mail": mail_config()}.__getitem__
                dispatcher = notify.Dispatcher("unused", vault)
                def send_by_kind(kind, config, text):
                    if kind == "smtp":
                        raise notify.DeliveryError("SMTP 认证失败。")
                send.side_effect = send_by_kind
                store.sample(account_id, "1001", "Test", "USC", "-5120")
                timestamp = time.time()
                for _ in range(2):
                    store.finish(*dispatcher._deliver(store, store.claim(now=timestamp)))
                self.assertIsNone(store.claim(now=timestamp))
                self.assertIsNone(store.claim(now=timestamp + 299))
                with patch.object(notify.time, 'time', return_value=timestamp + 305):
                    retry = store.claim()
                    self.assertEqual(retry["target_id"], "mail")
                    send.side_effect = None
                    store.finish(*dispatcher._deliver(store, retry))
                self.assertIsNone(store.claim(now=timestamp + 3600))
                self.assertCountEqual([args.args[0] for args in send.call_args_list], ["feishu", "smtp", "smtp"])
                attempts = {row["channel"].split(" · ")[0]: row["result"] for row in store.history()}
                self.assertIn("第 1 次", attempts["飞书"])
                self.assertIn("第 2 次", attempts["邮件"])
            finally:
                store.close()

    @patch.object(notify, "send")
    def test_revocation_during_credential_load_cancels_claimed_job(self, send):
        from monitor.store import Store

        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "alerts.sqlite3")
            try:
                store.add_target("授权群", "feishu", "robot")
                store.queue_test(target_id="robot")
                vault = MagicMock(spec=notify.Vault)
                def revoke_before_send(target_id):
                    store.remove_target(target_id)
                    return robot_config()
                vault.load.side_effect = revoke_before_send
                dispatcher = notify.Dispatcher("unused", vault)
                dispatcher._deliver(store, store.claim())
                send.assert_not_called()
                self.assertIn("已取消", store.history()[0]["result"])
            finally:
                store.close()
