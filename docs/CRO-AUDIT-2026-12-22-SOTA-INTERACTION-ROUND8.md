# CRO Audit — 松果CAM KitchenAgent · SOTA 交互 **Inside-Out**（2026-12-22 第八轮）

- 日期：2026-12-22
- 范围：做菜中「暂停 / 恢复本步计时」内核 → 语音口令与状态话术 → 板端计时标签/事件/审计
- 方法：CRO-AUDIT 8 步（Context / Record / Observe / Audit / Uncertainty / Decision / Implement / Test）
- 与前几轮关系：
  - 第一至五轮：社交触点 → 关系内核 → 对话账本/可解释推荐/停播 → 选项澄清/回退 → 跨轮忌口偏好；
  - 第六、七轮 `CRO-AUDIT-2026-12-22-SOTA-INTERACTION-ROUND6/7.md`：跨重启续做 → 时间感知与「先确认」提示；
  - 本轮：补齐**厨房时序（kitchen timing）**里最容易被忽略的用户控制——做菜中接电话/去拿调料时，本步倒计时必须能被用户暂停并冻结剩余秒数，回来说「继续计时」按剩余时间接着走；离开暂停步/重启后续做仍遵守「不猜、不补响、重新计满」边界。
- 基准：无真实用户漏斗/留存数据；`L_CRO` 不编造。

## 结论

- 当前阶段：冷启动（竞赛演示 + 家庭试用期），主路径可跑通，真实用户基线未知。
- `L_CRO`（raw / 归一化）与区间：**N/A（不可计算）**。缺真实埋点，未知项不当作 0 损失；本轮修的是厨房时序中的**用户控制 / 系统状态可见 / 防误响**体验漏损。
- GATE：**PASS**（无 P0；暂停不依赖远端模型/硬件；裸「暂停」仍是停播、裸「继续」仍是下一步/续做、「我回来了」仍是安全唤醒；不持久化暂停态、不自动恢复计时；时钟回拨不输出负数/不误判 stale；暂停超 10 分钟只提醒「先确认食材和火候」，不重置剩余时间、不静默丢弃）。
- 最大加权损失分项（定性）：**Experience / Activation / Retention**——厨房里「离开灶台几十秒」是高频动作；
  1. 第七轮之前没有暂停计时能力：用户接电话/拿调料回来，倒计时已按旧时钟走完或已经在离开期间「自动响过」，口播承诺「到点我叫你」落空；
  2. 若简单把「暂停」都归给暂停计时，会抢走既有「暂停 = 停止播报」的用户控制；若把「继续计时」当裸「继续」，会误跳下一步；
  3. 若暂停持久化到 `resume.json`，重启后系统会猜「还暂停着」或按旧锚点补响——与第六/七轮「不猜断电时间、用户确认后续做并重挂计时」边界冲突；
  4. SOTA 语音 Agent 的厨房时序应做到：**用户可暂停、屏上可见、tick 不偷跑、恢复按剩余而非重计满、长时间暂停先确认火候、离开该步清理旧闹钟**。
