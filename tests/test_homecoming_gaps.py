"""第十六轮 dev 刁钻测试（H1–H6）：主战场在「跨状态/跨重启/坏盘」接缝。

H1 用户时序：喊过「我在这里」5 秒后提包出门（mode=away），确认窗必须立即失效
H2 系统时序：断电截在汉字 UTF-8 字节中间的证据文件，读/复核/续写都不能崩
H3 系统时序：压缩缓存 0 字节/半写坏图永久毒化模型输入
H4 用户口语：礼貌尾词/句首连接词/复合句里的数字跳步（「换到第三步吧」）
H5 用户旅程：断电续做恢复快照丢了「已响过计时」，同一锅汤再喊一遍
H6 场景契约：弱模型吐尾逗号，视觉解析报「JSON 损坏」而同仓库料理解析能救
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import camera, state as st_mod  # noqa: E402
from kitchen.briefing import daily_summary, render_briefing  # noqa: E402
from kitchen.cooking import CookSession, parse_command  # noqa: E402
from kitchen.events import Event, append_event, read_events, verify_chain  # noqa: E402
from kitchen.vision import parse_verdict  # noqa: E402

SINKS = {"voice": lambda m: None, "screen": lambda m: None}


def _dish(name="续做菜", steps=("一", "二", "三"), timers=None):
    d = {"name": name, "needs": ["鸡蛋"], "steps": list(steps),
         "mins": 5, "tags": ["家常"]}
    if timers:
        d["timers"] = [dict(t) for t in timers]
    return d


# ---------- H1 确认窗 vs 出门 ----------

def test_h1_ack_then_away_invalidates_confirm_window():
    t = 1000.0
    st = st_mod.KitchenState(mode="home", stove_hot=0.9,
                             person_present=True, updated_ts=t)
    st = st_mod.acknowledge(st, ts=t)
    assert st_mod.risk_level(st, ts=t + 20) == "safe"
    # 说「我出门了」：旧确认窗不得继续覆盖 away 宽限
    st = st_mod.update_state(st, 0.9, False, ts=t + 5, mode="away")
    assert st.acked_until == 0.0
    assert st_mod.risk_level(st, ts=t + 15) == "warn"      # 出门 10s 宽限内
    assert st_mod.risk_level(st, ts=t + 40) == "danger"    # 出门 35s > 30s
    assert st_mod.risk_level(st, ts=t + 70) == "danger"


def test_h1_home_ack_untouched_when_mode_does_not_switch():
    t = 1000.0
    st = st_mod.KitchenState(mode="home", stove_hot=0.9,
                             person_present=True, updated_ts=t)
    st = st_mod.acknowledge(st, ts=t)
    st = st_mod.update_state(st, 0.9, False, ts=t + 5)
    assert st.acked_until == t + st_mod.ACK_SEC
    assert st_mod.risk_level(st, ts=t + 20) == "safe"


# ---------- H2 截断在多字节 UTF-8 中间的残行 ----------

def _truncated_utf8_log(tmp_path: Path) -> Path:
    p = tmp_path / "events.jsonl"
    append_event(p, Event(ts=1.0, source="patrol", position="kitchen",
                          scene="灶台", hazard="锅在冒烟"))
    with open(p, "ab") as f:
        # 「锅」= E9 94 85，只留前两字节（断电截断典型形态）
        f.write(b'{"ts": 2.0, "hazard": "\xe9\x94')
    return p


def test_h2_read_events_and_briefing_survive_truncated_utf8(tmp_path):
    p = _truncated_utf8_log(tmp_path)
    evs = read_events(p)
    assert [e["hazard"] for e in evs] == ["锅在冒烟"]
    summary = daily_summary(p)
    assert summary["total"] == 1 and summary["high"] == 0
    voice, _ = render_briefing(summary, risk="safe")
    assert "巡检1次" in voice


def test_h2_verify_chain_reports_bad_utf8_not_crash(tmp_path):
    p = _truncated_utf8_log(tmp_path)
    v = verify_chain(p)
    assert v == {"ok": False, "count": 1, "broken_at": 2, "reason": "bad_utf8"}


def test_h2_append_after_truncated_utf8_tail_keeps_new_event(tmp_path):
    p = _truncated_utf8_log(tmp_path)
    append_event(p, Event(ts=3.0, source="patrol", position="kitchen",
                          scene="灶台", hazard="新事件"))
    evs = read_events(p)
    assert [e["hazard"] for e in evs] == ["锅在冒烟", "新事件"]
    # 坏尾行被换行隔开，没有和新事件黏成同一行
    raw = p.read_bytes()
    assert raw.count(b'{"ts": 2.0') == 1
    v = verify_chain(p)
    assert v["ok"] is False and v["reason"] == "bad_utf8" and v["broken_at"] == 2


# ---------- H3 压缩缓存坏图毒化 ----------

def _source_jpg(tmp_path: Path) -> Path:
    src = tmp_path / "big.jpg"
    Image.new("RGB", (1600, 900), (40, 90, 120)).save(src, quality=92)
    return src


def test_h3_corrupt_zero_byte_cache_is_rebuilt(tmp_path):
    src = _source_jpg(tmp_path)
    cache = tmp_path / "cache"
    out = camera.prepare_frame(src, max_side=800, cache_dir=cache)
    assert Path(out).exists()
    Path(out).write_bytes(b"")                      # 上次进程半写崩溃
    out2 = camera.prepare_frame(src, max_side=800, cache_dir=cache)
    assert out2 == out
    with Image.open(out2) as im:
        im.load()
        assert max(im.size) <= 800


def test_h3_corrupt_garbage_cache_is_rebuilt_atomically(tmp_path):
    src = _source_jpg(tmp_path)
    before = src.read_bytes()
    cache = tmp_path / "cache"
    out = camera.prepare_frame(src, max_side=800, cache_dir=cache)
    Path(out).write_bytes(b"not a jpeg half written")
    out2 = camera.prepare_frame(src, max_side=800, cache_dir=cache)
    with Image.open(out2) as im:
        im.load()
        assert im.format == "JPEG"
    assert not list(cache.glob("*.tmp"))             # 临时文件不残留
    assert src.read_bytes() == before                # 原图不动


# ---------- H4 口语垫词 / 复合句跳步 ----------

@pytest.mark.parametrize("text,want", [
    ("换到第三步吧", ("switch", 3)),
    ("那就换到第三步吧", ("switch", 3)),
    ("帮我跳到第二步好吗", ("switch", 2)),
    ("切到第4步谢谢", ("switch", 4)),
    ("换到第三步再说一遍", ("switch", 3)),
    ("下一步吧", ("next", None)),
    ("不用了谢谢", ("negated", None)),
    ("先别继续了吧", ("negated", None)),
    ("下一步重复", ("next", None)),
    ("随便说点什么", ("unknown", None)),
])
def test_h4_polite_particles_and_compound_commands(text, want):
    assert parse_command(text) == want


def test_h4_polite_switch_routes_in_session():
    s = CookSession(_dish(steps=["一", "二", "三", "四"]), SINKS)
    s.start(now=10.0)
    s.next(now=10.0)
    assert s.idx == 1
    r = s.handle("那就换到第三步吧", now=11.0)
    # switch(3) 先定位到第3步再 next 报出该步（与原有 switch 语义一致）
    assert r["step"] == "三" and "第3步" in r["voice"] and s.idx == 3


# ---------- H5 恢复快照丢掉「已响过计时」 ----------

def test_h5_fired_timer_survives_snapshot_and_restore():
    d = _dish(timers=[{"at": 2, "sec": 5}])
    s = CookSession(d, SINKS)
    s.start(now=0.0)
    s.next(now=0.0)
    s.next(now=0.0)
    assert len(s.tick(now=5.0)) == 1
    snap = s.to_dict()
    assert snap["fired"] == [2]
    r = CookSession.restore(snap, [d], SINKS)
    assert r.to_dict() == snap
    assert r.tick(now=99999.0) == []                 # 无锚点不猜
    r.handle("下一步", now=100.0)                    # 续做最后一步，重挂时间轴
    assert r.tick(now=106.0) == []                   # 旧计时绝不重响
    assert r.tick(now=99999.0) == []


def test_h5_legacy_snapshot_without_fired_still_restores():
    d = _dish()
    s = CookSession.restore({"name": "续做菜", "idx": 1, "done": False,
                             "servings": 4}, [d], SINKS)
    assert s.idx == 1 and s.servings == 4 and not s._fired
    assert s.to_dict() == {"name": "续做菜", "idx": 1, "done": False,
                           "servings": 4}


def test_h5_dirty_fired_values_ignored():
    d = _dish(timers=[{"at": 2, "sec": 5}])
    s = CookSession.restore({"name": "续做菜", "idx": 2, "fired": ["2", True, 99, 2]},
                            [d], SINKS)
    assert s._fired == {2}


# ---------- H6 弱模型尾逗号：视觉与料理解析一致性 ----------

def test_h6_trailing_comma_verdict_preserves_clear_result():
    raw = ('{"scene":"灶台","hazards":[],"normal":true,'
           '"summary":"灶上有锅在煮","person_present":true,}')
    v = parse_verdict(raw)
    assert v["normal"] is True
    assert v["scene"] == "灶台"
    assert "灶上有锅在煮" in v["summary"]
    assert v["person_present"] is True


def test_h6_trailing_comma_nested_hazard_kept():
    raw = ('{"scene":"灶台","hazards":[{"item":"干烧","confidence":"高"},],'
           '"normal":false,"summary":"锅干了"}')
    v = parse_verdict(raw)
    assert v["normal"] is False
    assert len(v["hazards"]) == 1 and v["hazards"][0]["item"] == "干烧"
    assert "锅干了" in v["summary"]


def test_h6_truly_broken_json_still_reported_broken():
    v = parse_verdict('{"scene":"灶台", bad}')
    assert v["summary"] == "JSON 损坏"
    assert v["normal"] is False