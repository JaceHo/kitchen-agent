# 板端语音无响应定位与修复 · 2026-12-23

## 现象

用户对松果CAM说「巡检模式 / 烹饪模式」无任何反馈。`ui_events.jsonl` 自 18:25 后无新的
`voice_heard` / `voice_mode_switch`；`/maixapp/tmp/last_run.log` 持续出现 `Requests failed: 500`。

## 根因（实机日志）

- `sensevoice.service` 在 18:25:47 打印 `Check heartbeat timeout, try release model`，卸载了 ASR 模型。
- 之后每次 `POST /asr` 都返回 `500`（内部 `503: ASR model not loaded`），板端 `BoardVoiceInput`
  的常驻监听只反复重试、没有任何重载逻辑，所以所有模式口令和语音交互静默失效。
- 官方 SenseVoice 服务带 30s 心跳看门狗；客户端 `maix.sensevoice` 的心跳存在时序/中断后
  不会自动重新 `/start_model`，服务端一卸载模型就永久不可用，直到重启。

## 修复

`kitchen/board.py::BoardVoiceInput`：

1. 模型加载成功后启动保活线程：每 2s `GET /heartbeat`；每 6s `GET /status` 核对，若
   `not loaded` 则直接 `POST /start_model` 重载（不在后台线程调用 `asr.start()`，避免
   `signal only works in main thread`）。
2. `transcribe()` 调用前检查 `/status`；被卸载先重载；`refer()` 抛错或静默返回空且状态为
   `not loaded` 时重载并重试一次；静音帧仍按空串处理，不误触发重载。
3. `close()` 先停保活线程再释放 ASR。
4. 回归测试：`tests/test_board_voice_recovery.py`（卸载后自动重载、心跳、静音不重载）。

## 部署状态

代码与单测已通过；板端因诊断时误触发卡顿需断电重启，重启后执行
`./scripts/deploy_zaoling.sh --apply` 并真机复验「巡检模式 / 烹饪模式」。