- 本轮先做什么（已落地）：
  1. `kitchen/interaction.py`（口令单一真源）：新增 `is_timer_pause_request` / `is_timer_resume_request`（`:282/:292`）与 `_timer_prefix_hit` 收尾约束（`:265`），只认显式带「计时/倒计时/定时」的口令（`_TIMER_PAUSE_PREFIXES:228`、`_TIMER_RESUME_PREFIXES:245`）：
     - 暂停：暂停计时 / 暂停一下计时 / 暂停本步计时 / 暂停倒计时 / 暂停定时 / 停止计时 / 停一下计时 / 把计时暂停 / 把本步计时先暂停 / 计时先暂停 / 先别计时 / 不要计时 / 不用计时 / 别计时（含「暂停计时，我去接电话」自然从句）；
     - 恢复：继续计时 / 恢复计时 / 继续本步计时 / 恢复本步计时 / 接着计时 / 继续倒计时 / 恢复倒计时 / 把计时继续；
     - 否定保护：「不要暂停计时 / 别暂停计时 / 不用暂停计时 / 别继续计时 / 不要恢复计时」由 `cooking._is_negated` + `_CMD_WORDS` 新词条判为 `negated`；名词「计时暂停菜」不会被当口令。
  2. `kitchen/cooking.py`（内核状态机）：
     - 新增 `TIMER_PAUSE_STALE_SEC = 10 * 60`（`:666`）、暂停状态 `_paused: dict[int,float]` / `_paused_offset: dict[int,float]` / `_paused_at`（`:709-711`），统一时钟解析 `_now_pair`（`:773`）；
     - `pause_timer(now=None)`（`:1076`）：只对当前步未响计时生效，冻结最短剩余秒数并记下「原锚点 - 暂停时刻」偏移；重复暂停幂等（`already_paused`，不重置剩余）；未开始/本步无计时/已响过/计时尚未挂锚/已完成均诚实拒绝；播报「好，本步计时先暂停，还剩约X。回来说『继续计时』接着走」；
     - `resume_timer(now=None)`（`:1149`）：按冻结剩余秒数与偏移还原挂锚，**不是重新计满**；暂停 ≥600s 追加「已经暂停约X，先确认食材和火候」；时钟回拨（resume 早于 pause）`paused_for=None`、不 stale、不崩；暂停时已到点（remaining=0）恢复后立即由 tick 补响；正在走/没有暂停时诚实拒绝（`running` / `not_paused`）；
     - `timer_view`（`:1220`）新增 `state="paused"`、冻结 `remaining` 与 `paused_for`；`tick`（`:1282`）跳过 `_paused`（到点也不偷响）；`status`（`:1008` 起）跳过暂停计时并播报「本步计时已暂停，还剩约X。说『继续计时』恢复」+ 长暂停提醒，返回 `timer_paused`；
     - 厨房时序清理：`next`（`:869`）离开暂停步 = 本步计时作废（加入 `_fired` 防补响），清暂停；`switch`（`:979`）切步/切回同步清理并按此刻重挂；`undo` 清空目标之后步的暂停；`rearm_current`（`:927`）不继承暂停；`to_dict`（`:714`）不写暂停态，重启恢复 `timer_view` 为 `idle` 并诚实拒绝暂停，确认续做后由 `rearm_current` 重新计满；
     - `fmt_pause_span`（`:1430`）：暂停时长 >1 小时用「X小时Y分钟」口播；`parse_command`（`:1530`）接入暂停/恢复动作、`handle`（`:1380`）派发并沿用 1.2s 防抖。
  3. `kitchen/voice_flow.py`：`classify_intent` 把 `pause_timer/resume_timer` 归 `cook_cmd`（`:396`）；未开做时明确说明「现在没有正在做的菜，没有可暂停/暂停中的计时」（`:1063`），不误走选菜/续做；`_cooking_progress_text`（`:696`）与状态查询在 paused 时带剩余秒数和恢复口令。
  4. `kitchen/board_ui.py`：
     - `_timer_label`（`:893-911`）新增 `paused` -> 「已暂停 m:ss」/「已暂停」，`_draw_timer_chip`（`:914`）给 paused 高亮色；`_sync_cook_ui`（`:2744,2760`）把暂停/恢复结果写进菜谱页状态栏；
     - 做菜中语音事件 `voice_cook_cmd` 增加 `timer_paused` / `timer_resumed`（`:3602`）；新增 `cook_timer_pause` / `cook_timer_resume` 事件与 `cook/timer_pause` / `cook/timer_resume` 审计（`:3604-3637`，带 `remaining` / `paused_for` / `stale` / `reason`）；未开做时说计时口令同样记录 `ok=False, reason="not_cooking"`（`:3558`）；
     - 菜谱页「上次做到哪」查询 paused 分支显示剩余与恢复口令（`:3338-3342`）；主循环 `tick` 继续只依赖 CookSession 的暂停状态，不新增线程/页面。
- 预期主指标变化：**做菜中暂停后恢复率**（说「继续计时」并回到本步计时 running 的比例）、**暂停后计时误响率**（暂停期间 `cook_timer` 事件 / 已暂停状态下无前置恢复的到点播报，目标 0）、**恢复后按剩余时间到点准确率**（不是重计满）、**暂停口令误伤停播/下一步率**（裸「暂停」/「继续」/「我回来了」语义漂移，目标 0）。
- 基线状态：**未知**（仍需真实 7–14 天埋点建立基线；本轮提供 `cook_timer_pause` / `cook_timer_resume` 与 `remaining` / `paused_for` / `stale` 维度，不伪造线上值）。

## SOTA 交互对照（本轮范围）

