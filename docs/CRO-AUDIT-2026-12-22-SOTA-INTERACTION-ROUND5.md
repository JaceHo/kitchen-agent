# CRO Audit — 松果CAM KitchenAgent · SOTA 交互 **Inside-Out**（2026-12-22 第五轮）

- 日期：2026-12-22
- 范围：偏好/忌口记忆内核 → 推荐与语音状态机（`cooking` / `VoiceFlow`）→ 板端 UI 语音入口与推荐过滤
- 方法：CRO-AUDIT 8 步（Context / Record / Observe / Audit / Uncertainty / Decision / Implement / Test）
- 与前几轮关系：
  - 第一轮 `CRO-AUDIT-2026-12-22-SOCIAL.md`：表层社交触点补温度；
  - 第二轮 `CRO-AUDIT-2026-12-22-SOCIAL-INSIDE-OUT.md`：关系内核（问候 / 感谢 / 修复 / 记忆 / 体面失败）；
  - 第三轮 `CRO-AUDIT-2026-12-22-SOTA-INTERACTION-INSIDE-OUT.md`：对话账本 / 可解释推荐 / 停止播报；
  - 第四轮 `CRO-AUDIT-2026-12-22-SOTA-INTERACTION-ROUND4.md`：选项澄清与对比 / 步骤回退 / 改食材回退；
  - 本轮：补齐 SOTA 语音 Agent 的**跨轮约束记忆与透明控制（preference memory & user control）**——用户不用每次重复「我不吃辣 / 对花生过敏」，系统记住并在后续推荐自动避开；能查询、单项清除、全部清除，对无法标注的忌口如实说“没标、不乱记”。
- 基准：无真实用户漏斗/留存数据；`L_CRO` 不编造。

## 结论

- 当前阶段：冷启动（竞赛演示 + 家庭试用期），主路径可跑通，真实用户基线未知。
- `L_CRO`（raw / 归一化）与区间：**N/A（不可计算）**。缺真实埋点，未知项不当作 0 损失；本轮补的是“说过一次就能被记住并被遵守”的个性化交互基础设施。
- GATE：**PASS**（不误吞否定选项/退出语/停止播报；不编造菜谱标签；不可标注忌口如实拒记；过敏提示不替代过敏原核验；做菜中不静默中断会话；食材核对页“不要 X”仍走原移池流程）。
- 最大加权损失分项（定性）：**Activation / Experience / Retention**，核心是“每次都要重新解释忌口 / 推荐出带忌口的菜只能反复换菜 / 用户无法检查或清除系统记下的偏好”：
  1. 旧版 `recommend(avoid_tags=...)` 与 `CookSession(servings=...)` 已有底层能力，但语音/UI 没有任何忌口录入与跨轮记忆入口；
  2. 用户推荐后说「我不吃辣 / 别做辣的」，旧逻辑会落入未知/拒选分支，下一轮推荐仍出现辣菜；
  3. 用户说「对花生过敏 / 不要放香菜」，旧逻辑不记录也不过滤；
  4. 用户无法问「我忌口什么」、也无法说「我可以吃辣了 / 不忌口了」来收回偏好。
- 本轮先做什么（已落地）：
  1. 扩展 `kitchen/interaction.py` 为偏好内核：`parse_preference_statement`（设置/查询/单项清除/全部清除/不可标注）、`PreferenceMemory`（线程安全合并、状态快照、`filters()`、`conflicts()`、`filter_dishes()`）、`dish_has_ingredient()`（菜名/needs/步骤文本保守匹配）；
  2. `kitchen/cooking.py`：公开 `normalize_ingredient()` / `known_ingredients()`；`recommend()` 与 `recommend_or_tell()` 新增 `avoid_ingredients`，支持标签过滤 + 食材保守过滤；全被忌口排掉时兜底话术明确“按现在忌口避开 X 后”，不假装库存里没菜；
  3. `kitchen/voice_flow.py`：每个会话持有 `PreferenceMemory`，`_start` 自动带 `avoid_tags` / `avoid_ingredients`；`handle` 在选菜/做菜前接管偏好语句，推荐态即时过滤并提示，全部被排掉时用最近食材池按新忌口重算；做菜中只记下并提醒当前菜冲突，不静默中断；解释推荐附“已按你的忌口避开…”；
  4. `kitchen/board_ui.py`：`KitchenUI` 持有 `PreferenceMemory`，`_recommend` 默认带忌口过滤（注入的 `recommend_fn` 也会后过滤）；`_handle_recipe_voice` 在推荐态即时移除冲突菜（保留当前菜下标/菜池），全部被排掉时自动按当前池重算；做菜态只提醒不丢 `CookSession`；食材确认页的「不要西红柿」仍交给旧移池流程不抢话；新增 `voice_preference` 事件与 `preference` 审计记录。
