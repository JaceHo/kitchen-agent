# CRO Audit — 松果CAM KitchenAgent · SOTA 交互 **Inside-Out**（2026-12-22 第六轮）

- 日期：2026-12-22
- 范围：跨重启续做/偏好持久化内核 → VoiceFlow / 板端 UI 语音入口 → board_run 启动参数
- 方法：CRO-AUDIT 8 步（Context / Record / Observe / Audit / Uncertainty / Decision / Implement / Test）
- 与前几轮关系：
  - 第一轮 `CRO-AUDIT-2026-12-22-SOCIAL.md`：表层社交触点补温度；
  - 第二轮 `CRO-AUDIT-2026-12-22-SOCIAL-INSIDE-OUT.md`：关系内核（问候 / 感谢 / 修复 / 记忆 / 体面失败）；
  - 第三轮 `CRO-AUDIT-2026-12-22-SOTA-INTERACTION-INSIDE-OUT.md`：对话账本 / 可解释推荐 / 停止播报；
  - 第四轮 `CRO-AUDIT-2026-12-22-SOTA-INTERACTION-ROUND4.md`：选项澄清与对比 / 步骤回退 / 改食材回退；
  - 第五轮 `CRO-AUDIT-2026-12-22-SOTA-INTERACTION-ROUND5.md`：跨轮忌口/偏好记忆与透明控制；
  - 本轮：补齐 SOTA 语音 Agent 的**跨进程连续性（continuity & resume）**——断电/重启后，上次做到第几步、推荐候选、食材池与忌口偏好不再从零开始；但不自动开做、不猜断电期间计时走了多久，必须用户明确说「继续做」才恢复，并明确口令控制。
- 基准：无真实用户漏斗/留存数据；`L_CRO` 不编造。

## 结论

- 当前阶段：冷启动（竞赛演示 + 家庭试用期），主路径可跑通，真实用户基线未知。
- `L_CRO`（raw / 归一化）与区间：**N/A（不可计算）**。缺真实埋点，未知项不当作 0 损失；本轮补的是「系统记得上次做到哪、但由用户决定是否继续」的连续性基础设施。
- GATE：**PASS**（不自动开做、不自动恢复旧计时锚点；损坏/截断/版本不符/超大文件一律拒读且不崩；不猜断电时长、不重复响已响计时；损坏或缺失时诚实降级；活跃做菜时「继续做」保留旧语义=下一步；「不继续了」不静默停菜也不误删偏好）。
- 最大加权损失分项（定性）：**Activation / Retention / Experience**，核心是「断电、重启、退出再回来，上次的进度与偏好全丢，用户要重新选菜、重新说忌口、重新看步骤」：
  1. 第五轮偏好只在会话内存中，重启/断电即丢，用户每次要重新解释「我不吃辣 / 对花生过敏」；
  2. `CookSession.to_dict/restore` 已存在但没有任何 UI/语音持久化与恢复入口，板端重启回到空白菜谱页；
  3. 恢复路径若粗暴自动开做，会假装锅还在火上、把断电时间当成已计时，制造安全与信任风险；
  4. 用户无法查询「上次做到哪」、无法明确「继续刚才的 / 从头开始 / 不继续了」。
