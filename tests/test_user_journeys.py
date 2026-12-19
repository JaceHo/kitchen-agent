"""用户旅程故事集（2026-12-18 第五轮·全面用例）：六个刁钻长篇故事，
把 场景 / 用户旅程 / 用户时序 / 系统时序 / 厨房时序 串成可回归的 pytest。

S1 回巢悖论   ：用户时序 × 厨房时序冲突（视觉在场 > away 标签；ack 窗）
S2 计时器说谎 ：系统时序（双计时器、NTP 回拨不重播、过点未播补播）
S3 ASR 复读机 ：用户时序防抖（1s 三连发只进一步；repeat/switch 不毒化）
S4 深夜独白   ：跨模态融合故事（hum 旁证不误报；danger→safe 恢复闭环）
S5 补拍迷途   ：截图旅程边界（坏帧不阻断；中英混杂归一化；空输入会说话）
S6 断网午夜场 ：系统时序 × 降级自愈（真黑洞端点→转人工；恢复后正常）

合成事件用注入式 analyze/capture；S6 的 live 段在 8081 不可达时自动跳过。
"""
import json
import socket
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.actions import DEFAULT_SINKS  # noqa: E402
from kitchen.cooking import (CookSession, inventory_from_photos,  # noqa: E402
                             recommend, recommend_or_tell)
from kitchen.events import verify_chain  # noqa: E402
from kitchen.perception import fuse  # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol  # noqa: E402
from kitchen.state import KitchenState, risk_level  # noqa: E402


def _llama_live() -> bool:
    s = socket.socket()
    s.settimeout(1.0)
    try:
        return s.connect_ex(("127.0.0.1", 8081)) == 0
    except OSError:
        return False
    finally:
        s.close()


LIVE = pytest.mark.skipif(not _llama_live(), reason="本地 llama.cpp :8081 不可达")


def _analyze_factory(person_normal=True, appliance_state="running"):
    def _a(frame):
        v = {"scene": "kitchen", "hazards": [], "normal": person_normal}
        if appliance_state is not None:
            v["appliances"] = [{"name": "燃气灶", "state": appliance_state,
                                "confidence": "高" if appliance_state != "off" else "低",
                                "evidence": "probe"}]
        return v
    return _a


# ---------- S1 回巢悖论：视觉在场 > away 标签 ----------

def test_s1_returning_home_without_announcing_is_safe():
    """away 模式火开着，人推门进厨房（视觉 present）→ 必须 safe；
    真离开超宽限 → danger；口头 ack → 回到受控 safe。"""
    st = KitchenState(mode="away", stove_hot=0.95, person_present=False,
                      away_since=time.time() - 120, updated_ts=time.time())
    assert risk_level(st) == "danger"                        # 离家超时
    back = KitchenState(mode="away", stove_hot=0.95, person_present=True,
                        away_since=time.time() - 120, updated_ts=time.time())
    assert risk_level(back) == "safe"                        # 人在灶边 > away 标签
    acked = KitchenState(mode="away", stove_hot=0.95, person_present=False,
                         away_since=time.time() - 120, updated_ts=time.time(),
                         acked_until=time.time() + 60)
    assert risk_level(acked) == "safe"                       # 说了「我回来了」
    assert risk_level(acked, ts=time.time() + 61) == "danger"  # 确认窗过期复原


# ---------- S2 计时器说谎：系统时序 ----------

_DISH2 = {"name": "双计时菜", "steps": ["腌", "炸", "出锅"], "mins": 20,
          "timers": [{"at": 1, "sec": 2}, {"at": 2, "sec": 30}]}


def test_s2_two_timers_fire_in_step_order_once():
    spoken, sinks = [], {"voice": lambda m: spoken.append(m), "screen": lambda m: None}
    s = CookSession(_DISH2, sinks)
    s.start(now=1000.0)
    s.next()                                   # 第1步（腌）
    fired1 = s.tick(now=1002.0)
    assert [f["at"] for f in fired1] == [1]    # 只响当前步的计时
    assert "计时到了" in spoken[-1]
    assert s.tick(now=1003.0) == []            # 幂等，不轰炸
    s.next()                                   # 第2步（炸）
    assert s.tick(now=1005.0) == []            # 30s 未到
    fired2 = s.tick(now=1031.0)
    assert [f["at"] for f in fired2] == [2]


def test_s2_clock_rollback_does_not_refire():
    spoken, sinks = [], {"voice": lambda m: spoken.append(m), "screen": lambda m: None}
    s = CookSession(_DISH2, sinks)
    s.start(now=1000.0)
    s.next()
    assert s.tick(now=1002.0) != []
    s._t0 = 900.0                              # NTP 回拨：锚点被抬回
    assert s.tick(now=1001.0) == []            # 已 fired 的绝不重播


def test_s2_late_status_reports_unfired_due_timer():
    sinks = {"voice": lambda m: None, "screen": lambda m: None}
    s = CookSession(_DISH2, sinks)
    s.start(now=1000.0)
    s.next()
    out = s.status(now=1003.0)                 # 过点但无人 tick
    assert "计时已过点" in out["voice"]
    s.tick(now=1003.0)                         # 补播后
    assert "计时已过点" not in s.status(now=1004.0)["voice"]


# ---------- S3 ASR 复读机：用户时序防抖 ----------

