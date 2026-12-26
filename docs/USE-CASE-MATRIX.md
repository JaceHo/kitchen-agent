# 六角度用例矩阵 · Use-Case Test Matrix

> 2026-12-19 立。目的：把「KitchenAgent 到底好不好用」拆成六个可复算的观察角度，
> 每个角度回答一个不同的问题，而不是堆单点函数测试。
> 断言版：`tests/test_usecase_matrix.py`（pytest，44 例）；故事版：`scripts/demo_usecase_matrix.py`。
> 历史基线（2026-12-19）曾记录 147 passed；**当前全量测试收集/通过数统一以 `docs/METRICS.md` 与现场 `pytest` 为准**（由 `scripts/metrics_report.py` 复算）。

## 六个角度各回答什么

| # | 角度 | 回答的问题 | 断言锚点 |
|---|------|-----------|---------|
| A | 场景真值表 | 同一个人/灶/模式组合，风险与处置级是否唯一确定？ | `risk_level` × `actions.ACTIONS` 动作集一一对应 |
| B | 感知融合 | 视觉 × 音频谁说了算？无证据会不会假报 safe？ | `fuse()` 数值断言 + `to_state_inputs` 的 -1 保持语义 |
| C | 语音指令路由 | 用户随时插话，指令解析与会话状态是否自洽？（非 Omni 声学全双工） | `parse_command` 表驱动 + 会话 idx 不变量 |
| D | 采集红线 | 大图必压 ≤800px？原图不动？缓存幂等？坏帧显式抛错？ | `prepare_frame` 尺寸/哈希/路径断言 |
| E | 系统时序 | 一轮巡检内部调用序、落链序是什么？风险事件是否只在升级时产生？ | spy 记录调用序 + JSONL 行序 + `verify_chain` |
| F | 厨房时序 | 82 道真实菜谱的计时挂点合法吗？计时流全程对齐吗？ | 数据审计 + 计时触发集合相等 |

## A · 场景真值表（10 例）

输入 = `mode(home/away) × person(在/离) × stove_hot(热/凉) × 时长(宽限内/外) × ack(确认窗内/外)`
输出 = `risk(safe/warn/danger)` 且必须映射到对应动作集（high=屏幕+喊话+推送 / mid=屏幕+人工确认 / low=仅日志）。

| 场景 | 期望 risk | 期望动作 |
|------|----------|---------|
| home·人在灶台边·热 | safe | log_only |
| home·人在·凉 | safe | log_only |
| away·折返站灶台边·热（标签仍 away） | safe | log_only |
| home·离开 <60s·热 | warn | screen_alert + manual_confirm |
| home·离开 >60s·热 | danger | screen_alert + voice_callout + push |
| away·离开 <30s·热 | warn | screen_alert + manual_confirm |
| away·离开 >30s·热 | danger | screen_alert + voice_callout + push |
| away·离开很久·凉（衰减到阈值下） | safe | log_only |
| away·危险中·ack 窗内 | safe | log_only |
| away·危险中·ack 窗外 | danger | screen_alert + voice_callout + push |

关键口径：**实时视觉最高优先**（人站灶台边 → safe，压过 away 陈旧标签）；
**unknown 不进状态机**（保持旧热度，绝不伪造 0=假 safe）。

## B · 感知融合（5 例）

| 场景 | hot | confidence | cooking | 送状态机 |
|------|-----|-----------|---------|---------|
| 燃气灶 running×高置信 + flame 音频 | 0.950 | 高 | True | 0.95 |
| 电磁炉 running×低置信（只有面板灯） | 0.285 | 低 | True | 0.285 |
| 画面 unknown + sizzle 音频 | 0.000 | unknown | True | **-1（保持旧热度）** |
| 空视野 + 静音 | 0.000 | unknown | False | -1 |
| 微波炉 off×高置信 + hum 音频 | 0.000 | 低 | False | 0.0 |

