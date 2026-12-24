# 闲时休眠 / 省电 / 快速唤醒（POWER-SLEEP）

> 2026-12-22 真机实测：松果CAM `maixcam2-943c`（MaixCAM2，640×480 触屏）
> 原始数据：`data/board_power_test.json`；一键复测脚本：`scripts/board_power_bench.py`
> 代码：`kitchen/power.py`（纯状态机）、`kitchen/board_ui.py`（背光/渲染/主循环）、
> `kitchen/board.py`（`RealtimeCamera.set_power_eco`）、`scripts/board_run.py`（参数/env）

## 0. 这是不是一个竞赛胜点？

**是，但定位要准确：它是「产品化成熟度 + 硬件参与深度 + 安全不妥协」的加分项，不是单点技术首创。**

- 对复赛/终评的价值：评委看真实厨房常驻时，会问「屏幕一直亮、相机一直 4fps、放厨房真的能用吗？」。闲时休眠把 demo 从「一直亮的演示机」推进到「可以 24h 放厨房的产品」。
- 它同时证明硬件真参与：不是只调云 API，而是真的控制 **屏幕背光（Display.set_backlight）**、**辅助灯（maix.light.Light）**、**相机预览帧率（RealtimeCamera eco）**、**CPU/渲染负载**，并保留 **本地 ASR 语音唤醒 + 安全巡检**。
- 它不是「为了省电把安全关掉」：做菜计时/实时问答/TTS/相机识别等**正在进行的交互**不休眠；巡检告警、风险跃变、失败、触摸、语音口令、计时到点都会立即唤醒并上屏。持续同一风险（例如画面里一直有电线）只在首次告警时响铃/上屏，之后巡检继续后台盯着，不再每 20s 把屏幕锁死在 active；用户空闲后仍可按 idle 计时熄屏。
- 不会加分的场景：如果评委只按「本地模型权重/算法创新」打分，省电本身不加分；所以演示/答辩里应把它作为「三层本地+云架构与产品成熟度」的一页证据，而不是主线替代品。

## 1. 状态机（active → dim → sleep）

| 状态 | 触发（距离上次活动的空闲时间） | 屏幕 | 相机预览 | 音频/语音 | 巡检/安全 |
|---|---|---|---|---|---|
| `active` | 任意活动/告警/阻塞条件 | 标称背光（真机进入前实测 49.47） | 正常（launcher 0.25s ≈4fps） | ASR 常驻（默认） | 正常后台巡检 |
| `dim` | 默认 30s 无操作（`--idle-dim-sec`） | 背光降到 25 左右，画面仍可扫读 | 进入 eco（~1fps） | 保持 | 继续 |
| `sleep` | 默认 90s 无操作（`--idle-sleep-sec`） | 背光 0、跳过整屏 `render()`、辅助灯关闭 | eco（~1fps 读帧 / ~0.5fps 发布，不重开相机） | 默认保留 ASR 做语音唤醒（VAD 门控，静音/稳态噪声不跑 ASR）；可选 `--idle-sleep-audio` 暂停监听（仅触摸唤醒） | 继续巡检；新告警/风险跃变/失败强制唤醒 |

### 安全不变量（代码可核对）

1. `_power_block_reason()`（`kitchen/board_ui.py`）：只拦正在进行的交互（Omni/语音/菜谱忙碌、做菜会话、相机识别、TTS 队列/播放、退出交接）；环境风险/未确认告警不再永久阻止休眠。告警与风险跃变通过 `_user_activity()` 唤醒并重置空闲计时。
2. **休眠中巡检静默完成**：不唤醒屏幕、不渲染，只更新内存里的报告；本轮出现**新告警**（`patrol_alert_gate` 边沿门放行）或风险级别跃变才 `_user_activity()` 唤醒；同一持续风险不会每轮重复响铃/TTS/推送。
3. **第一下触摸只负责点亮**：暗屏/休眠时触摸上升沿先唤醒并 `continue`，避免盲触误触「确认退出/切模式」等按钮；唤醒后的下一次触摸正常操作。
4. **语音口令直接唤醒并处理**：主循环检测到 `voice_queue` 非空 → 先恢复背光与 eco 预览，再处理模式切换/做菜口令。
5. **退出兜底**：主循环退出时若仍在 dim/sleep，会先 `wake_screen()` 恢复背光并恢复音频监听，避免把黑屏留给 launcher。
6. **背光标称值保护**：进入 UI 时读取 `Display.get_backlight()` 作为恢复值；若上次异常退出留下 0，回退 100 防止唤醒仍黑屏。
7. **辅助灯恢复**：休眠前若 `maix.light.Light` 原本点亮，休眠时 `off()`，唤醒时 `on()`；原本关闭则不动（真机默认 `is_on=False, freq=10000`）。
8. **常驻服务边界**：`zaoling-console.service` 统一站（8770，管理台 + `/capture` 手机补拍）仍保持监听（手机补图是唤醒/补拍入口；旧 8765 独立服务已并入该站）；Omni 仅按需启动、休眠前必须退出（`_power_block_reason` 阻止休眠）；TTS 播报中/队列非空不休眠，休眠中无音频播放；关闭 ASR 可选 `--idle-sleep-audio`，此时触摸仍可唤醒。

## 2. 参数（CLI / 环境变量）

`scripts/board_run.py`（launcher 的 `board_app/main.py` 会加载 `map.env`，因此 env 也生效）：

