"""第十二轮·收尾缝（2026-12-18）：310 例之后再扫的六个剩余角落，dev mode。

F1 CookSession servings：份量进语音（死参数激活），非正数兜底
F2 settings._expand：`${VAR:-default}` 空值也回落（bash 语义）
F3 daily_summary since_ts 边界：ts==since 计入；未来事件口径写明
F4 append_event 目录型路径：明确 IsADirectoryError 快速失败
F5 replay：断链文件仍重放、executed⊆planned 且逐一执行
F6 inventory_questions：pantry 佐料（小葱）默认有，绝不再问
"""
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("KITCHEN_ENV", "dev")

from kitchen.cooking import CookSession, inventory_questions  # noqa: E402
from kitchen.events import Event, append_event  # noqa: E402


# ---------- F1 servings ----------

def test_f1_servings_spoken_and_guarded():
    spoken = []
    s = CookSession({"name": "菜", "steps": ["a", "b", "c"], "mins": 9},
                    {"voice": spoken.append, "screen": lambda m: None})
    s.start(now=1.0)
    assert "2人份" in spoken[-1]                            # 默认两人
    s4 = CookSession({"name": "菜", "steps": ["a", "b", "c"], "mins": 9},
                     {"voice": spoken.append, "screen": lambda m: None}, servings=4)
    s4.start(now=2.0)
    assert "4人份" in spoken[-1]
    s0 = CookSession({"name": "菜", "steps": ["a", "b", "c"], "mins": 9},
                     {"voice": lambda m: None, "screen": lambda m: None}, servings=0)
    assert s0.servings == 1                                  # 非正数兜底


# ---------- F2 expand ----------

def test_f2_expand_bash_semantics(monkeypatch):
    from kitchen import settings
    monkeypatch.setenv("F2_SET", "v")
    monkeypatch.setenv("F2_EMPTY", "")
    monkeypatch.delenv("F2_MISS", raising=False)
    assert settings._expand("${F2_SET:-d}") == "v"
    assert settings._expand("${F2_EMPTY:-d}") == "d"         # 空值也回落（修复点）
    assert settings._expand("${F2_MISS:-d}") == "d"
    assert settings._expand("${F2_MISS}") == ""              # 无 :- 未设为空串


# ---------- F3 since_ts 边界 ----------

def test_f3_since_boundary(tmp_path):
    from kitchen.briefing import daily_summary
    log = tmp_path / "day.jsonl"
    now = time.time()
    for ts, h in ((now - 5, "界内"), (now, "恰等"), (now + 1, "未来"),
                  (now - 7200, "昨天")):
        append_event(log, Event(ts=ts, source="p", position="k", scene="s",
                                hazard=h, confidence="高"))
    win = daily_summary(str(log), since_ts=now)
    assert "恰等" in win["top_hazards"] and "未来" in win["top_hazards"]
    assert "昨天" not in win["top_hazards"]
    assert daily_summary(str(log), since_ts=now - 4)["total"] == 2   # 恰等+未来，界内被排除


# ---------- F4 append 目录路径 ----------

def test_f4_append_to_directory_raises(tmp_path):
    with pytest.raises(IsADirectoryError):
        append_event(tmp_path, Event(ts=1.0, source="p", position="k", scene="s"))


# ---------- F5 replay ----------

def test_f5_replay_broken_chain_still_rows(tmp_path):
    import json
    from kitchen.replay import replay
    log = tmp_path / "broken.jsonl"
    ev = Event(ts=1.0, source="p", position="k", scene="s", hazard="干烧",
               confidence="高", score=0.9)
    append_event(log, ev)
    lines = log.read_text().splitlines()
    log.write_text(lines[0] + "\n" + '{"half": \n')          # 半行残留
    rows = replay(log, sinks={k: (lambda m: None) for k in
                              ("screen_alert", "voice_callout", "push",
                               "manual_confirm", "log_only")},
                  verbose=False)
    assert len(rows) == 1                                    # 好行照放
    r = rows[0]
    assert r["tier"] == "high" and r["planned"] == [
        "screen_alert", "voice_callout", "push"]
    assert set(r["executed"]) <= set(r["planned"])            # 执行不越计划


# ---------- F6 pantry 不问 ----------

def test_f6_pantry_never_asked():
    from kitchen.cooking import PANTRY
    qs = inventory_questions(["小葱"])
    text = "".join(qs)
    for p in ("小葱", "生抽", "醋"):
        assert p not in text                                   # 佐料默认有，不问
    assert any("肉" in q or "菜" in q for q in qs)             # 问的是真缺的主材