音频只做旁证：标注「听到」，不单独把任何器具判 running、不定高危。
（融合接口与单测已备；**板端音频分类器尚未接入生产巡检**，roadmap。）

## C · 语音指令路由（18 例）

- 精确/子串词：`下一步/下一个/继续/开始/那就下一步吧 → next`；`重复/没听清/再说一遍 → repeat`；
  `还要多久/做到哪一步 → status`。
- 数字跳步：`换第3步/跳到2/切到第4步 → switch(n)`。
- **如实 unknown**：`换第三步`（中文数字不支持）、任意闲聊 → `("unknown", None)`，对会话零影响。
- 边界：`""`/`None → ("empty", None)`。
- 会话不变量：`status` 不改 idx；未知指令后 idx 不变；跳到计时步计时不丢。
- **顶层意图路由（`voice_flow.py`，先于 `parse_command`）**：`今天吃什么/我想做菜/今晚做啥 → cook_start` → 推荐 → 选菜 → 进 `CookSession`；`换一道` 判为换推荐、**不**被误读成 switch 第1步；安全词 `我出门了/我回来了` 交回主流程（handled=False、不抢话、不改会话）；否定「今天不吃什么」不误触发。
- **现场盘点注入（`inventory_fn`）**：注入则现场抓帧→`inventory_from_photos`，来路标 `live=True`、播报「刚拍的台面」；抓帧抛异常或识别空 → 回退静态 `available`、`failed≥1` 如实上交并标「现有食材」，**不伪造**；`make_live_inventory(capture_fn)` 把板上抓帧函数接成盘点器；不注入退化为选项 1（零硬件）。`tests/test_voice_flow.py` 14 例。

## D · 采集红线（3 例）

- 2400×1600 原图 → 压缩到 **max_side=800**（LANCZOS），原文件 SHA256 不变；
- 400×300 小图原样透传；同帧重跑返回同一缓存路径（内容哈希键，幂等）；
- 损坏帧显式抛异常 → 上层 patrol 记「判定失败转人工」，**risk=unknown 不伪造**。

## E · 系统时序（4 例）

一轮巡检（stove→sink→person）内部顺序被 spy 锁定：
`capture:stove → analyze:stove → capture:sink → analyze:sink → capture:person → analyze:person`，
每目标一条事件按序落链（JSONL 行序 = 调用序，ts 非降）。

- safe：3 条目标事件，**无**升级事件；
- danger：3 条目标事件 + 1 条升级事件（`hazard` 含「风险danger」，动作 = high 全集）；
- 相机抽风：事件如实记「转人工」，risk=unknown，链不断；
- 并发追加：4 线程 × 25 条 → 100 条全部入链，`verify_chain` ok（flock 排他）。

## F · 厨房时序（3 例）

- **数据审计（硬闸）**：每道菜 name/needs/steps 非空、mins>0、所有 `timers.at ∈ [1, len(steps)]`、`sec>0`；
  实测 **163 道菜、17 道带计时、0 越界**（`python3 scripts/coverage_report.py` / `kitchen/recipes.json` 可复算）。
- **计时流对齐**：从带 ≥2 计时的菜开局，走完会话，触发计时集合与菜谱挂点集合**完全相等**。
- **双菜独立**：两道菜会话互不继承进度；status 读数与实际 idx 一致。
- coverage（目标，`verify_env.py` 校验）：实测 covered **82/82 = 1.0**（≥0.95 目标），未覆盖 0（`scripts/coverage_report.py` 可复算）；
  硬保证改为「任意常见食材都不沉默」——推不出必给兜底话术（抽 20 样全过）。

## G · 常驻增量 / 手机补拍协作（2026-12-21 统一食材池版，11 + 8 例）

断言版：`tests/test_photo_inbox.py` + `tests/test_pool_ui_flow.py`。回答的问题：**常驻设备相对"手机拍一下 App"的增量到底落在哪**——不是连续录像，是"实时相机看到变化才识别 + 设备主动请求手机补图 + 随口说补报 → 统一食材池去重保留来源 → 用户核对确认 → 才推荐"。

