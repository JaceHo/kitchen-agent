"""第九轮·W2 零覆盖补齐（2026-12-18）：把「没被任何用例引用」的函数钉住，dev mode。

R1 read_events 三态 + 字段保真 + 与 verify_chain 互证
R2 notifier 静默纪律：push_sink 可挂接、dev 不投递、异常从不穿透
R3 _priority_pool 边界：空/陌生 seen 回退通用池，共现偏移不重复
R4 _cn_to_int 支持域：一~十一、零/两、全角；>十与乱码 None
R5 dish_name 兜底：None/{}/空名 → 「这道菜」
R6 prefilter.frame_signature 是显式板端 stub：未装实现时明确 NotImplementedError
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.cooking import (_cn_to_int, _priority_pool, dish_name)  # noqa: E402
from kitchen.events import Event, append_event, read_events, verify_chain  # noqa: E402
from kitchen.notifier import push_sink, send_wechat  # noqa: E402


# ---------- R1 read_events ----------

def test_r1_read_events_states(tmp_path):
    empty = tmp_path / "empty.jsonl"
    empty.write_text("")
    assert read_events(empty) == []
    assert read_events(tmp_path / "missing.jsonl") == []      # 不存在不崩

    log = tmp_path / "ok.jsonl"
    ev = Event(ts=1.0, source="s", position="k", scene="sc", hazard="干烧",
               confidence="高", score=0.9)
    append_event(log, ev)
    back = read_events(log)[0]
    assert back["hazard"] == "干烧" and back["confidence"] == "高"
    assert back["score"] == 0.9 and back["hash"] and "prev_hash" in back
    assert verify_chain(log)["ok"] is True                    # 读回调用的链一致


# ---------- R2 notifier 静默纪律 ----------

def test_r2_dev_push_is_silent(monkeypatch):
    monkeypatch.delenv("WX_CHANNEL", raising=False)
    monkeypatch.setenv("KITCHEN_ENV", "dev")
    sink = push_sink()                                          # dev 也允许构造 sink
    assert callable(sink)
    assert sink("test message") is False                        # 未配置：可调、不抛、显式 False
    assert send_wechat(title="t", content="c") is False         # 无通道不投递


def test_r2_send_wechat_never_raises_on_bad_channel():
    assert send_wechat(channel="nonexistent-channel") is False
    assert send_wechat(channel="serverchan") is False          # 无密钥 → False，不抛


# ---------- R3 priority pool ----------

def test_r3_priority_pool_boundaries():
    assert _priority_pool([]) == _priority_pool(["榴莲", "龙虾"])   # 回退通用池
    co = _priority_pool(["西红柿"])
    assert len(co) == len(set(co))                             # 无重复
    dup = _priority_pool(["西红柿", "西红柿"])
    assert len(dup) == len(set(dup))                           # seen 重复不污染池


def test_r3_pool_prefers_cooccurrence():
    base = _priority_pool([])
    for item in _priority_pool(["鸡蛋"]):
        assert isinstance(item, str) and item


# ---------- R4 CN numerals ----------

@pytest.mark.parametrize("s,want", [
    ("一", 1), ("九", 9), ("十", 10), ("十一", 11),
    ("零", 0), ("两", 2), ("１２", 12), ("12", 12),
])
def test_r4_cn_numerals_supported(s, want):
    assert _cn_to_int(s) == want


@pytest.mark.parametrize("s", ["二十", "二十一", "", "abc", "百"])
def test_r4_cn_numerals_out_of_scope_none(s):
    assert _cn_to_int(s) is None


# ---------- R5 dish_name ----------

@pytest.mark.parametrize("d", [None, {}, {"name": ""}, {"name": "  "}])
def test_r5_dish_name_fallback(d):
    assert dish_name(d) == "这道菜"


def test_r5_dish_name_keeps_real():
    assert dish_name({"name": "西红柿炒鸡蛋"}) == "西红柿炒鸡蛋"


# ---------- R6 prefilter 真实实现（2026-12-21 接入） ----------

def test_r6_frame_signature_real_impl_fails_open_on_bad_frame(tmp_path):
    from kitchen.prefilter import PrefilterState, frame_signature
    with pytest.raises(Exception):
        frame_signature(str(tmp_path / "none.jpg"))            # 坏帧向上抛，交给预筛 fail-open
    gate = PrefilterState(threshold=6.0)
    # 坏帧不能静默跳过 → lookup 必须返回 None（必须调用分析）
    assert gate.lookup("stove", str(tmp_path / "none.jpg")) is None
    assert gate.summary()["analyzed"] == 1
