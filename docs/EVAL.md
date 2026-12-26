# EVAL · 实测数字与诚实边界（2026-12-21 更新；2026-12-23 动态评测 / 看门狗补测）

所有数字附带条件；未测项明确写“未测”及原因，不编造。

> **模型升级注记（2026-12-23）**：dev 本机 VLM 默认已从 MiniCPM-V 4.6 升级为 **MiniCPM-V 4.7-1B Q4_K_M**（与 qa 的 MAP `MiniCPM-V-4.7-1B` 同代）。本文件 §2/§3 的 4.6 实测数字保留为**历史基线**，未重跑完整评测；升级后单图冒烟 3.47s 与设备审查见 `docs/MODEL-UPGRADE-AUDIT-2026-12-23.md`。

## 1. 模型链路总览

| 场景 | 模型/位置 | 实测 |
|---|---|---|
| dev 食材识别（4.6 历史基线） | 本机 llama.cpp `MiniCPM-V-4_6-Q4_K_M.gguf` @ :8081，3 张公开图库夹具 | 覆盖 3/3（个别重试），单图 4–12s；详见 §2。2026-12-23 起默认模型为 4.7-1B（冷启首图 3.47s；热态 3 张夹具均命中期望主食材，0.44–0.62s；未重写历史表） |
| qa 板上视觉判定（默认） | 松果CAM → 官方 MAP `MiniCPM-V-4.7-1B`，3 张夹具帧 ≤800px | 成功 3/3，**p50 1.29s / max 1.62s**，覆盖 0.67（英文漂移 1/3 如实记）；原始 `data/map_latency.json` |
| qa 板上视觉判定（**LAN 本地 MiniCPM-V**，4.6 历史基线） | 板端真实 640×480 相机帧 → 局域网 Mac 本机 `MiniCPM-V-4_6-Q4_K_M.gguf` :18081 | 真实厨房 1 轮 2 目标：stove 报「电线杂乱」高置信（触发 screen_alert+voice_callout），appliance state=unknown；person 返回顶层 `item/hazards` 错位结构（结构化漂移如实记录）；事件链 `ok=2`。单帧 `vision.analyze_image` 早前实测 **8.48s**（单样本）；原始 `data/lan_local_vlm_board.json`、`data/board_p0_p1_evidence.json` |
| 降本预筛 | 16×16 帧差 `PrefilterState`，阈值 6.0，interval 2s，真实厨房静态机位 4 轮×3 目标（stove/sink/person） | 线缆/置物架视角 `total=12, analyzed=5, skipped=7, save_pct=58.3`（末轮 diff 5.2–5.6，接近阈值）；同日灶台视角 `12→3, save_pct=75.0`（diff 0.23–0.27）；真动态帧**未测**；原始 `data/board_prefilter_bench.json`、`data/kitchen_real_prefilter_stove_view.json` |
| 断网/不可达降级 | 真实厨房机位，板端 `MAP_API_BASE=http://127.0.0.1:9/v1`，away 模式 2 目标 | 两目标 `normal=false`、`判定失败（URLError）`；整体 **`risk=unknown`（不假报 safe）**；事件动作 `screen_alert+manual_confirm`；`local_cv.available=true`、`person_present_source=local_yolo`；事件链 `ok=2`；原始 `data/board_offline_failure.json` |
| qa 板端实时问答 Omni | MAP `MiniCPM-o-4.5-Realtime`，板端真实相机帧 + AudioIO | ready 1.3s（UI 同跑 1.79s）；首文本约 4.2s（含 1.5s 播报）；30 分片 ≈3.0s；UI 闭环通过；自动播报回声闭环与顺序多轮已测；产品已接入本地近端 VAD（固定 160ms AEC + 参考能量归一化门控 + 300–500ms 持续语音 + 1.5–2s 假打断恢复）+ `force_listen` 停播重放，**QA USB 输入路径 3 轮通过**；**近端输入路径支持随时打断；内置麦声学路径复测中**；真人触控未测；详见 §4 / §4.2 / `ENVIRONMENTS.md` |
| dev 本地 Omni | 本机 `MiniCPM-o 4.5 GGUF` + `llama.cpp-omni` :19080 `/backend` WebSocket；音频 WAV 回放/虚拟设备 | 主链路已接（`OmniMode` local `/backend` + 夹具帧 + `FileOmniAudio` WAV 回放）；实测 ready 4.09s（空闲 1.47s）、首文本 16.44s（空闲 6.81s）、首音频 20.06s、10 片/48000 B；详见 §4.1；真实 Mac 声卡双工**未测** |

