# CRO Audit — 松果CAM KitchenAgent · SOTA 对话修复 **Inside-Out**（2026-12-22 第四轮）

- 日期：2026-12-22
- 范围：交互/澄清内核 → 做菜与推荐状态机（`CookSession` / `VoiceFlow`）→ 板端 UI 语音入口
- 方法：CRO-AUDIT 8 步（Context / Record / Observe / Audit / Uncertainty / Decision / Implement / Test）
- 与前几轮关系：
  - 第一轮 `CRO-AUDIT-2026-12-22-SOCIAL.md`：表层社交触点补温度；
  - 第二轮 `CRO-AUDIT-2026-12-22-SOCIAL-INSIDE-OUT.md`：关系内核（时段问候 / 感谢 / 修复 / 审计记忆 / 体面失败）；
  - 第三轮 `CRO-AUDIT-2026-12-22-SOTA-INTERACTION-INSIDE-OUT.md`：多轮复述账本 / 可解释推荐 / 停止排队播报；
  - 本轮：补齐 SOTA 语音 Agent 的**对话澄清与纠正（clarification & repair）**——问选项不等于下单、能对比、能回退、能回到食材核对且不丢做菜会话。
- 基准：无真实用户漏斗/留存数据；`L_CRO` 不编造。

## 结论

- 当前阶段：冷启动（竞赛演示 + 家庭试用期），主路径可跑通，真实用户基线未知。
- `L_CRO`（raw / 归一化）与区间：**N/A（不可计算）**。缺真实埋点，未知项不当作 0 损失；本轮补的是「说错/问细节/想返回时，交互不误解、不丢状态」的对话修复基础设施。
- GATE：**PASS**（不误把问句当开做指令、回退不破坏安全状态机、不伪造菜品数据/口味评价、做菜中不静默切走会话、异常类名不暴露给用户）。
- 最大加权损失分项（定性）：**Activation / Experience / Retention**，核心是“想先问清楚却直接被下单 / 说错一步只能重来 / 改食材只能离屏查找按钮”：
  1. 推荐后用户问「第二个怎么样 / 第二道要多久」，旧逻辑可能按“第二个”直接开做或当闲聊忽略；
  2. 「为什么推荐第二个」只能解释当前默认项，不能解释被问的选项，也无法对比两道菜；
  3. 做菜中喊「上一步 / 退回上一步 / 说错了」只会得到未知指令，不能真正回退；
  4. 推荐后说「改食材 / 返回上一步」掉进“没听出食材”的未知分支，只能找屏幕按钮。
- 本轮先做什么（已落地）：
  1. 扩展 `kitchen/interaction.py` 交互内核：选项序号抽取 `option_indices`、选项问句识别 `is_option_inquiry`、对比问句识别 `is_compare_request`、确定性 `describe_option` / `compare_options`、回退识别 `is_undo_request`、步骤查询识别 `is_prev_step_question`、改食材回退识别 `is_pool_edit_request`；
  2. `CookSession` 支持 `undo`（真正回退一步并按墙钟重挂后续计时）与 `prev_info`（「上一步是什么」只查询，不改 `idx/done`）；`parse_command` 区分动作与问句，ASR 复读防抖仍生效；
  3. `VoiceFlow` 支持选项问答 / 对比 / 指定选项解释，以及推荐态“改食材/回退上一页”主动清空推荐回 idle；做菜中改食材被明确告知不切走；
  4. 板端 `_handle_recipe_voice` 接线：选项问答/对比绝不改推荐/食材池/会话，指定选项解释按 `idx` 取值，推荐态「改食材/上一步」回食材核对页（保留池内容），做菜中「改食材」只提示不丢进度；新增 `recipe_option_info` / `recipe_compare` / `voice_edit_pool` 事件，`voice_cook_cmd` 增加 `undo/prev_info/recap` 字段。
- 预期主指标变化：**澄清误下单率**（问选项细节后被直接开做的比例）、**回退修复成功率**（说「上一步/改食材」后成功回到目标状态的比例）从“无入口/未知”进入可测；**状态保持率**（做菜中改食材请求不丢失当前步骤与计时的比例）可观测。
- 基线状态：**未知**（仍需真实 7–14 天埋点建立基线）。

## SOTA 对话修复对照（本轮范围）

