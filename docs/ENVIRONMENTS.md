# 三环境体系（dev / qa / prod）· 2026-12-18 立

> 一份代码，三种跑法。切换只认 `KITCHEN_ENV`，配置只认 `env/<profile>.yaml`。
> 「模仿环境」指：没有真板时用夹具帧/console sink 在 Mac 上跑通全链路（dev）。

| profile | 跑在哪 | 相机 | 模型 | 推送 | 用途 |
|---|---|---|---|---|---|
| **dev**（默认） | Mac 本机 | 夹具帧 `tests/fixtures/` | 全部走本机替身：llama.cpp `:8081`（MiniCPM-V-4.7-1B）+ 本机 SenseVoice/VoxCPM2（`:8095`）+ 本机 MiniCPM-o `:19080`；本地人形预筛用 OpenCV HOG / 确定性 mimic；可 `DEV_MODEL_API` 切官方 MAP | 无（console） | 开发、单测、演示兜底；日志与真机隔离 |
| **qa** | 松果CAM 实机 | CPM Harness（拍完先 `close()`） | 板端本地小模型（SenseVoice ASR、YOLO11 Pose 人在场旁证）+ 官方 MAP API（MiniCPM-V 判定、MiniCPM-o 实时、VoxCPM2 告警 TTS） | 飞书机器人（默认）/Server酱/WxPusher | 板上演进：外设、busy 锁、NTP、真实证据链 |
| **prod** | 评审现场（Mac 也可直接跑） | 同 qa | 同 qa（板端本地小模型 + 官方 MAP API）；契约更严格：缺 `MAP_API_BASE`/`MAP_MODEL` 拒绝启动，阈值/状态机/话术冻结 | 冻结 | DEMO 视频/评委演示：阈值、state、隐私口径全部锁定，禁 OTA |

## Mac mini dev mimic 一键就绪

```bash
./scripts/dev_setup.sh          # 自动拉起本机 dev 服务 + verify_env.py all；退出自动释放
./scripts/dev_setup.sh --full   # 再跑全量 pytest + 用户旅程演示 + 六角度演示；退出自动释放
```

- **dev 自动启停**：测试 / 本地运行会自动拉起所需 Mac 本机模型服务，用完后只释放「本次拉起」的服务
  （已在运行的外部服务只复用、不接管）。
  - `pytest tests/`（普通 pytest，dev 默认即**全 mimic**）：自动套本机模型+虚拟设备 env；服务智能按需（`auto`）——整目录/含 `:8081` LIVE 探测的测试才在收集前预拉 `vlm`，`test_dev_mimic_full.py` 按用例名只拉对应 `voice`/`vlm`/`omni` 且用完即释放；纯单测零服务。显式退出全 mimic：`KITCHEN_DEV_MIMIC=0`；整场预拉：`KITCHEN_TEST_SERVICES="vlm voice omni"`。
  - `scripts/board_run.py`（`KITCHEN_ENV=dev`）：自动拉 `vlm` + 按需 `voice`；`omni` 在首次进入实时问答时由 `local_omni.ensure_service()` 按需拉起，退出/异常释放。
  - `scripts/dev_setup.sh`：外层 `dev.sh run` 持租约，默认 `vlm voice`（`KITCHEN_DEV_SETUP_SERVICES` 可调），脚本退出（含失败）自动释放。
  - `kitchen.local_voice` 首次语音调用：service 未起且 ASR/TTS 模型都就绪时自动拉 `voice`，进程退出释放。
  - 手动：`./misc_service/dev.sh up/down/run/test/status-all`；关闭自动启停用 `KITCHEN_DEV_AUTOSTART=0`。

- Mac mini 上能高保真模仿：状态机/时序/证据链/菜谱/交互/夹具帧/压缩红线/降级与坏响应/console sink。
- 想在 Mac 上用**官方 MAP 模型**跑 dev（云模型 mimic，不占板上时间）：

```bash
source ~/.config/zaoling/map.env      # 本机私密文件，仓库外
export DEV_MODEL_API=https://api.modelbest.cn/v1
export DEV_MODEL=MiniCPM-V-4.7-1B
KITCHEN_ENV=dev python3 scripts/verify_env.py dev
```