## 2. dev 食材识别（本机 llama.cpp · 4.6 历史基线）

- 模型：`MiniCPM-V-4_6-Q4_K_M.gguf` @ `http://127.0.0.1:8081/v1/chat/completions`（2026-12-23 起默认升级为 `MiniCPM-V-4_7-1B-Q4_K_M.gguf`；下表为 4.6 历史实测）
- 样本：3 张公开图库食材图（`tests/fixtures/`），小样本，仅验证链路，不代表现场准确率
- 首测日期：2026-12-18；复现命令：`python3 tests/eval_ingredients.py`

| 图片 | 期望主食材 | 实测识别（代表性一次） | 覆盖 | 耗时 |
|---|---|---|---|---|
| ingredients1.jpg（番茄+蛋+调料静物） | 西红柿、鸡蛋 | 西红柿、鸡蛋、面包、橄榄油、糖、盐胡椒、番茄酱 | 100% | 6–9s |
| ingredients2.jpg（番茄炒蛋备料） | 西红柿、鸡蛋 | 西红柿、鸡蛋、大蒜、烧酒、糖 | 100% | 4–6s |
| ingredients3.jpg（熟菜场景，压缩至 640px） | 土豆、鸡蛋 | 鸡蛋、土豆、西红柿、奶酪碎、香菜 | 100%（重试后） | 8–12s |

过程中实测到的真问题：① 分辨率红线 2160×1270 原图 >120s，压到 640px 后 4.7s → 板端 max_side≤800；② 长提示偶发空返回/长推理 → 严格短提示 temp 0 重试；③ 中文约束下偶发英文项；④ 并发压测时 llama-server 偶发挂起（环境级）。

结论：VLM 只负责识别，菜谱走本地确定性模板检索（实测带图直接生成菜谱会出现英文菜名与步骤错误）。

## 3. 板端预筛/本地模型/离线证据（2026-12-21 真板）

原始文件均在 `data/`：

- `kitchen_real_map.json`：真实厨房灶台视角 1 轮 3 目标（MAP）：灶台 `off` 高置信（锅具无火焰），人在场由本地 YOLO 旁证 `false`；水槽目标误报「置物架上的瓶罐」中置信（触发 `screen_alert+manual_confirm`）；事件链 3 条 ok。小样本真实误报，不藏。
- `board_prefilter_bench.json`（真实厨房线缆/置物架视角，4 轮 × 3 目标，阈值 6.0，interval 2s）：
  `total=12, analyzed=5, skipped=7, save_pct=58.3`，末轮帧差 5.2–5.6 接近阈值。
- `kitchen_real_prefilter_stove_view.json`（同日真实厨房灶台视角，4 轮 × 3 目标）：`total=12, analyzed=3, skipped=9, save_pct=75.0`，帧差 0.23–0.27。
  边界：都只是静态机位小样本；真实厨房 6 场景×≥10 帧标签化动态评测仍未完成（历史审计见 §3.3）。
- `lan_local_vlm_board.json`：真实厨房帧 → LAN 本地 MiniCPM-V 4.6（线缆/置物架视角，2 目标）：`stove` 报电线杂乱高置信（`screen_alert+voice_callout`），`appliance state=unknown`；`person` 返回顶层 `item/hazards` 错位结构（结构化漂移）；事件链 2 条 ok。单帧 8.48s 为早前单样本，不是均值；不代表板上直接跑模型（板 447MB/avail 210MB/swap0）；因此默认 qa 仍用 MAP。
- `board_offline_failure.json`：真实厨房 MAP 不可达 → `risk=unknown`（不假报 safe），两目标「判定失败转人工」（`未知`）执行 `screen_alert+manual_confirm`，local_yolo 补 `person_present=false`，链 2 条 ok。
- `board_p0_p1_evidence.json`：以上真实厨房证据汇总与链校验（ok）。

## 3.1 闲时省电/快速唤醒（2026-12-22 真板）

