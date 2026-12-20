"""第十三轮·夜厨房缝隙 N1–N6（2026-12-20）：完全按真实用户故事走一遍，dev mode。

不连模型、不依赖 :8081，全部确定性可复算。

N1 用户故事「同一晚重做一道菜」：CookSession 重开必须清零已响计时与防抖缓存
N2 用户时序「边做边改口」：口语「换到第N步」、否定句（先别继续）、
   1.2s 内换目标步数不能被防抖吞掉、unknown 不静默
N3 系统时序「断电半行残留」：残行粘行会一次丢两条事件 → 补换行隔离
N4 厨房时序「跨日晨报 × 当前危险」：零记录不能让 danger 被说成「要不要巡逻」
N5 用户旅程「备菜盘点」：装满常见食材后问句/提示不得漏出常备佐料 PANTRY
N6 系统时序「固件 OTA 后事件多字段」：verify_chain 不能 Event(**body) 崩，
   未知字段按原样入哈希可验证；篡改/非 dict 行如实报 broken
"""
import hashlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.briefing import daily_summary, render_briefing  # noqa: E402
from kitchen.cooking import (COMMON_INGREDIENTS, CookSession, PANTRY,  # noqa: E402
                             _priority_pool, inventory_questions,
                             parse_command)
from kitchen.events import Event, append_event, read_events, verify_chain  # noqa: E402

SINKS = {"voice": lambda m: None, "screen": lambda m: None}


def _capture():
    spoken = []
    return spoken, {"voice": spoken.append, "screen": lambda m: None}


# ---------- N1 用户故事：同一晚重做一道菜 ----------

_TIMER_DISH = {"name": "回锅计时菜", "steps": ["腌一下", "下锅"], "mins": 5,
               "timers": [{"at": 1, "sec": 2}]}


def test_n1_redo_same_dish_rearms_timers_and_resets_debounce():
    """第一遍计时响过 → 重开第二遍：计时器必须重新响；防抖不能拦截新会话首令。"""
    spoken, sinks = _capture()
    s = CookSession(_TIMER_DISH, sinks)
    s.start(now=1000.0)
    assert "计时2秒" in s.next()["voice"]
    assert s.tick(now=1003.0) != []                 # 第一遍到点响
    assert s.tick(now=1004.0) == []                 # 幂等

    s.start(now=2000.0)                             # 重做同一道菜
    assert s.idx == 0 and s.done is False
    out = s.next()                                  # 第二遍第 1 步：计时重新挂上
    assert "计时2秒" in out["voice"]
    fired = s.tick(now=2003.0)
    assert len(fired) == 1 and fired[0]["at"] == 1  # 旧实现 _fired 残留 → 永远沉默
    assert s.tick(now=2004.0) == []


def test_n1_restart_within_debounce_window_accepts_first_next():
    """上一遍刚喊过「下一步」，重开新菜 0.2s 后第一声「下一步」不能被旧缓存吞掉。"""
    spoken, sinks = _capture()
    s = CookSession({"name": "快菜", "steps": ["一", "二"], "mins": 2}, sinks)
    s.start(now=1000.0)
    s.handle("下一步", now=1000.0)
    assert s.idx == 1

    s.start(now=1000.2)                             # 重开新会话
    out = s.handle("下一步", now=1000.4)
    assert out.get("deduped") is not True and "第1步" in out["voice"]
    assert s.idx == 1


def test_n1_restart_after_done_is_a_clean_cook():
    """做完收尾后重开：done 复位、能从头走完整套，末尾照常收尾。"""
    spoken, sinks = _capture()
    s = CookSession({"name": "收尾菜", "steps": ["一", "二"], "mins": 2}, sinks)
    s.start(now=10.0)
    s.next(); s.next(); s.next()
    assert s.done is True
    s.start(now=20.0)
    assert s.done is False and s.idx == 0
    a = s.next(); b = s.next(); c = s.next()
    assert a["step"] == "一" and b["step"] == "二" and c["done"] is True


# ---------- N2 用户时序：边做边改口 ----------

@pytest.mark.parametrize("text,expect", [
    ("换到第三步", ("switch", 3)),          # 口语最常见的「到」字
    ("换到第2步", ("switch", 2)),
    ("跳到第五步", ("switch", 5)),
    ("切到第4步", ("switch", 4)),
    ("先别继续", ("negated", None)),        # 否定不能变成前进
    ("不要下一步", ("negated", None)),
    ("别重复了", ("negated", None)),
    ("取消换第三步", ("negated", None)),
    ("不用了", ("negated", None)),
    ("不要辣", ("unknown", None)),          # 否定 + 非命令词：不误判成停
    ("随便说点什么", ("unknown", None)),     # 原有口径不能被否定规则误伤
    ("下一步重复", ("next", None)),
])
def test_n2_spoken_command_variants_and_negation(text, expect):
    assert parse_command(text) == expect