| 能力 | 常见 SOTA 语音 Agent 基线 | 本轮之前 | 本轮实现 | 证据等级 | 诚实边界 |
|---|---|---|---|---|---|
| 选项澄清不误下单 | 问“第二个怎么样”只回答信息，不执行 | 推荐态只识别选菜/换菜/拒绝/开做；问细节可能误开做或被当闲聊 | `is_option_inquiry` + `describe_option`；UI/VoiceFlow 在选菜前拦截；带序号/指示问句都支持 | E2 | 只答确定性字段（耗时/步数/used/missing）；缺字段不编造，不评价口味/健康 |
| 选项对比 | 能对比两道菜的耗时/食材缺口 | 无对比入口 | `is_compare_request` + `compare_options`，按 mins / missing 数给出“更快/更齐全”确定性结论 | E2 | 最多 3 道；无数据不下结论；不引入 LLM 自由发挥 |
| 指定选项解释 | 「为什么推荐第二个」解释第二个 | `explain_recommendation` 只看 `ui.dish_idx` / `_offer_idx` | `option_indices` 抽取目标选项；越界回“只有 N 道菜”，不误开做 | E2 | 越界不下单；字段缺失时沿用诚实降级 |
| 步骤回退（纠正） | 说「上一步/说错了」回退一步 | 无回退入口，仅 unknown 回复 | `CookSession.undo()` 回退一步 / 完成后回退重做最后一步；回退时清理后续 `timers` 的 `_fired/_armed_at`，重做从当刻计满 | E2 | 第 1 步再回退不倒退，给出路；重复口令按 1.2s 防抖只退一次；回退不改安全状态机 |
| 步骤查询 vs 回退 | 「上一步是什么」不改状态 | 无区分 | `is_prev_step_question` → `prev_info`，只回答上一步/最后一步；UI 状态栏显示答案而非被步骤状态覆盖 | E2 | 未开始/第 1 步/完成后都有诚实回答 |
| 返回食材核对 | 推荐后说「改食材/返回上一步」回核对页 | 「改食材」只能点按钮；语音落入“没听出食材” | UI 推荐态 → `begin_pool_edit()` + `pool_edit(via=voice)`；VoiceFlow choosing → idle；做菜中拦下，不丢会话 | E2 | 回到核对页保留池与来源；做菜中不静默取消，提示「先做完或结束再改」 |

## Inside-Out 分层（本轮架构）

| 层 | 位置 | 负责什么 | 外显出口 |
|---|---|---|---|
| L0 澄清/纠正内核 | `kitchen/interaction.py:216-471` | `is_pool_edit_request:216`、`is_undo_request:234`、`is_prev_step_question:252`、`option_indices:283`、`is_option_inquiry:317`、`is_compare_request:342`、`describe_option:386`、`compare_options:408` | 纯函数、无硬件依赖；被 L1/L2 统一调用 |
| L1 对话状态机 | `kitchen/cooking.py:748,773,1201`；`kitchen/voice_flow.py:396,419,426,438,514,549` | `CookSession.previous_step()` / `undo()`；`parse_command` 区分 `undo/prev_info`；`VoiceFlow._back_to_pool` / 选项问答 / 对比 / 指定选项解释；回退重挂计时 | 做菜会话状态、VoiceFlow 结果 dict |
| L2 板端外显 | `kitchen/board_ui.py:2411,2513-2615,2674-2730` | `_sync_cook_ui` 保留 `prev_info` 答案；做菜中“改食材”守卫；非做菜态回退；选项问答/对比/指定理由；`recipe_option_info` / `recipe_compare` / `voice_edit_pool` 事件 | 状态栏、TTS 队列、`ui_events.jsonl` |
| L3 外部触点 | 不新增页面/不替换硬件链路 | 沿用既有 TTS/屏幕/巡检边界；本轮不改变安全与音频硬件契约 | — |

## 漏斗快照