条件：松果CAM `maixcam2-943c`，停 launcher 独占后真实 `Display/Touchscreen/RealtimeCamera`；巡检判定用固定 safe 假分析隔离模型耗时；两轮完整 `dim→sleep→wake`（触摸、语音队列“巡检”各一轮）。原始 `data/board_power_test.json`；脚本 `scripts/board_power_bench.py`；设计见 `docs/POWER-SLEEP.md`。

| 指标 | 实测 | 说明 |
|---|---|---|
| 背光硬件回读 | `active 49.47 → dim 24.21 → sleep 0.0 → wake 49.47` | 两轮一致；`Display.get_backlight/set_backlight` |
| 唤醒后预览帧恢复 | 触摸 **156ms** / 语音 **267ms** | 触发唤醒→`RealtimeCamera` 发布下一帧（640×480） |
| 唤醒埋点 `wake_ms` | 0ms（取整） | 同步背光+重绘耗时亚毫秒 |
| 预览帧率（相机 seq） | active 均值 **4.66fps** → eco **1.06fps** | 发布间隔 0.25s→1.0s；读帧 sleep 0.02s→0.12s；不重开相机 |
| CPU 忙占比（`/proc/stat`） | active 均值 **32.94%** → sleep **20.03%** | 短窗口样本（3/8 个）；不是整机瓦数 |
| 唤醒路径 | `power_wake reason=touch`、`reason=voice` + `voice_mode_switch` | `cycles=2`、`timed_out=false`、约 7.8s |
| 安全约束 | 休眠仅 `risk=safe` 且无未确认告警；告警/失败/unknown/计时/交互强制 active | 单测 `tests/test_power_sleep.py` |

边界：无 USB 功率计（不写“省 X 瓦”）；未做 24h 长稳与真实厨房噪声下唤醒率；真机 bench 未走真实 VLM；辅助灯硬件存在（pin B25，默认关）关/恢复仅单测覆盖。

## 3.2 家庭饮食记忆与营养粗估（2026-12-22，dev）

条件：Mac dev / fake maix 主循环，不连模型、不依赖真板；参考值为常见可食部近似，**不是称重或实验室检测**。

| 项 | 实测/验证 | 说明 |
|---|---|---|
| 食材覆盖 | 82/82 菜谱食材有成分表 | `tests/test_nutrition_memory.py`；新增食材必须补表否则测试失败 |
| 估算区间 | 默认 2 人份 + 食材类别克重 + 20g 油 + 3g 盐；统一 ±30% | 输出带 `confidence=estimated` 与 low/high；不是精确热量承诺 |
| 家庭参考 | 5 个预设（成人通用/男/女/老人/学龄儿童），可多人叠加 | 按等份/份数分摊；不假装知道每人实际吃了多少 |
| 缺口推荐 | 对照食物组 + 蛋白质/钙/铁/维 C/纤维/钠；遵守忌口、避开最近 3 天、现有食材优先 | 输出“不足/接近/偏高”，不做疾病判断、不开处方 |
| 持久化/隐私 | `diet_log.jsonl`（0600、SHA-256 哈希链、30 天滚动）+ `diet_profile.json` | 只存菜名/份数/估算营养/食材克重；不存照片/音频；坏链拒读，只允许显式清空恢复 |
| dev 集成 | 烹饪页/巡检页语音链路、做菜完成「开饭」、今日粗估条、审计饮食筛选 | `tests/test_nutrition_ui_integration.py`；UI 条带仅在今日有记录时显示，不遮主 CTA |

**未验证/诚实边界**：没有真实用户基线；没有称重/实验室对照（误差只给 ±30% 估算区间，不等于真实误差分布）；家庭每个人实际摄入量未知；真实厨房/真板上的营养 UI 像素与语音识别未在本节声称，需部署后补证。

## 3.3 长稳 / 看门狗 / 历史动态审计（2026-12-23 真板补测）

- `data/board_dynamic_eval.json`（只读解析板端 `audit.jsonl` + 历史照片，不搬运照片）：
  - 历史审计 **857 条记录**，其中巡检 **822 轮**，跨度 **45.3h**（含 1 段约 21.1h 停机间隔）；
  - 巡检 `risk=safe 788 / unknown 34`，**unknown 轮次率 3.53%**；目标判定 2447 条，unknown 90，**目标 unknown 率 3.68%**；原因：`RuntimeError` 72、`URLError` 9、`TimeoutError` 9；
  - 预筛按会话累计 **19 会话 / total 2277 / analyzed 129 / skipped 2148，省 94.3%**；已出现 `max_reuse_sec=60` 上限字段（旧历史会话多为旧代码无 cap）；
  - 历史照片相邻帧差（16×16 灰度、阈值 6.0）**797 对**：静态 <6 共 756、动态 ≥6 共 41，**历史动态占比 5.1%**（p50 0.309 / p95 6.034 / max 91.02）。
  - **边界**：历史照片/摘要绝大多数是办公桌/工作台，不是真实厨房；5.1% 不能冒充「真实厨房 6 场景动态评测」。真实厨房 6 场景×≥10 帧标签化评测仍需现场采帧后补（4–8h，0 现金）。