def test_n2_correction_within_debounce_window_is_not_swallowed():
    """1.2s 内「换第2步」→「换第4步」是用户纠错，不是 ASR 复读，必须落到第 4 步。"""
    spoken, sinks = _capture()
    s = CookSession({"name": "改口菜", "steps": ["一", "二", "三", "四", "五"],
                     "mins": 5}, sinks)
    s.start(now=1000.0)
    a = s.handle("换第2步", now=1000.0)
    assert "第2步" in a["voice"] and s.idx == 2
    b = s.handle("换第4步", now=1000.5)             # 同动作、不同参数
    assert b.get("deduped") is not True and "第4步" in b["voice"]
    assert s.idx == 4


def test_n2_same_command_same_arg_still_deduped():
    """同一指令同一参数在窗口内仍去重（原 ASR 防抖承诺不回退）。"""
    spoken, sinks = _capture()
    s = CookSession({"name": "防抖菜", "steps": ["一", "二", "三"], "mins": 3}, sinks)
    s.start(now=1000.0)
    s.handle("换第3步", now=1000.0)
    again = s.handle("换第3步", now=1000.5)
    assert again.get("deduped") is True and s.idx == 3


def test_n2_negated_command_does_not_advance_and_speaks():
    """用户在灶边喊「先别继续」：进度不动，且必须回一句（不能装没听见）。"""
    spoken, sinks = _capture()
    s = CookSession({"name": "停一步", "steps": ["一", "二", "三"], "mins": 3}, sinks)
    s.start(now=1000.0)
    s.next()
    assert s.idx == 1
    n = s.handle("先别继续", now=1000.5)
    assert s.idx == 1                               # 旧实现会前进到第 2 步
    assert n["voice"] and "先不往下走" in n["voice"]
    # 之后说「下一步」不能被否定指令的缓存挡住
    nxt = s.handle("下一步", now=1000.8)
    assert "第2步" in nxt["voice"] and s.idx == 2


def test_n2_repeated_unknown_is_not_silently_swallowed():
    """ASR 没听清用户重说同一句乱话：两次都要如实回应，不能第二次静默。"""
    spoken, sinks = _capture()
    s = CookSession({"name": "听不清", "steps": ["一", "二"], "mins": 2}, sinks)
    s.start(now=1000.0)
    u1 = s.handle("今天天气怎么样", now=1000.0)
    u2 = s.handle("今天天气怎么样", now=1000.5)
    assert "没听懂" in u1["voice"] and "没听懂" in u2["voice"]
    assert u2.get("deduped") is not True
    assert s.idx == 0                               # 乱话不推进


# ---------- N3 系统时序：断电半行残留 ----------

def test_n3_crash_residue_then_append_keeps_new_event_readable(tmp_path):
    """崩溃留下无换行半行 → 重启后第一条新事件要自成一行，不能一起被粘坏。"""
    log = tmp_path / "powercut.jsonl"
    log.write_text('{"half": ', encoding="utf-8")     # 半行残片，无换行
    h = append_event(log, Event(ts=2000.0, source="patrol", position="kitchen",
                                scene="灶台", hazard="新事件", confidence="高"))
    events = read_events(log)
    assert len(events) == 1                         # 旧实现：粘行 → 读出 0 条
    assert events[0]["hazard"] == "新事件" and events[0]["hash"] == h
    assert events[0]["prev_hash"] == ""             # 断点后按空链续写（诚实）
    raw = log.read_text(encoding="utf-8").splitlines()
    assert raw[0] == '{"half": ' and len(raw) == 2  # 残行被隔离、新事件独占一行

    # 坏行仍被复核如实报出，不掩盖也不拖垮后续
    res = verify_chain(log)
    assert res["ok"] is False and res["broken_at"] == 1

    append_event(log, Event(ts=2001.0, source="patrol", position="kitchen",
                            scene="灶台", hazard="下一条", confidence="高"))
    assert [e["hazard"] for e in read_events(log)] == ["新事件", "下一条"]


def test_n3_missing_trailing_newline_still_chains(tmp_path):
    """正常最后一行只是被截掉换行符：补换行后续写，哈希链应保持完整。"""
    log = tmp_path / "no_nl.jsonl"
    append_event(log, Event(ts=1.0, source="p", position="k", scene="s",
                            hazard="第一条", confidence="中"))
    log.write_text(log.read_text(encoding="utf-8").rstrip("\n"), encoding="utf-8")
    append_event(log, Event(ts=2.0, source="p", position="k", scene="s",
                            hazard="第二条", confidence="中"))
    assert [e["hazard"] for e in read_events(log)] == ["第一条", "第二条"]
    assert verify_chain(log) == {"ok": True, "count": 2, "broken_at": None}


# ---------- N4 厨房时序：跨日晨报 × 当前危险 ----------

