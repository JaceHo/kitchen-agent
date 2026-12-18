#!/usr/bin/env python3
"""微信推送 sink 单测（monkeypatch HTTP，无网络、无密钥）。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import os

import kitchen.notifier as notifier

_ENV_VARS = ("WX_CHANNEL", "WX_SENDKEY", "WXPUSHER_APP_TOKEN", "WXPUSHER_UID")


def _clean_env():
    for var in _ENV_VARS:
        os.environ.pop(var, None)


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


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"{name} OK")