- 预期主指标变化：**忌口约束命中率**（已表达忌口后推荐仍含禁忌菜的比例）、**重复解释率**（同会话重复说明同一忌口的比例）、**偏好控制成功率**（查询/清除忌口后行为符合预期）从“无入口/不可测”进入可测。
- 基线状态：**未知**（仍需真实 7–14 天埋点建立基线）。

## SOTA 交互对照（本轮范围）

| 能力 | 常见 SOTA 语音 Agent 基线 | 本轮之前 | 本轮实现 | 证据等级 | 诚实边界 |
|---|---|---|---|---|---|
| 跨轮偏好记忆 | 记住用户明确说过的饮食约束并跨轮生效 | 底层有 `avoid_tags` / `servings` 参数，但无语音/UI 录入与记忆 | `PreferenceMemory` + `parse_preference_statement`；UI/VoiceFlow 共用；支持「不吃辣/别做辣的/对花生过敏/不要放香菜/鸡蛋和虾」 | E2 | 会话级记忆，不持久化到磁盘；重启/换会话需重说（见 30 天计划） |
| 推荐自动应用忌口 | 下次推荐不再出现禁忌菜，并说明已应用 | 只有程序调用方能传 `avoid_tags` | `recommend(..., avoid_tags, avoid_ingredients)`；VoiceFlow `_start` 与 UI `_recommend` 自动带 filters；标签 + 菜名/needs/步骤保守过滤 | E2 | 菜谱库未标隐藏调料/交叉污染无法推断；过敏原不能只靠菜谱文本保证，回复明确提示继续核对配料表 |
| 推荐态即时纠正 | 用户临时说忌口，当前候选立即更新 | 会被拒选/未知吞掉，界面仍显示冲突菜 | 推荐态即时过滤 `ui.dishes` / `flow.dishes`，提示“已避开 N 道”；全部排掉时自动按当前食材池重算并播报 | E2 | 仅在 confirmed 推荐态过滤；不修改食材池；清除忌口后提示可重算（不偷偷扩大候选） |
| 偏好查询与清除（用户控制） | 用户可问“我忌口什么”、可单项/全部收回 | 无 | 查询返回当前列表；支持「我可以吃辣了 / 不用避花生了 / 取消忌口虾 / 不忌口了 / 把忌口都取消」；清不存在项如实说 | E2 | 清空全部需明确口令；不误把「取消忌口虾」当清空全部 |
| 歧义/安全交错保护 | 否定选项、退出、停止播报不被偏好解析抢走 | 不适用 | 选项拒绝「不吃第一个」、菜品拒绝「别做西红柿炒鸡蛋」、退出「不做了/不做饭」、停止「别说了」、做菜中「先别继续」全部不误吞；食材核对页「不要西红柿」仍移池 | E2 | 仅对明确忌口模式生效；“不要/别”单独出现时要求后接已知标签/食材，否则交回原状态机 |
| 不可标注忌口诚实降级 | 不知道就说不知道，不乱记 | 旧逻辑无此路径 | 「我不吃发物」→ unsupported，回复“菜谱库没标「发物」，先不乱记”，不写入记忆 | E2 | 取决于 `known_ingredients` 词表；未列入的食材会走不可标注而非猜测 |

## Inside-Out 分层（本轮架构）

