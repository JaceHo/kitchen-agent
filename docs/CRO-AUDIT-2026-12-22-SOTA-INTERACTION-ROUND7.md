# CRO Audit — 松果CAM KitchenAgent · SOTA 交互 **Inside-Out**（2026-12-22 第七轮）

- 日期：2026-12-22
- 范围：时间感知续做内核 → VoiceFlow 查询/恢复话术 → 板端 UI 状态栏/提示/事件/审计/持久化
- 方法：CRO-AUDIT 8 步（Context / Record / Observe / Audit / Uncertainty / Decision / Implement / Test）
- 与前几轮关系：
  - 第一至五轮：社交触点 → 关系内核 → 对话账本/可解释推荐/停播 → 选项澄清/回退 → 跨轮忌口偏好；
  - 第六轮 `CRO-AUDIT-2026-12-22-SOTA-INTERACTION-ROUND6.md`：跨重启续做 + 偏好持久化（不自动开做、不猜断电时长）；
  - 本轮：补齐续做的**时间诚实性（temporal continuity）**——隔夜/隔天回来不再像「刚刚离开」；超过 24h 或保存时间对不上时先提示「确认食材和火候」，但仍不静默过期、不阻止明确说「继续做」。
- 基准：无真实用户漏斗/留存数据；`L_CRO` 不编造。

## 结论

- 当前阶段：冷启动（竞赛演示 + 家庭试用期），主路径可跑通，真实用户基线未知。
- `L_CRO`（raw / 归一化）与区间：**N/A（不可计算）**。缺真实埋点，未知项不当作 0 损失；本轮修的是时间感知带来的信任/安全漏损。
- GATE：**PASS**（无 P0；stale 只提示不阻断、不静默删除续做；保存时间缺失/非法/未来/时钟回拨一律 unknown + 保守提示且不输出负数年龄；只改偏好或重复落盘不刷新进度时间；不改变旧「继续/继续做=下一步」和巡检 only-output 边界）。
- 最大加权损失分项（定性）：**Retention / Experience / Activation**——用户隔夜再回来是高频真实场景；系统若只说「上次做到第2步」，会误导用户以为刚离开、忽略食材与火候已变化；反之若粗暴按 TTL 删掉续做，又制造「上次白做」的挫折。
  1. 第六轮只记录 `saved_at`，且 `with_preferences` / 重复保存会把它刷新成现在——只改一句忌口就能把隔夜旧进度洗成「刚刚保存」；
  2. 话术与状态栏没有年龄信息，用户无法判断「上次」是 2 分钟前还是 2 天前；
  3. 跨时钟异常（设备 RTC 回拨/合成时钟/断电无时钟）若做减法会算出负数年龄或假新鲜；
  4. SOTA 语音 Agent 的时间感应当是「记录时间 + 诚实不确定性 + 安全动作」，而不是猜断电期间锅在火上多久。
