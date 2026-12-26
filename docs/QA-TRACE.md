# QA 模式全链路追踪与真板声学测试

## 板端日志：`data/qa_trace.jsonl`

`kitchen/qa_trace.py` 在 `KITCHEN_ENV=qa|prod` 时（或显式 `KITCHEN_QA_TRACE=1`）
把运行时事实写入 events 日志同目录的 `qa_trace.jsonl`，一行一个 JSON：

| `kind` | 关键字段 | 说明 |
|---|---|---|
| `ui.screen` | `page,power,status,recipe_status,voice_state,voice_prompt,omni_state,omni_status,omni_reply,pool,dishes,cook_name,cook_idx,cook_step,cook_total,alert,notice,buttons` | 语义屏态变化时写一条（含当前菜单/热区按钮名） |
| `ui.event` | `event,...` | `ui_events.jsonl` 原有语义埋点镜像（分支结果/模式切换/页面事件等） |
| `voice.input` | `text,asr_ts,queued_ts,queue_delay,power,tts_active` | 常驻监听每次 ASR 文本到达（即使随后被忽略/回声丢弃） |
| `voice.capture_start/end` | `source,duration,text,error` | 手动「语音」采集起止与识别结果 |
| `flow.recipe.enter` | `text,source,manual,cook,cook_idx,window` | 进入烹饪页语音分支处理 |
| `flow.branch` | `branch,text,outcome,target,page_before,page_after,cook_idx,cook_step` | 分支执行流（mode_switch/recipe_voice/patrol_ignored/diet/omni/wake/echo_dropped 等） |
| `voice.out.enqueue/start/end` | `text,mode,queue_wait,ok,duration,page` | TTS 入队、实际开始、实际结束/耗时/是否成功 |
| `run.start` | `profile,pid` | 本次 UI 循环启动标记 |

关闭方式：`KITCHEN_QA_TRACE=0`。`dev` 模式默认不写，避免拖慢单测。

## 真板六角度测试

```bash
KITCHEN_ENV=qa KITCHEN_QA_BOARD_TEST=1 \
  /opt/homebrew/opt/python@3.12/bin/python3.12 -m pytest \
  tests/test_qa_board_audio_angles.py -q -s
```

- 人声：Mac 显式 `KITCHEN_QA_PLAYBACK_DEVICE`（默认 `Mac mini Speakers`），
  `say` 生成 WAV + `sounddevice` 播放；每次记录 start/end 时间戳、文本、wav。
- 实时对账：SSH `tail -F` 读板端 `qa_trace.jsonl`；ASR 未收到/串词/与 TTS 重叠→
  测试侧或 ASR 侧归类（可重试）；已识别但分支/播报错误→`zaoling_logic|zaoling_tts`
  立即失败。
- 环境音隔离：播放前等待板端 ASR 静音（2s 无窗口外人声）；若 Mac 上其它背景音频/
  人声把口令污染成带噪长句（`test_ambient_audio_interference`），归因测试环境并在
  静音后自动重试，不误判为 ZaoLing 缺陷；静音等待超时才 fail-fast。
- 状态准备：`ensure_cooking` 支持无续做记录的新会话——推荐态自动说「第一个」开做，
  并在续做恢复后校验剩余步数，不足时「从头开始」。
- 产物：`scratch/qa_board_angles_audit/<run_id>/`
  - `SUMMARY.md/json`、`user_voice_log.jsonl`、`events.jsonl`；
  - `Q1..Q6/{audit.json,timeline.jsonl,board_trace.jsonl,inputs/*.wav}`。