- 本轮先做什么（已落地）：
  1. 新增纯内核 `kitchen/continuity.py`：
     - `build_state()` / `normalize_state()` / `with_preferences()`：组装和校验可 JSON 序列化状态（偏好 + 可选 cook 快照、候选菜、食材池、食材列表）；只在 `idx>=1` 且未完成时携带 cook；偏好始终可独立保存；
     - `save_resume()`：同目录临时文件 + `fsync` + `os.replace` 原子写，0600 权限，失败返回 False 不抛异常、不破坏旧文件；
     - `load_resume()`：缺失/坏 JSON/截断 UTF-8/版本不符/超过 256KB 一律返回 None；菜谱名对不上只丢弃 cook、保留偏好；
     - 口令：`is_resume_status_query`（查询不恢复）、`is_resume_request`（恢复，不抢裸「继续/继续吧」）、`is_restart_request`、`is_resume_dismiss_request`、`is_continue_next_phrase`；
  2. `kitchen/interaction.py`：`PreferenceMemory.restore(snapshot)` 归一恢复标签/食材，坏字段/脏类型忽略并去重；
  3. `kitchen/cooking.py`：`CookSession.rearm_current(now=None)`——续做时把当前步尚未响过的计时从「现在」重挂计满；已响过不再挂；不追溯更早步骤计时；`tick()` 幂等保证不重复响；
  4. `kitchen/voice_flow.py`：`VoiceFlow(..., resume=None)` 支持注入持久化状态；启动恢复偏好并形成续做提议；`handle` 在偏好/做菜指令前接管四类续做口令；恢复时同步候选菜/食材/偏好、按当前时刻重挂计时，并检查当前菜与偏好的冲突提醒；
  5. `kitchen/board_ui.py`：`KitchenUI.resume_offer`；`run_ui_loop(..., resume_path=None)` 默认与 log 同目录 `resume.json`；启动只加载偏好与提议、绝不自动开做；进入菜谱页用状态栏/高对比提示条外显「上次未完 · 菜名 X/Y步 · 说继续做」；语音支持查询/继续/从头开始/丢弃；偏好变更在提议未消费时只更新偏好不冲掉 cook；步骤/做菜状态变化持续落盘；完成时只保留偏好、不再提议续做；新增事件与审计；
  6. `scripts/board_run.py`：新增 `--resume-file`（默认同 log 目录 `resume.json`）并传入 UI 循环。
- 预期主指标变化：**跨重启续做成功率**（有未完快照的设备重启后说「继续做」能回到同一道菜同一步的比例）、**偏好重启保留率**（重启后忌口仍生效的比例）、**重复从头上手成本**（重启后再次解释偏好/重新选菜的比例）从「无入口/不可测/必丢」进入可测。
- 基线状态：**未知**（仍需真实 7–14 天埋点建立基线）。

## SOTA 交互对照（本轮范围）

| 能力 | 常见 SOTA 语音 Agent 基线 | 本轮之前 | 本轮实现 | 证据等级 | 诚实边界 |
|---|---|---|---|---|---|
| 跨重启进度记忆 | 重启/断电后记得上次做到哪，但需用户确认继续 | `CookSession.to_dict/restore` 存在，UI/语音无持久化入口，重启即空白 | `continuity.build_state/save_resume/load_resume`；UI 每轮状态变化原子落盘；启动只形成 `resume_offer` | E2 | 会话仍是本机单用户；不跨设备同步；`resume.json` 未加密，只存菜名/步骤/食材/偏好等最小数据，权限 0600 |
| 不自动开做、不猜断电时间 | 恢复前确认；计时不能假装经过了断电期间 | 无恢复路径；若手工 restore 计时是 idle | 启动绝不自动创建 `CookSession`；说「继续做」才恢复；`CookSession.rearm_current` 从确认时刻重计当前步未响计时；已响计时不重响 | E2 | 只重挂当前步计时；更早步骤未响计时不回溯；不推断锅/火是否还在，仍提示用户确认安全 |
| 续做提议可见 | 回到菜谱页立刻知道「上次未完 + 如何继续/重来」 | 无 | 语音切菜谱/点 Tab 菜谱均用状态栏 + 4s 高对比提示条提示；「上次做到哪」只回答不恢复；「不继续了」丢弃续做保留偏好 | E2 | 仅菜谱页外显，不抢巡检页（only-output 安全边界）；不新增弹窗/按钮/导航层级 |
| 明确控制与不误伤 | 可查询、继续、从头开始、放弃；不误停当前做菜 | 无；且「继续做」旧解析因含「继续」= 下一步 | 「继续做/继续刚才的/继续上次/接着做」恢复；「从头开始/重新开始/重新做/重来」从头第1步；「不继续了/清掉上次的」丢弃；活跃做菜时「继续做/接着做」仍=下一步；活跃时「不继续了」只提醒不丢进度；「从头开始」显式重来 | E2 | 只作用于菜谱模式；巡检模式口令仍先走既有模式状态机；不改变「继续/继续吧」旧语义 |
| 偏好跨重启 | 上次说过的饮食约束重启后仍生效 | 第五轮偏好只存内存，重启即丢 | `PreferenceMemory.restore`；启动从 `resume.json` 恢复；偏好变化（含未消费续做提议时）继续落盘；丢弃续做不删偏好 | E2 | 偏好与进度同文件、同用户；不区分家庭多成员；清空偏好后文件允许为空状态 |
| 损坏/半写诚实降级 | 断电半写不能恢复假进度、不能崩 | 无 | 坏 JSON/截断/版本不符/超大文件拒读；菜谱名对不上只丢 cook 保留偏好；写入用临时文件 + fsync + replace；坏快照 catch 后说「上次的续做记录不完整，先不乱接」 | E2 | 不做文件级备份/版本迁移；旧版本文件直接忽略（不回填） |

