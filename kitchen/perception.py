#!/usr/bin/env python3
"""多模态感知融合：视觉事件 + 音频事件 -> 灶台/器具状态证据。

为什么需要融合（2026-12-18 真机探针结论，样本见 docs/PERCEPTION.md）：
- 单帧 RGB 视觉对「灶热」覆盖**不平衡**：燃气灶明火、电炉红热证据强；
  电磁炉/微波炉/空气炸锅在静态帧里几乎没有热特征（只能靠面板灯、沸腾、
  食物状态间接推断），且小模型对部分画面会烧光 token 输出为空。
- 市售标杆 Stovyn 同样没有只靠摄像头：热成像 + 摄像头 + 麦克风哨声检测三模态。
- 因此本模块的规则：**有证据才升级，无证据报 unknown，绝不假报 safe**
  （对齐打烊 Closing Guard 的 unsure 哲学）。

输入：
- vision_events: [{"appliance": "燃气灶|电炉盘|电磁炉|微波炉|空气炸锅",
                   "state": "running|warm|off|unknown", "evidence": str,
                   "confidence": "高|中|低"}]
- audio_events:  [{"kind": "sizzle|flame|hum|beep|whistle|speech",
                   "confidence": "高|中|低"}]   （板上由麦克风通道产生）
输出 fused: {"states": {器具: state}, "hot": 0..1, "cooking": bool,
             "confidence": "高/中/低/unknown"}
"""
from __future__ import annotations

import re

_STATE_SCORE = {"running": 0.95, "warm": 0.70, "off": 0.0}
_STATE_RANK = {"off": 0, "unknown": 1, "warm": 2, "running": 3}
# 弱模型状态词漂移（同置信度漂移 M1）：实测网关/提示漂移会把 running 写成
# on / heating / 加热中、off 写成 关/closed。旧实现查表落空 → 0 分且 confidence
# 低，不是 unknown，to_state_inputs 反而返回 0.0；这里先归一到五档约定，
# 不认识的词保守归 unknown（无证据不许算冷）。
_STATE_ALIASES = {
    "running": "running", "on": "running", "active": "running",
    "heating": "running", "cooking": "running", "burning": "running",
    "开": "running", "开着": "running", "加热中": "running",
    "燃烧中": "running", "运行中": "running", "工作中": "running",
    "warm": "warm", "hot": "warm", "residual": "warm",
    "余温": "warm", "温热": "warm", "热": "warm",
    "off": "off", "closed": "off", "inactive": "off", "idle": "off",
    "关": "off", "关闭": "off", "熄火": "off", "停止": "off", "关机": "off",
    "unknown": "unknown",
}


def normalize_state(state) -> str:
    if not isinstance(state, str):
        return "unknown"
    return _STATE_ALIASES.get(state.strip().lower(), "unknown")
_CONF = {"高": 1.0, "中": 0.6, "低": 0.3}
# 弱模型语言漂移（探针 M1）：置信度写成英文 high/medium/low（或大写）时，
# 旧实现查表落空得 0 分 → 明火 running×0 = 0.0 → 假 safe。统一归一到中文档位。
_CONF_ALIASES = {
    "high": "高", "h": "高", "very high": "高",
    "medium": "中", "mid": "中", "med": "中", "normal": "中",
    "low": "低", "l": "低",
}


_PLACEHOLDER_HAZARDS = {
    "隐患名", "具体隐患", "隐患", "隐患名称", "隐患描述", "hazard", "hazard_name",
    "item", "name", "示例", "占位符", "待填写", "待补充", "xxx", "...", "…",
    "无", "无危险", "无隐患", "none", "null", "n/a", "na",
}


def is_placeholder_hazard(item):
    """模型把提示词示例词（如「隐患名」）当成真实隐患返回：识别占位/空泛词。"""
    if not isinstance(item, str):
        return False
    s = item.strip().strip("<>《》【】[]（）()\"'“”‘’ :：")
    if not s:
        return False
    low = "".join(s.split()).lower()
    if low in _PLACEHOLDER_HAZARDS:
        return True
    if low.startswith(("具体隐患", "隐患名", "隐患描述", "占位")):
        return True
    # 模板残留：<隐患> / {item} / 待填写...
    if (s[0], s[-1]) in (("<", ">"), ("{", "}"), ("[", "]")):
        return True
    return False