| 能力 | 常见 SOTA 语音 Agent 基线 | 本轮之前 | 本轮实现 | 证据等级 | 诚实边界 |
|---|---|---|---|---|---|
| 用户时序：可暂停倒计时 | 用户可打断/暂停进行中的任务，状态立即反馈 | 只能下一步/重复/状态/切步；离开时计时继续偷跑 | `CookSession.pause_timer` 冻结剩余；`timer_view` paused；口播/屏显「计时暂停 · 剩约X」 | E2 | 暂停只冻结本步计时，不暂停灶火/烤箱等真实硬件；硬件火候仍需人确认 |
| 系统时序：暂停中不误响 | 暂停任务不得触发提醒/闹钟 | `tick` 仅跳过已 fired，不看暂停 | `tick` 跳过 `_paused`；暂停期间任意久 `tick` 返回空；暂停到点（remaining=0）恢复后由 tick 立即补响一次 | E2 | 仅保证设备软件计时；多计时器同 at 的既有 `_fired:set[int]` 限制沿用（本仓菜谱同一步只配置一个主计时） |
| 厨房时序：按剩余恢复而非重计满 | 恢复后从剩余时间继续，长暂停先安全提醒 | 无暂停概念 | `resume_timer` 用 `anchor - pause_at` 偏移还原；恢复后 249s 未到、250s 到；≥10 分钟追加「先确认食材和火候」；>1h 用小时格式 | E2 | 10 分钟是确定性提醒阈值，不是食品安全认证；不校验食材是否变质 |
| 防语义冲突 | 具体任务口令优先于泛指令，否定句不能反着执行 | 裸「暂停」= 停播；裸「继续」= 下一步/续做；「我回来了」= 安全唤醒 | 只收显式带「计时」口令；「不要暂停计时/别继续计时」= negated；「计时暂停菜」名词不误判；Safety 词优先 | E2 | 同一句混合「我回来了，继续计时」仍按安全唤醒优先，需分两句说；本轮不劫持安全词 |
| 状态可见与可衡量 | 语音/屏幕同步显示暂停状态并埋点 | 无暂停事件/审计/标签 | 屏显「已暂停 m:ss」；状态栏/状态查询/进度播报带 paused；`cook_timer_pause` / `cook_timer_resume` 事件 + `cook/timer_*` 审计 | E2 | 事件只记剩余秒（四舍五入到 0.1）与状态原因，不存原始音频 |
| 离开/重启边界 | 不把旧任务状态强加给重启后的用户 | 重启续做由用户确认并重挂计时 | 暂停不写快照；重启恢复 `timer_view=idle`、暂停口令诚实拒绝；`rearm_current` 重新计满；离开暂停步作废旧计时不补响 | E2 | 旧版 `resume.json` 不含暂停字段天然兼容；不做跨设备同步 |

## Inside-Out 分层（本轮架构）

| 层 | 位置 | 负责什么 | 外显出口 |
|---|---|---|---|
| L0 口令语义 | `kitchen/interaction.py:228-297` | 显式计时暂停/恢复口令；前缀收尾边界；否定与名词保护（配合 `cooking._CMD_WORDS:1460-1467`） | 纯 Python，无硬件/网络依赖 |
| L0 计时内核 | `kitchen/cooking.py:666,709-711,773,1005-1074,1076-1218,1220-1315,1380,1430,1530` | 暂停冻结/偏移；恢复按剩余；长暂停 stale；tick 跳过；status/timer_view paused；next/switch/undo/rearm 清理；不持久化 | `CookSession` 返回 dict + voice/screen sinks |
| L1 语音编排 | `kitchen/voice_flow.py:396,696-722,1063-1076` | classify_intent 纳入 cook_cmd；未开做诚实；进度/状态播报 paused | VoiceFlow 返回 dict + 语音 |
| L2 板端外显/调度 | `kitchen/board_ui.py:895-911,2744-2765,3338-3342,3558-3637` | 计时标签「已暂停 m:ss」；状态栏；事件/审计；未开做诚实；主循环 tick 复用 | 菜谱页计时 chip、状态栏、TTS、`ui_events.jsonl`、`audit.jsonl` |
| L3 外部触点 | 不新增页面/不替换硬件链路 | 沿用既有 TTS/屏幕/巡检边界；不改安全状态机与硬件契约 | — |

## 漏斗快照