- `data/board_watchdog_restart_test.json`（看门狗真板 kill -9 受控测试）：
  - `zaoling-watchdog.service` 常驻（interval 5s / dead-threshold 1）；`kill -9` App 后 **3.523s 自动恢复**（≤10s 通过），路径 `write /tmp/run_app.txt -> restart launcher`（`method=run_app_restart_launcher`；stale busy lock 已清理；`restarts=1 / failures=0`）。
  - 关键修复：launcher 启动时读 `/tmp/run_app.txt` 决定立即拉起 App；不写该文件时只停在桌面（此前 25s/失败根因）。`board_watchdog.py` 已将该写入内置并配退避与 launcher inactive 维护态跳过。
- 长稳 soak 与 OOM 修复（2026-12-23）：
  - **pre-fix 失败证据（真实发现）**：`data/board_soak_pre_console_fix.json`（15 样本 / 206.68s / console 失败 14 / 可用内存最低 9.4MB）与 `data/board_soak_24h_pre_console_fix.json`（10 样本 / 466.79s / stale=1 / console 失败 10 / 可用内存最低 9.1MB）。根因：`/api/dashboard` 每次刷新对全部 800+ 历史照片重哈希，447MB 板端管理台线程堆积，CPU 5min37s、anon-rss ~140MB 后被 OOM killer 杀掉（console 服务被 systemd 重启）。
  - **修复**：`kitchen/console.py` 看板只校验最近 12 条照片（`start_line` 保留真实行号）；`kitchen/audit_log.py` 按 `(path,size,mtime,declared_sha)` 缓存照片哈希；`scripts/board_soak.py` 内存下限按 447MB 板带相机基线调为 50MB、console 超时 5s。修复后板端 `/api/dashboard` 实测 **1.66 / 1.50 / 1.37s**（链 872 条 ok；修复前 >10s 超时/堆积）。
  - **post-fix 300s 基线**（`data/board_soak.json`）：26 样本 / 294.14s（<300s 标 `SMOKE`，不冒充长稳）；console **0 失败**（delay p50 1652.6ms / max 2903.3ms）；可用内存 min 81.7 / p50 84.85MB；App RSS 93.9–96.7MB；restarts 0；stale 0；温度最高 46.35°C；audit +18.91KB / events +41.9KB。
  - **post-fix 24h soak 阶段快照**（`data/board_soak_24h_inprogress.json`）：321.23s / 11 样本 / `PASS`（仅 5 分钟检查点）；console 0 失败（p50 1779.6ms / max 3119.9ms）；可用内存 min 80.2MB；restarts 0；stale 0；温度最高 45.35°C。板端 86400s soak（`board_soak_24h.json/.jsonl`）**仍在运行，未满 24h，不提前写通过**。

## 4. MiniCPM-o 板端实测（qa profile，2026-12-21）

条件：松果CAM `maixcam2-943c`（aarch64）；真实 `RealtimeCamera` 帧（约 42KB/帧）；板端 `AudioIO`（AEC subband、mic_duck=0.2）；
主机 `say -v Tingting -r 125` 播报「这一步煎多久」，上下文「西红柿炒鸡蛋 · 把鸡蛋倒进锅里，中小火煎」。小样本首轮。

