import http.client
import json
import ssl
import unittest
from unittest.mock import MagicMock, patch

from monitor import notify, qq


def config():
    return {"app_id": "102938475", "app_secret": "unit-only-app-secret", "group_openid": "A1B2C3D4A1B2C3D4A1B2C3D4A1B2C3D4"}


class QQProtocolTests(unittest.TestCase):
    def setUp(self):
        self.token = "unit-only-access-token"
        self.token_connection, self.message_connection = MagicMock(), MagicMock()
        self.token_response = self.token_connection.getresponse.return_value
        self.message_response = self.message_connection.getresponse.return_value
        self.token_response.status = self.message_response.status = 200
        self.token_response.read.return_value = json.dumps({"access_token": self.token, "expires_in": "7200"}).encode()
        self.message_response.read.return_value = b'{"id":"private-message-id","timestamp":"2026-11-26T12:00:00+08:00"}'
        factory = patch.object(qq.http.client, "HTTPSConnection", side_effect=[self.token_connection, self.message_connection])
        self.connections = factory.start()
        self.addCleanup(factory.stop)
        self.config = config()

    def error(self, expected):
        with self.assertRaisesRegex(notify.DeliveryError, expected) as error:
            notify.send("qq", self.config, "仅获授权的群接收该消息")
        for value in (*self.config.values(), self.token, "private-response", "private-message-id"):
            self.assertNotIn(value, str(error.exception))

    def test_only_proactive_group_send_no_template_no_reply_id_and_no_secret_leak(self):
        text = "账户：已授权 A\n浮亏：51.20 美元\n阈值：50.00 美元"
        self.assertIsNone(notify.send("qq", self.config, text))
        self.assertEqual(self.connections.call_count, 2)
        for call in self.connections.call_args_list:
            self.assertEqual(call.args, ("api.bot.qq.com",))
            self.assertGreater(call.kwargs["timeout"], 0)
            self.assertLess(call.kwargs["timeout"], 60)
            context = call.kwargs["context"]
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertGreaterEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)
        auth_args, auth_kw = self.token_connection.request.call_args
        self.assertEqual(auth_args, ("POST", "/app/getAppAccessToken"))
        self.assertEqual(json.loads(auth_kw["body"]), {"appId": self.config["app_id"], "clientSecret": self.config["app_secret"]})
        self.assertNotIn("Authorization", auth_kw["headers"])
        send_args, send_kw = self.message_connection.request.call_args
        self.assertEqual(send_args, ("POST", "/v2/groups/" + self.config["group_openid"] + "/messages"))
        self.assertEqual(send_kw["headers"]["Authorization"], "QQBot " + self.token)
        self.assertEqual(json.loads(send_kw["body"]), {"content": text, "msg_type": 0})
        self.token_connection.close.assert_called_once()
        self.message_connection.close.assert_called_once()

    def test_invalid_qq_config_cannot_create_a_request(self):
        for changes in ({"app_id": "a/b"}, {"app_secret": ""}, {"app_secret": "bad\nkey"},
                        {"group_openid": "123456789"}, {"group_openid": "../forbidden"},
                        {"group_openid": "https://some.invalid/"}, {"group_openid": "one?msg_id=2"}):
            with self.subTest(changes=changes), self.assertRaises(notify.DeliveryError):
                notify.send("qq", {**self.config, **changes}, "不会发送")
        self.connections.assert_not_called()

    def test_token_redirect_is_never_followed(self):
        self.token_response.status = 307
        self.error("拒绝跳转")
        self.assertEqual(self.connections.call_count, 1)
        self.message_connection.request.assert_not_called()

    def test_group_redirect_never_forwards_bearer_or_text(self):
        self.message_response.status = 302
        self.error("拒绝跳转")
        self.assertEqual(self.connections.call_count, 2)
        self.message_connection.request.assert_called_once()

    def test_token_timeout_prevents_group_message_and_is_not_unknown(self):
        self.token_connection.getresponse.side_effect = TimeoutError("private-response")
        self.error("尚未发送群消息")
        self.message_connection.request.assert_not_called()

    def test_untrusted_token_including_header_newline_is_not_used(self):
        self.token_response.read.return_value = b'{"access_token":"bad\\r\\nX-Test: private-response"}'
        self.error("未返回有效访问令牌")
        self.message_connection.request.assert_not_called()

    def test_certificate_failure_precedes_sending(self):
        self.message_connection.connect.side_effect = ssl.SSLCertVerificationError("private-response")
        self.error("证书验证失败")
        self.message_connection.request.assert_not_called()

    def test_application_error_in_http_200_is_not_accepted_and_redacted(self):
        self.message_response.read.return_value = b'{"err_code":40034105,"id":"private-message-id","message":"private-response"}'
        self.error("40034105.*主动群消息权限")

    def test_closed_group_membership_is_a_definite_rejection(self):
        self.message_response.status = 403
        self.message_response.read.return_value = b'{"err_code":40034101,"message":"private-response"}'
        self.error("机器人不在此群")

    def test_rate_limit_does_not_generate_a_second_group_request(self):
        self.message_response.status = 429
        self.error("429.*配额")
        self.message_connection.request.assert_called_once()

    def test_missing_reply_or_delivery_ack_is_unknown(self):
        self.message_connection.getresponse.side_effect = http.client.RemoteDisconnected("private-response")
        self.error("^投递结果未知")
        self.message_connection.request.assert_called_once()

    def test_no_id_on_http_200_is_not_success(self):
        self.message_response.read.return_value = b'{"err_code":0,"message":"private-response"}'
        self.error("^投递结果未知")

    def test_pending_review_is_not_delivery(self):
        self.message_response.status = 202
        self.message_response.read.return_value = b'{"err_code":304023,"message":"private-response"}'
        self.error("^投递结果未知.*等待审核")

    def test_alias_cannot_turn_into_a_broadcast_mention(self):
        notify.send("qq", self.config, "账户：<qqbot-at-everyone />")
        content = json.loads(self.message_connection.request.call_args.kwargs["body"])["content"]
        self.assertNotIn("<", content)
        self.assertNotIn(">", content)

    def test_revocation_during_token_request_prevents_group_post(self):
        vault, store = MagicMock(), MagicMock()
        vault.load.return_value = self.config
        permitted = [True]
        def revoke(amt):
            permitted[0] = False
            return json.dumps({"access_token": self.token, "expires_in": "7200"}).encode()
        self.token_response.read.side_effect = revoke
        store.authorized.side_effect = lambda job_id: permitted[0]
        dispatcher = notify.Dispatcher("unused", vault)
        self.assertIsNone(dispatcher._deliver(store, {"id": 10, "target_id": "group", "kind": "qq", "text": "测试"}))
        store.authorized.assert_called_once_with(10)
        self.message_connection.request.assert_not_called()

    def test_dispatcher_authenticates_once_and_returns_only_safe_failure(self):
        vault, store = MagicMock(), MagicMock()
        vault.load.return_value = self.config
        store.authorized.return_value = True
        dispatcher = notify.Dispatcher("unused", vault)
        self.message_response.read.return_value = b'{"err_code":40034105,"message":"private-response"}'
        receipt = dispatcher._deliver(store, {"id": 10, "target_id": "group", "kind": "qq", "text": "测试"})
        self.assertEqual(receipt[0], 10)
        self.assertIn("40034105", receipt[1])
        self.assertNotIn("private-response", receipt[1])
        self.assertEqual(self.connections.call_count, 2)
        store.finish.assert_not_called()
