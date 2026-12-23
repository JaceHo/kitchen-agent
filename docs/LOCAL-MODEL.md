# 本地 MiniCPM 主链路（P0 补齐 · 2026-12-21）

## 为什么不是把 MiniCPM-V 硬塞进松果CAM

松果CAM 实测内存：total 447 MB / available 210 MB / swap 0。MiniCPM-V 4.7-1B Q4 权重约 0.67 GB（+ mmproj 1.11 GB），
物理上不可装入板端；官方部署文档也把本地 MiniCPM-V/o 定位在 Mac / PC（llama.cpp）。
因此本作品采用**三层混合架构**，而不是“纯云 API 套壳”或“硬塞板端”：

| 层 | 运行位置 | 模型/逻辑 | 作用 | 证据 |
|---|---|---|---|---|
| 边缘本地层 | 松果CAM（qa） | SenseVoice ASR、YOLO11 Pose、状态机、预筛、屏幕/扬声器/提示音、SHA-256 事件链 | 采集/唤醒/本地旁证/时序升级/离线告警 | `data/board_evidence.json`、`data/board_prefilter_bench.json` |
| 本地 MiniCPM 层（可选/局域网） | Mac mini M4 Pro（llama.cpp :8081）+ LAN 桥 :18081 | **MiniCPM-V 4.7-1B Q4** 视觉判定（2026-12-23 自 4.6 升级）；**MiniCPM-o 4.5 GGUF** 实时问答（dev 全 mimic） | 不进公网完成理解/识别/问答；作为本地模型贡献证据与隐私优先模式 | `data/lan_local_vlm_board.json`、`docs/EVAL.md`、`./misc_service/dev.sh mimic check --services` |
| 云模型层（默认 qa 低延迟） | 官方 MAP API | MiniCPM-V-4.7-1B、VoxCPM2 TTS、MiniCPM-o Realtime | 官方松果CAM 推荐 API 路径；板上 210MB 内存下获得低延迟（p50 1.29s） | `data/map_latency.json`、`docs/EVAL.md` |
| 断网兜底层 | 松果CAM 本地 | 状态机 + 本地屏幕/提示音 + TTS 缓存；VLM 失败标 unknown 转人工 | 断网不假报 safe；证据链仍落盘 | `data/board_offline_failure.json` |

## 实测：板端真实相机帧 → 局域网本地 MiniCPM-V → 动作/证据链

```bash
# Mac 上（llama.cpp :8081 已常驻）
python3 scripts/lan_local_vlm.py serve --port 18081

# 板端（同一 JM301 局域网；私网地址不会带 MAP_API_KEY）
ssh camai 'cd /maixapp/zaoling && KITCHEN_ENV=qa \
  MAP_API_BASE=http://192.168.31.105:18081/v1 \
  MAP_MODEL=MiniCPM-V-4_7-1B-Q4_K_M.gguf \
  python3 scripts/board_run.py --rounds 1 --targets stove,person \
  --mode home --no-screen --no-voice --no-push \
  --log /tmp/lan_local_test4.jsonl --json-out /tmp/lan_local_report4.json'
```

结果（原始记录 `data/board_p0_p1_evidence.json` / `data/lan_local_vlm_board.json`）：

- （以下为 2026-12-21 4.6 历史实测；2026-12-23 已升级 4.7-1B 并通过本机夹具帧验收，见文末升级记录）板端真实 640×480 相机帧经局域网发给 Mac 本机 `MiniCPM-V-4_6-Q4_K_M.gguf`，HTTP 200；
- 真实厨房相机帧（线缆/置物架视角）2 目标一轮：`stove` 返回「电线杂乱导致安全隐患」高置信（触发 `screen_alert+voice_callout`），`appliance state=unknown`；`person` 返回顶层 `item/hazards` 错位结构（结构化漂移如实记录）；
- 事件哈希链 `verify_chain`：`ok=True, count=2`；
- 单次 640×480 请求早前实测约 **8.48s**（单个样本，不是统计均值；MAP 板上 p50 1.29s）；本轮 CLI 整轮含相机预热在 90s 超时内完成；
- 诚实边界：本地 MiniCPM-V 偶发结构化漂移且会出现高置信「电线杂乱」告警（真实线缆画面，但是否算安全隐患需人工判断），
  因此默认 qa 仍用 MAP MiniCPM-V；本地模式用于“本地模型贡献/隐私优先/云端不可用”的演示与兜底。

