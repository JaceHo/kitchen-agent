# CRO Audit — 松果CAM KitchenAgent · 社交化交互 **Inside-Out**（2026-12-22 第二轮）

- 日期：2026-12-22
- 范围：关系内核 → 对话状态机 → 板端语音/屏幕外显触点
- 方法：CRO-AUDIT 8 步（Context / Record / Observe / Audit / Uncertainty / Decision / Implement / Test）
- 与前一轮关系：`docs/CRO-AUDIT-2026-12-22-SOCIAL.md` 做的是「表层触点补温度」；本轮按 **inside-out** 从关系内核出发，让时间感、会话状态、审计记忆、感谢/修复意图和体面失败成为统一内核，再由内向外接到所有出口。
- 基准：无真实用户漏斗/留存数据；`L_CRO` 不编造

## 结论

- 当前阶段：冷启动（竞赛演示 + 家庭试用期），主路径可跑通，真实用户基线未知。
- `L_CRO`（raw / 归一化）与区间：**N/A（不可计算）**。缺真实埋点，未知项不当作 0 损失；定性风险从「文案没温度」转为「关系内核缺失」（修复前无统一社交核心，E2 代码审计）。
- GATE：**PASS**（不改安全状态机、不稀释 `warn/unknown/danger` 安全事实、不伪造记忆、不暴露异常类名给用户；异常类名只保留在本地事件日志排障）。
- 最大加权损失分项：**Retention / Activation**，核心是“关系不连续 + 修复体验差”：上次做的菜、当前第几步、用户一句谢谢、一次识别失败，都可能把用户推回冷冰冰的“没听出食材 / 内部异常名”。
- 本轮先做什么（inside-out 5 条，已落地）：
  1. 新增关系内核 `kitchen/social.py`：时段问候、纯感谢识别、状态感知修复、审计记忆提取、体面失败话术；
  2. 做菜/语音编排接感谢回应：`谢谢 / 辛苦了` 不再被当食材或“没听懂”，且不改会话状态；
  3. 没听清时按状态回应：做菜中告诉「第 N 步 / 共 M 步 / 下一步」，完成后告诉「已经做好、慢慢享用」；
  4. 内部记忆外显：从既有 `audit.jsonl` 的 `cook/done` 记录提取上次做的菜，点击烹饪 Tab 或语音切入菜谱时自然提一句「上次做了「X」· 今天想换一道吗？」；
  5. 体面失败：语音识别失败、推荐失败、补图请求/合并失败改为“别急 + 怎么恢复”，Python 异常类名只进事件日志；
  6. 语音就绪问候按时段变化（早上好/下午好/晚上好/夜深了）。
- 预期主指标变化：**社交回应触达率**（到达触点的会话中，获得至少 1 次自然回应的比例）与新增子指标 **关系连续性触达率**（回到烹饪页的会话中，成功提起上次菜品记忆的比例）从“未知/未测”进入可测；代码级社交内核覆盖从 4 个补丁点 → **1 个内核 × 5 个出口**（E2）。
- 基线状态：**未知**（仍需真实 7–14 天埋点建立基线）。

## Inside-Out 分层（本轮架构）

| 层 | 位置 | 负责什么 | 外显出口 |
|---|---|---|---|
| L0 关系内核 | `kitchen/social.py:42-176` | 时间感 `ready_greeting`、感谢识别 `is_social_ack` / `ack_reply`、状态感知修复 `cook_unknown_reply`、审计记忆 `last_cooked_dish` / `continuity_line` / `recipe_landing_status`、体面失败 `voice_error_message` 等 | 被 L1/L2 统一调用，避免各页面各写一套文案 |
| L1 对话状态机 | `kitchen/cooking.py:744,993,1032`；`kitchen/voice_flow.py:442`；`kitchen/board_ui.py:2240,2275` | 做菜步进/完成态/感谢/未知；VoiceFlow 纯感谢；UI 记 `voice_social` 事件、不误判成食材 | 语音 TTS、屏幕状态栏、`ui_events.jsonl` |
| L2 板端外显 | `scripts/board_run.py:54-67`（按时段问候）；`kitchen/board_ui.py:2037,2127-2141,2513-2515,2835-2838,2913,2974` | 就绪问候、菜谱入口记忆、体面错误态、感谢状态 | 屏上状态/提示条、语音播报、事件日志 |
| L3 外部触点 | 上一轮已改：完成态提示条、每日简报、手机补拍页；`kitchen/photo_inbox.py` 等 | 完成奖励、回访钩子、家人协作语气 | 手机页、简报语音/屏幕 |