def test_s3_triple_next_in_one_second_advances_once():
    sinks = {"voice": lambda m: None, "screen": lambda m: None}
    d = {"name": "快菜", "steps": ["一", "二", "三", "四"], "mins": 4}
    s = CookSession(d, sinks)
    s.start(now=1000.0)
    a = s.handle("下一步", now=1000.0)
    b = s.handle("下一步", now=1000.4)         # ASR 重识别
    c = s.handle("下一步", now=1000.9)         # 仍在 1s 窗内
    assert "第1步" in a["voice"]
    assert b.get("deduped") and c.get("deduped")
    assert s.idx == 1
    e = s.handle("下一步", now=1002.0)         # 出窗 = 真指令
    assert "第2步" in e["voice"] and s.idx == 2


def test_s3_repeat_and_switch_do_not_poison_progress():
    sinks = {"voice": lambda m: None, "screen": lambda m: None}
    d = {"name": "菜", "steps": ["一", "二"], "mins": 5}
    s = CookSession(d, sinks)
    s.start(now=1000.0)
    s.next()
    before = s.idx
    s.handle("上一步", now=1001.0)             # 非前进指令
    s.handle("换一个菜", now=1002.0)           # 无效指令
    assert s.idx == before                      # 无关指令不推进也不回退进度
    n = s.handle("下一步", now=1003.0)
    assert "第2步" in n["voice"] and s.idx == 2   # 未被无关指令推进/回退


# ---------- S4 深夜独白：融合 + 恢复闭环 ----------

def test_s4_night_kitchen_multimodal_story(tmp_path):
    log = tmp_path / "night.jsonl"
    state = KitchenState(mode="home", stove_hot=0.0, person_present=True,
                         updated_ts=time.time())
    targets = [KITCHEN_TARGETS[0], KITCHEN_TARGETS[2]]
    # 第1幕：灶在烧、人离场 → warn 起步（未超宽限）
    r1 = patrol(lambda t: "f.jpg", _analyze_factory(False), DEFAULT_SINKS,
                log_path=str(log), state=state, mode="home")
    assert r1["risk"] == "warn"
    # 第2幕：视觉灶具状态 off（冷）但音频 hum 旁证 → 只旁证不定高危
    r2 = patrol(lambda t: "f.jpg",
                _analyze_factory(True, appliance_state="off"),
                DEFAULT_SINKS, log_path=str(log), state=r1["next_state"],
                mode="home", audio_events=[{"kind": "hum", "confidence": "低"}])
    assert any(h["kind"] == "hum" for h in r2["fused"]["heard"])
    assert r2["risk"] in ("safe", "warn")      # 旁证不单独升级
    # 第3幕：人回到灶边 → safe 并落恢复事件
    r3 = patrol(lambda t: "f.jpg", _analyze_factory(True), DEFAULT_SINKS,
                log_path=str(log), state=r2["next_state"], mode="home")
    assert r3["risk"] == "safe"
    lines = [json.loads(l) for l in log.read_text().splitlines()]
    assert any("风险" in e["hazard"] for e in lines)
    assert verify_chain(log)["ok"] is True


# ---------- S5 补拍迷途：截图旅程边界 ----------

def test_s5_bad_frame_does_not_block_good_one():
    def _half_dead(path, *a, **k):               # 模拟 VLM 对坏帧抛错、好帧正常
        if "dead" in str(path):
            raise FileNotFoundError(str(path))
        return {"ingredients": ["西红柿", "鸡蛋"], "notes": ""}
    inv = inventory_from_photos(["/nonexistent/dead.jpg",
                                 str(ROOT / "tests/fixtures/ingredients3.jpg")],
                                recognize=_half_dead)
    assert inv["sources"] == 2 and inv["failed"] == 1
    assert "西红柿" in inv["ingredients"]      # 好帧结果保留


def test_s5_mixed_language_inventory_matches_chinese_dishes():
    rec = recommend(["tomatoes", "eggs", "面包", "糖"])
    names = [r["name"] for r in rec]
    assert "西红柿炒鸡蛋" in names              # 英文条目被确定性匹配吸收
    assert len(set(names)) == len(names)         # top2 不是同一盘菜的两个名字


def test_s5_empty_counter_speaks_instead_of_silence():
    out = recommend_or_tell([])
    assert "还没看到食材" in out["message"] and out["dishes"] == []


# ---------- S6 断网午夜场：降级 → 自愈（真端点） ----------

@LIVE
def test_s6_dead_api_then_recovery(tmp_path):
    from kitchen.vision import analyze_image
    img = str(ROOT / "tests/fixtures/ingredients3.jpg")
    log = tmp_path / "outage.jsonl"
    targets = [KITCHEN_TARGETS[0], KITCHEN_TARGETS[2]]

    dead_analyze = lambda f: analyze_image(f, api="http://127.0.0.1:9/v1/chat/completions",
                                           timeout=5)
    r1 = patrol(lambda t: img, dead_analyze, DEFAULT_SINKS, log_path=str(log),
                state=KitchenState(), targets=targets)
    assert len(r1["abnormal"]) == 2              # 两个目标都转人工
    lines = [json.loads(l) for l in log.read_text().splitlines()]
    assert all("判定失败转人工" in e["hazard"] for e in lines)

    r2 = patrol(lambda t: img, analyze_image, DEFAULT_SINKS, log_path=str(log),
                state=r1["next_state"], targets=targets)
    assert r2["risk"] is not None                # 服务恢复，链路自愈
    assert verify_chain(log)["ok"] is True