| 层 | 位置 | 负责什么 | 外显出口 |
|---|---|---|---|
| L0 偏好内核 | `kitchen/interaction.py:640,756,774,830,920` | `parse_preference_statement:640`、`dish_has_ingredient:756`、`PreferenceMemory:774`、`apply:830`、`conflicts:920`；合并/查询/清除/不可标注；过敏提示 | 纯 Python、线程安全、无硬件依赖；被 L1/L2 统一调用 |
| L1 推荐与编排 | `kitchen/cooking.py:236,241,266,1292`；`kitchen/voice_flow.py:327,527` | `normalize_ingredient:236` / `known_ingredients:241`；`recommend:266` / `recommend_or_tell:1292` 支持 `avoid_ingredients`；`VoiceFlow` 持有 `preferences:327`，`handle` 偏好拦截与推荐态过滤 `:527` | 推荐结果、VoiceFlow 结果 dict |
| L2 板端外显 | `kitchen/board_ui.py:164,2116,2532-2615,2765` | `KitchenUI.preferences:164`；`_recommend:2116` 带忌口过滤；`_handle_recipe_voice` 偏好块 `:2532-2615`（即时过滤/全排重算/做菜提醒/不抢移池）；解释追加忌口说明 `:2765`；`voice_preference` 事件 + `preference` 审计 | 状态栏、TTS 队列、`ui_events.jsonl`、`audit.jsonl` |
| L3 外部触点 | 不新增页面/不替换硬件链路 | 沿用既有 TTS/屏幕/巡检边界；不改安全状态机与硬件契约 | — |

## 漏斗快照

| 阶段 | 指标 | 当前值 | 证据 | 问题（本轮对应） |
|---|---|---:|---|---|
| 到达 / 首屏 | 说一次「我不吃辣」后，后续推荐是否稳定避开辣 | 未知；实现覆盖 UI + VoiceFlow 双入口与重算（E2） | `interaction.py:830`；`cooking.py:266`；`voice_flow.py:527`；`board_ui.py:2532-2615` | 旧版只能每次人工换菜或找按钮 |
| Activation / 决策 | 偏好是否能即时反映到当前候选，而不是只影响下次 | 未知；实现覆盖推荐态即时过滤 + 全排重算（E2） | `voice_flow.py:530+`；`board_ui.py:2548+`；`tests/test_cro_sota_preferences_round5.py` | 旧版无偏好入口；说出忌口被当拒选/未知 |
| Engagement / 做菜 | 做菜中表达新忌口，不丢步骤/计时且提示当前菜冲突 | 未知；实现覆盖做菜态冲突提醒 + 会话保持（E2） | `voice_flow.py:535-545`；`board_ui.py:2568-2575` | 旧版若按拒选/回退处理可能打断做菜 |
| Engagement / 控制 | 查询/单项清除/全部清除偏好后行为符合预期 | 未知；实现覆盖 `query` / `clear all` / `clear specific`（E2） | `interaction.py:640,830`；`tests/test_cro_sota_preferences_round5.py` | 旧版用户无法知道系统记了什么、也无法收回 |
| Retention / 连续性 | 偏好会话级记忆减少重复解释；跨重启暂不持久化 | 未知；仅验证会话内连续（E2） | `interaction.py:774`；诚实边界见下 | 重启需重说，已列入 30 天计划 |
| Conversion / Referral / Reactivation | 变现 / 分享 / 外部召回 | N/A（本阶段无付费/不做强制分享/外部召回归 VIO） | CRO 边界 | 不强行加社交分享，不打扰 |

## Loss Breakdown

无付费/分享/外部召回：`conv/ref/react` 记 N/A 并重归一化权重；实际值未知，不能当 0 损失。

| 分项 | 目标 T | 实际 x | 损失 L | 权重 w | w×L | 证据等级 |
|---|---:|---:|---:|---:|---:|---|
| Activation | 说一次忌口后，下一次推荐不再出现禁忌菜 | 未知（代码覆盖：内核+推荐+VoiceFlow+UI，51 例测试全绿） | 未知 | 0.375 | N/A | E2 |
| Retention | 用户不必重复解释；可查询/清除；做菜中不丢会话 | 未知（代码覆盖：会话级记忆 + 冲突提醒 + 控制口令） | 未知 | 0.375 | N/A | E2 |
| Experience | 偏好录入有明确确认/诚实降级/不抢其他意图；UI 与语音行为一致 | 用户实测未知；测试覆盖 51 例全绿 | N/A | 0.25 | N/A | E2 |
| Conversion | N/A（无付费） | N/A | N/A | N/A | N/A | — |
| Referral | N/A（不做强制分享） | N/A | N/A | N/A | N/A | — |
| Reactivation | N/A（外部召回归 VIO） | N/A | N/A | N/A | N/A | — |
| **合计** | | | | 1.00 | **N/A（基线未知，不编造）** | |

