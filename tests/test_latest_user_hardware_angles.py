#!/usr/bin/env python3
"""当前最新用户使用 case · 六角度真硬件声学回环（dev mode）。

链路：用户口述 → macOS `say` → Mac mini Speaker → 空气 → UGREEN USB 麦克风 →
真 SenseVoiceSmall ONNX ASR → ZaoLing 主循环。

- **真实硬件**：仅麦克风输入/Speaker 输出与 SenseVoice ASR 走物理链路；
- **其余模型全部确定性 mimic**：VLM 识别、菜谱推荐、视觉核对、手机补图、MiniCPM-o
  均不调用远端；本文件只用本地 relation / nutrition / diet_memory / experience_memory；
- 六个刁钻角度（当前最新功能，不与已有 H/C/E/F/G 套件重复）：
  N1 场景/故事/用户旅程：口述「记一下这顿 西红柿炒鸡蛋」→ 今日营养粗估 →
       缺口推荐 → 改份数 → UI 重启保留 → 清空 → 再次重启为空；审计/经验视图/哈希链
  N2 场景/故事 + 厨房时序：相似换菜 → 缺食材替代建议（不改菜/不改池）→ 真语音开做 →
       做菜中相似换菜必须被拒、步骤与审计不被污染；relation 阶段零 VLM/推荐模型调用，
      开做后视觉核对只按步骤事件走确定性 mock
  N3 用户时序/系统时序 + 长期记忆：跨 20 天饮食证据 + Action Memory 聚合 →
       真语音「我的饮食习惯」看到时间衰减排序与常用份数/步骤/语音计数且无原文泄露；
       「清空经验记录」只清摘要快照，不动饮食原始日志/档案，哈希链保持可复核
  N4 用户时序/系统时序：做菜中断电重启（新旧 UI 实例 + resume.json）不自动开做，
       真语音「继续做」才恢复，计时按续做此刻重新计满而不是按断电前旧锚点立刻响；
       计时只响一次，真语音「下一步」继续，审计链完整
  N5 用户时序/系统时序（跨天）：昨晚的饮食记录在今日营养查询中归零，但「最近吃了什么」
       与「我的饮食习惯」仍保留；纯查询不写审计、不删旧记录
  N6 厨房时序/用户时序：做菜未完成时真语音「吃完了」绝不抢记账；第 1 步计时只响一次；
       完成全部步骤后真语音「开饭」才记当前菜，饮食/审计链正确

前置：dev profile、`~/code/ai/voice-venv` 与 SenseVoice 模型、上述声学设备在线。
缺任一条件整文件自动 skip（不伪装通过）；关闭用 `KITCHEN_TEST_HARDWARE=0`。
运行：
  KITCHEN_DEV_MIMIC=0 KITCHEN_TEST_HARDWARE=1 pytest tests/test_latest_user_hardware_angles.py -q
"""
from __future__ import annotations

import json
import queue
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kitchen import (  # noqa: E402
    audit_log, board_ui, continuity, cooking, diet_dialogue, diet_memory,
    experience_memory, voice_flow,
)
from test_current_hardware_angles import acoustic  # noqa: E402,F401
from test_hardware_dev_angles import (  # noqa: E402
    _base_kwargs, _events, _make_ui, _press, _recipe_ready,
)

DISH_TOMATO_EGG = {
    "name": "西红柿炒鸡蛋", "mins": 10,
    "needs": ["西红柿", "鸡蛋"], "missing": [], "used": ["西红柿", "鸡蛋"],
    "tags": ["家常", "快"],
    "steps": ["西红柿切块", "炒鸡蛋", "合炒调味"], "timers": [],
}
DISH_POTATO = {
    "name": "酸辣土豆丝", "mins": 10,
    "needs": ["土豆"], "missing": ["土豆"], "used": [],
    "tags": ["家常", "素", "辣"],
    "steps": ["土豆切丝", "下锅翻炒"], "timers": [],
}
DISH_TIMER = {
    "name": "计时回锅肉", "mins": 8,
    "needs": ["鸡蛋"], "missing": [], "used": ["鸡蛋"],
    "tags": ["家常"], "steps": ["下锅", "炒匀", "装盘"],
    "timers": [{"at": 1, "sec": 2, "say": "该翻面了"}],
}


def _say(acoustic, text: str, tag: str) -> str:
    res = acoustic.roundtrip(text, tag=tag)
    assert res["meta"]["out_device"] == "Mac mini Speakers", res
    assert res["meta"]["in_device"] == "UGREEN USB MIC-CM564", res
    assert res["text"].strip(), f"真 ASR 空结果：{text}"
    return res["text"]


