# 可随时打断（Barge-in）可行性与竞赛价值审计（第 13 轮，2026-12-23）

## 结论

**能做，值得做，但不是“打开一个开关”；最值得做的是接入 MAP 已提供的 `force_listen` 中断帧 +
本地近端语音检测/立即停播，而不是换模型或换后端。**

- **协议层：已实测可行。** MAP `MiniCPM-o-4.5-Realtime` 接受 `input.append.input.force_listen=true`
  （官方 `@openbmb/realtime-sdk` 0.2.0 的 `session.interrupt()` 就是把它加到下一帧）。实测可在回答中途
  截断当前输出并进入聆听，再回答新问题。
- **产品层：当前 App 尚未接入。** `kitchen/omni_realtime.py` 目前不发送 `force_listen`，没有近端语音检测、
  立即清空播放队列，也没有打断后的 UI 反馈；所以当前版本仍不能宣称“可随时打断”。
- **声学层：是主要工作量与风险点。** 真板 AEC 仅抑制 2–5dB，`mic_duck=0.2` 还会把用户人声压小；
  播放期间有 300–575ms 采集断裂。协议通了不代表厨房外放环境能稳定触发，需专门做 VAD/回放控制与真机测试。
- **不建议**为了打断切到 `MiniCPM-o-5.5` 或 o5 v5 协议：当前 4.5 已支持 `force_listen`；SDK 对 `o5V5`
  明确抛 `interrupt_unsupported`，换协议还要重建语音/工具链路，投入产出不划算。

## 1. 竞赛可用模型/协议审计

MAP `GET /v1/models`（2026-12-23 本机实测）返回 10 个模型：
`MiniCPM-o-5.5`、`MiniCPM-o-4.5-Realtime`、`MiniCPM5-15B-A2.5B`、`MiniCPM5-2B`、`MiniCPM5-1B`、
`MiniCPM-V-4.7-1B`、`MiniCPM-V-4.7-35B-A3B`、`MiniCPM-OCR-1.0`、`MiniCPM-OCR-Jev`、`VoxCPM2`。

- 当前项目 qa 默认：`MiniCPM-o-4.5-Realtime`，WebSocket `?mode=video` 协议
  `session.init` / `input.append` / `response.output.delta` / `session.close`。
- 官方 `@openbmb/realtime-sdk@0.2.0`（本地包 `/tmp/zaoling_audit/package`）：
  - `session.interrupt()` 明确注释「请求模型停止当前输出；MiniCPM 通过下一帧 `force_listen` 实现」；
  - `buildInputAppend()` 在 `options.forceListen` 时写入 `input.force_listen: true`；
  - README 写明 `interrupt()` 立即 emit `interrupted`，并把协议的 `force_listen` 标志加到下一输入帧；
  - `o5V5` 模式下 `interrupt()` 抛 `interrupt_unsupported`（o5 v5 不支持 force_listen 打断）；
  - o5 普通 duplex 仍可用 `interrupt()`。
- 结论：**竞赛可用范围内，现用 `MiniCPM-o-4.5-Realtime` 已具备中断原语，无需申请新模型或改后端。**

## 2. 本机协议实测：`force_listen` 确实能打断

脚本：`/tmp/zaoling_audit/map_fl_interrupt_probe.py`（真实 MAP，无板端硬件）。

场景：Q1「西红柿炒鸡蛋怎么做？」流式回答中（首段音频到达 `puts=1`，1.93s），
1.99s 发送一帧 `input.append` + `force_listen: true`（静音帧），
2.34s/3.35s/4.35s 再依次发送 Q2「盐什么时候放？」的 16k PCM 单元（MAP TTS 合成，3 个 1s unit）。

实测事件：

- Q1 正常完整文本应为「先炒鸡蛋，再炒西红柿，合炒调味。」；发送 FL 帧后只输出到
  **「先炒鸡蛋，再炒西红柿，合」**，随后 3.27s 收到 `listen`（`response_id=resp_04c32bb7e2f5` 结束）；
- 3.87s 出现新 `response_id=resp_2642cc381204`，4.50s 返回 Q2 文本 **「盐和糖。」**并 `listen`；
- 全程 52 段音频分片，无 error；Q1 输出被真实截断，Q2 作为新一轮被回答。

关键细节（前一次探针验证）：

- 若把 Q2 语音直接塞进带 `force_listen` 的第一帧，**该帧会被服务端当作控制/聆听帧跳过解码**，
  第一秒语音丢失（模型答成「赶紧离开灶台…」等无关内容）；
- 正确做法：**单独发一个 `force_listen` 控制帧**（静音或任意占位），然后从用户话头开始发送完整语音单元；
  若不想丢话头，需要在本地环形缓冲 0.3–1s，并在 FL 后重放缓冲的用户话头（或先缓存到 VAD 确认再发）。

## 3. 线上 SOTA 做法对照

