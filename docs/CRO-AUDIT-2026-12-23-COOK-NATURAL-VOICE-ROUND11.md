# 烹饪模式生成式首问免重复（本地/线上 SOTA 审计与落地，第 11 轮，2026-12-23）

## 结论

**能做到，而且 dev 与 qa（MAP）两条真实链路都已验证：自动升级 Omni 时，首问不再需要用户重复。**

第 10 轮留下的边界是：MAP / 本地 MiniCPM-o 实时协议音频优先，`initial_question`
只进 system prompt，不会作为一条 user turn 被回答。第 11 轮按 SOTA 做法做了
**协议兼容的音频首轮注入**：

1. 首问文本先 TTS 合成，再转成实时协议要求的 **16k 单声道 float32 PCM**；
2. 按协议 1s 一个 `input.append` 音频单元（补尾部静音）送入会话；
3. 处理两个真实联调才暴露的服务端机制：
   - 本地 `llama-omni-server` 默认 `force_listen_count=3`，前 3 个 unit 会被强制
     吞成 listen；本地在 `session.init.config.force_listen_count=0` 关闭（已用
     server 日志确认不再出现 `force_listen`）；
   - MAP 云端忽略该 config 字段，实测仍会吞前 3 个 unit；MAP 注入前先发
     3 个静音热身体验单元消耗完强制 listen，再发首问（实测回答音频到达）；
4. 首问失败（TTS 超时/空音频/无帧/发送失败）诚实降级为
   「首问没自动送达，请直接开口再问」并继续监听，不假装成功、不卡死退出。

## 本地/线上 SOTA 审计

### 1) 当前协议（OpenBMB Realtime SDK 0.2.0）

- 读取官方包 `@openbmb/realtime-sdk@0.2.0`：会话 API 只有
  `sendAudio` / `sendAudioVideo` / `sendInput`，`input.append` 仅支持
  `audio`、`video_frames`、`force_listen`，**没有文本 user turn 接口**；
  `session.init` 支持 `system_prompt` / `config` / `voice` 等。
- 读取本机 `~/code/ai/llama.cpp-omni/tools/server/ws_handler.cpp`：
  - `full_duplex` 模式明确不能携带 turn_based 的 `messages`（带文本首轮的
    turn_based 分支会破坏当前双工会话与音视频流式管线）；
  - `session.init.config.force_listen_count` 可配置；本机实测默认前 3 个 input
    被 `Duplex decode: force_listen 1/3…3/3` 消费并强制 emit `__IS_LISTEN__`；
  - 结论：想跨 local/MAP 一套代码、不换后端，TTS→PCM 音频注入是当前协议的
    SOTA 兼容解，而不是往协议里硬塞不存在的文本 turn。

### 2) 线上通用实时 API 的对照

- OpenAI Realtime 提供 `conversation.item.create` + `input_text` 文本消息，
  再 `response.create` 要求回答；Gemini Live 也提供 `send_client_content` /
  `send_realtime_input(text=...)` 文本输入。它们可以原生文本首轮，但都不兼容
  当前 OpenBMB MAP / 本地 llama-omni 的 `/backend` 协议；换后端会带来板端部署、
  语音音色、视觉链路与离线降级的整体重建，不适合本轮目标。
- 因此本轮采用「保持 OpenBMB 协议不变，首问先 TTS 成首轮音频」的折中；
  代价是多一次 TTS + 音频 prefill 延迟，换来用户零重复、本地/云端同形实现。

## 本轮改动

- `kitchen/omni_realtime.py`
  - 新常量 `INITIAL_AUDIO_MAX_SEC=20.0`、`INITIAL_TRAILING_SILENCE_SEC=1.0`、
    `MAP_FORCE_LISTEN_WARMUP_UNITS=3`；
  - `OmniConfig` 新增 `initial_audio: bool = True`、`initial_tts_timeout_s: float = 45.0`，
    支持 `KITCHEN_OMNI_INITIAL_AUDIO` 与 `KITCHEN_OMNI_INITIAL_TTS_TIMEOUT` 覆盖；
  - `wav_to_float16k()`：手动解析 RIFF chunk，兼容 VoxCPM2 的 48k PCM16 与
    MAP 流式 WAV 的 `0xFFFFFFFF` 占位 size（板端 Python 3.13 `wave.open` 会
    OOM，本轮真机部署时实测抓到并修复），支持 8/16/24/32bit PCM 与 float32；
  - `initial_audio_units()`：1s/单元切分、末单元补零、尾部追加 1s 静音，
    防止模型把末尾当没说完；
  - `synthesize_initial_audio()`：local 走 `local_voice.synthesize_speech_local`，
    MAP 走 `board.synthesize_speech`；dev 下 MAP 失败可回退本机 TTS，qa/prod
    不回退、直接诚实失败；
  - `RealtimeSession` 新增 `initial_turn`：仅 local 的 `session.init` 下发
    `config.force_listen_count=0`，MAP 保持官方 SDK 同形 payload；
  - `RealtimeEngine` 新增 `initial_question` / `initial_audio_fn`：
    后台守护线程与建连并行预热 TTS；连接 ready 后先发送首问音频（MAP 先发
    3 个静音热身单元），成功后再开麦克风；任何失败发 `initial_question ok:False`
    并继续普通监听；
  - `build_system_prompt()` 开头加入 OpenBMB 双工训练口径 `"You are a helpful
    assistant.\n"`，`initial_question` 文案提示模型把首问当首轮语音直接回答，
    不要复述、不要让用户再说一遍。