| 角度 | 断言锚点 |
|---|---|
| 收件安全 | 坏图拒绝不落盘；同图换名幂等；目录穿越收敛到 basename |
| 请求可复核 | `upload_request` 结构化事件落 `photo_events.jsonl`，含 reason/id/timestamp |
| 消费幂等 | `collect()` 首轮返回新图、二轮为空，`consumed.jsonl` 按内容哈希记账 |
| 合并不伪造 | 补拍图并入现有盘点、added 只算新增；空收件箱原样返回 |
| 空态两按钮 | 无食材时屏显「手机补图」+「随口说」；未配置回调诚实提示 `upload_unavailable` |
| 补图两段式 | 第一次点发请求（`upload_requested`/`upload_waiting`），第二次「收补图」→ `upload_merged` 按来源 phone 并入池 |
| 确认门控 | 三源合并后确认前绝不调 `recommend`；点掉全部食材时 `pool_confirm_blocked` |
| 随口说 | 解析「还有西红柿、鸡蛋」、别名归一、否定分句跳过、闲聊返回空并提示「没听出食材」；失败如实 `voice_failed` |
| 实时相机 | 画面签名变化才识别；同画面不重复调模型；失败下帧重试；识别结果确认前回确认页、做菜中丢弃 |
| 改食材重算 | 推荐页「改食材」→ 确认页点掉误识别 → 再确认只推荐剩余食材 |
| 热区红线 | 空态/确认页按钮与 chips 热区均 ≥44px，符合边缘设备湿手约束 |

## 复跑方式

```bash
cd ~/code/zaoling
python3 -m pytest tests/test_usecase_matrix.py -q   # 43 例断言
python3 scripts/demo_usecase_matrix.py              # 六个故事化演示
python3 -m pytest tests/test_photo_inbox.py -q      # G 角度 7 例（常驻增量）
python3 -m kitchen.photo_inbox --selftest           # 收件箱自检
```

live 组（真模型端到端）在 `tests/test_journeys.py::test_live_e2e_patrol_and_session`，
本地 llama.cpp :8081 不在跑时自动 SKIP。

## H · UI 语音/问答/厨房六角度时序（2026-12-21，dev mode）

不是再测单个模块，而是把「用户真实怎么用、功能在哪里互相打架」拆成六个角度；
全部确定性、不连模型，fake maix 驱动真实 `KitchenUI` + `run_ui_loop`：

| 角度 | 类型 | 覆盖的用户现实 | 测试文件 `tests/test_ui_voice_omni_angles.py` |
|---|---|---|---|
| A 厨房计时承诺 | 厨房时序 | 菜谱步骤带计时 → UI 主循环必须 tick 到点播报且只响一次；换一道菜后旧菜计时不得再响 | `test_angle_a_ui_loop_ticks_cook_timer_and_speaks_once` / `test_angle_a_switching_dish_drops_old_cook_timer` |
| B 做菜中切页 | 用户旅程 | 做菜中语音「开始巡检」→ 巡检页看家 → 计时仍到点 → 语音「烹饪模式」回原菜，步骤不丢、可继续下一步 | `test_angle_b_voice_switch_pages_mid_cook_keeps_step_and_timer` |
| C 问AI 全屏 | 用户×系统时序 | 做菜中说「问AI」（或点「语音」问开放问题自动升级）：上下文带菜名/步骤/食材；问答期间旧语音丢弃、计时让路不顺播；退出后恢复、计时补响、本地语音继续生效 | `test_angle_c_omni_pauses_voice_timer_and_restores_cooking` |
| D 巡检慢任务并发 | 系统时序 | 慢巡检进行中：语音「问AI」被拦（`omni_blocked patrol_running`）；语音仍可切烹饪；后台危险判定收尾的告警/推送不丢失且不抢页面 | `test_angle_d_slow_patrol_blocks_omni_but_voice_switch_and_alert_survive` |
| E 退出语音收尾 | 系统时序 | 退出时未开始的 TTS backlog 丢弃（`voice_out_dropped`），在播一条不阻塞退出；播报前 pause 监听、结束后 resume | `test_angle_e_exit_drops_pending_tts_backlog_without_blocking` |
| F 口误/噪声/重复 | 用户时序 | 做菜中 ASR 噪声、否定句、状态询问、重复、连说两次「下一步」：不跳步、不误完成、只推进一次且重复被标记 deduped | `test_angle_f_noise_negation_and_duplicate_do_not_skip_steps` |

