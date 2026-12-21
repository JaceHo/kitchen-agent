# misc_service/dev.sh · dev 本机模型服务（仅 dev）

`misc_service/dev.sh` 是 kitchen-agent 在 Mac 本地跑 **dev 模型测试用例** 的唯一生命周期入口。
`KITCHEN_ENV=qa/prod` 会直接返回码 2，不会碰本机模型。

| 服务 | 内容 | 默认地址 | 模型目录 |
|---|---|---|---|
| `voice` | SenseVoiceSmall ASR + VoxCPM2 TTS | `127.0.0.1:8095` | `~/code/ai/sensevoice/`、`~/code/ai/voxcpm2/` |
| `omni` | MiniCPM-o 4.5（llama.cpp-omni 全模态） | `127.0.0.1:19080` | `~/code/ai/minicpm-o-4.5/` |

```bash
cd ~/code/kitchen-agent

# 列出服务
./misc_service/dev.sh list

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

- `omni` 引擎默认放在 `~/code/ai/llama.cpp-omni`，用 `-DENABLE_COREML=OFF` 编译（Metal）；
  `omni prepare` 会自动克隆/编译并修补上游 master 在 macOS 关闭 CoreML 时的两处条件编译缺口。
- `omni smoke` 会实际加载约 8+ GB GGUF 到内存（M4 Pro 24GB 实测约 19s）；跑完建议 `omni stop` 释放内存。
- 端口/目录可用 `KITCHEN_OMNI_PORT`、`KITCHEN_OMNI_DIR`、`KITCHEN_LLAMA_OMNI_DIR`、`KITCHEN_AI_DIR` 覆盖。
- `omni` 是 dev 本机测试模型；qa/prod 的实时会话仍走板端 / 官方 MAP WebSocket 链路。