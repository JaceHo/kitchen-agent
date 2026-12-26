# 模型贡献对照表（评委一页看懂：模型不是 API 连通测试）

> 口径：MiniCPM 输出必须驱动后续动作/完成判断；本地 vs 云端如实分列，不把 MAP 调用写成“本地模型”。

| 能力 | 模型/实现 | 运行位置 | 输出驱动了什么 | 可复算证据 |
|---|---|---|---|---|
| 灶台/水槽异常判定 | **MiniCPM-V 4.7-1B Q4**（dev 默认/可选 LAN 模式；早期 4.6 真机证据见下方说明） | Mac mini 局域网 | 结构化判定 → 状态机 → 屏幕/语音/推送/证据链 | `data/lan_local_vlm_board.json`（4.6 真实厨房帧历史证据，chain ok；有结构化漂移，见 EVAL） |
| 同上（qa 默认低延迟） | **MiniCPM-V-4.7-1B**（官方 MAP API） | 云端 | 3 目标同帧判定 → 状态机/事件 | `data/map_latency.json`：3/3，p50 1.29s、max 1.62s |
| 语音模式 / 带上下文的 AI 自由问答 | **MiniCPM-o 4.5 Realtime**（MAP）或 **MiniCPM-o 4.5 GGUF**（dev 本机 llama.cpp-omni） | 板端进程内 WebSocket / Mac 本地 | 自由问答 → 主屏右栏对话/语音播报 → 返回进入前模式 | `docs/EVAL.md` Omni 实测；`./misc_service/dev.sh mimic check --services` |
| 食材识别（灶台私厨） | **MiniCPM-V**（本地 :8081 或 MAP） | Mac/云端 | 识别结果 → 统一食材池 → 用户确认 → 本地菜谱检索推荐 | `docs/EVAL.md`；`tests/eval_ingredients.py` |
| 安全语音输入 | SenseVoiceSmall ONNX / 板端 `maix.sensevoice` | 板端本地 | 语音口令 → 模式切换/食材入池/CookSession/“我在这里”确认 | `tests/test_voice_flow.py`、`docs/EVAL.md`、真机六角度测试 |
| 人在场旁证 | YOLO11 Pose（`yolo11s_pose.mud`） | 板端本地 NPU | VLM 漏字段/失败时补 `person_present`；冲突只记 `local_person_conflict`，不覆盖云判定 | `data/board_offline_failure.json`（真实厨房断网：local_yolo 补字段，risk=unknown，manual_confirm） |
| 降本预筛 | 16×16 灰度帧差（确定性） | 板端本地 | 静止帧跳过 VLM 调用、复用旧判定；坏帧/unknown 强制分析；状态机仍按时间推进 | `data/board_prefilter_bench.json`：真实厨房静态 12→5（58.3%）；`kitchen_real_prefilter_stove_view.json`：12→3（75.0%） |
| 菜谱推荐/步骤 | 本地确定性模板检索（163 道） | 板端本地（非模型生成） | 推荐两菜、分步语音/屏幕/计时 | `scripts/coverage_report.py`；`kitchen/recipes.json` |
| 风险升级/证据链 | 状态机 + SHA-256 哈希链 | 板端本地 | safe/warn/danger 分级动作；可复核审计 | `data/*.json`、`data/events*.jsonl` |

## 本地模型贡献的三个硬事实

1. **真机闭环（4.6 历史证据）**：板端真实相机帧经局域网发给本地 MiniCPM-V 4.6，返回结构化判定并落 SHA-256 事件链
   （`data/board_p0_p1_evidence.json`；真实厨房帧 2 目标链 ok；偶发结构化漂移；单次约 8.48s 为早前单样本）。
2. **本地 Omni 可复现**：dev 全 mimic 下 VLM / SenseVoice+VoxCPM2 / MiniCPM-o 三服务全部本机模型，
   `./misc_service/dev.sh mimic check --services` 全 PASS，无云凭据。
3. **不夸大边界**：板端内存 447MB 放不下 MiniCPM-V 4.7-1B/4.6，因此 qa 默认 MAP API；本地模型模式是显式可切换的
   “本地优先/隐私/离线替代”路径，不能写成“板上本地跑大模型”。

## 评委复现命令

```bash
python3 scripts/claims_lint.py
python3 scripts/review_packet.py --live
python3 scripts/golden_path_demo.py
./misc_service/dev.sh mimic check --services
# 真板（可选）LAN 本地 MiniCPM-V：
python3 scripts/lan_local_vlm.py serve --port 18081
ssh camai 'cd /maixapp/zaoling && KITCHEN_ENV=qa MAP_API_BASE=http://<mac-lan-ip>:18081/v1 MAP_MODEL=MiniCPM-V-4_7-1B-Q4_K_M.gguf python3 scripts/board_run.py --rounds 1 --targets stove,person --no-push'
```