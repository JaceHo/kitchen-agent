# 模型 / 系统升级审计 · 2026-12-23

> **2026-12-24 更新（实机 404）：** MAP 已下线 `MiniCPM-o-4.5-Realtime`（`/v1/models` 不再返回，
> realtime 端点返回 `404 model_not_found`），线上可用实时模型为 **`MiniCPM-o-5.5`**。
> qa/prod 已切到 `MiniCPM-o-5.5` 并关闭自动交接 `handoff_app`：预装 `map_omni_cam2` 硬编码 4.5 已不可用，
> 交接只会把前屏切到该应用开始页；失败时改为留在灶灵 UI 内提示，自动升级(voice_auto)永不切应用。

用户问题：松果CAM 是否需要升级系统/模型（查在线社区），Mac dev 本地模型是否要升级到竞赛/社区最新。

## 1. 松果CAM（maixcam2-943c）实机结论：无需升级

| 项 | 实机现状 | 社区/官方最新 | 结论 |
|---|---|---|---|
| 系统镜像 | `/boot/ver` = `maixcam2-2026-11-20-maixpy-v4.12.6` | MaixPy 最新发布 `v4.12.6`（2026-11-10，SourceForge）；Gitee 镜像 2026-12-16 更新 | 已是最新 4.12.6 构建，不动 |
| 系统兼容环境 | Ubuntu 22.04 LTS，kernel `4.19.125`，Python 3.13，`maix.__version__=4.12.6` | 官方 MaixCAM2 支持 Ubuntu + MaixPy | 一致 |
| ModelBest 应用 | `map_vision_cam2` / `map_omni_cam2` / `map_voxcpm_cam2` / `map_ocr_cam2` 均 `1.0.6`；updater `2.0.0` | 与当前 `/maixapp/modelbest/current` 一致 | 不用动；按规程除 `run/busy` 外不改 `/maixapp/modelbest` |
| 预装模型 | `/root/models` 有 `sensevoice-maixcam2`、`yolo11s_pose.mud`、`yolo11n_pose.mud`、`yolo26n.mud`、`smolvlm-256m-instruct-maixcam2`、`Qwen2.5-0.5B-Instruct` 等（mtime 2026-11-20） | MaixPy `maix.nn` 已提供 YOLO26 API；MaixCAM2 支持 SmolVLM-256M（1G 内存）及 InternVL2.5-1B/Qwen3-VL-2B（需 4G） | 预装即最新系统套件；本机 447MiB 内存（可用 280MiB、swap 0）不适合并加载 VLM/LLM；继续用 SenseVoice + YOLO11 Pose 旁证，不冒险换 YOLO26 探针 |
| 云端模型 | qa 默认 MAP `MiniCPM-V-4.7-1B`；Omni `MiniCPM-o-4.5-Realtime`；TTS `VoxCPM2` | MAP `/v1/models`（2026-12-23 实测）10 个模型含 `MiniCPM-V-4.7-1B/35B-A3B`、`MiniCPM-o-5.5`、`MiniCPM5-*`、`MiniCPM-OCR-1.0/Jev`、`VoxCPM2` | qa 已是视觉最新的 4.7-1B；Omni 因 o5/5.5 不支持 `force_listen` 打断，保留 4.5 Realtime |

在线来源：
- Sipeed Wiki MaixPy：https://wiki.sipeed.com/maixpy/en/ ；`maix.nn` YOLO26 API：https://wiki.sipeed.com/maixpy/api/maix/nn.html
- MaixPy 发布记录（SourceForge，v4.12.6 2026-11-10）：https://sourceforge.net/projects/maixpy/files/
- MaixCAM2 系统镜像说明：https://wiki-1257822122.cos-website.ap-guangzhou.myqcloud.com/hardware/zh/maixcam/maixcam2_os.html
- OpenBMB 松果CAM 火种计划：https://openbmb.cn/spark-program/pineacam

## 2. Mac dev 本地模型结论：VLM 升级，Omni 保留

