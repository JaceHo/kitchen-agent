# 语音交互契约审计（2026-12-21）

目标：确认板端语音是「实时后台监听」，且按页面执行不同的输入/输出契约：

| 页面 | 输入 | 输出 | 边界 |
|---|---|---|---|
| 巡检 `patrol` | **仅模式口令**（菜谱/菜谱模式/今天吃什么/开始巡检/结束菜谱模式…） | 只输出：安全告警播报 + 模式切换确认 | only-output；闲聊、安全唤醒词只记 `voice_heard`，不执行、不播报、不改食材池/做菜会话 |
| 菜谱 `recipe` | 模式口令 + 口述食材入池 + 做菜口令（下一步/重复/换第 N 步/做到哪了） | 双向：播报确认、食材加入、推荐结果、做菜步骤/重复/计时器 | 已确认推荐/做菜中，常驻监听的闲聊不静默改池；手动「随口说/语音」仍可改食材并回到确认页 |

## 实现接线

- 常驻监听：`BoardVoiceInput.start_watch()` 分片录音 → 本地 SenseVoice → 投递 `voice_queue`；主循环 `_drain_voice_queue()` 逐条消费。
- 模式切换：`voice_flow.classify_mode_command()` 统一识别双向模式口令（否定/结束优先，兼容 ASR 变体）；切页写 `voice_mode_switch` 与 `page_view(source=voice)`。
- 菜谱输入：`_handle_recipe_voice()` 优先处理做菜会话（`CookSession.handle()`），否则 `parse_spoken_ingredients()` 并入统一食材池（`source=voice`）；常驻监听来源记为 `ambient`，手动按钮来源记为 `voice`。
- 菜谱输出：`run_ui_loop` 从 `sinks["voice_callout"]` 取 TTS sink，放入独立 `kitchen-voice-out` 线程串行播报，避免 TTS 阻塞实时预览/触摸；模式切换、口述加入、推荐确认、做菜步骤、重复/状态/换菜、计时器均走该通道。
- 资源顺序：启动先主线程 `BoardVoiceInput.warmup_sync()` 加载 ASR，再预开 `RealtimeCamera`（先 320×240 后 640×480 与常驻 ASR 共存）；退出先 `realtime_cam.stop()` 释放相机，再 `voice_input.close()` 恢复 `npu/ai_isp`。

## 审计发现并修复的缺口

1. 菜谱页常驻监听此前只消费模式口令，口述食材被记成 `voice_heard` 丢弃 → 已接入食材池（ambient 输入）。
2. 菜谱页此前没有任何语音输出（模式切换、口述确认、推荐、做菜步骤均无播报） → 已接入异步 `voice_callout`，做菜会话带 `{"voice": ...}` sink。
3. `scripts/board_run.py` 退出顺序原为先关语音后停相机，与启动顺序相反 → 已改为先停相机再关语音。
4. 巡检页“only-output”边界缺少测试 → 已补：闲聊/安全唤醒词不动作、不播报；手动语音按钮非模式口令也不改页不播报。
5. 已确认推荐/做菜中的 ambient 闲聊可能静默改食材池 → 已改为仅记 `voice_heard`；手动语音仍可改池。

## 测试覆盖

- `tests/test_board_ui.py`
  - `test_patrol_ambient_voice_is_only_output_and_mode_switch_speaks`
  - `test_recipe_ambient_voice_adds_ingredients_and_speaks`
  - `test_recipe_ambient_voice_cook_commands_advance_and_speak`
  - `test_recipe_confirmed_ambient_chatter_does_not_touch_pool`
  - 既有模式口令/语音按钮（巡检↔菜谱）与手动口述测试保持通过
- `tests/test_live_preview_camera.py`
  - 入口接线守卫新增退出顺序断言（先 `realtime_cam.stop()` 后 `voice_input.close()`）
- 全量：`997 passed`（2026-12-21）