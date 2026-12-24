# 夜间 / 暗光智能巡检降频（2026-12-24）

## 目标

夜间或画面很暗、屏幕已空闲休眠时，降低巡检频率减少 VLM 调用、相机抓帧和 CPU/内存压力；**只降频不停巡检**，有人/开灯/触摸/语音/告警时立即恢复基准 20s 节奏。

## 在线同类实践（调研）

- Xiaomi Outdoor Camera BW300 FAQ：夜视随环境光自动切换；无人移动且画面无变化时进入休眠，仅在检测到人形或画面变化时唤醒；提供低频使用模式/更长间隔延长续航。参考：https://www.mi.com/global/support/faq/details/KA-128861/
- ieGeek ZS-GX2S 手册：省电设置支持拍摄间隔、报警间隔、Alert Plan 时间段；唤醒次数越少续航越长；夜间易误报可降低灵敏度/关闭夜间检测。参考：https://www.manualslib.com/guide/3695454/iegeek-zs-gx2s-manual.html
- CloudEdge 4G 摄像头 Q&A：低照度下全彩画面噪声大，建议切换智能夜视/黑白夜视；可通过 alarm plan、报警间隔、灵敏度降低夜间误报。参考：https://cloudedge.app/cloudedge-4g-camera-use-qa/
- CloudEdge / ieGeek ZS-GX1S 手册：PIR 触发才唤醒；夜间检测性能差时可关闭夜间检测；降低唤醒频率可延长电池。参考：https://cloudedge.app/iegeek-zs-gx1s-1080p-battery-dome-camera-user-manual/

落到灶灵（非电池、安全优先、无 PIR 传感器）的策略：

1. **屏幕活跃/做菜/交互** → 永远保持基准 `--interval`（默认 20s），不牺牲安全；
2. **闲时 dim/sleep** → 默认 60s；
3. **夜间安静时段**（本地 `23:00–06:00`，可跨零点）且空闲 → 默认 120s；
4. **暗光画面**（16×16 灰度平均亮度 ≤ 35/255）且空闲 → 默认 120s；
5. 以上档位取最大值，**不停止巡检**；
6. 熄屏/降亮时每 4s 只做一次 16×16 签名采样（不是 VLM）：有人进画面/开灯（签名差 ≥14）立即当活动唤醒屏幕并按 20s 巡检；触摸、语音、模式口令、告警同样即时唤醒并重置 `next_due`。

## 实现

- `kitchen/patrol_cadence.py`：纯函数策略 `evaluate_cadence()`（档位 active/sleep/night/dark/night_dark/disabled）、`in_night_window()`、`luma_from_signature()`。
- `kitchen/board_ui.py`：`run_ui_loop(..., sleep_patrol_sec, night_patrol_sec, dark_patrol_sec, night_start, night_end, dark_luma_threshold)`；巡检完成后按 `_patrol_delay()` 计算下次间隔；`_sample_ambient()` 在非 active 时做轻量亮度/画面变化采样；`_set_power(active)` 立即把下次巡检拉回基准；档位切换写 `ui_events.jsonl` 的 `patrol_cadence`，画面变化唤醒写 `ambient_motion_wake`。
- `scripts/board_run.py`：新增 CLI/env 配置并传给 `run_ui_loop`；启动日志打印当前智能降频配置。
  - `--sleep-patrol-sec` / `KITCHEN_SLEEP_PATROL_SEC`（默认 60）
  - `--night-patrol-sec` / `KITCHEN_NIGHT_PATROL_SEC`（默认 120）
  - `--dark-patrol-sec` / `KITCHEN_DARK_PATROL_SEC`（默认 120）
  - `--night-start` / `KITCHEN_NIGHT_START`（默认 23:00）
  - `--night-end` / `KITCHEN_NIGHT_END`（默认 06:00）
  - `--dark-luma-threshold` / `KITCHEN_DARK_LUMA_THRESHOLD`（默认 35）
  - 任一降频档设为 0 即关闭该档；基准 `--interval 0` 仍完全关闭巡检。

## 验证

- 单测 `tests/test_patrol_cadence.py`：夜间跨零点/同日窗口/非法回落、亮度换算、active 永不降频、sleep/night/dark/night_dark 取最大档、关闭档位。
- 相关回归 `tests/test_board_load_optimization.py tests/test_power_sleep.py tests/test_background_patrol.py tests/test_board_cpu_loop_fixes.py` 全通过。
- 板端部署后通过 `journalctl -u zaoling` / `/maixapp/tmp/last_run.log` 确认启动打印「智能巡检降频」；空闲熄屏后 `ui_events.jsonl` 可见 `power_sleep` → `patrol_cadence`（sleep/dark/night），`patrol_cadence` 间隔由 20s 提升为 60/120s；触摸/语音/开灯后出现 `power_wake`/`ambient_motion_wake` 并恢复基准。