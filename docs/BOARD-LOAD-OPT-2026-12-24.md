# 板端高负载优化（2026-12-24，无回归目标）

## 现场 profiling（优化前，松果CAM 192.168.31.186）

- `uptime` load average ≈ **7.88 / 6.97 / 6.76**；App（pid 10566）CPU 约 **90–120%**，RSS **173MB / 447MB**；系统可用内存约 **28MB**、无 swap，`kswapd0` 活跃。
- 线程级：`ISP_RUN_0`（相机驱动）≈25.7%；python 线程 tid 10701 ≈19.5%、tid 10694 ≈14.0%（与常驻录音/ASR 监听同生命周期）；主线程 ≈7.0%。
- 其它进程：`sensevoice.service`（server.py，:12347）≈20% CPU / 82MB；`zaoling-console` ≈6% / 59MB。
- 日志：`/maixapp/tmp/last_run.log` 反复 `<voice_callout> [kitchen] cord (高)`、`<log_only> [kitchen] (低)`；`ui_events.jsonl` 大量环境噪声 `voice_heard`（`I.`/`The.`/`我.`）；`visual_verify` 报错、`experience_refresh_failed`。
- 优化前最后状态：ping 通但 SSH 在 banner 阶段超时、8770 超时，说明 CPU/内存压力已让用户态服务无法调度（与之前事故相同）；因此**本轮改动先在 dev 完成并单测，真机部署/复测需断电重启后执行**。

## 根因与对应改动

1. **持续隐患每 20s 重复告警 → 屏幕永不熄屏 + 日志/TTS/ASR 互相放大**
   - 现场日志的 `cord (高)` 来自巡检单目标 VLM 隐患（`normal=false, hazards=[cord, 高]`）；旧 `patrol()` 每轮都对每个异常目标执行 `screen_alert / voice_callout / push`，没有跨轮边沿门；`ui.set_report()` 每轮又把 `acknowledged=False`，`_power_block_reason()` 又用 `risk != safe` / `alert_pending` 永久阻止休眠 → 屏幕锁定 active，2fps 全屏 render + 8fps 相机读帧一直跑，ASR 又不停被 TTS/噪声带起来。
   - 改法：
     - `kitchen/patrol.py` 新增可选 `alert_gate`（纯函数 `_alert_gate_allows`）：同一目标、同一隐患/置信级别（签名）在 `repeat_sec` 内只放行一次动作；风险恢复清签名；隐患/置信级别变化立即放行。默认 `alert_gate=None` 保持旧调用/单测语义；`board_ui` 传持久 `patrol_alert_gate`（`repeat_sec=600s`）。
     - `kitchen/board_ui.py::set_report`：完全相同的持续报告（同风险、同摘要）保留 `acknowledged`，避免每 20s 重置；风险/摘要变化仍按旧语义复位（保住 `test_cro_v4` 确认流）。
     - `_power_block_reason`：不再把环境 `risk`/`alert_pending` 当作永久阻塞；只拦正在进行的交互（Omni/语音/做菜/相机识别/TTS/交接）。新告警仍由 `_user_activity` 立即唤醒；`risk_changed` 才唤醒，持续同一风险在休眠中静默巡检。
     - 实测/单测见 `tests/test_board_load_optimization.py`。

2. **常驻 ASR 在静音/环境噪声上空转**
   - 旧 `BoardVoiceInput._watch_loop` 每 1.75s 拿 3.5s 窗口无条件 `transcribe()`，静音/风扇噪声也推理（SenseVoice ~1.2s/次），并产生 `I./The./我.` 幻觉。
   - 改法：`kitchen/board.py` 新增 `pcm_is_speech_like()`（20ms 帧 RMS，抽样 1/4 采样点，约 1–3ms）与 `_watch_speech_gate`（自适应噪声底 + 峰值/中位对比 + ≥100ms 活动）；静音、稳态风扇/空调噪声、短咔哒直接跳过 ASR；手动「语音」按钮的 `listen()` 不走门控，保持可用。`_watch_ring` 从每 20ms 头部删 chunk 降低为每 ~3.5s 大搬移，减少 bytearray 内存搬运。
   - 门控参数保守验证：纯静音/50Hz 100 幅值/稳定 800 幅值正弦均判否；安静背景中 0.4s 3000 幅值语音段判是；阈值与噪声底会随非语音窗口缓慢自适应。

