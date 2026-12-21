# misc_service/dev.sh · dev 本机模型服务（仅 dev）

`misc_service/dev.sh` 是 kitchen-agent 在 Mac 本地跑 **dev 模型测试用例 / 本地运行** 的唯一生命周期入口。
`KITCHEN_ENV=qa/prod` 会直接返回码 2，不会碰本机模型。

| 服务 | 内容 | 默认地址 | 模型目录 |
|---|---|---|---|
| `vlm` | MiniCPM-V 4.6（llama-server） | `127.0.0.1:8081` | `~/code/ai/minicpm-v-4.6/models/` |
| `voice` | SenseVoiceSmall ASR + VoxCPM2 TTS | `127.0.0.1:8095` | `~/code/ai/sensevoice/`、`~/code/ai/voxcpm2/` |
| `omni` | MiniCPM-o 4.5（llama.cpp-omni 全模态） | `127.0.0.1:19080` | `~/code/ai/minicpm-o-4.5/` |

## 自动启停（dev 默认）

dev 模式下的测试 / 本地运行会自动拉起需要的服务，结束后释放**本次拉起**的服务（已在运行的外部服务只复用、不接管、不误停）：

| 入口 | 自动拉起的服务 | 何时释放 |
|---|---|---|
| `pytest tests/ ...`（直接跑，dev 默认全 mimic） | 智能 `auto`：整目录/LIVE 文件收集前预拉 `vlm`；`test_dev_mimic_full.py` 按用例名只拉起需要的 `voice`/`vlm`/`omni`；纯单测零服务。显式 `KITCHEN_TEST_SERVICES` 可整场预拉 | 每个用例结束释放用例级服务；pytest 结束释放预拉服务 |
| `./misc_service/dev.sh test [pytest 参数]` | `KITCHEN_DEV_TEST_SERVICES`，默认 `vlm` | pytest 结束 |
| `./misc_service/dev.sh mimic test` | 分阶段串行 `vlm`→`voice`→`omni`（全 mimic env） | 每阶段 pytest 结束 |
| `./scripts/dev_setup.sh --mimic` | 同 `mimic test` | 每阶段 pytest 结束 |
| `./scripts/dev_setup.sh [--full]` | `KITCHEN_DEV_SETUP_SERVICES`，默认 `vlm voice` | 脚本退出（成功/失败都释放） |
| `KITCHEN_ENV=dev python3 scripts/board_run.py ...` | 按需 `vlm` + `voice`（`--no-voice` 且非 UI 语音输入时可省 voice） | 主循环退出 / finally |
| `kitchen.local_voice` 首次语音调用 | service 未起且模型就绪时自动拉 `voice` | 进程退出（atexit） |

排障/手动控制：

```bash
./misc_service/dev.sh up [vlm voice omni all ...] [--keep]   # 拉起并保留
./misc_service/dev.sh down [vlm voice omni all ...]           # 停止（默认 all）
./misc_service/dev.sh run [--keep] [services...] -- <cmd...>  # 自动拉起 → 跑命令 → 自动释放
./misc_service/dev.sh test [--keep] [pytest 参数...]          # run + pytest
./misc_service/dev.sh status-all                              # 三个服务运行态总览

# dev 全 mimic（~/code/ai 本机模型 + 虚拟麦克风/扬声器/相机/手机/omni，无云端）
./misc_service/dev.sh mimic env [--shell|--json]              # 输出全 mimic 环境（清云凭据）
./misc_service/dev.sh mimic check [--services] [--json]       # 审计全 mimic 契约
./misc_service/dev.sh mimic test [pytest 参数...]             # 分 vlm→voice→omni 阶段跑并自动释放
```

- 全 mimic 下 `KITCHEN_VOICE_TTS_PRELOAD=0`、`KITCHEN_VOXCPM_DEVICE=cpu`：voice 服务只预加载 ASR，首个 `/tts/speak` 才按需加载 VoxCPM2（避免 24GB 同机挤爆）；普通 dev 不设该变量时仍启动即预加载 ASR/TTS。
- 真实 VoxCPM2 合成默认不在自动回归里跑；需要时 `KITCHEN_TEST_LIVE_TTS=1 ./misc_service/dev.sh mimic test tests/test_dev_mimic_full.py -k voxcpm2_live`（首载约 158s + 生成约 34s，约 11GB 内存）。