| 参数 | 环境变量 | 默认 | 说明 |
|---|---|---|---|
| `--idle-dim-sec` | `KITCHEN_IDLE_DIM_SEC` | `30` | 降亮阈值秒；`--idle-sleep-sec 0` 时一并关闭 |
| `--idle-sleep-sec` | `KITCHEN_IDLE_SLEEP_SEC` | `90` | 熄屏休眠阈值秒；`0` 关闭整个闲时省电 |
| `--idle-sleep-audio` | `KITCHEN_IDLE_SLEEP_AUDIO=1` | 关 | 休眠时同时暂停常驻 ASR；默认保持 ASR 以便语音唤醒 |

> 设计取舍：厨房安全助手「快速唤醒」优先于极限省电，因此默认休眠保留 SenseVoice 监听与巡检；如现场需要更深省电，可开启 `--idle-sleep-audio`，此时触摸唤醒仍可用，语音唤醒不生效。

## 3. 真机实测（2026-12-22，`data/board_power_test.json`）

条件：停掉 launcher（其独占 VO），真实 `Display/Touchscreen/RealtimeCamera`；巡检用固定 safe 假分析隔离模型耗时；两轮完整 `dim→sleep→wake`（第一轮触摸唤醒，第二轮语音队列“巡检”唤醒）。
脚本：`scripts/board_power_bench.py --out /tmp/board_power_test.json`。

| 指标 | 实测 | 说明 |
|---|---|---|
| 背光（硬件回读） | `active 49.47 → dim 24.21 → sleep 0.0 → wake 49.47` | 真实 `Display.get_backlight()` 回读，两轮一致 |
| 唤醒后预览帧恢复延迟 | 触摸 **156ms** / 语音 **267ms** | 从触发唤醒到 `RealtimeCamera` 发布下一帧（真机 640×480 流） |
| 背光/UI 唤醒埋点 `wake_ms` | **0ms**（取整） | `wake_screen()` 调 `set_backlight` + `render()` 的同步耗时；亚毫秒级 |
| 预览帧率（相机 `seq` 估算） | active 约 **4.66fps**（样本 2.82/5.57/5.60） | eco 后约 **1.06fps**（发布间隔 0.25s→1.0s，读帧 sleep 0.02s→0.12s） |
| CPU 忙占比（`/proc/stat` 周期采样） | active 均值 **32.94%** → sleep 均值 **20.03%** | 同一脚本同一相机/轮询负载下；样本短（3 个 active 窗口 / 8 个 sleep 窗口），不是瓦数 |
| 唤醒路径 | 触摸 `power_wake reason=touch`、语音 `power_wake reason=voice` + `voice_mode_switch` | 两轮 `cycles=2`、`timed_out=false`、总耗时约 7.8s |
| 辅助灯 | 硬件存在（`maix.light.Light`，pin B25，初始关）；休眠关/唤醒恢复由单测覆盖 | 真机这只灯默认关闭，实测未点亮 |

> 诚实边界：**没有 USB 功率计/电流表，不写“省 X 瓦”**；CPU 忙占比是软件采样，不代表整机功耗；真机 bench 的巡检判定用 safe 假分析，真实 MAP/本地 VLM 耗时下休眠同样在 safe 后生效，但未做 1 小时长稳与真实厨房噪声下语音唤醒/误唤醒率统计。

## 4. 复现

```bash
# 1) 部署（仓库 → /maixapp/zaoling）
PINECAM_SSH=root@camai ./scripts/deploy_qa.sh --apply

# 2) 停 launcher（独占显示/VO），跑真机省电 bench，再恢复 launcher
ssh camai 'systemctl stop launcher.service'
ssh camai 'cd /maixapp/zaoling && python3 scripts/board_power_bench.py --out /tmp/board_power_test.json'
scp camai:/tmp/board_power_test.json data/board_power_test.json
ssh camai 'systemctl start launcher.service'

# 3) dev 单测
pytest tests/test_power_sleep.py -q
```

日常板端运行默认启用 30s 降亮 / 90s 熄屏；关闭：`KITCHEN_IDLE_SLEEP_SEC=0`；演示想快速看到效果：`--idle-dim-sec 3 --idle-sleep-sec 6`。

## 5. 埋点（`ui_events.jsonl`）

- `power_dim{idle_s, backlight, eco}`
- `power_sleep{idle_s, backlight, eco, audio_paused, asr_wake}`
- `power_wake{reason, from_state, wake_ms, backlight}`，`reason ∈ touch|voice|patrol_alert|patrol_risk|patrol_failed|cook_timer|blocked|loop_exit`

## 6. 后续可补强（不冒充已做）

- 2026-12-24 负载优化（详见 `docs/BOARD-LOAD-OPT-2026-12-24.md`）：持续隐患跨轮边沿告警（600s 才重复一次）、允许持续风险空闲熄屏、相机读帧 8fps→~3fps / eco ~1fps、常驻 ASR 静音/稳态噪声 VAD 门控、审计增量刷新与周期 `gc.collect()`。
- 加 USB 功率计测整机瓦数/电流（active/dim/sleep 各 10 分钟）。
- 真实厨房 24h 长稳：统计误报告警导致无法休眠的时长占比、语音唤醒成功率/误唤醒率。
- `--idle-sleep-audio` 的唤醒延迟与 ASR 重新监听耗时（当前只测了链路暂停/恢复，未做真机声学唤醒盲测）。
- 把「闲时省电」写进 3 分钟演示脚本：哨兵待机 → 屏幕渐暗/熄灭 → 掌上触摸 0.2s 内亮屏（或语音口令唤醒）→ 巡检告警强制点亮。