- `kitchen/board_ui.py`
  - 处理 `initial_question` 事件：成功 `omni_status="正在回答你刚才的问题…"`，
    失败 `omni_status/recipe_status="首问没自动送达，请直接开口再问…"`；
  - 写审计事件 `omni_initial_question`（ok/source/chars/units/seconds/reason）；
  - `voice_auto` 无按钮自动升级时提示「正在回答你刚才的问题，不用重复」。
- `env/dev.yaml`
  - dev 的 `omni.initial_tts_timeout_s: 90`（本机 VoxCPM2 与 Omni 同机，
    冷启动可能 30–140s；qa/prod 默认仍 45s）。
- `tests/test_omni_initial_question_round11.py`
  - 18 个测试：WAV 重采样/限长/流式 `0xFFFFFFFF` 头、1s 切分+静音、local/MAP
    TTS 调度与 qa 不回退、配置/env、local force_listen=0 与 MAP 不改官方 payload、
    MAP 3 个热身静音 + 首问顺序、失败/超时快速降级、OmniMode 透传、UI 文案。

## 真实联调证据

### dev（本机 Mac mini，真实 Omni :19080 + 真实 VoxCPM2 :8095，非 mock）

- 环境：`KITCHEN_ENV=dev`，`KITCHEN_VOXCPM_DEVICE=cpu`（Omni 已占用 Metal/内存时
  MPS 冷加载曾 >120s）。
- 服务日志确认：`session.init` 后不再出现 `force_listen` 强制 listen；
- 首问 `initial_question {"ok": true, "source": "tts", "chars": 7, "units": 3, "seconds": 1.44}`；
- 本地 Omni 返回文本：`这样鸡蛋熟得快，不粘锅。`；客户端扬声器 sink 收到
  10 段 PCM（48000 bytes，1s 语音输出）并播放，验证首问无需重复。
- 冷启动边界：首次无预热冷启 VoxCPM2 曾 59s；Omni 同时加载时 CPU 冷加载慢时可
  达 140–170s；因此 dev 超时放宽到 90s，并保留超时诚实降级（不假装送达）。
  实际 App 常驻进程通常已由本地 ASR 拉起 voice 服务，TTS 为热态，不含该冷启动。

### qa / MAP（真实板端 + MAP 云端，`KITCHEN_ENV=qa` + `map.env`）

- 本机 Mac 用 qa profile 实测真实 MAP TTS 首问合成 0.56s；真实 MAP realtime：
  - 关闭前 3 个 unit 的强制 listen 被云端忽略（仍发 3 次 listen），首问 3 个
    unit 被整段吞掉 → 这也是必须做 MAP 3 个热身静音的证据；
  - 加入 3 个热身静音后：`initial_question ok units=3 warmup_units=3 seconds=1.44`，
    1.69s 内收到回答音频（20 段 PCM，48000 bytes×2 = 2s），回答音频正常到达。
- 板端同步 `kitchen/omni_realtime.py`、`kitchen/board_ui.py` 后：
  - `compileall` OK，`zaoling-console.service` 与 launcher/app 重启后 active；
  - 板端真实 MAP TTS + 流式 WAV 解析：`BOARD_MAP_TTS_OK sec 1.89 audio_sec 1.44`；
  - 板端真实 MAP realtime（假音频收集输出，不动硬件扬声器）：`BOARD_MAP_E2E sec 6.99 puts 20`，
    `initial_question ok units=3 warmup_units=3`，回答音频到达。
- 边界：MAP 云端 `response.output.delta kind=text` 目前不带 `text` 内容
  （只发 usage/metrics），因此 MAP 回答以语音为准，UI 不显示文字转写；这是云端
  既有行为，不影响首问免重复与语音回答。连续多轮全双工打断/板载真实扬声器回声
  仍需真机声学环境专项验证，本轮不夸大为已全部覆盖。

## 回归

- 第 11 轮新增：`tests/test_omni_initial_question_round11.py` → **18 passed**；
- Omni/语音交互相关既有测试（`test_omni_realtime.py`、`test_local_omni_dev.py`、
  `test_recipe_voice_sota_p0_p1.py`、`test_cook_natural_voice_round10.py`）→
  合计 **78 passed**；
- 全量回归：**1841 passed, 53 skipped**（含 WAV 流式头修复后的最终代码）。

## 参考

- OpenBMB Realtime SDK 0.2.0 本地审计：`/tmp/zaoling_audit/package/dist/session.js`、`protocol.js`；
- 本地 llama.cpp-omni 源码：`~/code/ai/llama.cpp-omni/tools/server/ws_handler.cpp`、
  `tools/omni/omni.cpp`；
- OpenAI Realtime 文本输入：
  http://www.shturl.cc/fed2713c02f80493593e008849e9297b 、
  http://www.shturl.cc/a27033abaa18f14da50acd296579e220 ；
- Gemini Live API 文本/音频输入：
  https://ai.google.dev/gemini-api/docs/live-guide?hl=zh-cn ；