## Inside-Out 分层（本轮架构）

| 层 | 位置 | 负责什么 | 外显出口 |
|---|---|---|---|
| L0 持久化与意图内核 | `kitchen/continuity.py:35,170,219,276,320,372,386,395,470,478,492,500`；`kitchen/interaction.py:830`；`kitchen/cooking.py:890` | 版本/上限常量 `RESUME_VERSION:35`；`build_state:170`、`normalize_state:219`、`save_resume:276`、`load_resume:320`；确定性文案 `resume_offer_text:372` / `resume_status_line:386` / `resume_voice_text:395`；口令识别；`PreferenceMemory.restore:830`；`CookSession.rearm_current:890` | 纯 Python，无硬件依赖；供 L1/L2 共用 |
| L1 编排与语音流 | `kitchen/voice_flow.py:300,329,357,610` | `VoiceFlow(..., resume=None)`、偏好恢复、续做提议；`_restore_resume:357` 恢复 dishes/ingredients/cook、重挂计时、冲突提醒；`handle` 第六轮拦截 `:610`（查询/丢弃/继续/重来；活跃「继续做」放行旧下一步） | VoiceFlow 结果 dict（`intent=resume/resume_status/resume_restart/resume_dismiss`）与语音 |
| L2 板端外显与持久化调度 | `kitchen/board_ui.py:167,1717,1796,2552,2606,2678,2739,2810`；`scripts/board_run.py:427` | `KitchenUI.resume_offer:167`；`run_ui_loop(resume_path=):1717`；启动加载 `:1796`；`_apply_offer_base` / `_continue_resume_from_offer:2606` / `_restart_current_dish:2678`；`_capture_continuity` / `_persist_continuity:2739`；语音拦截 `:2807`；状态栏/Notice/TTS 与 `voice_*` 事件、`cook/resume` 等审计；`--resume-file` | 菜谱页状态栏、4s 提示条、TTS、`ui_events.jsonl`、`audit.jsonl`、`resume.json` |
| L3 外部触点 | 不新增页面/不替换硬件链路 | 沿用既有 TTS/屏幕/巡检边界；不改安全状态机与硬件契约 | — |

## 漏斗快照

| 阶段 | 指标 | 当前值 | 证据 | 问题（本轮对应） |
|---|---|---:|---|---|
| 到达 / 续做外显 | 重启后进入菜谱页，能否立刻知道上次未完 | 未知；实现覆盖语音切页与 Tab 切页提示（E2） | `board_ui.py:1796,2606+`；`continuity.py:372,386`；`test_ui_cross_restart_continue_restores_step_rearms_timer` | 旧版重启回空白菜谱页，无记忆 |
| Activation / 恢复 | 说「继续做」是否回到同一道菜同一步 | 未知；实现覆盖 UI 跨进程模拟重启与 VoiceFlow（E2） | `board_ui.py:2606`；`voice_flow.py:357`；`tests/test_cro_sota_continuity_round6.py` | 旧版无恢复入口；`CookSession.restore` 未被 UI 调用 |
| 系统时序 / 计时 | 恢复后当前步计时是否从「现在」重计且不重复响 | 未知；确定性测试覆盖重挂/未到点/到点/幂等/已响过（E2） | `cooking.py:890`；`test_restore_and_rearm_current_timer_starts_from_resume_moment` | 旧恢复快照计时 idle，或粗暴挂旧锚点会立刻/提前响 |
| Engagement / 控制 | 查询/从头开始/不继续了是否按口令生效且不误伤 | 未知；实现覆盖四类口令、活跃做菜保护、损坏降级（E2） | `continuity.py:470-510`；`board_ui.py:2810+`；`voice_flow.py:610+` | 旧版「继续做」会被当下一步；无查询/丢弃入口 |
| Retention / 偏好连续性 | 重启后忌口仍生效，未消费提议时改偏好也不冲掉续做 | 未知；实现覆盖 UI 跨重启偏好与「先改偏好再继续」冲突提醒（E2） | `interaction.py:830`；`board_ui.py:1796,2739`；`test_ui_persists_preferences_without_cook_across_restart`、`test_ui_restart_offer_survives_preference_change_while_offer_pending` | 第五轮偏好会话级，重启即丢 |
| Conversion / Referral / Reactivation | 变现 / 分享 / 外部召回 | N/A（本阶段无付费/不做强制分享/外部召回归 VIO） | CRO 边界 | 不强行加社交分享，不打扰 |