| 阶段 | 指标 | 当前值 | 证据 | 问题（本轮对应） |
|---|---|---:|---|---|
| 到达 / 首屏 | 推荐态问选项细节时是否先回答再开做 | 未知；实现覆盖 UI + VoiceFlow 双入口（E2） | `interaction.py:317`；`board_ui.py:2674-2730`；`voice_flow.py:419-436` | 旧行为可能把“第二个怎么样”按“第二个”直接开做 |
| Activation / 决策 | 用户问「哪个快/有什么区别」能得到确定性对比 | 未知；实现覆盖对比路径与“更快/更齐全”结论（E2） | `interaction.py:408`；`tests/test_cro_sota_interaction_round4.py` | 之前无对比入口，用户只能自己猜 |
| Engagement / 做菜 | 说错一步后能回退并继续，重复 ASR 不连退 | 未知；实现覆盖步骤防抖 + 后续计时重挂（E2） | `cooking.py:748-806`；`voice_flow.py:549`；`board_ui.py:2411` | 之前 unknown 无法回退；回退后旧计时可能沉默 |
| Engagement / 控制 | 推荐后语音「改食材/返回上一步」回到核对页 | 未知；实现覆盖 `pool_edit` 事件与状态转换（E2） | `board_ui.py:2582-2615`；`voice_flow.py:396-417` | 之前只能点屏幕按钮，语音掉落“没听出食材” |
| Retention / 连续性 | 做菜中请求改食材不丢步骤与计时 | 未知；实现覆盖做菜中守卫（E2） | `board_ui.py:2513-2529`；`voice_flow.py:406-410` | 之前若按回退处理会静默丢弃做菜会话（本轮显式保护） |
| Conversion / Referral / Reactivation | 变现 / 分享 / 外部召回 | N/A（本阶段无付费/不做强制分享/外部召回归 VIO） | CRO 边界 | 不强行加社交分享，不打扰 |

## Loss Breakdown

无付费/分享/外部召回：`conv/ref/react` 记 N/A 并重归一化权重；实际值未知，不能当 0 损失。

| 分项 | 目标 T | 实际 x | 损失 L | 权重 w | w×L | 证据等级 |
|---|---:|---:|---:|---:|---:|---|
| Activation | 问选项细节不误下单；1 轮内得到对比/细节答案 | 未知（代码覆盖：UI/VoiceFlow 拦截 + 确定性作答） | 未知 | 0.375 | N/A | E2 |
| Retention | 说错能回退、改食材能回核对且不丢会话 | 未知（代码覆盖：undo + pool edit + 做菜守卫） | 未知 | 0.375 | N/A | E2 |
| Experience | 澄清/回退路径状态可见、不产生重复语音/错误状态 | 用户实测未知；测试覆盖 14 例全绿 | N/A | 0.25 | N/A | E2 |
| Conversion | N/A（无付费） | N/A | N/A | N/A | N/A | — |
| Referral | N/A（不做强制分享） | N/A | N/A | N/A | N/A | — |
| Reactivation | N/A（外部召回归 VIO） | N/A | N/A | N/A | N/A | — |
| **合计** | | | | 1.00 | **N/A（基线未知，不编造）** | |

## IA 与主页面检查

- **首屏 5 秒定位**：不新增页面或弹窗；选项细节/对比/指定理由全部复用 `ui.recipe_status` 状态栏 + 既有语音通道，不抢主 CTA「开始教学」。
- **核心入口首屏可见**：推荐态按钮布局不变；「改食材」语音回退等价于点按钮 `begin_pool_edit()`，不增加新导航层级。
- **命名 / 分类 / 层级**：澄清/纠正语义统一收口到 `interaction.py`，UI 与 VoiceFlow 不再各自造词；`is_option_inquiry` 与选菜（裸「第二个」）严格区分，`is_undo_request` 与 `is_prev_step_question` 严格区分。
- **约束与边界**：
  - 问句不产生状态副作用：选项问答/对比/理由均不修改 `ui.dishes`、`ui.dish_idx`、`ui.cook`、食材池；
  - 回退不破坏防抖：`undo` 走既有 `_last_cmd` 防抖，ASR 连喊两次「上一步」只退一步；
  - 回退计时正确性：回退到目标步后清除其后步骤计时的 `_fired/_armed_at`，再次「下一步」从当刻重新计满；
  - 做菜中「改食材」不静默弃单：只提示不改变会话；完成/结束后再改；
  - 无安全/口味编造：对比只基于 `mins/missing/used/steps`，缺字段不编造；不改安全唤醒词/告警分级。

## Top 问题（按优先级，本轮已落地）

