"""第十四轮·真实链路缝隙 K1–K6（2026-12-20）：从「模型真实输出」走到「用户真实体验」，dev mode。

前几轮的用例大多喂的是「手搓的中间结构」；这一轮专门盯住相邻模块的接缝：
K1 视觉→融合字段契约：vision.parse_verdict 的 name 键进 fuse 不能塌成「未知」；
   none 不是器具；同置信度冲突保守且与顺序无关
K2 人在场真值：parse_verdict 的 person_present 优先于 normal（无隐患 ≠ 人在场）
K3 手机竖拍补拍：EXIF Orientation=6 先旋正再压缩，原图不动，幂等
K4 审计工具连续性：OTA 新字段事件 / 脏分数事件都能回放，不因 TypeError 断掉
K5 用户时序：没调 start() 直接「开始/下一步」也要兑现计时承诺
K6 断电续做：半写/脏快照一律 ValueError 诚实失败，不抛 AttributeError/TypeError
"""
import hashlib
import json
import sys
import time
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.camera import prepare_frame  # noqa: E402
from kitchen.cooking import CookSession  # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol  # noqa: E402
from kitchen.perception import fuse  # noqa: E402
from kitchen.replay import replay  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402
from kitchen.vision import parse_verdict  # noqa: E402

SINKS = {"voice": lambda m: None, "screen": lambda m: None}


# ---------- K1 视觉 → 融合字段契约 ----------

def _vision_json(appliances, **kw):
    return json.dumps({"scene": "厨房", "person_present": True,
                       "appliances": appliances, "hazards": [],
                       "normal": True, "summary": "ok", **kw},
                      ensure_ascii=False)


def test_k1_parse_verdict_output_feeds_fuse_without_collapse():
    """真实模型 JSON（器具键叫 name）进 fuse：不能全部塌缩成「未知」一条。"""
    v = parse_verdict(_vision_json([
        {"name": "微波炉", "state": "off", "confidence": "高", "evidence": "面板灭"},
        {"name": "燃气灶", "state": "running", "confidence": "高", "evidence": "蓝火"},
    ]))
    fused = fuse(v["appliances"], [])
    assert set(fused["states"]) == {"微波炉", "燃气灶"}       # 旧实现只有「未知」
    assert fused["states"]["燃气灶"]["state"] == "running"
    assert fused["hot"] == pytest.approx(0.95)              # 旧实现 0.0（off 先到先得）
    assert fused["confidence"] == "高"

    # 「没看清」时模型按提示词填 name=none：不是器具，不进 states
    v2 = parse_verdict(_vision_json([{"name": "none", "state": "off",
                                      "confidence": "高"}]))
    f2 = fuse(v2["appliances"], [])
    assert "none" not in f2["states"] and "未知" not in f2["states"]
    assert f2["confidence"] == "unknown"


def test_k1_same_confidence_conflict_is_conservative_and_order_free():
    """同一器具两条相反证据（VLM 抖动）：保守取热/存疑状态，且与顺序无关。"""
    off = {"appliance": "燃气灶", "state": "off", "confidence": "高"}
    run = {"appliance": "燃气灶", "state": "running", "confidence": "高"}
    a = fuse([off, run], [])
    b = fuse([run, off], [])
    assert a["states"]["燃气灶"]["state"] == "running"
    assert b["states"]["燃气灶"]["state"] == "running"
    assert a["hot"] == b["hot"] == pytest.approx(0.95)

    off2 = {"appliance": "电磁炉", "state": "off", "confidence": "中"}
    unk = {"appliance": "电磁炉", "state": "unknown", "confidence": "中"}
    assert fuse([off2, unk], [])["states"]["电磁炉"]["state"] == "unknown"
    assert fuse([unk, off2], [])["states"]["电磁炉"]["state"] == "unknown"
    assert fuse([off2, unk], [])["confidence"] == "unknown"


# ---------- K2 人在场真值 ----------

def _person_verdict(person_present, normal):
    return parse_verdict(json.dumps({
        "scene": "厨房", "person_present": person_present, "appliances": [],
        "hazards": [], "normal": normal, "summary": "人在场目标"},
        ensure_ascii=False))