## 漏斗快照

| 阶段 | 指标 | 当前值 | 证据 | 问题（本轮对应） |
|---|---|---:|---|---|
| 到达 / 首屏 | 语音就绪后是否按当下时段自然开场 | 未知；实现覆盖 4 个时段问候（E2） | `kitchen/social.py:60-76`；`scripts/board_run.py:54-67` | 上一轮固定「我在呢」；本轮加入早上好/下午好/晚上好/夜深了 |
| Activation / FTUE | 就绪 → 首个有效口令 | 未知（无埋点） | `tests/test_cro_social_v8.py`；`tests/test_cro_social_inside_out.py` | 仍缺 `ready_greeting_shown` / `voice_first_command` 曝光埋点 |
| Engagement / 对话修复 | 没听清 / 误解后的继续完成率 | 未知；实现覆盖做菜前/中/完成三态修复（E2） | `kitchen/social.py:85-113`；`kitchen/cooking.py:1032` | 原固定「没听懂，叫…试试」；现在告诉当前第几步、共几步、怎么退出 |
| Engagement / 社交回应 | 纯感谢/夸奖被正确回应率 | 未知；实现覆盖 CookSession / VoiceFlow / 手动语音（E2） | `kitchen/social.py:42-57`；`kitchen/board_ui.py:2240,2275` | 原来「谢谢」在做菜/选菜会被当食材或乱话；现在回「不客气…」并记 `voice_social` |
| Retention / 关系连续性 | 再次进入烹饪时提起上次菜品 | 未知；实现从审计记录读取（E2） | `kitchen/social.py:116-156`；`kitchen/board_ui.py:2127-2141,2835-2838` | 原先每次从零开始推荐；现在 Tab / 语音进入会提「上次做了「X」」 |
| Retention / 回访 | 完成态/简报回访钩子 | 上一轮已实现；用户效果未知 | `docs/CRO-AUDIT-2026-12-22-SOCIAL.md` | 仍缺跨天 `return_visit` 埋点 |
| Conversion / Referral / Reactivation | 变现 / 分享 / 外部召回 | N/A（本阶段无付费/不做强制分享/外部召回归 VIO） | CRO 边界 | 不强行加社交分享，不打扰 |

## Loss Breakdown

无付费/分享/外部召回：`conv/ref/react` 记 N/A 并重归一化权重；实际值未知，不能当 0 损失。

| 分项 | 目标 T | 实际 x | 损失 L | 权重 w | w×L | 证据等级 |
|---|---:|---:|---:|---:|---:|---|
| Activation | 就绪 ≤10s 进入首个有效互动；听不清时能继续 | 未知（代码覆盖：时段问候 + 三态修复） | 未知 | 0.375 | N/A | E2 |
| Retention | 次日/下次回来能感到“它记得我”；上次菜品自然接力 | 未知（代码覆盖：审计记忆外显） | 未知 | 0.375 | N/A | E2 |
| Experience | 5 个关键触点 + 感谢/修复/失败态都有自然社交回应 | 用户实测未知；修复前感谢/修复/异常态缺温度，修复后内核统一 | N/A | 0.25 | N/A | E2 |
| Conversion | N/A（无付费） | N/A | N/A | N/A | N/A | — |
| Referral | N/A（不做强制分享） | N/A | N/A | N/A | N/A | — |
| Reactivation | N/A（外部召回归 VIO） | N/A | N/A | N/A | N/A | — |
| **合计** | | | | 1.00 | **N/A（基线未知，不编造）** | |

## IA 与主页面检查

- **首屏 5 秒定位**：沿用上一轮「首帧预览前置」；就绪问候现在带时段（`scripts/board_run.py:54-67`），仍只占状态栏 + 6s notice，不新增弹窗/不抢主 CTA。
- **核心入口首屏可见**：烹饪 Tab / 巡检 Tab / 主操作不变；菜谱首页默认状态保留引导「把食材放镜头下…」，只有在存在真实 `cook/done` 记忆时才替换为「上次做了「X」· 今天想换一道吗？放食材到镜头下…」（`kitchen/board_ui.py:2835-2838`）。
- **命名 / 分类 / 层级**：本轮不新增页面、不改导航层级；所有外显复用同一内核，避免 `board_run`/`board_ui`/`cooking`/`voice_flow` 各写一套社交话术。
- **约束与边界**：安全唤醒词仅识别不执行、巡检页只输出等既有边界不变；`audit.jsonl` 记忆只读不改、坏记录静默跳过，没有记录时绝不编造“上次做过什么”。

