#!/usr/bin/env python3
"""微信推送 sink：danger/mid 事件推到机主微信。

三个常见通道（config.yaml 选 channel；密钥只从环境变量读，不入库）：
- serverchan（Server酱·个人公众号模板消息）：WX_SENDKEY
  端点 https://sctapi.ftqq.com/<key>.send
- wxpusher（应用订阅）：WXPUSHER_APP_TOKEN + WXPUSHER_UID
  端点 https://wxpusher.zjiecode.com/api/send/message
- wecom（企业微信应用消息）：预留接口位，板上接内网 Webhook 更稳

纪律：未配置或失败一律静默返回 False，绝不阻断主流程（推送是旁路，不是闭环必要条件）。
"""
from __future__ import annotations

import json
import os
import urllib.request

from . import brand
from . import settings

TIMEOUT = 5


def _post(url: str, payload: dict, timeout: int = TIMEOUT):
    """POST 并返回解析后的回执对象（兼容旧桩：失败由异常表达）。

    探针 I1：Server酱/WxPusher 用「HTTP 200 + JSON code」表达业务失败
    （如 SendKey 无效 code=40001）；只读 HTTP 状态会把失败当成功回执。
    """
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def _receipt_ok(channel: str, receipt) -> bool:
    # 兼容历史单测/桩：_post 被 monkeypatch 成返回 HTTP 状态码 int
    if isinstance(receipt, int) and not isinstance(receipt, bool):
        return 200 <= receipt < 300
    if not isinstance(receipt, dict):
        return False
    code = receipt.get("code")
    if code is None:
        return False
    want = "1000" if channel == "wxpusher" else "0"
    return str(code).strip() == want


def send_wechat(channel: str | None = None, title: str = "", content: str = "") -> bool:
    """投递一条微信推送；True=通道接受，False=未配置/失败（从不抛出）。"""
    channel = str(channel or os.environ.get("WX_CHANNEL")
                  or settings.get("notify.channel", "") or "").strip().lower()
    try:
        if channel == "serverchan":
            key = os.environ.get("WX_SENDKEY", "").strip()
            if not key:
                return False
            receipt = _post(f"https://sctapi.ftqq.com/{key}.send",
                            {"title": title, "desp": content})
            return _receipt_ok(channel, receipt)
        if channel == "wxpusher":
            token = os.environ.get("WXPUSHER_APP_TOKEN", "").strip()
            uid = os.environ.get("WXPUSHER_UID", "").strip()
            if not token or not uid:
                return False
            receipt = _post("https://wxpusher.zjiecode.com/api/send/message",
                            {"appToken": token, "content": content, "summary": title,
                             "uids": [uid], "contentType": 1})
            return _receipt_ok(channel, receipt)
        return False
    except Exception:
        return False


def push_sink(channel: str | None = None):
    """actions.run 的 push sink（签名 fn(str)，与 screen/voice 同构）。

    返回 bool：True=通道接受，False=未配置/失败——actions.run 据此决定是否
    把 push 记入事件 actions（证据链不得把没发出去写成已执行）。
    """
    def _push(msg: str) -> bool:
        return send_wechat(channel=channel, title=brand.BRAND_NAME, content=msg)
    return _push


if __name__ == "__main__":
    ok = send_wechat(title=f"{brand.BRAND_NAME}自检", content="推送通道测试")
    print("sent" if ok else "skipped（未配置或不可达）")