3. **相机读帧频率高于预览需求**
   - `RealtimeCamera` 旧默认 `frame_sleep=0.12`（约 8fps `cam.read(True)` 640×480 RGB888）而 UI 发布是 2fps；`ISP_RUN_0` 常驻 ~25% CPU。
   - 改法：默认 `frame_sleep=0.25`（约 3fps 读帧，仍覆盖 0.5s 预览/巡检快照）；eco 默认 `eco_interval=2.0`、`eco_frame_sleep=0.8`（~1fps 读帧 / 0.5fps 发布）；用 `threading.Event` 替代 `time.sleep` 等待，eco→active 时立即打断等待，缩短唤醒预览延迟（保留 `set_power_eco(False)` 立即发布下一帧语义）。

4. **审计全量重读/全链校验造成 CPU/内存碎片**
   - `_record_audit` 每次写审计都 `ui.reload_audit()`：旧实现全量 `read_audit` JSON 解析 + `verify_audit_chain` 全链校验；板端 1500+ 条历史时每 20s 一轮巡检都重解析，造成内存抖动。
   - 改法：`kitchen/audit_log.py::read_audit_tail(path, offset)` 只读新增完整行；`KitchenUI.reload_audit` 按 offset 增量追加，只在启动/进入「记录」页时全量校验哈希链；非记录页增量维护 `count`。
   - 另加主循环每 120s 一次 `gc.collect()`，并给 Omni 期间暂存的 `deferred_patrol_voice` 设上限 8 条。

## 回归测试（dev）

- `tests/test_board_load_optimization.py`：7 passed（边沿门、ack 保留、持续风险仍可休眠且告警/语音只一次、VAD 静音/稳态噪声/语音、watch loop 静音跳过 ASR、审计增量、相机默认节流）。
- `tests/test_power_sleep.py tests/test_live_preview_camera.py tests/test_background_patrol.py tests/test_board_cpu_loop_fixes.py tests/test_board_ui.py tests/test_audit_review.py`：62 passed。
- 待办：板端断电重启后 `./scripts/deploy_zaoling.sh --apply`，采集部署后 10–30min 的 `uptime`、App/SenseVoice/console CPU/RSS、`free`、`ui_events` power 事件与线程热点，验证巡检/实时预览/常驻语音/触摸/小灵唤醒无回归。真机数据未回填前不宣称 24h 长稳。

## 第一轮真机验证（024934c，2026-12-24 10:04–10:24，16 分钟）

部署健康检查全绿，但 **16 分钟采样显示第一轮优化仍不足**：

- App CPU 仍 **55–80%**（avg 63%），`ISP_RUN_0` 仍稳定 **25.6–26.6%**；App RSS 从 **135.7MB 涨到 151.1MB**，`MemAvailable` 从 102MB 掉到 **43MB**；load ≈5.8；SenseVoice 仍周期 15–20% CPU；console CPU avg 6.2%（峰值 30%，部署时日报验图）。
- 线程热点：`ISP_RUN_0` 26%、常驻相机 python 线程 13–18%、另一 python 线程随 ASR 尖峰 28–32%；`ui_events` 中 `voice_heard` 仍 13 条/16min（多为 `I./The./그./不.` 单字噪声），`voice_ignored_noise` 54 条。
- 10:31 板子再次 SSH/8770 无响应（ping 通），说明 App 内存爬升 + 高 ISP/CPU 仍会拖死整机；必须继续从源头降相机帧率、收紧 VAD、让 glibc 归还内存。

## 第二轮修复（本次）

