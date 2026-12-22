# CRO Audit — 松果CAM KitchenAgent · SOTA 对齐交互 **Inside-Out**（2026-12-22 第三轮）

- 日期：2026-12-22
- 范围：交互/关系内核 → 对话状态机（VoiceFlow / CookSession）→ 板端语音与屏幕外显（巡检 / 烹饪 / omni）
- 方法：CRO-AUDIT 8 步（Context / Record / Observe / Audit / Uncertainty / Decision / Implement / Test）
- 与前两轮关系：
  - 第一轮 `docs/CRO-AUDIT-2026-12-22-SOCIAL.md`：补表层社交触点（完成态 / 简报 / 手机补拍 / 就绪问候）；
  - 第二轮 `docs/CRO-AUDIT-2026-12-22-SOCIAL-INSIDE-OUT.md`：从关系内核做社交修复（时段问候 / 感谢 / 未知修复 / 审计记忆 / 体面失败）；
  - 本轮：对齐当前语音 Agent 的 SOTA 交互基线——**多轮记忆与复述、可解释推荐、用户控制/停止播报、跨模式统一输出账本**，从内核一路接到状态机与板端 UI。
- 基准：无真实用户漏斗/留存数据；`L_CRO` 不编造。

## 结论

- 当前阶段：冷启动（竞赛演示 + 家庭试用期），主路径可跑通，真实用户基线未知。
- `L_CRO`（raw / 归一化）与区间：**N/A（不可计算）**。缺真实埋点，未知项不当作 0 损失；本轮补齐的是「可解释、可复述、可叫停」的交互基础设施，不把代码覆盖冒充用户提升。
- GATE：**PASS**（不改安全状态机、不稀释 `warn/unknown/danger` 安全事实、不伪造对话记忆、不宣称未验证的声学打断；复述不覆盖原话；停止播报只清未播队列 + 可选 sink stop 钩子）。
- 最大加权损失分项（定性）：**Activation / Experience / Retention**，核心是“交互不可控、不可问、记不住”：
  1. 用户说「刚才说什么了」没有统一账本可答；
  2. 推荐黑盒：不知道「为什么是这道」；
  3. 用户说「别说了 / 停一下」时队列还在继续播；
  4. 巡检告警 / 做菜播报 / omni 复述各自为政，跨模式记忆断裂。
- 本轮先做什么（SOTA 对齐 4 条，已落地）：
  1. 新增 SOTA 交互内核 `kitchen/interaction.py`：线程安全 `DialogueLedger(max_items=20)`、复述识别/回复、停止播报识别、可解释推荐识别/生成、播报 sink 包装；
  2. 对话层接线：`CookSession` 记录 `last_utterance` 并支持「刚才说什么」；`VoiceFlow` 共享 `DialogueLedger`，支持 `explain / stop / recap`，CookSession 复用同一账本；
  3. 板端 UI：`KitchenUI.dialogue_ledger` 统一记录 TTS / omni / 巡检告警；`_handle_recipe_voice` 支持停止播报（清 `voice_out_q` + 可选 `sink.stop()`）、复述（不覆盖原记忆）、解释推荐；新增事件 `voice_stop` / `voice_recap` / `recipe_why`；
  4. 推荐结果显式带 `used` 字段，解释推荐只用确定性字段（`used / missing / mins`），无字段时诚实降级，不调用远端模型。
- 预期主指标变化：**交互可解释率**（推荐后用户问「为什么」能得到确定性解释的比例）、**复述成功率**（「刚才说什么了」能返回最近一句真实播报的比例）、**停止控制触达率**（叫停后队列清空 / sink stop 成功比例）从“未知/无入口”进入可测；代码级能力从 0 个统一内核 → **1 个内核 × 3 层出口**（E2）。
- 基线状态：**未知**（仍需真实 7–14 天埋点建立基线）。

## SOTA 基线对照（本轮范围）