| 模型 | 升级前 | 升级后/决策 | 依据 |
|---|---|---|---|
| 视觉 VLM | `MiniCPM-V-4_6-Q4_K_M.gguf`（`~/code/ai/minicpm-v-4.6`） | **升级为 `MiniCPM-V-4_7-1B-Q4_K_M.gguf`**（`~/code/ai/minicpm-v-4.7`） | OpenBMB / HF 最新为 MiniCPM-V 4.7（1B/35B-A3B），竞赛 MAP 默认也是 `MiniCPM-V-4.7-1B`；1B 适合 24GB M4 Pro 本地 mimic，35B-A3B 留给云端 |
| 推理引擎 | Homebrew llama.cpp `9180` | 升级到 `1.2.0`（build 13368） | 旧 9180 加载 4.7 mmproj 报 `unknown projector type: minicpmv4_7`；新版本正常加载 |
| 实时 Omni | `MiniCPM-o 4.5 GGUF`（本机）/ `MiniCPM-o-4.5-Realtime`（MAP） | **保留 4.5** | HuggingFace OpenBMB 最新开放 GGUF 仍为 MiniCPM-o 4.5；MAP `MiniCPM-o-5.5` 的 o5V5 协议不支持 `force_listen` 打断（Round 13 实测），换它反而丢当前 barge-in 路线 |
| TTS | VoxCPM2 | 已是当前最新 | MAP `VoxCPM2`；本机 `~/code/ai/voxcpm2` 无需换 |
| ASR | SenseVoiceSmall ONNX（dev）/ maix.sensevoice（板端） | 保留 | 板端预装 `sensevoice-maixcam2` 已是 4.12.6 套件；无更适配的官方替换 |

### 本机验证（2026-12-23）

- 下载：`MiniCPM-V-4_7-1B-Q4_K_M.gguf` 672,003,680 B、`mmproj-model-f16.gguf` 1,110,117,984 B（HF `openbmb/MiniCPM-V-4.7-1B-gguf`）。
- 启动：`llama-server` 约 8s ready；`:8081` 健康后 `/v1/models` 报 `MiniCPM-V-4_7-1B-Q4_K_M.gguf`。
- 冒烟：`tests/fixtures/ingredients1.jpg` 经 `kitchen.vision.analyze_image` 冷启 3.47s 返回合法结构化 JSON；`recognize_ingredients` 热态三张夹具 0.44–0.62s，命中 3/3 期望主食材（西红柿+鸡蛋 / 西红柿+鸡蛋 / 土豆+鸡蛋）。
- 兼容修正：4.7-1B 会输出英文（ tomatoes/eggs ）与刀工/做法别名（土豆块/煎蛋），且首答全被白名单滤空时旧逻辑误当成功；已补标准名归一、刀工后缀/别名兼容、全滤空走严格重试，并加回归测试（`tests/test_screen_pollution_gaps.py`）。
- 旧 4.6 目录保留可回退；环境变量 `KITCHEN_VLM_DIR` / `KITCHEN_VLM_MODEL` / `KITCHEN_VLM_MMPROJ` 可覆盖。
- 常驻方式：原 `~/Library/LaunchAgents/com.minicpm.v46.server.plist`（KeepAlive 会把旧 4.6 拉回 :8081）已卸载并备份到 `~/code/ai/run/disabled-launchagents/`，改为 `com.minicpm.v47.server`（`~/code/ai/minicpm-v-4.7/start_server.sh`，保留 `--cache-ram 512` 内存约束）。

在线来源：
- HF 模型卡（含 llama.cpp 用法、mmproj/量化文件）：https://huggingface.co/openbmb/MiniCPM-V-4.7-1B-gguf
- OpenBMB MiniCPM-V 仓库：https://github.com/OpenBMB/MiniCPM-V
- OpenBMB MiniCPM-o 4.5 GGUF：https://huggingface.co/openbmb/MiniCPM-o-4_5-gguf
- MAP 模型列表以 `GET https://api.modelbest.cn/v1/models` 实测为准