def test_n4_empty_day_with_active_danger_speaks_danger():
    """新一天日志还空着（刚轮转），灶台此刻 danger：晨报必须报危险。"""
    empty = daily_summary("/nonexistent/rotated.jsonl")
    assert empty["total"] == 0
    voice, screen = render_briefing(empty, risk="danger", day_label="今天")
    assert "持续异常" in voice and "尽快" in voice
    assert "巡逻一下" not in voice                    # 旧实现：危险被当成无记录寒暄
    assert "danger" in screen


def test_n4_empty_day_non_danger_keeps_gentle_prompt():
    """无危险时零记录仍按原话术轻声提示（不误报）。"""
    empty = daily_summary("/nonexistent/rotated.jsonl")
    for risk in ("safe", "warn", "unknown"):
        voice, screen = render_briefing(empty, risk=risk)
        assert "还没有巡检记录" in voice and screen == "今日无记录"


# ---------- N5 用户旅程：备菜盘点不漏佐料 ----------

def _all_common():
    return [x for g in COMMON_INGREDIENTS.values() for x in g]


def test_n5_pantry_never_leaks_into_questions_even_when_stocked():
    """把常见食材都报齐了：不该再冒出「家里还有小葱吗？」（PANTRY 默认有）。"""
    stocked = _all_common()
    # 先确认常见食材已全覆盖，问句池本应为空
    qs = inventory_questions(stocked)
    text = "".join(qs)
    for p in PANTRY:
        assert p not in text, (p, qs)
    assert qs == []                                 # 都知道了就不问，不硬凑

    # 部分已见：问句仍正常工作且不含任何佐料
    partial = ["五花肉", "鸡蛋", "西红柿", "土豆", "青椒", "豆腐",
               "牛肉", "鸡肉", "排骨", "鸡翅", "猪里脊"]
    qs2 = inventory_questions(partial)
    assert qs2 and all("有" in q and q.endswith("吗？") for q in qs2)
    for p in PANTRY:
        assert p not in "".join(qs2)


def test_n5_pool_and_tips_never_suggest_pantry():
    """盘点优先级池与「还差什么」提示都不向用户索要常备佐料。"""
    for seen in ([], ["小葱"], _all_common()[:10]):
        pool = _priority_pool(seen)
        assert pool, "真缺的常见食材仍应给出候选"
        for p in PANTRY:
            assert p not in pool
        assert len(pool) == len(set(pool))
    assert _priority_pool(_all_common()) == []      # 全知道 = 静默，不拿佐料凑数


# ---------- N6 系统时序：事件 schema 演进 ----------

def _future_event(prev, ts, hazard):
    """模拟 OTA 后新固件写的事件：多一个 schema_version 字段，整 dict 入哈希。"""
    body = {"ts": ts, "source": "patrol", "position": "kitchen",
            "scene": "灶台", "hazard": hazard, "confidence": "高",
            "score": 0.9, "verdict": {}, "actions": [], "evidence": "",
            "note": "", "schema_version": 2}
    h = hashlib.sha256(
        (prev + json.dumps(body, ensure_ascii=False, sort_keys=True)).encode()
    ).hexdigest()
    return dict(body, prev_hash=prev, hash=h), h


def test_n6_verify_tolerates_future_schema_fields(tmp_path):
    """固件 OTA 后旧复核器读新事件：不崩、不误报断链，按原样入哈希可验证。"""
    log = tmp_path / "ota.jsonl"
    e1, h1 = _future_event("", 100.0, "新固件事件一")
    e2, _ = _future_event(h1, 101.0, "新固件事件二")
    log.write_text(json.dumps(e1, ensure_ascii=False) + "\n"
                   + json.dumps(e2, ensure_ascii=False) + "\n", encoding="utf-8")
    res = verify_chain(log)                         # 旧实现：Event(**body) TypeError
    assert res == {"ok": True, "count": 2, "broken_at": None}


def test_n6_verify_reports_mismatch_instead_of_crashing_on_tamper(tmp_path):
    """给旧事件硬塞新字段（不改哈希）= 篡改：如实报 broken，不崩。"""
    log = tmp_path / "injected.jsonl"
    append_event(log, Event(ts=1.0, source="p", position="k", scene="s",
                            hazard="原件", confidence="高"))
    raw = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    raw["future_field"] = 1
    log.write_text(json.dumps(raw, ensure_ascii=False) + "\n", encoding="utf-8")
    res = verify_chain(log)
    assert res["ok"] is False and res["broken_at"] == 1
    assert res.get("reason") == "hash_mismatch"


def test_n6_non_dict_and_missing_field_lines_report_broken(tmp_path):
    """非 dict 行（数组/数字）与缺字段行都归类为 broken，不抛异常。"""
    for payload, reason in (("[1, 2]", "bad_event"),
                            ("123", "bad_event"),
                            ('{"ts": 1.0}', "hash_mismatch")):
        log = tmp_path / f"bad_{reason}_{abs(hash(payload))}.jsonl"
        log.write_text(payload + "\n", encoding="utf-8")
        res = verify_chain(log)
        assert res["ok"] is False and res["broken_at"] == 1
        assert res.get("reason") == reason