## Loss Breakdown

无付费/分享/外部召回：`conv/ref/react` 记 N/A 并重归一化权重；实际值未知，不能当 0 损失。

| 分项 | 目标 T | 实际 x | 损失 L | 权重 w | w×L | 证据等级 |
|---|---:|---:|---:|---:|---:|---|
| Activation | 重启后说「继续做」成功率 100%（回到同菜同一步） | 未知（代码覆盖：内核 + VoiceFlow + UI 跨重启，63 例测试全绿） | 未知 | 0.375 | N/A | E2 |
| Retention | 重启后偏好保留率 100%；不必重复解释 | 未知（代码覆盖：偏好独立落盘 + restore + 丢弃保留偏好） | 未知 | 0.375 | N/A | E2 |
| Experience | 不自动开做/不猜断电计时/损坏诚实降级/口令不误伤 | 用户实测未知；测试覆盖 63 例全绿 | N/A | 0.25 | N/A | E2 |
| Conversion | N/A（无付费） | N/A | N/A | N/A | N/A | — |
| Referral | N/A（不做强制分享） | N/A | N/A | N/A | N/A | — |
| Reactivation | N/A（外部召回归 VIO） | N/A | N/A | N/A | N/A | — |
| **合计** | | | | 1.00 | **N/A（基线未知，不编造）** | |

## IA 与主页面检查

- **首屏 5 秒定位**：不新增页面或弹窗；续做提示只复用菜谱页状态栏 + 既有 4s 高对比提示条，不抢主 CTA「开始教学」。
- **核心入口首屏可见**：菜谱页原有布局、按钮与食材池不变；语音和 Tab 均可到达；无需新增导航层级。
- **命名 / 分类 / 层级**：续做内核统一收口 `continuity.py`，UI/VoiceFlow 共用同一状态校验与文案；`resume.json` 是唯一持久化真源（偏好 + 可选 cook 快照），避免多份状态漂移。
- **排序/推荐/回访入口**：默认固定流程；用户主动说「今天吃什么」重新推荐并成功出菜时，旧的续做提议被明确作废（事件 `resume_superseded`）；用户重新选菜/从头做也会替代旧提议，不出现两份互相矛盾的「上次」。
- **约束与边界**：
  - 不自动开做：启动后 `ui.cook` 仍为 None，必须用户说「继续做」或「从头开始」；
  - 不猜断电时间：恢复时未挂计时是 idle；用户确认续做才用 `rearm_current()` 从当前时刻重计当前步；已响计时保持已响；
  - 不静默停菜：活跃做菜时「不继续了」只提示要停说「结束菜谱模式」，不改 `ui.cook`；
  - 不误删偏好：「不继续了」只清 cook，保留忌口；偏好变更且续做提议还在时用 `with_preferences` 只更新偏好；
  - 不抢旧语义：活跃做菜时「继续做/继续做吧/接着做/接着做吧」仍走原 `next`；裸「继续/继续吧」不识别为恢复；
  - 不吞坏数据：坏 JSON/截断/版本不符/超大文件拒读；菜谱名对不上只丢 cook 保留偏好；失败话术「上次的续做记录不完整，先不乱接」；
  - 不改安全状态机/唤醒词/告警分级/硬件契约。
- **可衡量**：`ui_events.jsonl` 记录 `resume_loaded / resume_load_failed / resume_saved / resume_cleared / resume_offer_shown / resume_status_query / resume_continue / resume_restart / resume_dismissed / resume_active_info / resume_superseded`；`audit.jsonl` 记录 `cook/resume`、`cook/restart`、`cook/dismiss_resume`。