| P | 问题 | 证据 | 证据等级 | 假设 | 改法（本轮已落地） | 主指标 | 护栏 | 验收 |
|---|---|---|---|---|---|---|---|---|
| P1 | 推荐态问「第二个怎么样/第二道要多久」可能被当成选第二个直接开做，或当闲聊丢弃 | `interaction.py:283,317,386`；`board_ui.py:2674-2730`；`voice_flow.py:419-436` | E2 | 用户在决策前先问细节是高频行为；误下单会直接破坏“用户可控”和信任（Nielsen #3） | 选菜前拦截 `is_option_inquiry`；支持序号与指示问句；`describe_option` 只答确定性字段；越界回“只有 N 道菜” | 澄清误下单率；选项问答触达率 | 不修改推荐/食材池/会话；只在 confirmed 推荐态生效；裸「第二个」仍选菜 | `test_option_and_compare_recognition_precision`、`test_voiceflow_option_questions_do_not_start_cooking`、`test_ui_option_questions_and_compare_never_start_cooking` |
| P1 | 做菜说错步只能重来；「上一步是什么」与「上一步」无法区分 | `cooking.py:748-806,1201`；`board_ui.py:2411,2545`；`voice_flow.py:549` | E2 | 允许回退并保持计时正确，能减少中途放弃与重复开火（Task Success/Experience） | `CookSession.undo()` 回退一步 / 完成后重做最后一步；`previous_step()` 只查询不改状态；回退清理后续计时锚点；`parse_command` 区分 `undo/prev_info`；UI 保留查询答案上屏 | 回退修复成功率；做菜完成率 | ASR 重复只退一次；第 1 步不倒退；不改安全状态机；`prev_info` 不动 `idx/done` | `test_parse_command_distinguishes_undo_and_prev_info`、`test_cook_query_does_not_move_and_undo_rolls_back_with_debounce`、`test_cook_undo_rearms_timer_from_now_and_prev_info_after_done`、`test_ui_prev_info_and_undo_while_cooking` |
| P1 | 推荐后「改食材/返回上一步」只能点屏幕按钮，语音会被当未知或“没听出食材” | `interaction.py:216`；`board_ui.py:2582-2615`；`voice_flow.py:396-417` | E2 | 语音是双手占用场景的主入口；回退路径必须与按钮等价（多通道一致） | `is_pool_edit_request` + 非做菜 `is_undo_request` → `begin_pool_edit()`，保留池与来源；VOICE Flow 清推荐回 idle；新增 `pool_edit(via=voice)` / `voice_edit_pool` 事件 | 语音回退成功率 | 不修改池内容；做菜中不静默切走（guard）；空池/已在核对页给诚实提示 | `test_undo_vs_question_and_pool_edit_precision`、`test_voiceflow_undo_prev_info_and_pool_back`、`test_ui_pool_edit_and_undo_from_recommendation`、`test_ui_pool_edit_during_cooking_does_not_drop_session` |
| P2 | 「为什么推荐第二个」只能解释当前默认项，用户无法对比两道候选 | `interaction.py:283,342,408`；`voice_flow.py:419,438`；`board_ui.py:2674-2730` | E2 | 能按指定选项解释/对比，能降低“推荐是黑盒”的疑虑并加快开做决策 | `option_indices` 抽取目标序号；解释与对比使用指定选项；越界诚实提示；`recipe_compare` / `recipe_option_info` 事件记录 `idx/indices` | 交互可解释率；推荐→开做 | 最多对比 3 道；只用确定性字段；不评价口味/健康/功效；问句不开做 | `test_describe_option_and_compare_are_deterministic_and_honest`、`test_ui_reason_about_specific_option` |

## 数据质量与实验有效性

- **事件 QA / 缺失与重复**：本轮新增/扩展事件：
  - `recipe_option_info`（`text/source/idx/dish`，越界带 `out_of_range=True`）；
  - `recipe_compare`（`text/source/indices/count`）；
  - `voice_edit_pool`（`text/source/changed/reason`，原因区分 `empty_pool` / `already_pool_confirm` / `cooking`）；
  - `pool_edit` 在语音回退时带 `via="voice"`、`undo` 布尔；
  - `voice_cook_cmd` 增加 `undo/prev_info/recap/empty` 字段。
  - 测试断言了问句路径不出现 `voice_select`/`recipe_start`，做菜中 `voice_edit_pool` 不改变 `cook.idx` 与池。
- **条件成功率 vs 无条件成功率**：澄清误下单率分母应为「推荐态且用户问选项细节」的回合；回退成功率分母为「发出回退口令」的回合。当前只有触发/结果事件，仍缺推荐曝光与“用户问句原本会被误下单”的反事实数据；不拿单测覆盖冒充线上效果。
- **SRM / Power / MDE**：无随机分流、无样本量计算；单台板端 + 演示/家庭样本不足，采用顺序上线 before/after；不宣称统计显著。
- **新奇效应 / 分群异质性**：演示观众会故意尝试“上一步/改食材/第二个怎么样”等压力测试；下一轮按 `source`（ambient/manual/演示）分群记录。
- **边界诚实**：本轮没有改变真实声学 barge-in/硬件 AEC 边界；`voice_stop.sink_stopped` 预期仍为 False（沿用第三轮诚实口径）；回退只重新挂计时锚点，不重放已过去的真实厨房物理过程。

## 实验计划