| 阶段 | 指标 | 当前值 | 证据 | 问题（本轮对应） |
|---|---|---:|---|---|
| 到达 / 做菜中 | 用户能否在计时进行中叫停 | 未知；实现覆盖 300s 计时走到 50s 暂停（E2） | `cooking.py:1076`；`test_pause_freezes_remaining_and_tick_stays_silent` | 旧版无暂停入口，离开期间计时继续走 |
| Activation / 恢复 | 暂停后说「继续计时」是否按剩余秒数接着走 | 未知；内核覆盖 1050s 恢复后 249s 未到、250s 到；UI 覆盖事件 ok=True（E2） | `cooking.py:1149`；`test_resume_continues_remaining_not_full_and_fires_once`；`test_ui_timer_pause_resume_events_audit_and_status` | 若恢复按新 `_t0` 重计满会多等 50s；若沿用旧 `_t0` 会立刻响 |
| 系统时序 / tick | 暂停期间是否绝不误响 | 未知；测试覆盖暂停 1000s/100000s 后 tick 均空（E2） | `cooking.py:1303`；`test_pause_freezes_remaining_and_tick_stays_silent` | 旧版 `tick` 只看 `_fired/_armed_at`，离开期间会到点播报 |
| 厨房时序 / 长暂停 | 暂停 ≥10 分钟恢复是否提醒先确认火候 | 未知；边界测试覆盖 599s 不提醒 / 600s 提醒；时钟回拨不 stale（E2） | `cooking.py:666,1199-1211`；`test_stale_boundary_and_clock_rollback` | 长暂停后直接开火有安全焦虑；不提醒也不重置剩余 |
| 状态诚实 / 异常 | 未开始/无计时/已响过/已完成/无暂停是否不瞎改状态 | 未知；内核与 UI 覆盖全部拒绝原因（E2） | `cooking.py:1080-1128,1159-1177`；`test_pause_idempotent_and_honest_guards`；`test_ui_timer_command_not_cooking_is_honest` | 旧版未知口令会落到 unknown/可能误走选菜 |
| 安全边界 / 旧语义 | 裸暂停/继续/我回来了是否不漂移 | 未知；参数化与 VoiceFlow 测试覆盖 stop/next/safety（E2） | `interaction.py:282-297`；`test_bare_pause_continue_and_negation_keep_old_semantics`；`test_voiceflow_timer_pause_resume_status_and_safety_boundary` | 若宽匹配「暂停」会劫持停播；若「继续计时」含「继续」会被当下一步 |
| 跨重启 / 离开 | 暂停是否不持久化、离开是否不补响 | 未知；快照测试与 next/switch/undo 测试覆盖（E2） | `cooking.py:714,869,927,979`；`test_pause_not_persisted_restore_idle_and_rearm_clears`；`test_next_clears_pause_and_retires_old_step_timer` | 持久化暂停会让重启后猜状态；旧闹钟会补响 |
| Conversion / Referral / Reactivation | 变现 / 分享 / 外部召回 | N/A（本阶段无付费/不做强制分享/外部召回归 VIO） | CRO 边界 | 不强行加社交分享，不打扰 |

## Loss Breakdown

无付费/分享/外部召回：`conv/ref/react` 记 N/A 并重归一化权重；实际值未知，不能当 0 损失。

| 分项 | 目标 T | 实际 x | 损失 L | 权重 w | w×L | 证据等级 |
|---|---:|---:|---:|---:|---:|---|
| Activation | 暂停后明确恢复率 100%（暂停成功后可恢复且按剩余到点） | 未知（实现覆盖暂停/恢复/到点补响，29 例新测全绿） | 未知 | 0.375 | N/A | E2 |
| Retention | 跨重启不猜暂停；离开暂停步不补响；确认续做重新计满 | 未知（内核 + UI 覆盖） | 未知 | 0.375 | N/A | E2 |
| Experience | 计时可见可暂停、tick 不误响、长暂停提醒、旧语义不漂移 | 未知（测试覆盖 29 例全绿） | N/A | 0.25 | N/A | E2 |
| Conversion | N/A（无付费） | N/A | N/A | N/A | N/A | — |
| Referral | N/A（不做强制分享） | N/A | N/A | N/A | N/A | — |
| Reactivation | N/A（外部召回归 VIO） | N/A | N/A | N/A | N/A | — |
| **合计** | | | | 1.00 | **N/A（基线未知，不编造）** | |