- 本轮先做什么（已落地）：
  1. `kitchen/continuity.py`：
     - 新增 `cook_saved_at`（进度实际保存时间）：`build_state:174` 在携带 cook 时写入（`:222`）；`normalize_state:226` 校验并兼容第六轮旧文件（缺失时回退 `saved_at`）；`with_preferences:278` 与 `save_resume:295` 不刷新它，只改偏好/重复保存无法把旧进度洗新鲜；
     - 新增 `STALE_SEC = 24 * 3600`（`:43`）与 `resume_age(state, now=None)`（`:380`）：返回 `known / age_sec / age_text / bucket / stale`；`age_text` 为「不到1分钟前 / 约N分钟前 / 约N小时前 / 约N天前」；`bucket` 为 `just_now / minutes / hours / days / unknown`；`>=24h` 或时间不可信（缺失/非法/now 早于保存/脏时钟）时 `stale=True`；
     - 文案统一带时间：`resume_offer_text:457`（「上次（约X前）做到…」，stale 前置「注意，上次是约X前保存的，先确认食材和火候」/「保存时间对不上…」）、`resume_status_line:477`（新鲜版含年龄+「继续做」且≤44 字符；stale 版含「先确认」）、`resume_voice_text:492`（stale 警告 + 保存年龄 + 计时重挂说明 + 冲突说明）。
  2. `kitchen/voice_flow.py`：`_restore_resume:715` 用注入时钟 `now` 计算年龄（`:746`），恢复结果新增 `stale` / `age_bucket`（`:761`）；「上次做到哪」用 `now=now` 算年龄/过期并返回 `stale` / `age_bucket`（`:1064-1078`）；stale 仍允许「继续做」，计时仍按确认时刻重挂，不沿用旧锚点。
  3. `kitchen/board_ui.py`：
     - 启动 `resume_loaded` 事件带 `stale` / `age_bucket`（`:1863-1873`）；`resume_continue` 事件与 `cook/resume` 审计 meta 带 `stale` / `age_bucket`（`:3099-3131`），stale 时提示条改为「已续做 · 第X/Y步 · 先确认食材和火候」；状态查询事件（`:3334-3340`）与 Tab 续做曝光 `resume_offer_shown`（`:4740-4749`）同样带时间字段；
     - `_persist_continuity:3200`：内容签名排除 `saved_at` / `cook_saved_at`，只在内容变化时落盘；按 cook 内容签名比对区分「只改偏好」与「做菜进度变化」——只改偏好保留旧 `cook_saved_at`，进度变化才刷新，重复查询不刷 `resume_saved`；
     - 仍复用菜谱页状态栏 + 既有 4s 提示条，不新增页面/弹窗，不抢巡检 only-output。
- 预期主指标变化：**时间感知续做确认率**（stale 提示后仍明确「继续做」或「从头开始」的比例）、**误以为刚离开率**（stale 场景下未确认食材/火候直接下一步的比例下降）、**偏好/重复保存导致的假新鲜率**（应为 0）、**跨重启续做后下一步完成率**（提示确认后仍能顺利继续）。
- 基线状态：**未知**（仍需真实 7–14 天埋点建立基线；本轮提供 `stale` / `age_bucket` 维度，不伪造线上值）。

## SOTA 交互对照（本轮范围）

| 能力 | 常见 SOTA 语音 Agent 基线 | 本轮之前 | 本轮实现 | 证据等级 | 诚实边界 |
|---|---|---|---|---|---|
| 时间感知记忆 | 记得上次进度，也表达「多久前」与不确定性 | 只有「上次做到…」，无年龄；`saved_at` 会被偏好变更刷新 | `cook_saved_at` 独立保存；`resume_age` 输出年龄文本/桶/stale；话术、状态栏、查询都有年龄 | E2 | 年龄是「本机记录保存时间到现在」，不是断电期间锅在火上多久；依赖系统时钟 |
| 旧进度不因偏好写入变新鲜 | 偏好与进度时间分离 | `with_preferences` 刷新 `saved_at`，改忌口即可把旧进度洗成刚保存 | `with_preferences` / `save_resume` 保留 `cook_saved_at`；UI 只改偏好也保留；测试覆盖 48h 后改偏好再查询仍为 days/stale | E2 | 旧版无 `cook_saved_at` 的文件回退用 `saved_at` 作为近似；不做历史回填 |
| 安全提醒但不静默过期 | 长时间未继续先提示确认食材/火候，但不偷偷删任务 | 无 TTL/无 stale 概念 | `STALE_SEC=24h` 仅触发提醒「先确认食材和火候」，不阻止「继续做」；没有自动删除、没有自动开做 | E2 | 24h 是确定性阈值不是安全认证；食材是否变质/火是否关仍需用户自己确认 |
| 时钟异常诚实 | 时间不可信时不假装新鲜、不算负数 | 无时间计算 | `now` 早于保存、`saved_at` 缺失/非法/未来、脏 `now` 一律 `unknown + stale`；文案说「保存时间对不上」；不崩 | E2 | 不做 NTP 校准；不跨设备比对时钟 |
| 系统时序稳定 | 落盘只在内容变化时发生，不因时间刷新刷事件 | 第六轮签名排除 `saved_at`，但新增时间字段后若处理不当会每轮刷盘 | 签名排除 `saved_at` / `cook_saved_at`；首次加载保留状态自带时间；cook 内容变化才刷新进度时间；测试断言重复查询不增 `resume_saved` | E2 | 时间戳只写本机 `resume.json`；事件只记桶和 stale 布尔值，不记精确时间戳 |

