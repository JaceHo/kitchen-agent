#!/usr/bin/env python3
"""巡检编排：单视场多目标 -> 汇总报告 -> 触发分级处置。

部署拓扑（现实约束：借用只有一块板，板不走动）：
- 主板 = 厨房机位（俯视），同视场覆盖【灶台 + 水槽 + 人在/离】；
- 窗户 / 插排 / 门 = 扩展位，需第二、三块板接入，接口已预留（targets 可配）。

板上把 capture(target) 换成 CPM Harness 摄像头工具调用即可。
"""
from __future__ import annotations

import json
import os
import sys
import time

from .actions import run
from .events import Event
from .perception import (fuse, hazard_is_actionable, is_clutter_only_summary,
                         is_placeholder_hazard, is_safe_summary,
                         repair_hazard_item, to_state_inputs)
from .state import KitchenState, risk_level, update_state


def _append_quiet(log_path: str | None, ev: Event) -> None:
    """证据链落盘（探针 M5）：日志写失败不能打崩整轮巡检——否则已算出的
    风险等级、已触发的告警动作全丢；写失败如实打 stderr，不静默。"""
    if not log_path:
        return
    try:
        from .events import append_event
        append_event(log_path, ev)
    except Exception as e:      # noqa: BLE001 — 磁盘满/只读/权限，任何写盘故障都隔离
        print(f"[kitchen] 事件落盘失败：{type(e).__name__}: {e}", file=sys.stderr)

def _safe_score(raw) -> float:
    """脏 score 归一（适配层可能吐 "high"/None/bool/NaN）：坏值按 0 分保守处理。"""
    if isinstance(raw, bool):
        return 0.0
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if val != val or val in (float("inf"), float("-inf")):
        return 0.0
    return val


# 主作品：一块板、一个厨房机位、三个同视场目标
# 注意语义（v3.1）：person 只回答「人在不在画框」，不回答「人是否离家」；
# 后者由 mode(home/away) 提供，两者联合才决定风险（见 state.py）。
KITCHEN_TARGETS = [
    {"id": "stove",     "label": "灶台",   "goal": "明火/余温/锅具干烧"},
    {"id": "sink",      "label": "水槽",   "goal": "未关紧/积水"},
    {"id": "person",    "label": "人在场", "goal": "确认人是否在灶台边"},
]

# 扩展位（第二/三块板接入时启用；不靠人工搬运）
EXTENSION_TARGETS = {
    "living": [
        {"id": "window", "label": "窗户",   "goal": "未关/异物"},
        {"id": "outlet", "label": "电器插排", "goal": "待机过热/违规电器"},
    ],
    "door": [
        {"id": "door",   "label": "入户门",  "goal": "未锁/门外徘徊/快递"},
    ],
}


def capture(target: dict) -> str:
    """取当前帧（本地原型留空实现，板上接 CPM Harness）。"""
    raise NotImplementedError("板上实现：调用 CPM Harness 摄像头工具")


_TRUE_WORDS = {"true", "yes", "是", "有", "在", "1"}
_FALSE_WORDS = {"false", "no", "否", "没有", "不在", "无", "0"}


