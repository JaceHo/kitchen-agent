"""闲时省电状态机（屏幕 + 预览帧率 + 可选音频监听）。

设计约束（松果CAM 厨房安全看护场景）：
- 省电不能省安全：只有「最近一轮巡检 risk=safe 且无未确认告警」才允许进入
  dim/sleep；风险未知/警告/危险、做菜计时、实时问答、语音交互、TTS 播报、
  后台识别期间都保持 active（并刷新空闲计时）。
- 快速唤醒：触摸、语音口令、巡检告警/失败、做菜计时到点都立即回到 active；
  UI 主循环记录 `power_wake{reason, wake_ms}`，唤醒后立即恢复背光并触发重绘。
- 本模块只做纯状态机，方便 dev 单测；硬件背光/相机/灯光由 board_ui / board 执行。
"""
from __future__ import annotations

import time


class IdlePowerPolicy:
    """三态空闲策略：active -> dim -> sleep；任何阻塞条件强制 active。"""

    def __init__(self, *, dim_after: float = 30.0, sleep_after: float = 90.0,
                 now: float | None = None):
        self.dim_after = max(0.0, float(dim_after or 0.0))
        self.sleep_after = max(0.0, float(sleep_after or 0.0))
        self.enabled = self.dim_after > 0 or self.sleep_after > 0
        self.last_activity = time.time() if now is None else float(now)
        self.last_reason = ""
        self.blocked_reason = ""
        self.state = "active"

    def reconfigure(self, *, dim_after: float = 0.0,
                    sleep_after: float = 0.0) -> str:
        """管理台热更新省电参数：更新阈值和 enabled，不丢当前空闲计时。

        返回状态变化（下一次 evaluate 会用新阈值决定 active/dim/sleep）；状态
        切换本身仍走 evaluate/_set_power，避免这里直接改背光绕过硬件回调。
        """
        self.dim_after = max(0.0, float(dim_after or 0.0))
        self.sleep_after = max(0.0, float(sleep_after or 0.0))
        if self.sleep_after <= 0:
            # 与板端入口 guard 一致：熄屏关闭时降亮也关闭
            self.dim_after = 0.0
        self.enabled = self.dim_after > 0 or self.sleep_after > 0
        return ""

    def note_activity(self, now: float | None = None, reason: str = "") -> None:
        self.last_activity = time.time() if now is None else float(now)
        self.last_reason = str(reason or "")

    def idle_sec(self, now: float | None = None) -> float:
        now = time.time() if now is None else float(now)
        return max(0.0, now - self.last_activity)

    def evaluate(self, now: float | None = None,
                 blocked_reason: str = "") -> str:
        """推进状态，返回发生变化后的新状态；无变化返回空串。

        blocked_reason 非空表示当前有不能休眠的活跃/安全原因；此时保持 active，
        并持续刷新 last_activity，避免阻塞解除后立刻误睡。
        """
        now = time.time() if now is None else float(now)
        blocked_reason = str(blocked_reason or "")
        self.blocked_reason = blocked_reason
        if not self.enabled:
            if self.state != "active":
                self.state = "active"
                return "active"
            return ""
        if blocked_reason:
            self.last_activity = now
            if self.state != "active":
                self.state = "active"
                return "active"
            return ""
        idle = self.idle_sec(now)
        want = "active"
        if self.sleep_after > 0 and idle >= self.sleep_after:
            want = "sleep"
        elif self.dim_after > 0 and idle >= self.dim_after:
            want = "dim"
        if want != self.state:
            self.state = want
            return want
        return ""