## Top 问题（按优先级，本轮已落地）

| P | 问题 | 证据 | 证据等级 | 假设 | 改法（本轮已落地） | 主指标 | 护栏 | 验收 |
|---|---|---|---|---|---|---|---|---|
| P1 | 断电/重启后做菜进度与候选全丢，用户要重新选菜翻步骤，Activation/Retention 双漏 | 旧 `CookSession.to_dict/restore` 无 UI/语音入口；`board_ui.py:1796,2606`；`continuity.py:320` | E2 | 家庭做饭常见中途熄屏/断电/被叫走；能接回原步显著降低重来成本且提升「它会记得我」的信任 | `continuity` 原子落盘 + UI 周期/退出持久化；启动形成 `resume_offer`；「继续做」恢复原菜原步与食材池/候选 | 跨重启续做成功率 | 不自动开做；坏文件拒读；不抢巡检页；完成即不再提议 | `test_build_state_and_roundtrip_atomic`、`test_ui_cross_restart_continue_restores_step_rearms_timer`、`test_load_resume_rejects_bad_version_json_missing_dish_and_oversize` |
| P1 | 第五轮忌口偏好只在内存，重启即丢；若未消费续做提议时改偏好还可能把 cook 冲掉 | `interaction.py:830`；`board_ui.py:2736`（`with_preferences` 保留提议）；`test_ui_persists_preferences_without_cook_across_restart` | E2 | 固定忌口/过敏是跨天稳定约束，重启后仍应生效，否则用户认为「上次白说」 | 偏好独立持久化并启动恢复；`with_preferences` 保留未消费 cook；丢弃续做不删偏好；恢复时若当前菜与偏好冲突则明确提醒 | 偏好重启保留率 | 坏字段忽略；清空偏好写空状态；不跨设备同步；过敏仍提示核对配料表（第五轮边界） | `test_preference_memory_restore_normalizes_and_ignores_dirty`、`test_with_preferences_keeps_unconsumed_offer`、`test_ui_restart_offer_survives_preference_change_while_offer_pending` |
| P1 | 恢复后的计时若沿用旧锚点会假装经历过断电、或立刻响/永远不响；重复响会制造假警报 | `cooking.py:890`；`test_restore_and_rearm_current_timer_starts_from_resume_moment`；`test_rearm_preserves_fired_and_no_timer_is_noop` | E2 | 厨房定时是安全相关承诺；必须从用户确认续做的那一刻重新计满，且幂等 | `CookSession.rearm_current` 只重挂当前步未响计时；已响保持已响；`tick` 幂等；恢复播报明确「本步计时按现在重新计 N」 | 续做计时准确率；重复响率=0 | 不回溯更早步骤；不猜断电时长；`timer_view` 未确认前保持 idle | `test_restore_and_rearm_current_timer_starts_from_resume_moment`、`test_rearm_preserves_fired_and_no_timer_is_noop`、`test_voiceflow_loads_offer_prefs_and_restores_with_fresh_timer` |
| P2 | 缺失明确控制：用户不能先问「上次做到哪」、不能从头开始或放弃续做；粗暴拦截会误伤当前做菜与旧「继续=下一步」 | `continuity.py:470,478,492,500`；`board_ui.py:2810+`；`test_voiceflow_active_continue_keeps_old_next_and_other_resume_does_not_jump` | E2 | 用户控制（Nielsen #3）与可预期性要求：查询不改状态、放弃不删偏好、活跃做菜不被静默打断 | 四类口令分流；查询只读；活跃做菜「继续做」保留旧 next；「继续刚才的」只报当前；「不继续了」活跃时只提醒；「从头开始」显式重来 | 续做控制成功率；误拦截率=0 | 坏快照讲真话；无提议时诚实；不抢「继续/继续吧」；不抢核对页「不要西红柿」 | `test_resume_status_query_detection`、`test_bare_continue_keeps_old_next_semantics`、`test_ui_status_query_does_not_consume_offer`、`test_ui_active_next_semantics_and_guards` |

## 数据质量与实验有效性