本轮新抓并修复的 UI 级缺口：
1. `run_ui_loop` 从未调用 `ui.cook.tick()` —— 做菜页语音说“计时 5 秒到点叫你”但永远不会响；
   现主循环周期 tick（omni/手动录音期间让路，退出后按墙钟补响），并落 `cook_timer` 事件。
2. 实时问答退出边界未清空 `voice_queue` —— 问答期间/停前一瞬到达的本地旧口令会在退出后延迟生效
   （可能把用户从烹饪页切走）；现在进入错误/结束/点击停止时统一 `_flush_voice_queue()`。
3. 退出时未播 TTS 仍会继续 backlog；现在退出前清空未开始队列并记 `voice_out_dropped`，正在播的一条自然收尾不阻塞退出。

复跑：

```bash
python3 -m pytest tests/test_ui_voice_omni_angles.py -q   # 7 例，约 7s
```

## I · LAN 手机补拍冰箱/厨房柜 + 随口说食材 六角度（2026-12-21，dev mode）

断言版：`tests/test_lan_fridge_voice_angles.py`（6 例，约 4.5s）。每个角度走
真实 LAN HTTP（`0.0.0.0`、token、上传页/上传/状态/历史）+ 真实 `KitchenUI` 主循环
+ 真实口述解析，不是分模块单测：

| 角度 | 类型 | 覆盖的用户现实 |
|---|---|---|
| A 空厨房开张 | 场景/故事 | 空厨房点「手机补图」→ 浏览器入口页真 HTTP 传冰箱+厨房柜两张图 → 随口补「还有鸡蛋、小葱」→ 点「收补图」按来源 phone 并池 → 确认推荐；上传/口述/合并事件按序落链 |
| B 等图时先说话 | 用户时序 | 等补图期间先点「随口说」（「橱柜里没有面条，厨房柜里没有土豆，还有番茄和鸡蛋」别名+否定）→ 常驻监听再说「厨房柜里没有豆腐，还有青菜」→ 收补图后标准名合并，否定项不误入、来源 phone+voice 同行合并 |
| C 多标签乱序 | 系统时序 | 无口令 401 不落盘；8 并发重复上传只收 1 张、7 个 duplicate；坏图 400 中文原因；超 12MB 413 中文原因（读尽包避免 broken pipe）；状态/历史诚实；消费幂等且消费后重传仍判 duplicate |
| D 推荐后补拍 | 用户旅程 | 推荐已出后冰箱/厨房柜补拍到达 + 厨房闲聊：不静默改推荐、不自动收图；「改食材」→ 收补图 → 重确认才重算 |
| E 做菜中干扰 | 厨房时序 | 做菜进行中手机又传图 + 随口「还有青菜」：步骤不跳、计时不乱、食材池不变，图留在收件箱待用户显式收 |
| F 误识别纠错 | 纠错故事 | 手机误识别「青椒」+ 口述「豆腐」合并推荐；推荐后「改食材」点掉青椒重确认，推荐不再含青椒，来源账仍保留可恢复 |

本轮实抓并修复的 3 个真缺口（均由刁钻角度触发）：
1. **口述否定绕过**：`_SUBJECT_LEADS` 缺「橱柜/厨房柜/柜子」，导致「橱柜里没有面条」被当成肯定食材加入；
   已补全主语头与「…里有/还有」引导词，否定分句正确跳过。