def _stove_verdict():
    # 真实视觉输出：器具键是 name（不是 appliance），顺带验证解析→融合字段对齐
    return parse_verdict(_vision_json([
        {"name": "燃气灶", "state": "running", "confidence": "高"}]))


def test_k2_person_present_false_wins_over_normal_true():
    """人不在画面里、但「无隐患所以 normal=true」：巡检不能判成有人在 → safe。"""
    def analyze(frame):
        return (_person_verdict(False, True) if frame == "person"
                else _stove_verdict())

    state = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                         away_since=time.time() - 120, updated_ts=time.time())
    rep = patrol(lambda t: t["id"], analyze, {},
                 targets=[KITCHEN_TARGETS[0], KITCHEN_TARGETS[2]],
                 state=state, mode="away")
    assert rep["state"]["person_present"] is False          # 旧实现 True
    assert rep["risk"] == "danger"                          # 旧实现 safe


def test_k2_person_present_true_wins_over_normal_false():
    """人在灶台边但画面有别的异常（normal=false）：人在场仍是最高优先级 safe。"""
    def analyze(frame):
        if frame == "person":
            return _person_verdict(True, False)
        return _stove_verdict()

    state = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                         away_since=time.time() - 120, updated_ts=time.time())
    rep = patrol(lambda t: t["id"], analyze, {},
                 targets=[KITCHEN_TARGETS[0], KITCHEN_TARGETS[2]],
                 state=state, mode="away")
    assert rep["state"]["person_present"] is True
    assert rep["risk"] == "safe"


# ---------- K3 手机竖拍补拍 EXIF ----------

def _exif_jpg(path: Path, w: int, h: int, orientation: int) -> Path:
    im = Image.new("RGB", (w, h), (200, 30, 30))
    exif = im.getexif()
    exif[0x0112] = orientation
    im.save(path, quality=90, exif=exif)
    return path


def test_k3_rotated_phone_photo_is_upright_and_resized(tmp_path):
    """竖拍 1600×1200 + Orientation=6：输出应为 600×800 竖图且不带旧方向标签。"""
    src = _exif_jpg(tmp_path / "phone.jpg", 1600, 1200, 6)
    before = hashlib.sha256(src.read_bytes()).hexdigest()
    out = prepare_frame(src, cache_dir=tmp_path / "cache")
    with Image.open(out) as im:
        assert im.size == (600, 800)                 # 旧实现 (800, 600) 横躺
        assert im.getexif().get(0x0112, 1) in (None, 1)
    assert hashlib.sha256(src.read_bytes()).hexdigest() == before   # 原图不动


def test_k3_rotated_small_photo_still_upright_and_idempotent(tmp_path):
    """不超限但带旋转标签：仍要旋正副本送模型，且同帧同路径。"""
    src = _exif_jpg(tmp_path / "small_phone.jpg", 400, 300, 6)
    a = prepare_frame(src, cache_dir=tmp_path / "cache")
    b = prepare_frame(src, cache_dir=tmp_path / "cache")
    assert a == b and a != str(src)
    with Image.open(a) as im:
        assert im.size == (300, 400)
    # 正图（无 EXIF）的小图继续原样直通，不破坏既有红线行为
    plain = tmp_path / "plain.jpg"
    Image.new("RGB", (400, 300), (1, 2, 3)).save(plain, quality=90)
    assert prepare_frame(plain, cache_dir=tmp_path / "cache") == str(plain)


# ---------- K4 回放器：OTA 新字段 / 脏分数 ----------

def _future_event(prev, ts, score):
    body = {"ts": ts, "source": "patrol", "position": "kitchen",
            "scene": "灶台", "hazard": "新固件事件", "confidence": "高",
            "score": score, "verdict": {}, "actions": [], "evidence": "",
            "note": "", "schema_version": 2}
    h = hashlib.sha256(
        (prev + json.dumps(body, ensure_ascii=False, sort_keys=True)).encode()
    ).hexdigest()
    return dict(body, prev_hash=prev, hash=h), h