| 平台/实践 | 打断机制 | 对客户端的要求 | 对本案的启示 |
|---|---|---|---|
| OpenAI Realtime API（官方 + 2026 实践） | 默认 VAD 检测用户语音即自动 `interrupt_response`；WebSocket 客户端发 `response.cancel`；服务端回 `response.done(status=cancelled)` | 停止本地播放并丢弃队列；按**实际已播放毫秒数**发 `conversation.item.truncate`，移除未播文本；用 semantic VAD 区分噪声/咳嗽 | 「停播 + 取消生成 + 截断历史」三件事；只停播不截断会让模型以为它说过没播出的内容 |
| Gemini Live API | `activityHandling=INTERRUPT`（默认）时检测到用户活动立即取消生成，并发送 `interrupted` 信号；只保留已发送给客户端的历史 | 收到 interrupted 立即清空本地排队音频；可用自动 VAD 或自定义 `activity_start/activity_end`；prefix 20–50ms、silence 500–800ms | 打断后要**清空播放队列**；VAD 参数与自定义开始/结束语义是标准配置 |
| LiveKit Agents | 默认支持 `interruption`；推荐 `mode="adaptive"` 用模型区分真打断与 backchannel；`min_duration≈0.5s`、`min_words`、`false_interruption_timeout≈2s`、`resume_false_interruption` | 回声/噪声要先清理；假打断可恢复播报；要埋点测试误打断率 | 真正难点是**假触发**（「嗯/好/ok」、咳嗽、回声）；需要最短语音时长/自适应过滤与恢复策略 |
| Pipecat | 用户一开口广播 `InterruptionFrame`；LLM 流取消、TTS 清缓冲、transport 清未播音频 | 支持 `MinWordsUserTurnStartStrategy` / Krisp VIVA 打断预测；可设不可打断策略 | 停播要覆盖输出传输层队列，不只是停 TTS |
| AssemblyAI Realtime Agent | `SpeechStarted` 仅在有转写可能后触发，噪声不触发；需过滤 backchannel | 收到后停 TTS、回聆听、等用户说完；调 `vad_threshold`/`interruption_delay` | 用「类语音/转写信号」门控可降低噪声误触发 |
| OpenBMB MiniCPM-o 4.5 论文/模型 | 原生全双工（Omni-Flow，边听边生成）；MAP WebSocket 服务端实际为 1s unit 循环 prefill/generate | SDK 提供 `interrupt()` = 下一帧 `force_listen`；官方示例无本地 AEC 处理 | 模型能力≠云端协议全双工；当前 MAP 端点要靠 `force_listen` 实现“显式停播/转聆听”，是可行且合规的路径 |

参考链接：

- OpenAI Realtime conversations：<http://www.shturl.cc/fed2713c02f80493593e008849e9297b>
- OpenAI Realtime 打断/截断实践：<https://aivax.net/blog/openai-realtime-api-interruptions-conversation-item-truncate/>
- Gemini Live API 指南：<https://ai.google.dev/gemini-api/docs/live-guide?hl=zh-cn>
- Gemini Live 配置/中断行为：<https://firebase.google.cn/docs/ai-logic/live-api/configuration>
- LiveKit turn detection & interruptions：<https://livekit.com/blog/turn-detection-and-interruption-handling>
- Pipecat Interruptions：<https://docs.pipecat.ai/pipecat/fundamentals/interruptions>
- AssemblyAI voice agents best practices：<https://www.assemblyai.com/docs/voice-agents/best-practices>
- OpenBMB Realtime SDK：<https://www.npmjs.com/package/@openbmb/realtime-sdk>
- MiniCPM-o 4.5 论文：<https://arxiv.org/pdf/2604.27393>

## 4. 当前 App 离“可随时打断”差什么

1. **协议接入**：`RealtimeSession.send_input()` 增加 `force_listen` 参数/`interrupt()`；`RealtimeEngine`
   在打断时先发一帧 FL 控制帧（静音），再发送缓冲的用户语音单元；不要把用户话头只放在 FL 帧里。
2. **立即停播**：`PacedSpeaker` 需要能清空播放队列并终止当前 `aplay` 缓冲尾音（目标本地停播 <300ms），
   并清空 `_text_buf`/UI 旧回答，显示「已打断，请说」状态。
3. **近端语音检测**：MAP 服务端没有实时 `speech_started` 事件，必须本地做：
   - 在 `AudioIO` 里取 **AEC 之后、duck 之前**的麦克风信号做 VAD/能量+频谱检测（当前 `_duck=0.2`
     会把用户人声一起压 5 倍，直接用现成 unit 不可靠）；
   - VAD 触发后缓冲 0.3–0.6s 语音前缀，FL 后重放；最短语音时长约 300–500ms，过滤咳嗽/单字 backchannel；
   - 当前板端 AEC 抑制仅 2–5dB、回放期采集断裂 300–575ms，需先解决/规避（至少设较高的近端能量阈值、
     在 AEC 未锁定/恢复窗口不触发，或在深压窗口不打断）。