2. **并发上传查重竞态**：`PhotoInbox.receive/collect` 无锁，手机多标签同时传同一张图会写多份待收；
   已加 `RLock` 串行化 receive/collect（边传边收不漏不重）。
3. **并发连接 backlog 溢出**：`ThreadingHTTPServer` 默认 `request_queue_size=5`，多标签并发上传时
   新连接在客户端写入阶段 broken pipe；新增 `make_http_server()` 统一 `request_queue_size=64`、
   `daemon_threads=True`，`serve()` 与测试/演示共用。

真实浏览器联调（本机 ego-browser，`http://<LAN_IP>:<port>/?token=...`）：
`setInputFiles` 选 fridge.jpg/cabinet.jpg → 点「上传照片」两次，均看到
「上传成功，回板子点『收补图』」；服务器侧 `received=2, pending=2, upload_requests=1`，
`collect()` 消费两张并走真实 `prepare_frame` 缓存。注：ego-browser 内对 `/status` 的
页面 fetch 会被浏览器侧挂起（请求未到服务端），Python/HTTP 测试已覆盖 `/status` 正常 200。

复跑：

```bash
python3 -m pytest tests/test_lan_fridge_voice_angles.py -q   # 6 例，约 4.5s
```

## H2 · 硬件声学回环六角度（2026-12-21，dev 真机 Mac mini）

把「语音」从假文本注入换成真实物理链路，其余 AI 模型仍用确定性 mimic：

```text
say(Tingting) WAV ──▶ Mac mini Speakers ──空气──▶ UGREEN USB MIC-CM564 ──▶ SenseVoiceSmall ASR
```

真实：Mac mini 扬声器输出、USB 麦克风输入、SenseVoice 转写、`local_voice` 录音/播报路径；
Mimic：VLM 识别、推荐 LLM、手机补图、MiniCPM-o（不烧远端模型）。缺设备/模型自动 skip，不伪装通过。

| 角度 | 类型 | 刁钻用户现实 | 测试文件 `tests/test_hardware_dev_angles.py` |
|---|---|---|---|
| H1 随口说真麦口述 | 场景/故事 | 按「随口说」调真实 `LocalVoiceInput.listen`：USB 麦听到扬声器播的「还有西红柿、鸡蛋」→ 真 ASR → 食材池 → 确认 → mock 推荐 | `test_h1_real_usb_mic_manual_voice_adds_pool_then_mock_recommend` |
| H2 计时到点撞上「下一步」 | 厨房时序 + 用户×系统时序 | 5s 计时到点与真 ASR「下一步」同轮到达：只响一次、步骤只进一次；每次板子播报前 pause 监听、尾音后 resume 防自听回环 | `test_h2_real_voice_next_step_races_cook_timer_and_guards_self_echo` |
| H3 真 ASR 口误/否定/重复 | 用户时序 | 真声学「先别继续 / 还要多久 / 下一步 / 下一步」：不跳步、不误完成、重复被 deduped，第 2 步只播一次 | `test_h3_real_asr_negation_question_duplicate_do_not_skip_steps` |
| H4 慢巡检中真语音切页 | 系统时序 | mock VLM 慢巡检占线程时：语音「问 AI」被拦；真 ASR「烹饪模式」切页；后台危险告警语音/推送不丢、不改回页面 | `test_h4_real_voice_mode_switch_during_slow_patrol_keeps_alert` |
| H5 多源食材池 + 做饭闲聊 | 用户旅程 | 相机 mock + 手机补图 mock + 真语音口述去重合并；确认后才推荐；做菜中真 ASR「还有牛肉」不得悄悄改食材池 | `test_h5_camera_phone_real_voice_pool_dedupe_and_cook_ambient_guard` |
| H6 真扬声器播报中退出 | 系统时序/收尾 | Mac 扬声器正在真实播长句时连点退出：主循环 <2.2s 返回、丢弃未播 backlog、结束后 resume 监听 | `test_h6_exit_during_real_speaker_playback_drops_backlog_and_unblocks` |