## Inside-Out 分层（本轮架构）

| 层 | 位置 | 负责什么 | 外显出口 |
|---|---|---|---|
| L0 时间与持久化内核 | `kitchen/continuity.py:43,174,222,226,278,295,380,457,477,492` | `STALE_SEC`；`cook_saved_at` 构建/校验/兼容/保留；`resume_age` 确定性年龄与保守 unknown；三套时间感知文案 | 纯 Python，无硬件/网络依赖；供 L1/L2 共用 |
| L1 语音编排 | `kitchen/voice_flow.py:715,746,761,1064-1078` | 续做恢复/查询注入 `now`；返回 `stale` / `age_bucket`；stale 仅提醒仍恢复；计时仍按确认时刻重挂 | VoiceFlow 返回 dict + 语音 |
| L2 板端外显/调度 | `kitchen/board_ui.py:1863-1873,3099-3131,3200-3255,3334-3340,4740-4749` | 启动/查询/续做/Tab 事件字段；stale 提示条与播报；`cook/resume` 审计 meta；内容签名落盘与 `cook_saved_at` 保护 | 菜谱页状态栏、4s 提示条、TTS、`ui_events.jsonl`、`audit.jsonl`、`resume.json` |
| L3 外部触点 | 不新增页面/不替换硬件链路 | 沿用既有 TTS/屏幕/巡检边界；不改安全状态机与硬件契约 | — |

## 漏斗快照

| 阶段 | 指标 | 当前值 | 证据 | 问题（本轮对应） |
|---|---|---:|---|---|
| 到达 / 续做外显 | 重启回菜谱页是否知道上次多久前、要不要先确认 | 未知；实现覆盖新鲜/24h stale/unknown 三态（E2） | `continuity.py:380,477`；`board_ui.py:1863-1873,4740-4749`；`test_ui_cross_restart_stale_offer_events_audit_and_timer` | 旧版只显示「上次未完」，隔夜/隔天无区别 |
| Activation / 恢复 | 「上次做到哪 / 继续做」是否带时间与安全提醒且能恢复 | 未知；实现覆盖 fresh/stale/unknown 的查询与恢复（E2） | `continuity.py:457,492`；`voice_flow.py:746,1064-1078`；`test_voiceflow_stale_resume_warns_but_still_resumes_with_timer` | 旧版无年龄、无确认提醒 |
| 系统时序 / 计时 | stale 恢复后计时是否仍从确认时刻重挂、不提前/不重复 | 未知；测试覆盖 stale 26h 后 299s 未到点、300s 只响一次（E2） | `test_voiceflow_stale_resume_warns_but_still_resumes_with_timer`；`test_ui_cross_restart_stale_offer_events_audit_and_timer` | 旧锚点会让隔夜恢复瞬间到点或永不响 |
| Retention / 偏好连续性 | 隔天先改忌口再查询/继续，是否仍显示旧进度年龄不假新鲜 | 未知；内核 + UI 测试覆盖 30–48h 旧进度改偏好后仍 days/stale，落盘不刷屏（E2） | `continuity.py:278,295`；`board_ui.py:3200-3255`；`test_cook_saved_at_not_refreshed_by_preferences_or_repeated_save`、`test_ui_preference_change_keeps_cook_age_and_no_repeated_saves` | 旧版改忌口刷新 `saved_at`，旧进度被洗成刚刚保存 |
| 异常时序 | 时钟回拨/缺失/非法/未来时间是否诚实不崩不算负数 | 未知；内核测试覆盖 unknown + stale + 不抛异常（E2） | `test_resume_age_unknown_clock_rollback_and_dirty_are_conservative`、`test_fresh_stale_unknown_copy_and_status_line` | 旧版无时间计算，若直接相减会出现负数或假新鲜 |
| Conversion / Referral / Reactivation | 变现 / 分享 / 外部召回 | N/A（本阶段无付费/不做强制分享/外部召回归 VIO） | CRO 边界 | 不强行加社交分享，不打扰 |