## Top 问题（按优先级，本轮已落地）

| P | 问题 | 证据 | 证据等级 | 假设 | 改法（本轮已落地） | 主指标 | 护栏 | 验收 |
|---|---|---|---|---|---|---|---|---|
| P1 | 缺统一社交关系内核：时间感、记忆、会话状态、感谢/修复都散落甚至缺失 | `kitchen/social.py`（新增）；对比旧代码无该模块 | E2 | 有内核才能从内部状态生成一致、可测的社交回应，而非只改表层文案 | 建 `social.py` 纯函数内核：时段/感谢/修复/审计记忆/体面失败 | 社交回应触达率 | 纯函数无硬件依赖；不改安全状态机 | 12 例 `test_cro_social_inside_out.py` + 旧 18 例 |
| P1 | 用户说「谢谢 / 辛苦了」被当作食材或未知指令，破坏已完成任务的社交收尾 | `kitchen/cooking.py:993`；`kitchen/voice_flow.py:442`；`kitchen/board_ui.py:2240,2275` | E2 | 被看见的感谢会显著提升完成后的好感与下一顿再来的意愿（Hook: Reward） | 纯感谢识别（必须整句只含社交词，避免“谢谢帮我看西红柿”误判）；按 done/cooking/choosing/idle 回人话；`voice_social` 事件与 `voice_cook_cmd/voice_empty` 隔离 | 社交回应触达率；完成态→下一顿 | 不改 `idx/done`；不收菜名/食材；非纯感谢不触发 | `test_cook_thanks_does_not_advance_or_poison_next`、`test_voiceflow_thanks_is_social_and_does_not_change_phase`、两个 UI 集成例 |
| P1 | 没听清时只有「没听懂」+ 报错泄漏 `RuntimeError` 等内部类名，用户不知道下一步 | `kitchen/social.py:85-113,159-176`；`kitchen/board_ui.py:2037,2513-2515,2913,2974` | E2 | 状态感知的修复（第几步/怎么继续/怎么重试）比固定错误文案更能挽回失败会话 | 做菜前/中/完成三态修复；语音/推荐/补图失败改为“别急 + 可执行恢复”；异常类名只进 `voice_failed` 等事件日志 | 失败后继续完成率 | 保留「没听懂」「语音识别失败」诚实口径；事件日志保留原始错误便于排障 | `test_cook_unknown_repair_is_state_aware_and_honest`、`test_hospitable_errors_hide_exception_names_and_offer_next_step`、`test_voice_failure_status_is_hospitable...` |
| P2 | 审计日志里有做饭记录，但下一次进菜谱不接力，每次像第一次见面 | `kitchen/social.py:116-156`；`kitchen/board_ui.py:2127-2141,2835-2838` | E2 | 自然提起上次菜品提升连续感与再次开火意愿（Retention） | 从 `audit.jsonl` 最近一条 `cook/done` 取菜名（兼容 `meta.dish` 与标题解析）；Tab 与语音进入烹饪都显示/播报「上次做了「X」· 今天想换一道吗？」；无记录保持默认引导 | 关系连续性触达率 | 只读既有审计；坏记录/无记录不崩；不覆盖正在做菜/已有食材的状态 | `test_audit_memory_feeds_continuity_line_and_landing_status`、`test_recipe_tab_surfaces_last_cooked_dish_from_audit`、`test_voice_switch_to_recipe_also_carries_continuity_hint` |
| P2 | 就绪问候不感知时段，凌晨/早晨/晚上一个样 | `kitchen/social.py:60-76`；`scripts/board_run.py:54-67` | E2 | 时段问候提升“它在这儿陪着我”的存在感，且不增加打扰 | 早上好/下午好/晚上好/夜深了 + 两个口令；脏时间值退回当前时段 | 社交回应触达率；就绪→首次开口 | 仍只在 ASR warmup 成功后触发；失败不假报 | `test_ready_greeting_is_time_aware_and_keeps_two_entry_commands`、v8 问候测试 |

## 数据质量与实验有效性