- 普通 dev `pytest` 默认 `KITCHEN_DEV_MIMIC=full`（本机模型+虚拟设备+清云凭据）；显式退出全 mimic：`KITCHEN_DEV_MIMIC=0`。
- 关闭自动启停：`KITCHEN_DEV_AUTOSTART=0`（pytest 也可用 `KITCHEN_TEST_AUTOSTART=0`；voice 还可用 `KITCHEN_VOICE_AUTOSTART=0`）。
- 保留本次自动拉起的服务：`KITCHEN_DEV_KEEP_SERVICES=1` 或 `run/test --keep`（仅排障）。
- 扩展测试自动拉起全套本机模型：`KITCHEN_TEST_SERVICES="vlm voice omni"`（omni 约 8+GB，24GB 机器建议别与 voice+VLM 同时常驻；按测试需要分开跑）。
- 自动拉起用 `prepare/start` 的诚实失败：缺模型/缺引擎时不会静默下载，会打印 `先跑 misc_service/dev.sh <svc> prepare`；pytest 侧为 best-effort（缺模型则 LIVE 用例照旧 skip，普通单测不受影响）。

## 手动子命令

```bash
cd ~/code/kitchen-agent

# 列出服务
./misc_service/dev.sh list

# 视觉（MiniCPM-V 4.6；旧 dev_setup 不再自己 nohup 起 llama-server）
./misc_service/dev.sh vlm prepare
./misc_service/dev.sh vlm start
./misc_service/dev.sh vlm status
./misc_service/dev.sh vlm stop        # 也会清理同模型遗留的 llama-server

# 语音（旧 scripts/voice_dev.sh 仍兼容转发到这里）
./misc_service/dev.sh voice prepare
./misc_service/dev.sh voice start
./misc_service/dev.sh voice status
./misc_service/dev.sh voice stop

# MiniCPM-o 4.5（看/听/说 全模态本机验证）
./misc_service/dev.sh omni prepare        # 检查/补齐 GGUF + 编译 llama-omni-server
./misc_service/dev.sh omni prepare --check
./misc_service/dev.sh omni start
./misc_service/dev.sh omni smoke          # POST /v1/stream/omni_init 验证全套权重可加载
./misc_service/dev.sh omni status
./misc_service/dev.sh omni stop
./misc_service/dev.sh omni env --json     # 或 --shell
```

- `vlm` 默认复用 `~/code/ai/minicpm-v-4.6/models/`；可用 `KITCHEN_VLM_DIR`、`KITCHEN_VLM_MODEL`、`KITCHEN_VLM_MMPROJ`、`KITCHEN_VLM_PORT`、`KITCHEN_VLM_SERVER_BIN` 覆盖。
- `omni` 引擎默认放在 `~/code/ai/llama.cpp-omni`，用 `-DENABLE_COREML=OFF` 编译（Metal）；
  `omni prepare` 会自动克隆/编译并修补上游 master 在 macOS 关闭 CoreML 时的两处条件编译缺口。
- `omni smoke` 会实际加载约 8+ GB GGUF 到内存（M4 Pro 24GB 实测约 19s）；用 `dev.sh run omni -- <cmd>` 或测试结束后自动释放。
- `omni` 是 dev 本机测试模型；qa/prod 的实时会话仍走板端 / 官方 MAP WebSocket 链路。
- 主链路接入（仅 dev）：`env/dev.yaml` 的 `omni.protocol: local` + `url: ws://127.0.0.1:19080/backend`；`board_run` 进入实时问答时由 `kitchen.local_omni.ensure_service()` 走 `misc_service.lifecycle` 懒加载/复用（`KITCHEN_DEV_AUTOSTART=0` 或 `KITCHEN_OMNI_AUTOSTART=0` 可关），会话结束释放本次拉起的服务。输入音可用 `KITCHEN_OMNI_AUDIO_WAV`（16k/16bit 单声道 WAV 循环）做确定性回放，帧用 `tests/fixtures/ingredients1.jpg`（`KITCHEN_OMNI_FRAME` 可覆盖）；真实 Mac 麦/扬声器由 `kitchen/voice_workers/omni_audio_worker.py` 通过 `~/code/ai/voice-venv` 驱动。
- 本机协议注意：`llama-omni-server` 在推理阻塞时会超过 WebSocket 默认 20s 保活 ping，回环连接已设 `ping_interval=None`；其流式文本可能夹裸 `<think>` 标签，local 协议在展示前清理，不影响 MAP。首次 `omni start` 的 `/health=ok` 可能早于权重 `omni_init` 完成，`session.init` 需等 `ready_timeout_s`（默认 120s）。