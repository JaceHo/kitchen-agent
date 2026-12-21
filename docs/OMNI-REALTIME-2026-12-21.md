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
- 交接在主循环退出、`RealtimeCamera.stop()` 与语音 `close()` 之后执行。
- 真板实测发现 launcher 启动下一应用是**独立进程，不继承当前进程环境变量**：
  直接把 `map_omni_cam2` 交给 launcher 时，官方应用进程内没有 `MODELBEST_API_KEY`，
  且板端未绑定设备（`/root/.config/modelbest` 只有 `device_p256.pem`）时只能停在绑定页。
  修复：有个人 key 时 `switch_app` 用 `switch_app("kitchen_agent",
  start_param="omni_handoff:<官方app>")` 交接；`board_app/main.py` 收到该
  start_param 后在同一进程注入 `MODELBEST_API_KEY`，再 `runpy` 运行官方
  `main.py`（官方代码不改）。桥接入口缺失或旧 SDK 无 start_param 时回退直连官方 app。

### 动作边界（安全）

- o 只负责厨房/食材/当前步骤问答；system prompt 明确「不能直接控制灶台、电器、点火或计时器」，
  遇到明火/燃气/烫伤风险提醒关火并说明屏幕巡检处理。
- 巡检进行中不允许进入实时问答；实时问答进行中不触发新巡检、不消费相机识别结果、
  不处理本地语音队列，避免 TTS/告警与 o 抢扬声器。
- o 不接入 `voice_flow` 的命令分发；步骤执行/翻页仍由原有确定性状态机负责。

## 已验证 / 未验证（诚实边界）

已验证：

- 单测 `tests/test_omni_realtime.py` 21 例：PCM 转换、URL 推导、协议状态机与负载校验、
  引擎完整一轮（媒体发送/文本累计/音频转 S16/清理）、就绪超时、麦克风无数据、
  坏帧跳过、`OmniMode` 预检/交接/暂停恢复/建连前失败交接、UI 按钮与全屏态、
  主循环 inline 生命周期/handoff 返回/错误交接、相机 `latest_jpeg`、
  P0 凭据桥接 start_param 与回退路径。
- **真板 QA 进程内一轮（2026-12-21，松果CAM `maixcam2-943c`，qa profile，真实
  `RealtimeCamera` + 真实 `AudioIO`）**：主机 `say -v Tingting` 播报「这一步煎多久」，
  板端收到 9 个 1s mic unit，返回文本「煎至蛋液凝固后」；会话输出 30 个 100ms
  音频分片 / 144000 B（24k S16 单声道 ≈ 3.0s）。`OmniMode.start → ready` 约 1.3s；
  从主机开始播报到首段文本约 4.2s（含约 1.5s 播报时长，未做声学回声/打断盲测）。
- **真板 QA UI 全流程（停 launcher 后真实 640×480 显示 + 真实相机 + SenseVoice 常驻
  + AudioIO 同跑，脚本注入触摸）**：点「问AI」→ `omni_start` → `omni_ready`（1.79s）
  → 主机播报「这一步煎多久」→ 回复「煎到鸡蛋表面凝固变色，大…」→ 点「结束实时问答」
  → `omni_stop`，返回菜谱页且状态栏显示「已结束实时问答」；期间本地监听暂停，
  结束后 `watch_paused=False` 且监听线程存活；相机识别结果在 omni 态被丢弃
  （`camera_result_discarded`），扬声器 30 分片 / 144000 B。
- **真板 P0 交接实测与修复**：通过 launcher 子进程探针触发 `switch_app` 时，launcher
  确实拉起 `/maixapp/apps/map_omni_cam2/main.py`；同时实测官方进程环境**没有**
  `MODELBEST_API_KEY`/`MAP_API_KEY`，且板端未绑定设备 → 原直连方式会停在绑定页。
  已补 start_param 凭据桥接（见上）并部署复测：launcher 子进程调用 `switch_app` 后，
  launcher 以 `start_param="omni_handoff:map_omni_cam2"` 拉起
  `/maixapp/apps/kitchen_agent/main.py`，进程进入官方 `map.cam2`（日志出现
  `map.cam2 INFO update check skipped`，无绑定扫码相机 fd）；官方
  `map_demos.config.has_credentials()` 在未注入 key 时为 `False`、按桥接注入后为 `True`。

尚未在真板完成的验证（不夸大）：

- 真人手指触屏（本轮用脚本注入触摸坐标，未做物理触摸/长按手感）；真实厨房环境下的
  扬声器外放回声抑制、打断听感与多轮连续对话稳定性；
- 真板长时间（>30 分钟）并发巡检 / 语音 / 实时问答压测；
- 官方应用交接后由用户手动退出返回 launcher 的完整体验（本轮仅验证启动与凭据注入）。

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