| 能力 | 常见语音 Agent 基线 | 本轮之前 | 本轮实现 | 证据等级 | 诚实边界 |
|---|---|---|---|---|---|
| 多轮记忆 / 复述 | 能回答“刚才说什么了” | 无全局账本；做菜重复只回当前步骤 | `DialogueLedger` + `recap_reply` + `is_recap_request`；TTS / 做菜 / VoiceFlow / omni / 巡检统一记录 | E2 | 只记设备**实际播报**（sink 返回 `False` 不记账），不伪造没说过的话 |
| 可解释推荐 | 给出「为什么推荐这道」 | 只给菜名/推荐，无理由 | `explain_recommendation(dish, ingredients)` 使用 `used / missing / mins` 确定性生成 | E2 | 不引入 LLM 编理由；缺字段时只说“从你确认的食材里挑的” |
| 用户控制 / 停止播报 | 可打断/停止当前播报 | 无 | 识别「别说了/停一下/停止播报」→ 清空未播 `voice_out_q` + 可选 `sink.stop()` + 屏上反馈 | E2 | `kitchen/board.py::VoiceSink` 的 `aplay` 是同步调用、无 stop 方法；**未实现真正声学 barge-in**（Mac 无 AEC、真实厨房噪声未测），不宣称可打断正在播放的音频 |
| 跨模式对话账本 | 巡检 / 问答 / 做菜记忆连续 | 各出口独立 | `run_ui_loop` 创建 `ui.dialogue_ledger`；`_speak`、omni `text`、巡检 `wrap_spoken_sink`、`_handle_recipe_voice` 共用 | E2 | 账本为进程内内存，`max_items=20`，重启即清空；不持久化到磁盘 |

## Inside-Out 分层（本轮架构）

| 层 | 位置 | 负责什么 | 外显出口 |
|---|---|---|---|
| L0 交互内核 | `kitchen/interaction.py` | `DialogueLedger:34`、`is_recap_request:92`、`recap_reply:101`、`wrap_spoken_sink:115`、`is_reason_request:141`、`explain_recommendation:153`、`is_stop_request:196` | 被 L1/L2 统一调用；纯函数/内存状态，无硬件依赖 |
| L1 对话状态机 | `kitchen/cooking.py:236,276,987,1137`；`kitchen/voice_flow.py:323,351,395,431,448` | `CookSession` 记录 `last_utterance` / 共用 ledger / `recap` 指令；`recommend()` 输出 `used`；`VoiceFlow` 的 `explain / stop / recap` 分支 | 做菜语音/屏幕、VoiceFlow 结果 dict |
| L2 板端外显 | `kitchen/board_ui.py:162,1786,1827,1838,2062,2471,2943` | `dialogue_ledger` 创建与注入；`_speak` 记录；`_flush_spoken_queue`；`_handle_recipe_voice` 的 stop/recap/why 分支；omni `text` 记账；巡检 `voice_callout` 账本包装；`voice_stop / voice_recap / recipe_why` 事件 | TTS 队列、状态栏、`ui_events.jsonl` |
| L3 外部触点/硬件 | `kitchen/board.py::VoiceSink`、`kitchen/local_omni.py` | 实际音频播放/麦克风；当前 `VoiceSink` 无 stop；`local_omni` 有自身 stop 但不在统一 sink 契约内 | 本轮不替换硬件链路；仅通过可选 `stop()` 钩子预留 |

## 漏斗快照

| 阶段 | 指标 | 当前值 | 证据 | 问题（本轮对应） |
|---|---|---:|---|---|
| 到达 / 首屏 | 推荐后是否能问「为什么」 | 未知；实现覆盖 `explain` 路径（E2） | `kitchen/interaction.py:141-194`；`kitchen/voice_flow.py:395-403`；`kitchen/board_ui.py:2560-2585` | 之前没有解释入口，推荐是黑盒 |
| Activation / FTUE | 首次推荐 → 理解理由 → 开做 | 未知（无埋点） | `tests/test_cro_sota_interaction.py` | 仍缺 `recipe_why_shown` 曝光分母埋点；当前只有触发事件 |
| Engagement / 多轮记忆 | 用户问「刚才说什么」能复述 | 未知；实现覆盖 4 个来源（E2） | `kitchen/interaction.py:34-113`；`kitchen/cooking.py:987-1035`；`kitchen/board_ui.py:1827-1850,2472-2508,2943` | 之前只有 `repeat` 重复当前步骤，跨模式无记忆 |
| Engagement / 用户控制 | 叫停后未播队列被清空 | 未知；实现覆盖队列清空 + 可选 sink stop（E2） | `kitchen/board_ui.py:1827-1836,2472-2491` | 之前叫停只能等播放完；硬件同步播放无法真正中断 |
| Retention / 连续性 | 跨模式对话记忆不丢 | 未知；实现进程内账本（E2） | `kitchen/board_ui.py:1786,1838-1850,2062,2943` | 重启即清空，未做磁盘持久化 |
| Conversion / Referral / Reactivation | 变现 / 分享 / 外部召回 | N/A（本阶段无付费/不做强制分享/外部召回归 VIO） | CRO 边界 | 不强行加社交分享，不打扰 |