- Mac 本机模型服务（dev，仅 `KITCHEN_ENV=dev`）：统一入口 `./misc_service/dev.sh <vlm|voice|omni> {prepare|start|stop|restart|status|env|logs}` 与 `up/down/run/test/status-all`；旧 `./scripts/voice_dev.sh` 仍兼容转发到 `misc_service/dev.sh voice`。qa/prod 直接返回码 2。
  - `vlm`：MiniCPM-V 4.7-1B（`~/code/ai/minicpm-v-4.7/models/`，llama-server `:8081`），dev_setup 不再自己 nohup，交由 dev 生命周期自动拉起/释放。2026-12-23 从 4.6 Q4 升级，与官方 MAP `MiniCPM-V-4.7-1B` 同代；需 llama.cpp ≥ 1.2.0（旧 9180 不识别 `minicpmv4_7` projector）。
  - `voice`：模型在 `~/code/ai/sensevoice/`（SenseVoiceSmall ONNX）与 `~/code/ai/voxcpm2/`，独立 venv `~/code/ai/voice-venv/`；系统 Python 通过常驻 worker 子进程调用，避免重复加载 VoxCPM2。
  - `omni`：MiniCPM-o 4.5 GGUF 在 `~/code/ai/minicpm-o-4.5/`，llama.cpp-omni 引擎在 `~/code/ai/llama.cpp-omni/`（默认 `127.0.0.1:19080`，仅 dev 本机模型测试）；`omni prepare` / `omni start` / `omni smoke` 见 `misc_service/README.md`。dev 主链路已接 `protocol: local`（`/backend`），首次「问 AI」时按需拉起、退出释放；无真实相机/声卡时用夹具帧 + `KITCHEN_OMNI_AUDIO_WAV`/`FileOmniAudio` 确定性回放，真实 Mac 麦克风/扬声器走 `kitchen/voice_workers/omni_audio_worker.py`（`~/code/ai/voice-venv`）。回环 WS 关闭保活 ping 避免本机推理阻塞导致 `keepalive ping timeout`；本机输出文本里的裸 `<think>` 标签仅 local 协议清理。qa/prod 仍走板端/官方 MAP realtime，不受影响。
  - `local_cv`（仅 dev）：Mac 没有板端 `maix.nn`，`local_cv.make_person_probe(profile_name="dev")` 改用 `DevPersonProbe`：`auto` 用 OpenCV HOG 默认行人检测器真实本机推理（`source=local_cv_mac`，M4 Pro 实测夹具帧 ~0.56s），`person`/`empty` 为确定性 mimic（`source=local_cv_dev_mimic`）；缺失/失败时 `available=false` 诚实降级。qa/prod 仍走 `YoloPersonProbe`（板端 YOLO11 Pose，缺模型先报 `FileNotFoundError` 再 fail-open），不会误用 dev 替身。

  语音自检与用法：

```bash
python3 -m kitchen.local_voice status
python3 -m kitchen.local_voice asr path/to/audio.wav
python3 -m kitchen.local_voice tts "灶台有明火，请马上关火。" --out /tmp/a.wav --play
python3 -m kitchen.local_voice selftest
```

  声学设备指定（dev；默认不设时 `LocalVoiceInput` 用系统默认麦克风，`play_wav_mac` 用 afplay）：

```bash
export KITCHEN_VOICE_OUTPUT_DEVICE="Mac mini Speakers"       # play_wav_mac → scripts/dev_audio_loop.py 指定输出
export KITCHEN_VOICE_INPUT_DEVICE="UGREEN USB MIC-CM564"    # asr_record_pcm worker sd.rec 指定输入
~/code/ai/voice-venv/bin/python scripts/dev_audio_loop.py devices   # 列设备名/索引
python3 -m pytest tests/test_hardware_dev_angles.py -q      # 真扬声器↔USB 麦六角度（约 47s；缺硬件自动 skip）
```

  dev 的 `sinks.voice` 字段保留 `console` 兼容语义；真实本机 TTS 由 `env/dev.yaml` 的 `voice.tts: local_voxcpm2` 选择（`board.make_voice_sink()`），qa/prod 仍走 MAP VoxCPM2。`LocalVoiceInput` 用本机麦克风（`sounddevice`）或 `KITCHEN_VOICE_WAV` 注入 WAV 测试。按模式分音色见 `docs/VOICE-PROFILES-2026-12-21.md`：巡检/告警沉稳男声、烹饪亲切女声，dev/qa/prod 三套 `voice.profiles` 同用 VoxCPM2 Voice Design 文本前缀，可用 `KITCHEN_VOICE_PATROL_INSTRUCTION` / `KITCHEN_VOICE_RECIPE_INSTRUCTION` 覆盖。

### Mac 音频路由：dev / qa 分离（`scripts/audio_setup.py`）

Mac 系统默认输入/输出可能落到 ToDesk Virtual Audio / Cam.OnSoundBridge 等虚拟声卡；
`dev_setup.sh` 启动时自动加载 `~/.config/zaoling/audio.env`（600 权限，仓库外），
并校验 dev/qa 两组设备都是「真实设备且输入≠输出」；缺失/设备改名时默认自动重新探测
（`KITCHEN_AUDIO_SETUP=0` 关闭，`=require` 校验失败即退出）。

