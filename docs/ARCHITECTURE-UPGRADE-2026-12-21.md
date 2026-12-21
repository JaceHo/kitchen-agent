# 架构反脆弱升级 · 2026-12-21

对齐 PineCAM / OpenBMB 最佳实践（端侧便宜且必须实时的能力 + MAP 云模型 +
Agent/Harness 闭环），结合当前松果 CAM 真机约束落地的四项改动。全部有回归测试
覆盖；未在板端部署前不把延迟/命中率写成实测数字。

## 真机约束（只读侦察）

- 板端预装 `local_vlm`（SmolVLM-256M-Instruct，仅英文，官方代码要求 4GB 内存版本）
  与 `local_chat`（Qwen2.5-0.5B）；但当前板端 `free -h`：total 447Mi /
  available 210Mi / swap 0，且常驻 SenseVoice ASR（约 94MB RSS）。
- 因此**不并加载本地 VLM/LLM**（会挤占相机/AI ISP 与 ASR 内存，且英文小模型对中文
  厨房判定不可靠）；本地只用预装的 3MB 级 YOLO11 Pose/Seg 做「人在场」旁证，
  视觉语义判定继续走 MAP MiniCPM-V。
- MiniCPM-o 实时全双工（预装 `map_omni_cam2`）在本轮升级之后已作为**可选问答模式**
  接入（P1 进程内会话 + P0 官方应用交接，见 `docs/OMNI-REALTIME-2026-12-21.md`）；
  核心巡检/步骤执行仍保持「本地 SenseVoice 连续监听 + 确定性状态机」，不让 o 接管。

## 落地改动

| 层 | 改动 | 反脆弱点 |
|---|---|---|
| MAP 调用 | `patrol` 同一轮同帧只调用一次 `analyze_fn`（三目标共用判定） | UI 模式三目标同一帧，MAP 调用 3×→1×；失败同轮缓存，不三次重试；不同帧仍逐目标判定 |
| MAP 调用 | `vision.analyze_image` 对断网/超时/429/5xx 有界重试（默认 1 次，0.4s 起指数退避，上限 2s） | 4xx/坏 body 不重试；最终失败仍返回 unknown 转人工；参数脏值自动 clamp |
| 板端本地 CV | 新增 `kitchen/local_cv.py::YoloPersonProbe`（预装 YOLO11 Pose，延迟加载一次） | 只报人在场；模型缺失/NPU 占用/detect 异常一律 `available=False` 回落云 VLM；VLM 漏 `person_present` 或失败时填入本地旁证并标注 `person_present_source=local_yolo`，冲突只记 `local_person_conflict` 不覆盖云判定 |
| 语音告警 | `VoiceSink` 持久 TTS 缓存（文本+模型 sha256，原子写入，坏 WAV 丢弃重建，默认 64 条有界）+ 断网本地短提示音 | 命中缓存不重复合成；合成失败/坏音频播本地提示音，仍失败才返回 False；`KITCHEN_TTS_CACHE=off` / `KITCHEN_TTS_FALLBACK_BEEP=0` 可关；旧 VoiceSink 默认契约不变 |

接线：`scripts/board_run.py` 默认启用本地探针（`--no-local-cv` /
`KITCHEN_NO_LOCAL_CV=1` 可关），`board_ui.run_ui_loop` 透传到巡检；
qa/prod profile 默认启用 TTS 缓存+提示音（`env/qa.yaml` 可覆写）。

## 验证

- 新增 `tests/test_arch_upgrade_2026_12_21.py`（19 例）：
  TTS 缓存命中/换模型/坏缓存自愈/容量驱逐/断网提示音/qa 默认开启；
  同帧复用与失败缓存；YOLO 探针加载一次/无人类/缺失/加载异常/detect 异常；
  本地旁证补字段/失败兜底/冲突标记/探针异常隔离；VLM 503/429/断网重试与
  4xx/坏 body 不重试。
- 全量回归：`/opt/homebrew/bin/pytest tests/ -q` → **1028 passed**。
- 口径守卫：`python3 scripts/claims_lint.py` → PASS。

## 仍未验证（诚实边界）

- 板端真实 YOLO11 Pose 加载耗时、与常驻 SenseVoice 共用 NPU 的并发表现、
  本地探针实际召回率：需部署后在真板测，不在 Mac 单测里编数字。
- TTS 缓存真实命中率、首包/播报延迟：需在板端累积运行后回填 `docs/EVAL.md`。
- MiniCPM-o 实时全双工已接为可选模式；真板双工音频延迟/回声听感仍待实测，
  不能直接与当前常驻链路并跑。