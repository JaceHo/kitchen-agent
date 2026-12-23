# 语音边界专项验证（MAP 文本增量 / 真板声学回声 / 连续多轮 / 打断，第 12 轮，2026-12-23）

## 结论

1. **MAP 文本增量**：逐块 `response.output.delta kind=text` 确实不带 `text/delta/transcript` 字段，
   但长回答**末尾会补发一次全文快照** `{"type":"response.output.delta","kind":"text","response_id":"...","text":"..."}`。
   没有流式转写；UI 文字是 best-effort 末次快照，**实时回答仍以语音为准**。
   状态栏/首问链路无需改代码；第 11 轮「MAP 不显示文字」的表述需要修正为「无流式文字，只有末尾全文快照」。
2. **QA 板端真声学**：已用真实 `AudioIO` + 真实 `RealtimeEngine` + MAP + Mac 扬声器合成语音完成实测。
   - **顺序多轮通过**：Q1 回答结束后再问 Q3，板端答出对应内容；
   - **生成中插话打断未通过**：Q1 回答播放中插入 Q2，无文字/新音频响应；同样条件下做**协议层数字注入**
     （直接把 Q2 的 16k PCM 注入 microphone unit，排除声学因素）也未能打断 Q1 输出。
     Round12 脚本只发送普通 `input.append`，没有发送 `force_listen`；同日 Round13 复核发现 MAP 支持 `input.append.force_listen=true`（官方 SDK `session.interrupt()`），实测可截断当前回答并进入聆听（见 `docs/CRO-AUDIT-2026-12-23-BARGE-IN-FEASIBILITY-ROUND13.md`）。当前 App 尚未接入本地打断检测与 FL 帧，所以产品态仍不可打断。
   - **AEC 能力有限**：板端 `subband` AEC 单独仅约 2–3dB 抑制，回声主要靠 `mic_duck=0.2` 压到约 0.04 RMS；
     播放期间反复出现 300–575ms 采集断裂并深压 0.5s。
3. **dev 真声学**：Mac 本机 `test_current_hardware_angles.py::test_c3_...` 实测 **1 passed（24.19s）**：
   扬声器播报含「下一步」时监听 pause、不自触发；随后真人「下一步」只生效一次。
4. **对外口径修正**：已把 UI 提示「可随时打断」改为「可连续追问」；`PITCH.md`/`EVAL.md`/`DEMO-SCRIPT.md`
   明确写「顺序多轮已真板实测，生成中打断未通过（MAP 无 cancel）」。真实厨房噪声与真人自然语音仍未测。

## 1. MAP 文本事件复核

原始 WebSocket 抓包（`/tmp/zaoling_audit/map_full_probe*.py`、`/tmp/zaoling_audit/map_multiturn_probe.py`）：

| 场景 | 原始事件观察 |
|---|---|
| 短回答「为什么先炒鸡蛋」（20 段音频 ≈2s） | `queue_done`×1、`created`×1、`listen`×4、`text`×2、`audio`×2；无 `response.done`；2 个 text delta 均无 `text/delta/transcript` 字段，且本次未收到末尾全文快照 |
| 多轮回答「西红柿炒鸡蛋怎么做？」+「盐什么时候放？」 | 逐块 text delta 仅含 `chunk_index/chunk_usage/metrics/...`，无文本；每轮末尾收到 `{'kind':'text','response_id':...,'text':'先炒鸡蛋，再炒西红柿，合炒调味。'}` 全文快照，随后是 `listen` |
| 板端真声学 Q1/Q3 | 板端 `on_event` 收到两次完整中文 `text`（均为末尾全文快照）；音频输出与首问/多轮均为 1s×N 分片 |

结论：**增量 delta 无文本；末尾全文快照存在但可能不出现（短回答样本未出现）；不能用它做实时字幕，只能作为最终文字回填。语音输出仍是实时主通道。**

## 2. QA 板端真声学测量

