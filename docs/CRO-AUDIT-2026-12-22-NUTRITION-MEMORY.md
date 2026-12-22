# CRO Audit — KitchenAgent 家庭饮食记忆与营养粗估（2026-12-22）

> 范围：松果CAM 640×480 触屏（巡检 / 烹饪 / 记录三 Tab）中新增的「今日粗估」条、营养语音口令、饮食审计筛选与坏链恢复；按 `cro/SKILL.md` 的 CRO-AUDIT 8 步与 L_CRO/OEC 框架审计。
> 证据口径：本轮在 dev（fake maix + 主循环集成测试）验证，未上线真实用户；**所有用户行为基线未知（未验证）**，不编造转化/留存数字。

## 结论

- 当前阶段：功能原型 / 比赛评审前（真实家庭用户规模未知）。
- `L_CRO`（raw / 归一化）与区间：**N/A（无真实用户基线）**；仅对可观测 UI/漏斗缺陷做定性排序（见下）。不把“没数据”当 0 损失。
- GATE：**PASS**（无合规硬伤：不存照片/音频、无云端健康档案、无医疗/精确营养承诺，claims_lint 已加禁词守卫；主路径 dev 集成测试通过）。
- 最大加权损失分项（定性）：**FTUE / 发现性**（营养入口在首次记录前不可见）与 **Audit UXO**（无照片的饮食事件在通用空态/占位下会被误读）；其次为关键命令行文冲突（「还能吃什么」与烹饪模式）。
- 本轮先做什么：修可读性、发现性、审计空态/占位、命令行文冲突与坏链拒读；不引入重页面，不破坏既有 3 Tab 与主 CTA。
- 预期主指标变化：`diet_logged` 每活跃厨房日 ≥1（首次记录率）；护栏：主 CTA 误触、菜谱原流程回归、审计链完整、隐私/合规。
- 基线状态：**未知（需真实设备使用后补埋点基线）**。

## 漏斗快照

| 阶段 | 指标 | 当前值 | 证据 | 问题 |
|---|---|---:|---|---|
| 进入烹饪页 | 是否知道有饮食记忆 | 未验证 | 空态文案、语音提示、`ui_events` 未接真实用户 | 无记录时今日条不显示（有意不打扰），依赖提示曝光 |
| 首次理解 | 首次看到「今日粗估」/提示 | 未验证 | `tests/test_nutrition_ui_integration.py` | 仅在空态/做菜完成/听语音时露出提示 |
| 首次成功 | 说完/做完后「开饭」记账 | dev 测试通过 | `test_cook_done_gates_eat_finished_but_kai_fan_logs_current_dish` | 做菜未完成时“吃完了”不记账（防误记，正确） |
| 重复使用 | 次日回访看到今日条 / 问缺口 | 未验证 | `diet_day_rollover` 事件 + 启动 `diet_loaded` | 真实留存未知 |
| 信任/控制 | 清空/改份数/删除 | dev 测试通过 | `diet_cleared` / `diet_corrected` / `diet_remove` | 仅语音口令，触屏无独立控制按钮（残余） |

## Loss Breakdown（定性，无真实基线）

| 分项 | 目标 T | 实际 x | 损失 L | 权重 w | w×L | 证据等级 |
|---|---:|---:|---:|---:|---:|---|
| Activation / FTUE | 首次用户能发现并完成首次记录 | 未验证（dev 路径通过） | 未验证 | 0.25 | N/A | E2（原型 + 集成测试） |
| Retention | 次日回访看今日状态 | 未验证 | 未验证 | 0.25 | N/A | E1（设计假设） |
| Conversion | 不涉及付费 | N/A | N/A | 0.10 | N/A | — |
| Referral | 不涉及分享 | N/A | N/A | 0.05 | N/A | — |
| Experience / IA / ATF | 主任务不被打扰、信息可读 | 发现 5 项缺陷并修复 | 低（已修） | 0.25 | N/A | E4/E5（代码 + 测试） |
| Reactivation | 重启后档案/记录恢复 | dev 测试通过 | 低 | 0.10 | N/A | E5（集成测试） |
| **合计** | | | | 1.00 | **N/A** | |

## IA 与主页面检查