## Loss Breakdown

无付费/分享/外部召回：`conv/ref/react` 记 N/A 并重归一化权重；实际值未知，不能当 0 损失。

| 分项 | 目标 T | 实际 x | 损失 L | 权重 w | w×L | 证据等级 |
|---|---:|---:|---:|---:|---:|---|
| Activation | stale 提示后仍能明确续做/从头/放弃，成功率 100% | 未知（实现覆盖 fresh/stale/unknown 全路径，12 例新测全绿） | 未知 | 0.375 | N/A | E2 |
| Retention | 偏好跨重启保留率 100%；改偏好不让旧进度假新鲜 | 未知（内核 + UI 测试覆盖） | 未知 | 0.375 | N/A | E2 |
| Experience | 时间诚实、异常时钟不崩、重复查询不刷盘、不自动开做/过期 | 未知（测试覆盖 12 例全绿） | N/A | 0.25 | N/A | E2 |
| Conversion | N/A（无付费） | N/A | N/A | N/A | N/A | — |
| Referral | N/A（不做强制分享） | N/A | N/A | N/A | N/A | — |
| Reactivation | N/A（外部召回归 VIO） | N/A | N/A | N/A | N/A | — |
| **合计** | | | | 1.00 | **N/A（基线未知，不编造）** | |

## IA 与主页面检查

- **首屏 5 秒定位**：不新增页面或弹窗；状态栏与既有 4s 提示条内加入年龄/「先确认」，不抢主 CTA「开始教学」。
- **核心入口首屏可见**：菜谱页布局、按钮、食材池不变；语音与 Tab 入口不变。
- **命名 / 分类 / 层级**：时间语义统一收口 `continuity.resume_age`，UI/VoiceFlow 用同一阈值与文案，避免一处说「刚保存」一处说「昨天」；`cook_saved_at` 是进度年龄唯一依据，`saved_at` 仅表示文件整体保存时间。
- **排序/推荐/回访入口**：续做仍不自动开做；stale 不删除、不禁用恢复；重新推荐/重新选菜/完成/从头/放弃仍按第六轮作废旧提议。
- **约束与边界**：
  - 不猜断电时长：`age_sec` 只衡量「本机记录时间到现在」，播报用「约X前保存」而不是「你离开了X」；
  - 不静默过期：`>=24h` 只给「先确认食材和火候」提示，仍允许「继续做」/「从头开始」/「不继续了」；
  - 不算负数/不假新鲜：脏时钟/旧 RTC/缺失时间 → `unknown + stale`，提示「保存时间对不上」；
  - 时间诚实不漂移：只改偏好/重复保存/重复查询不刷新 `cook_saved_at`，不刷 `resume_saved`；
  - 不误伤旧语义：活跃做菜「继续做」仍前进；「我回来了」仍走安全唤醒，不劫持；「暂停」仍归停播；
  - 不改安全状态机/唤醒词/告警分级/硬件契约。
- **可衡量**：`ui_events.jsonl` 的 `resume_loaded / resume_offer_shown / resume_status_query / resume_continue` 增加 `stale` / `age_bucket`（仅桶与布尔，不记精确时间）；`audit.jsonl` 的 `cook/resume` meta 增加 `stale` / `age_bucket`。

## Top 问题（按优先级，本轮已落地）