1. **相机传感器低帧率（根因 ISP 26%）**：旧代码只 sleep 节流 `read()`，但 `camera.Camera(w,h,fmt)` 没传 fps，OS04D10 以默认 30fps 持续跑，ISP 中断/拷贝不停。`RealtimeCamera` 新增 `fps=5`（可用 `KITCHEN_CAMERA_FPS` 覆盖），`_open_cam` 先 `camera.Camera(w,h,fmt,fps=5)`；驱动/旧 fake 不支持时自动回退 3 参构造，不改变巡检/预览/烹饪语义。
2. **VAD 再收紧**：门从 ≥100ms/180 提升到 **≥180ms 持续 + 对比度 ≥240/2.4×噪声底/2×中位**，拒绝短促瞬态与单字噪声幻觉，正常语音（0.4s 3000 幅值）仍通过；`pcm_is_speech_like` 单测补短瞬态反例。
3. **内存归还**：每 120s `gc.collect()` 后调用 glibc `malloc_trim(0)`（无符号环境忽略），减少 App RSS 爬升；`reload_audit` 新条目改原地 `[:0]` 插入，避免每 20s 复制 1900+ 条列表。
4. 复核接口 `/api/audit` 本身返回正常：chain ok 1916、photos 1879/1879 ok；10:31 卡死发生在并发 audit/报告导出/SSH 校验压测时，低可用内存下不可并发跑重接口，后续 QA 默认串行、错峰。

## 第二轮验证计划

板端断电恢复后自动/手工 `./scripts/deploy_zaoling.sh --apply`，采样 10–30min 的 uptime、App/SenseVoice/console CPU/RSS、free、线程热点与 `ui_events`；重点验收 `ISP_RUN_0` 是否随 fps=5 明显下降、MemAvailable 是否不再下滑、`voice_heard` 噪声是否明显减少，以及巡检/预览/常驻语音/触摸/小灵唤醒无回归。

## 复核/导出接口防并发拖死（补充）

- `/api/audit`、`/api/dashboard`、菜谱详情证据、日报 MD、CSV/HTML 导出在 `console.py` 统一用 `_AUDIT_HEAVY_LOCK` 串行，避免多个标签页/QA 并发请求在 447MB 板端同时复制审计列表和照片校验状态。
- 照片哈希缓存（`_PHOTO_HASH_CACHE`）持久化到审计目录 `.photo_hash_cache.json`（key=绝对路径+size+mtime_ns+声明 sha），管理台重启/下次复核直接复用，不再首次全量重哈希 1800+ 张照片；坏缓存自动忽略，写失败不影响复核。
- 单测补重启后复用持久缓存（`test_audit_review.py`），相关 39 项通过。

## 第二轮真机 16 分钟结果与第三轮补齐（2026-12-24 11:00–11:19）

- 96/96 样本全部成功（USB 通道 SSH 稳定），未再卡死；App CPU avg **52.2%**（上轮 63%），`ISP_RUN_0` **16.0%**（上轮 26%），`voice_heard` 仅 2 条/20min 且无 `voice_ignored_noise` 噪声日志（上轮 13 条/16min），SenseVoice CPU avg 6.8%，复核接口 3–6s 返回。
- 但仍有尖峰：App RSS 120s 周期在 **88.7–147.1MB** 锯齿波动（`gc.collect+malloc_trim` 每 120s 才回收，周期内循环垃圾 ~50MB），MemAvailable 最低 **31–38MB**，20/96 样本低于 50MB；console CPU avg 9.3%，因其 dashboard 轮询每 5s 全量解析 audit.jsonl + ui_events.jsonl。
- 第三轮补齐：
  1. `board_ui.py` 循环 GC + `malloc_trim` 周期 **120s → 30s**，把 RSS 峰值压到约 100MB、避免 MemAvailable 跌破 50MB；
  2. `RealtimeCamera` eco 读帧 sleep **0.8 → 1.6s**（熄屏时 ~0.6fps 读帧，巡检仍复用最新帧）；
  3. `console.py` 审计/链校验按 `(path,size,mtime_ns)` 缓存；`_read_jsonl(limit=N)` 从文件尾倒读最后 N 条，不再为看板轮询解析整份历史日志。
- 控制通道：`scripts/camai_ctl.sh` 统一 USB 优先（10.8.161.1 → mDNS → WiFi），`deploy_zaoling.sh` 也改为 USB 优先，禁止再用 `ProxyCommand=none root@192.168.31.186` 绕开 USB；支持 `camai_ctl.sh status/reboot/wait/deploy/web`。