def _drive(tmp_path, ui, turns, *, expect_end=None, extra=None,
           timeout=12.0, on_live=None):
    """把真实 ASR 识别出的文本按顺序投进 voice_queue，并驱动 UI 主循环。

    第一句立即投递；后一句等前一句产生播报后投递（2s 兜底），模拟真人逐句说。
    `on_live(st, q)` 可在每轮主循环注入额外时序动作（如计时/按键/下一句）。
    """
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    st = {"i": 0, "last": 0, "pushed_at": time.time(), "t0": time.time()}

    def live():
        if callable(on_live):
            on_live(st, q)
        now = time.time()
        if st["i"] < len(turns) and (
                st["i"] == 0 or len(spoken) > st["last"]
                or now - st["pushed_at"] > 2.0):
            q.put(turns[st["i"]])
            st["i"] += 1
            st["last"] = len(spoken)
            st["pushed_at"] = now
        return None

    def done():
        if time.time() - st["t0"] > timeout:
            return True
        if st["i"] < len(turns):
            return False
        if expect_end is not None:
            return bool(expect_end(spoken, ui, q))
        return len(spoken) >= len(turns) and time.time() - st["pushed_at"] > 0.15

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
            **(extra or {}),
        ),
    )
    return spoken, q, st


def _audit_action_count(path: Path, kind: str, action: str) -> int:
    return sum(1 for e in audit_log.read_audit(path)
               if e.get("kind") == kind and e.get("action") == action)


# ══════════════════════════════════════════════════════════════════════
# N1 · 场景/故事 + 用户旅程：饮食记忆闭环 + 重启持久化 + 透明清空
# ══════════════════════════════════════════════════════════════════════
def test_n1_story_diet_memory_real_asr_restart_and_clear(tmp_path, acoustic):
    log_h = _say(acoustic, "记一下这顿 西红柿炒鸡蛋", "n1_log")
    query_h = _say(acoustic, "今天营养怎么样", "n1_query")
    gap_h = _say(acoustic, "还能吃什么", "n1_gap")
    fix_h = _say(acoustic, "改成1人份", "n1_fix")
    clear_h = _say(acoustic, "清空饮食记录", "n1_clear")
    assert diet_dialogue.classify_diet_intent(log_h) == "diet_log"
    assert diet_dialogue.extract_dish(log_h) == "西红柿炒鸡蛋", log_h
    assert diet_dialogue.classify_diet_intent(query_h) == "diet_query"
    assert diet_dialogue.classify_diet_intent(gap_h) == "diet_gap"
    assert diet_dialogue.classify_diet_intent(fix_h) == "diet_correct_servings"
    assert diet_dialogue.classify_diet_intent(clear_h) == "diet_clear"

    ui, _ = _make_ui()
    ui.page = "recipe"
    ui.pool.clear()
    ui.add_ingredients(["西红柿", "鸡蛋", "青菜", "豆腐"], "camera")
    spoken, _, _ = _drive(
        tmp_path, ui, [log_h, query_h, gap_h, fix_h],
        expect_end=lambda s, u, q: (
            len(s) >= 4 and "已改成" in s[-1]
            and isinstance(u.diet_summary, dict)
            and int(u.diet_summary.get("meals", 0) or 0) == 1),
    )
    assert any("记下了：西红柿炒鸡蛋" in s and "粗估" in s and "±30%" in s
               for s in spoken), spoken
    assert any("今天已记1顿" in s and "蛋白质" in s for s in spoken), spoken
    assert any("按今天的缺口" in s and ("食材齐" in s or "下一顿" in s)
               for s in spoken), spoken
    assert any("已改成1人份" in s and "西红柿炒鸡蛋" in s for s in spoken), spoken

    diet_path = tmp_path / diet_memory.DEFAULT_LOG_NAME
    dm = diet_memory.DietMemory(diet_path)
    rows = dm.entries()
    assert len(rows) == 1 and rows[0]["dish"] == "西红柿炒鸡蛋"
    assert float(rows[0]["servings"]) == 1.0 and dm.verify()["ok"] is True

    ev = _events(tmp_path)
    kinds = [e.get("event") for e in ev]
    for name in ("diet_logged", "diet_query", "diet_gap_recommend", "diet_corrected"):
        assert name in kinds, kinds
    # harness 按页面裁剪的动作视图：recipe 可 gap_recommend，patrol/audit 不可
    cycles = [e for e in ev if e.get("event") == "harness_cycle"
              and e.get("kind") == "diet_changed"]
    assert cycles and cycles[-1].get("action_views")
    views = cycles[-1]["action_views"]
    assert set(views) == {"patrol", "recipe", "audit"}, views
    assert "gap_recommend" in views["recipe"]
    assert "gap_recommend" not in views["patrol"]
    assert "gap_recommend" not in views["audit"]
    # 审计链：只有记忆变更进入 diet 审计，且不带照片
    audit_path = tmp_path / "audit.jsonl"
    assert audit_log.verify_audit_chain(audit_path)["ok"] is True
    diet_audit = [e for e in audit_log.read_audit(audit_path)
                  if e.get("kind") == "diet"]
    assert {e.get("action") for e in diet_audit} >= {"log", "correct"}
    assert all(not e.get("photo") for e in diet_audit), diet_audit

    # 模拟 UI 重启：同一目录新实例加载到 1 顿并恢复今日汇总
    ui2, _ = _make_ui()
    ui2.page = "recipe"
    ui2.pool.clear()
    ui2.add_ingredients(["西红柿", "鸡蛋", "青菜", "豆腐"], "camera")
    before = len(_events(tmp_path))
    spoken2, _, _ = _drive(
        tmp_path, ui2, [query_h],
        expect_end=lambda s, u, q: any("今天已记1顿" in x for x in s),
    )
    assert any("今天已记1顿" in x and "蛋白质" in x for x in spoken2), spoken2
    loaded = [e for e in _events(tmp_path)[before:] if e.get("event") == "diet_loaded"]
    assert loaded and loaded[0]["entries"] == 1
    assert loaded[0]["meals_today"] == 1 and loaded[0]["chain_ok"] is True

    # 透明清空 + 第三次启动：记录归零、审计链仍完整
    spoken3, _, _ = _drive(
        tmp_path, ui2, [clear_h],
        expect_end=lambda s, u, q: any("已清空饮食记录" in x for x in s),
    )
    assert any("已清空饮食记录" in x and "家庭营养档案保留" in x
               for x in spoken3), spoken3
    assert len(diet_memory.DietMemory(diet_path).entries()) == 0
    assert _audit_action_count(audit_path, "diet", "clear") == 1

    ui3, _ = _make_ui()
    ui3.page = "recipe"
    before = len(_events(tmp_path))
    spoken4, _, _ = _drive(
        tmp_path, ui3, [query_h],
        expect_end=lambda s, u, q: any("还没有饮食记录" in x for x in s),
    )
    assert any("还没有饮食记录" in x for x in spoken4), spoken4
    loaded3 = [e for e in _events(tmp_path)[before:] if e.get("event") == "diet_loaded"]
    assert loaded3 and loaded3[0]["entries"] == 0 and loaded3[0]["meals_today"] == 0
    assert audit_log.verify_audit_chain(audit_path)["ok"] is True