- **事件 QA / 缺失与重复**：本轮新增/扩展事件：
  - `resume_loaded`：`has_cook / dish / idx / total / preferences`（启动）；
  - `resume_load_failed`：启动读到存在但损坏/不合法的文件（src=startup）；
  - `resume_saved` / `resume_cleared`：仅在状态内容签名变化时写（排除 `saved_at`，避免每轮重复写），含 `has_cook / dish / idx / preferences`；
  - `resume_offer_shown`：Tab 切菜谱且展示续做提议；`resume_status_query`：`has_offer / cooking`；
  - `resume_continue`：`ok / dish / idx / total / timer_rearmed / conflict` 或 `reason=no_offer/invalid/invalid_cook`；
  - `resume_restart`：`dish / from_idx / from_offer / idx / total`；`resume_dismissed`：`ok / reason=cooking/no_offer`；
  - `resume_active_info`：活跃做菜时收到「继续刚才的」类请求；`resume_superseded`：重新推荐/开始新菜替代旧提议；
  - `audit.jsonl`：`cook/resume`（`idx/total/via/source/text/timer_rearmed/conflict`）、`cook/restart`（`from_idx/from_offer/...`）、`cook/dismiss_resume`。
  - 测试断言了：查询不消费 offer、放弃清 cook 保留 prefs、损坏文件不会读成假进度、`resume_saved` 只在变化时写、偏好变更不冲掉 cook。
- **条件成功率 vs 无条件成功率**：跨重启续做成功率分母应为「启动加载到有效 cook 快照的设备/会话」，分子为 `resume_continue ok=True`；偏好保留率分母为「上次退出时有有效偏好的设备」，分子为启动 `resume_loaded preferences>0` 后偏好仍生效。当前只有事件，仍缺真实重启次数与设备维度；不拿单测覆盖冒充线上效果。
- **SRM / Power / MDE**：无随机分流、无样本量计算；单台板端 + 演示/家庭样本不足，采用顺序上线 before/after；不宣称统计显著。
- **新奇效应 / 分群异质性**：演示观众可能故意断电/重启测试「它还记不记得」；下一轮按重启原因（断电/熄屏/主动退出/切页）与是否演示分群观察；偏好跨重启后的命中率需按是否过敏分群，过敏场景只核验「提示保留」，不以转化作为安全依据。
- **边界诚实**：
  - 续做快照是**本机单用户单文件**，不跨设备同步、不区分家庭多成员；
  - `resume.json` 仅存菜名/候选菜/步骤/食材池/偏好/份量索引，不含照片与音频；权限 0600、原子写、上限 256KB，但未加密；
  - 续做计时只重挂**当前步**尚未响过的计时；不回溯更早步骤未响计时；断电期间是否仍在加热不做推断，播报/提示仍提醒用户自己确认锅与火；
  - 续做提议不会过期（直到用户继续、从头、放弃、完成或重新推荐成功）；30 天可考虑加过期时间/明确 stale 提示；
  - 未改变真实声学 barge-in/AEC 与语音硬件契约，本轮不宣称真实麦克风识别率或板端性能提升。

## 实验计划

- **A / B**：A = 本轮前（重启后空白、偏好丢失、无续做口令）；B = 本轮后（原子落盘 + 续做提议 + 明确控制 + 偏好恢复）。本轮为低风险打包上线，不宣称单触点因果；下一轮一次只动一个变量（例如续做提示出现时机：进入菜谱页立即提示 vs 仅语音查询时提示）。
- **分流**：顺序时间分段 before/after；记录版本、重启类型（断电/熄屏/主动退出/演示）、是否过敏偏好。
- **观察周期与样本**：14 天或 ≥15 次重启/续做机会（≥5 次真断电/熄屏重启、≥3 次偏好跨重启、≥3 次查询/从头开始/不继续了、≥2 次做菜中重启后继续）。先建基线再估 MDE。
- **成功阈值 / 护栏**：
  - 方向性成功 = 重启后说「继续做」回到同菜同步比例提升；重启后偏好仍生效比例提升；用户重复解释偏好/重新选菜比例下降；
  - 护栏 = 启动零自动开做；坏/截断/半写文件零崩溃、零假进度；恢复计时不提前/不重复响；活跃做菜「继续做」仍前进、「不继续了」不静默停菜；核对页「不要西红柿」仍移池；巡检页 only-output 不被续做提示打扰。

## 埋点计划

