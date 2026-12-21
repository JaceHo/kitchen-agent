# EVAL · 实测数字与诚实边界（2026-12-21 更新）

所有数字附带条件；未测项明确写“未测”及原因，不编造。

## 1. 模型链路总览

| 场景 | 模型/位置 | 实测 |
|---|---|---|
| dev 食材识别 | 本机 llama.cpp `MiniCPM-V-4_6-Q4_K_M.gguf` @ :8081，3 张公开图库夹具 | 覆盖 3/3（个别重试），单图 4–12s；详见 §2 |
| qa 板上视觉判定（默认） | 松果CAM → 官方 MAP `MiniCPM-V-4.7-1B`，3 张夹具帧 ≤800px | 成功 3/3，**p50 1.29s / max 1.62s**，覆盖 0.67（英文漂移 1/3 如实记）；原始 `data/map_latency.json` |
| qa 板上视觉判定（**LAN 本地 MiniCPM-V**） | 板端真实 640×480 相机帧 → 局域网 Mac 本机 `MiniCPM-V-4_6-Q4_K_M.gguf` :18081 | 单帧 `vision.analyze_image` **8.48s**；`board_run` 1 轮 2 目标：person 返回结构判定 `normal=true`，stove 一次返回非完整 verdict（结构化漂移如实记录）；事件链 `ok=2`；原始 `data/lan_local_vlm_board.json`、`data/board_p0_p1_evidence.json` |
| 降本预筛 | 16×16 帧差 `PrefilterState`，阈值 6.0，interval 2s，板端静态屏幕场景 3 轮×2 目标（stove/person） | `total=6, analyzed=2, skipped=4, save_pct=66.7`；动态厨房场景**未测**（当前板在桌面/屏幕机位）；原始 `data/board_prefilter_bench.json` |
| 断网/不可达降级 | 板端 `MAP_API_BASE=http://127.0.0.1:9/v1`，away 模式 2 目标 | 两目标 `normal=false`、`判定失败（URLError）`；`local_cv.available=true`、`person_present_source=local_yolo`；事件链 `ok=2`；原始 `data/board_offline_failure.json` |
| qa 板端实时问答 Omni | MAP `MiniCPM-o-4.5-Realtime`，板端真实相机帧 + AudioIO | ready 1.3s（UI 同跑 1.79s）；首文本约 4.2s（含 1.5s 播报）；30 分片 ≈3.0s；UI 闭环通过；回声/打断/真人触控**未测**；详见 §4 |
| dev 本地 Omni | 本机 `MiniCPM-o 4.5 GGUF` + `llama.cpp-omni` :19080 `/backend` WebSocket；音频 WAV 回放/虚拟设备 | 主链路已接（`OmniMode` local `/backend` + 夹具帧 + `FileOmniAudio` WAV 回放）；实测 ready 4.09s（空闲 1.47s）、首文本 16.44s（空闲 6.81s）、首音频 20.06s、10 片/48000 B；详见 §4.1；真实 Mac 声卡双工**未测** |

## 2. dev 食材识别（本机 llama.cpp）

- 模型：`MiniCPM-V-4_6-Q4_K_M.gguf` @ `http://127.0.0.1:8081/v1/chat/completions`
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

- `board_prefilter_bench.json`：3 轮 × 2 目标、阈值 6.0、静态屏幕场景 → round1 分析 2，round2/3 全复用；
  `total=6, analyzed=2, skipped=4, save_pct=66.7`。边界：仅静态场景；厨房动态帧跳过率未测。
- `lan_local_vlm_board.json`：板端真帧 → LAN 本地 MiniCPM-V 4.6，单帧 8.48s；结构化漂移 1 次（stove）；
  事件链 2 条 ok。边界：单样本，不是均值；不代表板上直接跑模型（板 447MB/avail 210MB/swap0）。