# ══════════════════════════════════════════════════════════════════════
# N2 · 场景/故事 + 厨房时序：相似换菜 → 替代提示 → 开做 → 做菜中拦截
# ══════════════════════════════════════════════════════════════════════
def test_n2_story_relation_similar_substitute_and_cooking_guard_real_asr(tmp_path, acoustic):
    similar_h = _say(acoustic, "换一道类似的", "n2_similar")
    sub_h = _say(acoustic, "没有西红柿怎么办", "n2_sub")
    start_h = _say(acoustic, "开始做", "n2_start")
    block_h = _say(acoustic, "换一道类似的", "n2_block")
    assert voice_flow.is_similar_dish_command(similar_h) is True
    assert voice_flow.parse_substitute_request(sub_h) == "西红柿", sub_h
    assert voice_flow.classify_recipe_choice(start_h, ["西红柿炒鸡蛋"])[0] == "start"
    assert voice_flow.is_similar_dish_command(block_h) is True

    live = tmp_path / "live.jpg"
    live.write_bytes(b"jpeg-frame")
    ui, _ = _make_ui()
    ui.page = "recipe"
    ui.set_recipe(["西红柿", "鸡蛋"], [dict(DISH_TOMATO_EGG), dict(DISH_POTATO)],
                  frame=str(live))
    ui.set_live_frame(str(live), now=1.0)
    ui.render()

    rec_calls: list[list[str]] = []
    recog_calls: list[str] = []
    vis_calls: list[dict] = []

    def recognize(path):
        recog_calls.append(str(path))
        return {"ingredients": [], "notes": ""}

    def recommend(names):
        rec_calls.append(list(names))
        return {"dishes": [], "message": ""}

    def visual_verify(frame, meta=None):
        vis_calls.append(dict(meta or {}))
        return {"checked": True, "matches": "yes", "confidence": "高",
                "observation": "mock 与步骤一致"}

    extra = dict(recognize_fn=recognize, recommend_fn=recommend,
                 visual_verify_fn=visual_verify, visual_verify_async=False,
                 step_verify_min_interval=0.0)
    audit_path = tmp_path / "audit.jsonl"

    # 1) 相似换菜：只替换当前位、不改变食材池、不调推荐/识别模型
    spoken1, _, _ = _drive(
        tmp_path, ui, [similar_h], extra=extra,
        expect_end=lambda s, u, q: any("换成" in x and "共有" in x for x in s),
    )
    replaced = dict(ui.dishes[0])
    assert replaced["name"] != "西红柿炒鸡蛋", replaced
    assert replaced.get("similar_to") == "西红柿炒鸡蛋"
    assert float(replaced.get("similar_score") or 0) > 0
    assert replaced.get("used"), replaced
    assert ui.similar_steps == 1 and ui.dish_idx == 0 and ui.cook is None
    assert "西红柿炒鸡蛋" in ui.similar_seen and replaced["name"] in ui.similar_seen
    assert sorted(ui.pool.active_names()) == sorted(["西红柿", "鸡蛋"])
    assert any("换成了" + replaced["name"] in x or "换成" + replaced["name"] in x
               for x in spoken1), spoken1
    assert not rec_calls and not recog_calls and not vis_calls
    assert _audit_action_count(audit_path, "select", "similar_dish") == 1
    ev = _events(tmp_path)
    sim_ev = [e for e in ev if e.get("event") == "recipe_similar_dish"]
    assert sim_ev and sim_ev[-1]["ok"] is True
    assert sim_ev[-1]["anchor"] == "西红柿炒鸡蛋"
    assert sim_ev[-1]["dish"] == replaced["name"]
    assert audit_log.verify_audit_chain(audit_path)["ok"] is True

    # 2) 缺食材替代建议：只回答搭配建议，不换菜、不改池、不写 select 审计
    before_pool = list(ui.pool.active_names())
    before_dishes = json.dumps(ui.dishes, ensure_ascii=False, sort_keys=True)
    before_similar_steps = ui.similar_steps
    before_events = len(_events(tmp_path))
    spoken2, _, _ = _drive(
        tmp_path, ui, [sub_h], extra=extra,
        expect_end=lambda s, u, q: any(
            "同属" in x or "找不到合适" in x or "不是营养等价" in x for x in s),
    )
    assert any(("同属" in x and "不是营养等价" in x) or "找不到合适" in x
               for x in spoken2), spoken2
    assert list(ui.pool.active_names()) == before_pool
    assert json.dumps(ui.dishes, ensure_ascii=False, sort_keys=True) == before_dishes
    assert ui.similar_steps == before_similar_steps and ui.cook is None
    sub_ev = [e for e in _events(tmp_path)[before_events:]
              if e.get("event") == "recipe_substitute_hint"]
    assert sub_ev and sub_ev[-1]["target"] == "西红柿"
    assert sub_ev[-1]["found"] is True
    assert sub_ev[-1]["candidates"], sub_ev[-1]
    assert _audit_action_count(audit_path, "select", "substitute") == 1
    assert _audit_action_count(audit_path, "select", "similar_dish") == 1
    assert not rec_calls and not recog_calls and not vis_calls

    # 3) 真语音开做：进入第 1 步；视觉验证仅按步骤事件触发（确定性 mock）
    dish_name = ui.dishes[0]["name"]
    spoken3, _, _ = _drive(
        tmp_path, ui, [start_h], extra=extra,
        expect_end=lambda s, u, q: (
            u.cook is not None and u.cook.idx == 1
            and any("第1步" in x for x in s)),
    )
    assert ui.cook is not None and ui.cook.idx == 1 and not ui.cook.done
    assert ui.cook_step == ui.dishes[0]["steps"][0]
    assert any("第1步" in x for x in spoken3), spoken3
    assert any(dish_name in x for x in spoken3), spoken3
    assert not rec_calls and not recog_calls
    assert all(call.get("kind") == "step_verify" for call in vis_calls), vis_calls

    # 4) 做菜中再喊「换一道类似的」：必须拦住，不改菜、不改步骤、不写 select 审计
    idx_before, step_before = ui.cook.idx, ui.cook_step
    fired_before = set(ui.cook._fired)
    before_events = len(_events(tmp_path))
    before_audit = len(audit_log.read_audit(audit_path))
    spoken4, _, _ = _drive(
        tmp_path, ui, [block_h], extra=extra,
        expect_end=lambda s, u, q: any("正在做菜" in x for x in s),
    )
    assert any("正在做菜" in x and "先做完" in x for x in spoken4), spoken4
    assert ui.dishes[0]["name"] == dish_name
    assert ui.dish_idx == 0
    assert ui.cook is not None and ui.cook.idx == idx_before
    assert ui.cook_step == step_before and not ui.cook.done
    assert set(ui.cook._fired) == fired_before
    blocked = [e for e in _events(tmp_path)[before_events:]
               if e.get("event") == "recipe_similar_dish"]
    assert blocked and blocked[-1]["ok"] is False
    assert blocked[-1]["reason"] == "cooking"
    assert len(audit_log.read_audit(audit_path)) == before_audit, \
        "做菜中被拒绝的相似换菜不能污染 select 审计"
    assert _audit_action_count(audit_path, "select", "similar_dish") == 1
    assert not rec_calls and not recog_calls
    assert audit_log.verify_audit_chain(audit_path)["ok"] is True