| 事件 | 触发 | 属性 | 用途 |
|---|---|---|---|
| `resume_loaded`（本轮已实现） | 启动成功读取合法 `resume.json` | `has_cook`, `dish`, `idx`, `total`, `preferences` | 续做机会分母；偏好保留分母 |
| `resume_continue`（本轮已实现） | 用户说继续做/接着做/继续刚才的 | `ok`, `dish`, `idx`, `total`, `timer_rearmed`, `conflict`, `reason` | 续做成功率分子；失败原因分布 |
| `resume_restart` / `resume_dismissed`（本轮已实现） | 从头开始 / 不继续了 | `dish`, `from_idx`, `from_offer`, `idx`, `total` / `ok`, `reason` | 用户控制行为与重来成本 |
| `resume_status_query` / `resume_active_info`（本轮已实现） | 查询上次做到哪 / 活跃做菜时问续做 | `has_offer`, `cooking`, `dish`, `idx`, `total` | 记忆可发现性与误拦截观察 |
| `resume_saved` / `resume_cleared` / `resume_load_failed`（本轮已实现） | 状态签名变化落盘 / 清空 / 读到损坏文件 | `has_cook`, `dish`, `idx`, `preferences` | 落盘频率 QA、损坏率与数据质量 |
| `resume_offer_shown` / `resume_superseded`（本轮已实现） | Tab 进入菜谱展示提议 / 新推荐或新开做替代旧提议 | `dish`, `idx`, `source` / `source`, `via` | 提议曝光与作废原因 |
| `preference_impression` / `preference_restate`（计划） | 同第五轮计划 | 同第五轮 | 偏好跨重启后的命中与重复解释 |

## 本轮验证

- 新测试：`tests/test_cro_sota_continuity_round6.py` → **63 passed**（1.11s）。
  - 覆盖：偏好 restore 脏数据清洗；`build_state/save/load` 原子往返；坏 JSON/版本不符/菜谱名不匹配/超大文件拒读；完成或 idx=0 不落 cook 但保留偏好；不可写路径不抛异常；`with_preferences` 保留未消费 cook；查询/继续/重来/丢弃口令识别与不抢旧「继续/继续吧」、不抢「先别继续/换一道/结束」；`rearm_current` 未确认前 idle、按现在重计、到点只响一次、已响不重挂、无计时 noop；VoiceFlow 加载 restore+偏好+计时+冲突+重来/丢弃/活跃旧语义；UI 跨进程模拟重启：偏好独立持久化、继续恢复同菜同步并重挂计时、先改偏好再继续保留 cook 且冲突提醒、丢弃保留偏好、从头开始回第1步、查询不消费提议、活跃语义与保护、损坏文件诚实降级、完成不再提议。
- 全量默认 mimic 回归：`/opt/homebrew/opt/python@3.12/bin/python3.12 -m pytest tests/ -q` → **1324 passed, 31 skipped**（2026-12-22，86.86s）。运行前自动复用已在运行的本地 vlm（MiniCPM-V :8081），`voice` 服务用后自动释放；本轮用例纯单测、不调用远端模型。
- 关键测试：`tests/test_cro_sota_continuity_round6.py`（63 passed）。

## 下一步（7 天 / 30 天）

- **7 天**：在模拟器/板端走一遍「做菜中 → 强制退出/重启 → 进入菜谱 → 上次做到哪 → 继续做（计时按现在重计）→ 下一步 → 重启 → 不继续了 → 我忌口什么（偏好仍在）→ 今天吃什么」并核对 `ui_events.jsonl` / `audit.jsonl` / `resume.json`；补 `resume_offer_impression`/设备维度字段（只本机匿名计数）并观察损坏/半写实际发生率；检查 `resume.json` 含菜名/食材的隐私提示是否需在说明文档中告知；按真实 ASR 噪声扩展「继续刚才的/清掉上次的」近义说法。
- **30 天**：给续做提议增加 TTL（例如 24–48h 后仍可续做但明确提示「上次是 X 小时前，食材/火候请重新确认」），不静默过期也不无限期假装刚离开；评估将 `resume.json` 扩展为每设备按 `state_file` 同目录并可配置路径、以及清理策略（完成/放弃/更换菜品后保留最近 N 条历史但不自动恢复）；结合第五轮与第六轮回填 `L_CRO` 实际值，仍坚持无数据不编造。
