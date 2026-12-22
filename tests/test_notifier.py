#!/usr/bin/env python3
"""推送 sink 单测（monkeypatch HTTP，无网络、无密钥），含默认飞书通道。"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import os

import kitchen.notifier as notifier

_ENV_VARS = ("WX_CHANNEL", "WX_SENDKEY", "WXPUSHER_APP_TOKEN", "WXPUSHER_UID",
             "FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_OPEN_ID", "FEISHU_OWNER")


def _clean_env():
    for var in _ENV_VARS:
        os.environ.pop(var, None)
    notifier._FEISHU_TOKENS.clear()


def test_unconfigured_returns_false():
    _clean_env()
    assert notifier.send_wechat() is False          # 未配置：静默跳过
    assert notifier.send_wechat(channel="serverchan") is False


def test_serverchan_posts():
    _clean_env()
    calls = []
    orig = notifier._post
    notifier._post = lambda url, payload: calls.append((url, payload)) or 200
    try:
        os.environ["WX_SENDKEY"] = "TESTKEY"
        ok = notifier.send_wechat(channel="serverchan", title="t", content="c")
    finally:
        notifier._post = orig
        _clean_env()
    assert ok and calls[0][0] == "https://sctapi.ftqq.com/TESTKEY.send"
    assert calls[0][1]["title"] == "t"


def test_failure_never_raises():
    _clean_env()
    orig = notifier._post
    def boom(url, payload):
        raise RuntimeError("network down")
    notifier._post = boom
    try:
        os.environ["WX_SENDKEY"] = "TESTKEY"
        assert notifier.send_wechat(channel="serverchan") is False   # 失败不阻断主流程
    finally:
        notifier._post = orig
        _clean_env()


def test_feishu_posts_with_cached_token_and_default_channel(monkeypatch):
    for var in _ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    notifier._FEISHU_TOKENS.clear()
    monkeypatch.setenv("FEISHU_APP_ID", "cli_test")
    monkeypatch.setenv("FEISHU_APP_SECRET", "secret_test")
    monkeypatch.setenv("FEISHU_OPEN_ID", "ou_test")
    monkeypatch.setenv("WX_CHANNEL", " FEISHU ")
    calls = []

    def fake_feishu_api(url, payload, token="", timeout=5):
        calls.append((url, payload, token))
        if url == notifier.FEISHU_TOKEN_URL:
            return {"code": 0, "tenant_access_token": "t-token", "expire": 7200}
        return {"code": 0, "data": {"message_id": "om_1"}}

    monkeypatch.setattr(notifier, "_feishu_api", fake_feishu_api)
    assert notifier.normalize_channel() == "feishu"
    assert notifier.channel_ready() is True
    assert notifier.send_wechat(title="灶灵", content="测试一") is True
    assert notifier.send_wechat(title="灶灵", content="测试二") is True
    tokens = [c for c in calls if c[0] == notifier.FEISHU_TOKEN_URL]
    sends = [c for c in calls if c[0] == notifier.FEISHU_SEND_URL]
    assert len(tokens) == 1                       # 第二次命中缓存
    assert len(sends) == 2
    assert sends[0][2] == "t-token"
    body = sends[0][1]
    assert body["receive_id"] == "ou_test" and body["msg_type"] == "text"
    text = json.loads(body["content"])["text"]
    assert "灶灵" in text and "测试一" in text
    assert "secret_test" not in json.dumps(sends, ensure_ascii=False)
    notifier._FEISHU_TOKENS.clear()


def test_feishu_business_error_and_token_failure_are_not_success(monkeypatch):
    for var in _ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    notifier._FEISHU_TOKENS.clear()
    monkeypatch.setenv("FEISHU_APP_ID", "cli_test")
    monkeypatch.setenv("FEISHU_APP_SECRET", "secret_test")
    monkeypatch.setenv("FEISHU_OPEN_ID", "ou_test")

    monkeypatch.setattr(notifier, "_feishu_api",
                        lambda url, payload, token="", timeout=5:
                        {"code": 0, "tenant_access_token": "t", "expire": 7200}
                        if url == notifier.FEISHU_TOKEN_URL else
                        {"code": 230002, "msg": "bot not in chat"})
    assert notifier.send_wechat(channel="feishu", title="t", content="c") is False

    notifier._FEISHU_TOKENS.clear()
    monkeypatch.setattr(notifier, "_feishu_api",
                        lambda url, payload, token="", timeout=5:
                        {"code": 10003, "msg": "invalid app"})
    assert notifier.send_wechat(channel="feishu", title="t", content="c") is False
    notifier._FEISHU_TOKENS.clear()


def test_feishu_missing_config_returns_false(monkeypatch):
    for var in _ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    notifier._FEISHU_TOKENS.clear()
    assert notifier.channel_ready("feishu") is False
    assert notifier.send_wechat(channel="feishu") is False
    monkeypatch.setenv("FEISHU_APP_ID", "cli_only")
    assert notifier.channel_ready("feishu") is False


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"{name} OK")