| 指标 | 条件 | 实测 |
|---|---|---|
| 建连到 `ready` | MAP realtime `MiniCPM-o-4.5-Realtime`，板端 WiFi/USB | 首轮 **1.3s**；UI 全流程同跑 **1.79s** |
| 主机开始播报 → 首段文本 | 含约 1.5s 播报；未做回声/打断盲测 | 约 **4.2s** |
| 音频输出 | 24k S16 单声道，100ms/分片 | 30 片 / 144000 B ≈ **3.0s** |
| 麦克风输入 | 1s/unit | 一轮 9 units，`mic_healthy` 无报错 |
| UI 闭环 | 点「语音」说「问AI」→ 说话→回复→「结束实时问答」；脚本注入触摸 + 真实屏/相机/ASR/AudioIO | 通过；返回烹饪页并显示「已结束实时问答」 |
| 回声闭环（修复后短问答，真实外放） | 板端 AudioIO subband + mic_duck=0.2 + PacedSpeaker + AEC 时钟修补；主机播报「鸡蛋要煎多久？」 | **AEC locked=true / delay=589ms / adapted=true / suppress_db=8.2dB / far_frames=49**；回答「鸡蛋倒进锅里，中小火煎。」；结束后 4s 静默仅 listen，无自触发 |
| 回声闭环（修复后长回答） | 主机播报「西红柿炒鸡蛋怎么做？」；连续 TTS 播放 | **locked 持续 true / far_frames=860 / delay 434–856ms**；播放期麦克风峰值 RMS 从修复前 4032–4053 降到 ~1.6–1.9k；无多段自触发 |
| 真实外放回声 / 连续多轮 / 生成中打断（2026-12-23 补测） | 松果CAM 真实 AudioIO + Mac 扬声器合成语音 + MAP / QA USB 输入路径 | **顺序多轮通过**（Q1→答完后 Q3 均答出）；Round12 普通输入未打断；Round13 实测 `force_listen` 可截断输出；Round14 App 已接入近端 VAD + 停播重放，**QA USB 输入路径 3 轮通过**（`ENVIRONMENTS.md`）；**近端输入路径支持随时打断；内置麦声学路径复测中**；详见 §4.2 / Round13 / `ENVIRONMENTS.md` |
| 真人自然语音插话 / 真实厨房噪声 | 真人操作 | **未测**（本轮只测 Mac 合成语音；真实厨房噪声、真人听感仍需实测） |
| 真人手指触屏 | 物理触摸 | **未测**（本轮为脚本注入触摸） |

## 4.1 MiniCPM-o dev 本机实测（Mac，2026-12-21，非板端）

条件：Mac 本机 `llama-omni-server :19080/backend` + MiniCPM-o 4.5 Q4_K_M GGUF；夹具帧 `tests/fixtures/ingredients1.jpg`；
`FileOmniAudio` 回放 `say -v Tingting -r 170`「西红柿炒鸡蛋，鸡蛋要煎多久？」（16k 单声道 WAV）；上下文同 qa；
服务已预热（`omni_init` 完成）。本机同时运行 VLM/voice 时数值波动较大，仅记录链路已通与量级，不代表板端性能。

| 指标 | 条件 | 实测 |
|---|---|---|
| 建连到 `ready` | dev local `/backend`，预热后 | **4.09s**（另一次空闲时 **1.47s**） |
| 首段文本 | 从会话开始计，受本机 GPU 并发负载影响 | **16.44s**（空闲首轮 **6.81s**） |
| 首段音频 | 24k S16，100ms/分片，`FileOmniAudio.play_chunks` | **20.06s**；一轮 **10 片 / 48000 B**（另一次 19 片 / 88320 B） |
| 文本清理 | local 协议清理裸 `<think>` 标签 | 输出正常「西红柿炒鸡蛋，把鸡蛋倒锅里，中小火煎到熟透就行。」 |
| 本地人形预筛 | dev `DevPersonProbe(auto)` OpenCV HOG，夹具帧 | **~0.56s**，`available=true person_present=false source=local_cv_mac`；mimic 模式 <1ms |
| 真实 Mac 麦克风/扬声器双工一轮 | `omni_audio_worker.py` + `~/code/ai/voice-venv`；UGREEN USB MIC-CM564（input idx=2）+ Mac mini Speakers（output idx=3） | **已测**：ready=1.03s；提问期麦克风 RMS 712/595/765/215，静默期 1–7；最终文本「看菜谱，鸡蛋中小火煎一分钟就好啦。」；音频 10 片 / 48000B（24k S16）；无 error、worker healthy、停止后 `_proc=None`。Mac 无 AEC，外放被自麦拾到 RMS 171/368 属平台边界 |


## 4.2 MiniCPM-o 真板声学专项验证（2026-12-23，qa board + dev）