def _norm_flag(value) -> bool:
    """探针 J4：适配层布尔字段的未知字符串（"unknown"/"不确定"/None/容器）
    旧实现按真值判断 → 被当成「正常」「有人在」，真实隐患静默变 safe。
    只认明确的真值写法；其余一律保守按 False（未知 ≠ 可以放过）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value) and value == value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in _TRUE_WORDS:
            return True
        if low in _FALSE_WORDS:
            return False
    return False


def _hazard_items(raw):
    """把适配层 hazards 归一成条目列表：字符串是一条隐患（探针 Y6：旧实现
    按可迭代逐字拆，「油锅干烧」变成「油」一条事件）；dict 当单条；其他空。"""
    if isinstance(raw, str):
        return [raw] if raw.strip() else []
    if isinstance(raw, dict):
        return [raw] if raw else []
    if isinstance(raw, (list, tuple)):
        return list(raw)
    return []


def _target_meta(target) -> tuple[str, str]:
    """点位配置最小化：扩展位/用户配置常只写 id 或只写 label，旧实现
    target["label"]/t["id"] 直接 KeyError 打崩整轮巡检（前面目标已触发的告警
    与报告全部丢失）。缺哪个就用另一个兜底，非 dict 也不崩。"""
    if isinstance(target, dict):
        raw_id, raw_label = target.get("id"), target.get("label")
    else:
        raw_id, raw_label = "", target
    tid = (str(raw_id).strip()
           if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool) else "")
    label = (str(raw_label).strip()
             if isinstance(raw_label, (str, int)) and not isinstance(raw_label, bool) else "")
    return tid, label or tid or "未命名点位"


def summarize(verdicts: list[dict]) -> str:
    """生成一句话巡检报告（板上可换 MiniCPM 文本模型做更自然的总结）。"""
    if not verdicts:
        return "本轮没有可巡检的目标，未产生结论。"
    bad = [v for v in verdicts if not _norm_flag(v.get("normal", True))]
    if not bad:
        return "今天家里一切正常。"
    parts = []
    for v in bad:
        for h in _hazard_items(v.get("hazards"))[:1]:
            item = h.get("item", "") if isinstance(h, dict) else str(h)
            parts.append(f"{v.get('target_label', '')}{item}".strip())
    items = "、".join(parts).strip()
    if not items:
        # VLM 抖动：判异常但给不出条目（实测同帧两跑会翻转）——不伪造具体隐患，如实存疑
        items = "判定存疑（无具体条目，见事件链）"
    return f"巡检发现 {len(bad)} 处需要留意：{items}。"


def _frame_cache_key(frame):
    """同轮同帧复用键：优先可访问路径（含 mtime/size，防同路径被覆盖），
    非路径对象按对象身份。用于避免同一帧在巡检三目标里重复调云端 VLM。"""
    if isinstance(frame, (str, os.PathLike)):
        raw = os.fspath(frame)
        if isinstance(raw, bytes):
            raw = os.fsdecode(raw)
        if raw:
            try:
                st = os.stat(raw)
                return ("path", os.path.abspath(raw), st.st_mtime_ns, st.st_size)
            except OSError:
                return ("path", os.path.abspath(raw))
    try:
        return ("obj", id(frame))
    except Exception:  # noqa: BLE001
        return None


def _clean_local_cv(res) -> dict | None:
    """把本地 YOLO/Pose 结果收窄成可落盘的小字典；坏返回直接忽略。"""
    if not isinstance(res, dict):
        return None
    if not res.get("available"):
        return {"available": False,
                "error": str(res.get("error", "") or "local_cv_unavailable")[:120]}
    present = res.get("person_present")
    if not isinstance(present, bool):
        return {"available": False, "error": "bad_person_present"}
    cnt = res.get("person_count", 0)
    if isinstance(cnt, bool):
        cnt = 0
    try:
        cnt = max(0, min(50, int(cnt)))
    except (TypeError, ValueError, OverflowError):
        cnt = 0
    return {
        "available": True,
        "person_present": present,
        "person_count": cnt,
        "max_person_score": round(_safe_score(res.get("max_person_score", 0.0)), 3),
        "source": str(res.get("source", "local_yolo") or "local_yolo")[:24],
        "model": str(res.get("model", "") or "")[:48],
        "error": "",
    }


def _alert_gate_allows(alert_gate: dict | None, key: str, sig: tuple, now: float) -> bool:
    """跨轮告警边沿门（可测试纯函数）。

    alert_gate=None 保持旧行为（每次都执行动作，单测/离线调用不受影响）。
    传入 dict 时：同一目标同一隐患签名在 repeat_sec 内只放行一次；目标恢复
    正常会清掉签名；签名变化（换了隐患/置信级别）立即放行。避免持续 20s
    一轮的同一隐患反复响铃/TTS/推送把板端拖死。
    """
    if alert_gate is None:
        return True
    sigs = alert_gate.setdefault("sig", {})
    stamps = alert_gate.setdefault("ts", {})
    if not sig:
        sigs.pop(key, None)
        stamps.pop(key, None)
        return True
    try:
        repeat_sec = float(alert_gate.get("repeat_sec", 600.0))
    except (TypeError, ValueError):
        repeat_sec = 600.0
    if sigs.get(key) == sig and (now - float(stamps.get(key, 0.0))) < repeat_sec:
        return False
    sigs[key] = sig
    stamps[key] = now
    return True


def patrol(capture_fn, analyze_fn, sinks, log_path=None, targets=None,
           state: KitchenState | None = None, mode: str | None = None,
           audio_events=None, local_probe_fn=None, prefilter=None,
           alert_gate: dict | None = None,
           event_gate: dict | None = None) -> dict:
    """跑一轮巡检（默认主作品的厨房三目标），返回报告；异常项各产生一条事件。

    state 传入上一轮状态时，按「离开厨房/在家」双模式计算灶热×在场时序风险
    （见 state.py）；mode="away"|"home" 可切换全家模式。

    降本/反脆弱：
    - 同一轮里 capture_fn 返回同一帧路径时，analyze_fn 只调用一次并复用结果
      （官方最佳实践「每轮单帧复用」；否则三目标会把同一张图送三次 MAP VLM）；
    - event_gate（可选，跨轮持久 dict）做事件边沿去重：同一目标只有首次基线
      或判定结果真正变化（正常↔异常、隐患/失败原因变化）才写 events.jsonl、
      触发语音/屏幕动作；画面/结论不变的轮次只更新状态机并报告 no_new_events。
      event_gate=None 保持旧行为（离线调用/单测不受影响）。
    - local_probe_fn（可选，板端预装 YOLO11 Pose）只做本地「人在场」旁证：
      VLM 漏字段/失败时兜底填入 person_present 并标注来源，冲突只记
      local_person_conflict 不静默覆盖云判定；probe 异常绝不阻断巡检。
    """
    if targets is None:                 # 显式空列表是「没配点位」，不能偷偷跑默认三目标
        targets = KITCHEN_TARGETS
    verdicts = []
    unknown_labels: list[str] = []
    ids: set[str] = set()
    verdict_cache: dict = {}
    local_cache: dict = {}
    # 三个目标共用同一帧时 VLM 结论相同：同轮同一隐患只告警/播报一次。
    round_alert_sigs: set = set()
    vlm_calls = 0
    local_probe_calls = 0
    local_probe_available = 0
    new_events = 0
    suppressed_events = 0
    frame_probes: list = []
    for target in targets:
        tid, label = _target_meta(target)
        if tid:
            ids.add(tid)
        frame = None
        captured_frame = None
        frame_key = None
        prefilter_reuse = None
        prefilter_forced = None
        probe_same = None
        try:
            frame = capture_fn(target)
            captured_frame = frame
            frame_key = _frame_cache_key(frame)
            if prefilter is not None:
                prefilter_reuse = prefilter.lookup(tid or label, frame)
                probe = getattr(prefilter, "last_probe", None)
                if isinstance(probe, dict):
                    probe_same = probe.get("same_frame")
                    if probe_same is not None:
                        frame_probes.append(bool(probe_same))
                if prefilter_reuse is None:
                    prefilter_forced = getattr(prefilter, "last_forced", None)
            if prefilter_reuse is not None:
                v = prefilter_reuse
            else:
                cached = verdict_cache.get(frame_key) if frame_key is not None else None
                if cached is not None:
                    kind, val = cached
                    if kind == "err":
                        raise val
                    v = val
                else:
                    try:
                        vlm_calls += 1
                        v = analyze_fn(frame)
                    except Exception as e:
                        if frame_key is not None:
                            verdict_cache[frame_key] = ("err", e)
                        raise
                    if frame_key is not None:
                        verdict_cache[frame_key] = ("ok", v)
                if not isinstance(v, dict):
                    # 适配层返回 None/列表等非 dict（探针 L6）：按判定失败转人工，不崩整轮
                    v = {"scene": "", "hazards": [], "normal": False,
                         "summary": f"判定失败（返回{type(v).__name__}），转人工确认",
                         "confidence": "未知"}
                else:
                    # 浅拷贝：分析层若缓存/复用 verdict 对象（同帧不重复推理），
                    # 下面写入 target_label/target_id 不能原地改写缓存（探针 L6：
                    # 旧实现让后一个目标覆盖前一个，详情/事件全标错目标）
                    v = dict(v)
                    # normal 的字符串写法（"false"/"true"）也归一：否则 "false" 是
                    # 真值 → 真实隐患被当正常静默吞掉。未知写法（"不确定"/None）
                    # 同样归一为 False（探针 J4）：未知不能算正常。
                    v["normal"] = _norm_flag(v.get("normal", True))
        except Exception as e:
            # 断网/服务抽风降级口径：判定失败 ≠ 放过——标 unknown、进人工队列（2026-12-18 探针 B 修）
            # 采集成功但判定失败时保留帧路径：给本地 YOLO 旁证与证据链留现场。
            frame = captured_frame
            v = {"scene": "", "hazards": [], "normal": False,
                 "summary": f"采集/判定失败（{type(e).__name__}），转人工确认",
                 "_error": str(e)[:200]}
        # 本地 YOLO/Pose 旁证：只对「人在场」目标跑一次；失败安全降级。
        # 预筛复用旧判定时不再重跑本地探针（省 NPU，旧判定已带 local_cv）。
        if (prefilter_reuse is None and tid == "person"
                and local_probe_fn is not None and frame is not None):
            local_probe_calls += 1
            try:
                lkey = frame_key
                if lkey is not None and lkey in local_cache:
                    lres = local_cache[lkey]
                else:
                    lres = local_probe_fn(frame)
                    if lkey is not None:
                        local_cache[lkey] = lres
                cleaned = _clean_local_cv(lres)
                if cleaned is not None:
                    v["local_cv"] = cleaned
                    if cleaned.get("available"):
                        local_probe_available += 1
                        local_present = cleaned["person_present"]
                        vlm_present = v.get("person_present")
                        unknown_vlm = (
                            bool(v.get("_error"))
                            or v.get("confidence") == "未知"
                            or str(v.get("summary", "") or "").startswith(
                                ("判定失败", "解析失败", "JSON 损坏"))
                        )
                        if isinstance(vlm_present, bool):
                            v["person_present_source"] = "vlm"
                            if vlm_present != local_present:
                                v["local_person_conflict"] = True
                        elif unknown_vlm or "person_present" not in v:
                            v["person_present"] = local_present
                            v["person_present_source"] = str(
                                cleaned.get("source") or "local_yolo")
            except Exception as e:  # noqa: BLE001 — 本地旁证故障不能拦巡检
                v["local_cv"] = {"available": False,
                                 "error": f"{type(e).__name__}: {e}"[:120]}
        v["target_label"] = label
        v["target_id"] = tid
        v["position"] = "kitchen"
        if isinstance(prefilter_forced, dict) and prefilter_forced.get("forced_reason"):
            v["_prefilter"] = {"reused": False, **prefilter_forced}
        verdicts.append(v)
        # 脏 hazards（字符串条目、非 dict）容错（探针 O1）：不让一条畸形判定
        # 打崩整轮巡检（否则本轮报告与状态机更新全部丢失）
        clean_hazards = []
        for h in _hazard_items(v.get("hazards")):
            if isinstance(h, dict):
                hc = dict(h)                 # 复制：不原地改分析层共享缓存
                hc["score"] = _safe_score(hc.get("score", 0))
                clean_hazards.append(hc)
            elif isinstance(h, str):
                clean_hazards.append({"item": h, "confidence": "低", "score": 0,
                                      "_from_string": True})
        # 兜底（即使分析层来自别的 provider/旧缓存）：占位隐患词不得进入事件与播报
        for hc in clean_hazards:
            if is_placeholder_hazard(hc.get("item", "")):
                new_item, _ = repair_hazard_item(
                    hc.get("item", ""), hc.get("evidence", ""),
                    hc.get("action", ""), v.get("summary", ""))
                hc["item"] = new_item
                hc["item_repaired"] = True
                if not new_item:
                    hc["confidence"] = "低"
                    hc["score"] = 0.0
        # 误报边界（真实板端 2026-12-26）：低置信且无画面依据的脑补、以及
        # 药瓶/瓶罐等与厨房安全无关的居家杂物，只留内部审计，不进 abnormal/
        # summary/屏显/语音。全是被过滤项时把该点位恢复为正常并改写用户摘要。
        actionable = [h for h in clean_hazards if hazard_is_actionable(h)]
        filtered = [h for h in clean_hazards if not hazard_is_actionable(h)]
        if filtered:
            v["_filtered_low_hazards"] = filtered
            raw_summary = str(v.get("summary", "") or "")
            fail_like = (bool(v.get("_error")) or v.get("confidence") == "未知"
                         or raw_summary.startswith(("判定失败", "解析失败", "JSON 损坏")))
            if not actionable and v.get("normal", True) is False and not fail_like:
                v["_raw_summary"] = raw_summary
                v["normal"] = True
                v["summary"] = "画面未见明确的厨房安全隐患。"
            elif actionable:
                items_txt = "、".join(
                    str(h.get("item") or "").strip() for h in actionable[:2]
                    if str(h.get("item") or "").strip())
                if items_txt:
                    v["_raw_summary"] = raw_summary
                    v["summary"] = f"巡检发现：{items_txt}。"
        v["hazards"] = actionable
        # 正常判定仍可能把桌面个人物品/瓶罐写进 summary（实测 VLM 输出
        # 「桌面摆放个人药瓶与杂物，无厨房安全隐患」）；用户屏显统一中性化，
        # 原始摘要留档以便审计排障。
        cur_summary = str(v.get("summary", "") or "")
        # 模型偶发「normal:false + hazards:[] + summary:未见厨房安全隐患」自相矛盾
        #（2026-12-26 部署后真板实测）：缺任何隐患条目且文字明确判安全时，
        # 纠正 normal=true，否则 patrol 会落到「判定存疑」并告警。
        if (v.get("normal") is False and not actionable
                and not v.get("_error") and v.get("confidence") != "未知"
                and is_safe_summary(cur_summary)):
            v["normal"] = True
        if (v.get("normal") is True and not actionable
                and is_clutter_only_summary(cur_summary)):
            v["_raw_summary"] = cur_summary
            v["summary"] = "画面未见明确的厨房安全隐患。"
        if prefilter is not None and prefilter_reuse is None:
            prefilter.save(tid or label, v)
        top = max(v.get("hazards") or [], key=lambda h: h.get("score", 0),
                  default={"item": "", "confidence": "低", "score": 0})
        # 三条降级路径同口径：捕获异常(_error)、未知置信、analyze 解析失败
        # （parse_verdict 的「解析失败/JSON 损坏」旧实现漏判成低置信正常事件）
        summary_s = str(v.get("summary", "") or "")
        unknown = (v.get("_error")
                   or v.get("confidence") == "未知"
                   or summary_s.startswith(("判定失败", "解析失败", "JSON 损坏")))
        if unknown:
            unknown_labels.append(label)
            top = {"item": f"{label}判定失败转人工",
                    "confidence": "未知", "score": 0}
        elif v.get("normal", True) is not False:
            # 正常判定绝不触发分级动作：实测 MiniCPM-V 会吐
            # {"normal":true,"hazards":[{"item":"无危险","score":0.9}]}
            # 旧逻辑把「无危险」当高置信隐患 → 语音+推送误报。正常帧只记观察日志。
            top = {"item": "", "confidence": "低", "score": 0}
        _abnormal = bool(unknown or v.get("normal", True) is False)
        _sig = ((str(top.get("item") or ""),
                 str(top.get("confidence") or ""),
                 "unknown" if unknown else "abnormal") if _abnormal else ())
        # 跨轮事件边沿签名：正常 / 异常隐患集合 / unknown 原因；同签名不是新事件。
        # 这样静止画面即使 VLM 每轮返回同一「JSON 损坏」，也不会重复写事件、
        # 重复响铃或刷审计。
        if unknown:
            outcome_sig = ("unknown", str(top.get("item") or ""),
                           summary_s[:120])
        elif _abnormal:
            hazard_sig = tuple(sorted(
                (str(h.get("item") or ""), str(h.get("confidence") or ""))
                for h in clean_hazards if isinstance(h, dict)))
            outcome_sig = ("abnormal", hazard_sig,
                           str(top.get("confidence") or ""))
        else:
            outcome_sig = ("normal",)
        is_new_event = True
        if event_gate is not None:
            _gkey = tid or label
            _last_sigs = event_gate.setdefault("last_sig", {})
            if _gkey in _last_sigs and _last_sigs.get(_gkey) == outcome_sig:
                is_new_event = False
                suppressed_events += 1
            else:
                _last_sigs[_gkey] = outcome_sig
        if not is_new_event:
            continue
        ev = Event(ts=time.time(), source="patrol", position="kitchen",
                   scene=v.get("scene", ""), hazard=top.get("item", ""),
                   confidence=top.get("confidence", "低"), score=top.get("score", 0),
                   verdict=v, evidence=str(frame))
        if _alert_gate_allows(alert_gate, tid or label, _sig, ev.ts):
            if _abnormal and _sig in round_alert_sigs:
                ev.actions = []
                ev.suppressed_round_repeat = True
            else:
                if _abnormal:
                    round_alert_sigs.add(_sig)
                ev.actions = run(ev, sinks)
        else:
            ev.actions = []
            ev.suppressed_repeat = True
        _append_quiet(log_path, ev)
        new_events += 1
    _person_sources: dict[str, int] = {}
    for _v in verdicts:
        _src = _v.get("person_present_source")
        if isinstance(_src, str) and _src:
            _person_sources[_src] = _person_sources.get(_src, 0) + 1
    _pf_reused = sum(1 for _v in verdicts
                     if isinstance(_v.get("_prefilter"), dict)
                     and _v["_prefilter"].get("reused"))
    _pf_forced = sum(1 for _v in verdicts
                     if isinstance(_v.get("_prefilter"), dict)
                     and _v["_prefilter"].get("forced_reason") == "max_age")
    if isinstance(audio_events, dict):
        _audio_n = 1
    elif isinstance(audio_events, (list, tuple)):
        _audio_n = len(audio_events)
    else:
        _audio_n = 0
    frame_unchanged = (all(frame_probes) if frame_probes else None)
    report = {"ts": time.time(), "points": len(targets),
              "abnormal": [v["target_label"] for v in verdicts if not v.get("normal", True)],
              "summary": summarize(verdicts), "detail": verdicts,
              "vlm_calls": vlm_calls,
              "new_events": new_events,
              "suppressed_events": suppressed_events,
              "no_new_events": new_events == 0,
              "model_contrib": {
                  "vision": {"calls": vlm_calls,
                             "prefilter_reused_targets": _pf_reused,
                             "prefilter_forced_max_age": _pf_forced},
                  "local_cv": {"probe_calls": local_probe_calls,
                               "available": local_probe_available,
                               "person_present_sources": _person_sources},
                  "audio": {"provided": audio_events is not None,
                            "events": _audio_n},
              },
              "risk": "unknown"}          # 无 state 时如实 unknown，不省略键（探针 F 修）
    if frame_unchanged is not None:
        report["frame_unchanged"] = frame_unchanged
    if prefilter is not None:
        report["prefilter"] = prefilter.summary()
    # 时序状态机：只在包含 stove/person 的目标集上启用
    if state is not None and {"stove", "person"} <= ids:
        now = time.time()

        def _find(tid: str, label: str) -> dict:
            # 优先按 target id 找（探针 O2：自定义/英文 label 的板子曾经按中文
            # label 落空，person 取默认 normal=True → 无人也判 safe）；label 兜底
            return (next((v for v in verdicts if v.get("target_id") == tid), None)
                    or next((v for v in verdicts
                             if v.get("target_label") == label), None) or {})

        stove_v = _find("stove", "灶台") or {"normal": True, "hazards": [],
                                             "appliances": []}
        person_v = _find("person", "人在场") or {"normal": True, "hazards": []}
        # 多模态融合：视觉 appliance 事件 + 音频旁证；无有效证据时保持上一轮热度
        fused = fuse(stove_v.get("appliances", []), audio_events)
        # 人在场真值：真实视觉输出（vision.parse_verdict）带 person_present 布尔；
        # normal 只是「有无隐患」，人不在画面也可能无隐患（探针 K2）。优先
        # person_present，兼容只有 normal 的合成/旧事件。
        if "person_present" in person_v:
            person_here = _norm_flag(person_v.get("person_present"))
        else:
            person_here = bool(person_v.get("normal", True))
        stove_hot, present = to_state_inputs(fused, person_here)
        if stove_hot < 0:                      # -1 = unknown，沿用旧值不伪造
            stove_hot = state.stove_hot
        report["fused"] = fused
        prev_risk = getattr(state, "last_risk", "safe")
        new_state = update_state(state, stove_hot, present, ts=now, mode=mode)
        computed_risk = risk_level(new_state, ts=now)
        # 任一目标判定失败/unknown 时，状态机不能把“没有证据”包装成 safe：
        # 若时序状态机本身没算出 warn/danger，则整体风险如实报 unknown。
        # （warn/danger 已在处置链上，不被 unknown 掩盖。）
        if unknown_labels and computed_risk == "safe":
            report["risk"] = "unknown"
        else:
            report["risk"] = computed_risk
        new_state.last_risk = report["risk"]
        report["state"] = {"mode": new_state.mode,
                           "stove_hot": round(new_state.stove_hot, 3),
                           "person_present": new_state.person_present}
        report["next_state"] = new_state      # 下一轮直接续接（板上主循环用）
        # 状态机升级本身要产生处置动作：danger/warn 事件分级上链，
        # 否则「风险等级」只是报告字段、没有任何告警落地（J2 旅程修）。
        # 告警边缘触发（2026-12-18 探针 W1）：风险等级不变时不重复上链，
        # 否则持续 danger 每轮一条 push/语音 → 告警轰炸；级别跃变才响。
        # unknown 已由上面的单目标 unknown 事件完成屏显+人工确认，这里只对
        # 状态机真实算出的 warn/danger 做跃变升级，避免同轮重复告警。
        if (report["risk"] in ("warn", "danger")
                and report["risk"] != prev_risk):
            where = "离开厨房期间" if new_state.mode == "away" else "厨房内"
            ev = Event(ts=now, source="patrol", position="kitchen",
                       scene=new_state.mode,
                       hazard=(f"风险{report['risk']}：{where}无人看管，"
                               f"灶台热度{new_state.stove_hot:.2f}"),
                       confidence="高" if report["risk"] == "danger" else "中",
                       score=0.9 if report["risk"] == "danger" else 0.5,
                       verdict={"risk": report["risk"]},
                       evidence=json.dumps(report["fused"], ensure_ascii=False))
            ev.actions = run(ev, sinks)
            _append_quiet(log_path, ev)
            new_events += 1
        # 闭环对称性（探针 J5）：只升不降的告警链没有交代——回落 safe 也要上链，
        # 否则用户永远不知道「那件事处理完了没」。
        elif report["risk"] == "safe" and prev_risk != "safe":
            ev = Event(ts=now, source="patrol", position="kitchen",
                       scene=new_state.mode,
                       hazard=f"风险解除（原{prev_risk}）",
                       confidence="中", score=0.3,
                       verdict={"from": prev_risk, "to": "safe"},
                       evidence=json.dumps(report["fused"], ensure_ascii=False))
            ev.actions = run(ev, sinks)
            _append_quiet(log_path, ev)
            new_events += 1
        # 用户可见口径一致性（本轮）：画面三点都 normal，但时序状态机已经判
        # warn/danger（如人站出画框、灶仍热且超过宽限）——不能再对用户说
        # 「今天家里一切正常」。风险结论优先，汇总如实点破风险。
        if (report["risk"] in ("warn", "danger")
                and "一切正常" in report["summary"]):
            where = "离开厨房期间" if new_state.mode == "away" else "厨房内"
            tail = "请立即查看。" if report["risk"] == "danger" else "请留意。"
            report["summary"] = (
                f"巡检目标均无异常，但当前风险为{report['risk']}："
                f"{where}无人看管、灶台仍热，{tail}")
    # event_gate 模式下：本轮没有新事件就明确报「无新事件」，不重复制造告警语义。
    report["new_events"] = new_events
    report["no_new_events"] = new_events == 0
    if event_gate is not None and new_events == 0:
        report["summary"] = (
            "画面无变化，本轮无新事件。" if frame_unchanged
            else "本轮无新事件。")
    return report


if __name__ == "__main__":
    print([t["id"] for t in KITCHEN_TARGETS])
