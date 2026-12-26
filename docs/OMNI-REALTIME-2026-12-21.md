# MiniCPM-o 实时问答接入（P0 + P1，2026-12-21；2026-12-26 升级为三模式之「语音模式」）

目标：在**不破坏巡检/做菜状态机**的前提下，把官方最亮的「看 / 听 / 说」实时双向对话接进
松果CAM 厨房助手，用于竞赛现场演示；核心安全与步骤执行仍走本地确定性链路。

## 分层与边界

| 层 | 实现 | 说明 |
|---|---|---|
| P1 进程内实时会话（主路径） | `kitchen/omni_realtime.py` | 复用预装官方协议与 `device.o5_vendor.audio_io.AudioIO`；画面复用 `RealtimeCamera.latest_jpeg()`，不二次开相机 |
| P0 官方应用交接（已关闭） | `OmniMode` + `switch_app` | 2026-12-24 起 qa/prod `handoff_app: ""`：预装 `map_omni_cam2` 硬编码 4.5 已 404；失败留在灶灵 UI，自动升级(voice_auto)禁止交接 |
| 设备入口 | `kitchen/board_ui.py` / `scripts/board_run.py` | 2026-12-26 起为三模式之「语音模式」：顶栏常驻「语音」直进（可同时直切巡检/烹饪），也可说「问AI / 小灵…」进入；主屏左侧保持实时画面，右栏带上下文的 AI 自由问答（你问 / 灶灵回答 / 提示 / 记忆）；一键返回或空闲约 25s 自动回进入前模式；`--no-omni` / `KITCHEN_NO_OMNI=1` 可关闭；详见 `docs/THREE-MODES.md` |
| 配置 | `env/qa.yaml` / `env/prod.yaml` 的 `omni:` 段 | 模型、URL、交接 app、AEC/ducking、超时均可配 |

### P1 会话流程

1. `OmniMode.start(context)` 预检：`MAP_API_KEY`、实时帧、`AudioIO`、`websockets`。
2. 进入模式**立即暂停本地常驻 SenseVoice 监听**（覆盖排队/建连阶段）；建连失败也会在
   `finally` 恢复，避免本地语音被永久挂起。
3. `RealtimeEngine` 建 WebSocket：
   `wss://api.modelbest.cn/v1/realtime?mode=video&model=MiniCPM-o-5.5`
   （可由 `MAP_API_BASE` 推导，`KITCHEN_OMNI_URL` 可覆盖）。
4. 协议：`session.queued/queue_done → session.init(system_prompt) → session.created`；
   输入 `input.append`：1 秒 16k mono float32 PCM + 最新一帧 JPEG（≤512KiB，`max_slice_nums=1`）；
   输出 `response.output.delta`：`listen` / 文本增量 / 24k float32 音频。
5. 播放复用 `AudioIO`（subband AEC + `mic_duck=0.2`），经 `PacedSpeaker` 按 100ms（4800B）
   分片**真实时长节流**喂 speaker（首片立即播出，stop 立即丢弃未播队列），避免 MAP 音频 delta
   突发写入 aplay 管道导致 far 参考时钟领先/声学延迟超过 `max_delay_ms` 与打断拖尾。
   `try_load_board_audio_factory` 在导入 AudioIO 前对预装 `subband_aec` 做两处运行时最小修补
   （不改官方磁盘文件，`KITCHEN_OMNI_AEC_FIX=0` 可关闭）：① `_env_xcorr` far 取样段回看
   `max_delay_ms`，让 near 窗包含完整未来回声；② `resync` 只补到 far 时钟，防止 near 被
   推成超前 far 后 `far_read` 全失败、AEC 整段直通。
   麦克风无数据/会话断开/超时都会结构化报错并清理音频。
6. 语音模式 UI：左侧实时台面预览（与巡检/烹饪页一致），右侧栏 = 状态 + 识别文本「你问」 + 实时「灶灵回答」 + 可问提示 + 底部记忆摘要；顶栏三模式可直切，底部大按钮返回进入前的巡检/烹饪模式；问完空闲约 25s 自动返回。巡检、相机识别、语音队列在该模式下暂停/丢弃。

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
  → 主机播报「这一步煎多久」→ 回复「煎到鸡蛋表面凝固变色，大…」→ 点底部返回按钮
  → `omni_stop(reason=button, returned_to=recipe)` → `voice_mode_return`，返回烹饪页；期间本地监听暂停，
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

