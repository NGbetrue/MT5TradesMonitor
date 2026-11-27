"""腾讯官方群主动纯文本：不接收网关事件，不使用被动回复凭据。"""

import contextlib
import http.client
import json
import re
import ssl


class QQError(ValueError):
    """只能传递已经脱敏、可写入通知记录的本地原因。"""


_HOST = "api.bot.qq.com"
_MAX_BODY = 32 * 1024
_TIMEOUT = 8.0
_REASONS = {
    11253: "机器人未获该接口权限",
    11254: "机器人接口权限已被平台停用",
    22006: "消息类型不符合要求",
    304064: "订阅消息未获授权",
    40034006: "内容未通过平台检查",
    40034100: "主动群消息触发频率或配额限制",
    40034101: "机器人不在此群，请核对其群 OpenID",
    40034105: "没有主动群消息权限或接收方已关闭主动推送",
    40054002: "机器人在群内被禁言",
    40054003: "机器人不在此群，请核对其群 OpenID",
    40054010: "平台不允许发送该链接",
    40054016: "机器人已下线",
}


def validate_qq(config):
    if not isinstance(config, dict):
        raise QQError("QQ 机器人配置无效，请重新添加目标。")
    app_id, secret, group = (config.get(key) for key in ("app_id", "app_secret", "group_openid"))
    if not isinstance(app_id, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", app_id):
        raise QQError("请填写 QQ 开放平台上的数字 AppID。")
    if not isinstance(secret, str) or not re.fullmatch(r"[!-~]{1,512}", secret):
        raise QQError("请填写 QQ 开放平台的 AppSecret，不要使用旧版机器人 Token。")
    if (not isinstance(group, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", group)
            or (group.isdigit() and len(group) <= 20)):
        raise QQError("请填写属于此 AppID 的群 OpenID，不要填写普通 QQ 群号、链接或其他应用的标识。")
    return {"app_id": app_id, "app_secret": secret, "group_openid": group}


def _code(result):
    for field in ("err_code", "code"):
        if field in result:
            code = result[field]
            if type(code) is not int or not 0 <= code <= 999999999:
                return None
            if code:
                return code
    return 0


def _no_confirmation(delivery):
    return QQError("投递结果未知：未取得 QQ 的有效群消息确认，请在授权群中核对。" if delivery else
                   "无法取得有效的 QQ 访问令牌，尚未发送群消息。")


def _post(path, payload, token=None):
    delivery = token is not None
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    connection = http.client.HTTPSConnection(_HOST, timeout=_TIMEOUT, context=context)
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if delivery:
        headers["Authorization"] = "QQBot " + token
    try:
        try:
            connection.connect()
        except ssl.SSLCertVerificationError:
            raise QQError("QQ 接口 TLS 证书验证失败，未发送；请核对 VPS 时间与系统证书。") from None
        except (OSError, http.client.HTTPException):
            raise QQError("无法连接 QQ 官方接口，未发送；请检查出站 HTTPS 和 DNS。") from None
        try:
            connection.request("POST", path, body=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers)
            response = connection.getresponse()
        except (OSError, http.client.HTTPException):
            raise _no_confirmation(delivery) from None
        status = response.status
        if 300 <= status < 400:
            raise QQError("QQ 官方接口异常重定向；已拒绝跳转，未向任何其他地址发送。")
        if status == 429:
            raise QQError("QQ 接口拒绝请求（HTTP 429）：触发频率或配额限制。")
        try:
            raw = response.read(_MAX_BODY + 1)
            result = json.loads(raw) if len(raw) <= _MAX_BODY else None
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            result = None
        code = _code(result) if isinstance(result, dict) else None
        if delivery and (code in (304023, 304024) or (status in (201, 202) and not code)):
            raise QQError("投递结果未知：QQ 已接收异步请求或等待审核，不代表群内可见。")
        if code:
            reason = _REASONS.get(code, "请检查官方机器人配置、权限和平台限制")
            raise QQError(f"QQ 接口拒绝请求（平台码 {code}）：{reason}。")
        if 400 <= status < 500:
            raise QQError(f"QQ 接口拒绝请求（HTTP {status}），请检查凭据、授权、群关系和平台限制。")
        if status != 200 or code is None:
            raise _no_confirmation(delivery)
        return result
    finally:
        with contextlib.suppress(OSError):
            connection.close()


def access_token(config):
    result = _post("/app/getAppAccessToken", {"appId": config["app_id"], "clientSecret": config["app_secret"]})
    token = result.get("access_token")
    if not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,4096}", token):
        raise QQError("QQ 未返回有效访问令牌，未发送群消息；请核对 AppID 与 AppSecret。")
    return token


def send_group(config, token, text):
    payload = {"msg_type": 0, "content": text.replace("<", "＜").replace(">", "＞")}
    result = _post("/v2/groups/" + config["group_openid"] + "/messages", payload, token)
    message_id = result.get("id")
    if not isinstance(message_id, str) or not 0 < len(message_id) <= 1024 or not message_id.strip():
        raise _no_confirmation(True)
