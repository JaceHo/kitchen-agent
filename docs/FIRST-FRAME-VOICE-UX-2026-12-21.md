# 首帧预览加速 + 模式切换社交化反馈（2026-12-21 真机修复）

现场反馈（松果CAM 在厨房，WiFi 连接）：
1. app 启动后实时查看器首帧很久才出来；
2. 语音说「今晚吃什么」会切到菜谱页，但只听到「滴」一声、页面静默切换，没有自然播报和交互反馈。

## 根因（真机实测）

### 1. 首帧慢：ASR 同步预热把相机挡在后面 + 1.8s 固定预热
- 旧启动顺序：`BoardVoiceInput.warmup_sync()`（真机单独耗时 **14.6s**，带相机线程时 **18.5s**）→ 才 `RealtimeCamera.start()` → `warmup_sec=1.8`。首帧实际要等 **~18s**。
- 相机探针（松果CAM 640×480 RGB888）：
  - `camera.Camera()` 打开 257ms，首帧 `read(True)` 52ms；
  - 过曝只在刚开相机极短窗口：第 0 帧 JPEG 5.7KB → 第 3~4 帧（t≈0.41s）19~26KB 已稳定，**0.5s 预热足够**，旧 1.8s 是空等。
- 可行性验证：先开 RealtimeCamera（`preopen=True, warm_small_first=False`）再主线程 `warmup_sync()` 成功；warmup 期间后台相机线程持续出帧（探测 18.5s 内发布 66 帧），ASR 完成后无重启相机、无 AX_POOL 冲突。
- 修复后真机日志：`[kitchen] 首帧预览已就绪（867ms）`（另一轮 955ms），首帧从 ~18s → **<1s** 上屏；ASR 就绪后 UI 循环无缝续播实时帧。

### 2. 只「滴」一声：HTTPS CA 校验失败 → TTS 降级蜂鸣 + 巡检 URLError
- 旧 launcher 进程日志显示：
  - 巡检事件 summary = `判定失败（URLError）`；
  - TTS 请求失败 → `tts_fallback_beep: true` 兜底成短促蜂鸣。
- 根因：板端 Python 默认 verify path（`/usr/lib/ssl/cert.pem` 不存在）在该进程环境下取不到可用 CA，
  MAP Vision / VoxCPM2 的 HTTPS 全部 `CERTIFICATE_VERIFY_FAILED`。
- 修复：新增 `kitchen/http_ssl.py::ensure_ca_bundle()`，在 `kitchen/__init__.py` 导入最早阶段选择可用
  CA bundle（尊重已有可用 `SSL_CERT_FILE` → certifi → 系统 bundle）并写入 `SSL_CERT_FILE`；
  不改任何请求调用点/测试 monkeypatch 口径。
- 修复后真机证据：
  - 巡检正常返回场景：`scene="厨房操作台区域"`（不再是 `判定失败（URLError）`）；
  - TTS 缓存 `/root/.cache/kitchen-agent/tts/tts_*.wav` 正常生成，观察到 `aplay -q -D plughw:0,1 ...` 播放；
  - 启动日志无 `CERTIFICATE_VERIFY_FAILED / URLError / 判定失败 / TTS 降级`。

### 3. 静默切页：没有口语确认、没有屏上反馈
- `kitchen/board_ui.py::_apply_voice_mode` 改为自然口语 + 常规用法说明：
  - 进入菜谱：`好嘞，已进入菜谱模式。今晚吃什么？把食材放到镜头下面，我帮你看看能做啥；也可以直接跟我说还有哪些食材。`
  - 回巡检：`好嘞，回到巡检模式。我继续帮你看着灶台和水槽，有情况马上叫你。`
  - 已在当前模式也给一句自然回应，不再静默。
- 新增屏上高对比提示条 `KitchenUI.set_notice()`（巡检/菜谱状态带共用）：
  - `已切到菜谱模式 · 放食材到镜头下，或直接说`
  - `已回到巡检模式 · 我继续盯着灶台`
  - 与 TTS 播报同步出现 4s，解决「只有声音/只有滴声、不知道有没有切页」。
- `build_sinks` 日志改为立即 flush，nohup 重定向时也能实时看到 `<voice_callout> ...`。

## 真机验证记录（WiFi，192.168.31.186）

- 部署：`PINECAM_WIFI_SSH=root@192.168.31.186 ./scripts/deploy_qa.sh --apply`
- 应用直启验证（`systemctl stop launcher.service` 后直启 `/maixapp/apps/kitchen_agent/main.py`）：
  - `[kitchen] 首帧预览已就绪（867ms）`
  - 播放「今晚吃什么」WAV（板载声卡回环）→ `ui_events.jsonl`：
    `voice_mode_switch text="今晚吃什么？" target="recipe" changed=true`；
    `board_run.log`：`<voice_callout> 好嘞，已进入菜谱模式。今晚吃什么？把食材放到镜头下面，我帮你看看能做啥；也可以直接跟我说还有哪些食材。`
  - 播放「开始巡检」WAV → `voice_mode_switch target="patrol" changed=true`；
    `<voice_callout> 好嘞，回到巡检模式。我继续帮你看着灶台和水槽，有情况马上叫你。`
- 测试：新增 `tests/test_http_ssl.py`、`tests/test_social_ux_preview.py`，更新 `tests/test_live_preview_camera.py`
  首帧/ASR 顺序守卫；全量 **1148 passed, 13 skipped**。

## 未验证 / 边界

- 本轮未录屏/录制物理扬声器听感（以 `voice_callout` 日志、TTS 缓存 WAV、观察到 aplay 播放、`ui_events` 为证据）；
- 先用设备喇叭播放测试 WAV 走声学回环，识别偶发截掉首音节（「吃什么」「吃啥」），不影响模式口令与回复；
  真人近场说话在 3.5s 窗口下应更完整；
- 未改变导出的 `docs/EVAL.md` 中板端延迟口径；本次新增的首帧耗时仅为本机实测日志，不作为批量性能指标。