## IA 与主页面检查

- **首屏 5 秒定位**：不新增页面/弹窗/按钮；菜谱页计时 chip 原位置直接显示「已暂停 m:ss」，状态栏与 TTS 同步说明「说『继续计时』恢复」，主 CTA「下一步/结束」不增设。
- **核心入口首屏可见**：菜谱页布局、食材池、按钮不变；语音口令是唯一新增入口（与既有下一步/重复/状态同级），不增加触控负担。
- **命名 / 分类 / 层级**：口令统一收口 `interaction.is_timer_*`，避免在 VoiceFlow/UI 各写一套正则；计时状态统一 `timer_view` 的 `idle/running/paused/due/fired`，UI 标签与状态/进度播报共用同一 paused 语义。
- **排序/推荐/回访入口**：暂停不改推荐、不改食材池、不改 `resume.json`；续做仍不自动开做；恢复后仍由 CookSession 唯一时钟驱动 tick。
- **约束与边界**：
  - 不抢裸「暂停/暂停一下/暂停播报」停播语义；不抢裸「继续/继续做」下一步/续做；不抢「我回来了」安全唤醒；
  - 不假暂停：只有当前步存在已挂锚且未响的计时才允许暂停，否则诚实拒绝；
  - 不补响旧闹钟：离开暂停步（下一步/切步/撤销）= 本步计时作废并加入 `_fired`，切回/重做按此刻重新计满；
  - 不持久化暂停：`to_dict` 不写暂停态；重启恢复后 `timer_view=idle`，用户确认续做后 `rearm_current` 重新计满；
  - 长暂停只提醒不阻断：≥10 分钟追加「先确认食材和火候」，仍按剩余秒数恢复，不重置、不静默清除；
  - 不改安全状态机/唤醒词/告警分级/硬件契约；不宣称真实灶火被暂停。
- **可衡量**：`ui_events.jsonl` 新增 `cook_timer_pause` / `cook_timer_resume`（`ok`、`reason`、`remaining`、`paused_for`、`stale`、`source`、`text`），`voice_cook_cmd` 增加 `timer_paused` / `timer_resumed`；`audit.jsonl` 新增 `cook/timer_pause` / `cook/timer_resume`。

## Top 问题（按优先级，本轮已落地）