| P | 问题 | 证据 | 证据等级 | 假设 | 改法（本轮已落地） | 主指标 | 护栏 | 验收 |
|---|---|---|---|---|---|---|---|---|
| P1 | 隔夜/隔天回来看续做，没有任何时间信号；若系统说「上次做到第2步」会暗示刚离开，忽略食材/火候变化 | 第六轮文案仅「上次做到…」；`continuity.py:380,457,492`；`test_ui_cross_restart_stale_offer_events_audit_and_timer` | E2 | 家庭厨房隔夜/隔天续做并不少见；时间提醒能降低「按旧状态直接开火」风险，同时保留用户控制 | `resume_age` 输出约X前 + stale(>=24h)；Offer/Status/Voice/UI 提示「先确认食材和火候」；事件/审计带 `stale` / `age_bucket`；不静默过期 | 时间感知续做确认率；stale 场景下一步前确认率 | 不阻止明确继续；不改变计时从确认时刻重挂；不抢巡检页；不新增页面 | `test_resume_age_buckets_and_stale_boundaries`、`test_fresh_stale_unknown_copy_and_status_line`、`test_voiceflow_stale_resume_warns_but_still_resumes_with_timer`、`test_ui_cross_restart_stale_offer_events_audit_and_timer` |
| P1 | 只改忌口偏好/重复落盘会刷新 `saved_at`，把隔夜旧进度洗成「刚刚保存」 | `continuity.py:278,295`；`board_ui.py:3200-3255`；`test_cook_saved_at_not_refreshed_by_preferences_or_repeated_save`、`test_ui_preference_change_keeps_cook_age_and_no_repeated_saves` | E2 | 偏好是高频改动；若时间被偏好写入刷新，所有 stale 提醒都会被绕过 | 独立 `cook_saved_at`；`with_preferences`/`save_resume` 保留；UI 按 cook 内容签名决定是否刷新，只改偏好保留旧时间 | 假新鲜率 = 0 | 旧文件无字段回退 `saved_at`；保存签名排除时间字段防止刷盘；偏好仍正常落盘 | `test_cook_saved_at_not_refreshed_by_preferences_or_repeated_save`、`test_ui_preference_change_keeps_cook_age_and_no_repeated_saves`、`test_legacy_state_without_cook_saved_at_falls_back_and_prefs_only_zero` |
| P1 | 旧 RTC/时钟回拨/脏时间戳若直接相减会输出负数年龄或假装新鲜；或导致隔夜恢复计时误触发 | `continuity.py:380-410`；`test_resume_age_unknown_clock_rollback_and_dirty_are_conservative`、`test_voiceflow_unknown_saved_at_honest_and_resumable` | E2 | 边缘板端断电后 RTC 可能不准；诚实不确定比精确假数字更重要 | `now` 早于保存/缺失/非法/未来一律 `known=False, stale=True, bucket=unknown`；文案「保存时间对不上」；计时仍按确认时刻重挂 | 时钟异常零崩溃/零假新鲜 | 不输出负数年龄；脏输入不抛异常；仍允许用户明确继续/从头/丢弃 | `test_resume_age_unknown_clock_rollback_and_dirty_are_conservative`、`test_fresh_stale_unknown_copy_and_status_line`、`test_voiceflow_unknown_saved_at_honest_and_resumable` |
| P2 | 引入时间字段后若签名字段处理不当，每轮主循环都落盘并刷 `resume_saved` 事件（写放大、日志噪声） | `board_ui.py:3200-3255`；`test_ui_preference_change_keeps_cook_age_and_no_repeated_saves` | E2 | 边缘 SD/闪存写入寿命与日志信噪比重要 | 签名排除 `saved_at`/`cook_saved_at`；首次加载保留状态自带时间；cook 内容变化才刷新；测试断言重复查询不增加 `resume_saved` | 每内容变化 1 次写盘；重复查询 0 写盘 | 首次落盘缺失时间兜底 now；只改偏好仍会因偏好内容变化写 1 次；不丢偏好 | `test_ui_preference_change_keeps_cook_age_and_no_repeated_saves` |

## 数据质量与实验有效性