## Loss Breakdown

无付费/分享/外部召回：`conv/ref/react` 记 N/A 并重归一化权重；实际值未知，不能当 0 损失。

| 分项 | 目标 T | 实际 x | 损失 L | 权重 w | w×L | 证据等级 |
|---|---:|---:|---:|---:|---:|---|
| Activation | 推荐后 1 轮内可解释；用户能理解推荐依据 | 未知（代码覆盖：确定性解释 + UI/语音双入口） | 未知 | 0.375 | N/A | E2 |
| Retention | 跨模式多轮对话可复述，不重复“初次见面” | 未知（代码覆盖：进程内统一账本；跨重启未知） | 未知 | 0.375 | N/A | E2 |
| Experience | 用户可叫停播报；未播队列不继续堆积；失败/不可中断时诚实反馈 | 用户实测未知；队列级已实现，声学中断未验证 | N/A | 0.25 | N/A | E2 |
| Conversion | N/A（无付费） | N/A | N/A | N/A | N/A | — |
| Referral | N/A（不做强制分享） | N/A | N/A | N/A | N/A | — |
| Reactivation | N/A（外部召回归 VIO） | N/A | N/A | N/A | N/A | — |
| **合计** | | | | 1.00 | **N/A（基线未知，不编造）** | |

## IA 与主页面检查

- **首屏 5 秒定位**：不新增页面/不新增弹窗；解释推荐、复述、叫停都复用 `ui.recipe_status` 状态栏与既有播报通道，不抢主 CTA。
- **核心入口首屏可见**：烹饪 Tab / 巡检 Tab / 主操作不变；`why` 仅在 `ui.dishes and ui.recipe_confirmed` 且用户主动问理由时触发，不自动弹解释。
- **命名 / 分类 / 层级**：交互内核统一收口在 `interaction.py`，避免 `cooking` / `voice_flow` / `board_ui` 各自实现一套记忆或停止语义；`is_recap_request` 不抢原有 `repeat`（「再说一遍」单独仍是重复当前步骤）。
- **约束与边界**：
  - 停止播报不误伤做菜语义：`is_stop_request` 只匹配「别说了/不要说了/别播了/停一下/停止播报/暂停播报/安静」等，不匹配「先别继续/停下」；
  - 复述不覆盖原话：`recap` 回复用 `record=False` 不写账本；
  - 解释推荐不调远端模型、不编造食材；无 `used/missing/mins` 就诚实降级；
  - omni 文本只记录设备已展示的回答，不记录用户隐私原料（仅文本截断，账本内存上限 20 条）。

## Top 问题（按优先级，本轮已落地）