# ══════════════════════════════════════════════════════════════════════
# N3 · 用户时序 + 长期记忆：时间衰减 / Action Memory / 透明清空
# ══════════════════════════════════════════════════════════════════════
def test_n3_long_term_experience_decay_action_memory_and_clear_real_asr(tmp_path, acoustic):
    exp_h = _say(acoustic, "我的饮食习惯", "n3_exp")
    clear_h = _say(acoustic, "清空经验记录", "n3_clear")
    assert diet_dialogue.classify_diet_intent(exp_h) == "diet_experience"
    assert diet_dialogue.classify_diet_intent(clear_h) == "diet_experience_clear"

    now = time.time()
    diet_path = tmp_path / diet_memory.DEFAULT_LOG_NAME
    dm = diet_memory.DietMemory(diet_path, now_fn=lambda: now)
    # 20 天前 1 顿 vs 最近 2 天 2 顿：按 14 天半衰期，最近这道必须排第一
    dm.log_meal("西红柿炒鸡蛋", 2.0, ts=now - 20 * 86400)
    dm.log_meal("蒜蓉青菜", 2.0, ts=now - 2 * 86400)
    dm.log_meal("蒜蓉青菜", 2.0, ts=now - 1 * 86400)
    assert dm.verify()["ok"] is True

    audit_path = tmp_path / "audit.jsonl"
    secret = "原始语音文本不应进经验摘要"
    for i, row in enumerate([
        {"ts": now - 86400, "kind": "cook", "action": "start", "title": "开始做",
         "summary": "", "meta": {"dish": "蒜蓉青菜", "via": "button"}},
        {"ts": now - 86400 + 10, "kind": "cook", "action": "step", "title": "步骤",
         "summary": "", "meta": {"dish": "蒜蓉青菜", "via": "voice", "text": secret}},
        {"ts": now - 86400 + 20, "kind": "cook", "action": "step", "title": "步骤",
         "summary": "", "meta": {"dish": "蒜蓉青菜", "via": "button"}},
        {"ts": now - 86400 + 30, "kind": "cook", "action": "done", "title": "完成",
         "summary": "", "meta": {"dish": "蒜蓉青菜", "via": "voice"}},
        {"ts": now - 3600, "kind": "select", "action": "switch_dish", "title": "换菜",
         "summary": "", "meta": {"dish": "酸辣土豆丝", "source": "voice",
                                 "text": secret}},
        {"ts": now - 1800, "kind": "select", "action": "switch_dish", "title": "换菜",
         "summary": "", "meta": {"dish": "蒜蓉青菜", "source": "voice",
                                 "text": secret}},
        {"ts": now - 600, "kind": "diet", "action": "correct", "title": "改份数",
         "summary": "", "meta": {"event": "diet_corrected", "source": "voice"}},
    ]):
        audit_log.append_audit(audit_path, row)
    ui_path = tmp_path / "ui_events.jsonl"
    ui_rows = [
        {"ts": now - 3000, "event": "voice_select", "source": "voice", "text": secret},
        {"ts": now - 2000, "event": "voice_empty", "source": "ambient", "text": secret},
        {"ts": now - 1000, "event": "voice_select_rejected", "source": "voice"},
    ]
    ui_path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n"
                              for r in ui_rows), encoding="utf-8")

    exp_path = tmp_path / experience_memory.DEFAULT_LOG_NAME
    em = experience_memory.ExperienceMemory(
        exp_path, diet_path=diet_path, audit_path=audit_path,
        profile_path=tmp_path / diet_memory.DEFAULT_PROFILE_NAME,
        ui_events_path=ui_path, now_fn=lambda: now)
    first = em.refresh()
    assert first["stored"] is True and first["snapshot_count"] == 1
    assert first["frequent_dishes"][0]["dish"] == "蒜蓉青菜"
    assert first["frequent_dishes"][0]["count"] == 2
    assert first["action_stats"]["common_servings"]["servings"] == 2.0
    diet_before = diet_path.read_bytes()
    snapshot_blob = exp_path.read_text(encoding="utf-8")
    assert secret not in snapshot_blob
    assert '"text"' not in snapshot_blob
    assert '"audio"' not in snapshot_blob and '"photo"' not in snapshot_blob

    ui, _ = _make_ui()
    ui.page = "recipe"
    spoken, _, _ = _drive(
        tmp_path, ui, [exp_h, clear_h],
        expect_end=lambda s, u, q: any("已清空饮食经验摘要" in x for x in s),
    )
    exp_reply = [s for s in spoken if "最常做" in s and "蒜蓉青菜" in s]
    assert exp_reply, spoken
    text = exp_reply[0]
    assert "最常做 蒜蓉青菜×2" in text, text
    assert "蒜蓉青菜" in text.split("最常做", 1)[1][:20]
    assert "常用2人份" in text, text
    assert "步骤按钮2/语音2" in text, text
    assert "换菜2次" in text and "改份数1次" in text, text
    assert "语音成功1/3" in text, text
    assert "可清空" in text and "非医疗建议" in text, text
    assert secret not in text, "经验查询回复泄露原始语音/审计文本"
    assert any("已清空饮食经验摘要" in s and "饮食记录和家庭档案保留" in s
               for s in spoken), spoken

    # 清空只清 experience 快照，不动饮食原始日志/家庭档案；审计链可复核
    assert not experience_memory.ExperienceMemory(
        exp_path, diet_path=diet_path).entries()
    assert diet_path.read_bytes() == diet_before
    assert len(diet_memory.DietMemory(diet_path).entries()) == 3
    assert _audit_action_count(audit_path, "diet", "experience_clear") == 1
    assert audit_log.verify_audit_chain(audit_path)["ok"] is True
    ev = _events(tmp_path)
    assert any(e.get("event") == "experience_query" for e in ev)
    assert any(e.get("event") == "experience_cleared" for e in ev)