## IA 与主页面检查

- **首屏 5 秒定位**：不新增页面或弹窗；偏好交互全部复用 `ui.recipe_status` 状态栏 + 既有语音通道，不抢主 CTA「开始教学」。
- **核心入口首屏可见**：推荐态按钮布局不变；无需新增“设置忌口”按钮或导航层级，用户直接说即可。
- **命名 / 分类 / 层级**：偏好语义统一收口到 `interaction.py`；`PreferenceMemory` 与 `filters()` 是 UI/VoiceFlow/推荐唯一真源，避免各自维护忌口列表；查询/清除与设置共用同一解析入口。
- **约束与边界**：
  - 不产生越权状态变更：查询不修改任何状态；食材核对页的「不要 X」优先走旧移池流程；做菜中只提醒不替换/取消 `CookSession`；
  - 不编造标签：`known_ingredients` 之外的忌口返回 `unsupported`；菜谱库未标注的隐藏调料不做推断；
  - 不代替过敏原核验：过敏语句明确提示仍须核对配料表/向商家确认；
  - 不引入 LLM 自由发挥：过滤与回复全部来自确定性字段与规则；
  - 不改安全状态机/唤醒词/告警分级；不改 TTS 硬件链路。
- **可衡量**：`voice_preference` 事件记录 `action/changed/avoid_tags/avoid_ingredients/removed_dishes/remaining/cooking/conflict`；`audit.jsonl` 记录 `select/preference`，可供 7 天后复盘。

## Top 问题（按优先级，本轮已落地）

| P | 问题 | 证据 | 证据等级 | 假设 | 改法（本轮已落地） | 主指标 | 护栏 | 验收 |
|---|---|---|---|---|---|---|---|---|
| P1 | 底部已有 `avoid_tags` 但语音/UI 无入口，用户每次说「我不吃辣」都被当未知/拒选，下一轮仍推辣菜 | `cooking.py:266`；旧 `voice_flow.py` / `board_ui.py` 无偏好分支；`docs/COOKING-SKILL.md:41` | E2 | 家庭做饭中“固定忌口/过敏”高频且长期稳定；每次重复解释会直接降低信任与推荐采纳 | 新增 `PreferenceMemory` + `parse_preference_statement`；推荐支持 `avoid_tags` + `avoid_ingredients`；UI/VoiceFlow 统一接线；新增 `voice_preference` / `preference` | 忌口约束命中率；重复解释率 | 不改食材池；不抢拒选/退出/停止；不可标注不记录；过敏提示核对配料表 | `test_parse_preference_statements`、`test_preference_memory_lifecycle_merge_query_clear`、`test_recommend_filters_by_avoid_tags_and_ingredients` |
| P1 | 推荐态说忌口，当前候选不更新；用户只能反复说「换一道」甚至看到辣菜误会系统没听 | `voice_flow.py:527+`；`board_ui.py:2532-2615`；`test_voiceflow_preference_filters_dishes_and_does_not_swallow_option_reject` | E2 | 当前候选若与新偏好冲突，会被视为“听着但不执行”的假聪明；即时过滤能显著提升可信度 | 推荐态即时过滤 `dishes` 并保留当前菜下标；全部被排掉时按最近食材池/当前池自动重算；消息明确“已避开 N 道” | 偏好即时生效成功率；推荐→开做 | 不修改食材池；无候选时如实兜底；清除忌口不偷跑重算 | `test_voiceflow_all_filtered_recomputes_then_recovers_after_clear`、`test_ui_all_current_dishes_filtered_recomputes_from_pool` |
| P1 | 做菜中表达新忌口若直接回退/取消，会丢失步骤与计时；若不回应，用户会以为系统没记 | `voice_flow.py:535-545`；`board_ui.py:2568-2575`；`test_voiceflow_preference_during_cooking_warns_but_keeps_session` | E2 | 做菜中改变主意常见于“刚闻到味道/看到配料”；需要安全提醒同时保留用户已投入进度（Hook 投入） | 只记入偏好；当前菜命中时追加「正在做的这道含 X，要停就说结束」；`cook` 保持在 cooking 阶段；后续「下一步」照常 | 做菜中偏好识别率；做菜完成率 | 不静默中断；不自动替换当前菜；不改计时锚点 | `test_voiceflow_preference_during_cooking_warns_but_keeps_session`、`test_ui_preference_while_cooking_keeps_cook_session` |
| P2 | 用户无法查询/收回偏好；「别说了 / 先别继续 / 不要西红柿」等可能与偏好解析冲突 | `interaction.py:640,830`；`test_ui_pool_removal_not_hijacked_by_preference`；`test_preference_parser_does_not_steal_other_intents` | E2 | 用户控制（Nielsen #3）要求偏好可审计、可撤回；拦截过宽会制造新的误操作 | 支持查询/单项/全部清除；`不要/别` 单独出现时要求后接已知标签/食材；选项/菜品/退出/停止/移池优先保留原路径 | 偏好控制成功率；误拦截率 | 清不存在项如实说；不误清全部；核对页仍移除食材；停止/退出不被抢 | `test_preference_parser_does_not_steal_other_intents`、`test_ui_pool_removal_not_hijacked_by_preference`、`test_ui_voice_preference_filters_recommendation_and_logs` |
| P2 | 不可标注/过敏类忌口若乱记会制造虚假安全感 | `interaction.py:640,830`；`test_preference_unsupported_is_honest_and_not_recorded` | E2 | 诚实降级比“假装记住”更符合 SOTA 信任基线；过敏属于高风险场景 | `known_ingredients` 之外返回 `unsupported`；过敏语句追加“仍需核对配料表/向商家确认”边界提示；不写入记忆 | 诚实降级触达率；过敏提示保留率 | 不宣称医疗级过敏原保证；不猜测未标注食材；不把未知当已过滤 | `test_preference_unsupported_is_honest_and_not_recorded`、`test_preference_memory_lifecycle_merge_query_clear` |