环境：`maixcam2-943c`（`root@10.8.161.1`）USB 直连 Mac mini；Mac 输出 `Mac mini Speakers`；
测试时临时将 Mac 输出音量 38→72，测完已恢复为 38；为独占音频硬件停 `launcher.service` 与
`kitchen_agent`，测完已重启恢复（`launcher.service` active、`zaoling-console.service` active、
App pid 35469、dashboard HTTP 200）。

### 2.1 麦克风拾取与回声对比

- 基线安静 RMS≈0.004。
- 板端麦克风拾取 Mac 扬声器（音量 38，`say` 播「下一步，把鸡蛋倒进锅里」）：
  播放期 unit RMS 0.00985 / 0.01181，peak 0.0505 / 0.0606，播放后回落≈0.004；
  声学耦合成立，但用户语音电平偏低。
- 板端 `AudioIO` 播放 MAP TTS（5.44s）实测：

| 配置 | 播放期 RMS 中位 / max | 播放后中位 | AEC stats |
|---|---|---|---|
| `aec=off, mic_duck=1.0` | 0.50106 / 0.63051 | 0.58712（含尾音） | — |
| `aec=subband, mic_duck=0.2`（qa 配置） | 0.03952 / 0.05849 | 0.02759 | locked=1, adapted=1, delay_ms=932.56, suppress_db=2.16, far_s=8.02, far_frames=153 |
| `aec=subband, mic_duck=1.0` | 0.38295 / 0.58979 | 0.30476 | locked=1, adapted=1, delay_ms=481.12, suppress_db=3.23, far_s=8.02, far_frames=141 |

播放期间多次日志：`采集断裂 314–575ms，已补时钟+深压 0.5s`（10s 内最多 8 次，合计 3.21s）。
说明：subband AEC 单独抑制只有约 2–3dB；`mic_duck=0.2` 的 0.2 衰减是主要回声抑制手段；
采集断裂后的 0.5s 深压会进一步压低近端人声，影响插话识别。

### 2.2 真实端到端对话（Mac 扬声器 TTS 三问）

脚本：`/tmp/zaoling_audit/board_qa_e2e.py` + `/tmp/zaoling_audit/mac_controller.py`
（真实 `RealtimeEngine` + 真实 `AudioIO` + MAP；`build_system_prompt` 菜品「西红柿炒鸡蛋」，3 步）。

时间线（板端本地时钟，秒）：

- ready 1.23s；Q1「西红柿炒鸡蛋怎么做？」经 Mac 扬声器播放；
- 7.41s 起首段回答音频到达，共 44 段（≈4.4s）；10.44s 收到文字快照「先炒鸡蛋，再炒西红柿，合炒调味。」；
- 回答播放期间插入 Q2「盐什么时候放？」（Mac 扬声器）→ **无新文字、无新音频分片**（`puts` 停在 44）；
- Q3「要炒多久？」在安静后问 → 27.13s 收到文字快照「嗯，大概五六分钟就可以了。」，
  新增 33 段音频（≈3.3s，`puts` 44→77）；
- 全程 `listen` 22 次、`text` 2 次、`ready`/`status`/`stopped` 各 1 次、`error` 0 次；
  AEC locked=1/adapted=1/delay=776ms/suppress_db=4.91/far_s=31.18/far_frames=273；
  播放窗口 mic RMS 中位 0.01974（max 0.06887），安静窗口 0.00459（max 0.04683）。

**结论：顺序多轮通过；回答生成/播放中的 Q2 被打断失败。**

### 2.3 协议层数字插话（排除声学）

脚本：`/tmp/zaoling_audit/map_barge_probe.py`（Mac 本机，真实 MAP，无板端硬件）：

- Q1 作为 `initial_question` 送入（3 静音热身 + 3 首问单元），回答输出 82 段音频（≈8.2s）；
- 在 Q1 首段回答音频到达后（`puts=3`）把 Q2「盐什么时候放？」的 16k PCM16 音频转成 3 个 1s unit
  直接注入麦克风输入（时间 2.32/3.32/4.32s）；
- Q1 继续输出到 10.4s 结束，随后 14s 内 Q2 **没有任何文字或音频响应**；
- 官方 `cam2_app.py` / `realtime.py` 只发送 `input.append` 与 `session.close`，不存在 cancel/stop 指令。