# ══════════════════════════════════════════════════════════════════════
# N4 · 用户时序/系统时序：断电重启续做 + 计时重新计满 + 语音下一步
# ══════════════════════════════════════════════════════════════════════
def test_n4_restart_resume_rearms_timer_fresh_then_voice_next_real_asr(tmp_path, acoustic):
    start_h = _say(acoustic, "开始做", "n4_start")
    cont_h = _say(acoustic, "继续做", "n4_continue")
    next_h = _say(acoustic, "下一步", "n4_next")
    assert continuity.is_resume_request(cont_h) is True, cont_h
    assert continuity.is_continue_next_phrase(cont_h) is True
    assert voice_flow.classify_intent(next_h) == "cook_cmd"

    resume_path = tmp_path / "resume.json"
    ui1, _ = _make_ui()
    _recipe_ready(ui1, [dict(DISH_TIMER)], ingredients=["鸡蛋"])
    _drive(
        tmp_path, ui1, [start_h], extra={"resume_path": str(resume_path)},
        expect_end=lambda s, u, q: u.cook is not None and u.cook.idx == 1,
    )
    assert ui1.cook is not None and ui1.cook.idx == 1 and not ui1.cook.done
    saved = continuity.load_resume(str(resume_path))
    assert saved and saved.get("cook"), "退出时未落盘未完做菜快照"
    snap = (saved["cook"].get("snapshot") or {})
    assert snap.get("idx") == 1 and snap.get("name") == "计时回锅肉"
    # 模拟“断电”：旧进程已不存在；等待超过旧计时 2s，确保重启后不能凭旧锚点立即补响
    time.sleep(2.15)

    ui2, _ = _make_ui()
    ui2.page = "recipe"
    state = {"saw_no_cook": False, "restored_at": 0.0, "next_sent": False,
             "next_sent_at": 0.0, "fired_at": 0.0}

    def on_live(st, q):
        if ui2.cook is None and not state["restored_at"]:
            state["saw_no_cook"] = True
        if ui2.cook is not None and state["restored_at"] == 0.0:
            state["restored_at"] = time.time()
            assert ui2.cook.idx == 1
        if (state["restored_at"] and ui2.cook is not None
                and 1 in ui2.cook._fired and state["fired_at"] == 0.0):
            state["fired_at"] = time.time()
        if (state["fired_at"] and not state["next_sent"]
                and time.time() - state["fired_at"] >= 0.35):
            q.put(next_h)
            state["next_sent"] = True
            state["next_sent_at"] = time.time()

    events_before = len(_events(tmp_path))
    spoken2, _, _ = _drive(
        tmp_path, ui2, [cont_h], extra={"resume_path": str(resume_path)},
        on_live=on_live,
        expect_end=lambda s, u, q: (
            u.cook is not None and u.cook.idx == 2 and "炒匀" in u.cook_step
            and any("第2步" in x for x in s)),
        timeout=12.0,
    )
    new_ev = _events(tmp_path)[events_before:]
    loaded = [e for e in new_ev if e.get("event") == "resume_loaded"]
    assert loaded and loaded[0]["has_cook"] is True and loaded[0]["idx"] == 1
    assert loaded[0]["dish"] == "计时回锅肉"
    resumes = [e for e in new_ev if e.get("event") == "resume_continue"]
    assert resumes and resumes[-1]["ok"] is True
    assert resumes[-1]["text"] == cont_h
    assert resumes[-1]["timer_rearmed"] is True
    assert state["saw_no_cook"], "重启后不应自动开做，必须等用户说「继续做」"
    assert state["restored_at"] > 0 and state["fired_at"] > 0
    assert state["fired_at"] - state["restored_at"] >= 1.5, (
        f"续做后计时未按此刻重新计满，仅过了{state['fired_at']-state['restored_at']:.2f}s")
    timer_ev = [e for e in new_ev if e.get("event") == "cook_timer"]
    assert len(timer_ev) == 1, timer_ev
    assert timer_ev[0]["fired"] == [1]
    assert any("计时到了" in x and "该翻面了" in x for x in spoken2), spoken2
    assert ui2.cook is not None and ui2.cook.idx == 2 and ui2.cook_step == "炒匀"
    assert 1 in ui2.cook._fired
    cmds = [e.get("text") for e in new_ev if e.get("event") == "voice_cook_cmd"]
    assert cmds == [next_h], cmds
    audit_path = tmp_path / "audit.jsonl"
    assert _audit_action_count(audit_path, "cook", "resume") == 1
    assert audit_log.verify_audit_chain(audit_path)["ok"] is True
    # 退出时新进度再次落盘，防二次重启回到旧步骤
    saved2 = continuity.load_resume(str(resume_path))
    assert saved2 and (saved2["cook"]["snapshot"] or {}).get("idx") == 2