def repair_hazard_item(item, evidence="", action="", summary=""):
    """占位隐患项修复成可朗读的具体描述。

    优先用模型给的 evidence（画面依据），其次 action / summary；
    返回 (修复后的 item, 是否发生修复)。修不出来时返回 ("", True)，由调用方降级为低分。
    """
    if not is_placeholder_hazard(item):
        return (item.strip() if isinstance(item, str) else "", False)
    for cand in (evidence, action, summary):
        if not isinstance(cand, str):
            continue
        c = cand.strip().strip("<>《》【】[]（）()\"'“”‘’ :：")
        if not c or is_placeholder_hazard(c):
            continue
        c = re.split(r"[。；;\n]", c)[0].strip("，, ")
        if len(c) > 28:
            c = c[:28].rstrip("，,；; ")
        if c and not is_placeholder_hazard(c):
            return c, True
    return "", True


_CLUTTER_HAZARD_RE = re.compile(
    r"(?:药品|药瓶|药盒|药罐|保健品|瓶罐杂乱|瓶瓶罐罐|桌面杂物|杂物堆)")
_KITCHEN_DANGER_RE = re.compile(
    r"(?:明火|火焰|起火|冒烟|干烧|烧焦|燃气|煤气|泄漏|漏气|溢水|漏水|"
    r"积水|漏电|触电|烫伤|无人看管|离人|易燃|进水)")


def hazard_is_actionable(h) -> bool:
    """隐患是否值得上屏/告警：低置信且无依据、或纯居家杂物的误报只留日志。

    真实板端 2026-12-26：MiniCPM-V 把桌上的药瓶/瓶罐当 hazards（confidence=低、
    evidence=""），旧逻辑仍进 abnormal/summary，UI 显示「需要留意：药品瓶罐」。
    契约：有证据才升级；低置信无依据的模型脑补与厨房安全无关的居家杂物
    不进入用户可见告警（调用方另存 _filtered_low_hazards 供审计排障）。
    """
    if not isinstance(h, dict):
        return False
    item = str(h.get("item") or "").strip()
    if not item:
        return False
    if h.get("_from_string"):
        return True
    evidence = str(h.get("evidence") or "").strip()
    conf = normalize_confidence(h.get("confidence", ""))
    # 明确的厨房安全词（干烧/明火/燃气…）即使模型置信度字段畸形也必须保守告警；
    # 低置信且无依据只用来抑制非危险词的脑补（如药瓶杂物）。
    danger = bool(_KITCHEN_DANGER_RE.search(item + " " + evidence))
    if conf not in ("高", "中") and not evidence and not danger:
        return False
    if _CLUTTER_HAZARD_RE.search(item):
        blob = item + " " + evidence
        if not _KITCHEN_DANGER_RE.search(blob):
            return False
    return True


_SAFE_SUMMARY_RE = re.compile(
    r"(?:未见|无|没有|未发现)(?:明确|明显|任何)?(?:厨房)?(?:安全)?(?:隐患|异常)|"
    r"一切正常|未见异常|无危险")


def is_safe_summary(text) -> bool:
    """模型摘要是否明确表示没有厨房安全隐患（用于纠正 normal 布尔抖动）。"""
    return bool(_SAFE_SUMMARY_RE.search(str(text or "")))


def is_clutter_only_summary(text) -> bool:
    """正常判定的一句话摘要是否只在描述居家杂物（药瓶/瓶罐/杂物）而无厨房危险。"""
    t = str(text or "")
    if not t:
        return False
    return bool(_CLUTTER_HAZARD_RE.search(t)) and not bool(_KITCHEN_DANGER_RE.search(t))


def normalize_confidence(conf):
    """英文/混合大小写置信度 → 高/中/低；不认识的原样返回（保守 0 分）。

    非字符串（模型偶发 confidenc=[]/{}/null）：不可哈希值归一为空串，避免
    后续 `_CONF.get(conf)` 抛 unhashable TypeError 打崩整轮巡检。
    """
    if not isinstance(conf, str):
        try:
            hash(conf)
        except TypeError:
            return ""
        return conf
    c = conf.strip()
    return _CONF_ALIASES.get(c.lower(), c)

# 音频 -> 推断（只在无人视觉确认时作为旁证；单独音频不足以定高危）
_AUDIO_HINT = {
    "sizzle": ("油锅/烹饪中", 0.6),
    "flame": ("燃气燃烧声", 0.7),
    "hum": ("电器风机运转（微波炉/炸锅类）", 0.5),
    "beep": ("定时器/蜂鸣", 0.4),
    "whistle": ("水开/哨笛", 0.6),
    "speech": ("有人声", 0.5),
}


