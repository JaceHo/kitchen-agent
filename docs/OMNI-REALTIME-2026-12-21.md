# MiniCPM-o 实时问答接入（P0 + P1，2026-12-21）

目标：在**不破坏巡检/做菜状态机**的前提下，把官方最亮的「看 / 听 / 说」实时双向对话接进
松果CAM 厨房助手，用于竞赛现场演示；核心安全与步骤执行仍走本地确定性链路。

## 分层与边界

| 层 | 实现 | 说明 |
|---|---|---|
| P1 进程内实时会话（主路径） | `kitchen/omni_realtime.py` | 复用预装官方协议与 `device.o5_vendor.audio_io.AudioIO`；画面复用 `RealtimeCamera.latest_jpeg()`，不二次开相机 |
| P0 官方应用交接（兜底） | `OmniMode` + `switch_app('map_omni_cam2')` | 进程内预检失败或**建连/就绪前**失败时，退出主循环、释放相机与语音后切官方 `map_omni_cam2` |
| 设备入口 | `kitchen/board_ui.py` / `scripts/board_run.py` | 顶栏「问AI」按钮；实时态全屏只保留「结束实时问答」；`--no-omni` / `KITCHEN_NO_OMNI=1` 可关闭 |
| 配置 | `env/qa.yaml` / `env/prod.yaml` 的 `omni:` 段 | 模型、URL、交接 app、AEC/ducking、超时均可配 |

### P1 会话流程

1. `OmniMode.start(context)` 预检：`MAP_API_KEY`、实时帧、`AudioIO`、`websockets`。
2. 进入模式**立即暂停本地常驻 SenseVoice 监听**（覆盖排队/建连阶段）；建连失败也会在
   `finally` 恢复，避免本地语音被永久挂起。
3. `RealtimeEngine` 建 WebSocket：
   `wss://api.modelbest.cn/v1/realtime?mode=video&model=MiniCPM-o-4.5-Realtime`
   （可由 `MAP_API_BASE` 推导，`KITCHEN_OMNI_URL` 可覆盖）。
4. 协议：`session.queued/queue_done → session.init(system_prompt) → session.created`；
   输入 `input.append`：1 秒 16k mono float32 PCM + 最新一帧 JPEG（≤512KiB，`max_slice_nums=1`）；
   输出 `response.output.delta`：`listen` / 文本增量 / 24k float32 音频。
5. 播放复用 `AudioIO`（subband AEC + `mic_duck=0.2`），按官方 100ms（4800B）分片喂
   speaker，停止响应快；麦克风无数据/会话断开/超时都会结构化报错并清理音频。
6. 实时态 UI：左侧实时台面预览，右侧当前回复文本；触摸只命中「结束实时问答」，
   不会被底层食材池热区截胡。巡检、相机识别、语音队列在该模式下暂停/丢弃。

### P0 交接触发条件

- 预检不满足（如未配置 `MAP_API_KEY`、未开实时预览、缺少 `AudioIO`）且预装
  `/maixapp/apps/map_omni_cam2/main.py` 与 launcher `app.switch_app` 存在；
- 或进程内会话在 `ready` 之前失败（如 401 / 网络不可达）；
- 用户显式关闭（`KITCHEN_OMNI=off` / `KITCHEN_NO_OMNI=1`）时**不会**走交接。
- 交接在主循环退出、`RealtimeCamera.stop()` 与语音 `close()` 之后执行；
  `switch_app` 前若设置了 `MAP_API_KEY` 会补充 `MODELBEST_API_KEY` 环境变量。

### 动作边界（安全）

- o 只负责厨房/食材/当前步骤问答；system prompt 明确「不能直接控制灶台、电器、点火或计时器」，
  遇到明火/燃气/烫伤风险提醒关火并说明屏幕巡检处理。
- 巡检进行中不允许进入实时问答；实时问答进行中不触发新巡检、不消费相机识别结果、
  不处理本地语音队列，避免 TTS/告警与 o 抢扬声器。
- o 不接入 `voice_flow` 的命令分发；步骤执行/翻页仍由原有确定性状态机负责。

## 已验证 / 未验证（诚实边界）

已验证：

- `tests/test_omni_realtime.py` 18 例：PCM 转换、URL 推导、协议状态机与负载校验、
  引擎完整一轮（媒体发送/文本累计/音频转 S16/清理）、就绪超时、麦克风无数据、
  坏帧跳过、`OmniMode` 预检/交接/暂停恢复/建连前失败交接、UI 按钮与全屏态、
  主循环 inline 生命周期/handoff 返回/错误交接、相机 `latest_jpeg`。
- 板端只读实测：用 `/root/.config/kitchen-agent/map.env` 的 key 连真实 realtime
  端点，收到 `session.queue_done`，发送 `session.init` 后收到 `session.created`。
- 板端只读实测：`device.o5_vendor.audio_io.AudioIO` 可导入，`set_on_unit /
  start_speaker / start_mic / mic_healthy / stop_mic / stop_speaker` 接口齐全。

尚未在真板完成的验证（不夸大）：

- 真实双工音频一轮的播报/回声抑制听感与延迟实测（需上板开麦克风/扬声器）；
  `docs/EVAL.md` 的实时板端延迟数字仍待补。
- `app.switch_app('map_omni_cam2')` 交接后官方应用凭据环境是否随 launcher 继承，
  需真板点一次确认；若环境未继承，官方应用仍可用自己的绑定/账号。
- 完整板端 UI 实测（摄像头 + SenseVoice 已加载 + AudioIO 并跑）与长时间稳定性。

## 运维开关

```sh
# 关闭整个实时问答入口（巡检/本地语音不受影响）
KITCHEN_NO_OMNI=1
# 或用 --no-omni；或在 map.env 设置 KITCHEN_OMNI=off

# 调模型 / 端点
KITCHEN_OMNI_MODEL=MiniCPM-o-4.5-Realtime
KITCHEN_OMNI_URL=wss://api.modelbest.cn/v1/realtime?mode=video&model=MiniCPM-o-4.5-Realtime
```

事件埋点（`data/ui_events.jsonl`）：`omni_start`、`omni_ready`、`omni_text`、
`omni_stop`、`omni_blocked`、`omni_error`、`omni_fallback_handoff`、`omni_unavailable`、
`omni_stopped`。