- 首屏 5 秒定位：烹饪页仍是「左 368×276 实时台面 + 右 228px 决策窄栏 + 底栏主 CTA」；营养信息只在有记录时以一行叠在台面底部上方，不新增页面、不抢主 CTA（像素/坐标断言见 `test_today_strip_only_when_meals_and_does_not_cover_cta`）。
- 核心入口是否全部首屏可见：既有「手机补图 / 随口说 / 确认看推荐 / 开始教学」保持原位置；营养入口通过语音与空态/完成态提示进入，不增加第 4 个 Tab。
- 命名/分类/层级问题：审计页新增第 4 个筛选「饮食」，标签用用户语言「饮食」而非 `diet`；空筛选给出「还没有饮食记录…说开饭」下一步。
- 排序/回访入口：默认推荐逻辑不变；「还能吃什么」仅在今天已有饮食记录时优先回答缺口，否则仍走原烹饪模式（避免抢原有意图）。
- 证据（截图/路径/事件）：dev 渲染文本/坐标断言（`tests/test_nutrition_ui_integration.py`）；真实板端 640×480 烹饪页渲染截图 `data/board_nutrition_ui.png`（脚本预置 1 顿、无实时帧占位）：今日条在台面底部上方、不遮食材条与「开始教学」主 CTA。审计页饮食筛选仍为 dev 渲染断言，真板像素未单独截图。

## Top 问题（按优先级）

| P | 问题 | 证据 | 证据等级 | 假设 | 改法 | 主指标 | 护栏 | 验收 |
|---|---|---|---|---|---|---|---|---|
| P1 | 「今日粗估」条 0.50 字号在 2.4" 屏可读性弱 | `board_ui.py` `_draw_diet_strip` 原 scale=0.50；字号与实时徽标 0.58 不一致 | E4/E5 | 0.50→0.58 仍能放下且更可读 | scale=0.58，限制宽 352px 不溢出；`y=ph-58` 不压底部食材条/主 CTA | 今日条可见率 | 主 CTA 遮挡=0 | `test_today_strip...` 断言 scale/坐标/CTA 不重叠 |
| P1 | 无记录时用户不知道「做完说开饭」可记账 | 菜谱空态原文只讲识别/核对/推荐；听语音提示不含营养 | E4/E5 | 在首次空态与做菜完成时给一句可执行提示可提升首次记录 | 空态第 4 行加「做完说「开饭」记饮食」；`COOK_DONE_NOTICE` 追加「说「开饭」记下这顿」；语音提示加入开饭/营养查询 | 首次 `diet_logged` | 空态行数不溢出、既有提示测试 | `test_empty_recipe_home...`、现有 `test_cro_social_v8` |
| P1 | 审计页「饮食」筛选为空时沿用「巡检或做菜后留下带照片事件」通用文案；选中饮食事件显示「没有照片证据」易被误解为故障 | `_render_audit` 空态/占位原通用逻辑；`diet` 审计不附照片 | E4/E5 | 明确说明“纯文本记忆”可降低误解 | 空态按筛选给专属下一步；饮食预览占位改「饮食记录不含照片（纯文本记忆）」；时间线缩略位画紫色「食」徽标 | 审计页理解率/饮食筛选使用 | 不伪造照片、不崩空列表 | `test_audit_diet_visual_cro_fixes` |
| P1 | 哈希链被篡改时若只隐藏启动汇总，语音仍可能读到坏记录或继续追加 | `DietMemory.entries()` 不校验链；`run_ui_loop` 启动只把 `ui.diet_summary=None` | E4/E5 | 拒读+拒写+显式清空恢复最安全 | `_handle_diet_voice` 每次先 `verify()`；坏链只回应“校验没通过…清空重来”，不读不写；显式「清空饮食记录」可重开干净账本 | 坏链拒读率 | 旧坏文件不被静默改写 | `test_corrupt_diet_log_rejected...`、`test_corrupt_log_recovered_only_by_explicit_clear` |
| P1 | 「还能吃什么」被 `classify_mode_command` 识别为切烹饪模式，营养缺口口令到不了对话层 | `voice_flow.classify_mode_command("还能吃什么") == "recipe"`；集成测试首轮暴露 | E5 | 今日已有记录时用户更可能问缺口；无记录时保留原行为 | `_should_diet_preempt_mode`：仅 `diet_gap` 且今日 `meals>0` 时绕过模式切换；菜谱/巡检两入口统一 | 缺口推荐使用率 | 不抢原菜谱命令 | 集成测试 `test_recipe_voice_diet_flow...`（有记录生效）与 `test_diet_voice_does_not_steal...` |
| P2 | 跨零点仍显示昨日「今日粗估」 | 主循环未监听日期变化 | E4 | 零点切日刷新可避免口径错 | 主循环比较 `diet_store.today()`，变更则重算汇总并写 `diet_day_rollover` | 次日回访正确性 | 不删历史（30 天滚动） | 代码审查 + 事件埋点（单测未注入时钟，标未覆盖） |
| P2 | 触屏没有独立营养入口/清空按钮 | 现有布局底栏留给主 CTA；营养全走语音 | E1 | 赛题主交互是语音；加按钮会挤主任务 | 本轮不加按钮，仅记录为后续实验（长按今日条/记录页入口） | 未验证 | 不破坏主 CTA | 待真实用户反馈 |