def test_k4_replay_reads_future_schema_events(tmp_path):
    """OTA 后新固件多写 schema_version：旧回放器仍能把整晚证据链放完。"""
    log = tmp_path / "ota.jsonl"
    e1, h1 = _future_event("", 100.0, 0.9)
    e2, _ = _future_event(h1, 101.0, 0.5)
    log.write_text(json.dumps(e1, ensure_ascii=False) + "\n"
                   + json.dumps(e2, ensure_ascii=False) + "\n", encoding="utf-8")
    rows = replay(log, sinks={k: (lambda m: None) for k in
                              ("screen_alert", "voice_callout", "push",
                               "manual_confirm", "log_only")}, verbose=True)
    assert len(rows) == 2
    assert [r["tier"] for r in rows] == ["high", "mid"]
    assert rows[0]["hazard"] == "新固件事件" and rows[0]["hash"] == h1[:12]


@pytest.mark.parametrize("dirty,expect_tier", [(None, "low"), ("bad", "low"),
                                               ("0.9", "high")])
def test_k4_replay_tolerates_dirty_score(tmp_path, dirty, expect_tier):
    """历史事件 score 脏（null/字符串）：表格模式格式化不再 TypeError，分级诚实。"""
    log = tmp_path / "dirty.jsonl"
    ev, _ = _future_event("", 1.0, dirty)
    ev.pop("schema_version", None)
    body = {k: v for k, v in ev.items() if k not in ("prev_hash", "hash")}
    ev["hash"] = hashlib.sha256(
        ("" + json.dumps(body, ensure_ascii=False, sort_keys=True)).encode()
    ).hexdigest()
    log.write_text(json.dumps(ev, ensure_ascii=False) + "\n", encoding="utf-8")
    rows = replay(log, sinks={k: (lambda m: None) for k in
                              ("screen_alert", "voice_callout", "push",
                               "manual_confirm", "log_only")}, verbose=True)
    assert len(rows) == 1 and rows[0]["tier"] == expect_tier
    assert rows[0]["score"] == dirty


# ---------- K5 用户时序：没走 start() 的第一句指令 ----------

_TIMER_DISH = {"name": "直接开火菜", "steps": ["腌一下", "下锅"], "mins": 5,
               "timers": [{"at": 1, "sec": 2}]}


def test_k5_first_command_without_start_still_honors_timer():
    """选好菜直接喊「开始」：口播承诺了计时，到点必须真的响（旧实现永远沉默）。"""
    s = CookSession(_TIMER_DISH, SINKS)
    out = s.handle("开始", now=1000.0)
    assert "计时2秒" in out["voice"] and s.idx == 1
    assert s.tick(now=1001.0) == []                  # 没到点
    fired = s.tick(now=1002.0)                       # 旧实现 _t0 为 None → []
    assert len(fired) == 1 and fired[0]["at"] == 1
    assert s.tick(now=1003.0) == []                  # 幂等


def test_k5_direct_next_without_start_also_anchors_timer():
    """不经 handle 直接调 next()（脚本/单测路径）：同样补锚点兑现计时。"""
    s = CookSession(_TIMER_DISH, SINKS)
    out = s.next()
    assert "计时2秒" in out["voice"]
    assert s.tick(now=time.time() + 10) != []


# ---------- K6 断电续做：脏快照诚实失败 ----------

_DISH = {"name": "炖菜", "steps": ["焯水", "下锅", "收汁"], "mins": 40,
         "timers": [{"at": 2, "sec": 5}]}


@pytest.mark.parametrize("snap", [
    None, "junk", 123,
    {"name": "炖菜", "idx": None},
    {"name": "炖菜", "idx": "abc"},
    {"name": "炖菜", "idx": [1]},
])
def test_k6_malformed_snapshot_raises_honest_value_error(snap):
    """半写/被截断的快照文件：统一 ValueError（调用方可走重新开始），不崩别的异常。"""
    with pytest.raises(ValueError):
        CookSession.restore(snap, [_DISH], SINKS)


def test_k6_valid_snapshot_roundtrip_keeps_progress_and_servings():
    """好快照照常往返：进度与份量都在，坏快照修复不误伤续做。"""
    s = CookSession(_DISH, SINKS, servings=4)
    s.start(now=1000.0)
    s.next()
    snap = s.to_dict()
    r = CookSession.restore(snap, [_DISH], SINKS)
    assert r.idx == 1 and r.servings == 4
    assert r.to_dict() == snap
    # 布尔 idx 不是合法进度（JSON true 被当 1 会撒谎），按 0 处理
    assert CookSession.restore({"name": "炖菜", "idx": True}, [_DISH], SINKS).idx == 0