| P | 问题 | 证据 | 证据等级 | 假设 | 改法（本轮已落地） | 主指标 | 护栏 | 验收 |
|---|---|---|---|---|---|---|---|---|
| P1 | 做菜中接电话/去拿调料时计时继续走，回来已过点或离开期间自动响；用户没有暂停入口 | 旧版 `CookSession` 无暂停；`test_pause_freezes_remaining_and_tick_stays_silent`、`test_next_clears_pause_and_retires_old_step_timer` | E2 | 厨房离开灶台是高频时序；暂停后冻结剩余能减少「白等/糊锅」焦虑与对承诺的失望 | `pause_timer` 冻结剩余；`timer_view=paused`；`tick` 跳过；屏显/口播剩余与恢复口令；`next/switch/undo` 清理旧暂停并防补响 | 暂停后恢复率；暂停期间误响率 | 未开始/无计时/已响/已完成诚实拒绝；不持久化暂停；不改灶火硬件 | `test_pause_freezes_remaining_and_tick_stays_silent`、`test_next_clears_pause_and_retires_old_step_timer`、`test_switch_undo_clear_pause_and_rearm_fresh` |
| P1 | 恢复若按新 `_t0` 重计满会多等；若沿用旧锚点会立刻响；长暂停后直接开火缺安全提醒 | `cooking.py:1149-1211`；`test_resume_continues_remaining_not_full_and_fires_once`、`test_stale_boundary_and_clock_rollback` | E2 | 用户预期「还剩多少就等多少」，不是重新计满；长暂停是安全确认时刻 | 冻结偏移还原锚点按剩余走；暂停到点 remaining=0 恢复后立即补响一次；≥600s 追加「先确认食材和火候」；>1h 用小时口播；时钟回拨不 stale | 恢复后到点误差 ≤1s（测试精确）；长暂停确认率 | 不重置剩余；不因 stale 阻断恢复；不输出负数/不崩 | `test_resume_continues_remaining_not_full_and_fires_once`、`test_stale_boundary_and_clock_rollback`、`test_resume_after_pause_at_deadline_fires_immediately` |
| P1 | 「暂停计时/继续计时」若宽匹配会抢走停播/下一步/续做/安全唤醒；否定句若反着执行会误暂停 | `interaction.py:228-297`；`test_bare_pause_continue_and_negation_keep_old_semantics`、`test_voiceflow_timer_pause_resume_status_and_safety_boundary` | E2 | 语音 Agent 的既有承诺不能被新功能劫持；用户说「不要暂停计时」不能被暂停 | 只收显式带计时/倒计时/定时口令；前缀命中要求自然收尾/从句；否定走 `negated`；裸暂停/继续/我回来了保持旧语义；名词「计时暂停菜」不误判 | 误伤率 = 0 | 不改变 stop/next/safety 现有测试；不破坏「继续=下一步」 | `test_bare_pause_continue_and_negation_keep_old_semantics`、`test_handle_debounce_and_negation_do_not_flip_timer`、`test_voiceflow_timer_pause_resume_status_and_safety_boundary` |
| P2 | 暂停态若持久化/重启沿用会让系统猜状态或补响旧闹钟；未开做说计时口令可能误走选菜或静默 | `cooking.py:714,869,927,979`；`board_ui.py:3558-3561`；`test_pause_not_persisted_restore_idle_and_rearm_clears`、`test_ui_timer_command_not_cooking_is_honest` | E2 | 重启边界与缺席场景必须诚实，不能用旧状态替用户做决定 | 暂停不写入 `to_dict`；恢复后 `timer_view=idle`，暂停诚实拒绝；`rearm_current` 重新计满；未开做时 VoiceFlow/UI 统一「没有正在做的菜…」并记录 `not_cooking`；离开暂停步作废旧计时 | 重启后假暂停率 = 0 | 旧 `resume.json` 兼容；未开做不崩溃；不抢选菜词 | `test_pause_not_persisted_restore_idle_and_rearm_clears`、`test_ui_timer_command_not_cooking_is_honest`、`test_pause_idempotent_and_honest_guards` |
| P2 | 暂停/恢复缺少屏上与可复核数据，无法验证用户是否发现入口与恢复成功 | `board_ui.py:895-911,3338-3342,3604-3637`；`test_ui_timer_pause_resume_events_audit_and_status` | E2 | 只靠语音会漏掉静默/嘈杂厨房；事件与审计是后续算条件成功率的基础 | 计时 chip「已暂停 m:ss」；状态栏/状态查询/进度播报 paused；`cook_timer_pause` / `cook_timer_resume` 事件与 `cook/timer_*` 审计；重复恢复记 `ok=False, reason="running"` | 暂停事件后恢复事件转化率 | 事件不记原始音频；审计失败不拖垮 UI；重复操作不刷错误审计 | `test_ui_timer_label_paused_running_and_fallbacks`、`test_ui_timer_pause_resume_events_audit_and_status` |

## 数据质量与实验有效性

- **事件 QA / 缺失与重复**：本轮新增事件：
  - `cook_timer_pause`：`text`、`source`、`ok`、`reason`（paused / already_paused / not_started / no_timer / already_fired / idle / done / not_cooking）、`remaining`（秒，成功时）、`paused_for`（通常 null）、`stale`（false）；
  - `cook_timer_resume`：`text`、`source`、`ok`、`reason`（resumed / running / not_paused / done / not_cooking）、`remaining`（成功时）、`paused_for`（成功时，时钟回拨为 null）、`stale`（bool）；
  - `voice_cook_cmd` 扩展 `timer_paused` / `timer_resumed` 布尔；
  - `cook/timer_pause` / `cook/timer_resume` 审计 meta：`dish`、`idx`、`total`、`via`、`source`、`text`、`reason`、`remaining`、`paused_for`、`stale`；仅 `ok=True` 写审计，失败只进事件（避免噪声审计）。
  - 去重沿用 `CookSession.DEBOUNCE_SEC=1.2`：1.2s 内同动作同参数 ASR 复读返回 `deduped=True` 且不重复播报/事件由 UI 层 `voice_cook_cmd` 仍记一条 deduped（与既有口径一致）；`cook_timer_*` 只在 `res["timer_cmd"]` 时记，deduped 返回无 `timer_cmd` 故不重复记。