- **真板 QA 真实外放回声闭环（2026-12-21 本轮，松果CAM，qa profile）**：
  修复前长回答 AEC `locked=false / far_frames=0`，模型播放期间板端麦克风 RMS 达 1781–2525，
  far/near 时钟漂移 1.3s；加入 `PacedSpeaker` + 两处 AEC 时钟修补后：
  - 短问答（主机播报「鸡蛋要煎多久？」）：AEC `locked=true / delay=589ms / adapted=true /
    suppress_db=8.2 / far_frames=49`；完整回答「鸡蛋倒进锅里，中小火煎。」；回答结束后
    4s 静默仅有 `listen`，无回声自触发（stopped 正常）。
  - 长回答（「西红柿炒鸡蛋怎么做？」）：整段 860 far_frames 持续抑制，locked 全程为 true，
    delay 在 434–856ms 间自适应，播放期麦克风 RMS 从修复前 4000+ 降到峰值约 1.6–1.9k；
    未见上一轮修复前那种多段自触发重复回答。
  - 说明：MAP 实时服务偶发排队，READY 在 1.45s–15.6s 间波动（网络/服务端排队，非本地链路）。
- **真实 Mac 声卡双工一轮（`omni_audio_worker.py`）**：UGREEN USB MIC-CM564（input idx=2）
  + Mac mini Speakers（output idx=3），ready=1.03s；麦克风提问期 RMS 712/595/765/215，
  静默期 1–7；最终文本「看菜谱，鸡蛋中小火煎一分钟就好啦。」；模型音频 10 chunks /
  48000B（24k S16）；worker healthy 无 error、停止后 `_proc=None`。Mac 无硬件/系统 AEC，
  外放会被本机麦克风拾到（RMS 171/368）属平台边界。
- **P0 交接凭据桥接复测（2026-12-21 本轮）**：`switch_app("map_omni_cam2")` 返回 True，并
  把 `/maixapp/apps/kitchen_agent/main.py` + `start_param="omni_handoff:map_omni_cam2"` 写入
  launcher `/tmp/run_app.txt`；直接走桥接入口复测确认进入官方 `main.py` 前
  `MODELBEST_API_KEY` 与 `MAP_API_KEY` 均已注入为 True。SSH 进程无 launcher 显示归属时
  官方 App 在 `display.Display()` 处退出属预期；launcher 拉起整链路见下方既有实测。

尚未在真板完成的验证（不夸大）：

- 真人手指触屏（本轮用脚本注入触摸坐标，未做物理触摸/长按手感）；
- **真人插话打断**（模型外放期间叠加近场人声的打断延迟/听感）与真实厨房噪声环境下的
  多轮连续对话稳定性（自动播报回声闭环已测，见上）；
- 真板长时间（>30 分钟）并发巡检 / 语音 / 实时问答压测；
- 官方应用交接后由用户手动退出返回 launcher 的完整体验（本轮仅验证启动与凭据注入）。

## 运维开关

```sh
# 关闭整个语音模式入口（巡检/本地语音不受影响）
KITCHEN_NO_OMNI=1
# 语音模式空闲自动返回秒数（默认 25；0 关闭自动返回）
KITCHEN_OMNI_AUTO_RETURN_SEC=25
# 强制重看一次首用三模式引导卡
KITCHEN_FIRST_USE=1
# 或用 --no-omni；或在 map.env 设置 KITCHEN_OMNI=off

# 调模型 / 端点
KITCHEN_OMNI_MODEL=MiniCPM-o-5.5
KITCHEN_OMNI_URL=wss://api.modelbest.cn/v1/realtime?mode=video&model=MiniCPM-o-5.5
```

事件埋点（`data/ui_events.jsonl`）：`omni_start`、`omni_ready`、`omni_text`、
`omni_stop`、`omni_blocked`、`omni_error`、`omni_fallback_handoff`、`omni_unavailable`、
`omni_stopped`。