```bash
python3 scripts/audio_setup.py devices                         # 列本机设备（JSON）
python3 scripts/audio_setup.py probe --mode dev --write-env    # 播放夹具人声实测选最佳对
python3 scripts/audio_setup.py probe --mode qa  --write-env    # 写 KITCHEN_QA_* 路由
python3 scripts/audio_setup.py check --mode dev                # 校验存在 + 输入输出分离
python3 scripts/audio_setup.py check --mode qa
```

| 模式 | 输入（听/采集） | 输出（播/模拟人声） | 环境变量 |
|---|---|---|---|
| **dev** | USB 麦（实测 EMEET SmartCam C60E 4K） | Mac mini Speakers | `KITCHEN_VOICE_INPUT_DEVICE` / `KITCHEN_VOICE_OUTPUT_DEVICE`、`KITCHEN_OMNI_*`、`KITCHEN_TEST_MIC_DEVICE` / `KITCHEN_TEST_SPEAKER_DEVICE` |
| **qa**（Mac 侧夹具） | USB 麦（采集/回听） | Mac mini Speakers（向松果CAM 模拟人声） | `KITCHEN_QA_CAPTURE_DEVICE` / `KITCHEN_QA_PLAYBACK_DEVICE` |

板端 qa 的音频仍走板载 `card 0`（`plughw:0,1` + 内置麦），`env/qa.yaml` 的 `audio:` 只登记
Mac 侧夹具路由，不改变板端播放/录音设备。

**2026-12-23 真板打断验证（QA USB 音频输入路径 3 轮通过）**：
- 板端无 USB 音频 host/card，Mac 的 UGREEN USB 声卡输出实测不发声；改用 **Mac USB 麦克风**（EMEET SmartCam C60E 4K）采集人声，`scripts/qa_usb_capture.py` 归一成 16k S16 PCM 后经近端注入链路送入板端 AEC 之后、duck 之前。
- 板端固定延迟 160ms（`reset()` 后重钉），纯回声 12s 回归无假打断。
- USB 采音连续 3 轮（`usb_r1/r2/r3.pcm`）：AEC `locked=160ms/adapted=1` → VAD 触发 `rms=0.350/0.286/0.485` → `interrupted` → `WS_SEND_FL` → 重放 → 新回答均包含放盐时机。
- 结论：QA USB 输入路径 3 轮通过；统一口径为**近端输入路径支持随时打断；内置麦声学路径复测中**。路线 1 已把固定 160ms 声学延迟、低延迟 aplay、参考能量归一化 VAD、300–500ms 持续语音门控、1.5–2s 假打断恢复做进产品代码；真机内置麦声学路径仍待连续 3 轮复测与纯回声/咳嗽误触验收。
- **dev 全 mimic（`KITCHEN_DEV_MIMIC=full`）**：把全部运行时 I/O 都切到 `~/code/ai` 本机模型替身 + 虚拟设备，任何云端出口重开都会被 audit 判 FAIL。

```bash
./misc_service/dev.sh mimic env                 # 输出全 mimic env（清掉 MAP/MODELBEST 云凭据）
./misc_service/dev.sh mimic check               # 审计 profile/模型/虚拟设备/夹具（不启服务）
./misc_service/dev.sh mimic check --services    # 再加三服务运行态
./misc_service/dev.sh mimic test                # vlm→voice→omni 分阶段串行，跑完自动释放
./scripts/dev_setup.sh --mimic                  # 同上的一键入口
KITCHEN_TEST_LIVE_TTS=1 ./misc_service/dev.sh mimic test \
  tests/test_dev_mimic_full.py -k voxcpm2_live  # 可选：真 VoxCPM2 合成（约 11GB/数分钟）
```

| I/O | 全 mimic 替身 | 说明 |
|---|---|---|
| VLM | 本机 llama-server `:8081` MiniCPM-V 4.7-1B | `DEV_MODEL_API=http://127.0.0.1:8081/v1`；夹具帧 `tests/fixtures/*.jpg` |
| ASR | 本机 SenseVoice `:8095` | 离线 16k 单声道 WAV（`KITCHEN_VOICE_WAV` / `KITCHEN_OMNI_AUDIO_WAV`）代麦克风 |
| TTS | 本机 VoxCPM2（`:8095`，默认 `cpu`） | 输出复制到 `KITCHEN_VOICE_OUTPUT_CAPTURE_DIR`（虚拟扬声器，不物理播放）；全 mimic 下 `KITCHEN_VOICE_TTS_PRELOAD=0`，voice 服务只预加载 ASR，首个 `/tts/speak` 才加载 TTS，避免 24GB 同时驻留三大模型 |
| 相机 | 夹具帧 | `camera.kind: fixture`，`tests/fixtures/` ≥3 张 |
| 屏幕/触控 | `dev_mimic.VirtualDisplay/VirtualTouch` | 640×480 离屏画布 + `press(rect)` 注入；不依赖 maix 硬件 |
| 手机补图 | `dev_mimic.VirtualPhoneServer` | `127.0.0.1` 本地 HTTP 上传页 → `photo_inbox` 收件箱/去重合并 |
| MiniCPM-o | 本机 `ws://127.0.0.1:19080/backend` | `protocol=local` + `FileOmniAudio` 虚拟音频 + 夹具帧 |
| 推送/通知/硬件 | `push:none` / `notify:none` / `KITCHEN_TEST_HARDWARE=0` | 默认跳过物理声卡用例；不外发 |