- `board_offline_failure.json`：MAP 不可达 → 不假报 safe，`判定失败（URLError）`，local_yolo 补人在场字段，链 ok。
- `board_p0_p1_evidence.json`：以上三项汇总与复现命令。

## 4. MiniCPM-o 板端实测（qa profile，2026-12-21）

条件：松果CAM `maixcam2-943c`（aarch64）；真实 `RealtimeCamera` 帧（约 42KB/帧）；板端 `AudioIO`（AEC subband、mic_duck=0.2）；
主机 `say -v Tingting -r 125` 播报「这一步煎多久」，上下文「西红柿炒鸡蛋 · 把鸡蛋倒进锅里，中小火煎」。小样本首轮。

| 指标 | 条件 | 实测 |
|---|---|---|
| 建连到 `ready` | MAP realtime `MiniCPM-o-4.5-Realtime`，板端 WiFi/USB | 首轮 **1.3s**；UI 全流程同跑 **1.79s** |
| 主机开始播报 → 首段文本 | 含约 1.5s 播报；未做回声/打断盲测 | 约 **4.2s** |
| 音频输出 | 24k S16 单声道，100ms/分片 | 30 片 / 144000 B ≈ **3.0s** |
| 麦克风输入 | 1s/unit | 一轮 9 units，`mic_healthy` 无报错 |
| UI 闭环 | 「问AI」→ 说话→回复→「结束实时问答」；脚本注入触摸 + 真实屏/相机/ASR/AudioIO | 通过；返回菜谱页并显示「已结束实时问答」 |
| 回声闭环（修复后短问答，真实外放） | 板端 AudioIO subband + mic_duck=0.2 + PacedSpeaker + AEC 时钟修补；主机播报「鸡蛋要煎多久？」 | **AEC locked=true / delay=589ms / adapted=true / suppress_db=8.2dB / far_frames=49**；回答「鸡蛋倒进锅里，中小火煎。」；结束后 4s 静默仅 listen，无自触发 |
| 回声闭环（修复后长回答） | 主机播报「西红柿炒鸡蛋怎么做？」；连续 TTS 播放 | **locked 持续 true / far_frames=860 / delay 434–856ms**；播放期麦克风峰值 RMS 从修复前 4032–4053 降到 ~1.6–1.9k；无多段自触发 |
| 真人插话打断 / 真实厨房噪声 | 真人操作 | **未测**（自动播报回声闭环已测；真人打断听感、真实厨房噪声仍需实测） |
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

## 5. 未验证清单（诚实边界）

| 指标 | 条件 | 状态 / 原因 |
|---|---|---|
| 真实厨房双灶三态（开火/关火/空烧）unknown 率 | 自家厨房机位、≥3 张/态 | **未测**（当前真机机位为桌面/屏幕场景，板待装入厨房后复测） |
| 动态厨房帧预筛跳过率 | 真实灶台动态帧、帧差预筛 vs 完整推理 | **未测**（只有静态屏幕场景 66.7% 数据） |
| 并行语音负载时帧率 / 最大帧间隔 | o5 通话中跑巡检 | **未测**（未做并发压测） |
| 小时 token / 费用 | 1 小时真实使用 | **未测**（按 MAP 计费页核对后回填） |
| 本地 MiniCPM-V 多帧统计延迟 / unknown 率 | LAN 本地模式、≥30 帧 | **未测**（只有单样本 8.48s 与 1 次结构化漂移） |
| 真人厨房外放回声/打断 | 真实厨房环境 | 自动播报回声闭环已在真板修复并验证（AEC locked/adapted、4s 静默无自触发）；**真人插话打断听感与真实厨房噪声仍未测** |

## 6. 复现入口

```bash
python3 scripts/review_packet.py --live   # 重新测 MAP 延迟并刷新 data/map_latency.json
python3 scripts/board_preflight.py        # 板到当天采集 hostkind=board 设备证据
python3 scripts/claims_lint.py            # 口径守卫
```