**结论（Round12 口径）：普通输入不会打断当前生成；真声学插话失败不是纯粹 AEC/音量问题。Round13 复核补充：`force_listen` 是协议提供的中断帧，可截断输出（见 Round13 报告）；当前 App 未接入。**

补充：`/tmp/zaoling_audit/map_multiturn_probe.py` 在 Q1 安静 3s 后再注入 Q2 数字音频，
服务端会启动一轮新输出（98 段音频）并补发末尾全文快照，但本轮模型仍复述了 Q1 的步骤文本
（未针对「盐什么时候放？」给出差异化回答）；这是另一个模型轮次上下文问题，不改变「生成中打断失败」的结论。

## 3. dev 真声学验证

命令：

```bash
cd /Users/jace/code/zaoling
KITCHEN_DEV_MIMIC=0 KITCHEN_ENV=dev KITCHEN_TEST_HARDWARE=1 \
  /opt/homebrew/opt/python@3.12/bin/python3.12 -m pytest \
  tests/test_current_hardware_angles.py::test_c3_speaker_tts_command_echo_is_paused_then_real_next_advances_once -q
```

结果：**1 passed in 24.19s**。验证内容：Mac 扬声器播报含「下一步」时监听 pause，不自触发；
随后真人「下一步」只生效一次。Mac 无硬件 AEC 仍是平台边界（历史实测自拾 RMS 171/368）。

## 4. 本轮文案/文档修正

- `kitchen/board_ui.py`：问 AI 提示「直接说话，可随时打断」→「直接说话，可连续追问」。
- `kitchen/cooking.py`：README 注释「全双工可打断」→「顺序多轮追问已真板实测，生成中打断未支持」。
- `docs/PITCH.md`：技能二语音描述改为顺序多轮已实测、生成中打断未通过（MAP 无 cancel）。
- `docs/DEMO-SCRIPT.md`：演示第 6 步改为「连续追问（回答结束后再问；生成中打断未支持）」。
- `docs/EVAL.md`：更新 qa 行、插入 §4.2 真板声学专项验证、更新未验证清单。
- 新增本文件 `docs/CRO-AUDIT-2026-12-23-VOICE-ACOUSTIC-ROUND12.md`。

## 5. 后续建议（未在本轮改代码）

1. 若产品必须展示「随时打断」：MAP 已提供 `input.append.force_listen`（SDK `interrupt()`），无需后端新能力；
   客户端需接入近端 VAD、立即停播/清空播放队列、发送 FL 帧、缓冲重放用户话头，并补真板声学验证
   （设计/实测见 Round13 报告）。当前版本仍未接入，不能对外宣称可打断。
2. 板端音频：播放期采集断裂（300–575ms）+ 深压 0.5s 会削弱近端语音，需要单独排查 ALSA/aplay 与录音
   并发调度；AEC 抑制偏低（2–5dB），如需提高打断率需改善 AEC 或降低播放回声耦合。
3. 真实厨房噪声、真人自然语速/音量、抽油烟机/水声等仍需专项实测；本轮仅 Mac 合成语音。

## 6. 复现资产

- `/tmp/zaoling_audit/map_full_probe.py`、`/tmp/zaoling_audit/map_full_probe_q1.py`
- `/tmp/zaoling_audit/map_multiturn_probe.py`、`/tmp/zaoling_audit/map_barge_probe.py`
- `/tmp/zaoling_audit/board_qa_e2e.py`、`/tmp/zaoling_audit/mac_controller.py`
- `/tmp/zaoling_audit/board_aec_probe.py`、`/tmp/zaoling_audit/board_mic_probe.py`
- 板端临时文件 `/tmp/aec_probe.wav`（不影响运行）
- 恢复状态：QA 板端 `launcher.service` + `zaoling-console.service` active、`kitchen_agent` pid 35469、
  dashboard `http://10.8.161.1:8770/` HTTP 200；Mac 输出音量已恢复 38。