## 数据质量与实验有效性

- **事件 QA / 缺失与重复**：本轮新增/扩展事件：
  - `voice_preference`：`text / source / action / changed / avoid_tags / avoid_ingredients / removed_dishes / remaining / cooking / conflict`；
  - `audit.jsonl` 新增 `select/preference`：记录 `action/source/text/tags/ingredients`，只在 `changed=True` 时写入；
  - 既有 `pool_confirmed` / `recommend` 在用忌口重算时照常落审计，来源 `voice`。
  - 测试断言了「不吃第一个」不写入偏好、UI 偏好注入不产生 `voice_select`/`recipe_start`、食材核对页旧 `voice_removed` 仍触发且仍能再记偏好。
- **条件成功率 vs 无条件成功率**：忌口约束命中率分母应为「已有有效忌口且完成推荐」的会话；重复解释率分母为「同会话内已表达忌口后再次表达同一忌口」的回合。当前只有触发/结果事件，仍缺“推荐曝光总数”与“用户原本会选的菜”的反事实数据；不拿单测覆盖冒充线上效果。
- **SRM / Power / MDE**：无随机分流、无样本量计算；单台板端 + 演示/家庭样本不足，采用顺序上线 before/after；不宣称统计显著。
- **新奇效应 / 分群异质性**：演示观众可能故意说「我不吃辣 / 我忌口什么 / 对花生过敏」测试记忆；下一轮按 `source`（ambient/manual/演示）与是否过敏分群观察。过敏场景只用于核验“提示是否保留”，不以行为转化作为安全依据。
- **边界诚实**：
  - 偏好是**会话级**内存，不写盘、不跨重启/跨设备同步；
  - `avoid_ingredients` 是菜名/needs/步骤文本的保守子串匹配（含「葱」会误伤「洋葱」等），不推断隐藏调料、不保证餐馆/半成品配料表；
  - 未改变真实声学 barge-in/AEC 与语音硬件契约；本轮不宣称真实麦克风识别率或板端性能提升。

## 实验计划

