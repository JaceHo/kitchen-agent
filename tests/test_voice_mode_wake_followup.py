#!/usr/bin/env python3
"""「语音模式，<问题>」被常驻 ASR 拆成两段时的首问接续回归（2026-12-26）。

真板 20:41 复现：用户说「语音模式，西红柿炒蛋需要炒多久」，3.5s 重叠窗口只
先识别出「语音模式。」，裸唤醒立刻启动 Omni 后只回了「我在，你说」；1.7–2.5s
后才出现的问题窗口已被 Omni 开局清空，用户被迫重复问题。
修复后：ambient 裸唤醒先保留 3.2s 等待窗，把拆出来的后续问题合并为首问送进
Omni；超时没有后续才按裸唤醒启动。
"""
from __future__ import annotations

import queue
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kitchen import board_ui  # noqa: E402
from test_recipe_voice_sota_p0_p1 import (  # noqa: E402
    _base_kwargs, _events, _make_ui, _recipe_ready,
)


def _run_split_case(tmp_path, chunks, *, followup_delay=0.15, timeout=6.0):
    ui, _ = _make_ui()
    ui.omni_available = True
    _recipe_ready(ui)
    ui.render()
    q: queue.Queue = queue.Queue()
    q.put(chunks[0])
    started: list[dict] = []
    spoken: list[str] = []
    state = {"t0": time.monotonic(), "sent_followup": False}

    def start_fn(ctx):
        started.append(dict(ctx))
        return {"ok": True, "session_id": 71, "mode": "inline"}

    def need_exit():
        now = time.monotonic()
        if (len(chunks) > 1 and not state["sent_followup"]
                and now - state["t0"] >= followup_delay):
            state["sent_followup"] = True
            q.put(chunks[1])
        return bool(started) or now - state["t0"] > timeout

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=need_exit,
        **_base_kwargs(
            tmp_path, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
            omni_start_fn=start_fn, omni_stop_fn=lambda: None,
        ),
    )
    return ui, started, _events(tmp_path), spoken


def test_split_voice_mode_wake_merges_followup_as_initial_question(tmp_path):
    ui, started, evs, spoken = _run_split_case(
        tmp_path, ["语音模式。", "西红柿炒蛋需要炒多久"])
    assert len(started) == 1, started
    ctx = started[0]
    assert ctx["initial_question"] == "西红柿炒蛋需要炒多久"
    assert ctx["trigger"] == "wake" and ctx["wake_word"] == "语音模式"
    assert ctx["page"] == "recipe" and ctx["dish"] == "计时菜A"
    assert ui.omni_state in ("connecting", "active")
    assert "正在回答你的问题，不用重复" in ui.recipe_status
    assert any(e["event"] == "voice_wake_pending" and e.get("wake") == "语音模式"
               for e in evs)
    assert any(e["event"] == "voice_wake_followup"
               and e.get("text") == "西红柿炒蛋需要炒多久" for e in evs)
    assert not any(e["event"] == "voice_wake_timeout" for e in evs)
    omni = [e for e in evs if e["event"] == "omni_start"]
    assert len(omni) == 1
    assert omni[0].get("has_initial_question") is True
    assert omni[0].get("question") == "西红柿炒蛋需要炒多久"
    assert not any("没听懂" in s or "我在，你说" in s for s in spoken), spoken


def test_split_followup_with_repeated_wake_prefix_is_stripped(tmp_path):
    ui, started, evs, spoken = _run_split_case(
        tmp_path, ["小灵。", "小灵，西红柿炒蛋需要炒多久"])
    assert len(started) == 1, started
    assert started[0]["initial_question"] == "西红柿炒蛋需要炒多久"
    assert started[0]["wake_word"] == "小灵"
    assert any(e["event"] == "voice_wake_followup"
               and e.get("wake") == "小灵" for e in evs)
    assert not any("我在，你说" in s for s in spoken), spoken


def test_bare_wake_without_followup_starts_listening_after_grace(tmp_path):
    ui, started, evs, spoken = _run_split_case(
        tmp_path, ["语音模式。"], timeout=7.0)
    assert len(started) == 1, started
    assert not started[0].get("initial_question"), started[0]
    assert started[0]["wake_word"] == "语音模式"
    assert "语音模式已开启：我在听" in ui.recipe_status
    assert any(e["event"] == "voice_wake_timeout" for e in evs)
    assert not any(e["event"] == "voice_wake_followup" for e in evs)
    assert not any("没听懂" in s for s in spoken), spoken