- **条件成功率 vs 无条件成功率**：
  - 条件指标示例：`cook_timer_resume ok=True / (cook_timer_pause ok=True 且 30 分钟内出现恢复指令)`；应按是否为同一会话、是否 stale、暂停时长桶分组；
  - 无条件指标：`cook_timer_pause` 每会话出现率、`cook_timer_resume` 每会话出现率、暂停后下一步直接推进比例（放弃恢复）；
  - 不能拿单测 29 例或演示样本冒充线上效果，也不能只报条件成功率不看分母。
- **SRM / Power / MDE**：无随机分流、无样本量计算；单台板端 + 竞赛演示/家庭小样本，采用顺序上线 before/after；不宣称统计显著。
- **新奇效应 / 分群异质性**：竞赛评委可能故意说「暂停计时」、说否定句「不要暂停计时」、或用「继续」试探是否跳步；应按演示/家庭、是否长暂停 ≥10 分钟、是否在暂停后直接「下一步」分组观察；暂停提示可能提高安全感但若恢复口令说不顺可能增加放弃率——同时看恢复后完成率护栏。
- **边界诚实**：
  - 暂停只冻结设备软件计时，不连接灶火/电磁炉/烤箱硬件，不声称自动关火；
  - `TIMER_PAUSE_STALE_SEC=600` 是确定性提醒阈值，不是食品安全认证；
  - 暂停态不持久化；重启后不会自动续计，需用户确认续做并重新计满（沿用第六/七轮边界）；
  - 多计时器配置在同一步共用同一 `at` 的既有 `_fired:set[int]` 模型未改（当前菜谱数据每步至多一个主计时；本轮测试用不同步分别配置 300s/60s）；
  - 未改变真实声学/AEC/语音硬件契约，不宣称麦克风识别率或板端真实响应延迟提升。

## 实验计划

- **A / B**：A = 本轮前（无暂停/恢复计时，离开灶台计时继续走）；B = 本轮后（显式口令暂停 + 冻结剩余 + tick 跳过 + 屏显 paused + 长暂停火候提醒 + 按剩余恢复 + 离开/重启边界）。本轮为低风险打包上线，不宣称单触点因果；下一轮一次只动一个变量（例如长暂停阈值 10 分钟 vs 5 分钟对恢复率/放弃率的影响，顺序对比）。
- **分流**：顺序时间分段 before/after；记录版本、是否有暂停事件、暂停时长桶、是否 stale、是否演示、是否在暂停后直接下一步。
- **观察周期与样本**：14 天或 ≥20 次做菜会话（≥10 次暂停、≥5 次暂停后恢复、≥3 次暂停 ≥10 分钟、≥3 次暂停后直接下一步/离开、≥3 次跨重启含暂停痕迹的续做）。先建基线再估 MDE。
- **成功阈值 / 护栏**：
  - 方向性成功 = 暂停后恢复率提升；暂停期间 `cook_timer` 到点事件/播报为 0；恢复后按剩余秒数到点（相对误差 ≤1s）；长暂停后先确认/先检查火候比例提升；
  - 护栏 = 裸「暂停」仍为停播（现有 stop 测试不回归）；「继续」仍为下一步/续做；「我回来了」仍安全唤醒；无暂停时恢复不重置计时；离开暂停步不补响；重启不假暂停/不自动恢复计时；UI 事件/审计不刷屏；巡检 only-output 不被计时提示打扰。

## 埋点计划

| 事件 | 触发 | 属性 | 用途 |
|---|---|---|---|
| `cook_timer_pause`（新增） | 做菜中识别到暂停计时口令（或未开做时说该口令） | `text`, `source`, `ok`, `reason`, `remaining`, `paused_for`, `stale` | 暂停需求规模与失败原因（not_started/no_timer/already_fired/idle/done）；暂停后是否恢复的分母 |
| `cook_timer_resume`（新增） | 做菜中识别到继续/恢复计时口令（或未开做时说该口令） | `text`, `source`, `ok`, `reason`, `remaining`, `paused_for`, `stale` | 暂停后恢复率与恢复失败原因（running/not_paused）；长暂停 stale 比例 |
| `voice_cook_cmd`（扩展） | 做菜中任意语音口令 | 原字段 + `timer_paused`, `timer_resumed` | 计时口令与下一步/重复/回退的相对频次与误触发核查 |
| `cook_timer`（沿用） | 主循环 `tick()` 真正触发到点播报 | `fired`（at 列表） | 护栏：暂停期间不应新增到点；恢复后应只响一次 |
| `cook/timer_pause` / `cook/timer_resume` 审计（新增） | 暂停/恢复成功（`ok=True`） | `dish`, `idx`, `total`, `via`, `source`, `text`, `reason`, `remaining`, `paused_for`, `stale` | 审计链复核用户是否成功暂停/恢复；失败只在事件中排查 |
| `resume_status_query` / `resume_continue`（沿用） | 做菜中「上次做到哪」/跨重启续做 | 原字段（第 6/7 轮） | 观察暂停与续做叠加场景（重启后不继承暂停） |
| `timer_paused_abandoned`（计划） | 暂停后未恢复而说「下一步/换第 N 步/结束」 | `dish`, `idx`, `paused_for`, `stale`, `next_action` | 下一轮评估暂停后放弃率与是否需要在「下一步」前加一句确认（本轮不拦截） |

