#!/usr/bin/env python3
"""每日厨房安全简报：从事件日志聚合 -> 语音脚本 + 屏幕卡。

记忆点设计（对标 S1「会说话的塔台」）：固定时刻用板载扬声器主动播报，
把「被动监控」变成「每天一句话的家人问候」。
"""
from __future__ import annotations

import math

from .events import read_events


def daily_summary(log_path: str, since_ts: float | None = None) -> dict:
    """聚合一件事：今天检查了几次、几处留意、最重的是什么。"""
    events = [e for e in read_events(log_path) if isinstance(e, dict)]
    if since_ts is not None:
        try:
            since_ts = float(since_ts)
        except (TypeError, ValueError, OverflowError):
            since_ts = None
        if since_ts is not None and math.isnan(since_ts):
            since_ts = None
    if since_ts is not None:
        in_win = []
        for e in events:
            try:                              # 脏时间戳（探针 O5：字符串/null）
                ts = float(e.get("ts", 0))
            except (TypeError, ValueError):
                continue                      # 不可判日时不计入当日窗，也不崩简报
            if ts >= since_ts:
                in_win.append(e)
        events = in_win
    by_conf: dict[str, int] = {}
    hazards: dict[str, int] = {}
    for e in events:
        c = e.get("confidence", "低")
        c = c if isinstance(c, str) else str(c)
        by_conf[c] = by_conf.get(c, 0) + 1
        h = e.get("hazard", "")
        if h is not None and str(h):
            h = h if isinstance(h, str) else str(h)
            # 「风险解除」是闭环通知，不是需要留意的隐患；巡检总次数仍计入
            if h.startswith("风险解除"):
                continue
            hazards[h] = hazards.get(h, 0) + 1
    # 计数降序、同计数按字典序（U6：简报不因插入顺序抖动）
    top = sorted(hazards.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
    return {
        "total": len(events),
        "by_confidence": by_conf,
        "top_hazards": [k for k, _ in top],
        "high": by_conf.get("高", 0),
    }


def render_briefing(summary: dict, risk: str = "safe",
                    day_label: str = "今天") -> tuple[str, str]:
    """返回 (voice, screen)。risk ∈ safe|warn|danger（来自 state.risk_level）。"""
    if isinstance(risk, str):
        risk = risk.strip().lower()
    if risk not in ("safe", "warn", "danger", "unknown"):
        risk = "unknown"                     # 未知/脏风险值不得落入「一切正常」
    if not isinstance(summary, dict):
        summary = {}

    def _count(v) -> int:
        if isinstance(v, bool):
            return 0
        try:
            n = int(v)
        except (TypeError, ValueError, OverflowError):
            return 0
        return max(0, n)

    n = _count(summary.get("total", 0))
    high = _count(summary.get("high", 0))
    raw_haz = summary.get("top_hazards", [])
    if isinstance(raw_haz, str):
        hazards = [raw_haz.strip()] if raw_haz.strip() else []
    elif isinstance(raw_haz, (list, tuple)):
        hazards = [str(x).strip() for x in raw_haz
                   if x is not None and str(x).strip()]
    else:
        hazards = []
    screen = f"简报 · {day_label}\n巡检 {n} 次\n高置信留意 {high} 次\n状态：{risk}"
    # 当前 danger 优先于「今天没记录」：新的一天日志还没落盘/刚轮转时，
    # 灶台正在危险中不能让晨报说「一切正常/要不要巡逻」（探针 N4）
    if risk == "danger":
        if n == 0:
            voice = (f"注意，{day_label}厨房目前有持续异常：人离开但灶台还热。"
                     f"{day_label}还没有巡检记录，请尽快回去查看。"
                     "路上别急，注意安全，我在这儿继续替你盯着。")
        else:
            voice = (f"注意，{day_label}厨房目前有持续异常：人离开但灶台还热。"
                     f"今天共巡检{n}次，请尽快回去查看。"
                     "路上别急，注意安全，我在这儿继续替你盯着。")
        return voice, screen
    if n == 0:
        voice = (f"{day_label}还没有巡检记录，要不要现在巡逻一下？"
                 "你说一声就开始，我在呢。")
        return voice, "今日无记录"
    items = "、".join(hazards[:3]) or "有小状况"
    # 当前 warn/unknown 不能说成「一切正常」（探针 L2）：屏幕写着状态：warn，
    # 语音却报平安，等于把预警吞掉。分别如实说明当前态。
    if risk == "warn":
        tail = (f"今天共巡检{n}次，有{high}次需要留意：{items}。" if high
                else f"今天共巡检{n}次。")
        voice = (f"注意，{day_label}厨房当前有预警：灶台还热且暂时无人看管。"
                 f"{tail}请留意，我会继续盯着，有变化马上叫你。")
        return voice, screen
    if risk == "unknown":
        tail = (f"有{high}次需要留意：{items}。" if high
                else "没有高置信异常记录。")
        voice = (f"{day_label}巡检{n}次，但当前状态未知（没有有效证据）。"
                 f"{tail}请确认灶台，我再确认一轮，你先别让灶台离开视线。")
        return voice, screen
    if high == 0:
        voice = (f"{day_label}厨房一切正常，共巡检{n}次，没有需要处理的事。"
                 "你放心忙你的，厨房我替你看着，明天这个点我再来报平安。")
    else:
        voice = (f"{day_label}厨房巡检{n}次，有{high}次需要留意：{items}。"
                 "详情已发到手机，你抽空看一眼；厨房我继续替你盯着。")
    return voice, screen


if __name__ == "__main__":
    import json
    import sys
    print(json.dumps(daily_summary(sys.argv[1]), ensure_ascii=False, indent=2))