条件：QA 板 `maixcam2-943c` 直连 Mac；真实 `AudioIO`（`subband` AEC / `mic_duck=0.2`）与真实 `RealtimeEngine` + MAP；Mac 扬声器 `Mac mini Speakers` 播报 MAP TTS 合成问题（测试时临时把 Mac 输出音量 38→72，测完已恢复 38）；为独占音频硬件，测试期间停 `launcher.service`/`kitchen_agent`，测完已恢复在线（`zaoling-console.service`、`launcher.service` active，App pid 35469，dashboard 200）。

| 验证项 | 实测 |
|---|---|
| MAP 文本事件 | 逐块 `response.output.delta kind=text` 无 `text/delta/transcript` 字段；长回答末尾可补发一次全文快照 `{'kind':'text','response_id':..., 'text':'…'}`（多轮探针 Q1/Q2 均有）。**无流式转写，UI 文字是 best-effort 末次快照；语音仍是主通道** |
| 板端麦克风拾取 Mac 扬声器（音量 38） | 基线 RMS≈0.004；播报「下一步，把鸡蛋倒进锅里」时 unit RMS 0.00985/0.01181（peak 0.0505/0.0606），声学耦合成立但电平偏低 |
| AudioIO 回声对比（MAP TTS 5.44s 真实外放） | `aec=off, duck=1.0`：播放期 RMS 中位 0.50106（max 0.63051）；`subband, duck=0.2`：播放期 0.03952（max 0.05849），AEC locked=1/adapted=1/suppress_db=2.16/delay=932.56ms；`subband, duck=1.0`：播放期 0.38295，AEC suppress_db=3.23/delay=481.12ms。**AEC 单独仅 2–3dB，主要靠 duck 0.2 压回声**；播放期反复出现 300–575ms 采集断裂并深压 0.5s |
| QA 真声学端到端（Mac 扬声器 TTS 三问） | Q1「西红柿炒鸡蛋怎么做？」→ 答出（44 段音频 4.4s，末次文字快照「先炒鸡蛋，再炒西红柿，合炒调味。」）；**Q2「盐什么时候放？」在 Q1 回答播放中插入 → 无任何文字/新音频响应**；Q3「要炒多久？」在安静后问 → 答出「嗯，大概五六分钟就可以了。」（33 段音频 3.3s）。**Round12 历史结果：顺序多轮通过；生成中打断未通过**（Round13/14 已补 `force_listen` 接入与 QA USB 路径验证） |
| 协议层数字插话（排除声学） | Q1 回答流式输出期间，直接把 Q2 的 16k PCM16（MAP TTS 合成）按 1s unit 注入麦克风输入；Q1 继续输出 82 段音频并结束，Q2 在随后 14s 内无响应。**注意：Round12 未发送 `force_listen`；Round13 复核实测 `input.append.force_listen=true`（SDK `interrupt()`）可截断当前回答并进入聆听；Round14 App 已接入该机制并通过数字单测与 QA USB 输入路径 3 轮验证** |
| dev 真声学（Mac 本机） | `KITCHEN_DEV_MIMIC=0 KITCHEN_ENV=dev KITCHEN_TEST_HARDWARE=1 pytest tests/test_current_hardware_angles.py::test_c3_...` → **1 passed in 24.19s**：Mac 扬声器播报含「下一步」被 pause 不自触发，真人「下一步」只生效一次。Mac 无硬件 AEC 仍是平台边界 |

结论：**顺序多轮与自动播报回声闭环可在真板声学环境验证；产品已接入本地近端 VAD（固定 160ms AEC + 参考能量归一化门控 + 300–500ms 持续语音 + 1.5–2s 假打断恢复）+ MAP `force_listen` 停播重放（数字单测通过，QA USB 输入路径 3 轮通过）；当前统一口径为「近端输入路径支持随时打断；内置麦声学路径复测中」。** 真机内置麦 3 轮声学打断、纯回声 12–30s 零误触与真实厨房噪声/真人自然语音仍待真板复测。

## 5. 未验证清单（诚实边界）

