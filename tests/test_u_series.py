"""第八轮·U 系列（2026-12-18）：并发/脏数据/确定性排序的剩余缝，dev mode。

U1 CookSession 全双工并发：ASR 线程 × tick 线程同会话，状态单调无竞态
U2 actions.tier_of 脏 score：None/字符串/NaN 保守归 low，绝不崩
U3 settings ${VAR} / ${VAR:-default} 展开
U4 inventory_questions 池边界：空输入出通用问题、max_q/per_q 截断
U5 CookSession 脏计时器守卫：非列表/缺字段/越界/非正秒全部静默丢弃
U6 daily_summary 平局确定性：同计数按 hazard 字典序，简报不抖动
"""
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.actions import run as arun, tier_of  # noqa: E402
from kitchen.briefing import daily_summary  # noqa: E402
from kitchen.cooking import CookSession, inventory_questions  # noqa: E402
from kitchen.events import Event, append_event  # noqa: E402


# ---------- U1 全双工并发 ----------

def test_u1_concurrent_asr_and_tick_threads():
    dish = {"name": "并发菜", "steps": [f"s{i}" for i in range(1, 41)], "mins": 10,
            "timers": [{"at": 5, "sec": 2}, {"at": 10, "sec": 2}]}
    spoken = []
    s = CookSession(dish, {"voice": lambda m: spoken.append(m),
                           "screen": lambda m: None})
    errs = []

    def worker(k):
        try:
            for i in range(15):
                s.handle("下一步", now=1000.0 + k * 100 + i)
                s.tick(now=1000.0 + k * 100 + i)
        except Exception as e:  # noqa: BLE001
            errs.append(repr(e))

    s.start(now=1000.0)
    ths = [threading.Thread(target=worker, args=(k,)) for k in range(4)]
    [t.start() for t in ths]
    [t.join() for t in ths]
    assert not errs
    assert 0 <= s.idx <= len(s.steps)           # 越界守护
    assert s.idx >= 15                          # 真前进了（dedup 不会清零进度）
    # 步序号列单调：从语音里抽「第k步」出现的最大序号不回退
    spoken_max = max((int(m.split("第")[1].split("步")[0]) for m in spoken
                      if m.startswith("第") and "步" in m), default=0)
    assert spoken_max <= s.idx + 1             # 播报与终态自洽


# ---------- U2 脏 score ----------

@pytest.mark.parametrize("bad", [None, "high", "NaN-str", object()])
def test_u2_tier_of_dirty_scores_never_raise(bad):
    assert tier_of(bad) == "low"


def test_u2_nan_score_runs_low():
    assert tier_of(float("nan")) == "low"
    ev = Event(ts=0.0, source="p", position="k", scene="s", hazard="h",
               confidence="高", score=float("nan"))
    assert arun(ev, {"log_only": lambda m: None}) == ["log_only"]


def test_u2_numeric_boundary_still_exact():
    assert tier_of(0.75) == "high" and tier_of(0.74) == "mid"
    assert tier_of(0.40) == "mid" and tier_of(0.39) == "low"


# ---------- U3 settings 展开 ----------

def test_u3_env_expansion(monkeypatch):
    from kitchen import settings
    monkeypatch.setenv("U_VAR", "hello")
    monkeypatch.delenv("U_MISS", raising=False)
    assert settings._expand("${U_VAR}/x") == "hello/x"
    assert settings._expand("${U_MISS:-fallback}") == "fallback"
    assert settings._expand(123) == 123          # 非字符串原样返回


# ---------- U4 questions 边界 ----------

def test_u4_questions_boundaries():
    q0 = inventory_questions([])
    assert q0 and all("有" in q and "吗" in q for q in q0)   # 空库存也出通用问题
    one = inventory_questions(["西红柿"], max_q=1, per_q=2)
    assert len(one) == 1
    single = inventory_questions(["西红柿"], max_q=1, per_q=1)
    assert single[0].endswith("吗？") and "、" not in single[0]


# ---------- U5 脏计时器守卫 ----------

@pytest.mark.parametrize("timers", [
    None, "oops", [1, 2],
    [{"no_at": 1}], [{"at": "一", "sec": 2}], [{"at": 99, "sec": 2}],
    [{"at": 0, "sec": 2}], [{"at": 1, "sec": -5}], [{"at": 1}],
])
def test_u5_dirty_timers_silently_dropped(timers):
    d = {"name": "x", "steps": ["a", "b"], "mins": 3}
    if timers is not None:
        d["timers"] = timers
    s = CookSession(d, {"voice": lambda m: None, "screen": lambda m: None})
    assert s.timers == []


def test_u5_valid_timer_kept_alongside_dirty():
    d = {"name": "x", "steps": ["a", "b"], "mins": 3,
         "timers": [{"at": 9, "sec": 2}, {"at": 2, "sec": 5}, "junk"]}
    s = CookSession(d, {"voice": lambda m: None, "screen": lambda m: None})
    assert s.timers == [{"at": 2, "sec": 5}]


# ---------- U6 简报平局确定性 ----------

def test_u6_tie_break_deterministic(tmp_path):
    log = tmp_path / "tie.jsonl"
    now = time.time()
    for name in ("C隐患", "A隐患", "B隐患"):     # 故意乱序插入
        append_event(log, Event(ts=now, source="p", position="k", scene="s",
                                hazard=name, confidence="高"))
    assert daily_summary(str(log))["top_hazards"] == ["A隐患", "B隐患", "C隐患"]
    shuffled = tmp_path / "tie2.jsonl"           # 再来一遍反序，结果必须相同
    for name in ("B隐患", "C隐患", "A隐患"):
        append_event(shuffled, Event(ts=now, source="p", position="k", scene="s",
                                     hazard=name, confidence="高"))
    assert (daily_summary(str(shuffled))["top_hazards"]
            == daily_summary(str(log))["top_hazards"])