# ══════════════════════════════════════════════════════════════════════
# N5 · 用户时序/系统时序（跨天）：昨晚记录 ≠ 今日营养；长期记忆仍保留
# ══════════════════════════════════════════════════════════════════════
def test_n5_cross_midnight_today_zero_but_recent_and_experience_keep_yesterday(tmp_path, acoustic):
    today_h = _say(acoustic, "今天营养怎么样", "n5_today")
    recent_h = _say(acoustic, "最近吃了什么", "n5_recent")
    exp_h = _say(acoustic, "我的饮食习惯", "n5_exp")
    assert diet_dialogue.classify_diet_intent(today_h) == "diet_query"
    assert diet_dialogue.classify_diet_intent(recent_h) == "diet_meals"
    assert diet_dialogue.classify_diet_intent(exp_h) == "diet_experience"

    now = time.time()
    y_ts = now - 86400
    diet_path = tmp_path / diet_memory.DEFAULT_LOG_NAME
    dm = diet_memory.DietMemory(diet_path, now_fn=lambda: now)
    dm.log_meal("西红柿炒鸡蛋", 2.0, ts=y_ts)
    assert len(dm.entries()) == 1 and dm.entries()[0]["date"] != dm.today()
    assert dm.verify()["ok"] is True

    ui, _ = _make_ui()
    ui.page = "recipe"
    ui.pool.clear()
    ui.add_ingredients(["西红柿", "鸡蛋", "青菜", "豆腐"], "camera")
    spoken, _, _ = _drive(
        tmp_path, ui, [today_h, recent_h, exp_h],
        expect_end=lambda s, u, q: (
            len(s) >= 3 and ("最常做" in s[-1] or "还没有足够" in s[-1])),
    )
    assert any("今天还没有饮食记录" in s for s in spoken), spoken
    assert any("最近3天" in s and "西红柿炒鸡蛋" in s for s in spoken), spoken
    assert any("经验参考（本地）" in s and "最常做 西红柿炒鸡蛋×1" in s
               and "非医疗建议" in s for s in spoken), spoken
    # 今日视图为空，但旧记录没有被删；查询也不写审计
    assert isinstance(ui.diet_summary, dict) and int(ui.diet_summary.get("meals") or 0) == 0
    assert len(diet_memory.DietMemory(diet_path).entries()) == 1
    audit_path = tmp_path / "audit.jsonl"
    assert not [e for e in audit_log.read_audit(audit_path)
                if e.get("kind") == "diet"], "纯查询不应写审计"
    assert audit_log.verify_audit_chain(audit_path)["ok"] is True
    ev = _events(tmp_path)
    assert not any(e.get("event") in ("diet_logged", "diet_cleared")
                   for e in ev), ev
    assert sum(1 for e in ev if e.get("event") == "diet_query") == 2
    assert any(e.get("event") == "experience_query" for e in ev)