| P | 问题 | 证据 | 证据等级 | 假设 | 改法（本轮已落地） | 主指标 | 护栏 | 验收 |
|---|---|---|---|---|---|---|---|---|
| P1 | 没有跨模式对话账本，用户问「刚才说什么了」只能重复当前步骤或答不上来 | `kitchen/interaction.py:34-113`（新增）；旧 `CookSession` 无账本、UI 无 `voice_recap` | E2 | 可复述最近一句会显著降低“它没在听/它没记忆”的挫败，提升多轮继续率（SOTA 基线能力） | `DialogueLedger(max_items=20)` 线程安全记录；`CookSession / VoiceFlow / UI TTS / omni / 巡检` 统一写入；`recap` 不覆盖原话；`voice_recap` 事件带 `found/from_source` | 复述成功率；多轮继续率 | 空文本忽略；sink 返回 `False` 不记账；无记录时诚实说“还没说话”；不改做菜 `idx/done` | `test_cook_recap_returns_last_utterance_including_timer_without_advancing`、`test_voice_flow_recap_explain_stop_and_cook_memory`、`test_ui_recap_crosses_mode_and_keeps_original_memory` |
| P1 | 推荐是黑盒，用户问「为什么推荐这个」没有解释入口 | `kitchen/interaction.py:141-194`；`kitchen/cooking.py:276`；`kitchen/board_ui.py:2560-2585` | E2 | 确定性解释（用上了什么、还差什么、多久）比“这是推荐”更容易建立信任并促成开做 | `recommend()` 输出 `used`；`explain_recommendation` 只读确定性字段；UI 新增 `recipe_why` 事件与状态栏解释；VoiceFlow 返回 `intent="explain"` | 交互可解释率；推荐→开做 | 不调 LLM 编理由；缺字段诚实降级；不改推荐列表/已选菜/食材池 | `test_explain_recommendation_is_deterministic_and_honest`、`test_recommend_exposes_used_for_explanation`（实际测试名见验证节）、`test_ui_reason_request_explains_without_changing_pool_or_dish` |
| P1 | 用户说「别说了 / 停一下」无法清空待播队列，设备继续播报 | `kitchen/board_ui.py:1827-1836,2472-2491` | E2 | 用户可控的停止入口是语音交互安全感和掌控感底线；至少应让未播内容不再继续 | 新增 `_flush_spoken_queue()` 只清 **助手 TTS 队列** `voice_out_q`（不碰用户 ASR `voice_queue`）；可选 `sink.stop()` 钩子；屏上回「好，后面的先不播了。」；`voice_stop` 记录 `cleared/sink_stopped` | 停止控制触达率 | 不宣称能中断正在播放的音频（无 AEC/硬件 stop 时真实播放可能继续）；不误伤「先别继续/停下」；只给屏上反馈、不再 TTS | `test_stop_and_reason_request_precision`、`test_ui_stop_request_clears_pending_tts_and_calls_sink_stop` |
| P2 | 巡检告警 / omni 回答不进统一记忆，复述会漏掉安全播报 | `kitchen/board_ui.py:2062,2943`；`kitchen/interaction.py:115-139` | E2 | 安全播报复述比普通闲聊更重要；用户问“刚才说什么”应能复述最近告警 | `wrap_spoken_sink` 包装巡检 `voice_callout` 并在成功时记 `patrol_alert`；omni `kind=="text"` 记 `source="omni"` | 复述成功率（告警子集） | sink 返回 `False` 不记账；账本不落盘、不新增云端上传 | `test_wrap_spoken_sink_records_only_successful_alerts`、`test_dialogue_ledger_remembers_filters_and_caps` |
| P3 | 硬件同步播放无 stop，停止能力可能被误解为“已打断” | `kitchen/board.py::VoiceSink` 使用 `subprocess.run(["aplay", ...])`；`docs/EVAL.md` 明确无 AEC | E2 | 诚实标注边界比虚假宣称更能守住评审可信度 | 文档与事件字段明确区分队列清空 `cleared` 与 `sink_stopped`；只有 sink 提供可调用 `stop` 才置 True；默认 `aplay` sink 下为 False | 评审可信度 / 安全口径 | 不隐藏真实限制；不把队列停止写成声学 barge-in | 单元/UI 测试断言 `sink_stopped=False`（默认/无可调用 stop）与 True（带 StopableSink）两种路径 |

## 数据质量与实验有效性

- **事件 QA / 缺失与重复**：本轮新增事件 `voice_stop`（`text/source/cleared/sink_stopped`）、`voice_recap`（`text/source/found/from_source`）、`recipe_why`（`text/source/idx/dish`）；与原有 `voice_cook_cmd`、`voice_social` 等互斥路径已由测试覆盖。仍缺“曝光”事件与真实线上日志。
- **复述账本可靠性**：`DialogueLedger` 线程安全（`threading.Lock`），空文本忽略，`max_items=20` 防内存增长；`wrap_spoken_sink` 只记录 sink 返回非 `False` 的播报，避免播放失败后谎称“刚才说过”。但账本不持久化，进程重启即空，跨日记忆不在本轮承诺内。
- **条件成功率 vs 无条件成功率**：复述成功率应按“用户发出复述请求”为分母；交互可解释率按“推荐曝光后用户问为什么”为分母；当前只有触发事件，缺推荐曝光分母，不拿测试覆盖冒充用户提升。
- **SRM / Power / MDE**：无随机分流、无样本量计算；单台板端 + 家庭/演示样本不足，采用顺序上线 before/after；不宣称统计显著。
- **新奇效应 / 分群**：演示现场用户会更愿意尝试“为什么推荐”和“别说了”；下一轮需按 `source` / 演示/家庭分群。
- **声学 barge-in 未验证**：Mac 无 AEC，真实厨房噪声未测；`VoiceSink` 同步 `aplay` 无 stop。因此 `voice_stop.sink_stopped` 在真实 `aplay` 链路下预期为 `False`，仅队列被清空；这是诚实记录的已知限制，不是隐藏缺陷。