- **事件 QA / 缺失与重复**：本轮扩展事件字段（不新增必填事件）：
  - `resume_loaded`：`stale`（bool）、`age_bucket`（just_now/minutes/hours/days/unknown）；
  - `resume_offer_shown`：`stale`、`age_bucket`；
  - `resume_status_query`：`stale`、`age_bucket`（有 offer 时）；
  - `resume_continue`：`stale`、`age_bucket`（成功恢复时）；
  - `cook/resume` 审计 meta：`stale`、`age_bucket`；
  - 仍不记录精确保存时间戳到事件，避免日志暴露作息；`resume_saved` 只在内容变化时写（测试断言重复查询不增事件）。
- **条件成功率 vs 无条件成功率**：时间感知续做确认率分母为「`resume_continue` 且 `stale=True`」的会话，分子为 `ok=True`（仍明确继续）；stale 场景下「先确认/从头开始/不继续了」单独看控制分布；不能拿单测 12 例冒充线上效果。
- **SRM / Power / MDE**：无随机分流、无样本量计算；单台板端 + 演示/家庭样本不足，采用顺序上线 before/after；不宣称统计显著。
- **新奇效应 / 分群异质性**：演示时评委可能故意改系统时间/隔夜重启测试「时间对不对」；按 `age_bucket` 与是否 stale 分群观察；stale 提示可能让部分用户更谨慎（好事）但也可能增加放弃率——需要同时看「续做后完成率」护栏。
- **边界诚实**：
  - 年龄严格取决于本机系统时钟与 `cook_saved_at`，不做 NTP 校准、不跨设备同步；
  - `STALE_SEC=24h` 只是确定性提示阈值，不是食物安全认证；食材/火候是否安全仍需用户现场确认；
  - 旧版（第六轮）文件没有 `cook_saved_at` 时回退 `saved_at` 近似，不做回填；
  - stale 不会自动删除/过期续做，也不会自动开做；`resume.json` 仍是本机单用户未加密 0600 文件；
  - 未改变真实声学/AEC/语音硬件契约，不宣称板端真实时间精度或麦克风识别率提升。

## 实验计划

- **A / B**：A = 本轮前（续做提示无年龄、无 stale 确认、偏好变更刷新 `saved_at`）；B = 本轮后（`cook_saved_at` + 时间感知文案/事件 + stale 提醒 + 防假新鲜）。本轮为低风险打包上线，不宣称单触点因果；下一轮一次只动一个变量（例如 stale 阈值 24h vs 12h 对续做完成率的影响，仅顺序对比）。
- **分流**：顺序时间分段 before/after；记录版本、`age_bucket`、`stale`、是否演示、是否改过偏好。
- **观察周期与样本**：14 天或 ≥20 次续做机会（≥5 次 stale ≥24h、≥3 次 unknown/时钟异常、≥5 次重启后先改偏好、≥3 次从头/丢弃）。先建基线再估 MDE。
- **成功阈值 / 护栏**：
  - 方向性成功 = stale 提示后仍明确继续/从头比例提升；误以为刚离开（stale 后未确认直接下一步）比例下降；偏好写入后假新鲜率 = 0；
  - 护栏 = 启动零自动开做；时钟异常零崩溃/零负数年龄；stale 后「继续做」仍可恢复且计时按现在重挂；活跃做菜「继续做」仍前进；巡检 only-output 不被时间提示打扰；重复查询不增加 `resume_saved`。

## 埋点计划