def _event_list(raw) -> list:
    """把适配层的单路输入归一成事件列表。

    兼容单条 dict（简单适配器常把一路结论直接传进来）并拒绝脏容器；
    旧实现直接 `for ev in raw` 会把单 dict 拆成键名、把 int 迭代崩掉。
    """
    if raw is None:
        return []
    if isinstance(raw, dict):
        return [raw]
    if isinstance(raw, (list, tuple)):
        return list(raw)
    return []


def fuse(vision_events: list[dict] | None = None,
         audio_events: list[dict] | None = None) -> dict:
    """融合一帧视觉与一段音频，产出灶台级证据。"""
    states: dict[str, dict] = {}
    for ev in _event_list(vision_events):
        if not isinstance(ev, dict):            # 脏条目（探针 O1）：跳过不崩
            continue
        # 真实视觉链路（vision.parse_verdict）器具键是 name；合成/旧事件用
        # appliance。两套命名都认，否则全部塌缩成「未知」一条（探针 K1）。
        name_raw = ev.get("appliance") or ev.get("name") or "未知"
        # 探针 I3：字段类型漂移（name 写成 list/dict）曾是 unhashable TypeError，
        # 整个巡检崩掉；非字符串名称不给器具结论，跳过。
        if not isinstance(name_raw, str):
            continue
        name = name_raw.strip() or "未知"
        if name.lower() == "none":
            continue                      # 提示词约定：拿不准填 none（大小写/空白同义）
        st = normalize_state(ev.get("state", "unknown"))
        conf = normalize_confidence(ev.get("confidence", "低"))
        prev = states.get(name)
        new_c = _CONF.get(conf, 0)
        prev_c = _CONF.get(prev["confidence"], 0) if prev else -1
        # 同置信度冲突（VLM 抖动：同一器具两条相反状态）：取更保守（更热/更
        # 存疑）的那个，结果与证据顺序无关（探针 K1，旧实现先到先得）
        if (prev is None or new_c > prev_c
                or (new_c == prev_c
                    and _STATE_RANK.get(st, 0) > _STATE_RANK.get(prev["state"], 0))):
            states[name] = {"state": st, "evidence": ev.get("evidence", ""),
                            "confidence": conf}

    # 音频只作旁证：标注「听到」，不单独把任何器具判 running
    heard = []
    for a in _event_list(audio_events):
        if not isinstance(a, dict):
            continue
        kind = a.get("kind", "")
        if not isinstance(kind, str):
            continue                              # 探针 I3：list/dict kind 不崩
        kind = kind.strip().lower()
        if kind in _AUDIO_HINT:
            heard.append({"kind": kind, "hint": _AUDIO_HINT[kind][0],
                          "confidence": normalize_confidence(a.get("confidence", "低"))})

    hot = max((_STATE_SCORE.get(s["state"], 0.0) * _CONF.get(s["confidence"], 0.0)
               for s in states.values()), default=0.0)
    cooking = any(s["state"] == "running" for s in states.values()) or \
        any(h["kind"] in ("sizzle", "whistle") for h in heard)
    has_unknown = any(s["state"] == "unknown" for s in states.values())
    if not states and not heard:
        conf = "unknown"
    elif hot > 0:
        conf = "高" if hot >= 0.7 else ("中" if hot >= 0.4 else "低")
    elif has_unknown:
        conf = "unknown"
    else:
        conf = "低"
    return {"states": states, "heard": heard, "hot": round(hot, 3),
            "cooking": cooking, "confidence": conf}


def to_state_inputs(fused: dict, person_present: bool) -> tuple[float, bool]:
    """把融合结果映射到 state.py 的 (stove_hot, person_present) 输入。

    注意：unknown 不进状态机——保持上一轮状态，由上层记 unknown 事件。
    音频只是旁证（探针 L1）：有声音没画面时既不宣告热、也不宣告冷——
    旧实现 confidence 为「低」会让 hot=0 把上一轮已确认的灶热清零（假 safe）。
    只有视觉 states 真有器具判定时才返回数值热度；否则一律 -1 沿用旧值。
    """
    if fused.get("confidence") == "unknown" or not fused.get("states"):
        return -1.0, person_present        # -1 = 无有效证据（调用方保持旧值）
    return float(fused.get("hot", 0.0)), person_present


if __name__ == "__main__":
    import json
    demo = fuse(
        [{"appliance": "燃气灶", "state": "running",
          "evidence": "蓝色火焰", "confidence": "高"}],
        [{"kind": "flame", "confidence": "中"}])
    print(json.dumps(demo, ensure_ascii=False))
    print(to_state_inputs(demo, person_present=True))