- **A / B**：A = 本轮前（无偏好入口；说忌口落未知/拒选；推荐仍可能含禁忌菜）；B = 本轮后（语音/UI 记忌口、推荐自动过滤、查询/清除可用）。本轮为低风险打包上线，不宣称单触点因果；下一轮一次只动一个变量（例如只开放「我不吃辣」即时过滤 vs 仅下次推荐生效）。
- **分流**：顺序时间分段 before/after，记录版本、渠道、演示/家庭来源；不做随机分流。
- **观察周期与样本**：14 天或 ≥20 次会话（≥5 次「我不吃辣/别做辣的」、≥3 次过敏/具体食材忌口、≥3 次查询/清除、≥2 次做菜中表达忌口）；先建基线再估 MDE。
- **成功阈值 / 护栏**：
  - 方向性成功 = 表达忌口后推荐仍含禁忌菜比例下降；同会话重复表达同一忌口比例下降；查询/清除后行为符合预期比例提升；
  - 护栏 = 否定选项/退出/停止播报零误吞；食材核对页「不要 X」仍正确移池且不写偏好；做菜中表达忌口不丢步骤/计时；不可标注不写入记忆且提示诚实；过敏提示必须保留。

## 埋点计划

| 事件 | 触发 | 属性 | 用途 |
|---|---|---|---|
| `voice_preference`（本轮已实现） | 菜谱页语音被识别为偏好查询/设置/清除/不可标注 | `text`, `source`, `action`, `changed`, `avoid_tags`, `avoid_ingredients`, `removed_dishes`, `remaining`, `cooking`, `conflict` | 偏好使用率；即时过滤成功率；做菜冲突分布 |
| `select/preference`（本轮审计已实现） | 偏好集合实际新增/移除后 | `action`, `source`, `text`, `tags`, `ingredients` | 复盘“系统记了什么/何时改过” |
| `recommend`（既有，扩展观察） | 带忌口重算后的推荐输出 | `ingredients`, `dishes`, `message`, `via` | 作为忌口约束命中率分母与结果核对 |
| `preference_impression`（计划） | 推荐态展示时记录当前已应用忌口提示曝光 | `dishes`, `avoid_tags`, `avoid_ingredients` | 作为“用户看到已避开”的分母 |
| `preference_restate`（计划） | 同一会话已表达忌口后再次表达同一忌口 | `term`, `source`, `cooking` | 重复解释率；检测记忆是否失效或被清掉 |

## 本轮验证

- 新测试：`tests/test_cro_sota_preferences_round5.py` → **51 passed**（0.42s）。
  - 覆盖：20 组偏好/查询/清除/不可标注解析精度（含「不吃辣/别做辣的/对花生过敏/不要放香菜/鸡蛋和虾/把忌口辣取消/把忌口都取消」）；18 组非偏好语句不误吞（「不吃第一个/别做某道菜/换一道/不做了/别说了/先别继续」）；记忆合并/重复/查询/单项清除/全部清除/清不存在项；不可标注诚实降级；`recommend` 标签+食材过滤/别名归一/脏容器/全排兜底；VoiceFlow 推荐态过滤、选项拒选不误吞、解释附忌口、清空重算恢复、做菜中冲突提醒不丢会话；UI 语音偏好事件/审计、即时过滤、全排自动重算、做菜中保持 `CookSession`、食材核对页移池不被偏好劫持。
- 全量默认 mimic 回归：`/opt/homebrew/opt/python@3.12/bin/python3.12 -m pytest tests/ -q` → **1261 passed, 31 skipped**（2026-12-22，86.22s；含并发提交 `aba79c5` 的 F1-F6 测试）。
- 运行输出确认全 mimic 智能计划；本轮用例为纯单测、不调用远端模型，`voice` 服务自动释放，`vlm` 复用本机服务。

## 下一步（7 天 / 30 天）

- **7 天**：真机/模拟器走一遍「我不吃辣 → 推荐变化 → 我忌口什么 → 我可以吃辣了 → 今天吃什么 → 选一道辣菜 → 做菜中说对花生过敏」并保存 `ui_events.jsonl`；补 `preference_impression` / `preference_restate` 曝光与分母埋点；观察「别说了/先别继续/不要西红柿」在真实 ASR 噪声下是否被误识别为偏好并记录样本扩词。
- **30 天**：评估把偏好持久化到本机状态（重启不丢、可清除、隐私最小化），并让 `CookSession.to_dict/restore`/续做携带必要偏好的前提只读提示；评估 `known_ingredients` 词表扩展到菜谱步骤中实际出现的香料/配菜（当前仅 needs+白名单+少量常用词）；若家庭用户仍常说过敏类忌口，考虑在推荐卡片上增加无干扰的“已避开花生 · 非过敏原保证”小字提示（不新增弹窗、不抢主 CTA）；回填 `L_CRO` 实际值，仍坚持无数据不编造。