| 事件 | 触发 | 属性 | 用途 |
|---|---|---|---|
| `resume_loaded`（本轮扩展） | 启动成功读取合法 `resume.json` | `has_cook`, `dish`, `idx`, `total`, `preferences`, `stale`, `age_bucket` | 续做机会与时间分布分母；stale/unknown 占比 |
| `resume_offer_shown`（本轮扩展） | Tab/语音进入菜谱展示续做提示 | `dish`, `idx`, `source`, `stale`, `age_bucket` | 时间提示曝光与入口差异 |
| `resume_status_query`（本轮扩展） | 用户问「上次做到哪」 | `has_offer`, `cooking`, `stale`, `age_bucket` | 记忆可发现性与时间信号触达 |
| `resume_continue`（本轮扩展） | 用户说继续做/接着做/继续刚才的 | `ok`, `dish`, `idx`, `total`, `timer_rearmed`, `conflict`, `stale`, `age_bucket`, `reason` | 时间感知续做确认率；stale 后恢复成功/失败原因 |
| `resume_restart` / `resume_dismissed`（沿用） | 从头开始 / 不继续了 | 同第六轮 | 时间提示后的用户控制分布（重来/放弃是否上升） |
| `resume_saved` / `resume_cleared` / `resume_load_failed`（沿用） | 内容签名变化落盘 / 清空 / 损坏 | `has_cook`, `dish`, `idx`, `preferences` | 落盘频率 QA；重复查询不刷盘验证 |
| `cook/resume` 审计（本轮扩展） | 续做恢复 | `dish`, `idx`, `total`, `timer_rearmed`, `conflict`, `stale`, `age_bucket` | 审计链可复核时间感知恢复 |
| `stale_confirm_resolved`（计划） | stale 提示后用户说「继续做」/「从头开始」/「不继续了」/「下一步」 | `dish`, `age_bucket`, `resolution=confirm/restart/dismiss/next_without_confirm` | 下一轮把「先确认」从提醒升级为可测转化（不强行拦截） |

## 本轮验证

- 新测试：`tests/test_cro_sota_temporal_round7.py` → **12 passed**（0.81s）。
  - 覆盖：年龄桶边界（0/59/60/3599/3600/86399/86400/3天）与 stale 24h 阈值；`cook_saved_at` 不被偏好变更/重复保存刷新且旧文件回退 `saved_at`；时钟回拨/NaN/脏 now/保存时间缺失/非法/未来/负值 → unknown+stale 不算负数；fresh/stale/unknown 的 Offer/Status/Voice 文案与状态栏 ≤44 字符；VoiceFlow fresh 查询/恢复带年龄与计时重挂；VoiceFlow stale 提醒后仍恢复且计时从确认时刻计满；VoiceFlow unknown 诚实可恢复；UI 跨重启 stale 的 `resume_loaded` / `resume_status_query` / `resume_continue` / `cook/resume` 审计字段与计时 running；UI 改偏好保留旧 `cook_saved_at` 且重复查询不刷 `resume_saved`；UI fresh 重启不带假 stale；Tab 切菜谱 `resume_offer_shown` 带 stale/age_bucket 且不自动开做。
- 第六轮回归：`tests/test_cro_sota_continuity_round6.py` → **63 passed**（1.17s）。
- 全量默认 mimic 回归：`/opt/homebrew/opt/python@3.12/bin/python3.12 -m pytest tests/ -q` → **1662 passed, 35 skipped**（2026-12-22，130.47s）。自动复用已在运行的本地 vlm（MiniCPM-V :8081），voice 按需拉起后自动释放；本轮用例纯单测、不调用远端模型。

## 下一步（7 天 / 30 天）

- **7 天**：在模拟器/板端走「做菜 → 强制退出 → 改系统时间 +24h/回拨 → 重启 → 菜谱页看约X前与先确认 → 上次做到哪 → 继续做（计时按现在重计）→ 先改忌口再查询（旧进度不变新鲜）→ 从头开始/不继续了」并核对 `ui_events.jsonl` / `audit.jsonl` / `resume.json`；补 `stale_confirm_resolved` 埋点与板端 RTC 掉电行为实测（记录 unknown 实际发生率）；检查提示文案在 640×480 状态栏截断与 TTS 长度是否舒适。
- **30 天**：在真实样本上比较 12h / 24h / 48h stale 阈值对「续做后完成率 vs 放弃率」的影响（顺序上线，避免小样本 A/B 偷看）；评估把「上次保存时间不对」的时钟异常上报本机健康事件（只存天数/布尔，不上传内容）；结合本轮 `stale` / `age_bucket` 与第五、六轮补齐 `L_CRO` 的真实基线（仍坚持无数据不编造）。
