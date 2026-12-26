#!/usr/bin/env python3
"""多通道推送 sink：danger/mid 事件推到机主（默认飞书机器人私聊）。

通道（config.yaml `notify.channel`；可用 `WX_CHANNEL` 覆盖；密钥只从环境变量读，不入库）：
- feishu（默认）：FEISHU_APP_ID + FEISHU_APP_SECRET + FEISHU_OPEN_ID
  飞书自建应用机器人 → 机主私聊（tenant_access_token + im/v1/messages）
- serverchan（Server酱·个人公众号模板消息）：WX_SENDKEY
  端点 https://sctapi.ftqq.com/<key>.send
- wxpusher（应用订阅）：WXPUSHER_APP_TOKEN + WXPUSHER_UID
  端点 https://wxpusher.zjiecode.com/api/send/message
- wecom（企业微信应用消息）：预留接口位

纪律：未配置或失败一律静默返回 False，绝不阻断主流程（推送是旁路，不是闭环必要条件）。
HTTP 200 但业务 code 非成功（如飞书 code!=0 / Server酱 code!=0 / WxPusher code!=1000）
同样返回 False——证据链不得把没发出去写成已执行。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.request

from . import brand
from . import settings

TIMEOUT = 5
FEISHU_TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
FEISHU_SEND_URL = "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=open_id"
_FEISHU_TOKENS: dict[str, tuple[str, float]] = {}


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


def _feishu_api(url: str, payload: dict, token: str = "",
                timeout: int = TIMEOUT):
    """飞书 OpenAPI POST（与 _post 分开，便于单测 monkeypatch，不破坏旧桩签名）。"""
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers)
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


def normalize_channel(channel: str | None = None) -> str:
    """当前通知通道：显式参数 > WX_CHANNEL > profile notify.channel；去空白小写。"""
    raw = (channel or os.environ.get("WX_CHANNEL")
           or settings.get("notify.channel", "") or "")
    return str(raw).strip().lower()


def feishu_config() -> tuple[str, str, str]:
    """读取飞书机器人凭据（app_id, app_secret, open_id）；绝不打印/回传页面。"""
    app_id = os.environ.get("FEISHU_APP_ID", "").strip()
    app_secret = os.environ.get("FEISHU_APP_SECRET", "").strip()
    open_id = (os.environ.get("FEISHU_OPEN_ID")
               or os.environ.get("FEISHU_OWNER") or "").strip()
    return app_id, app_secret, open_id


def channel_ready(channel: str | None = None) -> bool:
    """当前（或指定）通道是否具备发送凭据。"""
    ch = normalize_channel(channel)
    if ch == "feishu":
        return all(feishu_config())
    if ch == "serverchan":
        return bool(os.environ.get("WX_SENDKEY", "").strip())
    if ch == "wxpusher":
        return bool(os.environ.get("WXPUSHER_APP_TOKEN", "").strip()
                    and os.environ.get("WXPUSHER_UID", "").strip())
    return False


def _feishu_token(app_id: str, app_secret: str) -> str:
    """获取并缓存 tenant_access_token（按 app 凭据散列缓存，过期前 120s 刷新）。"""
    key = hashlib.sha256(f"{app_id}\0{app_secret}".encode("utf-8")).hexdigest()
    now = time.time()
    hit = _FEISHU_TOKENS.get(key)
    if hit and hit[1] > now:
        return hit[0]
    try:
        receipt = _feishu_api(FEISHU_TOKEN_URL,
                              {"app_id": app_id, "app_secret": app_secret})
    except Exception:
        return ""
    if not isinstance(receipt, dict) or str(receipt.get("code")).strip() != "0":
        return ""
    token = str(receipt.get("tenant_access_token") or "").strip()
    if not token:
        return ""
    try:
        expire = int(receipt.get("expire") or 0)
    except (TypeError, ValueError):
        expire = 0
    ttl = max(30, expire - 120) if expire > 0 else 300
    if len(_FEISHU_TOKENS) > 8:
        _FEISHU_TOKENS.clear()
    _FEISHU_TOKENS[key] = (token, now + ttl)
    return token


def send_feishu(title: str = "", content: str = "") -> bool:
    """发送飞书私聊文本消息；True=飞书 API 业务成功，False=未配置/失败（从不抛出）。"""
    app_id, app_secret, open_id = feishu_config()
    if not (app_id and app_secret and open_id):
        return False
    try:
        token = _feishu_token(app_id, app_secret)
        if not token:
            return False
        text = f"【{title}】\n{content}" if title else str(content)
        receipt = _feishu_api(
            FEISHU_SEND_URL,
            {"receive_id": open_id, "msg_type": "text",
             "content": json.dumps({"text": text}, ensure_ascii=False)},
            token=token)
        return _receipt_ok("feishu", receipt)
    except Exception:
        return False


def send_wechat(channel: str | None = None, title: str = "", content: str = "") -> bool:
    """投递一条推送；True=通道接受，False=未配置/失败（从不抛出）。"""
    ch = normalize_channel(channel)
    try:
        if ch == "feishu":
            return send_feishu(title=title, content=content)
        if ch == "serverchan":
            key = os.environ.get("WX_SENDKEY", "").strip()
            if not key:
                return False
            receipt = _post(f"https://sctapi.ftqq.com/{key}.send",
                            {"title": title, "desp": content})
            return _receipt_ok(ch, receipt)
        if ch == "wxpusher":
            token = os.environ.get("WXPUSHER_APP_TOKEN", "").strip()
            uid = os.environ.get("WXPUSHER_UID", "").strip()
            if not token or not uid:
                return False
            receipt = _post("https://wxpusher.zjiecode.com/api/send/message",
                            {"appToken": token, "content": content, "summary": title,
                             "uids": [uid], "contentType": 1})
            return _receipt_ok(ch, receipt)
        return False
    except Exception:
        return False


def cook_reminder_content(dish: str, due_timers: list[dict]) -> str:
    """做菜提醒（步骤计时 / 独立提醒）的飞书正文：菜品 + 到点说明。"""
    rows = [t for t in (due_timers or []) if isinstance(t, dict)]
    if not rows:
        return ""
    name = str(dish or "").strip()
    if name == "这道菜":
        name = ""
    lines: list[str] = []
    if name:
        lines.append(f"菜品：{name}")
    prefix = f"「{name}」" if name else ""
    for t in rows:
        msg = str(t.get("voice") or "").strip()
        if not msg:
            continue
        if prefix and msg.startswith(prefix):
            msg = msg[len(prefix):].strip()
        if msg:
            lines.append(msg)
    if not lines or (len(lines) == 1 and lines[0].startswith("菜品：")):
        return ""
    return "\n".join(lines)


def push_sink(channel: str | None = None):
    """actions.run 的 push sink（签名 fn(str)，与 screen/voice 同构）。

    返回 bool：True=通道接受，False=未配置/失败——actions.run 据此决定是否
    把 push 记入事件 actions（证据链不得把没发出去写成已执行）。
    """
    def _push(msg: str) -> bool:
        from .user_text import friendly_patrol_alert
        return send_wechat(channel=channel, title=brand.BRAND_NAME,
                           content=friendly_patrol_alert(msg))
    return _push


if __name__ == "__main__":
    ok = send_wechat(title=f"{brand.BRAND_NAME}自检", content="推送通道测试")
    print("sent" if ok else "skipped（未配置或不可达）")