## 实验计划

- **A / B**：A = 本轮前（无统一账本、无解释推荐、无停止播报）；B = 本轮后（`interaction.py` 内核 + 状态机/UI 接线）。本轮为低风险打包上线，**不宣称单触点因果**；下一轮一次只动一个变量（例如只启用「为什么推荐」入口）。
- **分流**：顺序时间分段 before/after，记录版本、渠道、演示/家庭来源；不做随机分流。
- **观察周期与样本**：14 天或 ≥20 次会话（≥5 次推荐曝光、≥5 次多轮语音、≥3 次叫停尝试）；先建基线再估 MDE。
- **成功阈值 / 护栏**：方向性成功 = 推荐后用户继续选菜/开做比例提升、复述后用户继续对话比例提升、叫停后无新增播报堆积/用户继续下达指令比例提升；护栏 = 安全事实保留 100%、`warn/unknown` 零“一切正常”、复述不伪造没说过的话、停止不误伤做菜指令、异常类名不出现在屏上、不宣称未验证的声学打断。

## 埋点计划

| 事件 | 触发 | 属性 | 用途 |
|---|---|---|---|
| `voice_recap`（本轮已实现） | 用户说「刚才说什么」且命中复述 | `text`, `source`, `found`, `from_source` | 复述成功率；区分做菜/模式/omni/巡检来源 |
| `recipe_why`（本轮已实现） | 推荐态用户问「为什么推荐」 | `text`, `source`, `idx`, `dish` | 交互可解释率；推荐→开做转化分析 |
| `voice_stop`（本轮已实现） | 用户说「别说了/停一下」等 | `text`, `source`, `cleared`, `sink_stopped` | 停止控制触达率；真实硬件中断能力对比（预期 `sink_stopped=False`） |
| `recipe_why_shown`（计划） | 解释推荐真正上屏/播报成功 | `dish`, `used_count`, `missing_count`, `via`（screen/voice） | 可解释曝光分母 |
| `recap_requested`（计划） | 识别到复述意图但账本为空 | `source`, `context` | 识别“用户以为说过但账本没有”的失败模式 |
| `return_visit`（上一轮计划） | 跨自然日再次进入主界面/菜谱 | `days_since_last`, `page`, `via` | D1/D7 回访 |

## 本轮验证

- 新测试：`tests/test_cro_sota_interaction.py` → **12 passed**（0.61s）。
  - 覆盖：账本容量/过滤/实例隔离、复述/停止/原因识别精度、确定性解释与降级、推荐 `used` 字段、巡检 sink 记账、做菜计时/步骤复述且不推进、VoiceFlow 复述/解释/停止/做菜共享记忆、UI 跨模式复述不覆盖、UI 解释推荐不改食材池/菜、UI 停止清队列+调用 sink.stop、正常按钮流程回归。
- 全量默认 mimic 回归：`/opt/homebrew/opt/python@3.12/bin/python3.12 -m pytest tests/ -q` → **1187 passed, 25 skipped**（2026-12-22，83.00s）。
- 环境说明：默认全 mimic（不调用远端模型）；运行输出确认自动释放本轮临时拉起的 `voice` 服务，`vlm` 为复用本机服务。
- 回归重点：`recommend()` 新增 `used` 字段后旧断言全绿；`CookSession` 新关键字参数 `ledger=None` 向后兼容；`VoiceFlow` / `board_ui` 新增分支未破坏原有社交/安全/语音识别测试。

## 下一步（7 天 / 30 天）

- **7 天**：补 `recipe_why_shown` / `recap_requested` / 推荐曝光埋点；在真机走一遍「推荐→为什么→选菜→下一步→刚才说什么→别说了→继续下一步」多轮链路并保存 `ui_events.jsonl` 证据；验证默认 `aplay` sink 下 `voice_stop.sink_stopped=False` 的诚实口径，评估是否需要为 `VoiceSink` 增加可中断播放实现（需硬件/进程级 kill 设计，不能只靠队列清空）。
- **30 天**：回填 `L_CRO` 实际值；评估是否把 `DialogueLedger` 做成带 TTL 的轻量持久化（跨重启复述，需隐私评估）；在具备 AEC 的硬件上验证真实声学 barge-in 后再更新 SOTA 基线声明；若复述/解释用户无感，分别迭代为“刚才说的是 X，要我再播一遍吗？”二选一确认与“为什么推荐 X：缺 1 样食材，换 Y 更省时”的对比解释。