## 本轮验证

- 新测试：`tests/test_cro_sota_timer_pause_round8.py` → **29 passed**（0.42s）。
  - 覆盖：显式暂停/恢复口令 15 条解析与 `classify_intent=cook_cmd`；裸「暂停/暂停一下/暂停播报/停一下」仍停播、裸「继续/继续做/继续下一步」仍 next、否定句 `negated`、名词「计时暂停菜」不误判、安全词不劫持；暂停冻结剩余 250s 且 1000s/100000s 后 tick 均空、状态播报带剩余与长暂停提醒；恢复按剩余 250s（非重计满 300s）且 tick 只响一次；stale 599s/600s 边界、时钟回拨 `paused_for=None`/不 stale/不崩；到点时刻暂停 remaining=0 恢复后立即补响；未开始/无计时/已响过/已完成/暂停中重复暂停/正在走时恢复/重启 idle 等诚实拒绝；`next` 离开暂停步作废旧计时不补响；`switch`/`undo` 清暂停并重新计满；暂停不写快照、恢复 idle、`rearm_current` 重新计满；`handle` 1.2s 防抖与否定不翻转；VoiceFlow 未开做诚实、暂停/状态/停播/安全/恢复长暂停全链路；UI 计时标签 paused/idle/fired、暂停/恢复事件与 `cook/timer_*` 审计、状态查询 paused、未开做诚实。
- 相关回归（做菜/语音/板端/历轮 CRO）：`tests/test_cooking.py tests/test_interaction.py tests/test_voice_flow.py tests/test_board_ui.py tests/test_cro_sota_temporal_round7.py tests/test_cro_sota_continuity_round6.py tests/test_cro_sota_interaction_round4.py tests/test_cro_sota_preferences_round5.py tests/test_cro_sota_interaction.py` → **243 passed**（10.51s）。
- 全量默认 mimic 回归：`/opt/homebrew/opt/python@3.12/bin/python3.12 -m pytest tests/ -q` → **1691 passed, 41 skipped**（2026-12-22，247.47s）。collection 前复用已在运行的本地 vlm（MiniCPM-V :8081），voice 按需拉起后自动释放；本轮用例纯单测、不调用远端模型。

## 下一步（7 天 / 30 天）

- **7 天**：在板端/模拟器走「做菜第 1 步计时中 → 说『暂停计时』→ 屏显『已暂停 m:ss』+ 状态栏剩余 → 等 ≥1 分钟再 tick 核对不响 → 说『继续计时』核对按剩余到点且只响一次 → 暂停 11 分钟后恢复看『先确认火候』→ 暂停后说『下一步』看旧计时不补响 → 暂停后强制退出/重启看 `timer_view=idle`、暂停诚实拒绝、续做重新计满 → 说『暂停』核对仍是停播」；核对 `ui_events.jsonl` / `audit.jsonl` 的 `cook_timer_*`；量测 640×480 计时 chip 「已暂停 m:ss」宽度与 TTS 口播长度；把本轮单测在 dev mimic + 实机扬声器/麦克风各跑一遍。
- **30 天**：在真实样本上比较长暂停提醒阈值 5/10/15 分钟对「恢复率 vs 放弃率」的影响（顺序上线，不偷看）；补 `timer_paused_abandoned` 埋点评估暂停后直接下一步的确认体验；评估对「暂停计时，我去接电话」等自然从句的 ASR 实际识别率与误触发率；结合第五至七轮偏好/时间感知与本轮计时事件补齐 `L_CRO` 真实基线（仍坚持无数据不编造）。