- **A / B**：A = 本轮前（选项问句可能误下单、无 undo、语音改食材落未知）；B = 本轮后（澄清/对比/回退/改食材全链路）。本轮为低风险打包上线，不宣称单触点因果；下一轮一次只动一个变量（例如只开放「第二个怎么样」问句拦截）。
- **分流**：顺序时间分段 before/after，记录版本、渠道、演示/家庭来源；不做随机分流。
- **观察周期与样本**：14 天或 ≥20 次会话（≥5 次推荐态问句、≥5 次做菜中回退、≥3 次语音改食材）；先建基线再估 MDE。
- **成功阈值 / 护栏**：
  - 方向性成功 = 推荐态问细节后继续选菜/开做比例提升；回退后继续完成比例提升；语音改食材后重确认/重推荐比例提升；
  - 护栏 = 问句零误开做、回退不丢步骤/计时、做菜中改食材不静默弃单、安全事实保留 100%、异常类名不上屏、不宣称未验证的声学能力。

## 埋点计划

| 事件 | 触发 | 属性 | 用途 |
|---|---|---|---|
| `recipe_option_info`（本轮已实现） | 推荐态问某道菜细节 | `text`, `source`, `idx`, `dish`, `out_of_range` | 选项澄清触达率；误下单防护 QA |
| `recipe_compare`（本轮已实现） | 推荐态问“哪个快/有什么区别” | `text`, `source`, `indices`, `count` | 对比使用率；决策辅助效果 |
| `voice_edit_pool`（本轮已实现） | 语音改食材被拦下（空池/已在核对页/做菜中） | `text`, `source`, `changed`, `reason` | 回退失败模式诊断；做菜中打断保护 |
| `pool_edit`（本轮已扩展） | 语音“改食材/上一步”真正回核对页 | `via="voice"`, `undo`, `items`, `source`, `text` | 语音回退成功率；与按钮入口对比 |
| `voice_cook_cmd`（本轮已扩展） | 做菜语音命令 | `undo`, `prev_info`, `recap`, `empty`, `idx`, `deduped` | 回退/查询动作分布；防抖有效性 |
| `recipe_question_impression`（计划） | 推荐态每次曝光时记录可问提示曝光 | `dish_count`, `layout_version` | 作为问句发生率分母 |
| `undo_after_redo`（计划） | 回退后再次“下一步”完成重做 | `reason`, `step`, `via` | 回退修复成功率闭环 |

## 本轮验证

- 新测试：`tests/test_cro_sota_interaction_round4.py` → **14 passed**（0.52s）。
  - 覆盖：选项/对比/回退/查询/改食材识别精度、确定性解释与对比及缺字段降级、`parse_command` 区分 undo/prev_info/否定、CookSession 查询不改状态、回退 + 防抖只退一次、第 1 步边界、完成后回退复活、重挂计时从当刻计满、VoiceFlow 选项问答不误开做/对比/指定选项解释/回退/做菜中改食材守卫、UI 选项问句与对比不产生 `voice_select`/`recipe_start`、指定选项理由、推荐态改食材/上一步回核对、做菜中改食材不丢会话、餐前上一步问句诚实回答。
- 全量默认 mimic 回归：`/opt/homebrew/opt/python@3.12/bin/python3.12 -m pytest tests/ -q` → **1210 passed, 25 skipped**（2026-12-22，88.19s）。
- 运行输出确认全 mimic 智能计划；本轮用例未调用远端模型，`voice` 服务自动释放，`vlm` 复用本机服务。

## 下一步（7 天 / 30 天）

- **7 天**：补 `recipe_question_impression` / `undo_after_redo` 曝光分母埋点；真机走一遍「推荐 → 第二个怎么样 → 第一个和第二个哪个快 → 为什么推荐第二个 → 改食材 → 回退 → 重新确认 → 第二个 → 下一步 → 上一步是什么 → 上一步 → 下一步」链路并保存 `ui_events.jsonl`；回归真实厨房噪声下「上一步/改食材」识别稳定性（若 ASR 听错，记录误识别样本扩词）。
- **30 天**：回填 `L_CRO` 实际值；评估回退后的计时/进度与 `CookSession.to_dict/restore` 快照一致性（当前 undo 后重启恢复仅保存 idx/done/fired，重挂锚点不持久化，属于已知边界）；评估把选项对比扩展为“预算/忌口/人数”维度时是否需要新增确定性字段（仍禁止 LLM 编造）；若用户仍不常用澄清能力，可在推荐态用既有高对比提示条补一句可发现性提示（不新增弹窗、不抢主 CTA）。