- **事件 QA / 缺失与重复**：`voice_social` 为新增事件，包含 `text/source/context`，与 `voice_cook_cmd`、`voice_empty` 互斥；已有回归断言“纯感谢不产生 `voice_cook_cmd`/`voice_empty`”。其余漏斗事件（`ready_greeting_shown`、`return_visit` 等）仍为待补计划，现有仓库仍无真实用户线上日志。
- **条件成功率 vs 无条件成功率**：社交回应触达率应按分母曝光事件算（如 `voice_social` / 完成态曝光 / 简报曝光），当前只有行为事件，还缺“曝光分母”；不拿代码覆盖冒充用户提升。
- **SRM / Power / MDE**：无随机分流、无样本量计算；单台板端 + 家庭/演示样本不足，采用顺序上线 before/after；不宣称统计显著。
- **新奇效应 / 分群**：演示现场旁观者会抬高语音使用；下一轮需记录 `source`（演示 / 家庭 / 真机）与 `context` 分群。
- **记忆数据风险**：`last_cooked_dish` 只读审计 JSONL、容错坏行；不会因历史数据错误阻断烹饪页；隐私上不新增任何云端上传。

## 实验计划

- **A / B**：A = 本轮前（无社交内核、感谢被当食材、固定错误语、无记忆回访）；B = 本轮后（统一内核 + 5 出口）。本轮为低风险打包上线，**不宣称单触点因果**；下一轮一次只动一个变量（例如只切换“上次菜品记忆”）。
- **分流**：顺序时间分段 before/after，记录版本、渠道、演示/家庭来源；不做随机分流。
- **观察周期与样本**：14 天或 ≥20 次会话（≥5 次完整做菜到完成、≥5 次重新进入烹饪页）；先建基线再估 MDE。
- **成功阈值 / 护栏**：方向性成功 = 就绪→首个有效口令提升、听不清后的继续完成率提升、回访烹饪页出现记忆接力后开做比例提升、感谢后会话继续率提升；护栏 = 安全事实保留 100%、`warn/unknown` 零“一切正常”、感谢不推进步骤/不收食材、异常类名不出现在屏上、不做强制分享。

## 埋点计划

| 事件 | 触发 | 属性 | 用途 |
|---|---|---|---|
| `voice_social`（本轮已实现） | 纯感谢/夸奖被回应时（做菜中/完成后/手动语音） | `text`, `source`, `context`（`cooking`/`cook_done`/`idle`/`choosing`） | 感谢回应触达率；与 `voice_cook_cmd`/`voice_empty` 互斥，QA 已断言 |
| `voice_repair`（计划） | `cook_unknown_reply` 触发时 | `idx`, `total`, `done`, `text` | 没听清后的修复成功率（下次有效命令/完成率） |
| `recipe_continuity_shown`（计划） | 烹饪 Tab / 语音进入显示上次菜品记忆时 | `dish`, `days_since_last`, `entry`（tab/voice） | 关系连续性触达率与回访效果 |
| `ready_greeting_shown`（上一轮计划） | `_greet_ready` 成功上屏 | `lead`, `time_of_day`, `variant` | 就绪→首个有效口令分母 |
| `social_feedback_shown`（上一轮计划） | 完成态提示条/完成语音/简报渲染 | `context`, `variant` | 社交曝光分母与分触点分析 |
| `return_visit`（上一轮计划） | 跨自然日再次进入主界面/菜谱 | `days_since_last`, `page`, `via` | D1/D7 回访 |

## 本轮验证

- 全量默认 mimic 回归：`/opt/homebrew/opt/python@3.12/bin/python3.12 -m pytest tests/ -q` → **1175 passed, 25 skipped**（2026-12-22，80.19s）。
- 新增 `tests/test_cro_social_inside_out.py` **12 例**：4 时段问候、社交识别精度、做菜三态修复、感谢不改状态、VoiceFlow 感谢、审计记忆与落地文案、体面错误、烹饪 Tab/语音记忆接线、手动/做菜中感谢事件、语音失败不上屏异常名。
- 上一轮 `tests/test_cro_social_v8.py` 保持在（更新时间意识断言的固定时间基准），完成态/简报/手机页/完成提示条均无回归。

## 下一步（7 天 / 30 天）

- **7 天**：补 `voice_repair`、`recipe_continuity_shown`、`ready_greeting_shown`、`social_feedback_shown` 事件与 QA；真机走一遍 4 个时段问候、做菜中/完成后说「谢谢」、连续两天做不同菜后的记忆接力（截图/日志存证）；收集首批基线。
- **30 天**：回填 `L_CRO` 实际值；单变量测试「记忆接力」与「感谢回应」各自对回访/继续完成率的影响；若记忆接力无感，迭代为“上次做了 X，今天换一道还是再来一次？”二选一入口（仍不强推分享/外部召回）。