## 数据质量与实验有效性

- 事件 QA：`ui_events.jsonl` 已写 `diet_loaded`、`diet_load_failed`、`diet_day_rollover`，以及对话事件 `diet_logged / diet_corrected / diet_cleared / diet_remove / diet_profile_updated / diet_query / diet_gap_recommend / diet_log_blocked / diet_servings_ask / diet_profile_query / diet_error`；每次带 `source/manual/text/intent/changed/meals_today`（`diet_error` 带 `reason`）。集成测试核对事件只触发一次、无重复记账。
- 条件成功率与无条件成功率：dev 测试通过；真实用户漏斗未知，**未验证**。
- SRM / Power / MDE：无分流实验，不适用；不做伪 A/B。
- 新奇效应 / 分群异质性：未验证；家庭成员构成会影响目标，需后续按档案类型看。

## 实验计划（后续，不阻塞本轮）

- 版本 A（当前）：语音 + 空态/完成态提示；版本 B：记录页增加「今日营养」入口（触屏）。
- 分流方式：按设备稳定分流（同一设备始终同版本），小样本先做顺序上线 before/after，不强行低功效 A/B。
- 观察周期与样本：真实厨房使用 2 周；样本不足只报方向性信号。
- 成功阈值 / 护栏：主指标首次 `diet_logged`/活跃厨房日；护栏：主 CTA 点击不降、误记率（用户删除/清空比例）不升、审计链完整、claims_lint PASS。

## 埋点计划

| 事件 | 触发 | 属性 | 用途 |
|---|---|---|---|
| `diet_loaded` / `diet_load_failed` | 启动加载饮食记忆 | chain_ok, meals_today, members, has_file / reason | 回访恢复、坏链可见 |
| `diet_logged` | 明确确认记账 | source, manual, source_dish, meals_today | 首次记录 / 记账频次 |
| `diet_query` / `diet_gap_recommend` | 营养查询 / 缺口推荐 | source, manual, meals_today | 复访价值、缺口行动 |
| `diet_corrected` / `diet_cleared` / `diet_remove` | 用户纠错/删除/清空 | intent, changed, meals_today | 误记率、透明控制使用 |
| `diet_profile_updated` | 设置/增减家庭成员 | members?（当前仅 meals_today/intent；见下） | 家庭画像 |
| `diet_day_rollover` | 跨零点刷新今日 | date, meals_today | 次日回访口径 |
| `diet_log_blocked` / `diet_error` | 缺菜名/坏链/异常 | reason, intent | 失败路径诊断 |

> 缺口：`diet_profile_updated` 的成员列表尚未写入事件属性（只写 meals_today/intent），后续可补 `members_count/profile_keys`（不含敏感身份信息）。

## 下一步（7 天 / 30 天）

- 本轮已部署到 `maixcam2-943c` 并拍得烹饪页「今日粗估条」真板 640×480 截图（`data/board_nutrition_ui.png`）。7 天：补「做菜完成提示 / 审计饮食筛选」真板截图，并在真实厨房完成一次「做→开饭→看缺口→清空」。
- 30 天：按设备观察 `diet_logged`/活跃日与清空率；验证是否需要在记录页加触屏营养入口；本地模型与营养记忆作为答辩主线时，持续守住非医疗/粗估口径。