# ══════════════════════════════════════════════════════════════════════
# N6 · 厨房时序/用户时序：完成前「吃完了」不抢记账；完成后「开饭」才记
# ══════════════════════════════════════════════════════════════════════
def test_n6_pre_done_eat_phrase_does_not_log_then_timer_and_open_meal_real_asr(tmp_path, acoustic):
    eat_h = _say(acoustic, "吃完了", "n6_eat")
    next_h = _say(acoustic, "下一步", "n6_next")
    open_h = _say(acoustic, "开饭", "n6_open")
    assert diet_dialogue.classify_diet_intent(eat_h, cooking_done=False) == "none"
    assert diet_dialogue.classify_diet_intent(open_h, cooking_done=True) == "diet_log"
    assert voice_flow.classify_intent(next_h) == "cook_cmd"

    real = next(dict(r) for r in cooking.load_recipes()
                if r.get("name") == "西红柿炒鸡蛋")
    dish_name = real["name"]
    real["timers"] = [{"at": 1, "sec": 2, "say": "该翻面了"}]
    ui, touch = _make_ui()
    _recipe_ready(ui, [real], ingredients=["西红柿", "鸡蛋"])
    touch.events = _press(ui.button_rects()["recipe_step"])
    spoken: list[str] = []
    q: queue.Queue = queue.Queue()
    state = {
        "t0": time.time(), "eat_sent": False, "eat_at": 0.0,
        "idx_after_eat": None, "diet_after_eat": None,
        "timer_at": 0.0, "next_sent": False, "next_at": 0.0,
        "done_pressed": 0, "done_at": 0.0, "diet_before_open": None,
        "open_sent": False, "log_at": 0.0, "finished": False,
    }
    diet_path = tmp_path / diet_memory.DEFAULT_LOG_NAME

    def on_live(st, voice_q):
        now_t = time.time()
        # 1) 开做后第 1 步：用户误喊「吃完了」——此时未完成，不得记账/跳步
        if ui.cook is not None and ui.cook.idx == 1 and not state["eat_sent"]:
            voice_q.put(eat_h)
            state["eat_sent"] = True
            state["eat_at"] = now_t
        if (state["eat_sent"] and state["idx_after_eat"] is None
                and now_t - state["eat_at"] >= 0.55):
            state["idx_after_eat"] = ui.cook.idx if ui.cook else 0
            state["diet_after_eat"] = len(diet_memory.DietMemory(diet_path).entries())
        # 2) 第 1 步计时到点（只应响一次），随后真语音「下一步」进第 2 步
        if ui.cook is not None and 1 in ui.cook._fired and state["timer_at"] == 0.0:
            state["timer_at"] = now_t
        if (state["timer_at"] and not state["next_sent"]
                and now_t - state["timer_at"] >= 0.30):
            voice_q.put(next_h)
            state["next_sent"] = True
            state["next_at"] = now_t
        # 3) 第 2 步后按钮推进余下步骤直到完成（真实菜谱可能 3-4 步）
        if (state["next_sent"] and ui.cook is not None and not ui.cook.done
                and ui.cook.idx >= 2
                and now_t - state.get("pressed_at", 0.0) >= 0.25):
            touch.events.extend(_press(ui.button_rects()["recipe_step"]))
            state["done_pressed"] += 1
            state["pressed_at"] = now_t
        if (state["next_sent"] and ui.cook is not None and ui.cook.done
                and state["done_at"] == 0.0):
            state["done_at"] = now_t
            state["diet_before_open"] = len(
                diet_memory.DietMemory(diet_path).entries())
        # 4) 完成后才真语音「开饭」→ 记当前菜
        if (state["done_at"] and not state["open_sent"]
                and now_t - state["done_at"] >= 0.25):
            voice_q.put(open_h)
            state["open_sent"] = True
        if (state["open_sent"] and state["log_at"] == 0.0
                and any(e.get("event") == "diet_logged"
                        for e in _events(tmp_path))):
            state["log_at"] = now_t
            state["finished"] = (diet_memory.DietMemory(diet_path).entries()
                                 and True or False)

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=lambda: (time.time() - state["t0"] > 15.0
                           or (state["log_at"] > 0 and any(
                               "记下了：" in x and dish_name in x
                               for x in spoken))),
        **_base_kwargs(
            tmp_path, live_frame_fn=lambda: (on_live({}, q), None)[1],
            voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        ),
    )

    assert state["eat_sent"] and state["idx_after_eat"] == 1, state
    assert state["diet_after_eat"] == 0, "做菜未完成时「吃完了」不能记账"
    assert state["timer_at"] > 0 and state["next_sent"]
    timer_ev = [e for e in _events(tmp_path) if e.get("event") == "cook_timer"]
    assert len(timer_ev) == 1 and timer_ev[0]["fired"] == [1], timer_ev
    assert any("计时到了" in x and "该翻面了" in x for x in spoken), spoken
    assert state["done_at"] > 0 and state["diet_before_open"] == 0, state
    assert not any("记下了" in x for x in spoken[:1]), spoken
    assert any(f"记下了：{dish_name} 2人份" in x and "粗估" in x
               for x in spoken), spoken
    rows = diet_memory.DietMemory(diet_path).entries()
    assert len(rows) == 1 and rows[0]["dish"] == dish_name
    assert diet_memory.DietMemory(diet_path).verify()["ok"] is True
    ev = _events(tmp_path)
    logs = [e for e in ev if e.get("event") == "diet_logged"]
    assert len(logs) == 1 and logs[0]["text"] == open_h, logs
    assert not any(e.get("event") == "diet_logged" and e.get("text") == eat_h
                   for e in ev)
    audit_path = tmp_path / "audit.jsonl"
    assert _audit_action_count(audit_path, "diet", "log") == 1
    assert audit_log.verify_audit_chain(audit_path)["ok"] is True
    # 完成前「吃完了」既没记账也没推进步骤；第 2 步由真语音「下一步」推进
    cmds = [e for e in ev if e.get("event") == "voice_cook_cmd"]
    assert cmds and cmds[-1]["text"] == next_h and cmds[-1]["idx"] == 2
    eat_cmd = [e for e in cmds if e.get("text") == eat_h]
    assert len(eat_cmd) == 1 and eat_cmd[0]["idx"] == 1 and not eat_cmd[0]["done"]