设备可覆盖：`KITCHEN_TEST_SPEAKER_DEVICE`（默认 `Mac mini Speakers`）、`KITCHEN_TEST_MIC_DEVICE`（默认 `UGREEN USB MIC-CM564`）；
关闭硬件用例：`KITCHEN_TEST_HARDWARE=0`。运行时设备选择由 `KITCHEN_VOICE_OUTPUT_DEVICE` /
`KITCHEN_VOICE_INPUT_DEVICE` 驱动（`scripts/dev_audio_loop.py` 用 `sounddevice` 显式路由，避免 afplay 跟随虚拟声卡）。

复跑：

```bash
KITCHEN_ENV=dev python3 -m pytest tests/test_hardware_dev_angles.py -q   # 6 例，约 47s（真机）
```

## K · CRO v4 边端 UI + 手机补拍站（2026-12-21，dev / ego-browser）

对应审计：`docs/CRO-AUDIT-2026-12-21-EDGE-V4-PHONE.md`；测试：`tests/test_cro_v4.py`（5 例）。

| 角度 | 用户现实 | 验证点 |
|---|---|---|
| 食材池长尾 | 相机识别到 10 样食材，第 9/10 样看不到也点不掉 | 44×44 上/下页翻页；两页覆盖全部 10 样；去掉食材原位可恢复 |
| 做菜计时可视 | 做菜时用户不只听语音，会瞟屏确认还剩多久 | 实时/无实时两套布局都显示「计时 M:SS」；到点显示「计时到点」且只触发一次 |
| 异常确认闭环 | 巡检报危险时用户先点「我在这里」，但横幅一直不走 | 异常态主 CTA 切为「我在这里」；确认清横幅、恢复巡检主 CTA；下一轮 report 复位 |
| 复盘可读性 | 记录页选中事件摘要被单行 44 字截断 | 两行折行显示完整摘要；时间线标题 12 字 |
| 手机补拍站 | 手机打开 LAN 页：先拍冰箱再拍橱柜，确认上传成功并知道回板子收图 | 三步条、拍照卡、预览/重选、成功完成卡、友好状态、安全历史列表；ego-browser 390×844 实测两步上传 |


## H3 · 板端 barge-in 真声学验证（2026-12-23，QA 板 10.8.161.1 + Mac USB 声卡）

设备路由：Mac mini Speakers 播放模拟人声夹具 → 板端内置麦；板端自身 TTS 回放走 `plughw:0,1`。
模型：MAP `MiniCPM-o-5.5` 临时覆盖（`MiniCPM-o-4.5-Realtime` 已 404）；板端 `launcher.service` 测试前停止。

| 验证项 | 现象 | 判定 |
|---|---|---|
| 回放期采集欠载 | 8s 基准 gaps 4–6 → 0（AEC 分位数补丁） | ✅ 已修 |
| 纯回声短答 16s | 无 VAD 触发 | ✅ |
| 纯回声长答（`aec_max_delay_ms=650`） | 锁定 592→419ms，suppress 5.8–10dB，无假触发 | ✅ |
| 纯回声长答（错锁） | 锁定 840–920ms 时 suppress 0.2–2.5dB；门控 3dB 拦住假触发 | ⚠️ 依赖门控 |
| 真声打断（Mac mini 内放） | 板端麦 20ms 峰值 ~0.14 < VAD 0.22，未触发 | ❌ 声学音量不足 |
| 长答中门控波动 | suppress 5–8dB；阈值 0.22 下 0.239 RMS 残余回声假触发一次 | ❌ AEC 锁定仍不稳 |

结论：**QA USB 输入路径 3 轮通过；统一口径「近端输入路径支持随时打断；内置麦声学路径复测中」**。路线 1 已实现固定 160ms AEC + 参考能量归一化门控 + 300–500ms 持续语音 + 1.5–2s 假打断恢复；真机声学路径（Mac mini 内放/真人→板载麦）还需连续 3 轮与纯回声/咳嗽误触复测。