- 全 mimic 回归 `tests/test_dev_mimic_full.py`：环境契约与云出口守卫、虚拟麦克风真 SenseVoice、夹具帧本机 VLM、虚拟屏/触控/手机上传、VoxCPM2 48k 输出夹具 → 虚拟扬声器捕获、omni local 协议 + `FileOmniAudio`；真实 VoxCPM2 合成默认 skip（`KITCHEN_TEST_LIVE_TTS=1` 开启）。普通 dev `pytest` 默认套全 mimic 环境并走 `auto` 智能服务计划（纯单测不拉任何模型服务；指定 voice/omni 用例只按需拉起并释放）。

- 不能替代实机验收：AX630C/NPU 性能、1GB/4GB 内存余量、MaixPy 摄像头 `close()`/AX_POOL、设备独占与 busy 锁、2.4" 触摸屏、双麦/AEC、CPM Harness/o5 全双工、Wi-Fi/OTA 物理时序。详见 `docs/COMPETITION-AUDIT-2026-12-20.md` §3。
- prod 是冻结镜像：不注入 `MAP_API_BASE`/`MAP_MODEL` 会直接拒绝启动（不冒充 dev 本地端点）；评审前 `verify_env.py prod` 校验阈值/state/文案锁。

## 用法

```bash
export KITCHEN_ENV=dev                 # 默认，可省
python3 scripts/verify_env.py dev      # 本机全查：端点/夹具/coverage/recommend
python3 scripts/verify_env.py qa       # 设备在途项诚实 SKIP
python3 scripts/verify_env.py prod     # 锁一致性（阈值 vs actions.py、state vs dev/qa）
python3 scripts/verify_env.py all
```

密钥只走环境变量（`FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`FEISHU_OPEN_ID`、`WX_SENDKEY`、`MAP_API_KEY`/`MODELBEST_API_KEY` 等），配置里用 `${VAR}` 占位展开；`env/local.yaml` 不入库（rsync 已排除）。
qa 走官方 MAP 时：`MAP_API_BASE=https://api.modelbest.cn/v1`（或完整 `/v1/chat/completions`，代码自动归一）、`MAP_MODEL` 以 `GET /v1/models` 为准、`MAP_API_KEY` 为个人 Key（Bearer）；`verify_env.py qa` 会做真实 `/v1/models` 验权。详见 `docs/COMPETITION-AUDIT-2026-12-20.md` §4。

## 部署到实机（qa）

```bash
./scripts/deploy_qa.sh            # dry-run；自动 USB(10.8.161.1) → WiFi JM301(maixcam2-943c.local/192.168.31.186) 选路
./scripts/deploy_qa.sh --apply    # rsync + 远端 compileall
# 也可显式指定：PINECAM_SSH=root@<设备IP> ./scripts/deploy_qa.sh --apply
# SSH 别名：ssh camai（USB 优先，拔掉自动 WiFi JM301）
```

前置纪律见 `docs/DEPLOY.md`：凭证绑定 → NTP 同步 → 退出占用摄像头的应用 → 再跑第一条判定。
地址与账号以实机为准（SSH `root`/`sipeed~` 为官方支持渠道口径）。

## 硬件安装输入

支架/开孔以 `docs/MOUNTING.md` 为准（官方规格 + MaixCAM2 原厂 STEP；该 STEP 为原厂参考、非生产签核图，一切以实机复测为准）。三个点位：kitchen 灶台斜上方 ~2.2m 俯视 / living 客厅高位 / door 入户门内侧。

## 变更纪律

- prod 是**冻结镜像**：改阈值/口径 = 改 `env/prod.yaml` 且必须同步 `docs/PITCH.md` 口径出处；
- dev 日志写 `data/events.dev.jsonl`，永不混入真机 `data/events.jsonl`；
- 新增读取点一律「显式传参 > profile > 旧常量/环境变量」三级回落（`kitchen/settings.py`）。