| 指标 | 条件 | 状态 / 原因 |
|---|---|---|
| 真实厨房双灶三态（开火/关火/空烧）unknown 率 | 自家厨房机位、≥3 张/态 | **部分实测/未完成**：关火态已测（灶台视角 MAP 判 `off` 高置信，锅具无火焰）；开火/空烧未在无人值守下开启真实明火，unknown 率样本不足未统计；另一次采集机位指向灶台旁线缆/置物架视角 |
| 动态厨房帧预筛跳过率 | 真实灶台动态帧、帧差预筛 vs 完整推理 | **部分实测/未完成**：真实厨房静态小样本 12→5（58.3%）与 12→3（75.0%）；历史板端审计（办公桌场景为主）+帧差归档 797 对 → 动态占比 5.1%、预筛省 94.3%（19 会话/2277 次目标）；**真实厨房 6 场景×≥10 帧标签化动态评测仍未完成** |
| 并行语音负载时帧率 / 最大帧间隔 | o5 通话中跑巡检 | **未测**（未做并发压测） |
| 小时 token / 费用 | 1 小时真实使用 | **未测**（按 MAP 计费页核对后回填） |
| 本地 MiniCPM-V 多帧统计延迟 / unknown 率 | LAN 本地模式、≥30 帧 | **未测**（已有真实厨房 2 目标单轮 + 早前屏幕帧样本；观察到结构化漂移与高置信线缆告警；样本不足统计均值/unknown 率） |
| 真实厨房 MAP 误报/unknown 率 | 真实厨房小样本 | **未统计**（灶台视角 1 轮 3 目标中水槽目标误报置物架瓶罐 1 次；仅小样本观察） |
| 真人厨房外放回声/打断 | 真实厨房环境 | 自动播报回声闭环与顺序多轮已真板实测；产品已接入近端 VAD + `force_listen` 停播重放，QA USB 输入路径 3 轮通过（`ENVIRONMENTS.md`）；**近端输入路径支持随时打断；内置麦声学路径复测中**（固定 160ms AEC + 参考能量归一化门控 + 1.5–2s 假打断恢复已实现，真板 3 轮声学闭环待测）；**真人自然语音与真实厨房噪声仍未测** |
| 闲时省电整机功耗（瓦/电流） | active/dim/sleep 各 10 分钟，USB 功率计 | **未测**（无功率计；只测了背光硬件值、预览帧率、`/proc/stat` CPU 忙占比） |
| 闲时省电 24h 长稳/语音唤醒率 | 真实厨房常驻 | **进行中/未满 24h**：post-fix 300s 基线 `data/board_soak.json`（294s SMOKE，console 0 失败、mem min 81.7MB、restarts 0）+ 5 分钟快照 `data/board_soak_24h_inprogress.json`（321s PASS checkpoint）；板端 86400s soak 运行中；`--idle-sleep-audio` 真机声学唤醒未测 |
| 看门狗 kill -9 自恢复 | 板端 `zaoling-watchdog.service`，受控 kill -9 | **通过（单次实测）**：3.523s 恢复（≤10s 目标），`data/board_watchdog_restart_test.json`；stale busy lock 清理成功，退避逻辑单测覆盖 |
| 营养粗估误差/份量真实克重 | 实际称重对照（≥20 道） | **未测**（菜谱无克重，只按食材类别默认克重 + ±30% 区间；不声称临床/精确） |
| 饮食记忆真实用户留存/首次记录率 | 真实家庭使用 | **未验证**（本轮仅 dev 集成测试；无用户基线，不编造漏斗数字） |
| 营养 UI 真板 640×480 像素验收 | 部署后真板 `KitchenUI.render/snapshot` | **部分实测**：烹饪页有今日记录时「今日粗估：369千卡 · 蛋白16/60g · 蔬菜300g」条真实渲染（`data/board_nutrition_ui.png`，640×480；脚本预置 1 顿，预览为无实时帧占位）；不遮底部食材条与主 CTA。审计页饮食筛选真板像素未单独截图 |

## 6. 复现入口

```bash
python3 scripts/review_packet.py --live   # 重新测 MAP 延迟并刷新 data/map_latency.json
python3 scripts/board_preflight.py        # 板到当天采集 hostkind=board 设备证据
python3 scripts/claims_lint.py            # 口径守卫
# 真机闲时省电（需先停 launcher 独占显示；测完恢复）
ssh camai 'systemctl stop launcher.service' && ssh camai 'cd /maixapp/zaoling && python3 scripts/board_power_bench.py --out /tmp/board_power_test.json' && ssh camai 'systemctl start launcher.service'
pytest tests/test_power_sleep.py -q       # dev 省电状态机/主循环/相机 eco 单测
```