## MiniCPM-o 4.5 本机全双工（dev）

`kitchen/local_omni.py` + `kitchen/omni_realtime.py` 新增本地协议：`llama.cpp-omni` `/backend` WebSocket，
音频通道支持 Mac 真实麦克风/扬声器 worker 或确定性 WAV 回放（`KITCHEN_OMNI_AUDIO_WAV`），
无板相机时用夹具帧。全 mimic 检查：

```bash
./misc_service/dev.sh mimic check --services
# PASS omni protocol=local · ws://127.0.0.1:19080/backend
# PASS 本机服务 vlm/voice/omni 运行中
```

仅 dev 生效；qa/prod 仍走 MAP Realtime / 官方 `map_omni_cam2` 交接，互不越界。

## 评委复现检查点

1. 本地模型贡献不是口头声明：`data/board_p0_p1_evidence.json` 有板端真实帧→本地 MiniCPM-V→事件链；
2. `docs/MODEL-CONTRIBUTION.md` 列清每个动作来自本地模型、云端模型还是确定性逻辑；
3. `python3 scripts/claims_lint.py` 会阻止把模型链路口径夸大为“无需任何云端/全程不出网”的绝对化表述（与 MAP 默认链路冲突）。

## 模型升级记录（2026-12-23）

- **Mac dev VLM**：`MiniCPM-V-4_6-Q4_K_M.gguf` → **`MiniCPM-V-4_7-1B-Q4_K_M.gguf`**（`~/code/ai/minicpm-v-4.7/models/`，GGUF 672,003,680 B + `mmproj-model-f16.gguf` 1,110,117,984 B），与官方 MAP 默认 `MiniCPM-V-4.7-1B` 同代。
- **llama.cpp**：Homebrew `9180` 不识别 4.7 的 `minicpmv4_7` projector，升级到 `1.2.0`（build 13368）；`llama-server` 约 8s ready，`:8081` `/v1/models` 返回 4.7-1B；夹具 `tests/fixtures/ingredients1.jpg` 冷启首图实测 3.47s；热态三张夹具 0.44–0.62s，分别命中「西红柿+鸡蛋 / 西红柿+鸡蛋 / 土豆+鸡蛋」（4.7 会吐英文与「土豆块/煎蛋」别名，已在 `kitchen/cooking.py` 做标准名归一与全滤空重试）。
- **保留 4.6 旧目录**：`~/code/ai/minicpm-v-4.6/` 未删除，用于回退；`KITCHEN_VLM_DIR` / `KITCHEN_VLM_MODEL` / `KITCHEN_VLM_MMPROJ` 可显式覆盖。
- **Omni 不换**：本机开源最新 GGUF 仍为 MiniCPM-o 4.5；MAP 虽已上线 `MiniCPM-o-5.5`，但 `o5V5` 不支持 `force_listen` 打断（见 `docs/CRO-AUDIT-2026-12-23-BARGE-IN-FEASIBILITY-ROUND13.md`），qa 保持 `MiniCPM-o-4.5-Realtime`。
- **松果CAM 不升级**：`/boot/ver` = `maixcam2-2026-11-20-maixpy-v4.12.6`（MaixPy 最新 4.12.6），`map_*` 应用 1.0.6，模型目录已含 `sensevoice-maixcam2` / `yolo11s_pose` / `yolo26n`；447MiB 内存不能装 MiniCPM-V，继续走「板端小模型 + MAP 云 VLM」混合。详见 `docs/MODEL-UPGRADE-AUDIT-2026-12-23.md`。

- 常驻方式：原 LaunchAgent `com.minicpm.v46.server` 会把旧 4.6 拉回 `:8081`，已卸载备份到 `~/code/ai/run/disabled-launchagents/`，改为 `com.minicpm.v47.server`（`~/code/ai/minicpm-v-4.7/start_server.sh`）。