4. **错误与恢复**：假打断（咳一声、电视声）会截断回答；需要 `false_interruption_timeout` 类策略或
   UI 提供「继续刚才的」；MAP 没有 `conversation.item.truncate`，但 FL 截断后服务端上下文是否保留未播完文本
   需要用真实会话验证（至少 UI 清除未播文本并记录 `interrupted` 事件）。
5. **测试**：pytest 模拟 WS 断言 FL 帧顺序/不丢话头/UI 状态；板端真声学测「回答中插话 → 停播 → 新问题被回答」
   与「咳嗽/噪声不误触发」两组指标。

## 5. 值不值得做（竞赛视角）

- **值得做，优先级中高。** S2 初审看「硬件参与且模型贡献明确、场景具体且任务结果可验证、过程可查且材料可复现」，
  终评看模型相关性、案例成熟度、传播价值、创新性；自然插话打断是「看、听、说、读 + 行动」双向对话最直观的
  演示镜头，也能直接回应 S2 审计里「全双工可打断」与实测冲突的扣分点。
- **但不能赌演示。** 当前板端声学回声/duck/采集断裂会带来假打断或漏打断；建议分两步：
  - **P0（约 0.5–1 天）**：协议/引擎接入 `force_listen` + 停播清队列 + 文本/UI 重置 + 模拟测试（含「FL 帧
    不携带用户话头」和「Q1 截断、Q2 回答」）；先用数字注入跑通全链路，保证代码层确实可打断。
  - **P1（约 1–2 天，风险中高）**：板端近端 VAD（pre-duck）+ 语音前缀缓冲 + 假触发过滤，做真板声学
    实测并回填 `EVAL.md`；通过后再把 UI 文案改回「可随时打断」并写进 PITCH/演示脚本。
- **不建议**换 `MiniCPM-o-5.5` / o5V5 或更换云端供应商；协议层已经可用，收益在本地交互与声学工程，不在换模型。

## 6. 复现资产

- `/tmp/zaoling_audit/map_fl_interrupt_probe.py`：FL 帧打断 Q1 + 重放 Q2 实测（Q1 截断、Q2「盐和糖。」）
- `/tmp/zaoling_audit/map_force_listen_probe.py`：把 FL 加在 Q2 第一帧上的反例（第一秒被跳过）
- `/tmp/zaoling_audit/map_barge_probe.py`：普通输入（无 FL）无法打断的对照
- `/tmp/zaoling_audit/package/dist/session.js`、`protocol.js`：SDK `interrupt()`/`force_listen` 实现依据
## 7. 实现进展（Round 14，2026-12-23）

### 7.1 已落地并通过数字验证

- `RealtimeSession.send_input(..., force_listen=True)` 已接入独立静音 FL 控制帧；
- `RealtimeEngine` 打断路径：清空播放队列 → 重建扬声器 → FL → **等待服务端 `listen`（超时 0.45s）** →
  以约 `0.95s/1s单元` 的实时节奏重放 `BargeAudioBuffer` 前缀，修复了「FL 后瞬间灌完重放音频，MAP 只续答旧问题」的问题；
- Mac 真 MAP + 数字麦克风端到端已通过：回答播放中注入「盐什么时候放？」→ `interrupted` →
  FL/listen → 前缀重放 → 新回答「……都可以，视个人口味加。」（由 `tests/test_omni_barge.py` 数字单测与
  `/tmp/zaoling_audit/mac_barge_digital.py` 双确认）；
- `BargeVad` 改为按 PCM 块时长累计语音、`BargeAudioBuffer` 保留 onset 前 0.12s 前缀；
- 板端启用 `barge_require_aec=True`：AEC 未锁定/未收敛时只缓冲不触发，避免开头几秒原始回声造成假打断；
- 数字回归：`tests/test_omni_barge.py + tests/test_omni_realtime.py` 29 passed。

### 7.2 尚未通过：真板声学 P1

- 板端回放期存在 300–730ms 采集断裂/欠载，且 AEC 约播放 4s 后才锁定、锁定后抑制仅 2–4dB；
- 原始近端能量仍会被 TTS 回声顶到 0.2–0.9 RMS：放宽 gap 容忍会假打断，收紧 gap 又因采集碎片无法累计 0.3s 人声；
- 因此 **`PITCH.md`/`EVAL.md`/`DEMO-SCRIPT.md` 仍保持「可连续追问」口径，`board_ui.py` 不改「可随时打断」**；
- 下一步优先级：① 降低/规避板端回放期录音欠载（硬件/驱动/播放缓冲）；② 用 AEC 锁定后的残留回声分布重调阈值；
  ③ 通过「板端真声学回答中插话 + 噪声/回声不误触发」两组实测后再更新对外口径。
