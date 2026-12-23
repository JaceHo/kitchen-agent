# 「小灵」唤醒 Omni 双向实时语音（2026-12-24）

> 目标：在灶灵 Pro 上，用户说「小灵」即可唤醒 MiniCPM-o 双向实时语音模型（Omni），
> 并把当前厨房上下文（页面 / 菜品 / 步骤进度 / 食材池 / 计时 / 独立提醒 / 家庭口味）
> 一并交给模型；「小灵，<问题>」首问直接随会话送入，不用再重复第二遍。

## 行为口径

| 输入 | 行为 |
|---|---|
| `小灵`（裸唤醒） | 直接打开 Omni 实时会话（不伪造首问）；system prompt 要求模型先用一句短回应确认（「我在，你说」）并保持聆听，不重复唤醒词、不长篇自我介绍。 |
| `小灵，排骨焯水用什么水` | 直接打开 Omni；`initial_question="排骨焯水用什么水"`，同时带当前上下文；首问由既有 TTS/首轮音频注入链路送进实时模型。 |
| `小玲 / 晓灵 / 晓玲 / 小铃 / 晓铃 / 小伶` | ASR 常见同音变体按「小灵」唤醒处理（`小灵通` 明确排除，避免环境词误唤醒）。 |
| `灶灵，下一步` / `灶灵` | 保持原有本地确定性链路（本地口令 / 菜谱真值 / L1.5 常识 / 开放问题再升级 Omni），不把「灶灵，下一步」误送进生成式模型。 |
| 无唤醒环境声 | 仍严格沉默；不会自动拉起 Omni。 |
| 手动点「语音」后说 `小灵，...` | 同样进入 Omni 唤醒会话（`trigger=wake`）。 |

事件与可观测字段：
- `voice_wake`：`wake="小灵"`, `source`, `has_followup`
- `voice_ai_request`：`trigger="wake"`, `wake="小灵"`, `has_followup`, `ok`
- `omni_start`：`trigger="voice_wake"`, `has_initial_question`
- UI 状态：`小灵已唤醒：我在听，直接说问题；点结束退出` / `小灵已唤醒：正在回答你的问题，不用重复；点结束退出`

## 实现落点

1. `kitchen/voice_attention.py`
   - 新增 `_OMNI_WAKE_NAMES` 与 `strip_omni_wake_word()` / `is_omni_wake_word()`，只识别「小灵」类实时语音唤醒词；
   - 通用 `strip_wake_word()` 也纳入「小灵」，保证 `cooking.parse_command` 等本地解析不会残留唤醒词。
2. `kitchen/board_ui.py`
   - `_handle_omni_wake()`：烹饪页常驻语音、巡检页常驻语音、手动语音按钮统一入口；直接调用 `_start_omni_session("voice_wake", rest)`；
   - `_start_omni_session()`：新增 `voice_wake` reason，设置 `ctx["trigger"]="wake"`、`ctx["wake_word"]="小灵"`、`initial_question`（非空后续话语）与对应 UI 文案；
   - `_omni_context()`：补充 `step_total` 与 `preferences`（`tags` / `ingredients`）；原有 `page/dish/step/ingredients/steps/mins/step_index/timer/reminder` 保持。
3. `kitchen/omni_realtime.py::build_system_prompt()`
   - system prompt 增加步骤进度（第 N 步 / 共 M 步）、独立提醒、家庭口味（偏好 / 避开）；
   - 唤醒触发时增加指令：有首问直接回答并告知「不要要求用户重复」；裸唤醒先用一句短回应确认并保持聆听。
4. `tests/test_xiaoling_omni_wake.py`
   - 覆盖唤醒词表与误唤醒护栏、烹饪页带首问/上下文、裸唤醒、巡检页上下文、手动语音入口、prompt 上下文。

## 在线 SOTA 实践映射

- **唤醒/注意力门控与实时会话分层**：常驻监听只负责低成本唤醒判定；显式唤醒才建立/进入实时模型会话，避免环境声持续触发大模型。与全双工系统把唤醒/VAD/语义端点/打断分层的实践一致（FireRedChat: https://arxiv.org/html/2509.06502 ；实时语音 Agent 系统设计: https://roundz.ai/blog/system-design-realtime-voice-ai-agent ；WebRTC 语音打断状态机: https://webrtc.ventures/2026/09/voice-ai-interruption-handling-state-machines-vs-streaming/）。
- **会话创建即带上可信指令与上下文**：把系统提示/上下文作为会话初始化输入，首问尽量作为初始输入或上下文随会话送入，不要让用户重复；这与 OpenAI 实时会话 standby/wake_policy + instructions/initial input（http://www.shturl.cc/2c3e7437a4a5555961ad6cf0d9dcc68b ）、Azure Realtime 会话配置（https://learn.microsoft.com/bs-latn-ba/Azure/foundry/openai/how-to/realtime-audio ）、AssemblyAI context carryover（https://www.assemblyai.com/docs/streaming/universal-3-pro/context-carryover）、Gemini Live 最佳实践（https://docs.cloud.google.cn/gemini-enterprise-agent-platform/models/live-api/best-practices?hl=es）一致。
- **中文口语唤醒的 ASR 同音容错**：唤醒词在 ASR 文本层做同音变体与普通词排除（`小灵通`），在真实板端仍需用厨房噪声录音评估误唤醒率；本轮未声称已测真机声学误唤醒率。

## Dev mode 验证（2026-12-24）

环境：`KITCHEN_ENV=dev`，Mac 本机 mimic；`KITCHEN_DEV_MIMIC=full` 审计见 `./misc_service/dev.sh mimic check --services`（VLM PASS，Omni PASS；当时 voice 服务未运行，不影响本次本地 Omni 验证）。

1. 单元/集成回归：
   ```bash
   /opt/homebrew/opt/python@3.12/bin/python3.12 -m pytest tests/test_xiaoling_omni_wake.py -q
   # 6 passed
   /opt/homebrew/opt/python@3.12/bin/python3.12 -m pytest \
     tests/test_xiaoling_omni_wake.py tests/test_recipe_voice_sota_p0_p1.py \
     tests/test_ui_voice_omni_angles.py tests/test_omni_realtime.py \
     tests/test_omni_initial_question_round11.py tests/test_voice_flow.py \
     tests/test_board_ui.py tests/test_board_cpu_loop_fixes.py \
     tests/test_context_router_and_kb.py tests/test_cook_natural_voice_round10.py \
     tests/test_brand.py -q
   # 165 passed
   ```
2. 真实 dev 本机 Omni（`ws://127.0.0.1:19080/backend`，MiniCPM-o 4.5 GGUF）：
   - 使用 `OmniMode` + `local_omni.make_dev_frame_fn()`（夹具帧）+ `FileOmniAudio`（`say -v Tingting -r 170` 合成「小灵，排骨焯水用什么水？」16k mono WAV）；
   - 传入 `trigger="wake"`, `wake_word="小灵"`, `initial_question="排骨焯水用什么水"` 及冬瓜排骨汤第 1 步上下文；
   - 实测：建连 `ready` 4.5s；首段文本约 7.3s：**「清水就行，加点姜片去腥。」**；无 error，事件链 `status → ready → text → stopped`。
   - 该验证仅在 Mac dev local Omni 上；qa/prod 板端/MAP 真机复测未包含在本轮。
